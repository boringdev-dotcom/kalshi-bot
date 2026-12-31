"""Train the Watch (Hold vs. Sell) Counterfactual Exit Policy.

Mirrors the owner's real workflow:
  1. Pick a favorite in the 82%-93% win-probability band (game totals, spreads, Q1-Q4 totals/spreads)
  2. Watch it tick-by-tick through the rest of the game/quarter
  3. At each checkpoint, compare:
       - Selling now at the realistic market bid (accounting for Kalshi taker fee & bid/ask spread)
       - Holding to settlement
  4. Learn a calibrated Watch Exit model anchored to `logit(1 - p_now)` predicting:
       - `p_loss_if_held`: true probability the bet loses given trajectory rebound/momentum + game-flow patterns + sequence burst danger
       - Optimal Hold/Sell thresholds tuned strictly on Val to maximize net P&L, high Sell precision (avoiding shakeouts), and loser save rate

Usage:
    python -m courtside.ml.train_watch
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
from scipy.special import expit, logit

from ..model.totals import distribution
from .dataset import DEFAULT_OUT, load_dataset
from .features import FEATURE_INDEX
from .train_gbdt import ARTIFACTS_DIR

WATCH_FEATURE_NAMES: list[str] = [
    "p_now",
    "p_entry",
    "p_from_entry",
    "p_drop_prev",
    "p_drop_3step",
    "p_min_so_far",
    "bid_prob",
    "bid_minus_p_now",
    "bid_minus_p_entry",
    "secs_left_seg",
    "seg_frac_left",
    "abs_margin",
    "in_bonus_count",
    "bonus_secs_exposure",
    "pace_accel_3m",
    "pts_last_3m",
    "abs_run_5m",
    "three_luck",
    "close_late_intensity",
    "p_ot_now",
    "burst_prob",
    "is_total",
    "is_quarter",
    "is_under",
    # Trajectory rebound, market edge & whistle/tempo/shooting-heat shakeout guards
    "p_rebound_from_min",
    "p_drop_frac",
    "bid_edge_raw",
    "log_secs_left",
    "pts_last_1m",
    "pts_last_5m",
    "fta_last_5m",
    "fouls_last_3m",
    "drought_secs",
    "margin_z",
    "abs_margin_delta_3m",
    "starters_total_on",
    "blowout_garbage_score",
    "poss_rate_last_5m",
    "pts_per_shot_last_5m",
    "three_luck_last_5m",
    "period",
    # Apollo v4 lineup/star-drop signals (diagnoses Q2/Q4 bench swings)
    "lineup_net_diff",
    "home_lineup_vs_starters",
    "away_lineup_vs_starters",
]

MIN_EXIT_BID_CENTS = 35  # Matches universal production 35c Watch floor


def _load_calibrator(out_dir: Path) -> dict[str, Any]:
    path = out_dir / "calibration.json"
    if not path.exists():
        return {}
    try:
        return (json.loads(path.read_text())).get("families") or {}
    except Exception:
        return {}


def _cal_p(raw_p: float, family: str, cal: dict[str, Any]) -> float:
    params = cal.get(family)
    if not params:
        return raw_p
    pc = min(max(raw_p, 1e-4), 1.0 - 1e-4)
    p_platt = float(expit(float(params["a"]) * float(logit(pc)) + float(params["b"])))
    w_iso = float(params.get("w_iso", 0.0))
    if w_iso > 0.0 and params.get("iso_x") and params.get("iso_y"):
        p_iso = float(np.interp(pc, params["iso_x"], params["iso_y"]))
        out = (1.0 - w_iso) * p_platt + w_iso * p_iso
    else:
        out = p_platt
    return min(max(out, 1e-4), 1.0 - 1e-4)


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _game_total_p_under(current: float, reg_mu: float, reg_sd: float, p_ot: float, ot_mean: float, ot_sd: float, strike: float) -> float:
    if current > strike:
        return 0.0
    p_reg = _phi((strike - (current + reg_mu)) / max(reg_sd, 0.35))
    ot_total_sd = math.sqrt(reg_sd * reg_sd + ot_sd * ot_sd)
    p_in_ot = _phi((strike - (current + reg_mu + ot_mean)) / max(ot_total_sd, 0.35))
    return (1.0 - p_ot) * p_reg + p_ot * p_in_ot


def _half_strike(x: float) -> float:
    """Exact Kalshi half-point boundary (..., -0.5, 0.5, 52.5) with zero integer ties."""
    return math.floor(x) + 0.5


def _baseline_game_p_under(total: float, secs_left: float, margin: float, period: int, pregame: float, strike: float) -> float:
    d = distribution(total=total, secs_left=secs_left, margin=abs(margin), period=period, pregame_total=pregame)
    return d.p_under(strike)


def _baseline_q_total_p_under(q_pts: float, secs_q: float, pregame: float, strike: float) -> float:
    if q_pts > strike:
        return 0.0
    rem_mu = (secs_q / 2880.0) * pregame
    rem_sd = max(0.35, 9.5 * math.sqrt(max(secs_q, 1.0) / 720.0))
    return _phi((strike - (q_pts + rem_mu)) / rem_sd)


def _baseline_margin_p_no(cur_m: float, secs_left: float, seg_len: float, pre_spread: float, strike: float) -> float:
    rem_mu = (-pre_spread / 2880.0) * secs_left
    base_sd = 7.5 if seg_len <= 800.0 else 12.0
    rem_sd = max(0.35, base_sd * math.sqrt(max(secs_left, 1.0) / seg_len))
    return _phi((strike - (cur_m + rem_mu)) / rem_sd)


def _sim_bid_cents(p_market: float) -> int:
    """Realistic Kalshi bid in cents (2c half-spread around fair market probability, clamped 1..98)."""
    return max(1, min(98, int(round(p_market * 100.0 - 2.0))))


def _build_watch_trajectories(
    X: np.ndarray,
    meta: dict[str, np.ndarray],
    ens_mu: np.ndarray,
    ens_sd: np.ndarray,
    ens_p_ot: np.ndarray,
    burst_prob: np.ndarray,
    gm_mu: np.ndarray,
    gm_sd: np.ndarray,
    qt_mu: np.ndarray,
    qt_sd: np.ndarray,
    qm_mu: np.ndarray,
    qm_sd: np.ndarray,
    ot_mean: float,
    ot_sd: float,
    cal: dict[str, Any] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Generate realistic historical watched-bet trajectories across ALL 4 families & BOTH sides.

    Covers Q1-Q4 totals (Over & Under), Q1-Q4 spreads (YES & NO), Q3-Q4 full-game totals (Over & Under),
    and Q3-Q4 full-game spreads (YES & NO) with exact `.5` Kalshi strikes and noisy analytical+model bids.

    Returns (W_X, y_lost, sell_edge_cents, split_arr, bet_id_arr, bid_cents_arr, seg_code_arr, fam_code_arr)
    """
    cal = cal or {}
    rng = np.random.default_rng(77)
    gidx = meta["game_idx"]
    split = meta["split"]
    period = meta["period"]
    secs_g = meta["secs_left_game"]
    secs_q = meta["secs_left_q"]
    cur_tot = meta["current_total"]
    cur_m = meta["current_margin"]
    pre_tot = meta["pregame_total"]
    pre_sp = meta["pregame_spread"]
    final_tot = cur_tot + meta["final_rem_pts"]
    final_m = cur_m + meta["final_rem_margin"]
    q_pts = meta["q_points"]
    q_final_tot = q_pts + meta["q_rem_pts"]
    q_m = meta["q_margin"]
    q_final_m = q_m + meta["q_rem_margin"]

    idx_bonus = FEATURE_INDEX["in_bonus_count"]
    idx_bexp = FEATURE_INDEX["bonus_secs_exposure"]
    idx_accel = FEATURE_INDEX["pace_accel_3m"]
    idx_pts3 = FEATURE_INDEX["pts_last_3m"]
    idx_run = FEATURE_INDEX["abs_run_5m"]
    idx_3l = FEATURE_INDEX["three_luck"]
    idx_cli = FEATURE_INDEX["close_late_intensity"]
    idx_pts1 = FEATURE_INDEX["pts_last_1m"]
    idx_pts5 = FEATURE_INDEX["pts_last_5m"]
    idx_fta5 = FEATURE_INDEX["fta_last_5m"]
    idx_fl3 = FEATURE_INDEX["fouls_last_3m"]
    idx_drg = FEATURE_INDEX["drought_secs"]
    idx_mz = FEATURE_INDEX["margin_z"]
    idx_amd3 = FEATURE_INDEX["abs_margin_delta_3m"]
    idx_st = FEATURE_INDEX["starters_total_on"]
    idx_bg = FEATURE_INDEX["blowout_garbage_score"]
    idx_pr5 = FEATURE_INDEX["poss_rate_last_5m"]
    idx_pps5 = FEATURE_INDEX["pts_per_shot_last_5m"]
    idx_3l5 = FEATURE_INDEX["three_luck_last_5m"]
    has_v4_lineup = X.shape[1] >= 90
    idx_lnd = FEATURE_INDEX["lineup_net_diff"]
    idx_hls = FEATURE_INDEX["home_lineup_vs_starters"]
    idx_als = FEATURE_INDEX["away_lineup_vs_starters"]

    starts = np.flatnonzero(np.concatenate(([True], gidx[1:] != gidx[:-1])))
    ends = np.concatenate((starts[1:], [len(gidx)]))

    rows: list[list[float]] = []
    y_lost: list[int] = []
    sell_adv: list[float] = []  # (bid - fee) - 100*won
    splits: list[int] = []
    bet_ids: list[int] = []
    bids: list[int] = []
    seg_codes: list[int] = []  # 0=FG, 1=Q1, 2=Q2, 3=Q3, 4=Q4
    fam_codes: list[int] = []  # 0=game_total, 1=q_total, 2=game_spread, 3=q_spread
    fam_map = {"game_total": 0, "q_total": 1, "game_spread": 2, "q_spread": 3}
    bet_counter = 0

    for a, b in zip(starts, ends):
        sp = int(split[a])
        # (entry_idx, end_idx, kind, is_under, strike, final_val, seg_code)
        entry_specs: list[tuple[int, int, str, bool, float, float, int]] = []

        q_indices_map = {q: [i for i in range(a, b) if int(period[i]) == q] for q in (1, 2, 3, 4)}
        q4_indices = q_indices_map[4]
        q3_indices = q_indices_map[3]

        # 1. ALL 4 QUARTERS (Q1-Q4): Totals (Over & Under) + Spreads (YES & NO)
        for q in (1, 2, 3, 4):
            qi = q_indices_map[q]
            if len(qi) < 8:
                continue
            q_end = qi[-1] + 1
            for frac, z in ((0.25, 1.05), (0.45, 0.70), (0.35, -0.95)):
                ei_q = qi[int(len(qi) * frac)]
                if secs_q[ei_q] < 150.0:
                    continue
                q_mu = float(q_pts[ei_q] + qt_mu[ei_q])
                is_u = z > 0
                q_strike = _half_strike(q_mu + z * float(qt_sd[ei_q]))
                if q_strike > q_pts[ei_q] + 1.5:
                    entry_specs.append((ei_q, q_end, "q_total", is_u, q_strike, float(q_final_tot[ei_q]), q))

            # Quarter spreads: BOTH NO (is_under=True, q_margin < strike) and YES (is_under=False, q_margin > strike)
            for frac, z in ((0.30, 1.05), (0.45, -1.05)):
                ei_qs = qi[int(len(qi) * frac)]
                if secs_q[ei_qs] < 150.0:
                    continue
                qm_proj = float(q_m[ei_qs] + qm_mu[ei_qs])
                is_no = z > 0
                qs_strike = _half_strike(qm_proj + z * float(qm_sd[ei_qs]))
                entry_specs.append((ei_qs, q_end, "q_spread", is_no, qs_strike, float(q_final_m[ei_qs]), q))

        # 2. Full-Game Totals (Q3 & Q4 entries, Overs & Unders)
        if len(q3_indices) >= 6:
            for frac, z in ((0.40, 1.10), (0.50, -1.00)):
                ei3 = q3_indices[int(len(q3_indices) * frac)]
                mu_tot = float(cur_tot[ei3] + ens_mu[ei3])
                is_u = z > 0
                strike = _half_strike(mu_tot + z * float(ens_sd[ei3]))
                if strike > cur_tot[ei3] + 2.0:
                    entry_specs.append((ei3, b, "game_total", is_u, strike, float(final_tot[ei3]), 0))
        if len(q4_indices) >= 10:
            for frac, z in ((0.15, 1.15), (0.40, 0.80), (0.25, -0.95)):
                ei = q4_indices[int(len(q4_indices) * frac)]
                if secs_g[ei] < 180.0:
                    continue
                mu_tot = float(cur_tot[ei] + ens_mu[ei])
                is_u = z > 0
                strike = _half_strike(mu_tot + z * float(ens_sd[ei]))
                if strike > cur_tot[ei] + 2.0:
                    entry_specs.append((ei, b, "game_total", is_u, strike, float(final_tot[ei]), 0))

        # 3. Full-Game Spreads (Q3 & Q4 entries, BOTH NO and YES)
        if len(q3_indices) >= 5 and len(q4_indices) >= 8:
            ei_s3 = q3_indices[len(q3_indices) // 2]
            m_mu3 = float(cur_m[ei_s3] + gm_mu[ei_s3])
            for z in (1.05, -1.05):
                sp_strike = _half_strike(m_mu3 + z * float(gm_sd[ei_s3]))
                entry_specs.append((ei_s3, b, "game_spread", z > 0, sp_strike, float(final_m[ei_s3]), 0))
            ei_s4 = q4_indices[len(q4_indices) // 4]
            m_mu4 = float(cur_m[ei_s4] + gm_mu[ei_s4])
            sp_strike_no = _half_strike(m_mu4 + 1.10 * float(gm_sd[ei_s4]))
            entry_specs.append((ei_s4, b, "game_spread", True, sp_strike_no, float(final_m[ei_s4]), 0))

        for ei, end_idx, kind, is_under, strike, final_val, seg_code in entry_specs:
            won = (final_val < strike) if is_under else (final_val > strike)

            p_hist: list[float] = []
            bid_hist: list[int] = []
            for j in range(ei, end_idx):
                if kind == "game_total":
                    p_u_raw = _game_total_p_under(cur_tot[j], ens_mu[j], ens_sd[j], ens_p_ot[j], ot_mean, ot_sd, strike)
                    p_u = _cal_p(p_u_raw, "game_total", cal)
                    p_now = p_u if is_under else (1.0 - p_u)
                    p_base_u = _baseline_game_p_under(cur_tot[j], secs_g[j], cur_m[j], int(period[j]), pre_tot[j], strike)
                    p_base = p_base_u if is_under else (1.0 - p_base_u)
                elif kind == "q_total":
                    if q_pts[j] > strike:
                        p_u = 0.0
                    else:
                        p_u_raw = _phi((strike - (q_pts[j] + qt_mu[j])) / max(qt_sd[j], 0.35))
                        p_u = _cal_p(p_u_raw, "q_total", cal)
                    p_now = p_u if is_under else (1.0 - p_u)
                    p_base_u = _baseline_q_total_p_under(float(q_pts[j]), float(secs_q[j]), float(pre_tot[j]), strike)
                    p_base = p_base_u if is_under else (1.0 - p_base_u)
                elif kind == "q_spread":
                    p_no_raw = _phi((strike - (q_m[j] + qm_mu[j])) / max(qm_sd[j], 0.35))
                    p_no_v = _cal_p(p_no_raw, "q_spread", cal)
                    p_now = p_no_v if is_under else (1.0 - p_no_v)
                    p_base_no = _baseline_margin_p_no(float(q_m[j]), float(secs_q[j]), 720.0, float(pre_sp[j]), strike)
                    p_base = p_base_no if is_under else (1.0 - p_base_no)
                else:  # game_spread (NO = final_margin < strike, YES = final_margin > strike)
                    p_no_raw = _phi((strike - (cur_m[j] + gm_mu[j])) / max(gm_sd[j], 0.35))
                    p_no_v = _cal_p(p_no_raw, "game_spread", cal)
                    p_now = p_no_v if is_under else (1.0 - p_no_v)
                    p_base_no = _baseline_margin_p_no(float(cur_m[j]), float(secs_g[j]), 2880.0, float(pre_sp[j]), strike)
                    p_base = p_base_no if is_under else (1.0 - p_base_no)

                # Realistic market bid: 50/50 blend of analytical baseline & Apollo + small quote noise
                noise = float(rng.normal(0.0, 0.015))
                p_mkt = min(max(0.5 * p_base + 0.5 * p_now + noise, 0.01), 0.99)
                p_hist.append(p_now)
                bid_hist.append(_sim_bid_cents(p_mkt))

            if len(p_hist) < 4:
                continue
            p_entry = p_hist[0]
            if not (0.55 <= p_entry <= 0.95):
                continue

            bet_counter += 1
            p_min = p_entry
            is_total_f = 1.0 if kind in ("game_total", "q_total") else 0.0
            is_q_f = 1.0 if kind in ("q_total", "q_spread") else 0.0
            is_u_f = 1.0 if is_under else 0.0
            seg_len = 720.0 if is_q_f else 2880.0
            fcode = fam_map[kind]

            for k in range(1, len(p_hist)):
                j = ei + k
                p_now = p_hist[k]
                p_prev = p_hist[k - 1]
                p_3 = p_hist[max(0, k - 3)]
                if p_now < p_min:
                    p_min = p_now
                bid = bid_hist[k]
                if bid < 3:
                    continue
                secs_seg = float(secs_q[j] if is_q_f else secs_g[j])
                if secs_seg < 15.0:
                    continue
                fee_c = 7.0 * (bid / 100.0) * (1.0 - bid / 100.0)
                sell_val = bid - fee_c
                hold_val = 100.0 if won else 0.0
                bid_edge_raw = sell_val / 100.0 - p_now

                rows.append([
                    p_now,
                    p_entry,
                    p_now - p_entry,
                    p_prev - p_now,
                    p_3 - p_now,
                    p_min,
                    bid / 100.0,
                    bid / 100.0 - p_now,
                    bid / 100.0 - p_entry,
                    secs_seg,
                    secs_seg / seg_len,
                    abs(float(cur_m[j])),
                    float(X[j, idx_bonus]),
                    float(X[j, idx_bexp]),
                    float(X[j, idx_accel]),
                    float(X[j, idx_pts3]),
                    float(X[j, idx_run]),
                    float(X[j, idx_3l]),
                    float(X[j, idx_cli]),
                    float(ens_p_ot[j]),
                    float(burst_prob[j]),
                    is_total_f,
                    is_q_f,
                    is_u_f,
                    p_now - p_min,
                    (p_entry - p_now) / max(1.0 - p_now, 0.02),
                    bid_edge_raw,
                    math.log(max(secs_seg, 15.0)),
                    float(X[j, idx_pts1]),
                    float(X[j, idx_pts5]),
                    float(X[j, idx_fta5]),
                    float(X[j, idx_fl3]),
                    float(X[j, idx_drg]),
                    float(X[j, idx_mz]),
                    float(X[j, idx_amd3]),
                    float(X[j, idx_st]),
                    float(X[j, idx_bg]),
                    float(X[j, idx_pr5]),
                    float(X[j, idx_pps5]),
                    float(X[j, idx_3l5]),
                    float(period[j]),
                    float(X[j, idx_lnd]) if has_v4_lineup else 0.0,
                    float(X[j, idx_hls]) if has_v4_lineup else 0.0,
                    float(X[j, idx_als]) if has_v4_lineup else 0.0,
                ])
                y_lost.append(0 if won else 1)
                sell_adv.append(sell_val - hold_val)
                splits.append(sp)
                bet_ids.append(bet_counter)
                bids.append(bid)
                seg_codes.append(seg_code)
                fam_codes.append(fcode)

    return (
        np.asarray(rows, dtype=np.float32),
        np.asarray(y_lost, dtype=np.int8),
        np.asarray(sell_adv, dtype=np.float32),
        np.asarray(splits, dtype=np.int8),
        np.asarray(bet_ids, dtype=np.int32),
        np.asarray(bids, dtype=np.int16),
        np.asarray(seg_codes, dtype=np.int8),
        np.asarray(fam_codes, dtype=np.int8),
    )


def _simulate_watch_policy(
    p_loss_pred: np.ndarray,
    bid_cents: np.ndarray,
    y_lost: np.ndarray,
    bet_ids: np.ndarray,
    p_entry_arr: np.ndarray,
    *,
    edge_cents: float,
    min_loss_prob: float,
    confirm_steps: int = 2,
) -> dict[str, Any]:
    """Evaluate a Watch Hold/Sell threshold on a set of bets (at most one exit per bet!)."""
    starts = np.flatnonzero(np.concatenate(([True], bet_ids[1:] != bet_ids[:-1])))
    ends = np.concatenate((starts[1:], [len(bet_ids)]))

    n_bets = len(starts)
    wins_hold = 0
    exits = 0
    saved = 0
    shaken = 0
    pnl_hold = 0.0
    pnl_watch = 0.0

    for a, b in zip(starts, ends):
        lost = int(y_lost[a])
        entry_c = int(round(p_entry_arr[a] * 100.0))
        entry_fee = 7.0 * (entry_c / 100.0) * (1.0 - entry_c / 100.0)
        cost = entry_c + entry_fee
        hold_ret = (0.0 if lost else 100.0) - cost
        pnl_hold += hold_ret
        if not lost:
            wins_hold += 1

        sold_ret = None
        streak = 0
        for i in range(a, b):
            bid = float(bid_cents[i])
            if bid < MIN_EXIT_BID_CENTS:
                streak = 0
                continue
            fee_c = 7.0 * (bid / 100.0) * (1.0 - bid / 100.0)
            p_win_est = 1.0 - float(p_loss_pred[i])
            if float(p_loss_pred[i]) >= min_loss_prob and (bid - fee_c) >= p_win_est * 100.0 + edge_cents:
                streak += 1
                if streak >= confirm_steps:
                    sold_ret = (bid - fee_c) - cost
                    break
            else:
                streak = 0

        if sold_ret is not None:
            exits += 1
            pnl_watch += sold_ret
            if lost:
                saved += 1
            else:
                shaken += 1
        else:
            pnl_watch += hold_ret

    losers = n_bets - wins_hold
    correct_handled = (wins_hold - shaken) + saved
    return {
        "bets": n_bets,
        "base_win_rate": round(wins_hold / max(n_bets, 1), 4),
        "exits": exits,
        "saved": saved,
        "shaken_out": shaken,
        "sell_precision": round(saved / max(exits, 1), 4),
        "loser_save_rate": round(saved / max(losers, 1), 4),
        "handled_accuracy": round(correct_handled / max(n_bets, 1), 4),
        "pnl_hold_cents": round(pnl_hold, 1),
        "pnl_watch_cents": round(pnl_watch, 1),
        "pnl_gain_cents": round(pnl_watch - pnl_hold, 1),
    }


def train_watch_policy(data_dir: Path = DEFAULT_OUT, out_dir: Path = ARTIFACTS_DIR) -> dict[str, Any]:
    t0 = time.monotonic()
    X_mm, meta, _, info = load_dataset(data_dir, load_seq=False)
    X = np.asarray(X_mm, dtype=np.float32)
    gbdt_z = np.load(data_dir / "gbdt_preds.npz")
    seq_z = np.load(data_dir / "seq_preds.npz")

    gm_mu = seq_z["ens_gm_mu"] if "ens_gm_mu" in seq_z.files else gbdt_z["gm_mu"]
    gm_sd = seq_z["ens_gm_sd"] if "ens_gm_sd" in seq_z.files else gbdt_z["gm_sd"]
    qt_mu = seq_z["ens_qt_mu"] if "ens_qt_mu" in seq_z.files else gbdt_z["qt_mu"]
    qt_sd = seq_z["ens_qt_sd"] if "ens_qt_sd" in seq_z.files else gbdt_z["qt_sd"]
    qm_mu = seq_z["ens_qm_mu"] if "ens_qm_mu" in seq_z.files else gbdt_z["qm_mu"]
    qm_sd = seq_z["ens_qm_sd"] if "ens_qm_sd" in seq_z.files else gbdt_z["qm_sd"]

    cal = _load_calibrator(out_dir)
    print(f"[watch] Simulating Apollo v4 watched-bet trajectories across ALL 4 families & Q1-Q4 + FG (calibrated={bool(cal)})...", flush=True)
    W_X, y_lost, sell_adv, splits, bet_ids, bids, seg_codes, fam_codes = _build_watch_trajectories(
        X,
        meta,
        seq_z["ens_mu"],
        seq_z["ens_sd"],
        seq_z["ens_p_ot"],
        seq_z["burst_prob"],
        gm_mu,
        gm_sd,
        qt_mu,
        qt_sd,
        qm_mu,
        qm_sd,
        float(info["ot_mean"]),
        float(info["ot_sd"]),
        cal=cal,
    )

    tr = splits == 0
    va = splits == 1
    te = splits == 2
    print(f"[watch] Trajectories: train={tr.sum():,} val={va.sum():,} test={te.sum():,} steps (loss rate={y_lost[tr].mean():.3f})", flush=True)

    # Anchor Watch loss model to calibrated ensemble `logit(1 - p_now)` so trees learn pure trajectory/momentum/regime deviations
    init_tr = logit(np.clip(1.0 - W_X[tr, 0], 1e-4, 1.0 - 1e-4)).astype(np.float32)
    init_va = logit(np.clip(1.0 - W_X[va, 0], 1e-4, 1.0 - 1e-4)).astype(np.float32)
    init_te = logit(np.clip(1.0 - W_X[te, 0], 1e-4, 1.0 - 1e-4)).astype(np.float32)

    dtr = lgb.Dataset(W_X[tr], label=y_lost[tr], init_score=init_tr, feature_name=WATCH_FEATURE_NAMES)
    dva = lgb.Dataset(W_X[va], label=y_lost[va], init_score=init_va, feature_name=WATCH_FEATURE_NAMES, reference=dtr)
    model = lgb.train(
        {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.015,
            "num_leaves": 23,
            "min_child_samples": 500,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.55,
            "reg_alpha": 8.0,
            "reg_lambda": 60.0,
            "extra_trees": True,
            "n_jobs": -1,
            "verbose": -1,
            "seed": 77,
        },
        dtr,
        num_boost_round=2000,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(70, verbose=False)],
    )
    model.save_model(str(out_dir / "watch_loss.lgb"))

    p_loss_va = expit(init_va + model.predict(W_X[va], raw_score=True))
    p_loss_te = expit(init_te + model.predict(W_X[te], raw_score=True))

    # Tune direct auto-sell operating threshold strictly on Val for high P&L gain, high sell precision, and strong loser save rate
    best_direct = None
    best_score = -1e18
    for min_lp in (0.45, 0.48, 0.50, 0.52, 0.55, 0.60, 0.65):
        for edge_c in (1.5, 2.5, 3.5, 4.5, 5.5):
            for conf in (1, 2):
                res = _simulate_watch_policy(
                    p_loss_va, bids[va], y_lost[va], bet_ids[va], W_X[va, 1],
                    edge_cents=edge_c, min_loss_prob=min_lp, confirm_steps=conf,
                )
                score = (
                    res["pnl_gain_cents"]
                    + 5000.0 * (res["sell_precision"] - 0.62)
                    + 2500.0 * (res["loser_save_rate"] - 0.35)
                )
                if res["exits"] >= 50 and res["sell_precision"] >= 0.60 and score > best_score:
                    best_score = score
                    best_direct = {"min_loss_prob": min_lp, "edge_cents": edge_c, "confirm_steps": conf, "val": res}

    if best_direct is None:
        best_direct = {
            "min_loss_prob": 0.50,
            "edge_cents": 2.5,
            "confirm_steps": 1,
            "val": _simulate_watch_policy(
                p_loss_va, bids[va], y_lost[va], bet_ids[va], W_X[va, 1],
                edge_cents=2.5, min_loss_prob=0.50, confirm_steps=1,
            ),
        }

    test_res = _simulate_watch_policy(
        p_loss_te, bids[te], y_lost[te], bet_ids[te], W_X[te, 1],
        edge_cents=best_direct["edge_cents"],
        min_loss_prob=best_direct["min_loss_prob"],
        confirm_steps=best_direct["confirm_steps"],
    )

    by_segment: dict[str, Any] = {}
    for code, name in ((0, "FG"), (1, "Q1"), (2, "Q2"), (3, "Q3"), (4, "Q4")):
        m = te & (seg_codes == code)
        if int(m.sum()) == 0:
            continue
        m_rel = seg_codes[te] == code
        by_segment[name] = _simulate_watch_policy(
            p_loss_te[m_rel], bids[m], y_lost[m], bet_ids[m], W_X[m, 1],
            edge_cents=best_direct["edge_cents"],
            min_loss_prob=best_direct["min_loss_prob"],
            confirm_steps=best_direct["confirm_steps"],
        )

    by_family: dict[str, Any] = {}
    for code, name in ((0, "game_total"), (1, "q_total"), (2, "game_spread"), (3, "q_spread")):
        m = te & (fam_codes == code)
        if int(m.sum()) == 0:
            continue
        m_rel = fam_codes[te] == code
        by_family[name] = _simulate_watch_policy(
            p_loss_te[m_rel], bids[m], y_lost[m], bet_ids[m], W_X[m, 1],
            edge_cents=best_direct["edge_cents"],
            min_loss_prob=best_direct["min_loss_prob"],
            confirm_steps=best_direct["confirm_steps"],
        )

    out_meta = {
        "version": "apollo_v4",
        "feature_names": WATCH_FEATURE_NAMES,
        "anchored_to_p_now": True,
        "calibrated_inputs": bool(cal),
        "min_exit_bid_cents": MIN_EXIT_BID_CENTS,
        "direct_policy": {
            "min_loss_prob": best_direct["min_loss_prob"],
            "edge_cents": best_direct["edge_cents"],
            "confirm_steps": best_direct["confirm_steps"],
        },
        "wake_claude_loss_prob": round(max(0.30, best_direct["min_loss_prob"] - 0.20), 2),
        "val_metrics": best_direct["val"],
        "test_metrics": test_res,
        "test_by_segment": by_segment,
        "test_by_family": by_family,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / "watch_meta.json").write_text(json.dumps(out_meta, indent=2))
    print("[watch] Selected direct policy:", json.dumps(out_meta["direct_policy"]))
    print("[watch] Val metrics:", json.dumps(best_direct["val"], indent=2))
    print("[watch] Out-of-sample Test metrics:", json.dumps(test_res, indent=2))
    print("[watch] Out-of-sample Test by segment:", json.dumps(by_segment, indent=2))
    print("[watch] Out-of-sample Test by family:", json.dumps(by_family, indent=2), flush=True)
    return out_meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Watch Hold/Sell Counterfactual Exit Policy")
    parser.add_argument("--data", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR)
    args = parser.parse_args()
    train_watch_policy(args.data, args.out)


if __name__ == "__main__":
    main()
