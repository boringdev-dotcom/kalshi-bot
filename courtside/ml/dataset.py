"""Build leakage-free chronological training/validation/test datasets from `espn_games.sqlite`.

Usage:
    python -m courtside.ml.dataset
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import numpy as np

from .collect import DEFAULT_DB
from .features import NUM_FEATURES, SEQ_DIM, SEQ_LEN, PlayerPriorState, TeamPriorState, replay_game_samples

DEFAULT_OUT = Path("data/ml/dataset")

# Chronological split boundaries (zero game overlap across splits)
VAL_START_DATE = "20251020"   # Start of 2025-26 season
TEST_START_DATE = "20260215"  # Post All-Star 2025-26 + 2026 playoffs + 2026-27 season


def build_dataset(
    db_path: Path = DEFAULT_DB,
    out_dir: Path = DEFAULT_OUT,
    q13_step_sec: float = 45.0,
    q4_step_sec: float = 15.0,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM games ORDER BY start_time ASC, game_date ASC, espn_id ASC").fetchall()
    conn.close()

    prior_state = TeamPriorState()
    player_prior_state = PlayerPriorState()
    t0 = time.monotonic()

    feats: list[np.ndarray] = []
    seq_chunks: list[np.ndarray] = []
    seqs_buf: list[np.ndarray] = []
    meta_cols: dict[str, list[Any]] = {
        "game_idx": [],
        "season": [],
        "split": [],  # 0=train, 1=val, 2=test
        "period": [],
        "secs_left_game": [],
        "secs_left_q": [],
        "current_total": [],
        "current_margin": [],
        "pregame_total": [],
        "pregame_spread": [],
        "q_points": [],
        "q_margin": [],
        "reg_rem_pts": [],
        "final_rem_pts": [],
        "went_ot": [],
        "final_rem_margin": [],
        "q_rem_pts": [],
        "q_rem_margin": [],
    }
    ot_extras: list[float] = []
    game_ids: list[str] = []

    for g_idx, r in enumerate(rows):
        row = dict(r)
        gdate = row["game_date"]
        if gdate < VAL_START_DATE:
            split = 0
        elif gdate < TEST_START_DATE:
            split = 1
        else:
            split = 2

        samples, summary = replay_game_samples(
            row,
            prior_state,
            player_priors=player_prior_state,
            q13_step_sec=q13_step_sec,
            q4_step_sec=q4_step_sec,
            include_seq=True,
        )
        # Strictly update team AND player priors AFTER replaying this game (zero lookahead!)
        if summary:
            prior_state.update_after_game(
                row["home"],
                row["away"],
                summary["reg_total"],
                summary["q4_total"],
                summary["three_rate"],
                summary["fta_rate"],
                home_reg_pts=summary.get("home_reg_pts"),
                away_reg_pts=summary.get("away_reg_pts"),
                team_poss=summary.get("team_poss"),
                game_date=str(summary.get("game_date") or row.get("game_date") or ""),
            )
            if summary.get("player_stints"):
                player_prior_state.update_after_game(summary["player_stints"])
            if split == 0 and row["periods"] > 4:
                ot_pts = (row["home_score"] + row["away_score"]) - summary["reg_total"]
                if 4.0 <= ot_pts <= 80.0:
                    ot_extras.append(float(ot_pts))

        if not samples:
            continue
        game_ids.append(row["game_id"])
        real_g_idx = len(game_ids) - 1

        for s in samples:
            feats.append(s["feat"])
            seqs_buf.append(s["seq"].astype(np.float16))
            meta_cols["game_idx"].append(real_g_idx)
            meta_cols["season"].append(s["season"])
            meta_cols["split"].append(split)
            for k in (
                "period", "secs_left_game", "secs_left_q", "current_total", "current_margin",
                "pregame_total", "pregame_spread", "q_points", "q_margin",
                "reg_rem_pts", "final_rem_pts", "went_ot", "final_rem_margin",
                "q_rem_pts", "q_rem_margin",
            ):
                meta_cols[k].append(s[k])
        if len(seqs_buf) >= 25000:
            seq_chunks.append(np.stack(seqs_buf, axis=0))
            seqs_buf.clear()

        if (g_idx + 1) % 1000 == 0:
            print(f"[dataset] replayed {g_idx + 1}/{len(rows)} games -> {len(feats):,} snapshots ({time.monotonic() - t0:.1f}s)", flush=True)

    if seqs_buf:
        seq_chunks.append(np.stack(seqs_buf, axis=0))
        seqs_buf.clear()

    X = np.stack(feats, axis=0).astype(np.float32)
    assert X.shape[1] == NUM_FEATURES
    np.save(out_dir / "X.npy", X)

    total_n = len(X)
    seq_mm = np.lib.format.open_memmap(
        out_dir / "seq.npy", mode="w+", dtype=np.float16, shape=(total_n, SEQ_LEN, SEQ_DIM)
    )
    pos = 0
    for ch in seq_chunks:
        assert ch.shape[1:] == (SEQ_LEN, SEQ_DIM)
        seq_mm[pos : pos + len(ch)] = ch
        pos += len(ch)
    seq_mm.flush()
    del seq_mm, seq_chunks
    np.savez_compressed(
        out_dir / "meta.npz",
        game_idx=np.asarray(meta_cols["game_idx"], dtype=np.int32),
        season=np.asarray(meta_cols["season"], dtype=np.int16),
        split=np.asarray(meta_cols["split"], dtype=np.int8),
        period=np.asarray(meta_cols["period"], dtype=np.int8),
        secs_left_game=np.asarray(meta_cols["secs_left_game"], dtype=np.float32),
        secs_left_q=np.asarray(meta_cols["secs_left_q"], dtype=np.float32),
        current_total=np.asarray(meta_cols["current_total"], dtype=np.float32),
        current_margin=np.asarray(meta_cols["current_margin"], dtype=np.float32),
        pregame_total=np.asarray(meta_cols["pregame_total"], dtype=np.float32),
        pregame_spread=np.asarray(meta_cols["pregame_spread"], dtype=np.float32),
        q_points=np.asarray(meta_cols["q_points"], dtype=np.float32),
        q_margin=np.asarray(meta_cols["q_margin"], dtype=np.float32),
        reg_rem_pts=np.asarray(meta_cols["reg_rem_pts"], dtype=np.float32),
        final_rem_pts=np.asarray(meta_cols["final_rem_pts"], dtype=np.float32),
        went_ot=np.asarray(meta_cols["went_ot"], dtype=np.int8),
        final_rem_margin=np.asarray(meta_cols["final_rem_margin"], dtype=np.float32),
        q_rem_pts=np.asarray(meta_cols["q_rem_pts"], dtype=np.float32),
        q_rem_margin=np.asarray(meta_cols["q_rem_margin"], dtype=np.float32),
    )

    ot_mean = float(np.mean(ot_extras)) if ot_extras else 24.5
    ot_sd = float(np.std(ot_extras)) if ot_extras else 9.5

    split_arr = np.asarray(meta_cols["split"], dtype=np.int8)
    gidx_arr = np.asarray(meta_cols["game_idx"], dtype=np.int32)
    info = {
        "n_games": len(game_ids),
        "n_samples": int(len(X)),
        "train_samples": int(np.sum(split_arr == 0)),
        "val_samples": int(np.sum(split_arr == 1)),
        "test_samples": int(np.sum(split_arr == 2)),
        "train_games": int(len(np.unique(gidx_arr[split_arr == 0]))),
        "val_games": int(len(np.unique(gidx_arr[split_arr == 1]))),
        "test_games": int(len(np.unique(gidx_arr[split_arr == 2]))),
        "ot_mean": round(ot_mean, 3),
        "ot_sd": round(ot_sd, 3),
        "ot_train_count": len(ot_extras),
        "val_start_date": VAL_START_DATE,
        "test_start_date": TEST_START_DATE,
    }
    (out_dir / "info.json").write_text(json.dumps(info, indent=2))
    (out_dir / "team_priors.json").write_text(json.dumps(prior_state.to_dict(), indent=2))
    (out_dir / "player_priors.json").write_text(json.dumps(player_prior_state.to_dict(), indent=2))
    print(f"[dataset] Built in {time.monotonic() - t0:.1f}s ({len(player_prior_state.to_dict()):,} players tracked):", json.dumps(info, indent=2))
    return info


def load_dataset(out_dir: Path = DEFAULT_OUT, load_seq: bool = False) -> tuple[np.ndarray, dict[str, np.ndarray], Any, dict[str, Any]]:
    X = np.load(out_dir / "X.npy", mmap_mode="r")
    meta_z = np.load(out_dir / "meta.npz")
    meta = {k: meta_z[k] for k in meta_z.files}
    seq = np.load(out_dir / "seq.npy", mmap_mode="r") if load_seq else None
    info = json.loads((out_dir / "info.json").read_text())
    return X, meta, seq, info


def main() -> None:
    parser = argparse.ArgumentParser(description="Build chronological NBA live ML dataset")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    build_dataset(args.db, args.out)


if __name__ == "__main__":
    main()
