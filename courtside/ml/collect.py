"""Resumable historical NBA data collector using ESPN's public scoreboard + summary APIs.

Uses the exact same ESPN endpoints and team-abbreviation mapping as `courtside/feeds/live.py`
and `courtside/feeds/patterns.py` so historical training data has zero train/serve skew.

Usage:
    python -m courtside.ml.collect --seasons 2023 2024 2025 2026 2027
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import time
import zlib
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import httpx

from ..feeds.live import ABBR_FIX, ESPN_SCOREBOARD
from ..feeds.patterns import ESPN_SUMMARY, FOUL_EXCLUDE, _clock

log = logging.getLogger(__name__)

DEFAULT_DB = Path("data/ml/espn_games.sqlite")
ESPN_CORE_ODDS = "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events/{eid}/competitions/{eid}/odds"

# NBA season date windows: season year Y runs roughly Oct (Y-1) through late June Y.
SEASON_WINDOWS = {
    2022: (date(2021, 10, 18), date(2022, 6, 20)),
    2023: (date(2022, 10, 17), date(2023, 6, 18)),
    2024: (date(2023, 10, 23), date(2024, 6, 20)),
    2025: (date(2024, 10, 21), date(2025, 6, 25)),
    2026: (date(2025, 10, 20), date(2026, 6, 25)),
    2027: (date(2026, 10, 19), date(2027, 6, 25)),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    espn_id TEXT NOT NULL,
    season INTEGER NOT NULL,
    season_type INTEGER NOT NULL,
    game_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    away_score INTEGER NOT NULL,
    home_score INTEGER NOT NULL,
    away_quarters TEXT NOT NULL,
    home_quarters TEXT NOT NULL,
    periods INTEGER NOT NULL,
    pregame_total REAL,
    pregame_spread REAL,
    n_plays INTEGER NOT NULL,
    starters_json TEXT NOT NULL,
    plays_zlib BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_games_date ON games(game_date);
CREATE INDEX IF NOT EXISTS idx_games_season ON games(season, season_type);
"""


def _fix(abbr: str) -> str:
    return ABBR_FIX.get(abbr, abbr)


def _init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def _date_chunks(start: date, end: date, step_days: int = 14) -> list[tuple[str, str]]:
    today = date.today()
    end = min(end, today)
    chunks: list[tuple[str, str]] = []
    cur = start
    while cur <= end:
        nxt = min(cur + timedelta(days=step_days - 1), end)
        chunks.append((cur.strftime("%Y%m%d"), nxt.strftime("%Y%m%d")))
        cur = nxt + timedelta(days=1)
    return chunks


def _extract_odds(odds_list: list[dict[str, Any]], home_abbr: str) -> tuple[Optional[float], Optional[float]]:
    """Extract consensus pregame (overUnder, home_spread) excluding any in-game/live odds."""
    totals: list[float] = []
    spreads: list[float] = []
    for odds in odds_list or []:
        if not isinstance(odds, dict):
            continue
        prov_name = ((odds.get("provider") or {}).get("name") or "").lower()
        if "live" in prov_name:
            continue
        ou = odds.get("overUnder")
        sp = odds.get("spread")
        if ou is not None:
            try:
                v = float(ou)
                if 160.0 <= v <= 300.0:
                    totals.append(v)
            except (TypeError, ValueError):
                pass
        if sp is not None:
            try:
                v = float(sp)
                home_odds = odds.get("homeTeamOdds") or {}
                if "favorite" in home_odds:
                    if home_odds["favorite"] and v > 0:
                        v = -v
                    elif not home_odds["favorite"] and v < 0:
                        v = abs(v)
                if -40.0 <= v <= 40.0:
                    spreads.append(v)
            except (TypeError, ValueError):
                pass
    total = sorted(totals)[len(totals) // 2] if totals else None
    spread = sorted(spreads)[len(spreads) // 2] if spreads else None
    return total, spread


def _parse_quarters(side: dict[str, Any]) -> list[int]:
    out: list[int] = []
    for entry in side.get("linescores") or []:
        try:
            out.append(int(float(entry.get("value") or 0)))
        except (TypeError, ValueError):
            out.append(0)
    return out


def _compact_plays_and_starters(summary: dict[str, Any], home_abbr: str, away_abbr: str) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    """Parse ESPN summary JSON into starter IDs and compact play records matching `parse_espn`."""
    starters: dict[str, list[str]] = {home_abbr: [], away_abbr: []}
    player_team: dict[str, str] = {}
    for side in (summary.get("boxscore") or {}).get("players") or []:
        abbr = _fix((side.get("team") or {}).get("abbreviation", ""))
        stats = (side.get("statistics") or [{}])[0]
        for a in stats.get("athletes") or []:
            ath = a.get("athlete") or {}
            pid = str(ath.get("id", ""))
            if not pid:
                continue
            player_team[pid] = abbr
            if a.get("starter") and abbr in starters:
                starters[abbr].append(pid)

    team_ids = {
        str((t.get("team") or {}).get("id")): _fix((t.get("team") or {}).get("abbreviation", ""))
        for t in (summary.get("boxscore") or {}).get("teams") or []
    }

    plays: list[dict[str, Any]] = []
    for play in summary.get("plays") or []:
        kind = (play.get("type") or {}).get("text") or ""
        text = " ".join((play.get("text") or "").split())
        period = int((play.get("period") or {}).get("number") or 0)
        clock_str = (play.get("clock") or {}).get("displayValue") or "0:00"
        clock_sec = _clock(clock_str)
        team = team_ids.get(str((play.get("team") or {}).get("id")))
        parts = [str((x.get("athlete") or {}).get("id")) for x in (play.get("participants") or []) if (x.get("athlete") or {}).get("id")]
        is_scoring = bool(play.get("scoringPlay"))
        is_shooting = bool(play.get("shootingPlay"))
        pts = int(play.get("scoreValue") or 0) if is_scoring else 0
        kind_l = kind.lower()
        text_l = text.lower()

        is_foul = "foul" in kind_l
        counts_team_foul = is_foul and bool(team) and not any(x in kind_l for x in FOUL_EXCLUDE)
        is_sub = kind == "Substitution"
        is_timeout = "timeout" in kind_l or "timeout" in text_l
        is_turnover = "turnover" in kind_l or "turnover" in text_l or "shot clock" in kind_l
        is_oreb = "offensive rebound" in kind_l or "offensive rebound" in text_l
        is_dreb = "defensive rebound" in kind_l or "defensive rebound" in text_l
        is_ft = "free throw" in kind_l or "free throw" in text_l or play.get("pointsAttempted") == 1
        pts_att = play.get("pointsAttempted")
        is_three = (pts_att == 3 or "three point" in text_l or "3-pt" in text_l or "3pt" in text_l or pts == 3) and not is_ft
        is_ejection = "ejected" in text_l

        rec: dict[str, Any] = {
            "p": period,
            "c": round(clock_sec, 1),
            "t": team,
            "a": int(play.get("awayScore") or 0),
            "h": int(play.get("homeScore") or 0),
            "pts": pts,
            "sh": int(is_shooting),
            "sc": int(is_scoring),
            "th": int(is_three),
            "ft": int(is_ft),
            "to": int(is_turnover),
            "fl": int(is_foul),
            "tf": int(counts_team_foul),
            "or": int(is_oreb),
            "dr": int(is_dreb),
            "sb": int(is_sub),
            "tm": int(is_timeout),
            "ej": int(is_ejection),
        }
        if is_sub and len(parts) >= 2:
            rec["in"] = parts[0]
            rec["out"] = parts[1]
            rec["st"] = player_team.get(parts[0], team)
        elif is_foul and parts:
            rec["pid"] = parts[0]
        plays.append(rec)

    return starters, plays


async def _get_json(client: httpx.AsyncClient, url: str, params: dict[str, Any], sem: asyncio.Semaphore, retries: int = 4) -> Optional[dict[str, Any]]:
    for attempt in range(retries):
        async with sem:
            try:
                resp = await client.get(url, params=params)
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code in (429, 500, 502, 503, 504):
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                log.warning("HTTP %d for %s %s", resp.status_code, url, params)
                return None
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                if attempt == retries - 1:
                    log.warning("Request failed (%s) for %s %s", type(exc).__name__, url, params)
                    return None
                await asyncio.sleep(0.5 * (2**attempt))
    return None


async def _season_days(client: httpx.AsyncClient, season: int, sem: asyncio.Semaphore) -> list[str]:
    """Fetch ESPN's official calendar of game days for one NBA season."""
    win = SEASON_WINDOWS.get(season)
    if not win:
        raise ValueError(f"Unsupported season {season}; known: {sorted(SEASON_WINDOWS)}")
    today = date.today()
    start, end = win[0], min(win[1], today)
    if start > today:
        return []
    # Probe a mid-season date (or today if in progress) to retrieve the season's full calendar list.
    probe = min(date(season - 1, 12, 15), today)
    if probe < start:
        probe = start
    data = await _get_json(client, ESPN_SCOREBOARD, {"dates": probe.strftime("%Y%m%d")}, sem)
    cal = ((data or {}).get("leagues") or [{}])[0].get("calendar") or []
    days: list[str] = []
    for entry in cal:
        s = entry if isinstance(entry, str) else (entry.get("value") or entry.get("startDate") or "")
        if len(s) >= 10:
            d_str = s[:10].replace("-", "")
            if start.strftime("%Y%m%d") <= d_str <= end.strftime("%Y%m%d"):
                days.append(d_str)
    if days:
        return sorted(set(days))
    # Fallback: every day in the window
    cur = start
    while cur <= end:
        days.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return days


async def discover_games(client: httpx.AsyncClient, seasons: list[int], sem: asyncio.Semaphore) -> list[dict[str, Any]]:
    """Discover all finished regular-season and playoff NBA games across the requested seasons."""
    day_lists = await asyncio.gather(*(_season_days(client, s, sem) for s in seasons))
    req_pairs: list[tuple[int, str]] = []
    seen_days: set[str] = set()
    for season, days in zip(seasons, day_lists):
        for d in days:
            if d not in seen_days:
                seen_days.add(d)
                req_pairs.append((season, d))

    log.info("Fetching %d game-day scoreboards across seasons %s...", len(req_pairs), seasons)
    pages = await asyncio.gather(
        *(_get_json(client, ESPN_SCOREBOARD, {"dates": d}, sem) for _, d in req_pairs)
    )
    by_id: dict[str, dict[str, Any]] = {}
    for (season, _), data in zip(req_pairs, pages):
        if not data:
            continue
        for ev in data.get("events") or []:
            st = (ev.get("season") or {}).get("type")
            if st not in (2, 3):  # 2 = regular season, 3 = playoffs (skip preseason & All-Star)
                continue
            status_state = ((ev.get("status") or {}).get("type") or {}).get("state")
            if status_state != "post":
                continue
            comp = (ev.get("competitions") or [{}])[0]
            sides = {c.get("homeAway"): c for c in comp.get("competitors") or []}
            if "home" not in sides or "away" not in sides:
                continue
            home = _fix((sides["home"].get("team") or {}).get("abbreviation", ""))
            away = _fix((sides["away"].get("team") or {}).get("abbreviation", ""))
            # Skip non-NBA / All-Star exhibition teams
            if not home or not away or len(home) > 3 or len(away) > 3:
                continue
            espn_id = str(ev["id"])
            game_id = f"nba-{espn_id}"
            pregame_total, pregame_spread = _extract_odds(comp.get("odds") or [], home)
            home_q = _parse_quarters(sides["home"])
            away_q = _parse_quarters(sides["away"])
            by_id[game_id] = {
                "game_id": game_id,
                "espn_id": espn_id,
                "season": int((ev.get("season") or {}).get("year") or season),
                "season_type": int(st),
                "game_date": (ev.get("date") or "")[:10].replace("-", ""),
                "start_time": ev.get("date") or "",
                "away": away,
                "home": home,
                "away_score": int(sides["away"].get("score") or 0),
                "home_score": int(sides["home"].get("score") or 0),
                "away_quarters": away_q,
                "home_quarters": home_q,
                "periods": max(len(home_q), len(away_q), int((ev.get("status") or {}).get("period") or 4)),
                "pregame_total": pregame_total,
                "pregame_spread": pregame_spread,
            }
    games = sorted(by_id.values(), key=lambda g: (g["game_date"], g["espn_id"]))
    return games


async def collect(seasons: list[int], db_path: Path = DEFAULT_DB, concurrency: int = 16, limit: Optional[int] = None) -> dict[str, int]:
    conn = _init_db(db_path)
    existing = {r[0] for r in conn.execute("SELECT game_id FROM games")}
    sem = asyncio.Semaphore(concurrency)
    t0 = time.monotonic()

    async with httpx.AsyncClient(timeout=15.0, limits=httpx.Limits(max_connections=concurrency + 4)) as client:
        discovered = await discover_games(client, seasons, sem)
        todo = [g for g in discovered if g["game_id"] not in existing]
        if limit is not None:
            todo = todo[:limit]
        log.info("Discovered %d finished NBA games across %s (%d already stored, %d to fetch)",
                 len(discovered), seasons, len(existing), len(todo))

        fetched = 0
        skipped = 0
        batch_size = 80
        for i in range(0, len(todo), batch_size):
            chunk = todo[i : i + batch_size]
            summaries = await asyncio.gather(
                *(_get_json(client, ESPN_SUMMARY, {"event": g["espn_id"]}, sem) for g in chunk)
            )
            # Identify games still missing pregame odds after scoreboard + summary pickcenter
            need_core: list[tuple[int, str]] = []
            prelim_odds: list[tuple[Optional[float], Optional[float]]] = []
            for idx, (g, summary) in enumerate(zip(chunk, summaries)):
                total, spread = g["pregame_total"], g["pregame_spread"]
                if summary and (total is None or spread is None):
                    p_tot, p_sp = _extract_odds(summary.get("pickcenter") or [], g["home"])
                    total = total if total is not None else p_tot
                    spread = spread if spread is not None else p_sp
                prelim_odds.append((total, spread))
                if summary and (total is None or spread is None):
                    need_core.append((idx, g["espn_id"]))
            if need_core:
                core_res = await asyncio.gather(
                    *(_get_json(client, ESPN_CORE_ODDS.format(eid=eid), {}, sem) for _, eid in need_core)
                )
                for (idx, _), cdata in zip(need_core, core_res):
                    if cdata:
                        c_tot, c_sp = _extract_odds(cdata.get("items") or [], chunk[idx]["home"])
                        t0_o, s0_o = prelim_odds[idx]
                        prelim_odds[idx] = (t0_o if t0_o is not None else c_tot, s0_o if s0_o is not None else c_sp)

            rows = []
            for g, summary, (total, spread) in zip(chunk, summaries, prelim_odds):
                if not summary:
                    skipped += 1
                    continue
                starters, plays = _compact_plays_and_starters(summary, g["home"], g["away"])
                if len(plays) < 100:  # incomplete/corrupt PBP
                    skipped += 1
                    continue
                rows.append((
                    g["game_id"], g["espn_id"], g["season"], g["season_type"], g["game_date"], g["start_time"],
                    g["away"], g["home"], g["away_score"], g["home_score"],
                    json.dumps(g["away_quarters"]), json.dumps(g["home_quarters"]),
                    g["periods"], total, spread, len(plays),
                    json.dumps(starters), zlib.compress(json.dumps(plays, separators=(",", ":")).encode("utf-8"), level=6),
                ))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO games VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                conn.commit()
                fetched += len(rows)
            elapsed = time.monotonic() - t0
            done = min(i + batch_size, len(todo))
            rate = done / max(elapsed, 0.1)
            print(f"[collect] {done}/{len(todo)} processed ({fetched} saved, {skipped} skipped) · {rate:.1f} games/s", flush=True)

    total_stored = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    with_odds = conn.execute("SELECT COUNT(*) FROM games WHERE pregame_total IS NOT NULL").fetchone()[0]
    conn.close()
    return {"discovered": len(discovered), "fetched": fetched, "skipped": skipped, "total_stored": total_stored, "with_odds": with_odds}


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch historical NBA games + play-by-play from ESPN")
    parser.add_argument("--seasons", type=int, nargs="+", default=[2023, 2024, 2025, 2026, 2027])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    stats = asyncio.run(collect(args.seasons, args.db, args.concurrency, args.limit))
    print("Done:", json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
