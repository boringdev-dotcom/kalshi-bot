"""Read-only views over the existing game and player prop ledgers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from ..agent.engine import Engine
from ..props.desk import PropsDesk
from ..soccer.desk import SoccerDesk

HistoryScope = Literal["all", "games", "props", "agent", "user", "soccer"]

# An order can be partly filled and still resting. Only its filled contracts are held.
_FILL = """
    SELECT id, player_name, game_key, stat_kind, strike, filled_contracts, target_contracts,
           avg_fill_cents, fees_usd, cost_usd, created_ts, updated_ts, market_result, realized_pnl_usd
    FROM promo_orders WHERE filled_contracts > 0
"""


def prop_portfolio(props: PropsDesk) -> dict[str, Any]:
    """The props ledger is live only. Its recent order list can omit older open fills."""
    conn = props.trader.db.conn
    totals = conn.execute(
        """SELECT COALESCE(SUM(realized_pnl_usd), 0) AS pnl,
                  COUNT(*) FILTER (WHERE market_result='yes') AS wins,
                  COUNT(*) FILTER (WHERE market_result='no') AS losses,
                  COUNT(*) FILTER (WHERE market_result NOT IN ('yes','no')) AS voids
           FROM promo_orders WHERE filled_contracts > 0 AND market_result IS NOT NULL"""
    ).fetchone()
    positions = [dict(row) for row in conn.execute(_FILL + " AND market_result IS NULL ORDER BY created_ts DESC, id DESC")]
    return {
        "positions": positions,
        "pnl_total": round(totals["pnl"], 2),
        "wins": totals["wins"],
        "losses": totals["losses"],
        "voids": totals["voids"],
        "exposure": round(sum(p["cost_usd"] for p in positions), 2),
    }


def live_game_results(engine: Engine) -> dict[str, Any]:
    """Read live results even while practicing, without changing the active book."""
    totals = engine.db.one(
        """SELECT COALESCE(SUM(pnl) FILTER (WHERE status='closed'), 0) AS pnl_total,
                  COUNT(*) FILTER (WHERE status='closed' AND pnl>0) AS wins,
                  COUNT(*) FILTER (WHERE status='closed' AND pnl<=0) AS losses,
                  COALESCE(SUM(cost) FILTER (WHERE status='open'), 0) AS exposure
           FROM positions WHERE training=0 AND mode='live'"""
    )
    return {**totals, "pnl_total": round(totals["pnl_total"], 2), "exposure": round(totals["exposure"], 2)}


def trade_history(
    engine: Engine, props: PropsDesk, soccer: SoccerDesk, scope: HistoryScope, offset: int, limit: int,
    live_only: bool = False,
) -> dict[str, Any]:
    """Merge by settlement time before paging. IDs are local to each ledger."""
    if scope == "soccer":
        rows = engine.db.query(
            "SELECT * FROM soccer_positions WHERE status='closed' AND mode=? ORDER BY closed_at DESC, id DESC LIMIT ? OFFSET ?",
            (soccer.mode, limit + 1, offset),
        )
        return {"items": [soccer._trade(row) for row in rows[:limit]], "has_more": len(rows) > limit}

    # In paper mode, the separate props view can still show past live results.
    book = "live" if live_only else engine.book
    include_props = scope == "props" or (scope == "all" and book == "live")
    include_games = scope != "props"
    merged = include_games and include_props
    start = 0 if merged else offset
    count = offset + limit + 1 if merged else limit + 1
    items = []
    if include_games:
        clause = engine._book_clause(book)
        by = scope if scope in ("agent", "user") else None
        games = engine.db.query(
            f"SELECT * FROM positions WHERE training=0 AND status='closed' AND {clause} "
            "AND (? IS NULL OR opened_by=?) ORDER BY closed_at DESC, id DESC LIMIT ? OFFSET ?",
            (by, by, count, start),
        )
        items.extend(engine.trade_api(row) for row in games)
    if include_props:
        fills = props.trader.db.conn.execute(
            _FILL + " AND market_result IS NOT NULL ORDER BY updated_ts DESC, id DESC LIMIT ? OFFSET ?",
            (count, start),
        )
        items.extend(dict(row) for row in fills)
    if merged:
        items.sort(
            key=lambda row: row["updated_ts"] if "updated_ts" in row else datetime.fromisoformat(row["closed_at"]).timestamp(),
            reverse=True,
        )
        items = items[offset:]
    return {"items": items[:limit], "has_more": len(items) > limit}
