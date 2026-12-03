"""Strict out-of-sample evaluation: Formula Baseline vs. LightGBM vs. Full Ensemble (LGB + PyTorch Seq).

Evaluates strictly on `split == 2` (unseen late 2025-26 + playoffs + 2026-27 games):
  1. Full-game totals (all quarters & Q4 specifically): RMSE, Log-Loss, Brier Score
  2. Overtime probability: Log-Loss & Brier Score
  3. High-confidence calibration (80-85%, 85-90%, 90-93%, 93-96%, 96%+)
  4. Show Favs Trap Filter: Formula 85-90% picks where Ensemble agrees vs. flags as trap
  5. Full-game spreads, Quarter totals & Quarter spreads vs. `quarters.py` baseline

Usage:
    python -m courtside.ml.evaluate
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from scipy.special import erf

from ..model.quarters import QUARTER_SHARE
from ..model.totals import (
    LATE_BASE,
    LATE_BOOST,
    LATE_EXTRA_SD,
    LATE_WINDOW,
    LINE_EXTRAS,
    MARGIN_VAR_PER_SEC,
    OT_MEAN as BASE_OT_MEAN,
    OT_SD as BASE_OT_SD,
    VAR_PER_SEC,
    distribution,
    p_close_at_late_window,
)
from .dataset import DEFAULT_OUT, load_dataset
from .train_gbdt import ARTIFACTS_DIR


def _phi(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + erf(x / math.sqrt(2.0)))


def _logloss(y: np.ndarray, p: np.ndarray) -> float:
    pc = np.clip(p, 1e-6, 1.0 - 1e-6)
    return float(-np.mean(y * np.log(pc) + (1.0 - y) * np.log(1.0 - pc)))


def _brier(y: np.ndarray, p: np.ndarray) -> float:
    return float(np.mean((y - p) ** 2))


def _model_p_under(cur: np.ndarray, mu: np.ndarray, sd: np.ndarray, p_ot: np.ndarray, ot_m: float, ot_s: float, strike: np.ndarray) -> np.ndarray:
    s = np.clip(sd, 0.35, 60.0)
    p_reg = _phi((strike - (cur + mu)) / s)
    ot_tot_sd = np.sqrt(s * s + ot_s * ot_s)
    p_in_ot = _phi((strike - (cur + mu + ot_m)) / ot_tot_sd)
    out = (1.0 - p_ot) * p_reg + p_ot * p_in_ot
    return np.where(cur > strike, 0.0, out)


def _baseline_totals_preds(meta: dict[str, np.ndarray], idx: np.ndarray, strikes: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Run the exact current `courtside/model/totals.py` formula on every test snapshot."""
    n = len(idx)
    means = np.zeros(n, dtype=np.float32)
    p_ots = np.zeros(n, dtype=np.float32)
    p_unders = np.zeros((n, strikes.shape[1]), dtype=np.float32)
    for k, i in enumerate(idx):
        d = distribution(
            total=float(meta["current_total"][i]),
            secs_left=float(meta["secs_left_game"][i]),
            margin=abs(float(meta["current_margin"][i])),
            period=int(meta["period"][i]),
            pregame_total=float(meta["pregame_total"][i]),
        )
        means[k] = d.mean - float(meta["current_total"][i])
        p_ots[k] = d.p_ot
        for j in range(strikes.shape[1]):
            p_unders[k, j] = d.p_under(float(strikes[k, j]))
    return means, p_ots, p_unders


def _baseline_quarter_preds(meta: dict[str, np.ndarray], idx: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Exact current `courtside/model/quarters.py` formula on every test snapshot."""
    n = len(idx)
    qt_mu = np.zeros(n, dtype=np.float32)
    qt_sd = np.zeros(n, dtype=np.float32)
    qm_mu = np.zeros(n, dtype=np.float32)
    qm_sd = np.zeros(n, dtype=np.float32)
    for k, i in enumerate(idx):
        q = int(meta["period"][i])
        secs_q = float(meta["secs_left_q"][i])
        secs_g = float(meta["secs_left_game"][i])
        pre = float(meta["pregame_total"][i])
        spread = float(meta["pregame_spread"][i])
        cur_tot = float(meta["current_total"][i])
        margin = abs(float(meta["current_margin"][i]))
        elapsed = 2880.0 - secs_g

        prior_rate = QUARTER_SHARE[q] * pre / 720.0
        if elapsed > 0:
            played = sum(QUARTER_SHARE[p] for p in range(1, q)) + QUARTER_SHARE[q] * (1.0 - secs_q / 720.0)
            exp_so_far = played * pre
            pace = cur_tot / exp_so_far if exp_so_far > 0 else 1.0
            w = elapsed / (elapsed + 10000.0)
            rate = prior_rate * (1.0 - w + w * pace)
        else:
            rate = prior_rate

        var = VAR_PER_SEC * secs_q
        rem = rate * secs_q
        if q == 4:
            closeness = p_close_at_late_window(margin, secs_g)
            late = min(secs_q, LATE_WINDOW)
            rem = rate * (secs_q - late) + rate * late * (1.0 + LATE_BASE + LATE_BOOST * closeness)
            var += closeness * (LATE_EXTRA_SD * late / LATE_WINDOW) ** 2

        qt_mu[k] = rem
        qt_sd[k] = max(math.sqrt(var), 0.35)
        qm_mu[k] = (-spread / 2880.0) * secs_q
        qm_sd[k] = max(math.sqrt(MARGIN_VAR_PER_SEC * secs_q), 0.35)
    return qt_mu, qt_sd, qm_mu, qm_sd


def evaluate(data_dir: Path = DEFAULT_OUT, art_dir: Path = ARTIFACTS_DIR) -> dict[str, Any]:
    _, meta, _, info = load_dataset(data_dir, load_seq=False)
    gbdt = np.load(data_dir / "gbdt_preds.npz")
    seq = np.load(data_dir / "seq_preds.npz")
    ot_m, ot_s = float(info["ot_mean"]), float(info["ot_sd"])

    te_idx = np.flatnonzero(meta["split"] == 2)
    q4_mask = meta["period"][te_idx] == 4
    cur_tot = meta["current_total"][te_idx]
    final_tot = cur_tot + meta["final_rem_pts"][te_idx]
    y_ot = meta["went_ot"][te_idx].astype(np.float32)

    # Evaluate across realistic Kalshi ladder offsets around expected total (-6, 0, +4, +8, +11, +14, +18 pts)
    offsets = np.array([-6.0, 0.0, 4.0, 8.0, 11.0, 14.0, 18.0], dtype=np.float32)
    base_center = cur_tot + (meta["secs_left_game"][te_idx] * meta["pregame_total"][te_idx] / 2880.0)
    strikes = np.round((base_center[:, None] + offsets[None, :]) * 2.0) / 2.0 + 0.5
    y_under = (final_tot[:, None] < strikes).astype(np.float32)

    base_rem_mu, base_p_ot, base_p_u = _baseline_totals_preds(meta, te_idx, strikes)

    gbdt_p_u = _model_p_under(
        cur_tot[:, None], gbdt["reg_mu"][te_idx, None], gbdt["reg_sd"][te_idx, None],
        gbdt["p_ot"][te_idx, None], ot_m, ot_s, strikes,
    )
    ens_p_u = _model_p_under(
        cur_tot[:, None], seq["ens_mu"][te_idx, None], seq["ens_sd"][te_idx, None],
        seq["ens_p_ot"][te_idx, None], ot_m, ot_s, strikes,
    )

    # Full-game totals metrics
    gbdt_exp_rem = gbdt["reg_mu"][te_idx] + gbdt["p_ot"][te_idx] * ot_m
    ens_exp_rem = seq["ens_mu"][te_idx] + seq["ens_p_ot"][te_idx] * ot_m
    y_fin_rem = meta["final_rem_pts"][te_idx]

    totals_report = {
        "all_quarters": {
            "baseline_rmse": round(float(np.sqrt(np.mean((y_fin_rem - base_rem_mu) ** 2))), 4),
            "gbdt_rmse": round(float(np.sqrt(np.mean((y_fin_rem - gbdt_exp_rem) ** 2))), 4),
            "ensemble_rmse": round(float(np.sqrt(np.mean((y_fin_rem - ens_exp_rem) ** 2))), 4),
            "baseline_logloss": round(_logloss(y_under, base_p_u), 5),
            "gbdt_logloss": round(_logloss(y_under, gbdt_p_u), 5),
            "ensemble_logloss": round(_logloss(y_under, ens_p_u), 5),
            "baseline_brier": round(_brier(y_under, base_p_u), 5),
            "gbdt_brier": round(_brier(y_under, gbdt_p_u), 5),
            "ensemble_brier": round(_brier(y_under, ens_p_u), 5),
        },
        "q4_only": {
            "baseline_rmse": round(float(np.sqrt(np.mean((y_fin_rem[q4_mask] - base_rem_mu[q4_mask]) ** 2))), 4),
            "gbdt_rmse": round(float(np.sqrt(np.mean((y_fin_rem[q4_mask] - gbdt_exp_rem[q4_mask]) ** 2))), 4),
            "ensemble_rmse": round(float(np.sqrt(np.mean((y_fin_rem[q4_mask] - ens_exp_rem[q4_mask]) ** 2))), 4),
            "baseline_logloss": round(_logloss(y_under[q4_mask], base_p_u[q4_mask]), 5),
            "gbdt_logloss": round(_logloss(y_under[q4_mask], gbdt_p_u[q4_mask]), 5),
            "ensemble_logloss": round(_logloss(y_under[q4_mask], ens_p_u[q4_mask]), 5),
            "baseline_brier": round(_brier(y_under[q4_mask], base_p_u[q4_mask]), 5),
            "gbdt_brier": round(_brier(y_under[q4_mask], gbdt_p_u[q4_mask]), 5),
            "ensemble_brier": round(_brier(y_under[q4_mask], ens_p_u[q4_mask]), 5),
        },
        "overtime": {
            "baseline_logloss": round(_logloss(y_ot, base_p_ot), 5),
            "gbdt_logloss": round(_logloss(y_ot, gbdt["p_ot"][te_idx]), 5),
            "ensemble_logloss": round(_logloss(y_ot, seq["ens_p_ot"][te_idx]), 5),
            "q4_baseline_logloss": round(_logloss(y_ot[q4_mask], base_p_ot[q4_mask]), 5),
            "q4_ensemble_logloss": round(_logloss(y_ot[q4_mask], seq["ens_p_ot"][te_idx][q4_mask]), 5),
        },
    }

    # High-confidence calibration table (Q4 unders — the exact Show Favs / Q4 Under zone)
    q4_y = y_under[q4_mask].ravel()
    q4_base = base_p_u[q4_mask].ravel()
    q4_ens = ens_p_u[q4_mask].ravel()
    cal_buckets = []
    for lo, hi, label in [(0.80, 0.85, "80-85%"), (0.85, 0.90, "85-90%"), (0.90, 0.93, "90-93%"), (0.93, 0.96, "93-96%"), (0.96, 1.01, "96%+")]:
        m_e = (q4_ens >= lo) & (q4_ens < hi)
        m_b = (q4_base >= lo) & (q4_base < hi)
        cal_buckets.append({
            "bucket": label,
            "ens_n": int(m_e.sum()),
            "ens_pred": round(float(q4_ens[m_e].mean()), 4) if m_e.any() else None,
            "ens_actual": round(float(q4_y[m_e].mean()), 4) if m_e.any() else None,
            "base_n": int(m_b.sum()),
            "base_pred": round(float(q4_base[m_b].mean()), 4) if m_b.any() else None,
            "base_actual": round(float(q4_y[m_b].mean()), 4) if m_b.any() else None,
        })

    # Show Favs Trap Filter test: take all Q4 spots where baseline formula prices 85-90%,
    # split by whether our Ensemble sees >= +3% edge (strong fav) vs <= -3% edge (trap!)
    in_fav = (q4_base >= 0.85) & (q4_base <= 0.90)
    strong_fav = in_fav & (q4_ens >= q4_base + 0.03)
    trap_fav = in_fav & (q4_ens <= q4_base - 0.03)
    high_conf_fav = in_fav & (q4_ens >= 0.93)
    fav_filter = {
        "baseline_85_90_all": {"n": int(in_fav.sum()), "actual_win_rate": round(float(q4_y[in_fav].mean()), 4) if in_fav.any() else None},
        "ensemble_strong_edge_plus3pct": {"n": int(strong_fav.sum()), "actual_win_rate": round(float(q4_y[strong_fav].mean()), 4) if strong_fav.any() else None},
        "ensemble_ultra_conf_93plus": {"n": int(high_conf_fav.sum()), "actual_win_rate": round(float(q4_y[high_conf_fav].mean()), 4) if high_conf_fav.any() else None},
        "ensemble_flagged_traps_minus3pct": {"n": int(trap_fav.sum()), "actual_win_rate": round(float(q4_y[trap_fav].mean()), 4) if trap_fav.any() else None},
    }

    # Quarter totals, quarter spreads, and full-game spreads
    b_qt_mu, b_qt_sd, b_qm_mu, b_qm_sd = _baseline_quarter_preds(meta, te_idx)
    y_qt = meta["q_rem_pts"][te_idx]
    y_qm = meta["q_rem_margin"][te_idx]
    y_gm = meta["final_rem_margin"][te_idx]
    b_gm_mu = (-meta["pregame_spread"][te_idx] / 2880.0) * meta["secs_left_game"][te_idx]
    b_gm_sd = np.maximum(np.sqrt(MARGIN_VAR_PER_SEC * meta["secs_left_game"][te_idx]), 0.35)

    # Evaluate strike logloss at offsets [-4, 0, +4, +7] for quarters & spreads
    q_off = np.array([-4.0, 0.0, 4.0, 7.0], dtype=np.float32)
    qt_strikes = b_qt_mu[:, None] + q_off[None, :]
    qt_y_u = (y_qt[:, None] < qt_strikes).astype(np.float32)
    qt_base_p = _phi((qt_strikes - b_qt_mu[:, None]) / b_qt_sd[:, None])
    qt_gbdt_p = _phi((qt_strikes - gbdt["qt_mu"][te_idx, None]) / gbdt["qt_sd"][te_idx, None])
    qt_ens_mu = seq["ens_qt_mu"][te_idx] if "ens_qt_mu" in seq.files else gbdt["qt_mu"][te_idx]
    qt_ens_sd = seq["ens_qt_sd"][te_idx] if "ens_qt_sd" in seq.files else gbdt["qt_sd"][te_idx]
    qt_ens_p = _phi((qt_strikes - qt_ens_mu[:, None]) / qt_ens_sd[:, None])

    qm_strikes = b_qm_mu[:, None] + q_off[None, :]
    qm_y_u = (y_qm[:, None] < qm_strikes).astype(np.float32)
    qm_base_p = _phi((qm_strikes - b_qm_mu[:, None]) / b_qm_sd[:, None])
    qm_gbdt_p = _phi((qm_strikes - gbdt["qm_mu"][te_idx, None]) / gbdt["qm_sd"][te_idx, None])
    qm_ens_mu = seq["ens_qm_mu"][te_idx] if "ens_qm_mu" in seq.files else gbdt["qm_mu"][te_idx]
    qm_ens_sd = seq["ens_qm_sd"][te_idx] if "ens_qm_sd" in seq.files else gbdt["qm_sd"][te_idx]
    qm_ens_p = _phi((qm_strikes - qm_ens_mu[:, None]) / qm_ens_sd[:, None])

    gm_strikes = b_gm_mu[:, None] + np.array([-8.0, -3.0, 3.0, 8.0], dtype=np.float32)[None, :]
    gm_y_u = (y_gm[:, None] < gm_strikes).astype(np.float32)
    gm_base_p = _phi((gm_strikes - b_gm_mu[:, None]) / b_gm_sd[:, None])
    gm_gbdt_p = _phi((gm_strikes - gbdt["gm_mu"][te_idx, None]) / gbdt["gm_sd"][te_idx, None])
    gm_ens_mu = seq["ens_gm_mu"][te_idx] if "ens_gm_mu" in seq.files else gbdt["gm_mu"][te_idx]
    gm_ens_sd = seq["ens_gm_sd"][te_idx] if "ens_gm_sd" in seq.files else gbdt["gm_sd"][te_idx]
    gm_ens_p = _phi((gm_strikes - gm_ens_mu[:, None]) / gm_ens_sd[:, None])

    other_markets = {
        "quarter_totals": {
            "baseline_rmse": round(float(np.sqrt(np.mean((y_qt - b_qt_mu) ** 2))), 4),
            "gbdt_rmse": round(float(np.sqrt(np.mean((y_qt - gbdt["qt_mu"][te_idx]) ** 2))), 4),
            "ensemble_rmse": round(float(np.sqrt(np.mean((y_qt - qt_ens_mu) ** 2))), 4),
            "baseline_logloss": round(_logloss(qt_y_u, qt_base_p), 5),
            "gbdt_logloss": round(_logloss(qt_y_u, qt_gbdt_p), 5),
            "ensemble_logloss": round(_logloss(qt_y_u, qt_ens_p), 5),
        },
        "quarter_spreads": {
            "baseline_rmse": round(float(np.sqrt(np.mean((y_qm - b_qm_mu) ** 2))), 4),
            "gbdt_rmse": round(float(np.sqrt(np.mean((y_qm - gbdt["qm_mu"][te_idx]) ** 2))), 4),
            "ensemble_rmse": round(float(np.sqrt(np.mean((y_qm - qm_ens_mu) ** 2))), 4),
            "baseline_logloss": round(_logloss(qm_y_u, qm_base_p), 5),
            "gbdt_logloss": round(_logloss(qm_y_u, qm_gbdt_p), 5),
            "ensemble_logloss": round(_logloss(qm_y_u, qm_ens_p), 5),
        },
        "game_spreads": {
            "baseline_rmse": round(float(np.sqrt(np.mean((y_gm - b_gm_mu) ** 2))), 4),
            "gbdt_rmse": round(float(np.sqrt(np.mean((y_gm - gbdt["gm_mu"][te_idx]) ** 2))), 4),
            "ensemble_rmse": round(float(np.sqrt(np.mean((y_gm - gm_ens_mu) ** 2))), 4),
            "baseline_logloss": round(_logloss(gm_y_u, gm_base_p), 5),
            "gbdt_logloss": round(_logloss(gm_y_u, gm_gbdt_p), 5),
            "ensemble_logloss": round(_logloss(gm_y_u, gm_ens_p), 5),
        },
    }

    report = {
        "test_snapshots": int(len(te_idx)),
        "test_games": int(len(np.unique(meta["game_idx"][te_idx]))),
        "totals": totals_report,
        "q4_calibration": cal_buckets,
        "show_favs_trap_filter": fav_filter,
        "other_markets": other_markets,
    }
    (art_dir / "eval_report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate trained NBA ML ensemble against formula baseline")
    parser.add_argument("--data", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--artifacts", type=Path, default=ARTIFACTS_DIR)
    args = parser.parse_args()
    evaluate(args.data, args.artifacts)


if __name__ == "__main__":
    main()
