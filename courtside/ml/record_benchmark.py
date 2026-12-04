"""Append or update a weekly Apollo benchmark snapshot in benchmark_history.json.

Usage after retraining / re-evaluating:
    python -m courtside.ml.record_benchmark \\
        --version "Apollo v2.1" \\
        --week "W2 · Dec 10" \\
        --notes "Added live Kalshi bid features + 1 week of Dec games"
"""
from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Any

from .predictor import ARTIFACTS_DIR, MODEL_NAME

HISTORY_PATH = ARTIFACTS_DIR / "benchmark_history.json"


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _slug(text: str) -> str:
    out = "".join(c.lower() if c.isalnum() else "-" for c in text).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return out or "run"


def build_snapshot(
    version: str,
    week_label: str,
    notes: str = "",
    run_date: str | None = None,
    artifacts_dir: Path = ARTIFACTS_DIR,
) -> dict[str, Any]:
    eval_rep = _load_json(artifacts_dir / "eval_report.json") or {}
    watch_meta = _load_json(artifacts_dir / "watch_meta.json") or {}
    llm_bench = _load_json(artifacts_dir / "llm_benchmark.json") or []

    totals = eval_rep.get("totals") or {}
    all_q = totals.get("all_quarters") or {}
    q4 = totals.get("q4_only") or {}
    ot = totals.get("overtime") or {}
    trap = eval_rep.get("show_favs_trap_filter") or {}
    w_test = watch_meta.get("test_metrics") or {}

    h2h_row = next(
        (
            r
            for r in llm_bench
            if isinstance(r, dict)
            and any(k in str(r.get("name", "")).lower() for k in ("apollo", "trained ml ensemble"))
        ),
        None,
    )
    head_to_head = None
    if h2h_row:
        head_to_head = {
            "games": int(str(h2h_row.get("valid", "50/50")).split("/")[0] or 50),
            "mae": h2h_row.get("total_mae"),
            "rmse": h2h_row.get("total_rmse"),
            "logloss": h2h_row.get("strike_logloss"),
            "brier": h2h_row.get("strike_brier"),
            "win_rate": h2h_row.get("edge_win_rate"),
            "edge_bets": h2h_row.get("edge_bets"),
            "edge_pnl_cents": h2h_row.get("edge_pnl_cents"),
            "avg_ms": h2h_row.get("avg_ms"),
        }

    return {
        "id": _slug(f"{version}-{week_label}"),
        "version": version,
        "week_label": week_label,
        "date": run_date or date.today().isoformat(),
        "notes": notes,
        "is_baseline": False,
        "test_games": eval_rep.get("test_games"),
        "test_snapshots": eval_rep.get("test_snapshots"),
        "all_q_rmse": all_q.get("ensemble_rmse"),
        "q4_rmse": q4.get("ensemble_rmse"),
        "all_q_logloss": all_q.get("ensemble_logloss"),
        "q4_logloss": q4.get("ensemble_logloss"),
        "ot_q4_logloss": ot.get("q4_ensemble_logloss"),
        "ultra_conf_win_rate": (trap.get("ensemble_ultra_conf_93plus") or {}).get("actual_win_rate"),
        "trap_win_rate": (trap.get("ensemble_flagged_traps_minus3pct") or {}).get("actual_win_rate"),
        "watch_sell_precision": w_test.get("sell_precision"),
        "watch_loser_save_rate": w_test.get("loser_save_rate"),
        "watch_pnl_gain_cents": w_test.get("pnl_gain_cents"),
        "head_to_head": head_to_head,
    }


def record_snapshot(
    version: str,
    week_label: str,
    notes: str = "",
    run_date: str | None = None,
    artifacts_dir: Path = ARTIFACTS_DIR,
) -> dict[str, Any]:
    history_path = artifacts_dir / "benchmark_history.json"
    data = _load_json(history_path) or {"schema_version": 1, "weekly_runs": []}
    snap = build_snapshot(version=version, week_label=week_label, notes=notes, run_date=run_date, artifacts_dir=artifacts_dir)

    runs = [r for r in data.get("weekly_runs", []) if r.get("id") != snap["id"]]
    runs.append(snap)
    data["weekly_runs"] = runs
    data["current_version"] = version
    data["updated_at"] = snap["date"]
    history_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return snap


def _normalize_frontier_row(row: dict[str, Any], current_version: str = MODEL_NAME) -> dict[str, Any]:
    raw = str(row.get("name", ""))
    low = raw.lower()
    if "trained ml ensemble" in low or "apollo" in low:
        label, provider, kind = current_version, "Courtside", "apollo"
    elif "old formula" in low or "totals.py" in low:
        label, provider, kind = "Old Formula", "Baseline", "baseline"
    elif "claude-opus-5.5" in low:
        label, provider, kind = "Claude Opus 5.5", "Anthropic", "llm"
    elif "claude-fable-5.2" in low:
        label, provider, kind = "Claude 5.2 Fable", "Anthropic", "llm"
    elif "gemini-4-neon" in low:
        label, provider, kind = "Gemini 4 Neon", "Google", "llm"
    elif "gemini-4-carbon" in low:
        label, provider, kind = "Gemini 4 Carbon", "Google", "llm"
    elif "gpt-5.6-sol" in low:
        label, provider, kind = "GPT-5.6 Sol", "OpenAI", "llm"
    elif "grok-4.7" in low:
        label, provider, kind = "Grok 4.7", "xAI", "llm"
    else:
        cleaned = raw.replace("OpenRouter ", "")
        label = cleaned.split("/")[-1] if "/" in cleaned else cleaned
        provider = cleaned.split("/")[0].title() if "/" in cleaned else "Model"
        kind = "llm"

    tokens = row.get("tokens") or {}
    return {
        "id": _slug(label),
        "name": label,
        "raw_name": raw,
        "provider": provider,
        "kind": kind,
        "valid": row.get("valid", "50/50"),
        "total_mae": row.get("total_mae"),
        "total_rmse": row.get("total_rmse"),
        "strike_logloss": row.get("strike_logloss"),
        "strike_brier": row.get("strike_brier"),
        "ot_logloss": row.get("ot_logloss"),
        "mean_pred_p_under": row.get("mean_pred_p_under"),
        "actual_under_rate": row.get("actual_under_rate"),
        "cal_bias": row.get("cal_bias"),
        "edge_bets": row.get("edge_bets", 0),
        "edge_win_rate": row.get("edge_win_rate"),
        "edge_pnl_cents": row.get("edge_pnl_cents", 0.0),
        "avg_ms": row.get("avg_ms", 0.0),
        "tokens_in": tokens.get("in", 0),
        "tokens_out": tokens.get("out", 0),
    }


def load_benchmarks_payload(artifacts_dir: Path = ARTIFACTS_DIR) -> dict[str, Any]:
    """Return all benchmark artifacts in one API-ready payload."""
    history = _load_json(artifacts_dir / "benchmark_history.json") or {}
    eval_rep = _load_json(artifacts_dir / "eval_report.json") or {}
    watch_meta = _load_json(artifacts_dir / "watch_meta.json") or {}
    llm_bench = _load_json(artifacts_dir / "llm_benchmark.json") or []

    current_version = history.get("current_version") or MODEL_NAME
    frontier = [
        _normalize_frontier_row(r, current_version=current_version)
        for r in llm_bench
        if isinstance(r, dict)
    ]

    return {
        "current_version": current_version,
        "updated_at": history.get("updated_at") or date.today().isoformat(),
        "weekly_runs": history.get("weekly_runs") or [],
        "frontier_models": frontier,
        "eval_report": eval_rep,
        "watch_test": (watch_meta.get("test_metrics") or {}),
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Record a weekly Apollo benchmark run into benchmark_history.json")
    p.add_argument("--version", default=MODEL_NAME, help="Model version label (e.g. 'Apollo v2.1')")
    p.add_argument("--week", required=True, help="Short weekly label (e.g. 'W2 · Dec 10')")
    p.add_argument("--notes", default="", help="One-line summary of what changed this week")
    p.add_argument("--date", default=None, help="ISO date YYYY-MM-DD (default: today)")
    args = p.parse_args()
    snap = record_snapshot(version=args.version, week_label=args.week, notes=args.notes, run_date=args.date)
    print(f"Recorded {snap['version']} ({snap['week_label']}) -> {HISTORY_PATH}")


if __name__ == "__main__":
    main()
