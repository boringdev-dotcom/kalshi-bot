"""Train the Distributional LightGBM models for NBA full-game & quarter markets.

Models trained (all strictly on train split, early-stopped & calibrated on val split):
  1. reg_mean          - residual remaining regulation points (around physical baseline)
  2. reg_log_sd        - heteroscedastic log-SD learned on 5-fold game-grouped OOF errors
  3. p_ot              - calibrated overtime probability classifier
  4. game_margin_mean  - remaining full-game (home - away) margin
  5. game_margin_sd    - heteroscedastic log-SD for full-game margin
  6. q_tot_mean        - remaining current-quarter total points
  7. q_tot_log_sd      - heteroscedastic log-SD for current-quarter total
  8. q_margin_mean     - remaining current-quarter (home - away) margin
  9. q_margin_log_sd   - heteroscedastic log-SD for current-quarter margin

Also saves OOF & val/test predictions so `train_seq.py` and `train_watch.py` can stack
directly on top of LightGBM without any leakage.

Usage:
    python -m courtside.ml.train_gbdt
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
from scipy.optimize import minimize_scalar
from scipy.special import erf, expit, logit
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold

from .dataset import DEFAULT_OUT, load_dataset
from .features import FEATURE_INDEX, FEATURE_NAMES

ARTIFACTS_DIR = Path("courtside/ml/artifacts")

# Expected |Z| for standard normal is sqrt(2/pi) ~= 0.797885
HALF_NORMAL_MEAN = math.sqrt(2.0 / math.pi)


def _phi(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + erf(x / math.sqrt(2.0)))


def _fit_reg(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_va: np.ndarray,
    y_va: np.ndarray,
    *,
    num_leaves: int = 63,
    min_child_samples: int = 80,
    lr: float = 0.03,
    n_est: int = 2000,
    seed: int = 42,
) -> lgb.Booster:
    dtr = lgb.Dataset(X_tr, label=y_tr, feature_name=FEATURE_NAMES, free_raw_data=False)
    dva = lgb.Dataset(X_va, label=y_va, feature_name=FEATURE_NAMES, reference=dtr, free_raw_data=False)
    params = {
        "objective": "regression",
        "metric": "rmse",
        "learning_rate": lr,
        "num_leaves": num_leaves,
        "min_child_samples": min_child_samples,
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.8,
        "reg_alpha": 1.0,
        "reg_lambda": 5.0,
        "n_jobs": -1,
        "verbose": -1,
        "seed": seed,
    }
    return lgb.train(
        params,
        dtr,
        num_boost_round=n_est,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(60, verbose=False)],
    )


def _fit_cls(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_va: np.ndarray,
    y_va: np.ndarray,
    *,
    init_tr: np.ndarray | None = None,
    init_va: np.ndarray | None = None,
    num_leaves: int = 15,
    min_child_samples: int = 300,
    lr: float = 0.02,
    n_est: int = 1000,
    seed: int = 42,
) -> lgb.Booster:
    dtr = lgb.Dataset(X_tr, label=y_tr, init_score=init_tr, feature_name=FEATURE_NAMES, free_raw_data=False)
    dva = lgb.Dataset(X_va, label=y_va, init_score=init_va, feature_name=FEATURE_NAMES, reference=dtr, free_raw_data=False)
    params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": lr,
        "num_leaves": num_leaves,
        "min_child_samples": min_child_samples,
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.7,
        "reg_alpha": 3.0,
        "reg_lambda": 25.0,
        "n_jobs": -1,
        "verbose": -1,
        "seed": seed,
    }
    return lgb.train(
        params,
        dtr,
        num_boost_round=n_est,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )


def _oof_predictions(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    groups_tr: np.ndarray,
    *,
    is_cls: bool = False,
    init_tr: np.ndarray | None = None,
    n_splits: int = 5,
    num_leaves: int = 47,
) -> np.ndarray:
    """Game-grouped K-fold OOF predictions on train so SD models & sequence stacking see honest errors."""
    oof = np.zeros(len(y_tr), dtype=np.float32)
    gkf = GroupKFold(n_splits=n_splits)
    for fold, (tr_i, va_i) in enumerate(gkf.split(X_tr, y_tr, groups_tr)):
        if is_cls:
            it_tr = init_tr[tr_i] if init_tr is not None else None
            it_va = init_tr[va_i] if init_tr is not None else None
            m = _fit_cls(X_tr[tr_i], y_tr[tr_i], X_tr[va_i], y_tr[va_i], init_tr=it_tr, init_va=it_va, num_leaves=15, lr=0.025, n_est=600, seed=100 + fold)
            raw_margin = m.predict(X_tr[va_i], raw_score=True)
            oof[va_i] = expit((it_va if it_va is not None else 0.0) + raw_margin)
        else:
            m = _fit_reg(X_tr[tr_i], y_tr[tr_i], X_tr[va_i], y_tr[va_i], num_leaves=num_leaves, lr=0.04, n_est=1000, seed=100 + fold)
            oof[va_i] = m.predict(X_tr[va_i])
    return oof


def _calibrate_scale(y_true: np.ndarray, mu: np.ndarray, raw_sd: np.ndarray, tail_focus: bool = False) -> float:
    """Find multiplier `c` minimizing exact Gaussian NLL (or strike log-loss when tail_focus=True) on Val."""
    sd = np.clip(raw_sd, 0.35, 60.0)
    if tail_focus:
        # Optimize directly on strike binary cross-entropy across center and right tail (+0, +6, +10, +14, +18)
        offsets = np.array([0.0, 6.0, 10.0, 14.0, 18.0], dtype=np.float32)
        strikes = mu[:, None] + offsets[None, :]
        y_u = (y_true[:, None] < strikes).astype(np.float32)

        def strike_ll(c: float) -> float:
            p = np.clip(_phi((strikes - mu[:, None]) / (sd[:, None] * c)), 1e-6, 1.0 - 1e-6)
            return float(-np.mean(y_u * np.log(p) + (1.0 - y_u) * np.log(1.0 - p)))

        res = minimize_scalar(strike_ll, bounds=(0.8, 2.2), method="bounded")
        return float(res.x)

    err2 = (y_true - mu) ** 2

    def nll(c: float) -> float:
        s = sd * c
        return float(np.mean(np.log(s) + 0.5 * err2 / (s * s)))

    res = minimize_scalar(nll, bounds=(0.5, 2.2), method="bounded")
    return float(res.x)


def _train_dist_pair(
    name: str,
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    groups_tr: np.ndarray,
    X_va: np.ndarray,
    y_va: np.ndarray,
    X_te: np.ndarray,
    anchor_tr: np.ndarray,
    anchor_va: np.ndarray,
    anchor_te: np.ndarray,
    out_dir: Path,
) -> dict[str, Any]:
    """Train (mean_residual_model, heteroscedastic_sd_model, val_scale) and return predictions."""
    t0 = time.monotonic()
    res_tr = y_tr - anchor_tr
    res_va = y_va - anchor_va

    # 1. Mean residual model + honest OOF errors
    oof_res = _oof_predictions(X_tr, res_tr, groups_tr, is_cls=False, n_splits=5, num_leaves=47)
    mean_model = _fit_reg(X_tr, res_tr, X_va, res_va, num_leaves=63, min_child_samples=80)
    mu_tr_oof = anchor_tr + oof_res
    mu_va = anchor_va + mean_model.predict(X_va)
    mu_te = anchor_te + mean_model.predict(X_te)

    # 2. Heteroscedastic SD model trained on log(|OOF error| / HALF_NORMAL_MEAN)
    abs_err_tr = np.abs(y_tr - mu_tr_oof)
    abs_err_va = np.abs(y_va - mu_va)
    target_sd_tr = np.log(np.clip(abs_err_tr / HALF_NORMAL_MEAN, 0.5, 50.0))
    target_sd_va = np.log(np.clip(abs_err_va / HALF_NORMAL_MEAN, 0.5, 50.0))

    oof_log_sd = _oof_predictions(X_tr, target_sd_tr, groups_tr, is_cls=False, n_splits=5, num_leaves=31)
    sd_model = _fit_reg(X_tr, target_sd_tr, X_va, target_sd_va, num_leaves=31, min_child_samples=150)

    raw_sd_tr_oof = np.exp(oof_log_sd)
    raw_sd_va = np.exp(sd_model.predict(X_va))
    raw_sd_te = np.exp(sd_model.predict(X_te))

    scale = _calibrate_scale(y_va, mu_va, raw_sd_va, tail_focus=(name == "reg_total"))
    sd_tr_oof = np.clip(raw_sd_tr_oof * scale, 0.35, 60.0)
    sd_va = np.clip(raw_sd_va * scale, 0.35, 60.0)
    sd_te = np.clip(raw_sd_te * scale, 0.35, 60.0)

    mean_model.save_model(str(out_dir / f"{name}_mean.lgb"))
    sd_model.save_model(str(out_dir / f"{name}_sd.lgb"))

    rmse_va = float(np.sqrt(np.mean((y_va - mu_va) ** 2)))
    rmse_base_va = float(np.sqrt(np.mean((y_va - anchor_va) ** 2)))
    print(
        f"[gbdt:{name}] val RMSE {rmse_va:.3f} (anchor {rmse_base_va:.3f}) | sd_scale={scale:.3f} | {time.monotonic() - t0:.1f}s",
        flush=True,
    )
    return {
        "scale": round(scale, 5),
        "val_rmse": round(rmse_va, 4),
        "anchor_val_rmse": round(rmse_base_va, 4),
        "mu_tr_oof": mu_tr_oof.astype(np.float32),
        "sd_tr_oof": sd_tr_oof.astype(np.float32),
        "mu_va": mu_va.astype(np.float32),
        "sd_va": sd_va.astype(np.float32),
        "mu_te": mu_te.astype(np.float32),
        "sd_te": sd_te.astype(np.float32),
    }


def train_all_gbdt(data_dir: Path = DEFAULT_OUT, out_dir: Path = ARTIFACTS_DIR) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    X_mm, meta, _, info = load_dataset(data_dir, load_seq=False)
    X = np.asarray(X_mm, dtype=np.float32)

    split = meta["split"]
    tr = split == 0
    va = split == 1
    te = split == 2

    X_tr, X_va, X_te = X[tr], X[va], X[te]
    g_tr = meta["game_idx"][tr]
    print(f"[gbdt] train={len(X_tr):,} val={len(X_va):,} test={len(X_te):,}", flush=True)

    # Anchors
    base_reg = X[:, FEATURE_INDEX["baseline_reg_rem_mean"]]
    zero_anchor = np.zeros(len(X), dtype=np.float32)
    # Quarter remaining anchor: secs_left_q * pregame_total / 2880
    q_anchor = (meta["secs_left_q"] * meta["pregame_total"] / 2880.0).astype(np.float32)

    # 1. Full-game regulation remaining points
    reg_res = _train_dist_pair(
        "reg_total",
        X_tr, meta["reg_rem_pts"][tr], g_tr,
        X_va, meta["reg_rem_pts"][va],
        X_te,
        base_reg[tr], base_reg[va], base_reg[te],
        out_dir,
    )

    # 2. Overtime classifier anchored to analytical `logit(baseline_p_ot)` (strictly learns deviations!)
    t0 = time.monotonic()
    y_ot_tr = meta["went_ot"][tr].astype(np.float32)
    y_ot_va = meta["went_ot"][va].astype(np.float32)
    base_ot_all = np.clip(X[:, FEATURE_INDEX["baseline_p_ot"]], 1e-4, 0.90)
    init_ot_tr = logit(base_ot_all[tr]).astype(np.float32)
    init_ot_va = logit(base_ot_all[va]).astype(np.float32)
    init_ot_te = logit(base_ot_all[te]).astype(np.float32)

    oof_ot_raw = _oof_predictions(X_tr, y_ot_tr, g_tr, is_cls=True, init_tr=init_ot_tr, n_splits=5)
    ot_model = _fit_cls(X_tr, y_ot_tr, X_va, y_ot_va, init_tr=init_ot_tr, init_va=init_ot_va)
    ot_va_logit = init_ot_va + ot_model.predict(X_va, raw_score=True)
    ot_te_logit = init_ot_te + ot_model.predict(X_te, raw_score=True)
    oof_ot_logit = logit(np.clip(oof_ot_raw, 1e-6, 1 - 1e-6))

    platt = LogisticRegression(C=10.0)
    platt.fit(ot_va_logit.reshape(-1, 1), y_ot_va)
    ot_a = float(platt.coef_[0, 0])
    ot_b = float(platt.intercept_[0])
    ot_tr_oof = expit(ot_a * oof_ot_logit + ot_b).astype(np.float32)
    ot_va = expit(ot_a * ot_va_logit + ot_b).astype(np.float32)
    ot_te = expit(ot_a * ot_te_logit + ot_b).astype(np.float32)
    ot_model.save_model(str(out_dir / "p_ot.lgb"))

    ot_ll_va = float(-np.mean(y_ot_va * np.log(np.clip(ot_va, 1e-6, 1 - 1e-6)) + (1 - y_ot_va) * np.log(np.clip(1 - ot_va, 1e-6, 1 - 1e-6))))
    ot_ll_base = float(-np.mean(y_ot_va * np.log(base_ot_all[va]) + (1 - y_ot_va) * np.log(1 - base_ot_all[va])))
    print(f"[gbdt:p_ot] val logloss {ot_ll_va:.4f} (baseline {ot_ll_base:.4f}) | platt=({ot_a:.3f},{ot_b:.3f}) | {time.monotonic() - t0:.1f}s", flush=True)

    # 3. Full-game remaining margin (spreads)
    margin_anchor = (-meta["pregame_spread"] * meta["secs_left_game"] / 2880.0).astype(np.float32)
    gm_res = _train_dist_pair(
        "game_margin",
        X_tr, meta["final_rem_margin"][tr], g_tr,
        X_va, meta["final_rem_margin"][va],
        X_te,
        margin_anchor[tr], margin_anchor[va], margin_anchor[te],
        out_dir,
    )

    # 4. Quarter remaining total
    qt_res = _train_dist_pair(
        "q_total",
        X_tr, meta["q_rem_pts"][tr], g_tr,
        X_va, meta["q_rem_pts"][va],
        X_te,
        q_anchor[tr], q_anchor[va], q_anchor[te],
        out_dir,
    )

    # 5. Quarter remaining margin
    qm_anchor = (-meta["pregame_spread"] * meta["secs_left_q"] / 2880.0).astype(np.float32)
    qm_res = _train_dist_pair(
        "q_margin",
        X_tr, meta["q_rem_margin"][tr], g_tr,
        X_va, meta["q_rem_margin"][va],
        X_te,
        qm_anchor[tr], qm_anchor[va], qm_anchor[te],
        out_dir,
    )

    # Save full-dataset aligned OOF/val/test GBDT predictions for PyTorch sequence stacking & Watch training
    N = len(X)
    def _assemble(tr_v: np.ndarray, va_v: np.ndarray, te_v: np.ndarray) -> np.ndarray:
        arr = np.zeros(N, dtype=np.float32)
        arr[tr] = tr_v
        arr[va] = va_v
        arr[te] = te_v
        return arr

    np.savez_compressed(
        data_dir / "gbdt_preds.npz",
        reg_mu=_assemble(reg_res["mu_tr_oof"], reg_res["mu_va"], reg_res["mu_te"]),
        reg_sd=_assemble(reg_res["sd_tr_oof"], reg_res["sd_va"], reg_res["sd_te"]),
        p_ot=_assemble(ot_tr_oof, ot_va, ot_te),
        gm_mu=_assemble(gm_res["mu_tr_oof"], gm_res["mu_va"], gm_res["mu_te"]),
        gm_sd=_assemble(gm_res["sd_tr_oof"], gm_res["sd_va"], gm_res["sd_te"]),
        qt_mu=_assemble(qt_res["mu_tr_oof"], qt_res["mu_va"], qt_res["mu_te"]),
        qt_sd=_assemble(qt_res["sd_tr_oof"], qt_res["sd_va"], qt_res["sd_te"]),
        qm_mu=_assemble(qm_res["mu_tr_oof"], qm_res["mu_va"], qm_res["mu_te"]),
        qm_sd=_assemble(qm_res["sd_tr_oof"], qm_res["sd_va"], qm_res["sd_te"]),
    )

    # Copy team priors into artifacts dir
    (out_dir / "team_priors.json").write_text((data_dir / "team_priors.json").read_text())

    cal = {
        "feature_names": FEATURE_NAMES,
        "ot_mean": info["ot_mean"],
        "ot_sd": info["ot_sd"],
        "ot_platt_a": round(ot_a, 5),
        "ot_platt_b": round(ot_b, 5),
        "scales": {
            "reg_total": reg_res["scale"],
            "game_margin": gm_res["scale"],
            "q_total": qt_res["scale"],
            "q_margin": qm_res["scale"],
        },
        "metrics": {
            "reg_total_val_rmse": reg_res["val_rmse"],
            "reg_total_anchor_rmse": reg_res["anchor_val_rmse"],
            "p_ot_val_logloss": round(ot_ll_va, 5),
            "p_ot_baseline_logloss": round(ot_ll_base, 5),
            "game_margin_val_rmse": gm_res["val_rmse"],
            "q_total_val_rmse": qt_res["val_rmse"],
            "q_margin_val_rmse": qm_res["val_rmse"],
        },
        "dataset_info": info,
    }
    (out_dir / "gbdt_meta.json").write_text(json.dumps(cal, indent=2))
    print("[gbdt] Saved artifacts to", out_dir, flush=True)
    return cal


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Distributional LightGBM NBA models")
    parser.add_argument("--data", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR)
    args = parser.parse_args()
    train_all_gbdt(args.data, args.out)


if __name__ == "__main__":
    main()
