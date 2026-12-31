"""Resumable historical Kalshi NBA market & candlestick collector + ESPN play wallclock aligner.

Pulls official settled NBA markets & 1-minute two-sided bid/ask candles across all 10 Kalshi NBA series
(`KXNBATOTAL`, `KXNBASPREAD`, `KXNBA1Q-4QTOTAL`, `KXNBA1Q-4QSPREAD`) from both live (`/markets`) and
archived (`/historical/markets`) tiers, plus exact per-play ESPN `wallclock` timestamps so `train_market.py`
can align Apollo v4 predictions to real Kalshi quotes with realistic feed delay and zero lookahead.

Usage:
    uv run python -m courtside.ml.collect_kalshi --since 2026-10-19
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sqlite3
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

from ..feeds.live import ABBR_FIX
from ..feeds.patterns import ESPN_SUMMARY
from .collect import DEFAULT_DB as ESPN_DB, _compact_plays_and_starters
from .features import slate_ymd

log = logging.getLogger(__name__)

KALSHI_PUBLIC_BASE = "https://api.elections.kalshi.com/trade-api/v2"
DEFAULT_KALSHI_DB = Path("data/ml/kalshi_nba.sqlite")

NBA_SERIES: tuple[str, ...] = (
    "KXNBATOTAL",
    "KXNBASPREAD",
    "KXNBA1QTOTAL",
    "KXNBA2QTOTAL",
    "KXNBA3QTOTAL",
    "KXNBA4QTOTAL",
    "KXNBA1QSPREAD",
    "KXNBA2QSPREAD",
    "KXNBA3QSPREAD",
    "KXNBA4QSPREAD",
)

_MONTHS = {
    "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04",
    "MAY": "05", "JUN": "06", "JUL": "07", "AUG": "08",
    "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
}
_EVENT_RE = re.compile(r"^KXNBA(?:([1-4])Q)?(TOTAL|SPREAD)-(\d{2})([A-Z]{3})(\d{2})([A-Z]{6})$")
_SPREAD_SUFFIX_RE = re.compile(r"^([A-Z]{2,4})(\d+(?:\.\d+)?)$")

KALSHI_SCHEMA = """
CREATE TABLE IF NOT EXISTS kalshi_markets (
    ticker TEXT PRIMARY KEY,
    series TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    slate_ymd TEXT NOT NULL,
    game_code TEXT NOT NULL,
    segment TEXT NOT NULL,
    kind TEXT NOT NULL,
    team TEXT,
    strike REAL NOT NULL,
    result TEXT NOT NULL,
    open_ts INTEGER NOT NULL,
    close_ts INTEGER NOT NULL,
    volume REAL NOT NULL DEFAULT 0,
    tier TEXT NOT NULL,
    candles_fetched INTEGER NOT NULL DEFAULT 0,
    candles_zlib BLOB
);
CREATE INDEX IF NOT EXISTS idx_km_slate_game ON kalshi_markets(slate_ymd, game_code);
CREATE INDEX IF NOT EXISTS idx_km_fetched ON kalshi_markets(candles_fetched, tier);

CREATE TABLE IF NOT EXISTS espn_wallclocks (
    game_id TEXT PRIMARY KEY,
    espn_id TEXT NOT NULL,
    slate_ymd TEXT NOT NULL,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    start_time TEXT NOT NULL,
    starters_json TEXT NOT NULL,
    plays_wt_zlib BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ew_slate ON espn_wallclocks(slate_ymd, away, home);
"""


def _iso_to_ts(val: Optional[str]) -> int:
    if not val:
        return 0
    try:
        return int(datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _dollars_to_cents(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        c = int(round(f * 100.0)) if f <= 1.05 else int(round(f))
        return max(0, min(100, c))
    except (TypeError, ValueError):
        return None


def parse_kalshi_nba_market(m: dict[str, Any], series: str, tier: str) -> Optional[dict[str, Any]]:
    """Parse one raw Kalshi market dict into a normalized NBA market row."""
    res = str(m.get("result") or "").lower()
    if res not in ("yes", "no"):
        return None
    ticker = str(m.get("ticker") or "")
    ev = str(m.get("event_ticker") or "")
    match = _EVENT_RE.match(ev)
    if not match:
        return None
    q_digit, kind_raw, yy, mon, dd, game_code = match.groups()
    mm = _MONTHS.get(mon)
    if not mm:
        return None
    s_ymd = f"20{yy}{mm}{dd}"
    segment = f"q{q_digit}" if q_digit else "game"
    kind = "total" if kind_raw == "TOTAL" else "spread"

    suffix = ticker.rsplit("-", 1)[-1] if "-" in ticker else ""
    team: Optional[str] = None
    strike: Optional[float] = None
    fs = m.get("floor_strike")
    if fs is not None:
        try:
            strike = float(fs)
        except (TypeError, ValueError):
            strike = None
    if kind == "spread":
        sm = _SPREAD_SUFFIX_RE.match(suffix)
        if not sm:
            return None
        team = ABBR_FIX.get(sm.group(1), sm.group(1))
        if strike is None:
            strike = float(sm.group(2)) - 0.5
    else:
        if strike is None:
            try:
                strike = float(suffix) - 0.5
            except ValueError:
                return None

    open_ts = _iso_to_ts(m.get("open_time"))
    close_ts = _iso_to_ts(m.get("close_time") or m.get("settlement_ts"))
    if open_ts <= 0 or close_ts <= open_ts:
        return None
    try:
        vol = float(m.get("volume_fp") if m.get("volume_fp") is not None else (m.get("volume") or 0.0))
    except (TypeError, ValueError):
        vol = 0.0

    return {
        "ticker": ticker,
        "series": series,
        "event_ticker": ev,
        "slate_ymd": s_ymd,
        "game_code": game_code,
        "segment": segment,
        "kind": kind,
        "team": team,
        "strike": float(strike),
        "result": res,
        "open_ts": open_ts,
        "close_ts": close_ts,
        "volume": vol,
        "tier": tier,
    }


def parse_candlesticks(raw_list: list[dict[str, Any]]) -> list[list[Any]]:
    """Normalize BOTH live (`close_dollars`, `volume_fp`) and historical (`close`, `volume`) Kalshi candles.

    Returns compact rows: `[end_ts, yes_bid_cents, yes_ask_cents, volume]`.
    """
    out: list[list[Any]] = []
    for c in raw_list or []:
        ts = int(c.get("end_period_ts") or 0)
        if ts <= 0:
            continue
        yb_obj = c.get("yes_bid") or {}
        ya_obj = c.get("yes_ask") or {}
        yb = _dollars_to_cents(yb_obj.get("close_dollars") if "close_dollars" in yb_obj else yb_obj.get("close"))
        ya = _dollars_to_cents(ya_obj.get("close_dollars") if "close_dollars" in ya_obj else ya_obj.get("close"))
        if yb is None or ya is None:
            continue
        try:
            vol = round(float(c.get("volume_fp") if c.get("volume_fp") is not None else (c.get("volume") or 0.0)), 2)
        except (TypeError, ValueError):
            vol = 0.0
        out.append([ts, yb, ya, vol])
    out.sort(key=lambda x: x[0])
    return out


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    params: dict[str, Any],
    sem: asyncio.Semaphore,
    retries: int = 6,
) -> Optional[dict[str, Any]]:
    for attempt in range(retries):
        async with sem:
            try:
                resp = await client.get(url, params=params)
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 429:
                    await asyncio.sleep(min(12.0, 0.75 * (2**attempt)))
                    continue
                if resp.status_code in (500, 502, 503, 504):
                    await asyncio.sleep(min(8.0, 0.5 * (2**attempt)))
                    continue
                return None
            except (httpx.HTTPError, asyncio.TimeoutError):
                if attempt == retries - 1:
                    return None
                await asyncio.sleep(min(8.0, 0.5 * (2**attempt)))
    return None


def _init_kalshi_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(KALSHI_SCHEMA)
    conn.commit()
    return conn


async def _discover_series(
    client: httpx.AsyncClient,
    series: str,
    since_ts: int,
    since_ymd: str,
    sem: asyncio.Semaphore,
    include_historical: bool = True,
) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}

    # 1. Live tier settled markets
    cursor: Optional[str] = None
    while True:
        params: dict[str, Any] = {
            "series_ticker": series,
            "status": "settled",
            "min_close_ts": since_ts,
            "limit": 1000,
        }
        if cursor:
            params["cursor"] = cursor
        data = await _get_json(client, f"{KALSHI_PUBLIC_BASE}/markets", params, sem)
        if not data:
            break
        ms = data.get("markets") or []
        for m in ms:
            parsed = parse_kalshi_nba_market(m, series, tier="live")
            if parsed and parsed["slate_ymd"] >= since_ymd:
                found[parsed["ticker"]] = parsed
        cursor = data.get("cursor")
        if not cursor or not ms:
            break

    # 2. Historical archive tier (< cutoff)
    if include_historical:
        cursor = None
        while True:
            params = {"series_ticker": series, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            data = await _get_json(client, f"{KALSHI_PUBLIC_BASE}/historical/markets", params, sem)
            if not data:
                break
            ms = data.get("markets") or []
            if not ms:
                break
            older_cnt = 0
            for m in ms:
                parsed = parse_kalshi_nba_market(m, series, tier="historical")
                if not parsed:
                    continue
                if parsed["slate_ymd"] < since_ymd:
                    older_cnt += 1
                    continue
                found.setdefault(parsed["ticker"], parsed)
            cursor = data.get("cursor")
            if not cursor or older_cnt == len(ms):
                break

    return list(found.values())


async def _fetch_live_batch(
    client: httpx.AsyncClient,
    batch: list[tuple[str, int, int]],
    sem: asyncio.Semaphore,
) -> dict[str, list[list[Any]]]:
    t0 = min(x[1] for x in batch) - 60
    t1 = max(x[2] for x in batch) + 120
    # Guard Kalshi's 10,000 candlestick ceiling per request
    tickers_csv = ",".join(x[0] for x in batch)
    data = await _get_json(
        client,
        f"{KALSHI_PUBLIC_BASE}/markets/candlesticks",
        {"market_tickers": tickers_csv, "start_ts": t0, "end_ts": t1, "period_interval": 1},
        sem,
    )
    out: dict[str, list[list[Any]]] = {x[0]: [] for x in batch}
    if not data:
        return out
    for m in data.get("markets") or []:
        tk = str(m.get("market_ticker") or m.get("ticker") or "")
        if tk in out:
            out[tk] = parse_candlesticks(m.get("candlesticks") or [])
    return out


async def _fetch_hist_single(
    client: httpx.AsyncClient,
    ticker: str,
    open_ts: int,
    close_ts: int,
    sem: asyncio.Semaphore,
) -> tuple[str, list[list[Any]]]:
    t0 = open_ts - 60
    t1 = min(close_ts + 120, open_ts + 4800 * 60)
    data = await _get_json(
        client,
        f"{KALSHI_PUBLIC_BASE}/historical/markets/{ticker}/candlesticks",
        {"start_ts": t0, "end_ts": t1, "period_interval": 1},
        sem,
    )
    if not data:
        return ticker, []
    return ticker, parse_candlesticks(data.get("candlesticks") or [])


async def _collect_espn_wallclocks(
    conn: sqlite3.Connection,
    espn_db: Path,
    since_ymd: str,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> int:
    """Fetch exact per-play ESPN `wallclock` timestamps for finished games on/after `since_ymd`."""
    if not espn_db.exists():
        log.warning("ESPN DB %s not found; skipping wallclock alignment", espn_db)
        return 0
    ec = sqlite3.connect(str(espn_db))
    ec.row_factory = sqlite3.Row
    games = ec.execute(
        "SELECT game_id, espn_id, game_date, start_time, away, home FROM games "
        "WHERE game_date >= ? ORDER BY start_time ASC",
        (since_ymd,),
    ).fetchall()
    ec.close()

    have = {r[0] for r in conn.execute("SELECT game_id FROM espn_wallclocks").fetchall()}
    todo = [dict(g) for g in games if g["game_id"] not in have]
    if not todo:
        print(f"[kalshi] ESPN wallclocks already synced ({len(have)} games).", flush=True)
        return 0

    print(f"[kalshi] Fetching exact ESPN play wallclocks for {len(todo)} games...", flush=True)

    async def fetch_one(g: dict[str, Any]) -> Optional[tuple[Any, ...]]:
        data = await _get_json(client, ESPN_SUMMARY, {"event": g["espn_id"]}, sem)
        if not data:
            return None
        starters, compact = _compact_plays_and_starters(data, g["home"], g["away"])
        raw_plays = data.get("plays") or []
        if len(raw_plays) != len(compact):
            return None
        for rec, rp in zip(compact, raw_plays):
            wt = _iso_to_ts(rp.get("wallclock"))
            if wt > 0:
                rec["wt"] = wt
        s_ymd = slate_ymd(g["start_time"], g["game_date"])
        blob = zlib.compress(json.dumps(compact, separators=(",", ":")).encode("utf-8"), level=6)
        return (g["game_id"], g["espn_id"], s_ymd, g["away"], g["home"], g["start_time"], json.dumps(starters), blob)

    done = 0
    for i in range(0, len(todo), 40):
        chunk = todo[i : i + 40]
        res = await asyncio.gather(*(fetch_one(g) for g in chunk))
        rows = [r for r in res if r is not None]
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO espn_wallclocks "
                "(game_id,espn_id,slate_ymd,away,home,start_time,starters_json,plays_wt_zlib) "
                "VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
            done += len(rows)
        print(f"  [wallclocks] {min(i + 40, len(todo))}/{len(todo)} processed ({done} saved)", flush=True)
    return done


async def collect_kalshi_nba(
    *,
    since: str = "2026-10-19",
    out_db: Path = DEFAULT_KALSHI_DB,
    espn_db: Path = ESPN_DB,
    include_historical: bool = True,
    max_markets: Optional[int] = None,
    concurrency: int = 6,
) -> dict[str, Any]:
    t0 = time.monotonic()
    since_ymd = since.replace("-", "")
    since_ts = int(datetime.strptime(since_ymd, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
    conn = _init_kalshi_db(out_db)
    sem_k = asyncio.Semaphore(max(1, concurrency))
    sem_e = asyncio.Semaphore(12)

    async with httpx.AsyncClient(timeout=20.0, limits=httpx.Limits(max_connections=24)) as client:
        # 1. Discover settled markets across all 10 NBA series
        print(f"[kalshi] Discovering settled NBA markets since {since} across {len(NBA_SERIES)} series...", flush=True)
        discovered_total = 0
        for s in NBA_SERIES:
            rows = await _discover_series(client, s, since_ts, since_ymd, sem_k, include_historical=include_historical)
            if rows:
                conn.executemany(
                    "INSERT INTO kalshi_markets "
                    "(ticker,series,event_ticker,slate_ymd,game_code,segment,kind,team,strike,result,open_ts,close_ts,volume,tier) "
                    "VALUES (:ticker,:series,:event_ticker,:slate_ymd,:game_code,:segment,:kind,:team,:strike,:result,:open_ts,:close_ts,:volume,:tier) "
                    "ON CONFLICT(ticker) DO UPDATE SET volume=excluded.volume, result=excluded.result, tier=excluded.tier",
                    rows,
                )
                conn.commit()
                discovered_total += len(rows)
            print(f"  {s:14s}: {len(rows):5d} settled markets", flush=True)

        # 2. Fetch 1-minute candlesticks for unfetched markets (resumable!)
        pending_live = conn.execute(
            "SELECT ticker, event_ticker, open_ts, close_ts FROM kalshi_markets "
            "WHERE candles_fetched=0 AND tier='live' ORDER BY slate_ymd DESC, event_ticker ASC"
        ).fetchall()
        pending_hist = conn.execute(
            "SELECT ticker, open_ts, close_ts FROM kalshi_markets "
            "WHERE candles_fetched=0 AND tier='historical' ORDER BY slate_ymd DESC"
        ).fetchall()
        if max_markets is not None:
            pending_live = pending_live[:max_markets]
            pending_hist = pending_hist[: max(0, max_markets - len(pending_live))]

        print(f"[kalshi] Fetching 1-min candles: {len(pending_live):,} live-tier + {len(pending_hist):,} historical-tier", flush=True)

        # Batch live-tier markets by event_ticker keeping (n_markets * span_mins) <= 8000
        by_event: dict[str, list[tuple[str, int, int]]] = {}
        for tk, ev, ots, cts in pending_live:
            by_event.setdefault(ev, []).append((tk, int(ots), int(cts)))

        batches: list[list[tuple[str, int, int]]] = []
        for ev_rows in by_event.values():
            cur_b: list[tuple[str, int, int]] = []
            cur_min_t, cur_max_t = 10**12, 0
            for item in ev_rows:
                nt0 = min(cur_min_t, item[1])
                nt1 = max(cur_max_t, item[2])
                span_mins = max(1, (nt1 - nt0) // 60 + 5)
                if cur_b and (len(cur_b) >= 25 or (len(cur_b) + 1) * span_mins > 8000):
                    batches.append(cur_b)
                    cur_b = [item]
                    cur_min_t, cur_max_t = item[1], item[2]
                else:
                    cur_b.append(item)
                    cur_min_t, cur_max_t = nt0, nt1
            if cur_b:
                batches.append(cur_b)

        fetched_live = 0
        for i in range(0, len(batches), 12):
            sub = batches[i : i + 12]
            results = await asyncio.gather(*(_fetch_live_batch(client, b, sem_k) for b in sub))
            upd = []
            for d in results:
                for tk, candles in d.items():
                    blob = zlib.compress(json.dumps(candles, separators=(",", ":")).encode("utf-8"), level=6)
                    upd.append((1, blob, tk))
            if upd:
                conn.executemany("UPDATE kalshi_markets SET candles_fetched=?, candles_zlib=? WHERE ticker=?", upd)
                conn.commit()
                fetched_live += len(upd)
            if (i // 12) % 10 == 0 or i + 12 >= len(batches):
                print(f"  [live candles] {fetched_live:,}/{len(pending_live):,} markets saved ({time.monotonic() - t0:.0f}s)", flush=True)

        fetched_hist = 0
        for i in range(0, len(pending_hist), 30):
            chunk = pending_hist[i : i + 30]
            results = await asyncio.gather(*(_fetch_hist_single(client, tk, int(ots), int(cts), sem_k) for tk, ots, cts in chunk))
            upd = []
            for tk, candles in results:
                blob = zlib.compress(json.dumps(candles, separators=(",", ":")).encode("utf-8"), level=6)
                upd.append((1, blob, tk))
            if upd:
                conn.executemany("UPDATE kalshi_markets SET candles_fetched=?, candles_zlib=? WHERE ticker=?", upd)
                conn.commit()
                fetched_hist += len(upd)
            if (i // 30) % 20 == 0 or i + 30 >= len(pending_hist):
                print(f"  [hist candles] {fetched_hist:,}/{len(pending_hist):,} markets saved ({time.monotonic() - t0:.0f}s)", flush=True)

        # 3. Sync exact ESPN play wallclocks for all games since `since_ymd`
        wc_added = await _collect_espn_wallclocks(conn, espn_db, since_ymd, client, sem_e)

    total_m = conn.execute("SELECT COUNT(*) FROM kalshi_markets").fetchone()[0]
    total_c = conn.execute("SELECT COUNT(*) FROM kalshi_markets WHERE candles_fetched=1").fetchone()[0]
    total_w = conn.execute("SELECT COUNT(*) FROM espn_wallclocks").fetchone()[0]
    conn.close()
    summary = {
        "db": str(out_db),
        "discovered": discovered_total,
        "total_markets": total_m,
        "markets_with_candles": total_c,
        "espn_wallclock_games": total_w,
        "wallclocks_added": wc_added,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    print("[kalshi] Done:", json.dumps(summary, indent=2), flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect historical Kalshi NBA markets, 1-min candles & ESPN play wallclocks")
    parser.add_argument("--since", default="2026-10-19", help="Earliest NBA slate date YYYY-MM-DD (default: 2026-10-19)")
    parser.add_argument("--out", type=Path, default=DEFAULT_KALSHI_DB)
    parser.add_argument("--espn-db", type=Path, default=ESPN_DB)
    parser.add_argument("--live-only", action="store_true", help="Skip /historical/markets archive tier (< cutoff)")
    parser.add_argument("--max-markets", type=int, default=None, help="Optional cap for smoke testing")
    parser.add_argument("--concurrency", type=int, default=6)
    args = parser.parse_args()
    asyncio.run(
        collect_kalshi_nba(
            since=args.since,
            out_db=args.out,
            espn_db=args.espn_db,
            include_historical=not args.live_only,
            max_markets=args.max_markets,
            concurrency=args.concurrency,
        )
    )


if __name__ == "__main__":
    main()
