"""Live NBA trade analytics by entry cent, market type (Spread/Total, Over/Under, Quarter/FG),
Watch exit price, and daily PnL.

Pulls directly from Kalshi fills + settlements when live credentials are present (cached 60s),
falling back cleanly to the local database for paper mode or offline tests.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from ..db import DB
from ..kalshi.client import KalshiClient

log = logging.getLogger(__name__)

EASTERN = ZoneInfo("America/New_York")
PACIFIC = ZoneInfo("America/Los_Angeles")
POST_WS_CUTOFF = "2026-12-18T01:35:00"

# Simple in-memory cache: (days, min_cents, max_cents, only_post_ws) -> (mono_ts, payload)
_CACHE: dict[tuple[int, int, int, bool], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL_S = 60.0


def classify_nba_ticker(tk: str) -> Optional[tuple[str, str, str]]:
    """Return (segment, kind, game_code) for a Kalshi NBA ticker, or None if non-NBA."""
    parts = tk.split("-")
    pref = parts[0] if parts else ""
    if not pref.startswith("KXNBA"):
        return None
    gc = parts[1][7:] if len(parts) > 1 and len(parts[1]) > 7 else (parts[1] if len(parts) > 1 else tk)
    if "1QTOTAL" in pref: return "Q1", "total", gc
    if "2QTOTAL" in pref: return "Q2", "total", gc
    if "3QTOTAL" in pref: return "Q3", "total", gc
    if "4QTOTAL" in pref: return "Q4", "total", gc
    if "1QSPREAD" in pref: return "Q1", "spread", gc
    if "2QSPREAD" in pref: return "Q2", "spread", gc
    if "3QSPREAD" in pref: return "Q3", "spread", gc
    if "4QSPREAD" in pref: return "Q4", "spread", gc
    if "SPREAD" in pref: return "FG", "spread", gc
    return "FG", "total", gc


def _slate_date_label(ts_iso: str) -> str:
    """Group late-night UTC fills onto their US NBA slate date (shifted -6h Eastern)."""
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).astimezone(EASTERN)
        return (dt - timedelta(hours=6)).strftime("%Y-%m-%d")
    except ValueError:
        return ts_iso[:10]


def _cent_bucket(px: float) -> str:
    if px < 80.0:
        return "<80c"
    if px < 82.5:
        return "80-82c"
    if px < 85.5:
        return "83-85c"
    if px < 88.5:
        return "86-88c"
    if px < 91.5:
        return "89-91c"
    return "92-95c"


def _watch_exit_bucket(px: float) -> str:
    if px < 35.0:
        return "<35c"
    if px < 45.0:
        return "35-45c"
    if px < 55.0:
        return "45-55c"
    return "55c+"


def _summarize_group(label: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "label": label, "trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "avg_entry": 0.0, "breakeven": 0.0, "edge_pct": 0.0,
            "staked": 0.0, "actual_pnl": 0.0, "held_pnl": 0.0, "watch_delta": 0.0,
            "actual_roi": 0.0, "held_roi": 0.0, "fees": 0.0,
            "exits": 0, "saves": 0, "shakes": 0,
        }
    wins = sum(1 for r in rows if r["won_held"])
    losses = n - wins
    staked = sum(r["cost"] for r in rows)
    act = sum(r["actual_pnl"] for r in rows)
    hld = sum(r["held_pnl"] for r in rows)
    wd = sum(r["watch_delta"] for r in rows)
    fees = sum(r["fees"] for r in rows)
    avg_entry = sum(r["entry_px"] for r in rows) / n
    be = avg_entry + 0.8  # avg Kalshi taker fee ~0.8c in 80-95c band
    wr = wins / n * 100.0
    ex = [r for r in rows if r["exited"]]
    saves = sum(1 for r in ex if r["watch_delta"] > 0)
    shakes = sum(1 for r in ex if r["watch_delta"] < 0)
    return {
        "label": label,
        "trades": n,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wr, 1),
        "avg_entry": round(avg_entry, 1),
        "breakeven": round(be, 1),
        "edge_pct": round(wr - be, 1),
        "staked": round(staked, 2),
        "actual_pnl": round(act, 2),
        "held_pnl": round(hld, 2),
        "watch_delta": round(wd, 2),
        "actual_roi": round(act / staked * 100.0, 1) if staked else 0.0,
        "held_roi": round(hld / staked * 100.0, 1) if staked else 0.0,
        "fees": round(fees, 2),
        "exits": len(ex),
        "saves": saves,
        "shakes": shakes,
    }


def aggregate_trades(trades: list[dict[str, Any]], *, source: str, days: int) -> dict[str, Any]:
    """Compute all chart-ready breakdown series from a normalized list of graded NBA trades."""
    ordered = sorted(trades, key=lambda x: x["t"])
    summary = _summarize_group("All NBA", ordered)

    def build_series(key_fn, fixed_order: Optional[list[str]] = None) -> list[dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in ordered:
            buckets[key_fn(r)].append(r)
        keys = fixed_order if fixed_order is not None else sorted(buckets.keys())
        return [_summarize_group(k, buckets[k]) for k in keys if buckets.get(k)]

    cent_order = ["<80c", "80-82c", "83-85c", "86-88c", "89-91c", "92-95c"]
    by_cent_bucket = build_series(lambda r: _cent_bucket(r["entry_px"]), cent_order)

    by_exact_cent = build_series(
        lambda r: f"{int(round(r['entry_px']))}c",
        [f"{c}c" for c in range(75, 97)],
    )

    by_kind = build_series(lambda r: "Spread" if r["kind"] == "spread" else "Total", ["Spread", "Total"])
    by_side = build_series(
        lambda r: "Over / YES" if r["side"] == "yes" else "Under / NO",
        ["Over / YES", "Under / NO"],
    )
    by_scope = build_series(
        lambda r: "Quarter" if r["seg"] != "FG" else "Full-Game",
        ["Quarter", "Full-Game"],
    )
    by_segment = build_series(lambda r: r["seg"], ["Q1", "Q2", "Q3", "Q4", "FG"])

    matrix_order = [
        "QTR Spread YES",
        "QTR Spread NO",
        "FG Spread YES",
        "FG Spread NO",
        "QTR Total OVER",
        "QTR Total UNDER",
        "FG Total OVER",
        "FG Total UNDER",
    ]
    def _matrix_key(r: dict[str, Any]) -> str:
        sc = "QTR" if r["seg"] != "FG" else "FG"
        if r["kind"] == "spread":
            sd = "YES" if r["side"] == "yes" else "NO"
            return f"{sc} Spread {sd}"
        sd = "OVER" if r["side"] == "yes" else "UNDER"
        return f"{sc} Total {sd}"

    by_market_type = build_series(_matrix_key, matrix_order)

    exited_rows = [r for r in ordered if r["exited"] and r.get("exit_px") is not None]
    by_watch_exit: list[dict[str, Any]] = []
    if exited_rows:
        w_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in exited_rows:
            w_buckets[_watch_exit_bucket(float(r["exit_px"]))].append(r)
        by_watch_exit = [
            _summarize_group(k, w_buckets[k])
            for k in ["<35c", "35-45c", "45-55c", "55c+"]
            if w_buckets.get(k)
        ]

    # Daily equity & PnL progression
    day_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ordered:
        day_buckets[_slate_date_label(r["t"])].append(r)
    by_day: list[dict[str, Any]] = []
    cum_act = 0.0
    cum_hld = 0.0
    for d in sorted(day_buckets.keys()):
        row = _summarize_group(d, day_buckets[d])
        cum_act = round(cum_act + row["actual_pnl"], 2)
        cum_hld = round(cum_hld + row["held_pnl"], 2)
        row["cum_actual_pnl"] = cum_act
        row["cum_held_pnl"] = cum_hld
        by_day.append(row)

    recent = [
        {
            "t": r["t"],
            "date": _slate_date_label(r["t"]),
            "ticker": r["tk"],
            "game": r["game"],
            "segment": r["seg"],
            "kind": r["kind"],
            "side": "OVER" if (r["kind"] == "total" and r["side"] == "yes") else ("UNDER" if r["kind"] == "total" else r["side"].upper()),
            "contracts": round(r["cnt"], 1),
            "entry_px": round(r["entry_px"], 1),
            "exit_px": round(r["exit_px"], 1) if r.get("exit_px") is not None else None,
            "exited": r["exited"],
            "won_held": r["won_held"],
            "actual_pnl": round(r["actual_pnl"], 2),
            "held_pnl": round(r["held_pnl"], 2),
            "watch_delta": round(r["watch_delta"], 2),
        }
        for r in reversed(ordered[-60:])
    ]

    return {
        "source": source,
        "days": days,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "by_cent_bucket": by_cent_bucket,
        "by_exact_cent": by_exact_cent,
        "by_kind": by_kind,
        "by_side": by_side,
        "by_scope": by_scope,
        "by_segment": by_segment,
        "by_market_type": by_market_type,
        "by_watch_exit": by_watch_exit,
        "by_day": by_day,
        "recent_trades": recent,
    }


async def _load_kalshi_nba_trades(
    kalshi: KalshiClient,
    *,
    cutoff_iso: str,
    min_cents: int,
    max_cents: int,
) -> list[dict[str, Any]]:
    fills: list[dict[str, Any]] = []
    cursor: Optional[str] = None
    for _ in range(35):
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        raw = await kalshi._request("GET", "/portfolio/fills", params=params, signed=True)
        batch = raw.get("fills") or []
        if not batch:
            break
        for f in batch:
            if (f.get("created_time") or "") >= cutoff_iso:
                fills.append(f)
        if (batch[-1].get("created_time") or "") < cutoff_iso:
            break
        cursor = raw.get("cursor")
        if not cursor:
            break

    settles: dict[str, dict[str, Any]] = {}
    cursor = None
    for _ in range(25):
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        sraw = await kalshi._request("GET", "/portfolio/settlements", params=params, signed=True)
        batch = sraw.get("settlements") or []
        if not batch:
            break
        for s in batch:
            if (s.get("settled_time") or "") >= cutoff_iso:
                settles[s["ticker"]] = s
        if (batch[-1].get("settled_time") or "") < cutoff_iso:
            break
        cursor = sraw.get("cursor")
        if not cursor:
            break

    by_tk: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in reversed(fills):
        tk = f.get("ticker") or ""
        if not tk.startswith("KXNBA"):
            continue
        by_tk[tk].append({
            "t": f["created_time"],
            "action": f["action"],
            "side": f["side"],
            "cnt": float(f.get("count_fp") or f.get("count") or 0),
            "ypx": float(f.get("yes_price_dollars") or 0) * 100.0,
            "npx": float(f.get("no_price_dollars") or 0) * 100.0,
            "fee": float(f.get("fee_cost") or 0),
        })

    trades: list[dict[str, Any]] = []
    for tk, flist in by_tk.items():
        info = classify_nba_ticker(tk)
        if info is None:
            continue
        seg, kind, gc = info
        orders: list[dict[str, Any]] = []
        for f in flist:
            if orders and orders[-1]["action"] == f["action"] and orders[-1]["side"] == f["side"]:
                o = orders[-1]
                o["cnt"] += f["cnt"]
                o["fee"] += f["fee"]
                o["y_sum"] += f["cnt"] * f["ypx"]
                o["n_sum"] += f["cnt"] * f["npx"]
            else:
                orders.append({
                    "t": f["t"], "action": f["action"], "side": f["side"],
                    "cnt": f["cnt"], "fee": f["fee"],
                    "y_sum": f["cnt"] * f["ypx"], "n_sum": f["cnt"] * f["npx"],
                })
        o0 = orders[0]
        held_side = "yes" if (o0["action"] == "buy" and o0["side"] == "yes") else "no"
        open_cnt = open_cost = open_fees = exit_cnt = exit_rev = exit_fees = 0.0
        for o in orders:
            is_open_dir = (o["action"] == o0["action"] and o["side"] == o0["side"])
            px = (o["y_sum"] / o["cnt"]) if held_side == "yes" else (o["n_sum"] / o["cnt"])
            if is_open_dir:
                open_cnt += o["cnt"]
                open_cost += o["cnt"] * px / 100.0 + o["fee"]
                open_fees += o["fee"]
            else:
                exit_cnt += o["cnt"]
                exit_rev += o["cnt"] * px / 100.0 - o["fee"]
                exit_fees += o["fee"]
        if open_cnt < 0.5 or open_cnt > 45:
            continue
        entry_px = (open_cost - open_fees) / open_cnt * 100.0
        if not (min_cents <= round(entry_px) <= max_cents):
            continue
        exit_px = ((exit_rev + exit_fees) / exit_cnt * 100.0) if exit_cnt > 0.5 else None

        srow = settles.get(tk)
        mres = srow.get("market_result") if srow else ""
        if mres not in ("yes", "no"):
            try:
                mk = (await kalshi._request("GET", f"/markets/{tk}", signed=False)).get("market", {})
                mres = mk.get("result") or ""
            except Exception:
                mres = ""
        if mres not in ("yes", "no"):
            continue
        won_held = (mres == held_side)
        rem_cnt = max(0.0, round(open_cnt - exit_cnt, 2))
        settle_rev = rem_cnt if won_held else 0.0
        if srow and rem_cnt > 0:
            settle_rev = float(srow.get("revenue_dollars") or (srow.get("revenue", 0) / 100.0))
        actual_pnl = exit_rev + settle_rev - open_cost
        held_pnl = (open_cnt if won_held else 0.0) - open_cost
        watch_delta = (actual_pnl - held_pnl) if exit_cnt > 0.5 else 0.0
        trades.append({
            "t": o0["t"], "tk": tk, "game": gc, "seg": seg, "kind": kind,
            "side": held_side, "cnt": open_cnt, "entry_px": entry_px, "cost": open_cost,
            "exited": exit_cnt > 0.5, "exit_px": exit_px, "won_held": won_held,
            "actual_pnl": actual_pnl, "held_pnl": held_pnl, "watch_delta": watch_delta,
            "fees": open_fees + exit_fees,
        })
    return trades


def _load_db_nba_trades(
    db: DB,
    *,
    cutoff_iso: str,
    min_cents: int,
    max_cents: int,
) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT * FROM positions WHERE status='closed' AND training=0 AND opened_at >= ? ORDER BY id ASC",
        [cutoff_iso],
    )
    trades: list[dict[str, Any]] = []
    for r in rows:
        tk = str(r.get("ticker") or "")
        entry_px = float(r.get("entry_price") or 0)
        if not (min_cents <= round(entry_px) <= max_cents):
            continue
        seg_raw = str(r.get("segment") or "game")
        seg = "FG" if seg_raw == "game" else seg_raw.upper()
        kind = str(r.get("kind") or "total")
        side = "yes" if r.get("side") == "over" else "no"
        cnt = float(r.get("contracts") or 0)
        cost = float(r.get("cost") or 0)
        pnl = float(r.get("pnl") or 0)
        reason = str(r.get("close_reason") or "")
        exited = reason in ("risk_exit", "stop_loss", "take_profit", "manual", "sold_on_kalshi")
        exit_px = float(r["exit_price"]) if r.get("exit_price") is not None else None
        won_held = (pnl > 0) if not exited else (exit_px is not None and exit_px >= 99)
        held_pnl = pnl if not exited else ((cnt if won_held else 0.0) - cost)
        trades.append({
            "t": str(r.get("opened_at") or ""),
            "tk": tk,
            "game": str(r.get("game_label") or tk),
            "seg": seg,
            "kind": kind,
            "side": side,
            "cnt": cnt,
            "entry_px": entry_px,
            "cost": cost,
            "exited": exited,
            "exit_px": exit_px if exited else None,
            "won_held": won_held,
            "actual_pnl": pnl,
            "held_pnl": held_pnl,
            "watch_delta": (pnl - held_pnl) if exited else 0.0,
            "fees": float(r.get("fees") or 0),
        })
    return trades


async def load_analytics_payload(
    kalshi: Optional[KalshiClient],
    db: DB,
    *,
    days: int = 7,
    min_cents: int = 78,
    max_cents: int = 96,
    post_ws_only: bool = False,
) -> dict[str, Any]:
    """Return cached live NBA analytics payload for the Courtside Analytics dashboard."""
    days = max(1, min(int(days), 30))
    cache_key = (days, min_cents, max_cents, bool(post_ws_only))
    now_m = time.monotonic()
    hit = _CACHE.get(cache_key)
    if hit is not None and now_m - hit[0] < _CACHE_TTL_S:
        return hit[1]

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%S")
    if post_ws_only and cutoff_iso < POST_WS_CUTOFF:
        cutoff_iso = POST_WS_CUTOFF

    source = "db"
    trades: list[dict[str, Any]] = []
    if kalshi is not None and kalshi.can_sign:
        try:
            trades = await _load_kalshi_nba_trades(
                kalshi, cutoff_iso=cutoff_iso, min_cents=min_cents, max_cents=max_cents
            )
            source = "kalshi"
        except Exception as exc:
            log.warning("analytics: Kalshi fetch failed (%s); falling back to DB", exc)
    if not trades and source == "db":
        trades = _load_db_nba_trades(db, cutoff_iso=cutoff_iso, min_cents=min_cents, max_cents=max_cents)

    payload = aggregate_trades(trades, source=source, days=days)
    _CACHE[cache_key] = (now_m, payload)
    return payload
