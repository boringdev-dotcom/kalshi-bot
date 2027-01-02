"""Focused PROMO-ONLY (Surprise Starters -> Buy YES) refinement & strict Oct-Nov vs Dec-Jan holdout test.

Isolates ONLY Surprise Starters (`starter_promo >= 0.5`, Buy YES/OVER — dropping the losing Demotions!)
strictly on FRESH post-lineup candles (`T-15m..T-5m` and `T-5m..T-1m`) across all ~70 slates in
`data/ml/kalshi_props.sqlite`.

Reports:
  1. Granular breakdown by `starter_promo` tier (`1.0` = 0/10 starts, `0.9`, `0.8`, `0.5-0.7`),
     stat (`pts`, `reb`, `ast`, `tpm`), price band (`15-34c`, `35-54c`, `55-74c`, `75-89c`),
     Kalshi pre-to-post reaction (`<2c` vs `>=2c`), and missing-star usage (`>=20` vs `<20` pts).
  2. Strict chronological Oct-Nov (`< 20261201`) vs untouched Dec-Jan (`>= 20261201`) validation
     for clean candidate rules + exact slate-clustered 95% CI and one-sided bootstrap p-value!
  3. Pre-Game Maker (`improve_1c` & `join_bid`, `T-20m..T-1m` pre-tip fills, `swept` & `strict`) vs Taker.
  4. Dedicated PROMO-ONLY expanding walk-forward LightGBM (`props_promo_only.lgb`, YES side ONLY!).

Usage:
    uv run python -m courtside.props.refine_promo
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

import lightgbm as lgb
import numpy as np
from scipy.special import expit, logit

from .audit_niches import _fit_stage1_before
from .collect_props import DEFAULT_PROPS_DB
from .train_props import (
    PF_IDX,
    PROPS_ARTIFACTS_DIR,
    STAT_CODE,
    STAT_KINDS,
    PlayerHistoryState,
    _brier,
    _date_bootstrap_ci,
    _logloss,
    _maker_fee_cents,
    _phi,
    _taker_fee_cents,
    eval_props_taker,
)
from .verify_starter_promo import _fresh_candle_in_window

PROMO_ML_FEATURES: list[str] = [
    "starter_promo",
    "is_zero_starts",
    "stat_code",
    "kalshi_mid",
    "kalshi_ask",
    "spread_c",
    "strike",
    "p_core",
    "p_core_minus_mid",
    "hit_rate_20g",
    "mid_delta_since_t45m",
    "log_vol_post",
    "pred_mins",
    "pred_mins_jump",
    "mins_15g",
    "stat_p36_40g",
    "missing_team_mins",
    "missing_team_pts",
    "missing_team_stat",
    "days_since_last_played",
    "team_games_missed",
    "games_with_team",
    "pregame_total",
    "abs_spread",
    "team_implied_pts",
    "is_home",
    "is_b2b",
    "n_prior_games",
]


def _boot_p_value(vals: np.ndarray, date_ids: np.ndarray, n_boot: int = 4000, seed: int = 2027) -> float:
    """One-sided date-clustered bootstrap p-value: P(total PnL <= 0)."""
    uniq = np.unique(date_ids)
    if len(uniq) < 2:
        return 0.5
    d_sums = np.array([vals[date_ids == d].sum() for d in uniq], dtype=np.float64)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(uniq), size=(n_boot, len(uniq)))
    boot = d_sums[idx].sum(axis=1)
    return round(float(np.mean(boot <= 0.0)), 4)


def _eval_yes_subset(
    recs: list[dict[str, Any]],
    s_to_id: dict[str, int],
    *,
    hi_lead: int = 900,
    lo_lead: int = 300,
    min_ask: int = 15,
    max_ask: int = 85,
    dedupe: str = "player_stat",  # "player_stat" or "player"
    require_vol: bool = False,
) -> dict[str, Any]:
    """Evaluate Buy-YES strictly on fresh post-lineup candles with slate-clustered CI & p-value."""
    best: dict[tuple[Any, ...], tuple[float, int, int, int, str, float]] = {}
    for r in recs:
        c = _fresh_candle_in_window(r["candles"], r["start_ts"] - hi_lead, r["start_ts"] - lo_lead, require_vol=require_vol)
        if c is None:
            continue
        yb, ya = int(c[1]), int(c[2])
        if not (min_ask <= ya <= max_ask) or yb <= 0 or ya < yb or (ya - yb) > 6:
            continue
        mid = 0.5 * (yb + ya)
        key = (r["slate"], r["pid"], r["stat"]) if dedupe == "player_stat" else (r["slate"], r["pid"])
        # Closest to 50c mid (for player-level dedupe, prefer pts/tpm slightly only via closest to 50c)
        d50 = abs(mid - 50.0)
        if key not in best or d50 < best[key][0]:
            best[key] = (d50, yb, ya, r["won_yes"], r["slate"], mid)

    if not best:
        return {"n": 0, "slates": 0, "avg_mid": 0.0, "win_rate": 0.0, "bias_c": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0], "p_val": 1.0, "slip1c_usd": 0.0, "slip1c_roi": 0.0}

    pnls, pnls_s, dids, costs, wins, mids, sps = [], [], [], [], [], [], []
    for _, yb, ya, wy, sl, mid in best.values():
        cost = (ya + _taker_fee_cents(float(ya))) / 100.0
        a_sl = min(99, ya + 1)
        c_sl = (a_sl + _taker_fee_cents(float(a_sl))) / 100.0
        pnls.append((1.0 if wy else 0.0) - cost)
        pnls_s.append((1.0 if wy else 0.0) - c_sl)
        costs.append(cost)
        dids.append(s_to_id[sl])
        wins.append(wy)
        mids.append(mid)
        sps.append(ya - yb)

    arr = np.asarray(pnls, dtype=np.float64)
    arr_s = np.asarray(pnls_s, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
    pval = _boot_p_value(arr, darr)
    tot_cost = max(float(np.sum(costs)), 1e-6)
    avg_m = float(np.mean(mids))
    wr = float(np.mean(wins)) * 100.0
    return {
        "n": len(pnls),
        "slates": int(len(np.unique(darr))),
        "avg_mid": round(avg_m, 1),
        "avg_sp": round(float(np.mean(sps)), 1),
        "win_rate": round(wr, 2),
        "bias_c": round(wr - avg_m, 2),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / tot_cost * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
        "p_val": pval,
        "slip1c_usd": round(float(arr_s.sum()), 2),
        "slip1c_roi": round(float(arr_s.sum()) / tot_cost * 100.0, 2),
    }


def _eval_yes_maker_subset(
    recs: list[dict[str, Any]],
    s_to_id: dict[str, int],
    *,
    mode: str = "improve_1c",  # "improve_1c" or "join_bid"
    fill_rule: str = "swept",  # "swept" or "strict"
    hi_lead: int = 1200,
    lo_lead: int = 600,
    min_ask: int = 15,
    max_ask: int = 85,
) -> dict[str, Any]:
    """Post passive YES limit order at T-20m..T-10m and check strictly pre-tip fills before T-1m!"""
    best: dict[tuple[str, str, str], tuple[float, int, int, int, int, int, str, list[list[Any]]]] = {}
    for r in recs:
        c = _fresh_candle_in_window(r["candles"], r["start_ts"] - hi_lead, r["start_ts"] - lo_lead)
        if c is None:
            continue
        ets, yb, ya = int(c[0]), int(c[1]), int(c[2])
        if not (min_ask <= ya <= max_ask) or yb <= 0 or ya <= yb or (ya - yb) > 6:
            continue
        mid = 0.5 * (yb + ya)
        key = (r["slate"], r["pid"], r["stat"])
        d50 = abs(mid - 50.0)
        if key not in best or d50 < best[key][0]:
            best[key] = (d50, ets, r["start_ts"], yb, ya, r["won_yes"], r["slate"], r["candles"])

    posted = 0
    pnls, dids, costs, wins = [], [], [], []
    for _, ets, sts, yb, ya, wy, sl, candles in best.values():
        limit_c = (yb + 1) if (mode == "improve_1c" and (ya - yb) >= 2) else yb
        if limit_c >= ya:
            continue
        posted += 1
        # Check strictly pre-tip future candles (ets < ts <= start_ts - 60)
        fask, fbidv = 100, 100
        for fc in candles:
            fts = int(fc[0])
            if fts <= ets or fts > sts - 60:
                continue
            fb, fa, fv = int(fc[1]), int(fc[2]), float(fc[3])
            if 0 < fb <= fa < 100:
                fask = min(fask, fa)
                if fv > 0:
                    fbidv = min(fbidv, fb)
        filled = (fask <= limit_c) if fill_rule == "strict" else ((fask <= limit_c) or (fbidv < limit_c))
        if not filled:
            continue
        cost = (limit_c + _maker_fee_cents(float(limit_c))) / 100.0
        pnls.append((1.0 if wy else 0.0) - cost)
        costs.append(cost)
        dids.append(s_to_id[sl])
        wins.append(wy)

    if not pnls:
        return {"posted": posted, "filled": 0, "fill_rate": 0.0, "slates": 0, "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0], "p_val": 1.0}
    arr = np.asarray(pnls, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
    return {
        "posted": posted,
        "filled": len(pnls),
        "fill_rate": round(len(pnls) / max(posted, 1), 4),
        "slates": int(len(np.unique(darr))),
        "win_rate": round(float(np.mean(wins)) * 100.0, 2),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(float(np.sum(costs)), 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
        "p_val": _boot_p_value(arr, darr),
    }


def run_refine_promo(
    *,
    db_path: Path = DEFAULT_PROPS_DB,
    out_dir: Path = PROPS_ARTIFACTS_DIR,
) -> dict[str, Any]:
    t0 = time.monotonic()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    games = conn.execute("SELECT * FROM boxscore_games ORDER BY start_ts ASC, espn_id ASC").fetchall()
    pb_rows = conn.execute("SELECT * FROM player_boxscores").fetchall()
    pm_rows = conn.execute("SELECT * FROM prop_markets WHERE candles_fetched=1").fetchall()
    conn.close()

    players_by_game: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pb_rows:
        players_by_game[r["espn_id"]].append(dict(r))

    props_by_game: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pm_rows:
        if r["espn_id"] and r["candles_zlib"]:
            d = dict(r)
            d["candles"] = json.loads(zlib.decompress(d["candles_zlib"]).decode("utf-8"))
            props_by_game[r["espn_id"]].append(d)

    state = PlayerHistoryState()
    p_X, p_mins, p_slate = [], [], []
    p_stats: dict[str, list[float]] = {k: [] for k in STAT_KINDS}
    promo_recs: list[dict[str, Any]] = []
    all_slates_set: set[str] = set()

    for g_idx, g in enumerate(games):
        eid = g["espn_id"]
        s_ymd = g["slate_ymd"]
        start_ts = int(g["start_ts"])
        pre_tot = float(g["pregame_total"]) if g["pregame_total"] is not None else 224.0
        pre_sp = float(g["pregame_spread"]) if g["pregame_spread"] is not None else 0.0
        g_players = players_by_game.get(eid) or []
        if not g_players:
            continue

        missing_by_team: dict[str, dict[str, float]] = defaultdict(lambda: {"mins": 0.0, "pts": 0.0, "reb": 0.0, "ast": 0.0, "tpa": 0.0})
        for p in g_players:
            if p["dnp"] or p["mins"] <= 0.0:
                av = state.player_recent_avgs(p["player_id"])
                if av["mins"] >= 24.0:
                    mt = missing_by_team[p["team"]]
                    for k in mt:
                        mt[k] += av[k]

        g_props = props_by_game.get(eid) or []
        p_idx_by_norm: dict[str, tuple[int, dict[str, Any], list[float]]] = {}
        if g_idx >= 50:
            for p in g_players:
                if p["dnp"] or p["mins"] <= 0.0:
                    continue
                team_sp = pre_sp if p["is_home"] else -pre_sp
                feat = state.build_features(
                    pid=p["player_id"], team=p["team"], opp=p["opp"],
                    is_home=p["is_home"], is_starter=p["starter"],
                    start_ts=start_ts, pregame_total=pre_tot, team_spread=team_sp,
                    missing_stats=missing_by_team[p["team"]],
                )
                row_i = len(p_X)
                p_X.append(feat)
                p_mins.append(float(p["mins"]))
                for k in STAT_KINDS:
                    p_stats[k].append(float(p[k]))
                p_slate.append(s_ymd)
                p_idx_by_norm[p["norm_name"]] = (row_i, p, feat)

            for pm in g_props:
                hit = p_idx_by_norm.get(pm["norm_name"])
                if hit is None:
                    continue
                row_i, p, feat = hit
                spromo = float(feat[PF_IDX["starter_promo"]])
                n_pr = float(feat[PF_IDX["n_prior_games"]])
                all_slates_set.add(s_ymd)
                if spromo >= 0.5 and n_pr >= 5:
                    c_pre = _fresh_candle_in_window(pm["candles"], start_ts - 3600, start_ts - 1800)
                    c_post = _fresh_candle_in_window(pm["candles"], start_ts - 900, start_ts - 300)
                    mdelta = (0.5 * (c_post[1] + c_post[2]) - 0.5 * (c_pre[1] + c_pre[2])) if (c_pre and c_post) else 0.0
                    promo_recs.append({
                        "row_i": row_i,
                        "slate": s_ymd,
                        "start_ts": start_ts,
                        "pid": p["player_id"],
                        "stat": pm["stat_kind"],
                        "strike": float(pm["strike"]),
                        "won_yes": 1 if pm["result"] == "yes" else 0,
                        "candles": pm["candles"],
                        "starter_promo": spromo,
                        "missing_pts": float(feat[PF_IDX["missing_team_pts"]]),
                        "mdelta_t45": mdelta,
                        "hit_rate_yes": state.hit_rate_over(p["player_id"], pm["stat_kind"], float(pm["strike"])),
                    })
        state.update_after_game(start_ts, g_players)

    all_slates = sorted(all_slates_set)
    s_to_id = {s: i for i, s in enumerate(all_slates)}
    p80 = [r for r in promo_recs if r["starter_promo"] >= 0.8]

    # 1. Granular breakdowns (strictly T-15m..T-5m locked post-lineup, 15-85c Buy YES)
    by_promo_tier = {
        "promo_1.0 (0/10 starts)": _eval_yes_subset([r for r in promo_recs if r["starter_promo"] >= 0.999], s_to_id),
        "promo_0.9 (1/10 starts)": _eval_yes_subset([r for r in promo_recs if 0.85 <= r["starter_promo"] < 0.999], s_to_id),
        "promo_0.8 (2/10 starts)": _eval_yes_subset([r for r in promo_recs if 0.75 <= r["starter_promo"] < 0.85], s_to_id),
        "promo_0.5_0.7 (3-5/10)": _eval_yes_subset([r for r in promo_recs if 0.50 <= r["starter_promo"] < 0.75], s_to_id),
        "ALL_promo_ge_0.8": _eval_yes_subset(p80, s_to_id),
        "ALL_promo_ge_0.8_1per_player": _eval_yes_subset(p80, s_to_id, dedupe="player"),
    }

    by_stat_p80 = {k: _eval_yes_subset([r for r in p80 if r["stat"] == k], s_to_id) for k in STAT_KINDS}
    by_band_p80 = {
        "15_34c": _eval_yes_subset(p80, s_to_id, min_ask=15, max_ask=34),
        "35_54c": _eval_yes_subset(p80, s_to_id, min_ask=35, max_ask=54),
        "55_74c": _eval_yes_subset(p80, s_to_id, min_ask=55, max_ask=74),
        "75_89c": _eval_yes_subset(p80, s_to_id, min_ask=75, max_ask=89),
    }
    by_reaction_p80 = {
        "kalshi_slept_lt_2c": _eval_yes_subset([r for r in p80 if r["mdelta_t45"] < 2.0], s_to_id),
        "kalshi_moved_ge_2c": _eval_yes_subset([r for r in p80 if r["mdelta_t45"] >= 2.0], s_to_id),
    }
    by_missing_star_p80 = {
        "star_out_ge_20pts": _eval_yes_subset([r for r in p80 if r["missing_pts"] >= 20.0], s_to_id),
        "no_star_out_lt_20pts": _eval_yes_subset([r for r in p80 if r["missing_pts"] < 20.0], s_to_id),
    }

    # 2. Strict Chronological Split: Oct-Nov (`< 20261201`) vs Untouched Dec-Jan (`>= 20261201`)
    p100 = [r for r in promo_recs if r["starter_promo"] >= 0.999]
    p80_pts_tpm = [r for r in p80 if r["stat"] in ("pts", "tpm")]

    clean_rules_split = {}
    for rname, rlist in (
        ("PROMO>=0.8_ALL_STATS_15-85c", p80),
        ("PROMO>=0.8_PTS+3PT_15-85c", p80_pts_tpm),
        ("PROMO==1.0_ALL_STATS_15-85c", p100),
        ("PROMO==1.0_PTS+3PT_15-85c", [r for r in p100 if r["stat"] in ("pts", "tpm")]),
        ("PROMO>=0.8_MOVED>=2c_15-85c", [r for r in p80 if r["mdelta_t45"] >= 2.0]),
    ):
        clean_rules_split[rname] = {
            "FULL_SEASON": _eval_yes_subset(rlist, s_to_id),
            "OCT_NOV": _eval_yes_subset([r for r in rlist if r["slate"] < "20261201"], s_to_id),
            "DEC_JAN": _eval_yes_subset([r for r in rlist if r["slate"] >= "20261201"], s_to_id),
            "T5m_T1m_FULL": _eval_yes_subset(rlist, s_to_id, hi_lead=300, lo_lead=60),
        }

    # 3. Pre-Game Maker vs Taker on PROMO >= 0.8 ONLY!
    maker_p80 = {
        "imp1_swept": _eval_yes_maker_subset(p80, s_to_id, mode="improve_1c", fill_rule="swept"),
        "imp1_strict": _eval_yes_maker_subset(p80, s_to_id, mode="improve_1c", fill_rule="strict"),
        "join_bid_swept": _eval_yes_maker_subset(p80, s_to_id, mode="join_bid", fill_rule="swept"),
        "join_bid_strict": _eval_yes_maker_subset(p80, s_to_id, mode="join_bid", fill_rule="strict"),
    }

    # 4. Dedicated PROMO-ONLY Walk-Forward LightGBM (YES side ONLY, starter_promo >= 0.7!)
    X_full = np.asarray(p_X, dtype=np.float32)
    mins_a = np.asarray(p_mins, dtype=np.float32)
    stats_a = {k: np.asarray(v, dtype=np.float32) for k, v in p_stats.items()}
    slates_a = np.asarray(p_slate)
    pred_mins, mu_s1, sd_s1 = _fit_stage1_before(X_full, mins_a, stats_a, slates_a, all_slates[0])

    Xm_l, ym_l, d_l, ps_l, p_l, ask_l, ts_l = [], [], [], [], [], [], []
    ps_v, p_v = {}, {}
    for r in promo_recs:
        if r["starter_promo"] < 0.7:
            continue
        c_post = _fresh_candle_in_window(r["candles"], r["start_ts"] - 900, r["start_ts"] - 300)
        if c_post is None:
            continue
        ets, yb, ya = int(c_post[0]), int(c_post[1]), int(c_post[2])
        if not (15 <= ya <= 85) or yb <= 0 or ya < yb or (ya - yb) > 6:
            continue
        mid_p = 0.5 * (yb + ya) / 100.0
        post_vol = sum(float(c[3]) for c in r["candles"] if r["start_ts"] - 1800 <= int(c[0]) <= ets)
        ri, k, strike = r["row_i"], r["stat"], r["strike"]
        pf = X_full[ri]
        p_yes = min(max(1.0 - _phi((strike - mu_s1[k][ri]) / max(sd_s1[k][ri], 0.4)), 0.001), 0.999)
        miss_stat = float(pf[PF_IDX["missing_team_tpa"]]) if k == "tpm" else float(pf[PF_IDX[f"missing_team_{k}"]])
        Xm_l.append([
            r["starter_promo"],
            1.0 if r["starter_promo"] >= 0.999 else 0.0,
            float(STAT_CODE[k]),
            mid_p,
            ya / 100.0,
            float(ya - yb),
            strike,
            p_yes,
            p_yes - mid_p,
            r["hit_rate_yes"],
            r["mdelta_t45"],
            math.log1p(max(post_vol, 0.0)),
            float(pred_mins[ri]),
            float(pred_mins[ri] - pf[PF_IDX["mins_15g"]]),
            float(pf[PF_IDX["mins_15g"]]),
            float(pf[PF_IDX[f"{k}_p36_40g"]]),
            float(pf[PF_IDX["missing_team_mins"]]),
            float(pf[PF_IDX["missing_team_pts"]]),
            miss_stat,
            float(pf[PF_IDX["days_since_last_played"]]),
            float(pf[PF_IDX["team_games_missed"]]),
            float(pf[PF_IDX["games_with_team"]]),
            float(pf[PF_IDX["pregame_total"]]),
            float(pf[PF_IDX["abs_spread"]]),
            float(pf[PF_IDX["team_implied_pts"]]),
            float(pf[PF_IDX["is_home"]]),
            float(pf[PF_IDX["is_b2b"]]),
            float(pf[PF_IDX["n_prior_games"]]),
        ])
        ym_l.append(r["won_yes"])
        d_l.append(s_to_id[r["slate"]])
        ps_l.append(ps_v.setdefault((r["pid"], k), len(ps_v)))
        p_l.append(p_v.setdefault(r["pid"], len(p_v)))
        ask_l.append(ya)
        ts_l.append(ets)

    Xm = np.asarray(Xm_l, dtype=np.float32)
    ym = np.asarray(ym_l, dtype=np.int8)
    da = np.asarray(d_l, dtype=np.int32)
    psa = np.asarray(ps_l, dtype=np.int32)
    pa = np.asarray(p_l, dtype=np.int32)
    aska = np.asarray(ask_l, dtype=np.int16)
    tsa = np.asarray(ts_l, dtype=np.int64)
    init_all = logit(np.clip(Xm[:, 3], 1e-4, 1.0 - 1e-4)).astype(np.float32)

    uniq_d = np.unique(da)
    blocks = np.array_split(uniq_d, 5)
    wf_m = np.zeros(len(Xm), dtype=bool)
    wf_p = np.zeros(len(Xm), dtype=np.float64)
    last_m: Optional[lgb.Booster] = None
    for bi in range(1, len(blocks)):
        past_d = np.concatenate(blocks[:bi])
        te_d = blocks[bi]
        vc = max(1, int(len(past_d) * 0.80))
        tr_m = np.isin(da, past_d[:vc])
        va_m = np.isin(da, past_d[vc:])
        te_m = np.isin(da, te_d)
        if int(tr_m.sum()) < 150 or int(va_m.sum()) < 40 or int(te_m.sum()) == 0:
            continue
        dtr = lgb.Dataset(Xm[tr_m], label=ym[tr_m], init_score=init_all[tr_m], feature_name=PROMO_ML_FEATURES)
        dva = lgb.Dataset(Xm[va_m], label=ym[va_m], init_score=init_all[va_m], feature_name=PROMO_ML_FEATURES, reference=dtr)
        m = lgb.train(
            {
                "objective": "binary",
                "metric": "binary_logloss",
                "learning_rate": 0.015,
                "num_leaves": 7,
                "min_child_samples": 50,
                "subsample": 0.8,
                "subsample_freq": 1,
                "colsample_bytree": 0.65,
                "reg_alpha": 2.0,
                "reg_lambda": 20.0,
                "extra_trees": True,
                "n_jobs": -1,
                "verbose": -1,
                "seed": 100 + bi,
            },
            dtr,
            num_boost_round=1000,
            valid_sets=[dva],
            callbacks=[lgb.early_stopping(50, verbose=False)],
        )
        wf_p[te_m] = expit(init_all[te_m] + m.predict(Xm[te_m], raw_score=True))
        wf_m |= te_m
        last_m = m

    out_dir.mkdir(parents=True, exist_ok=True)
    if last_m is not None:
        last_m.save_model(str(out_dir / "props_promo_only.lgb"))

    wf_ml: dict[str, Any] = {}
    if int(wf_m.sum()) >= 50:
        pm_te = Xm[wf_m, 3].astype(np.float64)
        p_te = wf_p[wf_m]
        y_te = ym[wf_m].astype(np.float64)
        d_te = da[wf_m]
        ci_b = _date_bootstrap_ci((p_te - y_te) ** 2 - (pm_te - y_te) ** 2, d_te, metric="mean")
        gains = last_m.feature_importance("gain") if last_m else []
        gtot = float(sum(gains)) or 1.0
        top_f = [{"feature": fn, "gain_pct": round(float(g) / gtot * 100.0, 2)} for fn, g in sorted(zip(PROMO_ML_FEATURES, gains), key=lambda x: -x[1])[:8]]
        wf_ml = {
            "n_oos_quotes": int(wf_m.sum()),
            "n_oos_slates": int(len(np.unique(d_te))),
            "kalshi_mid_brier": round(_brier(pm_te, y_te), 5),
            "promo_ml_brier": round(_brier(p_te, y_te), 5),
            "ml_minus_mid_ci95": [round(ci_b[0], 5), round(ci_b[1], 5)],
            "kalshi_mid_ll": round(_logloss(pm_te, y_te), 5),
            "promo_ml_ll": round(_logloss(p_te, y_te), 5),
            "taker_ev10": eval_props_taker(p_te, aska[wf_m], ym[wf_m], d_te, psa[wf_m], tsa[wf_m], min_ev_cents=1.0),
            "taker_ev20": eval_props_taker(p_te, aska[wf_m], ym[wf_m], d_te, psa[wf_m], tsa[wf_m], min_ev_cents=2.0),
            "taker_ev30": eval_props_taker(p_te, aska[wf_m], ym[wf_m], d_te, psa[wf_m], tsa[wf_m], min_ev_cents=3.0),
            "taker_ev20_slip1c": eval_props_taker(p_te, aska[wf_m], ym[wf_m], d_te, psa[wf_m], tsa[wf_m], min_ev_cents=2.0, extra_slip_cents=1.0),
            "taker_1per_player_ev20": eval_props_taker(p_te, aska[wf_m], ym[wf_m], d_te, pa[wf_m], tsa[wf_m], min_ev_cents=2.0),
            "top_features": top_f,
        }

    report = {
        "by_promo_tier": by_promo_tier,
        "by_stat_p80": by_stat_p80,
        "by_band_p80": by_band_p80,
        "by_reaction_p80": by_reaction_p80,
        "by_missing_star_p80": by_missing_star_p80,
        "clean_rules_oct_nov_vs_dec_jan": clean_rules_split,
        "pregame_maker_p80": maker_p80,
        "walk_forward_promo_only_ml": wf_ml,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / "props_promo_only_meta.json").write_text(json.dumps(report, indent=2))
    print("\n=== PROMO-ONLY (SURPRISE STARTERS -> BUY YES) REFINEMENT REPORT ===")
    print(json.dumps(report, indent=2), flush=True)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="PROMO-ONLY Surprise Starter refinement & Oct-Nov vs Dec-Jan holdout check")
    parser.add_argument("--db", type=Path, default=DEFAULT_PROPS_DB)
    parser.add_argument("--out", type=Path, default=PROPS_ARTIFACTS_DIR)
    args = parser.parse_args()
    run_refine_promo(db_path=args.db, out_dir=args.out)


if __name__ == "__main__":
    main()
