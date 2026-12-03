# Courtside NBA Pattern Recognition & Watch ML Pipeline

End-to-end training and lightweight CPU inference pipeline for live NBA markets (full-game totals, Q4 unders, full-game spreads, Q1–Q4 totals & spreads) and the Watch Hold/Sell policy.

## Pipeline Overview

1. **`collect.py`** — Resumable async ESPN collector (`site.api.espn.com` + `sports.core.api.espn.com`) pulling finished NBA games with full play-by-play, box scores, starters, and pregame closing totals/spreads into `data/ml/espn_games.sqlite`.
2. **`features.py`** — Shared zero-leakage feature extractor (70 tabular basketball pattern features + 128-play × 17-feature sequence tensor) used identically during historical replay and live inference.
3. **`dataset.py`** — Chronological replay builder (`data/ml/dataset/`) with strict season splits (no same-game overlap) and strictly causal expanding team priors.
4. **`train_gbdt.py`** — Distributional LightGBM ensemble (inverse-variance weighted `extra_trees` mean heads + 5-fold OOF exact Gaussian NLL heteroscedastic SD models + 5-fold CV-calibrated OT classifier + full-game & quarter heads) with exact TreeSHAP pattern drivers.
5. **`train_seq.py`** — 3-seed bagged PyTorch Multi-Scale Dilated 1D-CNN + Causal GRU + Tabular Cross-Attention play-by-play sequence model with 10 multi-task heads (totals, OT, 3-min burst, quarter totals & spreads, game spreads) stacking on top of LightGBM, auto-selecting **CUDA (FP16 AMP)** → **Apple MPS** → **CPU**, exported to compact ONNX (`seq_net.onnx`, ~2.7 MB).
6. **`train_watch.py`** — Counterfactual Hold-vs-Sell Watch policy anchored to `logit(1 - p_now)` with 40 trajectory/momentum/whistle features trained on historical bet trajectories (80–93% entry band).
7. **`evaluate.py`** — Strict out-of-sample benchmark comparing the trained ensemble against the fixed formula baselines in `totals.py` and `quarters.py`.
8. **`predictor.py`** — Lightweight CPU runtime (`<100 MB` RAM, `<5 ms` per game) plugged into `totals.py`, `quarters.py`, `brain.py`, `watch.py`, and `engine.py`.

## Retraining Locally (Mac M4 Pro or Windows/Linux RTX 3090)

Install the training dependency group (never installed on Render):

```bash
uv sync --group ml
```

Run the full pipeline:

```bash
# 1. Refresh historical NBA games (resumable; skips already-saved games)
uv run python -m courtside.ml.collect --seasons 2022 2023 2024 2025 2026 2027

# 2. Build chronological feature + 128-play sequence dataset
uv run python -m courtside.ml.dataset

# 3. Train Distributional LightGBM models + OOF predictions
uv run python -m courtside.ml.train_gbdt

# 4. Train 3-seed bagged PyTorch PBP Sequence Net (auto-uses CUDA AMP or MPS)
uv run python -m courtside.ml.train_seq

# 5. Train Watch Hold/Sell Counterfactual Exit Policy
uv run python -m courtside.ml.train_watch

# 6. Verify out-of-sample benchmark vs formula baseline
uv run python -m courtside.ml.evaluate
```

Trained artifacts are written to `courtside/ml/artifacts/` and automatically loaded by Courtside on startup.
