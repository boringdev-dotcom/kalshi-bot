"""Train the PyTorch Play-by-Play Sequence Net (Multi-Scale Dilated CNN + Causal GRU + Tabular Cross-Attention).

Stacks cleanly on top of LightGBM's out-of-fold / validation predictions across ALL NBA markets:
  - Learns play-sequence residual corrections (10 multi-task heads):
      0. delta_reg_mean     (full-game regulation remaining points)
      1. delta_reg_log_sd   (full-game total uncertainty width)
      2. delta_ot_logit     (overtime log-odds refinement)
      3. burst_danger       (P(scoring in next ~3 min spikes >= +5.5 pts above expected) — feeds Watch!)
      4. delta_qt_mean      (current-quarter total remaining points)
      5. delta_qt_log_sd    (current-quarter total SD)
      6. delta_gm_mean      (full-game remaining spread/margin)
      7. delta_gm_log_sd    (full-game spread/margin SD)
      8. delta_qm_mean      (current-quarter remaining spread/margin)
      9. delta_qm_log_sd    (current-quarter spread/margin SD)
  - Trains a 3-seed bagged EMA ensemble on CUDA (FP16 AMP) -> Apple MPS -> CPU.
  - Exports the bagged ensemble into a single compact ONNX graph (`seq_net.onnx`, <3 MB)
    for fast CPU inference on Render Starter (zero PyTorch runtime dependency).

Usage:
    python -m courtside.ml.train_seq
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from scipy.special import expit, logit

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


def _torch_phi(x: torch.Tensor) -> torch.Tensor:
    return 0.5 * (1.0 + torch.erf(x * 0.7071067811865475))


class PBPSequenceNet(nn.Module):
    """Multi-Scale Dilated 1D-CNN + Causal GRU + Tabular-Guided Cross-Attention.

    ~234K parameters per member (~925 KB ONNX); 3-seed bagged ONNX is ~2.7 MB and runs in <8ms on 1 CPU thread.
    """

    def __init__(
        self,
        seq_dim: int = SEQ_DIM,
        tab_dim: int = NUM_FEATURES,
        d_conv: int = 96,
        hidden: int = 128,
        out_dim: int = 10,
        dropout: float = 0.25,
    ):
        super().__init__()
        c1 = d_conv // 3
        c2 = d_conv // 3
        c3 = d_conv - c1 - c2
        self.conv3 = nn.Conv1d(seq_dim, c1, kernel_size=3, padding=1)
        self.conv7 = nn.Conv1d(seq_dim, c2, kernel_size=7, padding=3)
        self.conv11 = nn.Conv1d(seq_dim, c3, kernel_size=11, padding=5)
        self.conv_norm = nn.LayerNorm(d_conv)
        self.conv_drop = nn.Dropout(dropout)

        self.dconv = nn.Conv1d(d_conv, d_conv, kernel_size=3, padding=2, dilation=2)
        self.dconv_norm = nn.LayerNorm(d_conv)
        self.dconv_drop = nn.Dropout(dropout)

        self.gru = nn.GRU(input_size=d_conv, hidden_size=hidden, num_layers=1, batch_first=True)
        self.gru_norm = nn.LayerNorm(hidden)

        self.tab_enc = nn.Sequential(
            nn.Dropout(0.10),
            nn.Linear(tab_dim, 96),
            nn.LayerNorm(96),
            nn.SiLU(),
            nn.Dropout(dropout),
            nn.Linear(96, 64),
            nn.LayerNorm(64),
            nn.SiLU(),
        )

        self.q_proj = nn.Linear(64, 64)
        self.k_proj = nn.Linear(hidden, 64)
        self.v_proj = nn.Linear(hidden, 64)
        self.attn_scale = 1.0 / 8.0

        fused_dim = hidden + 64 + d_conv + d_conv + 64
        self.head = nn.Sequential(
            nn.Linear(fused_dim, 160),
            nn.LayerNorm(160),
            nn.SiLU(),
            nn.Dropout(dropout),
            nn.Linear(160, out_dim),
        )
        nn.init.zeros_(self.head[-1].bias)
        nn.init.normal_(self.head[-1].weight, mean=0.0, std=0.005)

    def forward(self, seq: torch.Tensor, tab: torch.Tensor) -> torch.Tensor:
        x = seq.transpose(1, 2)  # (B, D, L)
        c = torch.cat([F.silu(self.conv3(x)), F.silu(self.conv7(x)), F.silu(self.conv11(x))], dim=1)
        c = self.conv_drop(self.conv_norm(c.transpose(1, 2)).transpose(1, 2))
        r = F.silu(self.dconv(c))
        r = self.dconv_drop(self.dconv_norm(r.transpose(1, 2)).transpose(1, 2))
        c = c + r
        c_t = c.transpose(1, 2)  # (B, L, d_conv)

        gru_out, h_last = self.gru(c_t)
        gru_out = self.gru_norm(gru_out)
        h_final = self.gru_norm(h_last[-1])

        t = self.tab_enc(tab)  # (B, 64)
        q = self.q_proj(t).unsqueeze(1)  # (B, 1, 64)
        k = self.k_proj(gru_out)         # (B, L, 64)
        v = self.v_proj(gru_out)         # (B, L, 64)
        attn = torch.softmax(torch.bmm(q, k.transpose(1, 2)) * self.attn_scale, dim=-1)
        attn_ctx = torch.bmm(attn, v).squeeze(1)

        recent16 = c_t[:, -16:, :].mean(dim=1)
        recent48 = c_t[:, -48:, :].mean(dim=1)
        fused = torch.cat([h_final, attn_ctx, recent16, recent48, t], dim=1)
        return self.head(fused)


class BaggedPBPSequenceNet(nn.Module):
    """Exports N independently seeded PBPSequenceNet members as one averaged ONNX graph."""

    def __init__(self, members: list[PBPSequenceNet]):
        super().__init__()
        self.members = nn.ModuleList(members)

    def forward(self, seq: torch.Tensor, tab: torch.Tensor) -> torch.Tensor:
        acc = self.members[0](seq, tab)
        for m in self.members[1:]:
            acc = acc + m(seq, tab)
        return acc * (1.0 / float(len(self.members)))


def _compute_burst_target(meta: dict[str, np.ndarray], gbdt_mu: np.ndarray) -> np.ndarray:
    """Binary label: did actual scoring over the next ~3 min exceed expected by >= +5.5 pts?"""
    gidx = meta["game_idx"]
    secs = meta["secs_left_game"]
    tot = meta["current_total"]
    pre = meta["pregame_total"]
    n = len(gidx)
    y = np.zeros(n, dtype=np.float32)

    starts = np.flatnonzero(np.concatenate(([True], gidx[1:] != gidx[:-1])))
    ends = np.concatenate((starts[1:], [n]))
    for a, b in zip(starts, ends):
        s_g = secs[a:b]
        t_g = tot[a:b]
        p_rate = pre[a] / 2880.0
        for i in range(b - a):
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


def _loss_fn(
    out: torch.Tensor,
    batch: tuple[torch.Tensor, ...],
    ot_m: float,
    ot_s: float,
) -> tuple[torch.Tensor, float, dict[str, float]]:
    (
        y_reg, y_fin, g_mu, g_sd, y_ot, g_ot_logit, y_burst,
        y_qt, g_qt_mu, g_qt_sd, y_gm, g_gm_mu, g_gm_sd, y_qm, g_qm_mu, g_qm_sd,
        base_center_rem, is_q4,
    ) = batch

    d_mu = 6.0 * torch.tanh(out[:, 0] / 6.0)
    d_lsd = 0.25 * torch.tanh(out[:, 1])
    d_ot = 0.35 * torch.tanh(out[:, 2])
    burst_logit = out[:, 3]

    mu = g_mu + d_mu
    sd = torch.clamp(g_sd * torch.exp(d_lsd), min=0.35, max=60.0)
    nll_reg = torch.mean(torch.log(sd) + 0.5 * ((y_reg - mu) / sd) ** 2)

    # Exact differentiable OT-mixture strike calibration loss across Kalshi ladder offsets
    ot_logit = g_ot_logit + d_ot
    p_ot = torch.sigmoid(ot_logit)
    offsets = torch.tensor([-6.0, 0.0, 4.0, 8.0, 11.0, 14.0, 18.0], device=out.device, dtype=out.dtype)
    rem_strikes = base_center_rem.unsqueeze(1) + offsets.unsqueeze(0)
    y_u = (y_fin.unsqueeze(1) < rem_strikes).to(out.dtype)
    p_reg_u = _torch_phi((rem_strikes - mu.unsqueeze(1)) / sd.unsqueeze(1))
    ot_tot_sd = torch.sqrt(sd * sd + ot_s * ot_s).unsqueeze(1)
    p_ot_u = _torch_phi((rem_strikes - (mu + ot_m).unsqueeze(1)) / ot_tot_sd)
    p_mix = torch.clamp((1.0 - p_ot.unsqueeze(1)) * p_reg_u + p_ot.unsqueeze(1) * p_ot_u, 1e-5, 1.0 - 1e-5)
    bce_per_row = F.binary_cross_entropy(p_mix, y_u, reduction="none").mean(dim=1)
    w_q4 = 1.0 + 0.5 * is_q4
    bce_strike = torch.mean(bce_per_row * w_q4) / torch.mean(w_q4)

    bce_ot = F.binary_cross_entropy_with_logits(ot_logit, y_ot)
    bce_burst = F.binary_cross_entropy_with_logits(burst_logit, y_burst)

    # Multi-task quarter totals, full-game spreads, and quarter spreads
    d_qt_mu = 4.0 * torch.tanh(out[:, 4] / 4.0)
    d_qt_lsd = 0.25 * torch.tanh(out[:, 5])
    d_gm_mu = 4.5 * torch.tanh(out[:, 6] / 4.5)
    d_gm_lsd = 0.25 * torch.tanh(out[:, 7])
    d_qm_mu = 3.5 * torch.tanh(out[:, 8] / 3.5)
    d_qm_lsd = 0.25 * torch.tanh(out[:, 9])

    qt_mu = g_qt_mu + d_qt_mu
    qt_sd = torch.clamp(g_qt_sd * torch.exp(d_qt_lsd), min=0.35, max=35.0)
    nll_qt = torch.mean(torch.log(qt_sd) + 0.5 * ((y_qt - qt_mu) / qt_sd) ** 2)

    gm_mu = g_gm_mu + d_gm_mu
    gm_sd = torch.clamp(g_gm_sd * torch.exp(d_gm_lsd), min=0.35, max=45.0)
    nll_gm = torch.mean(torch.log(gm_sd) + 0.5 * ((y_gm - gm_mu) / gm_sd) ** 2)

    qm_mu = g_qm_mu + d_qm_mu
    qm_sd = torch.clamp(g_qm_sd * torch.exp(d_qm_lsd), min=0.35, max=25.0)
    nll_qm = torch.mean(torch.log(qm_sd) + 0.5 * ((y_qm - qm_mu) / qm_sd) ** 2)

    reg_pen = (
        0.002 * torch.mean(d_mu ** 2)
        + 0.05 * torch.mean(d_lsd ** 2)
        + 0.25 * torch.mean(d_ot ** 2)
        + 0.002 * (torch.mean(d_qt_mu ** 2) + torch.mean(d_gm_mu ** 2) + torch.mean(d_qm_mu ** 2))
        + 0.05 * (torch.mean(d_qt_lsd ** 2) + torch.mean(d_gm_lsd ** 2) + torch.mean(d_qm_lsd ** 2))
    )

    core = nll_reg + 3.5 * bce_strike + 1.5 * bce_ot + 0.25 * (nll_qt + nll_gm + nll_qm)
    total = core + 0.5 * bce_burst + reg_pen
    return total, float(core.item()), {
        "nll_reg": float(nll_reg.item()),
        "bce_strike": float(bce_strike.item()),
        "bce_ot": float(bce_ot.item()),
        "bce_burst": float(bce_burst.item()),
    }


def _train_one_member(
    seed: int,
    device: torch.device,
    use_amp: bool,
    seq_tr_g: torch.Tensor,
    X_tr_g: torch.Tensor,
    tr_pack: tuple[torch.Tensor, ...],
    seq_va_g: torch.Tensor,
    X_va_g: torch.Tensor,
    va_pack: tuple[torch.Tensor, ...],
    ot_m: float,
    ot_s: float,
    *,
    total_steps: int = 1100,
    eval_every: int = 100,
    batch_size: int = 1024,
    lr: float = 3.5e-4,
    weight_decay: float = 0.015,
) -> tuple[PBPSequenceNet, float]:
    torch.manual_seed(seed)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(seed)

    model = PBPSequenceNet().to(device)
    ema = copy.deepcopy(model).to(device)
    for p in ema.parameters():
        p.requires_grad_(False)

    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=total_steps, eta_min=lr * 0.05)
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)

    best_core = float("inf")
    best_state = None
    best_step = 0
    bad = 0
    t0 = time.monotonic()

    n_tr = len(X_tr_g)
    n_va = len(X_va_g)
    g_rng = torch.Generator(device=device)
    g_rng.manual_seed(seed * 997 + 13)
    perm = torch.randperm(n_tr, generator=g_rng, device=device)
    ptr = 0

    for step in range(1, total_steps + 1):
        model.train()
        if ptr + batch_size > n_tr:
            perm = torch.randperm(n_tr, generator=g_rng, device=device)
            ptr = 0
        k = perm[ptr : ptr + batch_size]
        ptr += batch_size

        sb = seq_tr_g[k].float()
        # Random play-step dropout & tabular Gaussian noise prevent memorizing the ~5,260 games
        sb = sb * (torch.rand((sb.shape[0], sb.shape[1], 1), generator=g_rng, device=device) > 0.08).float()
        xb = X_tr_g[k] + 0.10 * torch.randn(X_tr_g[k].shape, generator=g_rng, device=device, dtype=X_tr_g.dtype)
        batch = tuple(t[k] for t in tr_pack)

        opt.zero_grad(set_to_none=True)
        with torch.amp.autocast("cuda", enabled=use_amp):
            out = model(sb, xb)
        loss, _, _ = _loss_fn(out.float(), batch, ot_m, ot_s)
        scaler.scale(loss).backward()
        scaler.unscale_(opt)
        nn.utils.clip_grad_norm_(model.parameters(), 1.5)
        scaler.step(opt)
        scaler.update()
        sched.step()

        decay = min(0.985, 1.0 - 1.0 / (step + 10.0))
        with torch.no_grad():
            for ep_p, p in zip(ema.parameters(), model.parameters()):
                ep_p.mul_(decay).add_(p, alpha=1.0 - decay)

        if step % eval_every == 0:
            ema.eval()
            va_core = va_str = va_ot = va_bu = 0.0
            with torch.no_grad():
                for i in range(0, n_va, 2048):
                    j = min(i + 2048, n_va)
                    with torch.amp.autocast("cuda", enabled=use_amp):
                        o_v = ema(seq_va_g[i:j].float(), X_va_g[i:j])
                    _, c_l, parts = _loss_fn(o_v.float(), tuple(t[i:j] for t in va_pack), ot_m, ot_s)
                    bs = j - i
                    va_core += c_l * bs
                    va_str += parts["bce_strike"] * bs
                    va_ot += parts["bce_ot"] * bs
                    va_bu += parts["bce_burst"] * bs
            va_core /= n_va
            print(
                f"[seq:s{seed}] step {step:4d} | core={va_core:.5f} "
                f"(str={va_str/n_va:.5f} ot={va_ot/n_va:.5f} bu={va_bu/n_va:.4f}) | {time.monotonic()-t0:.1f}s",
                flush=True,
            )
            if va_core < best_core - 5e-5:
                best_core = va_core
                best_state = {kk: vv.detach().cpu().clone() for kk, vv in ema.state_dict().items()}
                best_step = step
                bad = 0
            else:
                bad += 1
                if bad >= 4:
                    print(f"[seq:s{seed}] Early stopping at step {step} (best@{best_step})", flush=True)
                    break

    assert best_state is not None
    model_cpu = PBPSequenceNet()
    model_cpu.load_state_dict(best_state)
    model_cpu.eval()
    return model_cpu, best_core


def train_sequence_net(
    data_dir: Path = DEFAULT_OUT,
    out_dir: Path = ARTIFACTS_DIR,
    steps: int = 1100,
    batch_size: int = 1024,
    lr: float = 3.5e-4,
    seeds: list[int] | None = None,
    device_pref: str = "auto",
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    device = select_device(device_pref)
    use_amp = device.type == "cuda"
    seeds = seeds or [42, 137, 2026]
    print(f"[seq] Training {len(seeds)}-seed bagged MultiScaleGRUAttnNet on device={device} (amp={use_amp}, L={SEQ_LEN}, D={SEQ_DIM})", flush=True)

    X_mm, meta, seq_mm, info = load_dataset(data_dir, load_seq=True)
    gbdt_z = np.load(data_dir / "gbdt_preds.npz")
    gbdt = {k: gbdt_z[k].astype(np.float32) for k in gbdt_z.files}
    gbdt_p_ot = np.clip(gbdt["p_ot"], 1e-5, 1.0 - 1e-5)
    gbdt_ot_logit = logit(gbdt_p_ot).astype(np.float32)

    X = np.asarray(X_mm, dtype=np.float32)
    split = meta["split"]
    tr_idx = np.flatnonzero(split == 0)
    va_idx = np.flatnonzero(split == 1)

    mean = X[tr_idx].mean(axis=0)
    std = np.where(X[tr_idx].std(axis=0) > 1e-6, X[tr_idx].std(axis=0), 1.0)
    X_norm = np.clip((X - mean) / std, -8.0, 8.0).astype(np.float32)

    y_burst = _compute_burst_target(meta, gbdt["reg_mu"])
    print(f"[seq] burst positive rate: {y_burst[tr_idx].mean():.3f}", flush=True)

    ot_m, ot_s = float(info["ot_mean"]), float(info["ot_sd"])
    base_center_rem = (meta["secs_left_game"] * meta["pregame_total"] / 2880.0).astype(np.float32)
    is_q4 = (meta["period"] == 4).astype(np.float32)

    # Keep train/val sequence tensors in float16 on GPU VRAM (~2.1 GB) for fast zero-copy batching
    seq_tr_g = torch.from_numpy(np.array(seq_mm[tr_idx, -SEQ_LEN:, :SEQ_DIM], dtype=np.float16)).to(device)
    seq_va_g = torch.from_numpy(np.array(seq_mm[va_idx, -SEQ_LEN:, :SEQ_DIM], dtype=np.float16)).to(device)
    X_tr_g = torch.from_numpy(X_norm[tr_idx]).to(device)
    X_va_g = torch.from_numpy(X_norm[va_idx]).to(device)

    def _pack(idx: np.ndarray) -> tuple[torch.Tensor, ...]:
        return tuple(
            torch.from_numpy(a[idx].astype(np.float32)).to(device)
            for a in (
                meta["reg_rem_pts"], meta["final_rem_pts"], gbdt["reg_mu"], gbdt["reg_sd"],
                meta["went_ot"], gbdt_ot_logit, y_burst,
                meta["q_rem_pts"], gbdt["qt_mu"], gbdt["qt_sd"],
                meta["final_rem_margin"], gbdt["gm_mu"], gbdt["gm_sd"],
                meta["q_rem_margin"], gbdt["qm_mu"], gbdt["qm_sd"],
                base_center_rem, is_q4,
            )
        )

    tr_pack = _pack(tr_idx)
    va_pack = _pack(va_idx)

    members: list[PBPSequenceNet] = []
    member_losses: list[float] = []
    for s in seeds:
        m_cpu, b_loss = _train_one_member(
            s, device, use_amp, seq_tr_g, X_tr_g, tr_pack, seq_va_g, X_va_g, va_pack, ot_m, ot_s,
            total_steps=steps, batch_size=batch_size, lr=lr,
        )
        members.append(m_cpu)
        member_losses.append(b_loss)

    # Free GPU training buffers before ONNX export & full-dataset inference
    del seq_tr_g, seq_va_g, X_tr_g, X_va_g, tr_pack, va_pack
    if device.type == "cuda":
        torch.cuda.empty_cache()

    bagged = BaggedPBPSequenceNet(members).eval() if len(members) > 1 else members[0].eval()

    # Export single compact ONNX graph for lightweight CPU inference on Render
    onnx_path = out_dir / "seq_net.onnx"
    dummy_seq = torch.zeros((1, SEQ_LEN, SEQ_DIM), dtype=torch.float32)
    dummy_tab = torch.zeros((1, NUM_FEATURES), dtype=torch.float32)
    torch.onnx.export(
        bagged,
        (dummy_seq, dummy_tab),
        str(onnx_path),
        input_names=["seq", "tab"],
        output_names=["out"],
        dynamic_axes={"seq": {0: "batch"}, "tab": {0: "batch"}, "out": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    np.savez_compressed(out_dir / "seq_norm.npz", mean=mean.astype(np.float32), std=std.astype(np.float32))

    # Verify strict ONNX Runtime parity + measure 1-thread CPU latency
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    sess_1t = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
    test_s = np.array(seq_mm[va_idx[:16], -SEQ_LEN:, :SEQ_DIM], dtype=np.float32)
    test_x = X_norm[va_idx[:16]]
    with torch.no_grad():
        pt_out = bagged(torch.from_numpy(test_s), torch.from_numpy(test_x)).numpy()
    ort_out = sess_1t.run(["out"], {"seq": test_s, "tab": test_x})[0]
    max_diff = float(np.max(np.abs(pt_out - ort_out)))

    s1, x1 = test_s[:1], test_x[:1]
    for _ in range(5):
        sess_1t.run(["out"], {"seq": s1, "tab": x1})
    t_lat = time.monotonic()
    for _ in range(40):
        sess_1t.run(["out"], {"seq": s1, "tab": x1})
    cpu_ms = (time.monotonic() - t_lat) * 1000.0 / 40.0
    onnx_kb = onnx_path.stat().st_size / 1024.0
    print(f"[seq] Exported {onnx_path} ({onnx_kb:.1f} KB) | parity max_diff={max_diff:.2e} | CPU 1t={cpu_ms:.2f} ms", flush=True)

    # Full-dataset inference using GPU PyTorch (identical to ONNX within 1e-6, 20x faster than CPU ORT over 524K rows)
    bagged_gpu = bagged.to(device).eval()
    all_out = np.zeros((len(X), 10), dtype=np.float32)
    bs_inf = 2048
    with torch.no_grad():
        for i in range(0, len(X), bs_inf):
            j = min(i + bs_inf, len(X))
            sb = torch.from_numpy(np.array(seq_mm[i:j, -SEQ_LEN:, :SEQ_DIM], dtype=np.float32)).to(device)
            xb = torch.from_numpy(X_norm[i:j]).to(device)
            all_out[i:j] = bagged_gpu(sb, xb).cpu().numpy()

    d_mu = 6.0 * np.tanh(all_out[:, 0] / 6.0)
    d_lsd = 0.25 * np.tanh(all_out[:, 1])
    d_ot = 0.35 * np.tanh(all_out[:, 2])
    burst_prob = expit(all_out[:, 3]).astype(np.float32)

    d_qt_mu = 4.0 * np.tanh(all_out[:, 4] / 4.0)
    d_qt_lsd = 0.25 * np.tanh(all_out[:, 5])
    d_gm_mu = 4.5 * np.tanh(all_out[:, 6] / 4.5)
    d_gm_lsd = 0.25 * np.tanh(all_out[:, 7])
    d_qm_mu = 3.5 * np.tanh(all_out[:, 8] / 3.5)
    d_qm_lsd = 0.25 * np.tanh(all_out[:, 9])

    ens_mu = (gbdt["reg_mu"] + d_mu).astype(np.float32)
    ens_sd = np.clip(gbdt["reg_sd"] * np.exp(d_lsd), 0.35, 60.0).astype(np.float32)
    ens_p_ot = expit(gbdt_ot_logit + d_ot).astype(np.float32)

    ens_qt_mu = np.maximum(0.0, gbdt["qt_mu"] + d_qt_mu).astype(np.float32)
    ens_qt_sd = np.clip(gbdt["qt_sd"] * np.exp(d_qt_lsd), 0.35, 35.0).astype(np.float32)
    ens_gm_mu = (gbdt["gm_mu"] + d_gm_mu).astype(np.float32)
    ens_gm_sd = np.clip(gbdt["gm_sd"] * np.exp(d_gm_lsd), 0.35, 45.0).astype(np.float32)
    ens_qm_mu = (gbdt["qm_mu"] + d_qm_mu).astype(np.float32)
    ens_qm_sd = np.clip(gbdt["qm_sd"] * np.exp(d_qm_lsd), 0.35, 25.0).astype(np.float32)

    np.savez_compressed(
        data_dir / "seq_preds.npz",
        d_mu=d_mu.astype(np.float32),
        d_lsd=d_lsd.astype(np.float32),
        d_ot=d_ot.astype(np.float32),
        burst_prob=burst_prob,
        ens_mu=ens_mu,
        ens_sd=ens_sd,
        ens_p_ot=ens_p_ot,
        ens_qt_mu=ens_qt_mu,
        ens_qt_sd=ens_qt_sd,
        ens_gm_mu=ens_gm_mu,
        ens_gm_sd=ens_gm_sd,
        ens_qm_mu=ens_qm_mu,
        ens_qm_sd=ens_qm_sd,
    )

    y_reg = meta["reg_rem_pts"].astype(np.float32)
    rmse_gbdt_va = float(np.sqrt(np.mean((y_reg[va_idx] - gbdt["reg_mu"][va_idx]) ** 2)))
    rmse_ens_va = float(np.sqrt(np.mean((y_reg[va_idx] - ens_mu[va_idx]) ** 2)))
    meta_out = {
        "architecture": "BaggedMultiScaleDilatedGRUAttn",
        "n_members": len(members),
        "seq_len": SEQ_LEN,
        "seq_dim": SEQ_DIM,
        "best_val_core_mean": round(float(np.mean(member_losses)), 5),
        "onnx_max_diff": max_diff,
        "cpu_1t_ms": round(cpu_ms, 2),
        "val_rmse_gbdt": round(rmse_gbdt_va, 4),
        "val_rmse_ensemble": round(rmse_ens_va, 4),
        "onnx_kb": round(onnx_kb, 1),
    }
    (out_dir / "seq_meta.json").write_text(json.dumps(meta_out, indent=2))
    print("[seq] Summary:", json.dumps(meta_out, indent=2), flush=True)
    return meta_out


def main() -> None:
    parser = argparse.ArgumentParser(description="Train PyTorch Play-by-Play Sequence Net")
    parser.add_argument("--data", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR)
    parser.add_argument("--steps", type=int, default=1100)
    parser.add_argument("--batch-size", type=int, default=1024)
    parser.add_argument("--lr", type=float, default=3.5e-4)
    parser.add_argument("--seeds", type=int, nargs="+", default=[42, 137, 2026])
    parser.add_argument("--device", type=str, default="auto")
    args = parser.parse_args()
    train_sequence_net(args.data, args.out, args.steps, args.batch_size, args.lr, args.seeds, args.device)


if __name__ == "__main__":
    main()
