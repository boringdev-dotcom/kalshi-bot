"""35-slate Zero-Leakage Walk-Forward Deep-Dive Audit for Pre-Game NBA Player Prop Niches.

Tests whether the `injury_return` (-0.00315 Brier) and `KXNBAAST` (-0.00041 Brier) anomalies found in
Props v1 survive:
  1. 5x larger sample: ALL 35 chronological Kalshi slates (Nov 25 - Jan 1) strictly OUT-OF-SAMPLE for
     Stage 1 (trained strictly on games BEFORE 2026-11-25!).
  2. Strict T-5m pre-tip quotes (when official NBA starting lineups & inactive lists are 100% locked!).
  3. Zero-lineup ablation (`pure_no_lineup`: zeroes out `is_starter`, `starter_promo`, `missing_team_*`)
     to prove whether the edge is pure injury-return mispricing vs. lineup-timing signal.
  4. Separate OVER (YES) vs UNDER (NO) splits, 5 weekly blocks for stability, +1c slippage stress,
     and slate-clustered 95% bootstrap confidence intervals.

Usage:
    uv run python -m courtside.props.audit_niches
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
from scipy.optimize import minimize
from scipy.special import expit, logit

from .collect_props import DEFAULT_PROPS_DB
from .train_props import (
    PF_IDX,
    PLAYER_FEATURE_NAMES,
    STAT_CODE,
    STAT_KINDS,
    PlayerHistoryState,
    _brier,
    _date_bootstrap_ci,
    _fit_reg,
    _logloss,
    _phi,
    _taker_fee_cents,
    eval_props_maker,
    eval_props_taker,
)


def _quote_at_lead(candles: list[list[Any]], game_start_ts: int, lead_s: int = 300) -> Optional[dict[str, Any]]:
    """Extract strictly PRE-GAME liquid quote near `game_start_ts - lead_s` (default T-5m locked lineups!)."""
    target_ts = game_start_ts - lead_s
    # Latest liquid candle in [start_ts - 1800, start_ts - 60] closest to target_ts
    entry_c = None
    for c in candles:
        ts = int(c[0])
        if ts > game_start_ts - 60:
            break
        if ts >= game_start_ts - 2400 and 1 <= c[1] <= c[2] <= 99 and (c[2] - c[1]) <= 6:
            entry_c = c
            if ts >= target_ts:
                break
    if entry_c is None:
        return None
    ets, yb, ya, _ = entry_c
    fut_pre = [c for c in candles if ets < int(c[0]) <= game_start_ts - 60]
    return {"entry_ts": int(ets), "yb": int(yb), "ya": int(ya), "fut_pre": fut_pre}


def _zero_lineup_features(X: np.ndarray) -> np.ndarray:
    """Ablation copy that removes ALL same-game lineup/DNP info (100% pure pre-lineup history + Vegas)."""
    X2 = X.copy()
    for col in (
        "is_starter",
        "starter_promo",
        "missing_team_mins",
        "missing_team_pts",
        "missing_team_reb",
        "missing_team_ast",
        "missing_team_tpa",
    ):
        X2[:, PF_IDX[col]] = 0.0
    return X2


def _fit_stage1_before(
    X: np.ndarray,
    mins: np.ndarray,
    stats: dict[str, np.ndarray],
    slates: np.ndarray,
    cutoff_ymd: str,
) -> tuple[np.ndarray, dict[str, np.ndarray], dict[str, np.ndarray]]:
    """Train Stage-1 minutes & per-stat (mu, sd) STRICTLY on games with `slate < cutoff_ymd`."""
    pre_m = slates < cutoff_ymd
    pre_dates = sorted(set(slates[pre_m].tolist()))
    # Last 15% of pre-Kalshi dates used strictly for early stopping & sd_scale calibration
    va_cut = pre_dates[int(len(pre_dates) * 0.85)]
    tr_m = slates < va_cut
    va_m = (slates >= va_cut) & pre_m

    mins_m = _fit_reg(X[tr_m], mins[tr_m], X[va_m], mins[va_m], PLAYER_FEATURE_NAMES, seed=42)
    pred_mins = np.clip(mins_m.predict(X), 1.0, 46.0)
    X_aug = np.column_stack([X, pred_mins.astype(np.float32)])
    aug_names = PLAYER_FEATURE_NAMES + ["pred_mins"]

    pred_mu: dict[str, np.ndarray] = {}
    pred_sd: dict[str, np.ndarray] = {}
    for k in STAT_KINDS:
        yk = stats[k]
        base_k = pred_mins * X[:, PF_IDX[f"{k}_p36_40g"]] / 36.0
        res_k = yk - base_k
        mu_m = _fit_reg(X_aug[tr_m], res_k[tr_m], X_aug[va_m], res_k[va_m], aug_names, seed=142)
        mu_all = np.maximum(0.0, base_k + mu_m.predict(X_aug))
        lres_tr = np.log(np.maximum(np.abs(yk[tr_m] - mu_all[tr_m]), 0.35))
        lres_va = np.log(np.maximum(np.abs(yk[va_m] - mu_all[va_m]), 0.35))
        sd_m = _fit_reg(X_aug[tr_m], lres_tr, X_aug[va_m], lres_va, aug_names, seed=242)
        raw_sd_va = np.clip(np.exp(sd_m.predict(X_aug[va_m])), 0.4, 25.0)
        sc = float(np.clip(np.sqrt(np.mean(((yk[va_m] - mu_all[va_m]) / raw_sd_va) ** 2)), 0.5, 3.0))
        pred_mu[k] = mu_all
        pred_sd[k] = np.clip(np.exp(sd_m.predict(X_aug)) * sc, 0.4, 25.0)
    return pred_mins, pred_mu, pred_sd


def _fit_logit_blend(p_mid: np.ndarray, p_core: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """Fit 2-parameter calibrated blend: `logit(p) = (1-w)*logit(mid) + w*logit(core) + b` on past slates."""
    lm = logit(np.clip(p_mid, 1e-4, 1.0 - 1e-4))
    lc = logit(np.clip(p_core, 1e-4, 1.0 - 1e-4))
    yf = y.astype(np.float64)

    def loss(theta: np.ndarray) -> float:
        w, b = float(theta[0]), float(theta[1])
        p = np.clip(expit((1.0 - w) * lm + w * lc + b), 1e-6, 1.0 - 1e-6)
        return float(-np.mean(yf * np.log(p) + (1.0 - yf) * np.log(1.0 - p))) + 1e-3 * (w * w + b * b)

    res = minimize(loss, x0=np.array([0.2, 0.0]), bounds=[(-0.5, 1.0), (-0.5, 0.5)], method="L-BFGS-B")
    return float(res.x[0]), float(res.x[1])


def _apply_logit_blend(p_mid: np.ndarray, p_core: np.ndarray, w: float, b: float) -> np.ndarray:
    lm = logit(np.clip(p_mid, 1e-4, 1.0 - 1e-4))
    lc = logit(np.clip(p_core, 1e-4, 1.0 - 1e-4))
    return expit((1.0 - w) * lm + w * lc + b)


def run_niche_audit(db_path: Path = DEFAULT_PROPS_DB, lead_s: int = 300) -> dict[str, Any]:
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
    quotes: list[dict[str, Any]] = []
    prop_dates_set: set[str] = set()

    for g_idx, g in enumerate(games):
        eid = g["espn_id"]
        s_ymd = g["slate_ymd"]
        start_ts = int(g["start_ts"])
        pre_tot = float(g["pregame_total"]) if g["pregame_total"] is not None else 224.0
        pre_sp = float(g["pregame_spread"]) if g["pregame_spread"] is not None else 0.0
        g_players = players_by_game.get(eid) or []
        if not g_players:
            continue

        # STRICT starter-only missing_team (>= 24 min/g avg) to eliminate bench DNP-CD noise!
        missing_by_team: dict[str, dict[str, float]] = defaultdict(lambda: {"mins": 0.0, "pts": 0.0, "reb": 0.0, "ast": 0.0, "tpa": 0.0})
        for p in g_players:
            if p["dnp"] or p["mins"] <= 0.0:
                av = state.player_recent_avgs(p["player_id"])
                if av["mins"] >= 24.0:
                    mt = missing_by_team[p["team"]]
                    for k in mt:
                        mt[k] += av[k]

        p_idx_by_norm: dict[str, tuple[int, dict[str, Any]]] = {}
        g_props = props_by_game.get(eid) or []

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
                p_idx_by_norm[p["norm_name"]] = (row_i, p)

            for pm in g_props:
                hit = p_idx_by_norm.get(pm["norm_name"])
                if hit is None:
                    continue
                row_i, p = hit
                q = _quote_at_lead(pm["candles"], start_ts, lead_s=lead_s)
                if q is None:
                    continue
                prop_dates_set.add(s_ymd)
                for is_yes, bid, ask, won in (
                    (1, q["yb"], q["ya"], 1 if pm["result"] == "yes" else 0),
                    (0, 100 - q["ya"], 100 - q["yb"], 1 if pm["result"] == "no" else 0),
                ):
                    if bid <= 0 or ask >= 100 or ask < bid or (ask - bid) > 6 or not (10 <= ask <= 95):
                        continue
                    fut_min_ask, fut_min_bid_vol = 100, 100
                    for fc in q["fut_pre"]:
                        fb = fc[1] if is_yes else (100 - fc[2])
                        fa = fc[2] if is_yes else (100 - fc[1])
                        fv = float(fc[3])
                        if 0 < fb <= fa < 100:
                            fut_min_ask = min(fut_min_ask, fa)
                            if fv > 0:
                                fut_min_bid_vol = min(fut_min_bid_vol, fb)
                    quotes.append({
                        "row_i": row_i, "slate": s_ymd, "pid": p["player_id"],
                        "stat": pm["stat_kind"], "strike": float(pm["strike"]),
                        "is_yes": is_yes, "bid": bid, "ask": ask,
                        "mid_p": 0.5 * (bid + ask) / 100.0, "entry_ts": q["entry_ts"],
                        "fask": fut_min_ask, "fbidv": fut_min_bid_vol, "won": won,
                    })

        state.update_after_game(start_ts, g_players)

    X_full = np.asarray(p_X, dtype=np.float32)
    X_pure = _zero_lineup_features(X_full)
    mins_a = np.asarray(p_mins, dtype=np.float32)
    stats_a = {k: np.asarray(v, dtype=np.float32) for k, v in p_stats.items()}
    slates_a = np.asarray(p_slate)

    prop_dates = sorted(prop_dates_set)
    first_prop_date = prop_dates[0]
    date_to_id = {d: i for i, d in enumerate(prop_dates)}
    print(f"[audit] Training Stage-1 STRICTLY BEFORE {first_prop_date} ({int((slates_a < first_prop_date).sum()):,} pre-Kalshi player-games)...", flush=True)
    _, mu_full, sd_full = _fit_stage1_before(X_full, mins_a, stats_a, slates_a, first_prop_date)
    _, mu_pure, sd_pure = _fit_stage1_before(X_pure, mins_a, stats_a, slates_a, first_prop_date)

    # Assemble arrays for ALL 35 untouched Kalshi OOS slates!
    n_q = len(quotes)
    p_mid = np.zeros(n_q)
    p_c_full = np.zeros(n_q)
    p_c_pure = np.zeros(n_q)
    y_a = np.zeros(n_q, dtype=np.int8)
    ask_a = np.zeros(n_q, dtype=np.int16)
    bid_a = np.zeros(n_q, dtype=np.int16)
    fask_a = np.zeros(n_q, dtype=np.int16)
    fbidv_a = np.zeros(n_q, dtype=np.int16)
    d_a = np.zeros(n_q, dtype=np.int32)
    ps_a = np.zeros(n_q, dtype=np.int32)
    ts_a = np.zeros(n_q, dtype=np.int64)
    yes_a = np.zeros(n_q, dtype=np.int8)
    stat_a = np.zeros(n_q, dtype=np.int8)
    gsr_a = np.zeros(n_q, dtype=np.float32)
    miss_g_a = np.zeros(n_q, dtype=np.float32)
    promo_a = np.zeros(n_q, dtype=np.float32)
    blow_a = np.zeros(n_q, dtype=np.float32)

    ps_vocab: dict[tuple[str, str], int] = {}
    for i, q in enumerate(quotes):
        ri, k, st = q["row_i"], q["stat"], q["strike"]
        iy = q["is_yes"]
        pf_yes = min(max(1.0 - _phi((st - mu_full[k][ri]) / max(sd_full[k][ri], 0.4)), 0.001), 0.999)
        pp_yes = min(max(1.0 - _phi((st - mu_pure[k][ri]) / max(sd_pure[k][ri], 0.4)), 0.001), 0.999)
        p_c_full[i] = pf_yes if iy else (1.0 - pf_yes)
        p_c_pure[i] = pp_yes if iy else (1.0 - pp_yes)
        p_mid[i] = q["mid_p"]
        y_a[i] = q["won"]
        ask_a[i] = q["ask"]
        bid_a[i] = q["bid"]
        fask_a[i] = q["fask"]
        fbidv_a[i] = q["fbidv"]
        d_a[i] = date_to_id[q["slate"]]
        ps_a[i] = ps_vocab.setdefault((q["pid"], k), len(ps_vocab))
        ts_a[i] = q["entry_ts"]
        yes_a[i] = iy
        stat_a[i] = STAT_CODE[k]
        gsr_a[i] = X_full[ri, PF_IDX["games_since_return"]]
        miss_g_a[i] = X_full[ri, PF_IDX["team_games_missed"]]
        promo_a[i] = X_full[ri, PF_IDX["starter_promo"]]
        blow_a[i] = X_full[ri, PF_IDX["abs_spread"]]

    cohorts = {
        "ALL_35_SLATES": np.ones(n_q, dtype=bool),
        "injury_return_all (gsr<=2)": gsr_a <= 2.0,
        "injury_return_g1 (gsr==0)": gsr_a == 0.0,
        "injury_missed_5g (miss>=5)": miss_g_a >= 5.0,
        "KXNBAAST_all": stat_a == STAT_CODE["ast"],
        "starter_promo": promo_a >= 0.5,
        "blowout_10plus": blow_a >= 10.0,
    }

    report: dict[str, Any] = {"lead_s": lead_s, "slates": len(prop_dates), "date_range": [prop_dates[0], prop_dates[-1]], "cohorts": {}}

    for cname, mask in cohorts.items():
        if int(mask.sum()) < 40:
            continue
        yf = y_a[mask].astype(np.float64)
        pm = p_mid[mask]
        pcf = p_c_full[mask]
        pcp = p_c_pure[mask]
        dm = d_a[mask]

        ci_full = _date_bootstrap_ci((pcf - yf) ** 2 - (pm - yf) ** 2, dm, metric="mean")
        ci_pure = _date_bootstrap_ci((pcp - yf) ** 2 - (pm - yf) ** 2, dm, metric="mean")

        # Raw YES vs NO bias
        ym_m = mask & (yes_a == 1)
        nm_m = mask & (yes_a == 0)
        yes_bias = round(float(np.mean(y_a[ym_m]) - np.mean(p_mid[ym_m])) * 100.0, 2) if int(ym_m.sum()) else 0.0
        no_bias = round(float(np.mean(y_a[nm_m]) - np.mean(p_mid[nm_m])) * 100.0, 2) if int(nm_m.sum()) else 0.0

        # Expanding walk-forward 2-param calibrated logit blend across 4 weekly blocks (slates 7..35 = 28 OOS slates!)
        wf_mask = np.zeros(n_q, dtype=bool)
        wf_prob_full = np.zeros(n_q)
        wf_prob_pure = np.zeros(n_q)
        wf_weights = []
        blocks = np.array_split(np.arange(len(prop_dates)), 5)
        for bi in range(1, len(blocks)):
            tr_d_set = set(np.concatenate(blocks[:bi]).tolist())
            te_d_set = set(blocks[bi].tolist())
            m_tr = mask & np.isin(d_a, list(tr_d_set))
            m_te = mask & np.isin(d_a, list(te_d_set))
            if int(m_tr.sum()) < 30 or int(m_te.sum()) == 0:
                continue
            wf, bf = _fit_logit_blend(p_mid[m_tr], p_c_full[m_tr], y_a[m_tr])
            wp, bp = _fit_logit_blend(p_mid[m_tr], p_c_pure[m_tr], y_a[m_tr])
            wf_weights.append({"block": bi + 1, "w_full": round(wf, 3), "b_full": round(bf, 3), "w_pure": round(wp, 3)})
            wf_prob_full[m_te] = _apply_logit_blend(p_mid[m_te], p_c_full[m_te], wf, bf)
            wf_prob_pure[m_te] = _apply_logit_blend(p_mid[m_te], p_c_pure[m_te], wp, bp)
            wf_mask |= m_te

        wf_res = {}
        if int(wf_mask.sum()) >= 30:
            wf_y = y_a[wf_mask].astype(np.float64)
            wf_ci_f = _date_bootstrap_ci((wf_prob_full[wf_mask] - wf_y) ** 2 - (p_mid[wf_mask] - wf_y) ** 2, d_a[wf_mask], metric="mean")
            wf_ci_p = _date_bootstrap_ci((wf_prob_pure[wf_mask] - wf_y) ** 2 - (p_mid[wf_mask] - wf_y) ** 2, d_a[wf_mask], metric="mean")
            wf_res = {
                "n_wf_quotes": int(wf_mask.sum()),
                "weights_by_week": wf_weights,
                "mid_brier": round(_brier(p_mid[wf_mask], wf_y), 5),
                "blend_full_brier": round(_brier(wf_prob_full[wf_mask], wf_y), 5),
                "blend_full_ci95": [round(wf_ci_f[0], 5), round(wf_ci_f[1], 5)],
                "blend_pure_brier": round(_brier(wf_prob_pure[wf_mask], wf_y), 5),
                "blend_pure_ci95": [round(wf_ci_p[0], 5), round(wf_ci_p[1], 5)],
                "taker_blend_full_ev10": eval_props_taker(wf_prob_full[wf_mask], ask_a[wf_mask], y_a[wf_mask], d_a[wf_mask], ps_a[wf_mask], ts_a[wf_mask], min_ev_cents=1.0),
                "taker_blend_full_ev20": eval_props_taker(wf_prob_full[wf_mask], ask_a[wf_mask], y_a[wf_mask], d_a[wf_mask], ps_a[wf_mask], ts_a[wf_mask], min_ev_cents=2.0),
                "taker_blend_full_ev10_slip1c": eval_props_taker(wf_prob_full[wf_mask], ask_a[wf_mask], y_a[wf_mask], d_a[wf_mask], ps_a[wf_mask], ts_a[wf_mask], min_ev_cents=1.0, extra_slip_cents=1.0),
                "taker_blend_pure_ev10": eval_props_taker(wf_prob_pure[wf_mask], ask_a[wf_mask], y_a[wf_mask], d_a[wf_mask], ps_a[wf_mask], ts_a[wf_mask], min_ev_cents=1.0),
                "maker_blend_full_swept": eval_props_maker(wf_prob_full[wf_mask], p_mid[wf_mask], bid_a[wf_mask], ask_a[wf_mask], fask_a[wf_mask], fbidv_a[wf_mask], y_a[wf_mask], d_a[wf_mask], ps_a[wf_mask], mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5),
                "maker_blend_full_strict": eval_props_maker(wf_prob_full[wf_mask], p_mid[wf_mask], bid_a[wf_mask], ask_a[wf_mask], fask_a[wf_mask], fbidv_a[wf_mask], y_a[wf_mask], d_a[wf_mask], ps_a[wf_mask], mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5),
            }

        # Direct Core Taker P&L across ALL 35 slates (YES only, NO only, Both)
        m_yes = mask & (yes_a == 1)
        m_no = mask & (yes_a == 0)
        report["cohorts"][cname] = {
            "n_quotes_35d": int(mask.sum()),
            "mid_brier": round(_brier(pm, yf), 5),
            "core_full_brier": round(_brier(pcf, yf), 5),
            "core_full_minus_mid_ci95": [round(ci_full[0], 5), round(ci_full[1], 5)],
            "core_pure_brier": round(_brier(pcp, yf), 5),
            "core_pure_minus_mid_ci95": [round(ci_pure[0], 5), round(ci_pure[1], 5)],
            "raw_yes_bias_cents": yes_bias,
            "raw_no_bias_cents": no_bias,
            "core_full_taker_ev20": eval_props_taker(pcf, ask_a[mask], y_a[mask], dm, ps_a[mask], ts_a[mask], min_ev_cents=2.0),
            "core_full_taker_ev40": eval_props_taker(pcf, ask_a[mask], y_a[mask], dm, ps_a[mask], ts_a[mask], min_ev_cents=4.0),
            "core_full_taker_ev40_YES": eval_props_taker(p_c_full[m_yes], ask_a[m_yes], y_a[m_yes], d_a[m_yes], ps_a[m_yes], ts_a[m_yes], min_ev_cents=4.0) if int(m_yes.sum()) else {},
            "core_full_taker_ev40_NO": eval_props_taker(p_c_full[m_no], ask_a[m_no], y_a[m_no], d_a[m_no], ps_a[m_no], ts_a[m_no], min_ev_cents=4.0) if int(m_no.sum()) else {},
            "core_pure_taker_ev40": eval_props_taker(pcp, ask_a[mask], y_a[mask], dm, ps_a[mask], ts_a[mask], min_ev_cents=4.0),
            "walk_forward_28d": wf_res,
        }

    report["elapsed_s"] = round(time.monotonic() - t0, 1)
    print("\n=== 35-SLATE ZERO-LEAKAGE NICHE AUDIT (T-5m LOCKED PRE-TIP) ===")
    print(json.dumps(report, indent=2), flush=True)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="35-slate zero-leakage walk-forward niche audit for Pre-Game NBA Props")
    parser.add_argument("--db", type=Path, default=DEFAULT_PROPS_DB)
    parser.add_argument("--lead-s", type=int, default=300, help="Seconds before tip-off for quote snapshot (default: 300 = T-5m)")
    args = parser.parse_args()
    run_niche_audit(db_path=args.db, lead_s=args.lead_s)


if __name__ == "__main__":
    main()
