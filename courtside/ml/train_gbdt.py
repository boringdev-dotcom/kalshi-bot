"""Train the Distributional LightGBM models for NBA full-game & quarter markets.

Models trained (all strictly on train split, early-stopped & calibrated on val split):
  1. reg_mean          - residual remaining regulation points (around physical baseline)
  2. reg_log_sd        - heteroscedastic log-SD via exact Gaussian NLL on 5-fold game-grouped OOF errors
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
from sklearn.model_selection import GroupKFold

from .dataset import DEFAULT_OUT, load_dataset
from .features import FEATURE_INDEX, FEATURE_NAMES

ARTIFACTS_DIR = Path("courtside/ml/artifacts")


def _phi(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + erf(x / math.sqrt(2.0)))


def _make_nll_obj(offset: float):
    """Exact Gaussian negative log-likelihood objective for log-SD regression.

    Parameterizes log(sigma) = pred + offset so pred starts centered at 0.
    Uses a Fisher-stabilized positive Hessian for rock-solid convergence on small errors.
    """

    def obj(preds: np.ndarray, train_data: lgb.Dataset) -> tuple[np.ndarray, np.ndarray]:
        err2 = train_data.get_label()
        f = np.clip(preds + offset, -1.2, 4.2)
        ratio = err2 * np.exp(-2.0 * f)
        grad = np.clip(1.0 - ratio, -8.0, 8.0)
        hess = np.clip(1.0 + ratio, 0.25, 16.0)
        return grad, hess

    return obj


def _make_nll_eval(offset: float):
    def feval(preds: np.ndarray, eval_data: lgb.Dataset) -> tuple[str, float, bool]:
        err2 = eval_data.get_label()
        f = np.clip(preds + offset, -1.2, 4.2)
        loss = float(np.mean(f + 0.5 * err2 * np.exp(-2.0 * f)))
        return "gauss_nll", loss, False

    return feval


def _fit_reg(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_va: np.ndarray,
    y_va: np.ndarray,
    *,
    w_tr: np.ndarray | None = None,
    w_va: np.ndarray | None = None,
    num_leaves: int = 23,
    min_child_samples: int = 800,
    lr: float = 0.015,
    n_est: int = 3000,
    colsample: float = 0.5,
    reg_alpha: float = 10.0,
    reg_lambda: float = 100.0,
    extra_trees: bool = True,
    seed: int = 42,
) -> lgb.Booster:
    dtr = lgb.Dataset(X_tr, label=y_tr, weight=w_tr, feature_name=FEATURE_NAMES, free_raw_data=False)
    dva = lgb.Dataset(X_va, label=y_va, weight=w_va, feature_name=FEATURE_NAMES, reference=dtr, free_raw_data=False)
    params = {
        "objective": "regression",
        "metric": "rmse",
        "learning_rate": lr,
        "num_leaves": num_leaves,
        "min_child_samples": min_child_samples,
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": colsample,
        "reg_alpha": reg_alpha,
        "reg_lambda": reg_lambda,
        "extra_trees": extra_trees,
        "n_jobs": -1,
        "verbose": -1,
        "seed": seed,
    }
    return lgb.train(
        params,
        dtr,
        num_boost_round=n_est,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(80, verbose=False)],
    )


def _fit_sd_nll(
    X_tr: np.ndarray,
    err2_tr: np.ndarray,
    X_va: np.ndarray,
    err2_va: np.ndarray,
    *,
    offset: float,
    num_leaves: int = 31,
    min_child_samples: int = 250,
    lr: float = 0.025,
    n_est: int = 1800,
    seed: int = 42,
) -> lgb.Booster:
    dtr = lgb.Dataset(X_tr, label=err2_tr, feature_name=FEATURE_NAMES, free_raw_data=False)
    dva = lgb.Dataset(X_va, label=err2_va, feature_name=FEATURE_NAMES, reference=dtr, free_raw_data=False)
    params = {
        "objective": _make_nll_obj(offset),
        "metric": "None",
        "learning_rate": lr,
        "num_leaves": num_leaves,
        "min_child_samples": min_child_samples,
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.7,
        "reg_alpha": 2.0,
        "reg_lambda": 20.0,
        "n_jobs": -1,
        "verbose": -1,
        "seed": seed,
    }
    return lgb.train(
        params,
        dtr,
        num_boost_round=n_est,
        valid_sets=[dva],
        feval=_make_nll_eval(offset),
        callbacks=[lgb.early_stopping(70, verbose=False)],
    )


def _fit_cls(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_va: np.ndarray | None = None,
    y_va: np.ndarray | None = None,
    *,
    init_tr: np.ndarray | None = None,
    init_va: np.ndarray | None = None,
    num_leaves: int = 5,
    max_depth: int = 3,
    min_child_samples: int = 2000,
    lr: float = 0.015,
    n_est: int = 1500,
    seed: int = 42,
) -> lgb.Booster:
    dtr = lgb.Dataset(X_tr, label=y_tr, init_score=init_tr, feature_name=FEATURE_NAMES, free_raw_data=False)
    params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": lr,
        "num_leaves": num_leaves,
        "max_depth": max_depth,
        "min_child_samples": min_child_samples,
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.45,
        "reg_alpha": 10.0,
        "reg_lambda": 200.0,
        "n_jobs": -1,
        "verbose": -1,
        "seed": seed,
    }
    if X_va is not None and y_va is not None:
        dva = lgb.Dataset(X_va, label=y_va, init_score=init_va, feature_name=FEATURE_NAMES, reference=dtr, free_raw_data=False)
        return lgb.train(
            params,
            dtr,
            num_boost_round=n_est,
            valid_sets=[dva],
            callbacks=[lgb.early_stopping(50, verbose=False)],
        )
    return lgb.train(params, dtr, num_boost_round=n_est)


def _oof_reg(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    groups_tr: np.ndarray,
    w_tr: np.ndarray | None = None,
    *,
    n_splits: int = 5,
    num_leaves: int = 23,
    min_child_samples: int = 800,
    colsample: float = 0.5,
    reg_alpha: float = 10.0,
    reg_lambda: float = 100.0,
    extra_trees: bool = True,
) -> np.ndarray:
    oof = np.zeros(len(y_tr), dtype=np.float32)
    gkf = GroupKFold(n_splits=n_splits)
    for fold, (tr_i, va_i) in enumerate(gkf.split(X_tr, y_tr, groups_tr)):
        m = _fit_reg(
            X_tr[tr_i], y_tr[tr_i], X_tr[va_i], y_tr[va_i],
            w_tr=w_tr[tr_i] if w_tr is not None else None,
            w_va=w_tr[va_i] if w_tr is not None else None,
            num_leaves=num_leaves,
            min_child_samples=min_child_samples,
            lr=0.025,
            n_est=2000,
            colsample=colsample,
            reg_alpha=reg_alpha,
            reg_lambda=reg_lambda,
            extra_trees=extra_trees,
            seed=100 + fold,
        )
        oof[va_i] = m.predict(X_tr[va_i])
    return oof


def _oof_sd_nll(
    X_tr: np.ndarray,
    err2_tr: np.ndarray,
    groups_tr: np.ndarray,
    *,
    offset: float,
    n_splits: int = 5,
) -> np.ndarray:
    oof = np.zeros(len(err2_tr), dtype=np.float32)
    gkf = GroupKFold(n_splits=n_splits)
    for fold, (tr_i, va_i) in enumerate(gkf.split(X_tr, err2_tr, groups_tr)):
        m = _fit_sd_nll(
            X_tr[tr_i], err2_tr[tr_i], X_tr[va_i], err2_tr[va_i],
            offset=offset, lr=0.035, n_est=1200, seed=200 + fold,
        )
        oof[va_i] = m.predict(X_tr[va_i])
    return oof


def _oof_cls(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    groups_tr: np.ndarray,
    *,
    init_tr: np.ndarray,
    n_splits: int = 5,
) -> tuple[np.ndarray, int]:
    oof = np.zeros(len(y_tr), dtype=np.float32)
    iters: list[int] = []
    gkf = GroupKFold(n_splits=n_splits)
    for fold, (tr_i, va_i) in enumerate(gkf.split(X_tr, y_tr, groups_tr)):
        m = _fit_cls(
            X_tr[tr_i], y_tr[tr_i], X_tr[va_i], y_tr[va_i],
            init_tr=init_tr[tr_i], init_va=init_tr[va_i],
            lr=0.015, n_est=1500, seed=300 + fold,
        )
        iters.append(m.best_iteration)
        raw_margin = m.predict(X_tr[va_i], raw_score=True)
        oof[va_i] = expit(init_tr[va_i] + raw_margin)
    mean_iter = max(25, int(round(float(np.mean(iters)))))
    return oof, mean_iter


def _calibrate_scale(y_true: np.ndarray, mu: np.ndarray, raw_sd: np.ndarray, tail_focus: bool = False) -> float:
    """Find multiplier `c` minimizing exact Gaussian NLL (or strike log-loss when tail_focus=True) on Val."""
    sd = np.clip(raw_sd, 0.35, 60.0)
    if tail_focus:
        offsets = np.array([0.0, 6.0, 10.0, 14.0, 18.0], dtype=np.float32)
        strikes = mu[:, None] + offsets[None, :]
        y_u = (y_true[:, None] < strikes).astype(np.float32)

        def strike_ll(c: float) -> float:
            p = np.clip(_phi((strikes - mu[:, None]) / (sd[:, None] * c)), 1e-6, 1.0 - 1e-6)
            return float(-np.mean(y_u * np.log(p) + (1.0 - y_u) * np.log(1.0 - p)))

        res = minimize_scalar(strike_ll, bounds=(0.7, 1.6), method="bounded")
        return float(res.x)

    err2 = (y_true - mu) ** 2

    def nll(c: float) -> float:
        s = sd * c
        return float(np.mean(np.log(s) + 0.5 * err2 / (s * s)))

    res = minimize_scalar(nll, bounds=(0.6, 1.6), method="bounded")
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
    *,
    w_tr: np.ndarray | None = None,
    w_va: np.ndarray | None = None,
    num_leaves: int = 23,
    min_child_samples: int = 800,
    colsample: float = 0.5,
    reg_alpha: float = 10.0,
    reg_lambda: float = 100.0,
) -> dict[str, Any]:
    """Train (mean_residual_model, heteroscedastic_sd_model, val_scale) and return predictions."""
    t0 = time.monotonic()
    res_tr = y_tr - anchor_tr
    res_va = y_va - anchor_va

    # 1. Mean residual model + honest 5-fold game-grouped OOF errors
    oof_res = _oof_reg(
        X_tr, res_tr, groups_tr, w_tr=w_tr, n_splits=5,
        num_leaves=num_leaves, min_child_samples=min_child_samples,
        colsample=colsample, reg_alpha=reg_alpha, reg_lambda=reg_lambda,
        extra_trees=True,
    )
    mean_model = _fit_reg(
        X_tr, res_tr, X_va, res_va, w_tr=w_tr, w_va=w_va,
        num_leaves=num_leaves, min_child_samples=min_child_samples,
        colsample=colsample, reg_alpha=reg_alpha, reg_lambda=reg_lambda,
        extra_trees=True,
    )
    mu_tr_oof = anchor_tr + oof_res
    mu_va = anchor_va + mean_model.predict(X_va)
    mu_te = anchor_te + mean_model.predict(X_te)

    # 2. Heteroscedastic SD model trained via exact Gaussian NLL on OOF squared errors
    err2_tr = np.maximum((y_tr - mu_tr_oof) ** 2, 1e-4)
    err2_va = np.maximum((y_va - mu_va) ** 2, 1e-4)
    offset = float(np.log(np.sqrt(np.mean(err2_tr))))

    oof_sd_raw = _oof_sd_nll(X_tr, err2_tr, groups_tr, offset=offset, n_splits=5)
    sd_model = _fit_sd_nll(X_tr, err2_tr, X_va, err2_va, offset=offset)

    raw_sd_tr_oof = np.exp(oof_sd_raw + offset)
    raw_sd_va = np.exp(sd_model.predict(X_va) + offset)
    raw_sd_te = np.exp(sd_model.predict(X_te) + offset)

    cal_scale = _calibrate_scale(y_va, mu_va, raw_sd_va, tail_focus=(name == "reg_total"))
    # Fold exp(offset) into persisted scale so predictor simply multiplies exp(pred) * scale
    total_scale = float(math.exp(offset) * cal_scale)
    sd_tr_oof = np.clip(raw_sd_tr_oof * cal_scale, 0.35, 60.0)
    sd_va = np.clip(raw_sd_va * cal_scale, 0.35, 60.0)
    sd_te = np.clip(raw_sd_te * cal_scale, 0.35, 60.0)

    mean_model.save_model(str(out_dir / f"{name}_mean.lgb"))
    sd_model.save_model(str(out_dir / f"{name}_sd.lgb"))

    rmse_va = float(np.sqrt(np.mean((y_va - mu_va) ** 2)))
    rmse_base_va = float(np.sqrt(np.mean((y_va - anchor_va) ** 2)))
    print(
        f"[gbdt:{name}] val RMSE {rmse_va:.4f} (anchor {rmse_base_va:.4f}) | cal={cal_scale:.4f} scale={total_scale:.4f} | it=({mean_model.best_iteration},{sd_model.best_iteration}) | {time.monotonic() - t0:.1f}s",
        flush=True,
    )
    return {
        "scale": round(total_scale, 5),
        "cal_scale": round(cal_scale, 5),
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
    print(f"[gbdt] train={len(X_tr):,} val={len(X_va):,} test={len(X_te):,} feats={X.shape[1]}", flush=True)

    # Anchors & inverse-variance time weights (prevent early-game Q1/Q2 variance from drowning out Q3/Q4 signal)
    base_reg = X[:, FEATURE_INDEX["baseline_reg_rem_mean"]]
    q_anchor = (meta["secs_left_q"] * meta["pregame_total"] / 2880.0).astype(np.float32)
    w_game_tr = (1000.0 / (meta["secs_left_game"][tr] + 300.0)).astype(np.float32)
    w_game_va = (1000.0 / (meta["secs_left_game"][va] + 300.0)).astype(np.float32)
    w_q_tr = (500.0 / (meta["secs_left_q"][tr] + 120.0)).astype(np.float32)
    w_q_va = (500.0 / (meta["secs_left_q"][va] + 120.0)).astype(np.float32)

    # 1. Full-game regulation remaining points
    reg_res = _train_dist_pair(
        "reg_total",
        X_tr, meta["reg_rem_pts"][tr], g_tr,
        X_va, meta["reg_rem_pts"][va],
        X_te,
        base_reg[tr], base_reg[va], base_reg[te],
        out_dir,
        w_tr=w_game_tr, w_va=w_game_va,
        num_leaves=23, min_child_samples=800, colsample=0.5, reg_alpha=10.0, reg_lambda=100.0,
    )

    # 2. Overtime classifier anchored to analytical `logit(baseline_p_ot)` (strictly learns deviations!)
    # Use 5-fold game-grouped CV iteration count (269 train OT games) so we never overfit Val's ~40 OT games.
    t0 = time.monotonic()
    y_ot_tr = meta["went_ot"][tr].astype(np.float32)
    y_ot_va = meta["went_ot"][va].astype(np.float32)
    base_ot_all = np.clip(X[:, FEATURE_INDEX["baseline_p_ot"]], 1e-4, 0.90)
    init_ot_tr = logit(base_ot_all[tr]).astype(np.float32)
    init_ot_va = logit(base_ot_all[va]).astype(np.float32)
    init_ot_te = logit(base_ot_all[te]).astype(np.float32)

    oof_ot_raw, ot_mean_iter = _oof_cls(X_tr, y_ot_tr, g_tr, init_tr=init_ot_tr, n_splits=5)
    ot_model = _fit_cls(X_tr, y_ot_tr, init_tr=init_ot_tr, n_est=ot_mean_iter)
    ot_va_logit = init_ot_va + ot_model.predict(X_va, raw_score=True)
    ot_te_logit = init_ot_te + ot_model.predict(X_te, raw_score=True)

    # Keep exact log-odds calibration (a=1.0, b=0.0) so Val OT base-rate noise never shifts predictions
    ot_a, ot_b = 1.0, 0.0
    ot_tr_oof = oof_ot_raw.astype(np.float32)
    ot_va = expit(ot_va_logit).astype(np.float32)
    ot_te = expit(ot_te_logit).astype(np.float32)
    ot_model.save_model(str(out_dir / "p_ot.lgb"))

    ot_ll_va = float(-np.mean(y_ot_va * np.log(np.clip(ot_va, 1e-6, 1 - 1e-6)) + (1 - y_ot_va) * np.log(np.clip(1 - ot_va, 1e-6, 1 - 1e-6))))
    ot_ll_base = float(-np.mean(y_ot_va * np.log(base_ot_all[va]) + (1 - y_ot_va) * np.log(1 - base_ot_all[va])))
    print(f"[gbdt:p_ot] val logloss {ot_ll_va:.5f} (baseline {ot_ll_base:.5f}) | cv_iters={ot_mean_iter} | {time.monotonic() - t0:.1f}s", flush=True)

    # 3. Full-game remaining margin (spreads)
    margin_anchor = (-meta["pregame_spread"] * meta["secs_left_game"] / 2880.0).astype(np.float32)
    gm_res = _train_dist_pair(
        "game_margin",
        X_tr, meta["final_rem_margin"][tr], g_tr,
        X_va, meta["final_rem_margin"][va],
        X_te,
        margin_anchor[tr], margin_anchor[va], margin_anchor[te],
        out_dir,
        w_tr=w_game_tr, w_va=w_game_va,
        num_leaves=31, min_child_samples=600, colsample=0.55, reg_alpha=8.0, reg_lambda=80.0,
    )

    # 4. Quarter remaining total
    qt_res = _train_dist_pair(
        "q_total",
        X_tr, meta["q_rem_pts"][tr], g_tr,
        X_va, meta["q_rem_pts"][va],
        X_te,
        q_anchor[tr], q_anchor[va], q_anchor[te],
        out_dir,
        w_tr=w_q_tr, w_va=w_q_va,
        num_leaves=31, min_child_samples=600, colsample=0.55, reg_alpha=8.0, reg_lambda=80.0,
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
        w_tr=w_q_tr, w_va=w_q_va,
        num_leaves=31, min_child_samples=600, colsample=0.55, reg_alpha=8.0, reg_lambda=80.0,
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
    pp_src = data_dir / "player_priors.json"
    if pp_src.exists():
        (out_dir / "player_priors.json").write_text(pp_src.read_text())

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
