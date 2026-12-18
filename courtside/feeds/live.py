"""Real-world data: ESPN scores, Kalshi NBA totals ladders, FanDuel odds.

Each source refreshes on its own cadence and fails independently; a source
that is down leaves the last good data in place and reports itself unhealthy.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from ..config import Config
from ..db import DB
from ..domain import FanDuelOdds, Game, Rung, Team, now_iso
from ..kalshi.client import NBA_SPREAD_SERIES, KalshiClient, cents, quarter_series
from ..kalshi.ws import KalshiStream
from ..model.quarters import implied_margin
from ..model.totals import implied_total
from .espn_fastcast import EspnFastcastStream
from .nba_cdn import NbaCdnClient, game_progress
from .patterns import ESPN_SUMMARY, build_context, parse_espn

log = logging.getLogger(__name__)

ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds"
EASTERN = ZoneInfo("America/New_York")

# ESPN abbreviations that differ from the three-letter codes in Kalshi tickers.
ABBR_FIX = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}


def redact(text: str) -> str:
    """Keep API keys out of logs and the status line (httpx errors quote the full URL)."""
    return re.sub(r"(api[_-]?key=)[^&\s']+", r"\1REDACTED", text, flags=re.IGNORECASE)


def _status(ok: bool, detail: str) -> dict[str, Any]:
    return {"ok": ok, "detail": detail, "updated_at": now_iso()}


def _clock_seconds(display: str) -> float:
    try:
        if ":" in display:
            m, s = display.split(":")
            return int(m) * 60 + float(s)
        return float(display)
    except ValueError:
        return 0.0


# The board keeps showing last night's slate until this hour Eastern, so late West Coast
# games finish (and settle) on it before tonight's games take their place.
SLATE_ROLLOVER_HOUR = 6


def slate_day(now: Optional[datetime] = None) -> str:
    """The NBA day to show, as ESPN's YYYYMMDD. ESPN's own default rolls over late in the morning."""
    et = (now or datetime.now(EASTERN)).astimezone(EASTERN)
    return (et - timedelta(hours=SLATE_ROLLOVER_HOUR)).strftime("%Y%m%d")


def _nickname(name: str) -> str:
    return name.strip().split(" ")[-1].lower()


def _ticker_date(start_iso: str) -> str:
    """ESPN start time -> the 'YYMONDD' fragment Kalshi puts in event tickers."""
    try:
        dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(EASTERN)
    except ValueError:
        return ""
    return dt.strftime("%y%b%d").upper()


SHARP_BOOK_WEIGHTS: dict[str, float] = {
    "pinnacle": 2.0,
    "fanduel": 1.0,
    "draftkings": 1.0,
    "betmgm": 0.75,
}
SHARP_BOOKMAKERS_PARAM = ",".join(SHARP_BOOK_WEIGHTS.keys())


def _american_to_prob(price: int) -> float:
    """Convert American odds (e.g. -110, +105) to raw implied probability."""
    if price < 0:
        return (-price) / (-price + 100.0)
    return 100.0 / (price + 100.0)


def devig_total_line(point: float, over_price: Optional[int], under_price: Optional[int]) -> float:
    """Adjust a sportsbook total line for asymmetric juice (de-vigged fair mean).

    At -110/-110 the shift is 0.0. At -125/+105 (p_over ≈ 0.531), fair mean sits ~+0.5 pts higher.
    """
    if not over_price or not under_price:
        return point
    try:
        po = _american_to_prob(int(over_price))
        pu = _american_to_prob(int(under_price))
    except (ValueError, ZeroDivisionError):
        return point
    tot = po + pu
    if tot <= 0:
        return point
    fair_p_over = po / tot
    shift = max(-2.5, min(2.5, (fair_p_over - 0.5) * 16.0))
    return round(point + shift, 2)


class LiveFeed:
    def __init__(self, cfg: Config, kalshi: KalshiClient, db: Optional[DB] = None):
        self.cfg = cfg
        self.kalshi = kalshi
        self.db = db
        self.games: dict[str, Game] = {}
        self.locations: dict[str, tuple[str, str]] = {}  # game id -> (away city, home city)
        self.status = {
            "scores": _status(False, "Waiting for first ESPN update"),
            "kalshi": _status(False, "Waiting for first Kalshi update"),
            "fanduel": _status(
                False,
                "Waiting for first FanDuel update"
                if cfg.has_odds
                else "ODDS_API_KEY not set. Showing ESPN's pregame consensus line instead.",
            ),
        }
        self._http = httpx.AsyncClient(timeout=10.0)
        self._next = {"scores": 0.0, "nba_cdn": 0.0, "kalshi": 0.0, "fanduel": 0.0}
        self._espn_lines: dict[str, FanDuelOdds] = {}
        self._next_quarter: dict[tuple[int, str], float] = {}
        self._next_patterns: dict[str, float] = {}
        self._next_nba_pbp: dict[str, float] = {}
        self._nba_ids: dict[str, str] = {}  # espn game_id -> official NBA.com gameId
        self._nba_cdn = NbaCdnClient()
        self._kalshi_hist: dict[str, list[tuple[float, float, tuple[int, int, int]]]] = {}
        self._score_changed_at: dict[str, tuple[tuple[int, int, int], float]] = {}
        self._ticker_ask_hist: dict[str, list[tuple[float, Optional[int], Optional[int], tuple[int, int, int]]]] = {}
        self._ticker_bid_hist: dict[str, list[tuple[float, Optional[int], Optional[int], tuple[int, int, int]]]] = {}
        self._ticker_index: dict[str, tuple[Game, Rung]] = {}
        self._espn_team_abbr: dict[str, dict[str, str]] = {}
        self._fastcast_play_ids: dict[str, set[str]] = {}
        self._kalshi_ws = KalshiStream(kalshi, self._on_kalshi_tick)
        self._fastcast_ws = EspnFastcastStream(self._on_fastcast_play)
        self._slate: Optional[str] = None  # the day the board is showing
        self._odds_markets = "totals,spreads,h2h"

    async def aclose(self) -> None:
        await self._kalshi_ws.stop()
        await self._fastcast_ws.stop()
        await self._http.aclose()

    async def refresh(self) -> list[Game]:
        now = time.monotonic()
        any_live = any(g.state == "live" for g in self.games.values())
        late = any(
            g.state == "live" and (g.period >= 4 or (g.period == 3 and g.clock_seconds <= 180))
            for g in self.games.values()
        )

        if now >= self._next["scores"]:
            self._next["scores"] = now + (2.0 if any_live else 20.0)
            await self._guard("scores", self._refresh_scores)
        if now >= self._next["nba_cdn"] and self.games:
            self._next["nba_cdn"] = now + (1.5 if any_live else 20.0)
            await self._refresh_nba_cdn(now)
        if now >= self._next["kalshi"]:
            self._next["kalshi"] = now + (3.5 if any_live else 30.0)
            await self._guard("kalshi", self._refresh_ladders)
        await self._refresh_quarter_markets(now, any_live)
        await self._refresh_patterns(now)
        self._sync_streams()
        if self.cfg.has_odds and now >= self._next["fanduel"]:
            # The Odds API bills 1 credit per <=10 bookmakers per market, so 4-book sharp consensus
            # (pinnacle, fanduel, draftkings, betmgm) costs the same 1 credit as FanDuel alone!
            low_credits = getattr(self, "_odds_remaining", 999) < 150
            live_wait = 90 if low_credits else (20 if late else 45)
            self._next["fanduel"] = now + (live_wait if any_live else 3600)
            self._odds_markets = "totals" if any_live else "totals,spreads,h2h"
            await self._guard("fanduel", self._refresh_fanduel)

        order = {"live": 0, "pre": 1, "final": 2}
        return sorted(self.games.values(), key=lambda g: (order[g.state], g.start_time))

    async def _guard(self, name: str, fn) -> None:
        try:
            detail = await fn()
            self.status[name] = _status(True, detail)
        except Exception as exc:  # a feed outage must never take the loop down
            text = redact(str(exc))
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401 and name == "fanduel":
                text = "The Odds API refused the key (401): it is invalid or out of credits. Showing ESPN's line instead."
            log.warning("%s feed failed: %s", name, text)
            self.status[name] = _status(False, f"{type(exc).__name__}: {text}"[:200])

    # -- ESPN ---------------------------------------------------------------
    async def _refresh_scores(self) -> str:
        day = slate_day()
        if self._slate and day != self._slate and any(g.state == "live" for g in self.games.values()):
            day = self._slate  # never switch days with a game still being played
        self._slate = day
        resp = await self._http.get(ESPN_SCOREBOARD, params={"dates": day})
        resp.raise_for_status()
        events = resp.json().get("events") or []
        seen: set[str] = set()
        for ev in events:
            comp = (ev.get("competitions") or [{}])[0]
            sides = {c.get("homeAway"): c for c in comp.get("competitors") or []}
            if "home" not in sides or "away" not in sides:
                continue
            gid = f"nba-{ev['id']}"
            seen.add(gid)
            game = self.games.get(gid)
            if game is None:
                game = Game(
                    id=gid,
                    home=self._team(sides["home"]),
                    away=self._team(sides["away"]),
                    start_time=ev.get("date", now_iso()),
                )
                self._hydrate_saved_line(game)
                self.games[gid] = game
                self.locations[gid] = (
                    sides["away"]["team"].get("location", ""),
                    sides["home"]["team"].get("location", ""),
                )
            away_tid = str((sides["away"].get("team") or {}).get("id") or "")
            home_tid = str((sides["home"].get("team") or {}).get("id") or "")
            if away_tid or home_tid:
                self._espn_team_abbr[gid] = {
                    away_tid: game.away.abbr,
                    home_tid: game.home.abbr,
                }
            new_home = int(sides["home"].get("score") or 0)
            new_away = int(sides["away"].get("score") or 0)
            status = ev.get("status") or {}
            raw_state = (status.get("type") or {}).get("state", "pre")
            new_state = {"pre": "pre", "in": "live", "post": "final"}.get(raw_state, "pre")
            new_period = int(status.get("period") or 0)
            new_clock_sec = float(status.get("clock") or 0.0)
            new_clock = status.get("displayClock") or "0:00"
            if new_clock_sec == 0 and ":" in new_clock:
                new_clock_sec = _clock_seconds(new_clock)

            # Monotonic freshness check: never let a lagging ESPN tick rewind a fresher NBA CDN score/clock.
            cur_prog = game_progress(game.state, game.period, game.clock_seconds, game.total)
            espn_prog = game_progress(new_state, new_period, new_clock_sec, new_home + new_away)
            if espn_prog >= cur_prog:
                game.home.score = new_home
                game.away.score = new_away
                for team, side in ((game.home, sides["home"]), (game.away, sides["away"])):
                    team.quarters = self._quarters(side, team.score, new_period)
                game.state = new_state
                game.period = new_period
                game.clock_seconds = new_clock_sec
                game.clock = new_clock
                if game.context is None:
                    game.context = {}
                game.context["score_source"] = "espn"
                self._note_score_state(game)

            odds = (comp.get("odds") or [None])[0]
            if odds and odds.get("overUnder"):
                ou = float(odds["overUnder"])
                sp = float(odds["spread"]) if odds.get("spread") is not None else None
                if game.pregame_total is None or new_state == "pre":
                    game.pregame_total = ou
                    self._save_pregame_line(gid, ou, sp, "espn_sb")
                self._espn_lines[gid] = FanDuelOdds(
                    total_line=ou,
                    spread=sp,
                    live=False,
                    source="espn",
                )
            if game.fanduel is None or game.fanduel.source == "espn":
                game.fanduel = self._espn_lines.get(gid)
        for gid in list(self.games):
            if gid not in seen:
                del self.games[gid]
        live = sum(1 for g in self.games.values() if g.state == "live")
        extras = []
        if self._fastcast_ws.healthy:
            extras.append("Fastcast WS")
        if self._nba_cdn.healthy:
            extras.append("NBA CDN")
        suffix = (" + " + " + ".join(extras)) if extras else ""
        return f"{len(self.games)} games today, {live} live (ESPN{suffix})"

    # -- Real-time WebSocket streams (ESPN Fastcast + Kalshi V2 ticker) -------
    def _sync_streams(self) -> None:
        """Keep ESPN Fastcast and Kalshi WS subscribed to all currently live games & active tickers."""
        live_games = [g for g in self.games.values() if g.state == "live" and not g.simulated]
        self._fastcast_ws.sync_games({g.id for g in live_games})

        idx: dict[str, tuple[Game, Rung]] = {}
        for g in live_games:
            for r in g.ladder:
                idx[r.ticker] = (g, r)
            for r in g.spreads:
                idx[r.ticker] = (g, r)
            # Subscribe to current live quarter (and next quarter if <=2m left) for both totals & spreads
            hot_qs = []
            if 1 <= g.period <= 4:
                hot_qs.append(f"q{g.period}")
                if g.clock_seconds <= 120 and g.period < 4:
                    hot_qs.append(f"q{g.period + 1}")
            for seg in hot_qs:
                for kind in ("total", "spread"):
                    for r in (g.quarter_markets.get(seg) or {}).get(kind) or []:
                        idx[r.ticker] = (g, r)
        self._ticker_index = idx
        self._kalshi_ws.sync_tickers(set(idx.keys()))

    def _on_fastcast_play(self, espn_id: str, upd: dict[str, Any]) -> None:
        """Apply a ~150ms ESPN Fastcast WebSocket play/score update monotonically."""
        gid = f"nba-{espn_id}"
        game = self.games.get(gid)
        if game is None or game.state == "final":
            return
        new_period = int(upd["period"])
        new_clock_sec = float(upd["clock_seconds"])
        new_away = int(upd["away_score"])
        new_home = int(upd["home_score"])
        cur_prog = game_progress(game.state, game.period, game.clock_seconds, game.total)
        fc_prog = game_progress("live", new_period, new_clock_sec, new_away + new_home)
        if fc_prog >= cur_prog:
            game.state = "live"
            game.away.score = new_away
            game.home.score = new_home
            game.period = new_period
            game.clock = str(upd["clock"])
            game.clock_seconds = new_clock_sec
            for team in (game.away, game.home):
                if new_period >= 1 and len(team.quarters) >= new_period - 1:
                    done = team.quarters[: new_period - 1]
                    team.quarters = done + [max(team.score - sum(done), 0)]
            if game.context is None:
                game.context = {}
            game.context["score_source"] = "espn_fastcast"
            self._note_score_state(game)

        play_id = upd.get("play_id") or ""
        seen = self._fastcast_play_ids.setdefault(gid, set())
        if play_id and play_id in seen:
            return
        if play_id:
            seen.add(play_id)
        abbr = self._espn_team_abbr.get(gid, {}).get(upd.get("team_id") or "", "")
        play_entry = {
            "period": new_period,
            "clock": str(upd["clock"]),
            "team": abbr,
            "text": str(upd.get("text") or ""),
            "away": new_away,
            "home": new_home,
            "points": int(upd.get("points") or 0),
        }
        if not game.plays or (
            game.plays[-1].get("text") != play_entry["text"]
            or game.plays[-1].get("clock") != play_entry["clock"]
        ):
            game.plays.append(play_entry)
            if game.context is None:
                game.context = {}
            game.context["pbp_source"] = "espn_fastcast"

    def _on_kalshi_tick(
        self,
        ticker: str,
        yes_bid: Optional[int],
        yes_ask: Optional[int],
        no_bid: Optional[int],
        no_ask: Optional[int],
        volume: Optional[float],
    ) -> None:
        """Apply a ~50ms Kalshi V2 WebSocket ticker update in-place."""
        hit = self._ticker_index.get(ticker)
        if hit is None:
            return
        game, rung = hit
        if yes_bid is not None:
            rung.yes_bid = yes_bid
        if yes_ask is not None:
            rung.yes_ask = yes_ask
        if no_bid is not None:
            rung.no_bid = no_bid
        if no_ask is not None:
            rung.no_ask = no_ask
        if volume is not None and volume > 0:
            rung.volume = volume
        if game.state == "live":
            self._record_quote_velocity(game, [rung])
            if rung.segment == "game" and rung.kind == "total":
                self._check_kalshi_jump(game)
            elif rung.segment == "game" and rung.kind == "spread":
                self._check_spread_kalshi_jump(game, "game", game.spreads)
            elif rung.segment.startswith("q") and f"q{game.period}" == rung.segment:
                seg_rungs = (game.quarter_markets.get(rung.segment) or {}).get(rung.kind) or []
                if seg_rungs:
                    if rung.kind == "total":
                        self._check_quarter_kalshi_jump(game, rung.segment, seg_rungs)
                    else:
                        self._check_spread_kalshi_jump(game, rung.segment, seg_rungs)

    # -- Official NBA CDN dual-feed race (scores + play-by-play, ~2-4s latency) --
    async def _refresh_nba_cdn(self, now: float) -> None:
        rows = await self._nba_cdn.fetch_scoreboard(self._http)
        if rows:
            by_pair = {(g.away.abbr, g.home.abbr): g for g in self.games.values()}
            for r in rows:
                game = by_pair.get((r["away"], r["home"]))
                if game is None:
                    continue
                self._nba_ids[game.id] = r["nba_id"]
                cur_prog = game_progress(game.state, game.period, game.clock_seconds, game.total)
                cdn_prog = game_progress(r["state"], r["period"], r["clock_seconds"], r["away_score"] + r["home_score"])
                if cdn_prog > cur_prog:
                    game.away.score = r["away_score"]
                    game.home.score = r["home_score"]
                    if r["away_quarters"]:
                        game.away.quarters = r["away_quarters"]
                    if r["home_quarters"]:
                        game.home.quarters = r["home_quarters"]
                    game.state = r["state"]
                    game.period = r["period"]
                    game.clock_seconds = r["clock_seconds"]
                    game.clock = r["clock"]
                    if game.context is None:
                        game.context = {}
                    game.context["score_source"] = "nba_cdn"
                    game.context.pop("feed_stale_until", None)
                    game.context.pop("feed_stale_reason", None)

        # Also poll NBA CDN play-by-play every 2s for live games (ETag -> tiny 304 when unchanged)
        due_pbp = [
            (g, self._nba_ids[g.id])
            for g in self.games.values()
            if g.state == "live" and g.id in self._nba_ids and now >= self._next_nba_pbp.get(g.id, 0.0)
        ]
        for g, _ in due_pbp[:6]:
            self._next_nba_pbp[g.id] = now + 2.0
        if due_pbp:
            await asyncio.gather(*(self._load_nba_pbp(g, nid) for g, nid in due_pbp[:6]))

    async def _load_nba_pbp(self, game: Game, nba_id: str) -> None:
        plays = await self._nba_cdn.fetch_pbp(self._http, nba_id)
        if plays and len(plays) >= len(game.plays):
            game.plays = plays
            if game.context is None:
                game.context = {}
            game.context["pbp_source"] = "nba_cdn"

    # -- players, fouls and runs (ESPN game summary) ---------------------------
    async def _refresh_patterns(self, now: float) -> None:
        """Who is on the floor, fouls, runs. Fast for live games, slow before tip-off, once after."""
        due = [
            g for gid, g in self.games.items()
            if now >= self._next_patterns.get(gid, 0.0) and not (g.context or {}).get("final")
        ]
        due.sort(key=lambda g: g.state != "live")  # live games first
        for game in due[:8]:
            wait = (4.0 if game.period >= 3 else 6.0) if game.state == "live" else 600.0
            self._next_patterns[game.id] = now + wait
        if due:
            await asyncio.gather(*(self._load_patterns(g) for g in due[:8]))

    def _hydrate_saved_line(self, game: Game) -> None:
        if self.db is None:
            return
        try:
            row = self.db.one("SELECT pregame_total, pregame_spread FROM game_lines WHERE game_id=?", [game.id])
        except Exception:
            return
        if not row:
            return
        if row["pregame_total"] is not None and game.pregame_total is None:
            game.pregame_total = float(row["pregame_total"])
        if row["pregame_total"] is not None and game.id not in self._espn_lines:
            self._espn_lines[game.id] = FanDuelOdds(
                total_line=float(row["pregame_total"]),
                spread=float(row["pregame_spread"]) if row["pregame_spread"] is not None else None,
                live=False,
                source="espn",
            )

    def _save_pregame_line(self, game_id: str, total: float, spread: Optional[float], source: str) -> None:
        if self.db is None:
            return
        try:
            self.db.execute(
                "INSERT INTO game_lines(game_id, pregame_total, pregame_spread, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(game_id) DO UPDATE SET "
                "pregame_total=COALESCE(excluded.pregame_total, game_lines.pregame_total), "
                "pregame_spread=COALESCE(excluded.pregame_spread, game_lines.pregame_spread), "
                "source=excluded.source, updated_at=excluded.updated_at",
                [game_id, float(total), float(spread) if spread is not None else None, source, now_iso()],
            )
        except Exception:
            pass

    async def _load_patterns(self, game: Game) -> None:
        try:
            resp = await self._http.get(ESPN_SUMMARY, params={"event": game.id.removeprefix("nba-")}, timeout=6.0)
            resp.raise_for_status()
            payload = resp.json()
            # Always recover closing pregame total & spread from ESPN pickcenter (survives live tip-off & deploys!)
            pc = payload.get("pickcenter") or []
            if pc and isinstance(pc[0], dict) and pc[0].get("overUnder") is not None:
                try:
                    ou = float(pc[0]["overUnder"])
                    sp = float(pc[0]["spread"]) if pc[0].get("spread") is not None else None
                except (TypeError, ValueError):
                    ou, sp = None, None
                if ou is not None:
                    if game.pregame_total is None or game.state == "pre":
                        game.pregame_total = ou
                        self._save_pregame_line(game.id, ou, sp, "espn_pickcenter")
                    if game.id not in self._espn_lines or self._espn_lines[game.id].spread is None:
                        self._espn_lines[game.id] = FanDuelOdds(
                            total_line=ou,
                            spread=sp,
                            live=False,
                            source="espn",
                        )
                    if game.fanduel is None:
                        game.fanduel = self._espn_lines[game.id]
                    elif game.fanduel.spread is None and sp is not None:
                        game.fanduel.spread = sp

            snap = parse_espn(payload, ABBR_FIX)
            prev_ctx = game.context or {}
            ctx = build_context(game, snap)
            for k in ("score_source", "pbp_source", "score_changed_at", "ask_delta_30s", "bid_delta_30s", "feed_stale_until", "feed_stale_reason", "ml_model", "ml_drivers", "ml_burst_prob", "sharp_line", "sharp_books", "apollo_raw_mean"):
                if k in prev_ctx and k not in ctx:
                    ctx[k] = prev_ctx[k]
            game.context = ctx
            # Never overwrite a fresher NBA CDN play-by-play list with a shorter ESPN one.
            if len(snap.plays) >= len(game.plays):
                game.plays = snap.plays
                game.context["pbp_source"] = "espn"
            if game.state == "final":
                game.context["final"] = True
        except Exception as exc:  # patterns are a nice-to-have; keep the last good ones
            log.info("patterns for %s unavailable: %s", game.label, exc)

    @staticmethod
    def _quarters(side: dict[str, Any], score: int, period: int) -> list[int]:
        """Points by period from ESPN's linescore.

        Finished periods come from the linescore. The period in progress is
        taken as score minus the finished periods, because the score is the
        number ESPN updates first.
        """
        line = []
        for entry in side.get("linescores") or []:
            try:
                line.append(int(float(entry.get("value") or 0)))
            except (TypeError, ValueError):
                line.append(0)
        if period >= 1 and len(line) >= period - 1:
            done = line[: period - 1]
            return done + [max(score - sum(done), 0)]
        return line

    @staticmethod
    def _team(side: dict[str, Any]) -> Team:
        team = side.get("team") or {}
        abbr = team.get("abbreviation", "?")
        return Team(
            abbr=ABBR_FIX.get(abbr, abbr),
            name=team.get("displayName", abbr),
            color=(team.get("color") or "8b9cff").lstrip("#"),
        )

    # -- Kalshi ---------------------------------------------------------------
    async def _refresh_ladders(self) -> str:
        events = await self.kalshi.nba_total_events()
        matched = 0
        for game in self.games.values():
            event = self._match_event(game, events)
            if event is None:
                continue
            matched += 1
            game.event_ticker = event.get("event_ticker")
            rungs = []
            for m in event.get("markets") or []:
                strike = m.get("floor_strike")
                if strike is None:
                    continue
                rungs.append(
                    Rung(
                        ticker=m["ticker"],
                        strike=float(strike),
                        yes_bid=cents(m.get("yes_bid_dollars")),
                        yes_ask=cents(m.get("yes_ask_dollars")),
                        no_bid=cents(m.get("no_bid_dollars")),
                        no_ask=cents(m.get("no_ask_dollars")),
                        volume=float(m.get("volume_fp") or 0),
                        result=m.get("result") or "",
                    )
                )
            if rungs:
                game.ladder = sorted(rungs, key=lambda r: r.strike)
                if game.pregame_total is None and game.state == "pre":
                    # No sportsbook line for this game: take the market's own.
                    game.pregame_total = implied_total(game.ladder)
                if game.state == "live":
                    self._note_score_state(game)
                    self._check_kalshi_jump(game)
                    self._record_quote_velocity(game, rungs)
        return f"{matched}/{len(self.games)} games matched to Kalshi total markets" + (
            f" + WS ({self._kalshi_ws.tick_count} ticks)" if self._kalshi_ws.healthy else ""
        )

    def _note_score_state(self, game: Game) -> None:
        """Track when (period, away, home) last changed and immediately clear stale flags on update."""
        if game.state != "live":
            return
        now_wall = time.time()
        sig = (game.period, game.away.score, game.home.score)
        prev = self._score_changed_at.get(game.id)
        if prev is None or prev[0] != sig:
            self._score_changed_at[game.id] = (sig, now_wall)
            if game.context is None:
                game.context = {}
            game.context["score_changed_at"] = now_wall
            game.context.pop("feed_stale_until", None)
            game.context.pop("feed_stale_reason", None)
        else:
            if game.context is None:
                game.context = {}
            game.context["score_changed_at"] = prev[1]

    def _mark_feed_stale(self, game: Game, now_wall: float, ttl_s: float, reason: str) -> None:
        if game.context is None:
            game.context = {}
        game.context["feed_stale_until"] = max(float(game.context.get("feed_stale_until") or 0.0), now_wall + ttl_s)
        game.context["feed_stale_reason"] = reason

    def _record_quote_velocity(self, game: Game, rungs: list[Rung]) -> None:
        """Track per-ticker 30s ask movement on an unchanged ESPN score to expose live-TV feed lag."""
        if game.state != "live" or not rungs:
            return
        now_wall = time.time()
        sig = (game.period, game.away.score, game.home.score)
        if game.context is None:
            game.context = {}
        deltas: dict[str, int] = dict(game.context.get("ask_delta_30s") or {})
        bid_deltas: dict[str, int] = dict(game.context.get("bid_delta_30s") or {})
        big_drop: Optional[tuple[str, int]] = None
        for r in rungs:
            hist = self._ticker_ask_hist.get(r.ticker) or []
            # Reset window when score actually updates so post-score moves aren't treated as lag.
            hist = [h for h in hist if h[3] == sig and now_wall - h[0] <= 35.0]
            # Rapid 10s sub-window separates real live-court scoring spikes from normal 30s clock bleed.
            fast_hist = [h for h in hist if now_wall - h[0] <= 10.0]
            liquid_tight = (
                r.volume >= 200
                and r.yes_bid is not None
                and r.yes_ask is not None
                and (r.yes_ask - r.yes_bid) <= 6
            )
            if hist:
                first_y, first_n = hist[0][1], hist[0][2]
                if r.yes_ask is not None and first_y is not None:
                    deltas[f"{r.ticker}:over"] = r.yes_ask - first_y
                if r.no_ask is not None and first_n is not None:
                    deltas[f"{r.ticker}:under"] = r.no_ask - first_n
            if fast_hist and liquid_tight:
                fy, fn = fast_hist[0][1], fast_hist[0][2]
                if r.yes_ask is not None and fy is not None:
                    dy = r.yes_ask - fy
                    if dy <= -7 and (big_drop is None or dy < big_drop[1]):
                        big_drop = (r.position_label("over"), dy)
                if r.no_ask is not None and fn is not None:
                    dn = r.no_ask - fn
                    if dn <= -7 and (big_drop is None or dn < big_drop[1]):
                        big_drop = (r.position_label("under"), dn)
            hist.append((now_wall, r.yes_ask, r.no_ask, sig))
            self._ticker_ask_hist[r.ticker] = hist

            bhist = self._ticker_bid_hist.get(r.ticker) or []
            bhist = [h for h in bhist if h[3] == sig and now_wall - h[0] <= 10.0]
            if bhist:
                b_first_y, b_first_n = bhist[0][1], bhist[0][2]
                if r.yes_bid is not None and b_first_y is not None:
                    bid_deltas[f"{r.ticker}:over"] = r.yes_bid - b_first_y
                if r.no_bid is not None and b_first_n is not None:
                    bid_deltas[f"{r.ticker}:under"] = r.no_bid - b_first_n
            bhist.append((now_wall, r.yes_bid, r.no_bid, sig))
            self._ticker_bid_hist[r.ticker] = bhist
        game.context["ask_delta_30s"] = deltas
        game.context["bid_delta_30s"] = bid_deltas
        if big_drop is not None:
            lbl, drop = big_drop
            self._mark_feed_stale(
                game, now_wall, 8.0,
                f"Kalshi {lbl} ask dropped {drop}c in <=10s while score is catching up",
            )

    def _check_kalshi_jump(self, game: Game) -> None:
        """Detect sudden Kalshi implied-total jumps (>=2 pts in <=20s) while score hasn't moved yet."""
        imp = implied_total(game.ladder)
        if imp is None:
            return
        now_wall = time.time()
        sig = (game.period, game.away.score, game.home.score)
        hist = self._kalshi_hist.setdefault(game.id, [])
        # If the score just updated, clear any prior stale-feed flag immediately
        if hist and hist[-1][2] != sig and game.context:
            game.context.pop("feed_stale_until", None)
            game.context.pop("feed_stale_reason", None)
        # Keep the last 12 seconds of Kalshi ticks (Fastcast WS delivers scores in ~1-3s)
        hist = [h for h in hist if now_wall - h[0] <= 12.0]
        for prev_t, prev_imp, prev_sig in hist:
            if prev_sig == sig and abs(imp - prev_imp) >= 2.0:
                self._mark_feed_stale(
                    game, now_wall, 8.0,
                    f"Kalshi total moved {imp - prev_imp:+.1f} pts while score is catching up",
                )
                break
        hist.append((now_wall, imp, sig))
        self._kalshi_hist[game.id] = hist

    # -- Kalshi full-game spreads, quarter totals and spreads ------------------
    async def _refresh_quarter_markets(self, now: float, any_live: bool) -> None:
        """Nine more series (full-game spread, four quarters x total/spread), paced to avoid Kalshi 429s.

        Hot series (full-game spread + currently live quarter) refresh every ~5s; cold/inactive
        quarters trickle in at most 1 per tick every 2-4 min so we never burst 9 requests at once.
        """
        if not self.games:
            return
        hot: set[int] = {0} if any_live else set()
        for g in self.games.values():
            if g.state == "live" and 1 <= g.period <= 4:
                hot.add(g.period)
                if g.clock_seconds <= 120 and g.period < 4:
                    hot.add(g.period + 1)

        initial_due: list[tuple[int, str]] = []
        hot_due: list[tuple[int, str]] = []
        cold_due: list[tuple[int, str]] = []
        for q, kind in [(0, "spread")] + [(q, k) for q in (1, 2, 3, 4) for k in ("total", "spread")]:
            if (q, kind) not in self._next_quarter:
                initial_due.append((q, kind))
            elif now >= self._next_quarter[(q, kind)]:
                # Keep full-game spread and active quarter totals hot; quarter spreads tick calmer.
                if q in hot and (q == 0 or kind == "total"):
                    hot_due.append((q, kind))
                else:
                    cold_due.append((q, kind))

        # Initial load fetches sequentially (250ms apart); ongoing ticks cap to 1 series per 2s tick to eliminate 429s.
        if initial_due:
            batch = initial_due
            gap_s = 0.25
        else:
            batch = hot_due[:1] if hot_due else cold_due[:1]
            gap_s = 0.35
        if not batch:
            return
        for idx, (q, kind) in enumerate(batch):
            if idx > 0:
                await asyncio.sleep(gap_s)
            is_hot = q in hot and (q == 0 or kind == "total")
            is_warm_qspread = q in hot and q > 0 and kind == "spread"
            # Stagger cold timers slightly so they never expire together in one burst.
            stagger = (q * 2 + (1 if kind == "spread" else 0)) * 9.0
            self._next_quarter[(q, kind)] = now + (
                8.0 if (is_hot and any_live)
                else 12.0 if (is_warm_qspread and any_live)
                else (180.0 + stagger) if any_live
                else (300.0 + stagger)
            )
            segment = "game" if q == 0 else f"q{q}"
            series = NBA_SPREAD_SERIES if q == 0 else quarter_series(q, kind)
            try:
                events = await self.kalshi.events(series)
            except Exception as exc:
                # Back off 30s on 429 so we recover cleanly instead of retrying immediately.
                if "429" in str(exc):
                    self._next_quarter[(q, kind)] = now + 30.0
                log.warning("Kalshi %s %s fetch failed: %s", segment, kind, exc)
                continue
            for game in self.games.values():
                event = self._match_event(game, events)
                if event is None:
                    continue
                rungs = [r for r in (self._quarter_rung(game, segment, kind, m) for m in event.get("markets") or []) if r]
                if rungs:
                    rungs.sort(key=lambda r: (r.team != game.away.abbr, r.strike))
                    if segment == "game":
                        game.spreads = rungs
                        if game.state == "live":
                            self._check_spread_kalshi_jump(game, "game", rungs)
                            self._record_quote_velocity(game, rungs)
                    else:
                        game.quarter_markets.setdefault(segment, {})[kind] = rungs
                        if game.state == "live" and game.period == q:
                            if kind == "total":
                                self._check_quarter_kalshi_jump(game, segment, rungs)
                            else:
                                self._check_spread_kalshi_jump(game, segment, rungs)
                            self._record_quote_velocity(game, rungs)

    def _check_spread_kalshi_jump(self, game: Game, segment: str, rungs: list[Rung]) -> None:
        """Detect sudden Kalshi implied-margin jumps (>=2 pts in <=20s) while score hasn't updated."""
        imp = implied_margin(rungs, game.home.abbr)
        if imp is None:
            return
        now_wall = time.time()
        sig = (game.period, game.away.score, game.home.score)
        key = f"{game.id}:{segment}:spread"
        hist = self._kalshi_hist.setdefault(key, [])
        if hist and hist[-1][2] != sig and game.context:
            game.context.pop("feed_stale_until", None)
            game.context.pop("feed_stale_reason", None)
        hist = [h for h in hist if now_wall - h[0] <= 12.0]
        for prev_t, prev_imp, prev_sig in hist:
            if prev_sig == sig and abs(imp - prev_imp) >= 2.5:
                self._mark_feed_stale(
                    game, now_wall, 8.0,
                    f"{segment.upper()} Kalshi spread moved {imp - prev_imp:+.1f} pts while score is catching up",
                )
                break
        hist.append((now_wall, imp, sig))
        self._kalshi_hist[key] = hist

    def _check_quarter_kalshi_jump(self, game: Game, segment: str, rungs: list[Rung]) -> None:
        """Detect sudden active-quarter Kalshi total jumps (>=2.5 pts in <=12s) while score hasn't updated."""
        imp = implied_total(rungs)
        if imp is None:
            return
        now_wall = time.time()
        sig = (game.period, game.away.score, game.home.score)
        key = f"{game.id}:{segment}"
        hist = self._kalshi_hist.setdefault(key, [])
        if hist and hist[-1][2] != sig and game.context:
            game.context.pop("feed_stale_until", None)
            game.context.pop("feed_stale_reason", None)
        hist = [h for h in hist if now_wall - h[0] <= 12.0]
        for prev_t, prev_imp, prev_sig in hist:
            if prev_sig == sig and abs(imp - prev_imp) >= 2.5:
                self._mark_feed_stale(
                    game, now_wall, 8.0,
                    f"{segment.upper()} Kalshi line moved {imp - prev_imp:+.1f} pts while score is catching up",
                )
                break
        hist.append((now_wall, imp, sig))
        self._kalshi_hist[key] = hist

    def _quarter_rung(self, game: Game, segment: str, kind: str, m: dict[str, Any]) -> Optional[Rung]:
        strike = m.get("floor_strike")
        if strike is None:
            return None
        rung = Rung(
            ticker=m["ticker"],
            strike=float(strike),
            yes_bid=cents(m.get("yes_bid_dollars")),
            yes_ask=cents(m.get("yes_ask_dollars")),
            no_bid=cents(m.get("no_bid_dollars")),
            no_ask=cents(m.get("no_ask_dollars")),
            volume=float(m.get("volume_fp") or 0),
            result=m.get("result") or "",
            segment=segment,
            kind=kind,
        )
        if kind == "spread":
            # The ticker ends in the backed team's code and the line, e.g. "-IND11".
            code = re.match(r"([A-Z]+)\d+$", m["ticker"].rsplit("-", 1)[-1])
            team = code.group(1) if code else ""
            if team not in (game.home.abbr, game.away.abbr):
                away_city, home_city = self.locations.get(game.id, ("", ""))
                text = (m.get("yes_sub_title") or m.get("title") or "").lower()
                if home_city and home_city.lower() in text:
                    team = game.home.abbr
                elif away_city and away_city.lower() in text:
                    team = game.away.abbr
                else:
                    return None  # cannot tell which side this backs: do not guess
            rung.team = team
            rung.other_team = game.away.abbr if team == game.home.abbr else game.home.abbr
        return rung

    def _match_event(self, game: Game, events: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        date = _ticker_date(game.start_time)
        away_city, home_city = self.locations.get(game.id, ("", ""))
        for ev in events:
            ticker = (ev.get("event_ticker") or "").upper()
            tail = ticker.rsplit("-", 1)[-1]
            if date and date not in tail:
                continue
            teams = tail.replace(date, "")
            if teams == game.away.abbr + game.home.abbr:
                return ev
            title = (ev.get("title") or "").lower()
            if away_city and home_city and away_city.lower() in title and home_city.lower() in title:
                return ev
        return None

    # -- Sharp Book Consensus (The Odds API: Pinnacle + FanDuel + DraftKings + BetMGM) ---
    async def _refresh_fanduel(self) -> str:
        resp = await self._http.get(
            ODDS_URL,
            params={
                "apiKey": self.cfg.odds_api_key,
                "bookmakers": SHARP_BOOKMAKERS_PARAM,
                "markets": self._odds_markets,
                "oddsFormat": "american",
            },
        )
        resp.raise_for_status()
        remaining = resp.headers.get("x-requests-remaining", "?")
        try:
            self._odds_remaining = int(remaining)
        except (TypeError, ValueError):
            pass
        by_teams = {
            (_nickname(g.away.name), _nickname(g.home.name)): g for g in self.games.values()
        }
        updated = 0
        now_mono = time.monotonic()
        for ev in resp.json():
            game = by_teams.get(
                (_nickname(ev.get("away_team", "")), _nickname(ev.get("home_team", "")))
            )
            if game is None:
                continue
            books = [b for b in (ev.get("bookmakers") or []) if b.get("key") in SHARP_BOOK_WEIGHTS]
            if not books:
                continue

            total_votes: list[tuple[float, float]] = []
            raw_totals: list[tuple[float, float]] = []
            spread_votes: list[tuple[float, float]] = []
            used_books: list[str] = []
            fd_over: Optional[int] = None
            fd_under: Optional[int] = None
            home_ml: Optional[int] = None
            away_ml: Optional[int] = None
            latest_ts = ""

            for b in books:
                bkey = b["key"]
                w = SHARP_BOOK_WEIGHTS[bkey]
                lu = b.get("last_update") or ""
                if lu > latest_ts:
                    latest_ts = lu
                got_tot = False
                for market in b.get("markets") or []:
                    outcomes = {o.get("name"): o for o in market.get("outcomes") or []}
                    if market.get("key") == "totals" and "Over" in outcomes:
                        pt = float(outcomes["Over"]["point"])
                        op = int(outcomes["Over"]["price"]) if outcomes["Over"].get("price") is not None else None
                        up = int(outcomes["Under"]["price"]) if (outcomes.get("Under") or {}).get("price") is not None else None
                        fair_pt = devig_total_line(pt, op, up)
                        total_votes.append((w, fair_pt))
                        raw_totals.append((w, pt))
                        got_tot = True
                        if bkey == "fanduel" or fd_over is None:
                            fd_over, fd_under = op, up
                    elif market.get("key") == "spreads":
                        home = outcomes.get(ev.get("home_team"))
                        if home and home.get("point") is not None:
                            spread_votes.append((w, float(home["point"])))
                    elif market.get("key") == "h2h" and (bkey == "pinnacle" or home_ml is None):
                        home, away = outcomes.get(ev.get("home_team")), outcomes.get(ev.get("away_team"))
                        if home and home.get("price") is not None:
                            home_ml = int(home["price"])
                        if away and away.get("price") is not None:
                            away_ml = int(away["price"])
                if got_tot:
                    used_books.append(bkey)

            if not total_votes:
                continue
            w_sum = sum(w for w, _ in total_votes)
            fair_total = round(sum(w * v for w, v in total_votes) / w_sum, 2)
            raw_total = round(sum(w * v for w, v in raw_totals) / w_sum, 1)
            spread_val = (
                round(sum(w * v for w, v in spread_votes) / sum(w for w, _ in spread_votes), 1)
                if spread_votes else None
            )

            odds = FanDuelOdds(
                total_line=raw_total,
                fair_total=fair_total,
                over_price=fd_over,
                under_price=fd_under,
                spread=spread_val,
                home_ml=home_ml,
                away_ml=away_ml,
                live=game.state == "live",
                source="sharp" if len(used_books) >= 2 else (used_books[0] if used_books else "fanduel"),
                updated_at=latest_ts or now_iso(),
                books_count=len(used_books),
                sharp_books=used_books,
                fetched_mono=now_mono,
            )
            prev = game.fanduel if (game.fanduel and game.fanduel.source in ("fanduel", "sharp", "pinnacle", "draftkings", "betmgm")) else None
            if prev:
                if odds.spread is None:
                    odds.spread = prev.spread
                if odds.home_ml is None:
                    odds.home_ml, odds.away_ml = prev.home_ml, prev.away_ml
            game.fanduel = odds
            if game.state == "pre":
                game.pregame_total = raw_total
                self._save_pregame_line(game.id, raw_total, odds.spread, "sharp_pre")
            updated += 1
        return f"{updated} games with sharp consensus lines ({remaining} API credits left)"
