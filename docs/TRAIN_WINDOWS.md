# Training Apollo v3 on Your Windows GPU Machine

This branch (`autonomous-brain-v3`) upgrades Courtside to **Apollo v3 + Fully Autonomous Brain**:
- **Zero hardcoded strategy `if/else` rules** (no fixed clock windows, no `82–90¢` box, no Under-only lock, no Python Watch sell overrides — only hard account safety caps + live Kalshi orderbook execution integrity).
- **Out-of-fold probability calibration (`calibration.json`)** across all 4 market families (`game_total`, `q_total`, `game_spread`, `q_spread`) to eliminate high-probability tail overconfidence.
- **All-Quarter + All-Price Watch EV model (`watch_loss.lgb`)** trained across **Q1, Q2, Q3, Q4, and Full-Game** (both Overs and Unders across `55%–95%`), outputting exact `hold_ev_cents` vs `sell_ev_cents` directly to the Brain.

---

## Step 1: Pull the Branch on Windows (PowerShell)

```powershell
cd path\to\kalshi-bot
git fetch origin
git checkout autonomous-brain-v3
git pull origin autonomous-brain-v3
```

## Step 2: Install ML Training Dependencies (with CUDA GPU Support)

```powershell
uv sync --group ml
```

Verify PyTorch sees your NVIDIA GPU:
```powershell
uv run python -c "import torch; print('CUDA:', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU')"
```

> **If `CUDA: False` on an NVIDIA GPU:** install the CUDA-enabled PyTorch wheel inside the venv (replace `cu124` with your CUDA driver version if needed):
> ```powershell
> uv pip install --upgrade torch --index-url https://download.pytorch.org/whl/cu124
> ```

---

## Step 3: Run the One-Command Apollo v3 Training Pipeline

This runs all **7 stages** automatically (pulls latest Dec 2026 ESPN games, rebuilds features + 128-play sequences, trains 9 LightGBM heads, trains 3-seed PyTorch Dilated-CNN+GRU Sequence Net on CUDA FP16 AMP → `seq_net.onnx`, fits out-of-fold `calibration.json`, trains the All-Quarter `watch_loss.lgb`, and runs the out-of-sample benchmark):

```powershell
uv run python -m courtside.ml.train_all
```

- **Expected runtime on RTX GPU:** ~10–25 minutes total (if `data/ml/espn_games.sqlite` already has 2022–2026 cached, it only fetches new Dec 2026 games!).
- **Optional flags:**
  - Already pulled games today? Add `--skip-collect`
  - Only want to refit calibration + Watch on existing `gbdt_preds.npz` / `seq_preds.npz`? Run:
    ```powershell
    uv run python -m courtside.ml.train_calibration
    uv run python -m courtside.ml.train_watch
    ```

---

## Step 4: Inspect the Out-of-Sample Results

Check the printed console output from stages 5, 6, and 7:
1. **Stage 5 (`calibration.json`):** Confirm `80-96% tail bias` drops close to **`0.0%`** on the unseen Test split across `game_total` and `q_total`.
2. **Stage 6 (`watch_meta.json`):** Confirm positive out-of-sample `pnl_gain_cents` across **`FG`, `Q1`, `Q2`, `Q3`, `Q4`** in `test_by_segment`.
3. **Stage 7 (`evaluate.py`):** Confirm Apollo v3 beats the formula baseline on Test RMSE, Brier, and LogLoss.

---

## Step 5: Push the Trained Artifacts Back to GitHub

Only the compact artifacts in `courtside/ml/artifacts/` (~10 MB total) are committed (never `data/ml/` raw training files — they are gitignored):

```powershell
git status
git add courtside/ml/artifacts
git commit -m "Train Apollo v3 calibrated models and all-quarter Watch policy"
git push origin autonomous-brain-v3
```

Once pushed, come back here and tell me — I'll review the benchmark metrics with you, verify everything passes `pytest`, and merge `autonomous-brain-v3` into `master` for Render deployment (recommended: test in **Paper mode** for 1–2 slates first before flipping Live back on!).
