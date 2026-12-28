"""Phase 0 passive telemetry collector for Apollo v4 training data.

Runs silently alongside Apollo v3 with ZERO impact on live trading decisions,
storing compact snapshots in the existing SQLite database (no ClickHouse or
extra DB server required):

1. `apollo_v4_markets`: every 45s on live NBA games, logs all liquid 75-96c
   Kalshi candidate sides (Totals + Spreads, Overs + Unders, Quarters + FG)
   alongside live Kalshi orderbook velocity, sharp consensus, Apollo v3's
   probabilities, key game-state features, and on-court player stats. Auto-graded
   as soon as each quarter or game finishes.
2. `apollo_v4_team_priors` (shadow KV): updates 2026-27 rolling team priors after
   each archived game without touching Apollo v3's live `predictor.priors`.
3. Export helpers: status summary + gzipped JSONL stream for training Apollo v4.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from ..db import DB
from ..domain import Game, now_iso
from ..model.quarters import implied_margin, implied_quarter_total
from ..model.totals import implied_total
from .features import FEATURE_INDEX, TeamPriorState

log = logging.getLogger(__name__)

V4_MIN_ASK = 75
V4_MAX_ASK = 96
V4_MAX_SPREAD = 10
V4_MIN_VOLUME = 50.0
V4_MAX_ROWS = 250_000
V4_RETENTION_DAYS = 60

_KEY_FEATURES = (
    "pace_per_48",
    "pace_vs_pregame",
    "pace_accel_3m",
    "pts_last_1m",
    "pts_last_3m",
    "pts_last_5m",
    "drought_secs",
    "abs_run_5m",
    "three_luck",
    "three_luck_last_5m",
    "in_bonus_count",
    "bonus_secs_exposure",
    "fouls_last_3m",
    "fta_last_5m",
    "home_starters_on",
    "away_starters_on",
    "starters_total_on",
    "blowout_garbage_score",
    "close_late_intensity",
    "poss_per_48",
    "ppp_live",
    "poss_rate_last_5m",
    "pts_per_shot_last_5m",
    "margin_z",
    "q_margin_z",
    "timeouts_last_3m",
)

_LAST_PRUNE_AT: float = 0.0
_PRUNE_EVERY_S = 3600.0


def _compact_features(game: Game) -> dict[str, Any]:
    """Extract a compact, zero-skew snapshot of Apollo features + on-court players."""
    out: dict[str, Any] = {}
    pred = getattr(game, "ml_pred", None)
    feat = getattr(pred, "feat", None) if pred is not None else None
    if feat is not None:
        for name in _KEY_FEATURES:
            idx = FEATURE_INDEX.get(name)
            if idx is not None and idx < len(feat):
                out[name] = round(float(feat[idx]), 4)
    ctx = game.context or {}
    players = ctx.get("players") or []
    if players:
        on_court = [
            {
                "t": p.get("team"),
                "n": p.get("name"),
                "s": 1 if p.get("starter") else 0,
                "pts": int(p.get("points") or 0),
                "min": round(float(p.get("minutes") or 0.0), 1),
                "fls": int(p.get("fouls") or 0),
                "fga": int(p.get("fga") or 0),
                "tpa": int(p.get("tpa") or 0),
                "fta": int(p.get("fta") or 0),
            }
            for p in players
            if p.get("on_court")
        ]
        if on_court:
            out["on_court"] = on_court[:12]
    return out


def log_v4_market_snapshots(db: DB, games: list[Game], *, now_wall: Optional[float] = None) -> int:
    """Silently log all liquid 75-96c live Kalshi NBA market sides for Apollo v4 training."""
    global _LAST_PRUNE_AT
    ts = now_iso()
    wall = now_wall if now_wall is not None else time.time()
    inserted = 0

    for g in games:
        if g.simulated or g.state != "live" or not (1 <= g.period <= 4):
            continue
        pred = getattr(g, "ml_pred", None)
        if pred is None:
            continue

        ctx = g.context or {}
        ask_deltas = ctx.get("ask_delta_30s") or {}
        bid_deltas = ctx.get("bid_delta_30s") or {}
        feed_stale = 1 if float(ctx.get("feed_stale_until") or 0.0) > wall else 0
        sharp_line = ctx.get("sharp_line")
        fg_imp_tot = implied_total(g.ladder) if g.ladder else None
        fg_imp_mgn = implied_margin(g.spreads, g.home.abbr) if g.spreads else None
        q_seg = f"q{g.period}"
        q_home, q_away = g.quarter_points(g.period)
        q_pts = q_home + q_away
        q_mgn = q_home - q_away
        qm = g.quarter_markets.get(q_seg) or {}
        q_imp_tot = implied_quarter_total(qm.get("total") or []) if qm.get("total") else None
        q_imp_mgn = implied_margin(qm.get("spread") or [], g.home.abbr) if qm.get("spread") else None

        feat_json = json.dumps(_compact_features(g), separators=(",", ":"))
        burst_prob = round(float(pred.burst_prob), 4)
        p_ot = round(float(pred.p_ot), 4)

        groups = [
            (g.ladder, fg_imp_tot),
            (g.spreads, fg_imp_mgn),
        ]
        if g.quarter_status(g.period) == "live":
            groups.append((qm.get("total") or [], q_imp_tot))
            groups.append((qm.get("spread") or [], q_imp_mgn))

        for rungs, k_imp in groups:
            for r in rungs:
                if r.p_under is None or r.volume < V4_MIN_VOLUME:
                    continue
                for side, ask, bid, p_win in (
                    ("under", r.no_ask, r.no_bid, float(r.p_under)),
                    ("over", r.yes_ask, r.yes_bid, 1.0 - float(r.p_under)),
                ):
                    if ask is None or bid is None or not (V4_MIN_ASK <= ask <= V4_MAX_ASK):
                        continue
                    spread = ask - bid
                    if spread < 0 or spread > V4_MAX_SPREAD:
                        continue
                    fee_c = 7.0 * (ask / 100.0) * (1.0 - ask / 100.0)
                    net_ev_c = round(p_win * 100.0 - ask - fee_c, 2)
                    d_key = f"{r.ticker}:{side}"
                    db.insert("apollo_v4_markets", {
                        "ts": ts,
                        "game_id": g.id,
                        "game_label": g.label,
                        "ticker": r.ticker,
                        "segment": r.segment,
                        "kind": r.kind,
                        "team": r.team,
                        "side": side,
                        "strike": float(r.strike),
                        "period": g.period,
                        "clock_seconds": round(float(g.clock_seconds), 1),
                        "score_total": g.total,
                        "margin": g.home.score - g.away.score,
                        "q_points": q_pts,
                        "q_margin": q_mgn,
                        "ask": int(ask),
                        "bid": int(bid),
                        "spread": int(spread),
                        "volume": round(float(r.volume), 1),
                        "ask_delta_30s": int(ask_deltas[d_key]) if d_key in ask_deltas else None,
                        "bid_delta_30s": int(bid_deltas[d_key]) if d_key in bid_deltas else None,
                        "kalshi_implied": round(float(k_imp), 2) if k_imp is not None else None,
                        "sharp_line": round(float(sharp_line), 2) if sharp_line is not None else None,
                        "apollo_p_win": round(p_win, 4),
                        "net_ev_cents": net_ev_c,
                        "burst_prob": burst_prob,
                        "p_ot": p_ot,
                        "feed_stale": feed_stale,
                        "features_json": feat_json,
                    })
                    inserted += 1

    # Hourly retention cap so Render's 1 GB persistent disk can never fill up.
    mono = time.monotonic()
    if inserted > 0 and mono - _LAST_PRUNE_AT >= _PRUNE_EVERY_S:
        _LAST_PRUNE_AT = mono
        _prune_v4_markets(db)

    return inserted


def _prune_v4_markets(db: DB) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=V4_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    db.execute("DELETE FROM apollo_v4_markets WHERE ts < ?", [cutoff])
    cnt_row = db.one("SELECT COUNT(*) AS c FROM apollo_v4_markets")
    total = int((cnt_row or {}).get("c") or 0)
    if total > V4_MAX_ROWS:
        excess = total - V4_MAX_ROWS
        db.execute(
            "DELETE FROM apollo_v4_markets WHERE id IN (SELECT id FROM apollo_v4_markets ORDER BY id ASC LIMIT ?)",
            [excess],
        )


def grade_v4_markets(db: DB, games_by_id: dict[str, Game]) -> int:
    """Auto-grade logged `apollo_v4_markets` rows as soon as their quarter or game finishes."""
    if not games_by_id:
        return 0
    marks = ",".join("?" * len(games_by_id))
    ungraded = db.query(
        f"SELECT id, game_id, segment, kind, team, side, strike FROM apollo_v4_markets "
        f"WHERE outcome_won IS NULL AND game_id IN ({marks})",
        list(games_by_id),
    )
    if not ungraded:
        return 0
    ts = now_iso()
    graded = 0
    for row in ungraded:
        game = games_by_id.get(row["game_id"])
        if game is None:
            continue
        val = game.settle_value(row["segment"], row["kind"], row["team"])
        if val is None:
            continue
        strike = float(row["strike"])
        won = (val < strike) if row["side"] == "under" else (val > strike)
        cushion = round((strike - val) if row["side"] == "under" else (val - strike), 1)
        db.execute(
            "UPDATE apollo_v4_markets SET outcome_won=?, final_value=?, cushion_pts=?, graded_at=? WHERE id=?",
            [1 if won else 0, float(val), cushion, ts, row["id"]],
        )
        graded += 1
    return graded


def update_v4_team_priors(db: DB, game: Game) -> dict[str, Any]:
    """Shadow-update rolling 2026-27 team priors in SQLite `kv` after a finished real game.

    Strictly isolated from Apollo v3's live `predictor.priors` so live predictions stay untouched.
    """
    if game.simulated or game.state != "final":
        return {}
    seen_ids: list[str] = list(db.get("apollo_v4_prior_games", []) or [])
    if game.id in seen_ids:
        return db.get("apollo_v4_team_priors", {}) or {}

    saved = db.get("apollo_v4_team_priors")
    state = TeamPriorState.from_dict(saved) if isinstance(saved, dict) and saved else TeamPriorState()

    # Regulation total & Q4 total from quarter linescores (exclude OT periods beyond index 3)
    aq = list(game.away.quarters or [])
    hq = list(game.home.quarters or [])
    if len(aq) >= 4 and len(hq) >= 4:
        reg_total = float(sum(aq[:4]) + sum(hq[:4]))
        q4_total = float(aq[3] + hq[3])
    else:
        reg_total = float(game.total)
        q4_total = reg_total * 0.236

    # Compute game-level 3PA rate & FTA rate from box-score players when available
    players = (game.context or {}).get("players") or []
    fga = sum(int(p.get("fga") or 0) for p in players)
    tpa = sum(int(p.get("tpa") or 0) for p in players)
    fta = sum(int(p.get("fta") or 0) for p in players)
    three_rate = (tpa / fga) if fga > 20 else 0.40
    fta_rate = (fta / fga) if fga > 20 else 0.25

    state.update_after_game(
        home=game.home.abbr,
        away=game.away.abbr,
        reg_total=reg_total,
        q4_total=q4_total,
        three_rate=three_rate,
        fta_rate=fta_rate,
    )
    out = state.to_dict()
    db.set("apollo_v4_team_priors", out)
    seen_ids.append(game.id)
    db.set("apollo_v4_prior_games", seen_ids[-2000:])
    return out


def telemetry_status(db: DB, db_path: str = "") -> dict[str, Any]:
    """Summary of Phase 0 Apollo v4 telemetry collected in SQLite."""
    m_all = int((db.one("SELECT COUNT(*) AS c FROM apollo_v4_markets") or {}).get("c") or 0)
    m_graded = int((db.one("SELECT COUNT(*) AS c FROM apollo_v4_markets WHERE outcome_won IS NOT NULL") or {}).get("c") or 0)
    m_games = int((db.one("SELECT COUNT(DISTINCT game_id) AS c FROM apollo_v4_markets") or {}).get("c") or 0)
    m_latest = (db.one("SELECT MAX(ts) AS ts FROM apollo_v4_markets") or {}).get("ts")
    w_all = int((db.one("SELECT COUNT(*) AS c FROM watch_snapshots") or {}).get("c") or 0)
    g_arch = int((db.one("SELECT COUNT(*) AS c FROM game_archive") or {}).get("c") or 0)
    k_snaps = int((db.one("SELECT COUNT(*) AS c FROM kalshi_snapshots") or {}).get("c") or 0)
    priors = db.get("apollo_v4_team_priors") or {}
    prior_games = db.get("apollo_v4_prior_games") or []

    db_mb: Optional[float] = None
    if db_path and db_path != ":memory:" and Path(db_path).exists():
        try:
            size = os.path.getsize(db_path)
            wal = Path(f"{db_path}-wal")
            if wal.exists():
                size += wal.stat().st_size
            db_mb = round(size / (1024 * 1024), 2)
        except OSError:
            db_mb = None

    return {
        "phase": "phase_0_passive_telemetry",
        "apollo_v4_markets": {
            "total_rows": m_all,
            "graded_rows": m_graded,
            "distinct_games": m_games,
            "latest_ts": m_latest,
        },
        "watch_snapshots": w_all,
        "kalshi_snapshots": k_snaps,
        "archived_games": g_arch,
        "shadow_team_priors": {
            "teams": len(priors) if isinstance(priors, dict) else 0,
            "games_ingested": len(prior_games) if isinstance(prior_games, list) else 0,
        },
        "db_size_mb": db_mb,
    }


ALLOWED_EXPORT_TABLES = {
    "apollo_v4_markets": "ts",
    "watch_snapshots": "ts",
    "kalshi_snapshots": "ts",
    "game_archive": "archived_at",
    "positions": "opened_at",
}


def export_telemetry_jsonl_gz(db: DB, table: str = "apollo_v4_markets", days: int = 30) -> bytes:
    """Export a telemetry table as gzipped JSONL for offline Apollo v4 training."""
    if table not in ALLOWED_EXPORT_TABLES:
        raise ValueError(f"Unsupported export table '{table}'. Allowed: {', '.join(sorted(ALLOWED_EXPORT_TABLES))}")
    ts_col = ALLOWED_EXPORT_TABLES[table]
    days = max(1, min(int(days), 365))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    rows = db.query(f"SELECT * FROM {table} WHERE {ts_col} >= ? ORDER BY rowid ASC", [cutoff])
    lines = [json.dumps(r, default=str, separators=(",", ":")) for r in rows]
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return gzip.compress(payload, compresslevel=6)
