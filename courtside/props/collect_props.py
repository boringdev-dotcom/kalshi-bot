"""Resumable collector for Pre-Game Kalshi NBA Player Props & multi-season ESPN player boxscores.

Zero-leakage, survivorship-free data stored in `data/ml/kalshi_props.sqlite`:
  1. `player_boxscores`: Full ESPN boxscores for every NBA game in `data/ml/espn_games.sqlite`
     (`season >= 2025`, ~3,000+ games) including permanent `player_id`, `starter`, `dnp`, `mins`,
     `pts`, `reb`, `ast`, `tpm`, `fga`, `tpa`, `fta`, `tov`, `stl`, `blk`.
  2. `prop_markets`: ALL settled Kalshi NBA Player Prop markets (`KXNBAPTS`, `KXNBAREB`, `KXNBAAST`,
     `KXNBA3PT`) with NO final-volume filter (zero survivorship bias!). Only markets opened strictly
     before ESPN `start_time` have their 1-minute PRE-GAME candlesticks (`[start_ts - 5400, start_ts - 60]`)
     fetched so in-game price movement can NEVER leak into pre-game evaluation.

Usage:
    uv run python -m courtside.props.collect_props --since 2026-11-25 --live-only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import time
import unicodedata
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from ..feeds.live import ABBR_FIX
from ..feeds.patterns import ESPN_SUMMARY
from ..ml.collect import DEFAULT_DB as ESPN_DB

_ET = ZoneInfo("America/New_York")


def _slate_ymd(start_time: Optional[str], fallback_date: str = "") -> str:
    """US-Eastern NBA slate date YYYYMMDD (with 5 AM ET cutoff for late games)."""
    if start_time:
        try:
            dt = datetime.fromisoformat(str(start_time).replace("Z", "+00:00")).astimezone(_ET)
            if dt.hour < 5:
                dt = dt - timedelta(days=1)
            return dt.strftime("%Y%m%d")
        except Exception:
            pass
    return (fallback_date or "").replace("-", "")[:8]

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
DEFAULT_PROPS_DB = Path("data/ml/kalshi_props.sqlite")

PROP_SERIES: dict[str, str] = {
    "KXNBAPTS": "pts",
    "KXNBAREB": "reb",
    "KXNBAAST": "ast",
    "KXNBA3PT": "tpm",
}

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_EV_RE = re.compile(r"^[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})([A-Z]{6})$")
_SUFFIX_RE = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b\.?", re.IGNORECASE)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS boxscore_games (
    espn_id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL,
    season INTEGER NOT NULL,
    slate_ymd TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    pregame_total REAL,
    pregame_spread REAL
);

CREATE TABLE IF NOT EXISTS player_boxscores (
    espn_id TEXT NOT NULL,
    player_id TEXT NOT NULL,
    player_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    team TEXT NOT NULL,
    opp TEXT NOT NULL,
    is_home INTEGER NOT NULL,
    starter INTEGER NOT NULL,
    dnp INTEGER NOT NULL,
    mins REAL NOT NULL,
    pts INTEGER NOT NULL,
    reb INTEGER NOT NULL,
    ast INTEGER NOT NULL,
    tpm INTEGER NOT NULL,
    fga INTEGER NOT NULL,
    tpa INTEGER NOT NULL,
    fta INTEGER NOT NULL,
    tov INTEGER NOT NULL,
    stl INTEGER NOT NULL,
    blk INTEGER NOT NULL,
    PRIMARY KEY (espn_id, player_id)
);
CREATE INDEX IF NOT EXISTS idx_pb_norm ON player_boxscores(norm_name);
CREATE INDEX IF NOT EXISTS idx_pb_pid ON player_boxscores(player_id);

CREATE TABLE IF NOT EXISTS prop_markets (
    ticker TEXT PRIMARY KEY,
    event_ticker TEXT NOT NULL,
    series_ticker TEXT NOT NULL,
    stat_kind TEXT NOT NULL,
    slate_ymd TEXT NOT NULL,
    game_code TEXT NOT NULL,
    player_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    team_hint TEXT,
    strike REAL NOT NULL,
    result TEXT NOT NULL,
    tier TEXT NOT NULL,
    open_ts INTEGER,
    close_ts INTEGER,
    game_start_ts INTEGER,
    espn_id TEXT,
    candles_fetched INTEGER DEFAULT 0,
    candles_zlib BLOB
);
CREATE INDEX IF NOT EXISTS idx_pm_slate ON prop_markets(slate_ymd, game_code);
CREATE INDEX IF NOT EXISTS idx_pm_pending ON prop_markets(candles_fetched, tier);
"""


def normalize_player_name(name: str) -> str:
    """Accent-stripped, punctuation-free, suffix-stripped lowercase player name for robust Kalshi<->ESPN matching."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii")
    s = s.lower().replace("-", " ").replace("'", "").replace(".", " ")
    s = _SUFFIX_RE.sub("", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _iso_to_ts(iso: Optional[str]) -> Optional[int]:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def _to_cents(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        return max(0, min(100, int(round(float(val) * 100.0))))
    except Exception:
        return None


def parse_prop_market(raw: dict[str, Any], series_ticker: str, tier: str) -> Optional[dict[str, Any]]:
    """Parse settled Kalshi NBA player prop market (`Tobias Harris: 25+ points`, `floor_strike=24.5`)."""
    res = (raw.get("result") or "").lower().strip()
    if res not in ("yes", "no"):
        return None
    ticker = raw.get("ticker") or ""
    ev = raw.get("event_ticker") or ""
    m = _EV_RE.match(ev.strip().upper())
    if not m:
        return None
    yy, mon, dd, gcode = int(m.group(1)), _MONTHS.get(m.group(2)), int(m.group(3)), m.group(4)
    if not mon:
        return None
    s_ymd = f"{2000 + yy:04d}{mon:02d}{dd:02d}"

    fl = raw.get("floor_strike")
    if fl is None:
        return None
    try:
        strike = float(fl)
    except Exception:
        return None

    title = (raw.get("title") or raw.get("yes_sub_title") or "").strip()
    if ":" not in title:
        return None
    pname = title.split(":", 1)[0].strip()
    norm = normalize_player_name(pname)
    if not norm:
        return None

    # Optional 3-letter team hint from middle ticker segment (e.g. `SASTHARRIS23` -> `SAS`)
    parts = ticker.split("-")
    team_hint = parts[2][:3].upper() if len(parts) >= 3 and len(parts[2]) >= 3 else None

    return {
        "ticker": ticker,
        "event_ticker": ev,
        "series_ticker": series_ticker,
        "stat_kind": PROP_SERIES[series_ticker],
        "slate_ymd": s_ymd,
        "game_code": gcode,
        "player_name": pname,
        "norm_name": norm,
        "team_hint": team_hint,
        "strike": strike,
        "result": res,
        "tier": tier,
        "open_ts": _iso_to_ts(raw.get("open_time")),
        "close_ts": _iso_to_ts(raw.get("close_time")),
    }


def parse_prop_candles(raw_candles: list[dict[str, Any]], max_ts: Optional[int] = None) -> list[list[Any]]:
    """Normalize Kalshi candlesticks and optionally drop any candle with `ts > max_ts` (strict pre-game!)."""
    out: list[list[Any]] = []
    for c in raw_candles or []:
        ts = c.get("end_period_ts")
        if ts is None:
            continue
        tsi = int(ts)
        if max_ts is not None and tsi > max_ts:
            continue
        yb_obj = c.get("yes_bid") or {}
        ya_obj = c.get("yes_ask") or {}
        yb = _to_cents(yb_obj.get("close_dollars") if "close_dollars" in yb_obj else yb_obj.get("close"))
        ya = _to_cents(ya_obj.get("close_dollars") if "close_dollars" in ya_obj else ya_obj.get("close"))
        if yb is None or ya is None:
            continue
        vol = float(c.get("volume_fp") if "volume_fp" in c else (c.get("volume") or 0.0))
        out.append([tsi, int(yb), int(ya), round(vol, 2)])
    out.sort(key=lambda r: r[0])
    return out


def parse_espn_boxscore(summary: dict[str, Any], espn_id: str, home_abbr: str, away_abbr: str) -> list[tuple[Any, ...]]:
    """Extract per-player boxscore rows from an ESPN `summary?event={id}` payload."""
    rows: list[tuple[Any, ...]] = []
    bp = (summary.get("boxscore") or {}).get("players") or []
    for t_entry in bp:
        raw_ab = ((t_entry.get("team") or {}).get("abbreviation") or "").upper()
        team = ABBR_FIX.get(raw_ab, raw_ab)
        is_home = 1 if team == home_abbr else 0
        opp = away_abbr if is_home else home_abbr
        st_list = t_entry.get("statistics") or []
        if not st_list:
            continue
        st = st_list[0]
        labels = [str(x).upper() for x in (st.get("labels") or [])]
        idx = {lbl: i for i, lbl in enumerate(labels)}

        def _int_stat(arr: list[str], key: str) -> int:
            i = idx.get(key)
            if i is None or i >= len(arr):
                return 0
            try:
                return int(float(arr[i]))
            except Exception:
                return 0

        def _made_att(arr: list[str], key: str) -> tuple[int, int]:
            i = idx.get(key)
            if i is None or i >= len(arr) or "-" not in str(arr[i]):
                return 0, 0
            a, b = str(arr[i]).split("-", 1)
            try:
                return int(a), int(b)
            except Exception:
                return 0, 0

        def _mins(arr: list[str]) -> float:
            i = idx.get("MIN")
            if i is None or i >= len(arr):
                return 0.0
            s = str(arr[i]).strip()
            if not s or s == "--":
                return 0.0
            if ":" in s:
                m_s, sec_s = s.split(":", 1)
                try:
                    return round(float(m_s) + float(sec_s) / 60.0, 2)
                except Exception:
                    return 0.0
            try:
                return round(float(s), 2)
            except Exception:
                return 0.0

        for ath in st.get("athletes") or []:
            a = ath.get("athlete") or {}
            pid = str(a.get("id") or "").strip()
            pname = str(a.get("displayName") or a.get("shortName") or "").strip()
            if not pid or not pname:
                continue
            dnp = 1 if ath.get("didNotPlay") else 0
            starter = 1 if ath.get("starter") else 0
            stats = ath.get("stats") or []
            mins = 0.0 if (dnp or not stats) else _mins(stats)
            if mins <= 0.0:
                dnp = 1
            _, fga = _made_att(stats, "FG") if stats else (0, 0)
            tpm, tpa = _made_att(stats, "3PT") if stats else (0, 0)
            _, fta = _made_att(stats, "FT") if stats else (0, 0)
            pts = _int_stat(stats, "PTS") if stats else 0
            reb = _int_stat(stats, "REB") if stats else 0
            ast = _int_stat(stats, "AST") if stats else 0
            tov = _int_stat(stats, "TO") if stats else 0
            stl = _int_stat(stats, "STL") if stats else 0
            blk = _int_stat(stats, "BLK") if stats else 0
            rows.append((
                espn_id, pid, pname, normalize_player_name(pname),
                team, opp, is_home, starter, dnp, mins,
                pts, reb, ast, tpm, fga, tpa, fta, tov, stl, blk,
            ))
    return rows


async def _get_json_retry(
    client: httpx.AsyncClient,
    url: str,
    params: Optional[dict[str, Any]] = None,
    *,
    sem: Optional[asyncio.Semaphore] = None,
    retries: int = 6,
    base_delay: float = 0.5,
) -> Optional[dict[str, Any]]:
    for attempt in range(retries):
        try:
            if sem is not None:
                async with sem:
                    r = await client.get(url, params=params)
            else:
                r = await client.get(url, params=params)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                await asyncio.sleep(base_delay * (2.0 ** min(attempt, 4)))
                continue
            return None
        except Exception:
            await asyncio.sleep(base_delay * (2.0 ** min(attempt, 3)))
    return None


async def _sync_espn_boxscores(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    espn_db: Path,
    min_season: int,
    sem: asyncio.Semaphore,
) -> tuple[int, dict[tuple[str, str], tuple[str, int]]]:
    """Fetch official ESPN player boxscores for all games with `season >= min_season` in `espn_games.sqlite`."""
    ec = sqlite3.connect(str(espn_db))
    ec.row_factory = sqlite3.Row
    games = ec.execute(
        "SELECT game_id, espn_id, season, game_date, start_time, away, home, pregame_total, pregame_spread "
        "FROM games WHERE season >= ? ORDER BY start_time ASC",
        (min_season,),
    ).fetchall()
    ec.close()

    existing = {r[0] for r in conn.execute("SELECT espn_id FROM boxscore_games").fetchall()}
    game_lookup: dict[tuple[str, str], tuple[str, int]] = {}
    pending = []
    for g in games:
        s_ymd = _slate_ymd(g["start_time"], g["game_date"] or "")
        st_ts = _iso_to_ts(g["start_time"]) or 0
        away = ABBR_FIX.get(g["away"], g["away"])
        home = ABBR_FIX.get(g["home"], g["home"])
        game_lookup[(s_ymd, f"{away}{home}")] = (str(g["espn_id"]), st_ts)
        if str(g["espn_id"]) not in existing:
            pending.append((dict(g), s_ymd, st_ts, away, home))

    print(f"[props] Step 1/3: ESPN boxscores (season>={min_season}): {len(existing):,} cached, {len(pending):,} pending", flush=True)
    added = 0
    t0 = time.monotonic()

    async def _one(item: tuple[dict[str, Any], str, int, str, str]) -> Optional[tuple[tuple[Any, ...], list[tuple[Any, ...]]]]:
        g, s_ymd, st_ts, away, home = item
        eid = str(g["espn_id"])
        d = await _get_json_retry(client, ESPN_SUMMARY, {"event": eid}, sem=sem)
        if not d:
            return None
        prows = parse_espn_boxscore(d, eid, home, away)
        if not prows:
            return None
        grow = (eid, g["game_id"], int(g["season"]), s_ymd, st_ts, away, home, g["pregame_total"], g["pregame_spread"])
        return grow, prows

    for i in range(0, len(pending), 40):
        chunk = pending[i : i + 40]
        results = await asyncio.gather(*(_one(it) for it in chunk))
        g_ins, p_ins = [], []
        for res in results:
            if res is None:
                continue
            g_ins.append(res[0])
            p_ins.extend(res[1])
        if g_ins:
            conn.executemany(
                "INSERT OR REPLACE INTO boxscore_games (espn_id, game_id, season, slate_ymd, start_ts, away, home, pregame_total, pregame_spread) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                g_ins,
            )
            conn.executemany(
                "INSERT OR REPLACE INTO player_boxscores "
                "(espn_id, player_id, player_name, norm_name, team, opp, is_home, starter, dnp, mins, pts, reb, ast, tpm, fga, tpa, fta, tov, stl, blk) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                p_ins,
            )
            conn.commit()
            added += len(g_ins)
        if (i // 40) % 10 == 0 or i + 40 >= len(pending):
            print(f"  [boxscores] +{added:,}/{len(pending):,} games ({time.monotonic() - t0:.0f}s)", flush=True)
    return added, game_lookup


def _find_lineup_shock_pairs(conn: sqlite3.Connection, min_abs_promo: float = 0.5) -> set[tuple[str, str]]:
    """Chronologically identify `(espn_id, norm_name)` pairs with `|is_starter - starter_rate_10g| >= min_abs_promo`."""
    from collections import defaultdict, deque

    games = conn.execute("SELECT espn_id FROM boxscore_games ORDER BY start_ts ASC, espn_id ASC").fetchall()
    pb = conn.execute("SELECT espn_id, player_id, norm_name, starter, dnp, mins FROM player_boxscores").fetchall()
    by_g: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    for row in pb:
        by_g[row[0]].append(row)

    st_hist: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=10))
    shock_pairs: set[tuple[str, str]] = set()
    for (eid,) in games:
        g_rows = by_g.get(eid) or []
        for _, pid, norm, starter, dnp, mins in g_rows:
            if dnp or float(mins) <= 0.0:
                continue
            q = st_hist.get(pid)
            if q and len(q) >= 3:
                rate = sum(q) / len(q)
                if abs(float(starter) - rate) >= min_abs_promo:
                    shock_pairs.add((eid, norm))
        for _, pid, _, starter, dnp, mins in g_rows:
            if not dnp and float(mins) > 0.0:
                st_hist[pid].append(float(starter))
    return shock_pairs


async def collect_props_all(
    *,
    since: str = "2026-11-25",
    min_season: int = 2025,
    out_db: Path = DEFAULT_PROPS_DB,
    espn_db: Path = ESPN_DB,
    include_historical: bool = False,
    lineup_shock_only: bool = False,
    series_filter: Optional[list[str]] = None,
    concurrency: int = 6,
) -> dict[str, Any]:
    t0 = time.monotonic()
    since_ymd = since.replace("-", "")
    out_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(out_db))
    conn.executescript(SCHEMA_SQL)
    conn.commit()

    series_list = series_filter if series_filter else list(PROP_SERIES.keys())
    sem_e = asyncio.Semaphore(12)
    sem_k = asyncio.Semaphore(concurrency)

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers={"User-Agent": "courtside-props-ml/1.0"}) as client:
        # 1. Sync ESPN multi-season player boxscores
        box_added, game_lookup = await _sync_espn_boxscores(client, conn, espn_db, min_season, sem_e)

        # 2. Discover ALL settled Kalshi NBA Player Prop markets (NO volume filter = zero survivorship bias!)
        print(f"[props] Step 2/3: Discovering Kalshi NBA prop markets since {since} (historical={include_historical})...", flush=True)
        existing_tk = {r[0] for r in conn.execute("SELECT ticker FROM prop_markets").fetchall()}
        discovered = 0
        for st in series_list:
            tiers = [("live", f"{KALSHI_BASE}/markets", {"series_ticker": st, "status": "settled", "limit": 200})]
            if include_historical:
                tiers.append(("historical", f"{KALSHI_BASE}/historical/markets", {"series_ticker": st, "limit": 200}))
            for tier, url, base_p in tiers:
                cursor = None
                pages = 0
                while pages < 300:
                    params = dict(base_p)
                    if cursor:
                        params["cursor"] = cursor
                    await asyncio.sleep(0.08)
                    d = await _get_json_retry(client, url, params, sem=sem_k)
                    if not d:
                        break
                    mkts = d.get("markets") or []
                    if not mkts:
                        break
                    ins = []
                    min_slate_page = "99999999"
                    for m in mkts:
                        parsed = parse_prop_market(m, st, tier)
                        if not parsed:
                            continue
                        if parsed["slate_ymd"] < min_slate_page:
                            min_slate_page = parsed["slate_ymd"]
                        if parsed["slate_ymd"] < since_ymd:
                            continue
                        if parsed["ticker"] in existing_tk:
                            continue
                        gl = game_lookup.get((parsed["slate_ymd"], parsed["game_code"]))
                        espn_id = gl[0] if gl else None
                        g_start = gl[1] if gl else None
                        existing_tk.add(parsed["ticker"])
                        ins.append((
                            parsed["ticker"], parsed["event_ticker"], parsed["series_ticker"], parsed["stat_kind"],
                            parsed["slate_ymd"], parsed["game_code"], parsed["player_name"], parsed["norm_name"],
                            parsed["team_hint"], parsed["strike"], parsed["result"], parsed["tier"],
                            parsed["open_ts"], parsed["close_ts"], g_start, espn_id,
                        ))
                    if ins:
                        conn.executemany(
                            "INSERT OR IGNORE INTO prop_markets "
                            "(ticker, event_ticker, series_ticker, stat_kind, slate_ymd, game_code, player_name, norm_name, "
                            " team_hint, strike, result, tier, open_ts, close_ts, game_start_ts, espn_id) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            ins,
                        )
                        conn.commit()
                        discovered += len(ins)
                    cursor = d.get("cursor")
                    pages += 1
                    if not cursor or min_slate_page < since_ymd:
                        break
            cnt = conn.execute("SELECT COUNT(*) FROM prop_markets WHERE series_ticker=?", (st,)).fetchone()[0]
            pre_cnt = conn.execute(
                "SELECT COUNT(*) FROM prop_markets WHERE series_ticker=? AND game_start_ts IS NOT NULL AND open_ts IS NOT NULL AND open_ts <= game_start_ts - 600",
                (st,),
            ).fetchone()[0]
            print(f"  [kalshi] {st:10s}: {cnt:,} total settled, {pre_cnt:,} opened strictly pre-game", flush=True)

        # 3. Fetch STRICTLY PRE-GAME 1-minute candlesticks (`[start_ts - 5400, start_ts - 60]`) ONLY for markets opened pre-game!
        # Mark in-game-only markets (opened after start_ts - 600) as candles_fetched = -1 so we never waste API calls on them.
        conn.execute(
            "UPDATE prop_markets SET candles_fetched = -1 WHERE candles_fetched = 0 AND (game_start_ts IS NULL OR open_ts IS NULL OR open_ts > game_start_ts - 600)"
        )
        conn.commit()

        pending_live = conn.execute(
            "SELECT ticker, event_ticker, game_start_ts FROM prop_markets WHERE candles_fetched=0 AND tier='live' ORDER BY event_ticker, ticker"
        ).fetchall()
        pending_hist_all = conn.execute(
            "SELECT ticker, game_start_ts, espn_id, norm_name FROM prop_markets WHERE candles_fetched=0 AND tier='historical' ORDER BY slate_ymd DESC"
        ).fetchall()
        if lineup_shock_only and pending_hist_all:
            shock_pairs = _find_lineup_shock_pairs(conn, min_abs_promo=0.5)
            pending_hist = [(tk, gts) for tk, gts, eid, norm in pending_hist_all if (eid, norm) in shock_pairs]
            print(
                f"[props] Lineup-shock historical filter: {len(pending_hist):,}/{len(pending_hist_all):,} hist props match |starter_promo|>=0.5",
                flush=True,
            )
        else:
            pending_hist = [(tk, gts) for tk, gts, _, _ in pending_hist_all]
        print(f"[props] Step 3/3: Fetching strictly PRE-GAME 1m candles (90m before tip) -> live={len(pending_live):,}, hist={len(pending_hist):,}", flush=True)

        # Batch live markets by event_ticker (up to 40 markets per batch -> 40 * 90m = 3,600 candles << 10,000 API cap!)
        by_ev: dict[str, list[tuple[str, int]]] = {}
        for tk, ev, gts in pending_live:
            by_ev.setdefault(ev, []).append((tk, int(gts)))
        batches: list[list[tuple[str, int]]] = []
        for ev_items in by_ev.values():
            for j in range(0, len(ev_items), 35):
                batches.append(ev_items[j : j + 35])

        async def _fetch_live_batch(batch: list[tuple[str, int]]) -> dict[str, list[list[Any]]]:
            gts = batch[0][1]
            t0_w = gts - 5400  # 90 min before tip-off
            t1_w = gts - 60    # STRICTLY 1 min before tip-off (ZERO in-game candles!)
            d = await _get_json_retry(
                client,
                f"{KALSHI_BASE}/markets/candlesticks",
                {"market_tickers": ",".join(x[0] for x in batch), "start_ts": t0_w, "end_ts": t1_w, "period_interval": 1},
                sem=sem_k,
            )
            out = {x[0]: [] for x in batch}
            if not d:
                return out
            max_ts_by_tk = {x[0]: x[1] - 60 for x in batch}
            for m in d.get("markets") or []:
                tk = m.get("market_ticker")
                if tk in out:
                    out[tk] = parse_prop_candles(m.get("candlesticks") or [], max_ts=max_ts_by_tk[tk])
            return out

        fetched_live = 0
        for i in range(0, len(batches), 10):
            sub = batches[i : i + 10]
            results = await asyncio.gather(*(_fetch_live_batch(b) for b in sub))
            upd = []
            for d in results:
                for tk, cands in d.items():
                    blob = zlib.compress(json.dumps(cands, separators=(",", ":")).encode("utf-8"), level=6)
                    upd.append((1, blob, tk))
            if upd:
                conn.executemany("UPDATE prop_markets SET candles_fetched=?, candles_zlib=? WHERE ticker=?", upd)
                conn.commit()
                fetched_live += len(upd)
            if (i // 10) % 10 == 0 or i + 10 >= len(batches):
                print(f"  [live pre-game candles] {fetched_live:,}/{len(pending_live):,} ({time.monotonic() - t0:.0f}s)", flush=True)

        async def _fetch_hist_one(tk: str, gts: int) -> tuple[str, list[list[Any]]]:
            d = await _get_json_retry(
                client,
                f"{KALSHI_BASE}/historical/markets/{tk}/candlesticks",
                {"start_ts": gts - 5400, "end_ts": gts - 60, "period_interval": 1},
                sem=sem_k,
            )
            if not d:
                return tk, []
            return tk, parse_prop_candles(d.get("candlesticks") or [], max_ts=gts - 60)

        fetched_hist = 0
        for i in range(0, len(pending_hist), 25):
            chunk = pending_hist[i : i + 25]
            results = await asyncio.gather(*(_fetch_hist_one(tk, int(gts)) for tk, gts in chunk))
            upd = []
            for tk, cands in results:
                blob = zlib.compress(json.dumps(cands, separators=(",", ":")).encode("utf-8"), level=6)
                upd.append((1, blob, tk))
            if upd:
                conn.executemany("UPDATE prop_markets SET candles_fetched=?, candles_zlib=? WHERE ticker=?", upd)
                conn.commit()
                fetched_hist += len(upd)
            if (i // 25) % 25 == 0 or i + 25 >= len(pending_hist):
                print(f"  [hist pre-game candles] {fetched_hist:,}/{len(pending_hist):,} ({time.monotonic() - t0:.0f}s)", flush=True)

    summary = {
        "db": str(out_db),
        "boxscore_games": conn.execute("SELECT COUNT(*) FROM boxscore_games").fetchone()[0],
        "boxscore_added": box_added,
        "player_boxscore_rows": conn.execute("SELECT COUNT(*) FROM player_boxscores").fetchone()[0],
        "props_discovered": discovered,
        "props_total": conn.execute("SELECT COUNT(*) FROM prop_markets").fetchone()[0],
        "props_pregame_with_candles": conn.execute("SELECT COUNT(*) FROM prop_markets WHERE candles_fetched=1").fetchone()[0],
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    conn.close()
    print("[props] Done:", json.dumps(summary, indent=2), flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect Pre-Game Kalshi NBA Player Props & ESPN boxscores")
    parser.add_argument("--since", default="2026-11-25", help="Earliest Kalshi slate date YYYY-MM-DD (default: 2026-11-25)")
    parser.add_argument("--min-season", type=int, default=2025, help="Earliest ESPN boxscore season (default: 2025)")
    parser.add_argument("--out", type=Path, default=DEFAULT_PROPS_DB)
    parser.add_argument("--espn-db", type=Path, default=ESPN_DB)
    parser.add_argument("--include-historical", action="store_true", help="Also pull /historical/markets (< Nov 25)")
    parser.add_argument("--lineup-shock-only", action="store_true", help="For /historical candles, only fetch players with |starter_promo|>=0.5")
    parser.add_argument("--series", nargs="*", default=None)
    parser.add_argument("--concurrency", type=int, default=6)
    args = parser.parse_args()
    asyncio.run(
        collect_props_all(
            since=args.since,
            min_season=args.min_season,
            out_db=args.out,
            espn_db=args.espn_db,
            include_historical=args.include_historical,
            lineup_shock_only=args.lineup_shock_only,
            series_filter=args.series,
            concurrency=args.concurrency,
        )
    )


if __name__ == "__main__":
    main()
