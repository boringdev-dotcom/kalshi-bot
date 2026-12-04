"""Official NBA CDN LiveData client (cdn.nba.com/static/json/liveData/).

Feeds directly from the NBA's official in-arena stats pipeline (~2-4s behind court,
significantly faster than ESPN's downstream consumer API). Uses HTTP ETag / If-None-Match
for near-zero-cost 304 polling and backs off cleanly if a datacenter IP is ever throttled,
so ESPN seamlessly acts as the reliable fallback.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional

import httpx

log = logging.getLogger(__name__)

NBA_SCOREBOARD_URL = "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json"
NBA_PBP_URL = "https://cdn.nba.com/static/json/liveData/playbyplay/playbyplay_{gid}.json"

NBA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "Accept": "application/json, text/plain, */*",
}

_CLOCK_RE = re.compile(r"PT(?:(\d+)M)?(\d+(?:\.\d+)?)S")
_STATE_RANK = {"pre": 0, "live": 1, "final": 2}
_NBA_STATUS = {1: "pre", 2: "live", 3: "final"}

# Normalize any NBA.com tricodes that might differ from Kalshi/Courtside codes.
NBA_ABBR_FIX = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}


def _fix(abbr: Optional[str]) -> Optional[str]:
    if not abbr:
        return None
    a = abbr.upper()
    return NBA_ABBR_FIX.get(a, a)


def parse_nba_clock(iso_clock: Optional[str]) -> tuple[float, str]:
    """Convert NBA.com ISO-8601 clock ('PT07M08.00S' or 'PT00M02.40S') to (seconds, display)."""
    if not iso_clock:
        return 0.0, "0:00"
    m = _CLOCK_RE.search(iso_clock)
    if not m:
        return 0.0, "0:00"
    mins = int(m.group(1) or 0)
    secs = float(m.group(2) or 0.0)
    total = round(mins * 60.0 + secs, 1)
    if mins == 0 and secs < 60.0 and total < 60.0 and total != int(total):
        return total, f"{secs:.1f}"
    whole = max(0, int(round(total)))
    return total, f"{whole // 60}:{whole % 60:02d}"


def game_progress(state: str, period: int, clock_seconds: float, total_score: int) -> tuple[int, int, float, int]:
    """Monotonic game-progress tuple: higher always means fresher live state.

    Used to race NBA CDN vs. ESPN so the slower feed can never rewind a newer score or clock.
    """
    rank = _STATE_RANK.get(state, 0)
    if rank == 2:
        # Final state always beats live/pre; break ties by period and total score.
        return (2, period, 0.0, total_score)
    return (rank, period, -round(float(clock_seconds), 1), total_score)


def parse_nba_scoreboard(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse `todaysScoreboard_00.json` into lightweight game state dicts."""
    out: list[dict[str, Any]] = []
    for g in (data.get("scoreboard") or {}).get("games") or []:
        gid = str(g.get("gameId") or "")
        away = g.get("awayTeam") or {}
        home = g.get("homeTeam") or {}
        away_abbr = _fix(away.get("teamTricode"))
        home_abbr = _fix(home.get("teamTricode"))
        if not gid or not away_abbr or not home_abbr:
            continue
        state = _NBA_STATUS.get(int(g.get("gameStatus") or 1), "pre")
        period = int(g.get("period") or 0)
        clock_sec, clock_disp = parse_nba_clock(g.get("gameClock"))
        away_score = int(away.get("score") or 0)
        home_score = int(home.get("score") or 0)

        def _quarters(side: dict[str, Any], score: int) -> list[int]:
            raw = [int(p.get("score") or 0) for p in (side.get("periods") or [])]
            if period >= 1 and len(raw) >= period:
                vals = raw[:period]
                # Ensure current quarter matches total score if linescore lags slightly
                if period >= 1 and sum(vals) != score and score >= sum(vals[:-1]):
                    vals[-1] = score - sum(vals[:-1])
                return vals
            return raw

        out.append({
            "nba_id": gid,
            "away": away_abbr,
            "home": home_abbr,
            "state": state,
            "period": period,
            "clock_seconds": clock_sec,
            "clock": clock_disp,
            "away_score": away_score,
            "home_score": home_score,
            "away_quarters": _quarters(away, away_score),
            "home_quarters": _quarters(home, home_score),
        })
    return out


def parse_nba_pbp(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert NBA CDN `playbyplay_{gid}.json` actions to Courtside's canonical play dict format.

    Matches `parse_espn` output keys (`period`, `clock`, `team`, `text`, `away`, `home`,
    `points`, `kind`, `shooting`, `pts_att`) so Apollo v2 features have zero skew.
    """
    actions = (data.get("game") or {}).get("actions") or []
    plays: list[dict[str, Any]] = []
    prev_h = 0
    prev_a = 0
    for a in actions:
        period = int(a.get("period") or 0)
        if period <= 0:
            continue
        _, clock_disp = parse_nba_clock(a.get("clock"))
        team = _fix(a.get("teamTricode"))
        atype = str(a.get("actionType") or "").lower()
        sub = str(a.get("subType") or "").lower()
        shot_res = str(a.get("shotResult") or "").lower()
        desc = " ".join(str(a.get("description") or "").split())

        h_raw = a.get("scoreHome")
        a_raw = a.get("scoreAway")
        h_score = int(h_raw) if h_raw not in (None, "") else prev_h
        a_score = int(a_raw) if a_raw not in (None, "") else prev_a
        delta_pts = max(0, (h_score - prev_h) + (a_score - prev_a))
        prev_h, prev_a = h_score, a_score

        is_fg = bool(a.get("isFieldGoal"))
        shooting = is_fg or atype in ("2pt", "3pt", "freethrow", "heave")
        pts_att: Optional[int] = None
        kind = atype
        if atype == "3pt" or atype == "heave":
            pts_att = 3
            kind = "3pt Jump Shot"
        elif atype == "2pt":
            pts_att = 2
            kind = f"2pt {sub}".strip() if sub else "2pt Shot"
        elif atype == "freethrow":
            pts_att = 1
            kind = "Free Throw"
        elif atype == "foul":
            kind = f"{sub.title()} Foul".strip() if sub else "Personal Foul"
        elif atype == "turnover":
            kind = "Turnover"
        elif atype == "rebound":
            kind = "Offensive Rebound" if "offensive" in sub else "Defensive Rebound"
        elif atype == "timeout":
            kind = "Timeout"
        elif atype == "substitution":
            kind = "Substitution"

        # Compute points scored cleanly from shot result (immune to score-correction jumps)
        if shot_res == "made" and pts_att is not None:
            pts = pts_att
        elif 1 <= delta_pts <= 3 and shooting and shot_res != "missed":
            pts = delta_pts
        else:
            pts = 0

        plays.append({
            "period": period,
            "clock": clock_disp,
            "team": team,
            "text": desc or kind,
            "away": a_score,
            "home": h_score,
            "points": pts,
            "kind": kind,
            "shooting": shooting,
            "pts_att": pts_att,
        })
    return plays


class NbaCdnClient:
    """ETag-aware NBA CDN live poller with exponential backoff on 403/429."""

    def __init__(self, backoff_s: float = 300.0, max_backoff_s: float = 1800.0) -> None:
        self._etags: dict[str, str] = {}
        self._backoff_s = backoff_s
        self._max_backoff_s = max_backoff_s
        self._cur_backoff_s = backoff_s
        self._backoff_until = 0.0
        self.healthy = False
        self.last_status = "Waiting for NBA CDN"

    @property
    def in_backoff(self) -> bool:
        return time.monotonic() < self._backoff_until

    async def _get_json(self, http: httpx.AsyncClient, url: str, timeout: float = 4.0) -> Optional[dict[str, Any]]:
        if self.in_backoff:
            return None
        headers = dict(NBA_HEADERS)
        etag = self._etags.get(url)
        if etag:
            headers["If-None-Match"] = etag
        try:
            resp = await http.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 304:
                self.healthy = True
                self._cur_backoff_s = self._backoff_s
                return None
            if resp.status_code in (403, 429):
                wait = self._cur_backoff_s
                self._backoff_until = time.monotonic() + wait
                self._cur_backoff_s = min(self._max_backoff_s, wait * 2.0)
                self.healthy = False
                self.last_status = f"NBA CDN HTTP {resp.status_code} (using ESPN fallback)"
                log.info("NBA CDN returned %s; backing off %ds and using ESPN", resp.status_code, int(wait))
                return None
            resp.raise_for_status()
            if resp.headers.get("etag"):
                self._etags[url] = resp.headers["etag"]
            self.healthy = True
            self._cur_backoff_s = self._backoff_s
            return resp.json()
        except Exception as exc:
            self.healthy = False
            self.last_status = f"NBA CDN error ({type(exc).__name__}); ESPN active"
            log.debug("NBA CDN fetch %s failed: %s", url, exc)
            return None

    async def fetch_scoreboard(self, http: httpx.AsyncClient) -> Optional[list[dict[str, Any]]]:
        data = await self._get_json(http, NBA_SCOREBOARD_URL, timeout=4.0)
        if data is None:
            return None
        games = parse_nba_scoreboard(data)
        self.last_status = f"NBA CDN live ({len(games)} games)"
        return games

    async def fetch_pbp(self, http: httpx.AsyncClient, nba_id: str) -> Optional[list[dict[str, Any]]]:
        data = await self._get_json(http, NBA_PBP_URL.format(gid=nba_id), timeout=4.5)
        if data is None:
            return None
        return parse_nba_pbp(data)
