"""Props v2: Full-Season Lineup-Shock (Surprise Starters + Surprise Benchings) Verification & ML Trainer.

Tests across ALL available slates (`Oct 19 – Jan 1`, ~70 slates) strictly on FRESH post-lineup candles
(`T-15m..T-5m` and `T-5m..T-1m`, ZERO pre-lineup fallback!):
  Part A: Zero-ML structural verification of BOTH sides of the lineup-shock inefficiency:
    - SURPRISE STARTERS (`starter_promo >= +0.5` and `>= +0.8` -> Buy YES / OVER)
    - SURPRISE BENCHINGS (`starter_promo <= -0.5` and `<= -0.8` -> Buy NO / UNDER)
    - COMBINED LINEUP SHOCKS (`|starter_promo| >= 0.8`, aligned side)
    with breakdowns by time window, stat (`pts/reb/ast/tpm`), price band, and month!
  Part B: Dedicated expanding walk-forward `Lineup-Shock` LightGBM (`props_lineup_shock.lgb`) anchored
    to `logit(kalshi_mid)`, incorporating `mid_delta_since_t45m` (detects whether Kalshi already moved
    or slept on the lineup news!), expected minutes jump, per-36 skill rates, missing-star usage,
    and injury-return flags — evaluated strictly out-of-sample with +1c slippage & 95% CIs!

Usage:
    uv run python -m courtside.props.train_lineup_shock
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
    eval_props_maker,
    eval_props_taker,
)
from .audit_niches import _fit_stage1_before
from .verify_starter_promo import _fresh_candle_in_window

SHOCK_FEATURES: list[str] = [
    "starter_promo",
    "abs_starter_promo",
    "is_promo",
    "is_aligned_side",
    "is_yes",
    "stat_code",
    "kalshi_mid",
    "kalshi_ask",
    "kalshi_bid",
    "spread_c",
    "strike",
    "p_core",
    "p_core_minus_mid",
    "p_core_minus_ask",
    "hit_rate_20g",
    "mid_delta_since_t45m",
    "aligned_move_since_t45m",
    "log_vol_post_lineup",
    "pred_mins",
    "pred_mins_jump",
    "mins_15g",
    "stat_p36_40g",
    "missing_team_mins",
    "missing_team_pts",
    "missing_team_stat",
    "days_since_last_played",
    "team_games_missed",
    "games_since_return",
    "games_with_team",
    "pregame_total",
    "abs_spread",
    "team_implied_pts",
    "is_home",
    "is_b2b",
    "n_prior_games",
]


def _eval_raw_cohort(
    records: list[dict[str, Any]],
    s_to_id: dict[str, int],
    *,
    hi_lead: int,
    lo_lead: int,
    side: str,  # "yes", "no", or "aligned"
    require_vol: bool = False,
    min_ask: int = 15,
    max_ask: int = 85,
) -> dict[str, Any]:
    """Deduplicated 1-per-(slate, player, stat) strictly fresh-candle raw strategy evaluation."""
    best_by_ps: dict[tuple[str, str, str], tuple[float, int, int, int, str, float]] = {}
    for r in records:
        c = _fresh_candle_in_window(r["candles"], r["start_ts"] - hi_lead, r["start_ts"] - lo_lead, require_vol=require_vol)
        if c is None:
            continue
        yb, ya = int(c[1]), int(c[2])
        use_yes = True if side == "yes" else (False if side == "no" else (r["starter_promo"] > 0))
        if use_yes:
            bid, ask, won = yb, ya, r["won_yes"]
        else:
            bid, ask, won = 100 - ya, 100 - yb, 1 - r["won_yes"]
        if not (min_ask <= ask <= max_ask) or bid <= 0 or ask < bid or (ask - bid) > 6:
            continue
        mid = 0.5 * (bid + ask)
        key = (r["slate"], r["pid"], r["stat"])
        d50 = abs(mid - 50.0)
        if key not in best_by_ps or d50 < best_by_ps[key][0]:
            best_by_ps[key] = (d50, bid, ask, won, r["slate"], mid)

    if not best_by_ps:
        return {"n": 0, "slates": 0, "avg_mid": 0.0, "win_rate": 0.0, "bias_c": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0], "slip1c_usd": 0.0, "slip1c_roi": 0.0}

    pnls, pnls_s, dids, costs, wins, mids, sps = [], [], [], [], [], [], []
    for _, bid, ask, won, sl, mid in best_by_ps.values():
        cost = (ask + _taker_fee_cents(float(ask))) / 100.0
        a_sl = min(99, ask + 1)
        c_sl = (a_sl + _taker_fee_cents(float(a_sl))) / 100.0
        pnls.append((1.0 if won else 0.0) - cost)
        pnls_s.append((1.0 if won else 0.0) - c_sl)
        costs.append(cost)
        dids.append(s_to_id[sl])
        wins.append(won)
        mids.append(mid)
        sps.append(ask - bid)

    arr = np.asarray(pnls, dtype=np.float64)
    arr_s = np.asarray(pnls_s, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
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
        "slip1c_usd": round(float(arr_s.sum()), 2),
        "slip1c_roi": round(float(arr_s.sum()) / tot_cost * 100.0, 2),
    }


def train_and_verify_lineup_shock(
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
    shock_records: list[dict[str, Any]] = []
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

        # Starter-only missing_team (>= 24 min/g avg) to avoid bench DNP-CD noise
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
                if abs(spromo) >= 0.5 and n_pr >= 5:
                    shock_records.append({
                        "row_i": row_i,
                        "slate": s_ymd,
                        "start_ts": start_ts,
                        "pid": p["player_id"],
                        "stat": pm["stat_kind"],
                        "strike": float(pm["strike"]),
                        "won_yes": 1 if pm["result"] == "yes" else 0,
                        "candles": pm["candles"],
                        "starter_promo": spromo,
                        "hit_rate_yes": state.hit_rate_over(p["player_id"], pm["stat_kind"], float(pm["strike"])),
                    })
        state.update_after_game(start_ts, g_players)

    all_slates = sorted(all_slates_set)
    s_to_id = {s: i for i, s in enumerate(all_slates)}
    print(f"[shock] Loaded {len(shock_records):,} lineup-shock props (|starter_promo|>=0.5) across {len(all_slates)} slates ({all_slates[0]}..{all_slates[-1]})", flush=True)

    # ---------------- PART A: ZERO-ML STRUCTURAL VERIFICATION ----------------
    promo_50 = [r for r in shock_records if r["starter_promo"] >= 0.5]
    promo_80 = [r for r in shock_records if r["starter_promo"] >= 0.8]
    demo_50 = [r for r in shock_records if r["starter_promo"] <= -0.5]
    demo_80 = [r for r in shock_records if r["starter_promo"] <= -0.8]
    comb_80 = [r for r in shock_records if abs(r["starter_promo"]) >= 0.8]

    raw_report: dict[str, Any] = {}
    for label, sub, side in (
        ("PROMO_0.5_BuyYES", promo_50, "yes"),
        ("PROMO_0.8_BuyYES", promo_80, "yes"),
        ("DEMOTION_0.5_BuyNO", demo_50, "no"),
        ("DEMOTION_0.8_BuyNO", demo_80, "no"),
        ("COMBINED_0.8_Aligned", comb_80, "aligned"),
    ):
        raw_report[label] = {
            "T-25m..T-15m": _eval_raw_cohort(sub, s_to_id, hi_lead=1500, lo_lead=900, side=side),
            "T-15m..T-5m": _eval_raw_cohort(sub, s_to_id, hi_lead=900, lo_lead=300, side=side),
            "T-5m..T-1m": _eval_raw_cohort(sub, s_to_id, hi_lead=300, lo_lead=60, side=side),
            "T-10m..T-1m_vol": _eval_raw_cohort(sub, s_to_id, hi_lead=600, lo_lead=60, side=side, require_vol=True),
        }

    # By stat & by month for COMBINED_0.8 and PROMO_0.8 at locked post-lineup `T-15m..T-5m`
    by_stat_raw = {
        k: _eval_raw_cohort([r for r in comb_80 if r["stat"] == k], s_to_id, hi_lead=900, lo_lead=300, side="aligned")
        for k in STAT_KINDS
    }
    by_month_promo80 = {}
    by_month_comb80 = {}
    for ym in sorted({r["slate"][:6] for r in shock_records}):
        by_month_promo80[ym] = _eval_raw_cohort([r for r in promo_80 if r["slate"][:6] == ym], s_to_id, hi_lead=900, lo_lead=300, side="yes")
        by_month_comb80[ym] = _eval_raw_cohort([r for r in comb_80 if r["slate"][:6] == ym], s_to_id, hi_lead=900, lo_lead=300, side="aligned")

    # Check the "DID KALSHI ALREADY MOVE?" split (`|aligned_move_since_t45m|` < 2c vs >= 2c!)
    unmoved_80, moved_80 = [], []
    for r in comb_80:
        c_pre = _fresh_candle_in_window(r["candles"], r["start_ts"] - 3600, r["start_ts"] - 1800)
        c_post = _fresh_candle_in_window(r["candles"], r["start_ts"] - 900, r["start_ts"] - 300)
        if c_pre is None or c_post is None:
            continue
        m_pre = 0.5 * (c_pre[1] + c_pre[2])
        m_post = 0.5 * (c_post[1] + c_post[2])
        aligned_move = (m_post - m_pre) if r["starter_promo"] > 0 else (m_pre - m_post)
        if aligned_move < 2.0:
            unmoved_80.append(r)
        else:
            moved_80.append(r)
    by_market_reaction = {
        "kalshi_slept_move_lt_2c": _eval_raw_cohort(unmoved_80, s_to_id, hi_lead=900, lo_lead=300, side="aligned"),
        "kalshi_moved_ge_2c": _eval_raw_cohort(moved_80, s_to_id, hi_lead=900, lo_lead=300, side="aligned"),
    }

    # ---------------- PART B: DEDICATED EXPANDING WALK-FORWARD ML ----------------
    X_full = np.asarray(p_X, dtype=np.float32)
    mins_a = np.asarray(p_mins, dtype=np.float32)
    stats_a = {k: np.asarray(v, dtype=np.float32) for k, v in p_stats.items()}
    slates_a = np.asarray(p_slate)

    # Train Stage 1 STRICTLY BEFORE earliest Kalshi slate so Stage 1 is 100% OOS on ALL ~70 slates!
    first_slate = all_slates[0]
    print(f"[shock] Training Stage-1 STRICTLY BEFORE {first_slate} ({int((slates_a < first_slate).sum()):,} prior player-games)...", flush=True)
    pred_mins, mu_s1, sd_s1 = _fit_stage1_before(X_full, mins_a, stats_a, slates_a, first_slate)

    # Build strict post-lineup (`T-15m..T-5m`) ML rows for ALL lineup-shock props
    Xm_l, ym_l, d_l, ps_l, p_l, ask_l, bid_l, fask_l, fbidv_l, ts_l = [], [], [], [], [], [], [], [], [], []
    ps_vocab: dict[tuple[str, str], int] = {}
    p_vocab: dict[str, int] = {}

    for r in shock_records:
        c_post = _fresh_candle_in_window(r["candles"], r["start_ts"] - 900, r["start_ts"] - 300)
        if c_post is None:
            continue
        ets, yb, ya, _ = int(c_post[0]), int(c_post[1]), int(c_post[2]), float(c_post[3])
        c_pre = _fresh_candle_in_window(r["candles"], r["start_ts"] - 3600, r["start_ts"] - 1800)
        m_pre_yes = 0.5 * (c_pre[1] + c_pre[2]) / 100.0 if c_pre else None
        post_vol = sum(float(c[3]) for c in r["candles"] if r["start_ts"] - 1800 <= int(c[0]) <= ets)
        fut_pre = [c for c in r["candles"] if ets < int(c[0]) <= r["start_ts"] - 60]

        ri, k, strike = r["row_i"], r["stat"], r["strike"]
        pf = X_full[ri]
        p_yes = min(max(1.0 - _phi((strike - mu_s1[k][ri]) / max(sd_s1[k][ri], 0.4)), 0.001), 0.999)
        miss_stat = float(pf[PF_IDX["missing_team_tpa"]]) if k == "tpm" else float(pf[PF_IDX[f"missing_team_{k}"]])
        spromo = r["starter_promo"]
        is_promo = 1.0 if spromo > 0 else 0.0

        for is_yes, bid, ask, won in ((1, yb, ya, r["won_yes"]), (0, 100 - ya, 100 - yb, 1 - r["won_yes"])):
            if not (10 <= ask <= 90) or bid <= 0 or ask < bid or (ask - bid) > 6:
                continue
            mid_p = 0.5 * (bid + ask) / 100.0
            p_core = p_yes if is_yes else (1.0 - p_yes)
            hr20 = r["hit_rate_yes"] if is_yes else (1.0 - r["hit_rate_yes"])
            is_aligned = 1.0 if ((is_yes == 1 and spromo > 0) or (is_yes == 0 and spromo < 0)) else 0.0
            if m_pre_yes is not None:
                m_pre_side = m_pre_yes if is_yes else (1.0 - m_pre_yes)
                mdelta = (mid_p - m_pre_side) * 100.0
            else:
                mdelta = 0.0
            aligned_mv = mdelta if is_aligned else -mdelta

            fask, fbidv = 100, 100
            for fc in fut_pre:
                fb = fc[1] if is_yes else (100 - fc[2])
                fa = fc[2] if is_yes else (100 - fc[1])
                if 0 < fb <= fa < 100:
                    fask = min(fask, fa)
                    if float(fc[3]) > 0:
                        fbidv = min(fbidv, fb)

            Xm_l.append([
                spromo,
                abs(spromo),
                is_promo,
                is_aligned,
                float(is_yes),
                float(STAT_CODE[k]),
                mid_p,
                ask / 100.0,
                bid / 100.0,
                float(ask - bid),
                strike,
                p_core,
                p_core - mid_p,
                p_core - ask / 100.0,
                hr20,
                mdelta,
                aligned_mv,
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
                float(pf[PF_IDX["games_since_return"]]),
                float(pf[PF_IDX["games_with_team"]]),
                float(pf[PF_IDX["pregame_total"]]),
                float(pf[PF_IDX["abs_spread"]]),
                float(pf[PF_IDX["team_implied_pts"]]),
                float(pf[PF_IDX["is_home"]]),
                float(pf[PF_IDX["is_b2b"]]),
                float(pf[PF_IDX["n_prior_games"]]),
            ])
            ym_l.append(won)
            d_l.append(s_to_id[r["slate"]])
            ps_l.append(ps_vocab.setdefault((r["pid"], k), len(ps_vocab)))
            p_l.append(p_vocab.setdefault(r["pid"], len(p_vocab)))
            ask_l.append(ask)
            bid_l.append(bid)
            fask_l.append(fask)
            fbidv_l.append(fbidv)
            ts_l.append(ets)

    Xm = np.asarray(Xm_l, dtype=np.float32)
    ym = np.asarray(ym_l, dtype=np.int8)
    da = np.asarray(d_l, dtype=np.int32)
    psa = np.asarray(ps_l, dtype=np.int32)
    pa = np.asarray(p_l, dtype=np.int32)
    aska = np.asarray(ask_l, dtype=np.int16)
    bida = np.asarray(bid_l, dtype=np.int16)
    faska = np.asarray(fask_l, dtype=np.int16)
    fbidva = np.asarray(fbidv_l, dtype=np.int16)
    tsa = np.asarray(ts_l, dtype=np.int64)
    init_all = logit(np.clip(Xm[:, 6], 1e-4, 1.0 - 1e-4)).astype(np.float32)

    # Expanding Walk-Forward across 5 chronological blocks (blocks 2..5 = 75% of all slates strictly OOS!)
    uniq_d = np.unique(da)
    blocks = np.array_split(uniq_d, 5)
    wf_mask = np.zeros(len(Xm), dtype=bool)
    wf_prob = np.zeros(len(Xm), dtype=np.float64)
    last_model: Optional[lgb.Booster] = None

    for bi in range(1, len(blocks)):
        past_d = np.concatenate(blocks[:bi])
        te_d = blocks[bi]
        # Last 20% of past_d for early stopping
        va_cut = max(1, int(len(past_d) * 0.80))
        tr_m = np.isin(da, past_d[:va_cut])
        va_m = np.isin(da, past_d[va_cut:])
        te_m = np.isin(da, te_d)
        if int(tr_m.sum()) < 200 or int(va_m.sum()) < 50 or int(te_m.sum()) == 0:
            continue
        dtr = lgb.Dataset(Xm[tr_m], label=ym[tr_m], init_score=init_all[tr_m], feature_name=SHOCK_FEATURES)
        dva = lgb.Dataset(Xm[va_m], label=ym[va_m], init_score=init_all[va_m], feature_name=SHOCK_FEATURES, reference=dtr)
        m = lgb.train(
            {
                "objective": "binary",
                "metric": "binary_logloss",
                "learning_rate": 0.015,
                "num_leaves": 15,
                "min_child_samples": 60,
                "subsample": 0.8,
                "subsample_freq": 1,
                "colsample_bytree": 0.65,
                "reg_alpha": 3.0,
                "reg_lambda": 25.0,
                "extra_trees": True,
                "n_jobs": -1,
                "verbose": -1,
                "seed": 42 + bi,
            },
            dtr,
            num_boost_round=1200,
            valid_sets=[dva],
            callbacks=[lgb.early_stopping(50, verbose=False)],
        )
        wf_prob[te_m] = expit(init_all[te_m] + m.predict(Xm[te_m], raw_score=True))
        wf_mask |= te_m
        last_model = m

    out_dir.mkdir(parents=True, exist_ok=True)
    if last_model is not None:
        last_model.save_model(str(out_dir / "props_lineup_shock.lgb"))

    wf_summary: dict[str, Any] = {}
    if int(wf_mask.sum()) >= 50:
        pm_te = Xm[wf_mask, 6].astype(np.float64)
        p_te = wf_prob[wf_mask]
        y_te = ym[wf_mask].astype(np.float64)
        y_te_i = ym[wf_mask]
        d_te = da[wf_mask]
        ps_te = psa[wf_mask]
        p_id_te = pa[wf_mask]
        ask_te = aska[wf_mask]
        bid_te = bida[wf_mask]
        fask_te = faska[wf_mask]
        fbidv_te = fbidva[wf_mask]
        ts_te = tsa[wf_mask]
        ci_b = _date_bootstrap_ci((p_te - y_te) ** 2 - (pm_te - y_te) ** 2, d_te, metric="mean")

        gains = last_model.feature_importance("gain") if last_model else []
        gtot = float(sum(gains)) or 1.0
        top_f = [{"feature": fn, "gain_pct": round(float(g) / gtot * 100.0, 2)} for fn, g in sorted(zip(SHOCK_FEATURES, gains), key=lambda x: -x[1])[:10]]

        wf_summary = {
            "n_oos_quotes": int(wf_mask.sum()),
            "n_oos_slates": int(len(np.unique(d_te))),
            "kalshi_mid_brier": round(_brier(pm_te, y_te), 5),
            "shock_ml_brier": round(_brier(p_te, y_te), 5),
            "ml_minus_mid_ci95": [round(ci_b[0], 5), round(ci_b[1], 5)],
            "kalshi_mid_ll": round(_logloss(pm_te, y_te), 5),
            "shock_ml_ll": round(_logloss(p_te, y_te), 5),
            "taker_1per_pstat_ev10": eval_props_taker(p_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=1.0),
            "taker_1per_pstat_ev20": eval_props_taker(p_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=2.0),
            "taker_1per_pstat_ev30": eval_props_taker(p_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=3.0),
            "taker_1per_pstat_ev20_slip1c": eval_props_taker(p_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=2.0, extra_slip_cents=1.0),
            "taker_1per_player_ev20": eval_props_taker(p_te, ask_te, y_te_i, d_te, p_id_te, ts_te, min_ev_cents=2.0),
            "taker_1per_player_ev20_slip1c": eval_props_taker(p_te, ask_te, y_te_i, d_te, p_id_te, ts_te, min_ev_cents=2.0, extra_slip_cents=1.0),
            "maker_imp1_ev15_swept": eval_props_maker(p_te, pm_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.5, min_mid_edge_cents=1.0),
            "maker_imp1_ev15_strict": eval_props_maker(p_te, pm_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="strict", min_ev_cents=1.5, min_mid_edge_cents=1.0),
            "top_features": top_f,
        }

    meta = {
        "version": "props_v2_lineup_shock",
        "slates": len(all_slates),
        "date_range": [all_slates[0], all_slates[-1]],
        "raw_lineup_shock": raw_report,
        "raw_combined_0.8_by_stat": by_stat_raw,
        "raw_promo_0.8_by_month": by_month_promo80,
        "raw_combined_0.8_by_month": by_month_comb80,
        "raw_combined_0.8_by_kalshi_reaction": by_market_reaction,
        "walk_forward_shock_ml": wf_summary,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / "props_lineup_shock_meta.json").write_text(json.dumps(meta, indent=2))
    print("\n=== PROPS v2 LINEUP-SHOCK FULL-SEASON VERIFICATION & WALK-FORWARD ML ===")
    print(json.dumps(meta, indent=2), flush=True)
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Full-season Lineup-Shock verification and walk-forward ML trainer")
    parser.add_argument("--db", type=Path, default=DEFAULT_PROPS_DB)
    parser.add_argument("--out", type=Path, default=PROPS_ARTIFACTS_DIR)
    args = parser.parse_args()
    train_and_verify_lineup_shock(db_path=args.db, out_dir=args.out)


if __name__ == "__main__":
    main()
