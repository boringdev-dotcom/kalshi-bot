"""Read-only views over the existing game and player prop ledgers."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Literal

from ..agent.engine import Engine
from ..props.desk import PropsDesk
from ..soccer.desk import SoccerDesk

PortfolioScope = Literal["all", "games", "props", "soccer"]
HistoryScope = Literal[PortfolioScope, "agent", "user"]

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


def _nba_sources(engine: Engine, scope: HistoryScope, live_only: bool) -> tuple[str | None, bool]:
    """Use the same books for the chart and history. Props have no paper ledger."""
    book = "live" if live_only else engine.book
    include_props = scope == "props" or (scope == "all" and book == "live")
    return (None if scope == "props" else book), include_props


def _thin_curve(points: list[tuple[float, int]]) -> list[tuple[float, int]]:
    """Preserve the first trade, plus each time slice's high, low and closing values."""
    if len(points) <= 600:
        return points
    start, end = points[0][0], points[-1][0]
    width = (end - start) / 200
    buckets: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for point in points[1:]:
        buckets[int((point[0] - start) / width)].append(point)
    out = [points[0]]
    for group in buckets.values():
        low = min(group, key=lambda p: p[1])
        high = max(group, key=lambda p: p[1])
        out.extend(sorted({low, high, group[-1]}))
    return out


def pnl_history(
    engine: Engine, props: PropsDesk, soccer: SoccerDesk, scope: PortfolioScope,
    since: datetime | None = None, live_only: bool = False,
) -> dict[str, Any]:
    """Cumulative realized P&L since the cutoff, independent of trade pagination or cash flows."""
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    cutoff = since.timestamp() if since else 0
    now = datetime.now(timezone.utc).timestamp()
    start = cutoff if since else now
    changes: dict[float, int] = defaultdict(int)
    count = 0

    def record(opened: float, closed: float, pnl: float) -> None:
        nonlocal count, start
        if closed < cutoff or closed > now:
            return
        if not since:
            start = min(start, opened, closed)
        # Multiple contracts can settle in the same second. Combine them before plotting.
        changes[closed] += round((pnl or 0) * 100)
        count += 1

    # Game timestamps are UTC ISO strings. Skip older rows in SQL, then check the
    # exact (possibly fractional) cutoff above for both ledgers.
    cut = since.astimezone(timezone.utc).isoformat(timespec="seconds") if since else ""
    if scope == "soccer":
        games = engine.db.query(
            "SELECT opened_at, closed_at, pnl FROM soccer_positions WHERE status='closed' AND mode=? AND closed_at>=?",
            (soccer.mode, cut),
        )
        include_props = False
    else:
        book, include_props = _nba_sources(engine, scope, live_only)
        games = []
        if book:
            games = engine.db.query(
                "SELECT opened_at, closed_at, pnl FROM positions WHERE training=0 AND status='closed' "
                f"AND {engine._book_clause(book)} AND closed_at>=?",
                (cut,),
            )
    for row in games:
        record(
            datetime.fromisoformat(row["opened_at"]).timestamp(),
            datetime.fromisoformat(row["closed_at"]).timestamp(),
            row["pnl"],
        )
    if include_props:
        fills = props.trader.db.conn.execute(
            """SELECT created_ts, updated_ts, realized_pnl_usd FROM promo_orders
               WHERE filled_contracts > 0 AND market_result IS NOT NULL AND updated_ts >= ?""",
            (cutoff,),
        )
        for row in fills:
            record(row["created_ts"], row["updated_ts"], row["realized_pnl_usd"])

    if not changes:
        return {"points": [], "count": 0, "change": 0}
    curve = []
    total = 0
    for ts, cents in sorted(changes.items()):
        total += cents
        curve.append((ts, total))
    points = [(start, 0), *_thin_curve(curve), (now, total)]
    return {
        "points": [{"ts": datetime.fromtimestamp(ts, timezone.utc).isoformat(), "value": v / 100} for ts, v in points],
        "count": count,
        "change": total / 100,
    }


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

    book, include_props = _nba_sources(engine, scope, live_only)
    merged = book is not None and include_props
    start = 0 if merged else offset
    count = offset + limit + 1 if merged else limit + 1
    items = []
    if book:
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
