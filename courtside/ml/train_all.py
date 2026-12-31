"""One-command end-to-end Apollo v4 training pipeline (Windows RTX 3090 / Mac MPS / CPU).

Runs every stage in strict chronological order with zero leakage:
  1. collect           - Pull/refresh finished NBA games from ESPN (resumable SQLite cache)
  2. dataset           - Build 90-feature (Player Lineups + Team Ratings + Rest) + 128-play tensors
  3. train_gbdt        - Train 9 Distributional LightGBM heads + 5-fold OOF predictions
  4. train_seq         - Train 3-seed PyTorch Dilated-CNN + GRU + Cross-Attention -> seq_net.onnx
  5. train_calibration - Fit out-of-fold half-point probability calibration -> calibration.json
  6. train_watch       - Train Watch v4 across ALL 4 families (Q-Spreads, Q-Totals, FG) -> watch_loss.lgb
  7. evaluate          - Run strict out-of-sample benchmark (Baseline vs. LightGBM vs. Ensemble)

Usage (Windows PowerShell or macOS/Linux):
    uv sync --group ml
    uv run python -m courtside.ml.train_all
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path


def _detect_accelerator() -> str:
    try:
        import torch

        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            vram = torch.cuda.get_device_properties(0).total_memory / (1024**3)
            return f"CUDA GPU: {name} ({vram:.1f} GB VRAM)"
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            return "Apple MPS"
    except Exception:
        pass
    return "CPU"


def _run(step: str, module: str, extra: list[str] | None = None) -> None:
    cmd = [sys.executable, "-m", module, *(extra or [])]
    print(f"\n{'=' * 72}\n[STEP] {step}\n  cmd: {' '.join(cmd)}\n{'=' * 72}", flush=True)
    t0 = time.monotonic()
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise SystemExit(f"[FAILED] {step} exited with code {res.returncode}")
    print(f"[DONE] {step} in {time.monotonic() - t0:.1f}s", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the full Apollo v3 training pipeline end-to-end")
    parser.add_argument("--seasons", nargs="+", default=["2022", "2023", "2024", "2025", "2026", "2027"])
    parser.add_argument("--skip-collect", action="store_true", help="Reuse existing data/ml/espn_games.sqlite")
    parser.add_argument("--skip-dataset", action="store_true", help="Reuse existing data/ml/dataset/")
    parser.add_argument("--skip-seq", action="store_true", help="Reuse existing seq_net.onnx & seq_preds.npz")
    args = parser.parse_args()

    t_start = time.monotonic()
    print(f"Apollo v4 Full Training Pipeline | Accelerator: {_detect_accelerator()}", flush=True)

    if not args.skip_collect:
        _run("1/7 Collect historical NBA games (ESPN)", "courtside.ml.collect", ["--seasons", *args.seasons])
    if not args.skip_dataset:
        _run("2/7 Build 90-feature Player/Team + 128-play dataset", "courtside.ml.dataset")
    _run("3/7 Train Distributional LightGBM heads", "courtside.ml.train_gbdt")
    if not args.skip_seq:
        _run("4/7 Train 3-seed PyTorch Sequence Net -> ONNX", "courtside.ml.train_seq")
    _run("5/7 Fit out-of-fold half-point calibration (Apollo v4)", "courtside.ml.train_calibration")
    _run("6/7 Train Watch v4 across ALL 4 families (Q-Spreads + Q-Totals + FG)", "courtside.ml.train_watch")
    _run("7/7 Evaluate strict out-of-sample benchmark", "courtside.ml.evaluate")

    total_m = (time.monotonic() - t_start) / 60.0
    artifacts = Path("courtside/ml/artifacts")
    print(f"\n{'=' * 72}")
    print(f"ALL 7 STAGES SUCCEEDED in {total_m:.1f} minutes!")
    print(f"Artifacts ready in: {artifacts.resolve()}")
    print("Next steps to publish trained Apollo v4 to GitHub:")
    print("  git add courtside/ml/artifacts")
    print('  git commit -m "Train Apollo v4 player-lineup core and all-family Watch v4"')
    print("  git push origin apollo-v4")
    print("=" * 72, flush=True)


if __name__ == "__main__":
    main()
