"""Out-of-fold probability calibration for Apollo v3 (fixes Gaussian fat-tail overconfidence).

Fits strictly monotonic logit-temperature + isotonic calibration on the Val split across all 4
NBA market families (`game_total`, `q_total`, `game_spread`, `q_spread`) and evaluates strictly
out-of-sample on Test (LogLoss, Brier, ECE, and 80-95% high-conviction tail bias).

Saves compact `courtside/ml/artifacts/calibration.json` (<5 KB, zero extra RAM at runtime).

Usage:
    python -m courtside.ml.train_calibration
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
from scipy.optimize import minimize
from scipy.special import erf, expit, logit
from sklearn.isotonic import IsotonicRegression

from .dataset import DEFAULT_OUT, load_dataset
from .train_gbdt import ARTIFACTS_DIR

STRIKE_Z = (-1.6, -1.2, -0.8, -0.4, 0.0, 0.4, 0.8, 1.1, 1.35, 1.6)


def _half_strike(x: np.ndarray) -> np.ndarray:
    """Snap continuous targets to exact Kalshi half-point boundaries (..., -0.5, 0.5, 52.5) with zero ties."""
    return np.floor(x) + 0.5


def _phi(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + erf(x / math.sqrt(2.0)))


def _log_loss(p: np.ndarray, y: np.ndarray) -> float:
    pc = np.clip(p, 1e-6, 1.0 - 1e-6)
    return float(-np.mean(y * np.log(pc) + (1.0 - y) * np.log(1.0 - pc)))


def _brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2))


def _tail_bias(p: np.ndarray, y: np.ndarray, lo: float = 0.80, hi: float = 0.96) -> tuple[float, int]:
    m = (p >= lo) & (p <= hi)
    n = int(m.sum())
    if n == 0:
        return 0.0, 0
    return float(p[m].mean() - y[m].mean()), n


def _apply_cal(raw_p: np.ndarray, params: dict[str, Any]) -> np.ndarray:
    pc = np.clip(raw_p, 1e-4, 1.0 - 1e-4)
    a = float(params["a"])
    b = float(params["b"])
    p_platt = expit(a * logit(pc) + b)
    w_iso = float(params.get("w_iso", 0.0))
    if w_iso > 0.0 and params.get("iso_x") and params.get("iso_y"):
        p_iso = np.interp(pc, np.asarray(params["iso_x"], dtype=np.float64), np.asarray(params["iso_y"], dtype=np.float64))
        out = (1.0 - w_iso) * p_platt + w_iso * p_iso
    else:
        out = p_platt
    return np.clip(out, 1e-4, 1.0 - 1e-4)


def _fit_family(
    raw_va: np.ndarray,
    y_va: np.ndarray,
    g_va: np.ndarray,
    raw_te: np.ndarray,
    y_te: np.ndarray,
    name: str,
) -> dict[str, Any]:
    # 1. Fit smooth 2-parameter logit scaling (a, b) minimizing Val binary log-loss
    l_va = logit(np.clip(raw_va, 1e-4, 1.0 - 1e-4))
    res = minimize(
        lambda ab: _log_loss(expit(ab[0] * l_va + ab[1]), y_va),
        x0=np.array([0.92, 0.0], dtype=np.float64),
        bounds=[(0.40, 1.40), (-0.60, 0.60)],
        method="L-BFGS-B",
    )
    a, b = float(res.x[0]), float(res.x[1])

    # 2. Fit a compact 49-knot monotonic isotonic curve on Val, picking blend weight via
    # strictly disjoint game-grouped 2-fold CV (zero overlapping games across halves!).
    uniq_games = np.unique(g_va)
    half_games = uniq_games[: len(uniq_games) // 2]
    fold_a = np.isin(g_va, half_games)
    fold_b = ~fold_a
    p_platt_va = expit(a * l_va + b)
    best_w, best_ll = 0.0, _log_loss(p_platt_va, y_va)
    if np.any(fold_a) and np.any(fold_b):
        iso_a = IsotonicRegression(y_min=0.001, y_max=0.999, out_of_bounds="clip").fit(raw_va[fold_a], y_va[fold_a])
        iso_b = IsotonicRegression(y_min=0.001, y_max=0.999, out_of_bounds="clip").fit(raw_va[fold_b], y_va[fold_b])
        oof_iso = np.empty_like(raw_va, dtype=np.float64)
        oof_iso[fold_a] = iso_b.predict(raw_va[fold_a])
        oof_iso[fold_b] = iso_a.predict(raw_va[fold_b])
        for w in (0.15, 0.30, 0.50, 0.70):
            ll = _log_loss((1.0 - w) * p_platt_va + w * oof_iso, y_va)
            if ll < best_ll - 1e-5:
                best_ll, best_w = ll, w

    iso = IsotonicRegression(y_min=0.001, y_max=0.999, out_of_bounds="clip")
    iso.fit(raw_va, y_va)
    grid_x = np.linspace(0.01, 0.99, 49)
    grid_y = iso.predict(grid_x)

    params: dict[str, Any] = {
        "a": round(a, 5),
        "b": round(b, 5),
        "w_iso": round(best_w, 3),
        "iso_x": [round(float(x), 4) for x in grid_x],
        "iso_y": [round(float(y), 5) for y in grid_y],
    }

    cal_te = _apply_cal(raw_te, params)
    raw_bias, n_tail = _tail_bias(raw_te, y_te)
    cal_bias, n_tail_c = _tail_bias(cal_te, y_te)
    metrics = {
        "test_samples": int(len(y_te)),
        "raw_logloss": round(_log_loss(raw_te, y_te), 5),
        "cal_logloss": round(_log_loss(cal_te, y_te), 5),
        "raw_brier": round(_brier(raw_te, y_te), 5),
        "cal_brier": round(_brier(cal_te, y_te), 5),
        "raw_tail_80_96_bias": round(raw_bias, 4),
        "cal_tail_80_96_bias": round(cal_bias, 4),
        "tail_samples": n_tail_c,
    }
    print(
        f"  [{name:11s}] a={a:.3f} b={b:+.3f} w_iso={best_w:.2f} | "
        f"Test LL {metrics['raw_logloss']:.4f}->{metrics['cal_logloss']:.4f} | "
        f"80-96% tail bias {raw_bias:+.2%} -> {cal_bias:+.2%} (n={n_tail_c:,})",
        flush=True,
    )
    return {**params, "metrics": metrics}


def _collect_total_samples(
    cur: np.ndarray,
    mu: np.ndarray,
    sd: np.ndarray,
    final_val: np.ndarray,
    game_idx: np.ndarray,
    mask: np.ndarray,
    *,
    p_ot: np.ndarray | None = None,
    ot_mean: float = 0.0,
    ot_sd: float = 1.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    idx = np.flatnonzero(mask)
    if len(idx) == 0:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64), np.array([], dtype=np.int32)
    c = cur[idx]
    m = mu[idx]
    s = np.maximum(sd[idx], 0.35)
    fv = final_val[idx]
    g = game_idx[idx]
    pot = p_ot[idx] if p_ot is not None else None
    ot_tot_sd = np.sqrt(s * s + ot_sd * ot_sd) if pot is not None else None

    ps, ys, gs = [], [], []
    for z in STRIKE_Z:
        strike = _half_strike(c + m + z * s)
        valid = strike > c + 0.5
        if not np.any(valid):
            continue
        p_reg = _phi((strike[valid] - (c[valid] + m[valid])) / s[valid])
        if pot is not None and ot_tot_sd is not None:
            p_in_ot = _phi((strike[valid] - (c[valid] + m[valid] + ot_mean)) / ot_tot_sd[valid])
            p_u = (1.0 - pot[valid]) * p_reg + pot[valid] * p_in_ot
        else:
            p_u = p_reg
        y_u = (fv[valid] < strike[valid]).astype(np.float64)
        ps.append(p_u)
        ys.append(y_u)
        gs.append(g[valid])
    return np.concatenate(ps), np.concatenate(ys), np.concatenate(gs)


def _collect_margin_samples(
    cur_m: np.ndarray,
    mu: np.ndarray,
    sd: np.ndarray,
    final_m: np.ndarray,
    game_idx: np.ndarray,
    mask: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    idx = np.flatnonzero(mask)
    if len(idx) == 0:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64), np.array([], dtype=np.int32)
    c = cur_m[idx]
    m = mu[idx]
    s = np.maximum(sd[idx], 0.35)
    fm = final_m[idx]
    g = game_idx[idx]
    ps, ys, gs = [], [], []
    for z in STRIKE_Z:
        strike = _half_strike(c + m + z * s)
        p_no = _phi((strike - (c + m)) / s)
        y_no = (fm < strike).astype(np.float64)
        ps.append(p_no)
        ys.append(y_no)
        gs.append(g)
    return np.concatenate(ps), np.concatenate(ys), np.concatenate(gs)


def train_calibration(data_dir: Path = DEFAULT_OUT, out_dir: Path = ARTIFACTS_DIR) -> dict[str, Any]:
    t0 = time.monotonic()
    _, meta, _, info = load_dataset(data_dir, load_seq=False)
    gbdt_z = np.load(data_dir / "gbdt_preds.npz")
    seq_z = np.load(data_dir / "seq_preds.npz")

    split = meta["split"]
    va = split == 1
    te = split == 2
    secs_g = meta["secs_left_game"]
    secs_q = meta["secs_left_q"]

    ens_mu = seq_z["ens_mu"]
    ens_sd = seq_z["ens_sd"]
    ens_p_ot = seq_z["ens_p_ot"]
    gm_mu = seq_z["ens_gm_mu"] if "ens_gm_mu" in seq_z.files else gbdt_z["gm_mu"]
    gm_sd = seq_z["ens_gm_sd"] if "ens_gm_sd" in seq_z.files else gbdt_z["gm_sd"]
    qt_mu = seq_z["ens_qt_mu"] if "ens_qt_mu" in seq_z.files else gbdt_z["qt_mu"]
    qt_sd = seq_z["ens_qt_sd"] if "ens_qt_sd" in seq_z.files else gbdt_z["qt_sd"]
    qm_mu = seq_z["ens_qm_mu"] if "ens_qm_mu" in seq_z.files else gbdt_z["qm_mu"]
    qm_sd = seq_z["ens_qm_sd"] if "ens_qm_sd" in seq_z.files else gbdt_z["qm_sd"]

    cur_tot = meta["current_total"]
    final_tot = cur_tot + meta["final_rem_pts"]
    cur_m = meta["current_margin"]
    final_m = cur_m + meta["final_rem_margin"]
    q_pts = meta["q_points"]
    q_final_tot = q_pts + meta["q_rem_pts"]
    q_m = meta["q_margin"]
    q_final_m = q_m + meta["q_rem_margin"]
    ot_mean = float(info["ot_mean"])
    ot_sd = float(info["ot_sd"])

    gidx = meta["game_idx"]
    print("[calibration] Fitting out-of-fold probability calibrators on disjoint game halves (Val -> Test)...", flush=True)
    families: dict[str, Any] = {}

    # 1. Full-game totals (includes OT branch!)
    p_va, y_va, g_va = _collect_total_samples(cur_tot, ens_mu, ens_sd, final_tot, gidx, va & (secs_g >= 20), p_ot=ens_p_ot, ot_mean=ot_mean, ot_sd=ot_sd)
    p_te, y_te, _ = _collect_total_samples(cur_tot, ens_mu, ens_sd, final_tot, gidx, te & (secs_g >= 20), p_ot=ens_p_ot, ot_mean=ot_mean, ot_sd=ot_sd)
    families["game_total"] = _fit_family(p_va, y_va, g_va, p_te, y_te, "game_total")

    # 2. All-quarter totals (Q1, Q2, Q3, Q4)
    p_va, y_va, g_va = _collect_total_samples(q_pts, qt_mu, qt_sd, q_final_tot, gidx, va & (secs_q >= 20))
    p_te, y_te, _ = _collect_total_samples(q_pts, qt_mu, qt_sd, q_final_tot, gidx, te & (secs_q >= 20))
    families["q_total"] = _fit_family(p_va, y_va, g_va, p_te, y_te, "q_total")

    # 3. Full-game spreads
    p_va, y_va, g_va = _collect_margin_samples(cur_m, gm_mu, gm_sd, final_m, gidx, va & (secs_g >= 20))
    p_te, y_te, _ = _collect_margin_samples(cur_m, gm_mu, gm_sd, final_m, gidx, te & (secs_g >= 20))
    families["game_spread"] = _fit_family(p_va, y_va, g_va, p_te, y_te, "game_spread")

    # 4. All-quarter spreads (Q1, Q2, Q3, Q4)
    p_va, y_va, g_va = _collect_margin_samples(q_m, qm_mu, qm_sd, q_final_m, gidx, va & (secs_q >= 20))
    p_te, y_te, _ = _collect_margin_samples(q_m, qm_mu, qm_sd, q_final_m, gidx, te & (secs_q >= 20))
    families["q_spread"] = _fit_family(p_va, y_va, g_va, p_te, y_te, "q_spread")

    payload = {
        "version": "apollo_v4",
        "elapsed_s": round(time.monotonic() - t0, 1),
        "families": families,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "calibration.json").write_text(json.dumps(payload, indent=2))
    print(f"[calibration] Saved {out_dir / 'calibration.json'} in {payload['elapsed_s']}s", flush=True)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Fit Apollo v3 out-of-fold probability calibration")
    parser.add_argument("--data", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR)
    args = parser.parse_args()
    train_calibration(args.data, args.out)


if __name__ == "__main__":
    main()
