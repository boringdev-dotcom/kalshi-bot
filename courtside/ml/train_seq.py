"""Train the PyTorch Play-by-Play Sequence Net (1D-CNN + GRU + Tabular Context Fusion).

Stacks cleanly on top of LightGBM's out-of-fold / validation predictions:
  - Learns play-sequence residual corrections:
      1. delta_reg_mean   (points adjustment on top of LightGBM remaining-points mean)
      2. delta_log_sd     (uncertainty width adjustment)
      3. delta_ot_logit   (overtime log-odds adjustment)
      4. burst_danger     (P(scoring in next ~3 min spikes >= +5 pts above expected) — feeds Watch!)
  - Hardware-agnostic: auto-selects CUDA (RTX 3090 with AMP fp16) -> Apple MPS -> CPU.
  - Exports to compact ONNX (`courtside/ml/artifacts/seq_net.onnx`) for <2ms CPU inference on Render.

Usage:
    python -m courtside.ml.train_seq --epochs 14 --batch-size 512
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
from scipy.special import expit, logit
from torch.utils.data import DataLoader, Dataset

from .dataset import DEFAULT_OUT, load_dataset
from .features import NUM_FEATURES, SEQ_DIM, SEQ_LEN
from .train_gbdt import ARTIFACTS_DIR


def select_device(pref: str = "auto") -> torch.device:
    if pref != "auto":
        return torch.device(pref)
    if torch.cuda.is_available():
        return torch.device("cuda")
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


class PBPSequenceNet(nn.Module):
    """Lightweight Multi-Scale 1D-CNN + GRU fused with normalized tabular game context.

    ~220K parameters -> trains fast on M4 Pro / RTX 3090, exports to ~900 KB ONNX,
    runs in <2ms per game on Render Starter CPU.
    """

    def __init__(self, seq_dim: int = SEQ_DIM, tab_dim: int = NUM_FEATURES, hidden: int = 96):
        super().__init__()
        self.conv3 = nn.Conv1d(seq_dim, 48, kernel_size=3, padding=1)
        self.conv7 = nn.Conv1d(seq_dim, 48, kernel_size=7, padding=3)
        self.conv_norm = nn.LayerNorm(96)
        self.gru = nn.GRU(input_size=96, hidden_size=hidden, num_layers=1, batch_first=True)
        self.tab_enc = nn.Sequential(
            nn.Linear(tab_dim, 96),
            nn.LayerNorm(96),
            nn.SiLU(),
            nn.Dropout(0.15),
            nn.Linear(96, 64),
            nn.SiLU(),
        )
        self.head = nn.Sequential(
            nn.Linear(hidden + 96 + 64, 128),
            nn.LayerNorm(128),
            nn.SiLU(),
            nn.Dropout(0.15),
            nn.Linear(128, 4),  # [delta_reg_mean, delta_log_sd, delta_ot_logit, burst_danger_logit]
        )
        # Initialize final layer near zero so stacking starts cleanly from LightGBM predictions
        nn.init.zeros_(self.head[-1].bias)
        nn.init.normal_(self.head[-1].weight, mean=0.0, std=0.01)

    def forward(self, seq: torch.Tensor, tab: torch.Tensor) -> torch.Tensor:
        # seq: (B, L, D)
        x = seq.transpose(1, 2)  # (B, D, L)
        c = torch.cat([torch.relu(self.conv3(x)), torch.relu(self.conv7(x))], dim=1)  # (B, 96, L)
        c = self.conv_norm(c.transpose(1, 2))  # (B, L, 96)
        gru_out, h_last = self.gru(c)  # h_last: (1, B, hidden)
        # Combine final hidden state + recency-weighted pooling over last 16 plays
        recent_pool = c[:, -16:, :].mean(dim=1)  # (B, 96)
        t = self.tab_enc(tab)  # (B, 64)
        fused = torch.cat([h_last.squeeze(0), recent_pool, t], dim=1)
        return self.head(fused)


def _compute_burst_target(meta: dict[str, np.ndarray], gbdt_mu: np.ndarray) -> np.ndarray:
    """Binary label: did actual scoring over the next ~3 min exceed expected by >= +5.5 pts?

    Computed strictly within each game using the already-ordered snapshots.
    """
    gidx = meta["game_idx"]
    secs = meta["secs_left_game"]
    tot = meta["current_total"]
    pre = meta["pregame_total"]
    n = len(gidx)
    y = np.zeros(n, dtype=np.float32)

    # Group index ranges per game (snapshots are contiguous per game_idx)
    starts = np.flatnonzero(np.concatenate(([True], gidx[1:] != gidx[:-1])))
    ends = np.concatenate((starts[1:], [n]))
    for a, b in zip(starts, ends):
        s_g = secs[a:b]
        t_g = tot[a:b]
        p_rate = pre[a] / 2880.0
        for i in range(b - a):
            # Look ahead to first snapshot ~150-220s later in the same game
            target_s = s_g[i] - 180.0
            if target_s < 0:
                continue
            j = i + 1
            while j < (b - a) and s_g[j] > target_s:
                j += 1
            if j < (b - a):
                dt = s_g[i] - s_g[j]
                if 90.0 <= dt <= 240.0:
                    actual_pts = t_g[j] - t_g[i]
                    expected_pts = p_rate * dt
                    if actual_pts - expected_pts >= 5.5:
                        y[a + i] = 1.0
    return y


def _iter_batches(
    indices: np.ndarray,
    batch_size: int,
    shuffle: bool,
    rng: np.random.Generator,
    X_norm: np.ndarray,
    seq_mm: np.ndarray,
    y_reg: np.ndarray,
    gbdt_mu: np.ndarray,
    gbdt_sd: np.ndarray,
    y_ot: np.ndarray,
    gbdt_ot_logit: np.ndarray,
    y_burst: np.ndarray,
):
    order = rng.permutation(indices) if shuffle else indices
    for i in range(0, len(order), batch_size):
        k = order[i : i + batch_size]
        yield (
            torch.from_numpy(np.asarray(seq_mm[k], dtype=np.float32)),
            torch.from_numpy(X_norm[k]),
            torch.from_numpy(y_reg[k]),
            torch.from_numpy(gbdt_mu[k]),
            torch.from_numpy(gbdt_sd[k]),
            torch.from_numpy(y_ot[k]),
            torch.from_numpy(gbdt_ot_logit[k]),
            torch.from_numpy(y_burst[k]),
        )


def _loss_fn(
    out: torch.Tensor,
    y_reg: torch.Tensor,
    gbdt_mu: torch.Tensor,
    gbdt_sd: torch.Tensor,
    y_ot: torch.Tensor,
    gbdt_ot_logit: torch.Tensor,
    y_burst: torch.Tensor,
) -> tuple[torch.Tensor, dict[str, float]]:
    # Bound residual adjustments so the sequence net smoothly refines GBDT without wild extrapolations
    d_mu = 6.0 * torch.tanh(out[:, 0] / 6.0)
    d_lsd = 0.25 * torch.tanh(out[:, 1])
    d_ot = 0.6 * torch.tanh(out[:, 2])
    burst_logit = out[:, 3]

    mu = gbdt_mu + d_mu
    sd = torch.clamp(gbdt_sd * torch.exp(d_lsd), min=0.35, max=60.0)
    # Gaussian NLL on remaining regulation points
    nll_reg = torch.mean(torch.log(sd) + 0.5 * ((y_reg - mu) / sd) ** 2)
    # OT binary cross entropy on combined logit
    bce_ot = nn.functional.binary_cross_entropy_with_logits(gbdt_ot_logit + d_ot, y_ot)
    # Short-term scoring-burst danger classifier
    bce_burst = nn.functional.binary_cross_entropy_with_logits(burst_logit, y_burst)
    # Gentle L2 shrinkage on residuals so sequence net only moves GBDT where plays carry real signal
    reg_pen = 0.002 * torch.mean(d_mu ** 2) + 0.05 * torch.mean(d_lsd ** 2) + 0.05 * torch.mean(d_ot ** 2)

    total = nll_reg + 2.0 * bce_ot + 0.5 * bce_burst + reg_pen
    return total, {"nll_reg": float(nll_reg.item()), "bce_ot": float(bce_ot.item()), "bce_burst": float(bce_burst.item())}


def train_sequence_net(
    data_dir: Path = DEFAULT_OUT,
    out_dir: Path = ARTIFACTS_DIR,
    epochs: int = 12,
    batch_size: int = 512,
    lr: float = 1.5e-3,
    device_pref: str = "auto",
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    device = select_device(device_pref)
    use_amp = device.type == "cuda"
    print(f"[seq] Training on device={device} (amp={use_amp})", flush=True)

    X_mm, meta, seq_mm, _ = load_dataset(data_dir, load_seq=True)
    gbdt_z = np.load(data_dir / "gbdt_preds.npz")
    gbdt_mu = gbdt_z["reg_mu"].astype(np.float32)
    gbdt_sd = gbdt_z["reg_sd"].astype(np.float32)
    gbdt_p_ot = np.clip(gbdt_z["p_ot"].astype(np.float32), 1e-5, 1 - 1e-5)
    gbdt_ot_logit = logit(gbdt_p_ot).astype(np.float32)

    X = np.asarray(X_mm, dtype=np.float32)
    split = meta["split"]
    tr_idx = np.flatnonzero(split == 0)
    va_idx = np.flatnonzero(split == 1)
    te_idx = np.flatnonzero(split == 2)

    # Standardize tabular features using strictly train split statistics
    mean = X[tr_idx].mean(axis=0)
    std = np.where(X[tr_idx].std(axis=0) > 1e-6, X[tr_idx].std(axis=0), 1.0)
    X_norm = np.clip((X - mean) / std, -8.0, 8.0).astype(np.float32)

    y_reg = meta["reg_rem_pts"].astype(np.float32)
    y_ot = meta["went_ot"].astype(np.float32)
    y_burst = _compute_burst_target(meta, gbdt_mu)
    print(f"[seq] burst positive rate: {y_burst[tr_idx].mean():.3f}", flush=True)

    # Load sequences into RAM once (~750MB in float16) for zero-disk-seek vectorized slicing
    seq_arr = np.array(seq_mm, dtype=np.float16)
    rng = np.random.default_rng(42)

    model = PBPSequenceNet().to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=2e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)

    best_val = float("inf")
    best_state = None
    patience = 3
    bad_epochs = 0

    for ep in range(1, epochs + 1):
        t0 = time.monotonic()
        model.train()
        tr_loss = 0.0
        n_tr = 0
        for batch in _iter_batches(tr_idx, batch_size, True, rng, X_norm, seq_arr, y_reg, gbdt_mu, gbdt_sd, y_ot, gbdt_ot_logit, y_burst):
            seq_b, tab_b, yr, gmu, gsd, yot, gotl, ybu = [t.to(device) for t in batch]
            opt.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", enabled=use_amp):
                out = model(seq_b, tab_b)
                loss, _ = _loss_fn(out, yr, gmu, gsd, yot, gotl, ybu)
            scaler.scale(loss).backward()
            scaler.unscale_(opt)
            nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            scaler.step(opt)
            scaler.update()
            bs = len(seq_b)
            tr_loss += float(loss.item()) * bs
            n_tr += bs
        sched.step()

        model.eval()
        va_loss = va_nll = va_ot = va_bu = 0.0
        n_va = 0
        with torch.no_grad():
            for batch in _iter_batches(va_idx, batch_size * 2, False, rng, X_norm, seq_arr, y_reg, gbdt_mu, gbdt_sd, y_ot, gbdt_ot_logit, y_burst):
                seq_b, tab_b, yr, gmu, gsd, yot, gotl, ybu = [t.to(device) for t in batch]
                out = model(seq_b, tab_b)
                loss, parts = _loss_fn(out, yr, gmu, gsd, yot, gotl, ybu)
                bs = len(seq_b)
                va_loss += float(loss.item()) * bs
                va_nll += parts["nll_reg"] * bs
                va_ot += parts["bce_ot"] * bs
                va_bu += parts["bce_burst"] * bs
                n_va += bs

        va_loss /= n_va
        print(
            f"[seq] ep {ep:02d}/{epochs} | train={tr_loss/n_tr:.4f} | val={va_loss:.4f} "
            f"(nll={va_nll/n_va:.4f} ot={va_ot/n_va:.4f} burst={va_bu/n_va:.4f}) | {time.monotonic()-t0:.1f}s",
            flush=True,
        )
        if va_loss < best_val - 1e-4:
            best_val = va_loss
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
            bad_epochs = 0
        else:
            bad_epochs += 1
            if bad_epochs >= patience:
                print(f"[seq] Early stopping at epoch {ep}", flush=True)
                break

    assert best_state is not None
    model.load_state_dict(best_state)
    model_cpu = model.to("cpu").eval()

    # Export to ONNX for ultra-lightweight CPU inference on Render (no PyTorch needed at runtime!)
    onnx_path = out_dir / "seq_net.onnx"
    dummy_seq = torch.zeros((1, SEQ_LEN, SEQ_DIM), dtype=torch.float32)
    dummy_tab = torch.zeros((1, NUM_FEATURES), dtype=torch.float32)
    torch.onnx.export(
        model_cpu,
        (dummy_seq, dummy_tab),
        str(onnx_path),
        input_names=["seq", "tab"],
        output_names=["out"],
        dynamic_axes={"seq": {0: "batch"}, "tab": {0: "batch"}, "out": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    np.savez_compressed(out_dir / "seq_norm.npz", mean=mean.astype(np.float32), std=std.astype(np.float32))

    # Verify ONNX Runtime parity
    import onnxruntime as ort

    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    test_s = np.array(seq_mm[va_idx[:16]], dtype=np.float32)
    test_x = X_norm[va_idx[:16]]
    with torch.no_grad():
        pt_out = model_cpu(torch.from_numpy(test_s), torch.from_numpy(test_x)).numpy()
    ort_out = sess.run(["out"], {"seq": test_s, "tab": test_x})[0]
    max_diff = float(np.max(np.abs(pt_out - ort_out)))
    print(f"[seq] Exported {onnx_path} ({onnx_path.stat().st_size / 1024:.0f} KB) | ONNX parity max_diff={max_diff:.2e}", flush=True)

    # Run full-dataset inference so `train_watch.py` and `evaluate.py` have aligned ensemble predictions
    all_out = np.zeros((len(X), 4), dtype=np.float32)
    bs_inf = 2048
    for i in range(0, len(X), bs_inf):
        j = min(i + bs_inf, len(X))
        sb = np.array(seq_mm[i:j], dtype=np.float32)
        xb = X_norm[i:j]
        all_out[i:j] = sess.run(["out"], {"seq": sb, "tab": xb})[0]

    d_mu = 6.0 * np.tanh(all_out[:, 0] / 6.0)
    d_lsd = 0.25 * np.tanh(all_out[:, 1])
    d_ot = 0.6 * np.tanh(all_out[:, 2])
    burst_prob = expit(all_out[:, 3]).astype(np.float32)

    ens_mu = (gbdt_mu + d_mu).astype(np.float32)
    ens_sd = np.clip(gbdt_sd * np.exp(d_lsd), 0.35, 60.0).astype(np.float32)
    ens_p_ot = expit(gbdt_ot_logit + d_ot).astype(np.float32)

    np.savez_compressed(
        data_dir / "seq_preds.npz",
        d_mu=d_mu.astype(np.float32),
        d_lsd=d_lsd.astype(np.float32),
        d_ot=d_ot.astype(np.float32),
        burst_prob=burst_prob,
        ens_mu=ens_mu,
        ens_sd=ens_sd,
        ens_p_ot=ens_p_ot,
    )

    rmse_gbdt_va = float(np.sqrt(np.mean((y_reg[va_idx] - gbdt_mu[va_idx]) ** 2)))
    rmse_ens_va = float(np.sqrt(np.mean((y_reg[va_idx] - ens_mu[va_idx]) ** 2)))
    meta_out = {
        "best_val_loss": round(best_val, 5),
        "onnx_max_diff": max_diff,
        "val_rmse_gbdt": round(rmse_gbdt_va, 4),
        "val_rmse_ensemble": round(rmse_ens_va, 4),
        "onnx_kb": round(onnx_path.stat().st_size / 1024, 1),
    }
    (out_dir / "seq_meta.json").write_text(json.dumps(meta_out, indent=2))
    print("[seq] Summary:", json.dumps(meta_out, indent=2), flush=True)
    return meta_out


def main() -> None:
    parser = argparse.ArgumentParser(description="Train PyTorch Play-by-Play Sequence Net")
    parser.add_argument("--data", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR)
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--lr", type=float, default=1.5e-3)
    parser.add_argument("--device", type=str, default="auto")
    args = parser.parse_args()
    train_sequence_net(args.data, args.out, args.epochs, args.batch_size, args.lr, args.device)


if __name__ == "__main__":
    main()
