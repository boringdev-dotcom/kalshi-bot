"""The trading engine: one loop that watches games, trades, and learns.

Each tick:
  1. refresh games (simulator or live feeds) and re-run the totals model
  2. settle positions on finished games and grade early exits
  3. check every open agent position for an exit signal
  4. scan fourth quarters for new entries
  5. push the new picture to the UI

Orders go through `_buy` / `_sell`, the only two places that touch money.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..config import Config
from ..db import DB
from ..domain import QUARTER_SECONDS, Game, Rung, now_iso
from ..events import Hub
from ..feeds.live import LiveFeed
from ..feeds.patterns import PATTERN_LABELS, pattern_keys, pattern_texts
from ..feeds.sim import SimFeed
from ..history import adjusted_history
from ..kalshi.client import DUST, LOCATION_STEPS, KalshiClient, KalshiError
from ..kalshi.sync import SYNC_EVERY_S, outside_sales
from ..ml.telemetry import TelemetryLogger, telemetry_path_for
from ..model.quarters import implied_margin, implied_quarter_total
from ..model.totals import implied_total, refresh_game
from .learner import Learner
from .memory import MemoryStore, situation_tags
from .observer import QuarterObserver
from .playbook import Q4_UNDER, Playbook
from .policy import (
    APOLLO_AUTO_MAX_ASK,
    APOLLO_AUTO_MAX_EDGE_CENTS,
    APOLLO_AUTO_MAX_SPREAD_CENTS,
    APOLLO_AUTO_MIN_ASK,
    APOLLO_AUTO_MIN_EDGE_CENTS,
    APOLLO_AUTO_Q_MAX_SPREAD_CENTS,
    EXIT_PROFILES,
    Candidate,
    ExitSignal,
    Skip,
    apollo_auto_stake,
    apollo_window_label,
    exit_signal,
    find_apollo_entries,
    find_entries,
    kalshi_fee,
    sell_floor,
    WATCH_CONFIRM_S,
    position_p_win,
    size_order,
    watch_signal,
)
from .watch import AUTOPILOT_OT_OVERRIDE, HEALTHY_WIN_FLOOR, LATE_WINNING_LOCK_S, BetWatcher, checked

log = logging.getLogger(__name__)

WATCHING = ("The agent is watching it: Claude keeps reading the game and sells if it judges the bet has turned "
            "against you. Without Claude it sells only if the win chance halves or the price does.")
NOT_WATCHING = "The agent will not sell it; it is recording the bet and how it ends."

LOCATION_WARN = timedelta(hours=24)  # say Kalshi's location check is about to run out this long before
LOCATION_EVERY_S = 300  # how often its date is read; more often once it has run out, to notice a renewal
LOCATION_EXPIRED_EVERY_S = 30
APOLLO_CONFIRM_S = 3.5  # edge + score must hold across 2 live ticks (~4s) to defeat ESPN feed lag
APOLLO_LIVE_BOOK_DROP_CENTS = 3  # abort live buy if Kalshi ask plunged >=3c below cached quote (adverse selection)
BRAIN_SCAN_COOLDOWN_S = 120.0    # minimum cadence between autonomous Brain scans of the same live game
BRAIN_STACKED_COOLDOWN_S = 180.0 # calmer scan cadence when already holding >=2 open positions on the same game
BRAIN_ROUTINE_SCAN_S = 240.0     # routine Brain re-scan interval during live play
BRAIN_SCORE_TRIGGER_PTS = 10     # score change that triggers a fresh Brain look after cooldown
TICKER_EXIT_COOLDOWN_S = 300.0   # cooldown before re-entering the exact same ticker after Watch sells it
MAX_GAME_BUDGET_DOLLARS = 25.0   # combined per-game risk cap: realized losses + open exposure + new bet
MAX_ENTRY_QUOTE_DRIFT_CENTS = 1  # abort buy if live ask moved >1c from the quote the Brain analyzed
MIN_ENTRY_NET_EV_CENTS = 0.5     # deterministic post-fee net EV floor at final executable quote
WATCH_MIN_EXIT_BID_CENTS = 35    # never panic-sell an autonomous Watch exit below 35c

DEFAULT_SETTINGS: dict[str, Any] = {
    "trading_mode": "paper",
    "data_source": "sim",
    "agent_enabled": True,
    "max_stake_per_trade": 300.0,
    "max_open_positions": 3,
    "max_daily_loss": 150.0,
    "max_total_exposure": 900.0,
    "claude_review": True,
    "ml_watch_autosell": False,
    "sim_speed": 6.0,
}


class TradeError(Exception):
    """A trade the engine refused or could not fill. The message is user-facing."""


class Engine:
    def __init__(self, cfg: Config, db: DB, hub: Hub):
        self.cfg, self.db, self.hub = cfg, db, hub
        self.settings: dict[str, Any] = {**DEFAULT_SETTINGS, **db.get("settings", {})}
        self.playbook = Playbook(db)
        self.learner = Learner(db, env="sim" if self.settings["data_source"] == "sim" else "real")
        self.learner.rebuild_exit_grades(db.query(
            "SELECT exit_profile, pnl, counterfactual_pnl, cost, simulated FROM positions WHERE status='closed' "
            "AND opened_by='agent' AND counterfactual_pnl IS NOT NULL AND exit_reason NOT IN ('manual', 'sold_on_kalshi')"
        ))
        self.memory = MemoryStore(db)
        self.observer = QuarterObserver(db)
        self.telemetry = TelemetryLogger(telemetry_path_for(getattr(db, "path", ":memory:")))
        self._last_priors_sync = 0.0
        self._priors_syncing = False
        from ..ml.predictor import get_predictor
        get_predictor().load_runtime_priors(db)
        self.brain = None  # set by main once the Brain exists (it needs the engine)
        self.kalshi = KalshiClient(cfg.kalshi_api_key_id, cfg.private_key, cfg.trading_host)
        self.games: list[Game] = []
        self.by_id: dict[str, Game] = {}
        self.timelines: dict[str, list[dict[str, Any]]] = {}
        # game id -> quarter ('q1'..'q4') -> points over that quarter's 12 minutes
        self.quarter_timelines: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.feed: SimFeed | LiveFeed = self._make_feed()
        self.ticks = 0
        self.last_tick: Optional[str] = None
        self._last_real = time.monotonic()
        self._last_skip: dict[str, set[str]] = {}
        self._cooldown: set[str] = set()  # games the agent already exited; no re-entry
        self._bucket_cooldown: set[tuple[str, str]] = set()  # (game_id, segment) already exited by Apollo Autopilot
        self._confirm_entry: dict[tuple[str, str], tuple[str, int, float]] = {}  # (game_id, seg) -> (ticker, score_total, first_seen)
        self._archived: set[str] = set()  # finished games already saved to game_archive this run
        self._reviewing: set[str] = set()
        self._vetoed: dict[str, float] = {}
        self._brain_scan_state: dict[str, tuple[float, int, int]] = {}  # game_id -> (mono, period, total)
        self._ticker_cooldown: dict[str, float] = {}  # ticker -> monotonic deadline after early Watch exit
        self._game_exit_cooldown: dict[tuple[str, str], tuple[float, str]] = {}  # (game_id, kind) -> (deadline, label)
        self._hold_noted: dict[int, str] = {}
        self._value_noted: dict[int, str] = {}  # position id -> the exit warning last held through
        self._watch_seen: dict[int, float] = {}  # watched bet id -> when its trouble started (fixed rule)
        self._last_sync = 0.0  # last check of live positions against what Kalshi holds
        self.watcher = BetWatcher()  # Claude's looks at your watched bets
        self._marks: dict[int, int] = {}
        self._acted_at = 0.0
        self._live_balance: dict[str, float] = {"cash": 0.0, "portfolio_value": 0.0}
        self._live_balance_at = 0.0
        self._cash_flows_at = -1e9
        self._live_balance_ok = False
        self._location_at = -1e9
        self._location_known = False
        self._location_expires: Optional[datetime] = None
        self._last_state_sig = ""
        self._last_equity_at = 0.0
        self._last_kalshi_snap = -1e9
        self._limit_noted = ""
        self._void_orphans()

    # ------------------------------------------------------------------ setup
    def _make_feed(self) -> SimFeed | LiveFeed:
        self.games, self.by_id = [], {}
        if self.settings["data_source"] == "sim":
            return SimFeed(observer=self._record_timeline)
        return LiveFeed(self.cfg, self.kalshi, db=self.db)

    def _void_orphans(self) -> None:
        """Simulated games do not survive a restart or reset; void positions left on them."""
        for row in self.db.query("SELECT * FROM positions WHERE status='open' AND simulated=1"):
            if row["game_id"] not in self.by_id:
                self.db.update(
                    "positions",
                    row["id"],
                    {"status": "closed", "exit_price": row["entry_price"], "closed_at": now_iso(),
                     "pnl": -row["fees"], "exit_reason": "manual"},
                )

    @property
    def book(self) -> str:
        if self.settings["trading_mode"] == "live":
            return "live"
        return "sim" if self.settings["data_source"] == "sim" else "paper"

    @staticmethod
    def _book_clause(book: str) -> str:
        if book == "live":
            return "mode='live'"
        return f"mode='paper' AND simulated={1 if book == 'sim' else 0}"

    # ------------------------------------------------------------------- loop
    async def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.tick()
            except Exception:
                log.exception("engine tick failed")
            interval = 1.0 if self.settings["data_source"] == "sim" else 2.0
            await asyncio.sleep(max(0.05, interval - (time.monotonic() - started)))

    async def tick(self) -> None:
        now = time.monotonic()
        real_dt = min(now - self._last_real, 5.0)
        self._last_real = now
        if isinstance(self.feed, SimFeed):
            self.games = self.feed.step(real_dt * float(self.settings["sim_speed"]))
        else:
            self.games = await self.feed.refresh()
        self.by_id = {g.id: g for g in self.games}
        is_live_feed = not isinstance(self.feed, SimFeed)
        for game in self.games:
            if is_live_feed and game.state == "live":
                # Keep ML inference off the asyncio event loop so Render /health never times out.
                await asyncio.to_thread(refresh_game, game)
            else:
                refresh_game(game)
            self._record_timeline(game)

        self.observer.observe(self.games)  # quarter markets: watched, never traded by the agent
        await self._settle_finished()
        self._archive_finished()
        await self._watch_user_bets()  # your say-so per bet, so it runs even with the agent off
        if self.settings["trading_mode"] == "live" and time.monotonic() - self._last_sync > SYNC_EVERY_S:
            self._last_sync = time.monotonic()
            try:
                await self.sync_with_kalshi()
            except KalshiError as exc:
                log.warning("Kalshi position sync failed: %s", exc)
        if self.settings["agent_enabled"]:
            await self._manage_exits()
            await self._scan_entries()
        if self.book == "live" and now - self._live_balance_at > 15:
            await self._refresh_live_balance()
        if self.book == "live" and now - self._cash_flows_at > 300:
            await self._refresh_cash_flows()
        await self._refresh_location()

        self.ticks += 1
        self.last_tick = now_iso()
        await self.hub.publish("games", [g.to_dict() for g in self.games])
        await self.hub.publish("positions", self.positions_api())
        await self.hub.publish("account", self.account())
        self._publish_state_if_changed()
        if now - self._last_equity_at > 60:
            self._snapshot_equity()
        if now - self._last_kalshi_snap >= 30.0:
            self._log_kalshi_snapshots(now)
        self.telemetry.maybe_snapshot_board(self.games, self.brain, now_mono=now)
        self.telemetry.tick_post_exit_paths(self.by_id, now_mono=now)
        self.telemetry.grade_finished_segments(self.games)
        if is_live_feed and not self._priors_syncing and (self._last_priors_sync == 0.0 or now - self._last_priors_sync >= 21600.0):
            self._last_priors_sync = now
            self._priors_syncing = True
            asyncio.get_running_loop().create_task(self._refresh_live_priors())

    def _record_timeline(self, game: Game) -> None:
        if game.state == "pre":
            return
        if game.id not in self.by_id or (game.projection is None and game.state != "final"):
            # A practice game being played forward before it joins the slate: nothing else
            # refreshes its model, so do it here or the chart would draw a stale projection.
            refresh_game(game)
        self._record_quarters(game)
        points = self.timelines.setdefault(game.id, [])
        t = round(game.elapsed)
        if points and (t - points[-1]["t"] < 20) and game.state != "final":
            return
        if points and points[-1]["t"] == t:
            return
        proj = game.projection
        mean = proj.mean if proj else float(game.total)
        sd = proj.sd if proj else 0.0
        fd = game.fanduel
        points.append(
            {
                "t": t,
                "total": game.total,
                "projected": round(mean, 1),
                "lo": round(max(game.total, mean - sd), 1),
                "hi": round(mean + sd, 1),
                "line": fd.total_line if fd and (fd.live or game.state == "pre") else game.pregame_total,
            }
        )
        if len(self.timelines) > 40:
            for gid in [g for g in self.timelines if g not in self.by_id and g != game.id][:10]:
                self.timelines.pop(gid, None)
                self.quarter_timelines.pop(gid, None)

    def _record_quarters(self, game: Game) -> None:
        """Per-quarter chart points: the quarter's total and margin, the model's view, and Kalshi's line."""
        books = self.quarter_timelines.setdefault(game.id, {})
        for view in game.quarter_view:
            seg, status = view["segment"], view["status"]
            if status == "upcoming":
                continue
            points = books.setdefault(seg, [])
            if status == "final" and (not points or points[-1]["t"] == QUARTER_SECONDS):
                continue  # finished before we started watching, or already closed out
            t = QUARTER_SECONDS if status == "final" else round(QUARTER_SECONDS - view["seconds_remaining"])
            if points and t - points[-1]["t"] < 10 and status != "final":
                continue
            total = view["home_points"] + view["away_points"]
            margin = view["home_points"] - view["away_points"]
            proj = view["projection"]
            mean, sd = (proj["total_mean"], proj["total_sd"]) if proj else (float(total), 0.0)
            m_mean, m_sd = (proj["margin_mean"], proj["margin_sd"]) if proj else (float(margin), 0.0)
            markets = game.quarter_markets.get(seg, {})
            points.append(
                {
                    "t": t,
                    "total": total,
                    "projected": round(mean, 1),
                    "lo": round(max(total, mean - sd), 1),
                    "hi": round(mean + sd, 1),
                    "line": implied_quarter_total(markets.get("total", [])),
                    "margin": margin,
                    "m_projected": round(m_mean, 1),
                    "m_lo": round(m_mean - m_sd, 1),
                    "m_hi": round(m_mean + m_sd, 1),
                    "m_line": implied_margin(markets.get("spread", []), game.home.abbr),
                }
            )

    # ---------------------------------------------------------------- reading
    def open_rows(self, agent_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM positions WHERE status='open' AND training=0"
        if agent_only:
            sql += " AND opened_by='agent'"
        return self.db.query(sql + " ORDER BY id")

    def _mark(self, row: dict[str, Any]) -> tuple[int, Optional[Game], Optional[Rung]]:
        game = self.by_id.get(row["game_id"])
        rung = game.rung(row["ticker"]) if game else None
        value = game.settle_value(row["segment"], row["kind"], row["team"]) if game else None
        if value is not None:
            return (100 if self._won(row, value) else 0), game, rung
        bid = rung.bid(row["side"]) if rung else None
        if bid is not None:
            self._marks[row["id"]] = bid
        return self._marks.get(row["id"], row["entry_price"]), game, rung

    @staticmethod
    def _won(row: dict[str, Any], value: float) -> bool:
        """Did this position's side win, given the number its market settled on?

        Above the strike the YES side ("over") wins, below it the NO side ("under").
        """
        return (value < row["strike"]) == (row["side"] == "under")

    @staticmethod
    def _label(row: dict[str, Any]) -> str:
        return row.get("label") or f"{'Under' if row['side'] == 'under' else 'Over'} {row['strike']:g}"

    def positions_api(self) -> list[dict[str, Any]]:
        out = []
        for row in self.open_rows():
            mark, game, rung = self._mark(row)
            value = row["contracts"] * mark / 100.0
            out.append(
                {
                    "id": row["id"],
                    "game_id": row["game_id"],
                    "game_label": row["game_label"],
                    "ticker": row["ticker"],
                    "segment": row["segment"],
                    "kind": row["kind"],
                    "team": row["team"],
                    "label": self._label(row),
                    "strike": row["strike"],
                    "side": row["side"],
                    "contracts": row["contracts"],
                    "entry_price": row["entry_price"],
                    "mark_price": mark,
                    "cost": round(row["cost"], 2),
                    "value": round(value, 2),
                    "pnl": round(value - row["cost"], 2),
                    "max_profit": round(row["contracts"] - row["cost"], 2),
                    "p_win": round(position_p_win(row["side"], rung), 4) if rung else row["p_win_entry"],
                    "p_win_entry": row["p_win_entry"],
                    "opened_at": row["opened_at"],
                    "opened_by": row["opened_by"],
                    "mode": row["mode"],
                    "simulated": row["simulated"],
                    "strategy_id": row["strategy_id"],
                    "exit_profile": row["exit_profile"],
                    "watch": bool(row.get("watch")),
                    "watch_note": self.watcher.note(row["id"]) if row.get("watch") else None,
                    "watch_ml": self.watcher.ml_note(row["id"]) if row.get("watch") else None,
                    "risk": {"level": game.risk.level, "flags": game.risk.flags} if game else {"level": "low", "flags": []},
                }
            )
        return out

    @staticmethod
    def trade_api(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "game_id": row["game_id"],
            "game_label": row["game_label"],
            "ticker": row["ticker"],
            "segment": row["segment"],
            "kind": row["kind"],
            "team": row["team"],
            "label": Engine._label(row),
            "strike": row["strike"],
            "side": row["side"],
            "contracts": row["contracts"],
            "entry_price": row["entry_price"],
            "exit_price": row["exit_price"],
            "cost": round(row["cost"], 2),
            "pnl": round(row["pnl"] or 0.0, 2),
            "opened_at": row["opened_at"],
            "closed_at": row["closed_at"],
            "opened_by": row["opened_by"],
            "mode": row["mode"],
            "simulated": row["simulated"],
            "strategy_id": row["strategy_id"],
            "exit_reason": row["exit_reason"],
            "counterfactual_pnl": None if row["counterfactual_pnl"] is None else round(row["counterfactual_pnl"], 2),
            "exit_verdict": row["exit_verdict"],
            "final_total": row["final_total"],
        }

    def trades_api(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM positions WHERE status='closed' AND training=0 ORDER BY closed_at DESC, id DESC LIMIT ?",
            [limit],
        )
        return [self.trade_api(r) for r in rows]

    def account(self) -> dict[str, Any]:
        book = self.book
        clause = self._book_clause(book)
        closed = self.db.one(
            f"SELECT COALESCE(SUM(pnl),0) pnl, COALESCE(SUM(pnl>0),0) wins, COALESCE(SUM(pnl<=0),0) losses "
            f"FROM positions WHERE status='closed' AND training=0 AND {clause}"
        )
        today = self.db.one(
            f"SELECT COALESCE(SUM(pnl),0) pnl FROM positions WHERE status='closed' AND training=0 AND {clause} "
            "AND date(closed_at, 'localtime') = date('now', 'localtime')"
        )
        open_rows = [r for r in self.open_rows() if self._row_book(r) == book]
        exposure = sum(r["cost"] for r in open_rows)
        value = sum(r["contracts"] * self._mark(r)[0] / 100.0 for r in open_rows)
        if book == "live":
            cash = self._live_balance["cash"]
            # Kalshi's portfolio_value == 0.0 is a real zero once settled; never fall back to stale local `value`.
            pv = self._live_balance["portfolio_value"] if self._live_balance_ok else value
            equity = cash + pv
        else:
            cash = self.cfg.paper_starting_cash + closed["pnl"] - exposure
            equity = cash + value
        return {
            "cash": round(cash, 2),
            "equity": round(equity, 2),
            "exposure": round(exposure, 2),
            "pnl_today": round(today["pnl"] + (value - exposure), 2),
            "pnl_total": round(closed["pnl"], 2),
            "wins": int(closed["wins"]),
            "losses": int(closed["losses"]),
            "open_positions": len(open_rows),
        }

    @staticmethod
    def _row_book(row: dict[str, Any]) -> str:
        if row["mode"] == "live":
            return "live"
        return "sim" if row["simulated"] else "paper"

    def location(self) -> Optional[dict[str, Any]]:
        """Kalshi's location check, which live buys in every sport need: "ok", "soon" (runs out
        within a day) or "expired". None when it does not apply or has not been read yet."""
        if self.book != "live" or not self._location_known:
            return None
        ends, now = self._location_expires, datetime.now(timezone.utc)
        state = "expired" if ends is None or ends <= now else "soon" if ends - now <= LOCATION_WARN else "ok"
        return {"state": state, "expires_at": ends.isoformat(timespec="seconds") if ends else None}

    async def _refresh_location(self) -> None:
        if self.book != "live" or self.cfg.env != "prod":
            return
        here = self.location()
        every = LOCATION_EXPIRED_EVERY_S if here and here["state"] == "expired" else LOCATION_EVERY_S
        if time.monotonic() - self._location_at < every:
            return
        self._location_at = time.monotonic()
        try:
            self._location_expires = await self.kalshi.location_expires()
            self._location_known = True
        except Exception as exc:
            log.warning("Kalshi location check failed: %s", exc)

    def health(self) -> dict[str, Any]:
        return {
            "location": self.location(),
            "kalshi_keys": self.cfg.has_kalshi_keys,
            "kalshi_env": self.cfg.env,
            "anthropic": bool(self.brain and self.brain.available),
            "odds_api": self.cfg.has_odds,
            "feeds": self.feed.status,
        }

    def agent_status(self) -> dict[str, Any]:
        open_n = len(self.open_rows(agent_only=True))
        p = self.playbook.params(Q4_UNDER)
        autonomous_on = bool(
            self.settings["claude_review"]
            and self.brain
            and hasattr(self.brain, "decide_trade")
            and getattr(self.brain, "nba_watch_available", self.brain.available)
        )
        in_window = [
            g for g in self.games
            if (
                (g.state == "live" and autonomous_on)
                or (apollo_window_label(g) is not None)
                if (not g.simulated and g.ml_pred is not None)
                else (g.in_fourth and p["min_minutes_left"] <= g.minutes_left <= p["max_minutes_left"])
            )
        ]
        live = [g for g in self.games if g.state == "live"]
        acct = self.account()
        max_loss = abs(float(self.settings["max_daily_loss"]))
        loss_hit = float(acct.get("pnl_today") or 0.0) <= -max_loss
        if not self.settings["agent_enabled"]:
            state, focus = "paused", "Paused. Open positions are still watched if Watch is on."
        elif time.monotonic() - self._acted_at < 4:
            state, focus = "acting", "Placing an order"
        elif loss_hit:
            state = "watching" if open_n else "idle"
            focus = f"Daily loss limit reached (-${-acct['pnl_today']:,.2f} / -${max_loss:,.0f} cap) — no new buys today"
        elif open_n or in_window:
            state = "watching"
            parts = []
            if open_n:
                parts.append(f"managing {open_n} open position{'s' if open_n != 1 else ''}")
            if in_window:
                labels = [f"{g.label} (Q{g.period} {g.clock})" for g in in_window[:3]]
                prefix = "Autonomous Brain watching " if autonomous_on else "Apollo scanning "
                parts.append(prefix + ", ".join(labels))
            focus = " · ".join(parts)
            focus = focus[0].upper() + focus[1:]
        elif live:
            summary = ", ".join(f"{g.label} (Q{g.period} {g.clock})" for g in live[:3])
            state, focus = "idle", f"Waiting for next Apollo buy window · {summary}"
        else:
            state, focus = "idle", "No live games right now"
        return {"state": state, "last_tick": self.last_tick, "focus": focus, "ticks": self.ticks}

    def state(self) -> dict[str, Any]:
        return {"settings": self.settings, "health": self.health(), "agent": self.agent_status(), "account": self.account()}

    def _publish_state_if_changed(self) -> None:
        agent = self.agent_status()
        health = self.health()
        sig = repr((self.settings, agent["state"], agent["focus"], health["feeds"], health["location"]))
        if sig != self._last_state_sig or self.ticks % 5 == 0:
            self._last_state_sig = sig
            self.hub.emit("state", self.state())

    def _snapshot_equity(self) -> None:
        self._last_equity_at = time.monotonic()
        if self.book == "live" and not self._live_balance_ok:
            return  # Kalshi's balance not read yet: the account would look empty
        equity = self.account()["equity"]
        last = self.db.one("SELECT equity FROM equity WHERE book=? ORDER BY id DESC LIMIT 1", [self.book])
        if last is None or abs(last["equity"] - equity) >= 0.01:
            self.db.insert("equity", {"ts": now_iso(), "book": self.book, "equity": equity})

    async def _refresh_cash_flows(self) -> None:
        """Note deposits and withdrawals, so the account chart does not count them as gains."""
        self._cash_flows_at = time.monotonic()
        try:
            flows = await self.kalshi.cash_flows()
        except Exception as exc:
            log.warning("Kalshi deposits/withdrawals failed: %s", exc)
            return
        for f in flows:
            self.db.execute(
                "INSERT INTO cash_flows (id, book, ts, amount) VALUES (?, 'live', ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET ts=excluded.ts, amount=excluded.amount",
                [f["id"], f["ts"], f["amount"]],
            )

    def account_history(self, since: Optional[datetime] = None) -> dict[str, Any]:
        """The account chart from `since` (or the start), with deposits and withdrawals taken out."""
        book = self.book
        if since is None:
            rows = self.db.query("SELECT ts, equity FROM equity WHERE book=? ORDER BY id", [book])
        else:
            cut = since.astimezone(timezone.utc).isoformat(timespec="seconds")
            first = self.db.one("SELECT ts, equity FROM equity WHERE book=? AND ts<? ORDER BY id DESC LIMIT 1", [book, cut])
            rows = ([first] if first else []) + self.db.query(
                "SELECT ts, equity FROM equity WHERE book=? AND ts>=? ORDER BY id", [book, cut]
            )
        flows = self.db.query("SELECT ts, amount FROM cash_flows WHERE book=?", [book]) if rows else []
        now = {"ts": now_iso(), "equity": self.account()["equity"]}
        if book == "live" and not self._live_balance_ok and rows:
            now = {**rows[-1], "ts": now["ts"]}  # Kalshi's balance not read yet: don't draw a drop to zero
        out = adjusted_history(rows, flows, now, since)
        out["simulated"] = book == "sim"
        return out

    async def _refresh_live_balance(self) -> None:
        self._live_balance_at = time.monotonic()
        try:
            self._live_balance = await self.kalshi.balance()
            self._live_balance_ok = True
        except Exception as exc:
            log.warning("Kalshi balance failed: %s", exc)

    # --------------------------------------------------------------- settings
    async def update_settings(self, patch: dict[str, Any]) -> None:
        new = {**self.settings, **{k: v for k, v in patch.items() if k in DEFAULT_SETTINGS and v is not None}}
        going_live = new["trading_mode"] == "live" and self.settings["trading_mode"] != "live"
        if new["trading_mode"] == "live":
            if not self.cfg.has_kalshi_keys:
                raise TradeError("Live trading needs KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PEM in .env.")
            if new["data_source"] != "live":
                raise TradeError("Live trading only works on live data. Switch the data source to live first.")
        if going_live:
            try:
                self._live_balance = await self.kalshi.balance()
                self._live_balance_at = time.monotonic()
                self._live_balance_ok = True
            except Exception as exc:
                raise TradeError(f"Could not reach your Kalshi account, staying in paper mode. {exc}") from exc
            new["agent_enabled"] = False  # arming real money never also starts the agent
            self.hub.toast("warn", "Live trading armed", "The agent is paused. Press start when you want it trading real money.")
        source_changed = new["data_source"] != self.settings["data_source"]
        new["sim_speed"] = min(max(float(new["sim_speed"]), 1.0), 60.0)
        self.settings = new
        self.db.set("settings", new)
        self.learner.env = "sim" if new["data_source"] == "sim" else "real"
        if source_changed:
            await self.feed.aclose()
            self.timelines.clear()
            self.quarter_timelines.clear()
            self._cooldown.clear()
            self._bucket_cooldown.clear()
            self._ticker_cooldown.clear()
            self._game_exit_cooldown.clear()
            self._confirm_entry.clear()
            self._last_skip.clear()
            self.feed = self._make_feed()
            self._void_orphans()
        self.hub.emit("state", self.state())

    async def reset_sim(self) -> None:
        if isinstance(self.feed, SimFeed):
            self.timelines.clear()
            self.quarter_timelines.clear()
            self.games, self.by_id = [], {}
            self.feed.reset()
            self._cooldown.clear()
            self._bucket_cooldown.clear()
            self._ticker_cooldown.clear()
            self._game_exit_cooldown.clear()
            self._confirm_entry.clear()
            self._last_skip.clear()
            self._void_orphans()

    # --------------------------------------------------------------- decisions
    def decide(
        self,
        kind: str,
        headline: str,
        reasoning: str,
        *,
        game: Optional[Game] = None,
        ticker: Optional[str] = None,
        confidence: float = 0.5,
        data: Optional[dict[str, Any]] = None,
        source: str = "rules",
        memory_ids: Optional[list[int]] = None,
    ) -> dict[str, Any]:
        row = {
            "ts": now_iso(),
            "game_id": game.id if game else None,
            "game_label": game.label if game else None,
            "kind": kind,
            "ticker": ticker,
            "headline": headline,
            "reasoning": reasoning,
            "confidence": round(confidence, 3),
            "data": data or {},
            "source": source,
            "memory_ids": memory_ids or [],
        }
        row["id"] = self.db.insert("decisions", row)
        self.hub.emit("decision", row)
        return row

    def _skip(self, game: Game, skip: Skip, source: str = "rules") -> None:
        seen = self._last_skip.setdefault(game.id, set())
        if skip.code in seen:
            return  # say each kind of pass once per game, not every tick
        seen.add(skip.code)
        self.decide("skip", skip.headline, skip.reasoning, game=game, data=skip.data, source=source, confidence=0.6)

    # ----------------------------------------------------------------- orders
    async def _buy(self, rung: Rung, side: str, contracts: int, limit: int, mode: str) -> tuple[float, float, float]:
        """Returns (filled contracts, average fill price in cents, fees in dollars). Live orders
        work through every offer up to `limit`; fewer than asked can come back if Kalshi runs out."""
        if mode == "live":
            try:
                fill = await self.kalshi.fill_order(rung.ticker, side, "buy", contracts, limit)
            except KalshiError as exc:
                raise TradeError(str(exc)) from exc
            if fill["filled"] <= 0:
                raise TradeError(f"Nobody on Kalshi was selling at {limit}c or less, so nothing was bought.")
            price = round(fill["price"], 2)
            return fill["filled"], price, fill["fees"] or kalshi_fee(fill["filled"], price)
        ask = rung.ask(side)
        if ask is None:
            raise TradeError("No offer on that side right now.")
        if ask > limit:
            raise TradeError(f"The ask moved to {ask}c, above your {limit}c limit.")
        return contracts, ask, kalshi_fee(contracts, ask)

    def _log_kalshi_snapshots(self, now: float) -> None:
        """Record real live Kalshi + Sharp Consensus + Apollo v2 snapshots every 30s for real-market eval."""
        self._last_kalshi_snap = now
        ts = now_iso()
        for g in self.games:
            if g.simulated or g.state != "live" or not g.ladder:
                continue
            ctx = g.context or {}
            k_imp = implied_total(g.ladder)
            best_u = None
            for r in g.ladder:
                if r.no_ask is None or not (75 <= r.no_ask <= 92) or r.p_under is None:
                    continue
                edge = r.p_under - r.no_ask / 100.0
                if best_u is None or (edge, r.volume) > (best_u[0], best_u[1].volume):
                    best_u = (edge, r)
            try:
                self.db.insert("kalshi_snapshots", {
                    "ts": ts,
                    "game_id": g.id,
                    "game_label": g.label,
                    "period": g.period,
                    "clock": g.clock,
                    "score_total": g.total,
                    "margin": g.margin,
                    "pregame_total": g.pregame_total,
                    "sharp_line": ctx.get("sharp_line"),
                    "sharp_books": int(ctx.get("sharp_books") or 0),
                    "apollo_raw_mean": ctx.get("apollo_raw_mean"),
                    "proj_mean": round(g.projection.mean, 2) if g.projection else None,
                    "proj_sd": round(g.projection.sd, 2) if g.projection else None,
                    "p_ot": round(g.projection.p_ot, 4) if g.projection else None,
                    "burst_prob": ctx.get("ml_burst_prob"),
                    "kalshi_implied": k_imp,
                    "best_under_strike": best_u[1].strike if best_u else None,
                    "best_under_ask": best_u[1].no_ask if best_u else None,
                    "best_under_bid": best_u[1].no_bid if best_u else None,
                    "best_under_p": round(best_u[1].p_under, 4) if best_u else None,
                    "best_under_edge": round(best_u[0], 4) if best_u else None,
                    "best_under_vol": round(best_u[1].volume, 1) if best_u else None,
                })
            except Exception:
                pass

    async def _sell(
        self,
        row: dict[str, Any],
        rung: Optional[Rung],
        limit: Optional[int],
        *,
        urgent_exit: bool = False,
        min_floor: Optional[int] = None,
    ) -> tuple[float, float, float]:
        """Returns (contracts sold, average price in cents, fees). Live sales walk down the bids to
        `sell_floor`; on thin/collapsing Watch/risk exits (`urgent_exit=True`, no explicit limit) if
        bids evaporate mid-flight, steps down once to a wider protective floor (respecting `min_floor`)."""
        bid = rung.bid(row["side"]) if rung else None
        if bid is None:
            raise TradeError("No bid to sell into right now.")
        if min_floor is not None and bid < min_floor:
            raise TradeError(f"Live bid {bid}c is below the {min_floor}c Watch exit floor; holding.")
        if row["mode"] == "live":
            floor = limit if limit is not None else sell_floor(bid)
            if min_floor is not None:
                floor = max(floor, min_floor)
            try:
                fill = await self.kalshi.fill_order(row["ticker"], row["side"], "sell", row["contracts"], floor)
            except KalshiError as exc:
                raise TradeError(str(exc)) from exc
            filled = float(fill["filled"] or 0.0)
            avg_px = float(fill["price"] or 0.0)
            fees = float(fill["fees"] or 0.0)
            rem = float(row["contracts"]) - filled
            # Thin-book Watch rescue: only on automated risk/stop exits (or 0-fill), never double-fill manual partials.
            if limit is None and (urgent_exit or filled <= 0) and rem > DUST and bid >= 12:
                rescue_base = min_floor if min_floor is not None else 5
                rescue_floor = max(rescue_base, min(floor - 3, int(round(bid * 0.70))))
                if rescue_floor < floor:
                    try:
                        fill2 = await self.kalshi.fill_order(row["ticker"], row["side"], "sell", rem, rescue_floor)
                    except KalshiError:
                        fill2 = {"filled": 0.0, "price": 0.0, "fees": 0.0}
                    f2 = float(fill2.get("filled") or 0.0)
                    if f2 > 0:
                        p2 = float(fill2.get("price") or 0.0)
                        avg_px = (filled * avg_px + f2 * p2) / (filled + f2)
                        filled += f2
                        fees += float(fill2.get("fees") or 0.0)
                        floor = rescue_floor
            if filled <= 0:
                raise TradeError(f"Nobody on Kalshi was buying at {floor}c or more, so nothing sold. All {row['contracts']:g} contracts are still yours.")
            px = round(avg_px, 2)
            return filled, px, fees or kalshi_fee(filled, px)
        price = bid if limit is None else limit
        return row["contracts"], price, kalshi_fee(row["contracts"], price)

    async def open_position(
        self,
        game: Game,
        rung: Rung,
        side: str,
        contracts: int,
        limit: int,
        *,
        opened_by: str,
        strategy_id: Optional[str] = None,
        exit_profile: Optional[str] = None,
        arm: Optional[str] = None,
        context: Optional[dict[str, Any]] = None,
        memory_ids: Optional[list[int]] = None,
        watch: bool = False,
    ) -> dict[str, Any]:
        if contracts <= 0:
            raise TradeError("Order size is zero.")
        if game.state != "live" and game.state != "pre":
            raise TradeError("That game is over.")
        if game.settle_value(rung.segment, rung.kind, rung.team) is not None:
            raise TradeError("That market has already settled.")
        mode = self.settings["trading_mode"]
        if mode == "live" and game.simulated:
            raise TradeError("Cannot send live orders on simulated games.")
        if mode == "paper":
            ask = rung.ask(side) or limit
            needed = contracts * ask / 100.0 + kalshi_fee(contracts, ask)
            if needed > self.account()["cash"] + 1e-6:
                raise TradeError(f"Not enough paper cash: need ${needed:,.2f}.")
        filled, price, fees = await self._buy(rung, side, contracts, limit, mode)
        short = round(contracts - filled, 2)
        p_entry = round(position_p_win(side, rung), 4)
        watch_flag = bool(watch and filled >= 1.0)
        row_id = self.db.insert(
            "positions",
            {
                "game_id": game.id,
                "game_label": game.label,
                "ticker": rung.ticker,
                "strike": rung.strike,
                "side": side,
                "segment": rung.segment,
                "kind": rung.kind,
                "team": rung.team,
                "label": rung.position_label(side),
                "contracts": filled,
                "entry_price": price,
                "cost": round(filled * price / 100.0 + fees, 2),
                "fees": fees,
                "opened_at": now_iso(),
                "opened_by": opened_by,
                "mode": mode,
                "simulated": game.simulated,
                "strategy_id": strategy_id,
                "exit_profile": exit_profile,
                "arm_key": arm,
                "p_win_entry": p_entry,
                # What was happening on the floor, so the agent can learn which patterns matter.
                "context": {**(context or {}), "patterns": pattern_keys(game), "on_floor": pattern_texts(game, 4)},
                "memory_ids": memory_ids or [],
                "watch": watch_flag,
            },
        )
        now_mono = time.monotonic()
        self._acted_at = now_mono
        if strategy_id == "autonomous_brain" and watch_flag:
            where = f"Q{game.period}" if game.period <= 4 else "overtime"
            self.watcher.seed_opened(row_id, p_now=p_entry, signature=f"{where}, risk {game.risk.level}", now=now_mono)
        position = next(p for p in self.positions_api() if p["id"] == row_id)
        position["asked"] = contracts
        self.hub.emit("positions", self.positions_api())
        if short > DUST:
            self.hub.toast(
                "warn",
                f"Only {filled:g} of {contracts:g} bought: {game.label} {rung.position_label(side)}",
                f"Kalshi ran out of sellers at {limit}c or less. You hold {filled:g} at {price:.0f}c "
                f"(${position['cost']:,.2f}); the other {short:g} were not bought and nothing was spent on them.",
            )
        else:
            self.hub.toast(
                "success",
                f"Bought {game.label} {rung.position_label(side)}",
                f"{filled:g} contracts at {price:.0f}c · ${position['cost']:,.2f} to win ${position['max_profit']:,.2f}"
                + (" · LIVE" if mode == "live" else ""),
            )
        return position

    async def close_position(
        self,
        position_id: int,
        reason: str = "manual",
        limit: Optional[int] = None,
        *,
        min_floor: Optional[int] = None,
    ) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM positions WHERE id=? AND status='open'", [position_id])
        if row is None:
            raise TradeError("That position is not open.")
        game = self.by_id.get(row["game_id"])
        rung = game.rung(row["ticker"]) if game else None
        filled, price, fees = await self._sell(
            row, rung, limit, urgent_exit=reason in ("risk_exit", "stop_loss"), min_floor=min_floor
        )
        keep = round(row["contracts"] - filled, 2)
        if keep > DUST:
            row = self._split(row, filled)  # partly sold: the rest stays open (and watched, if it was)
        trade = self._finish(row, price, reason, exit_fees=fees, game=game)
        trade["left"] = keep if keep > DUST else 0
        if keep > DUST:
            self.hub.toast(
                "warn", f"Only {filled:g} of {filled + keep:g} sold: {row['game_label']} {self._label(row)}",
                f"Kalshi ran out of buyers. {keep:g} contracts are still yours and still open in Courtside.",
            )
        return trade

    def _split(self, row: dict[str, Any], take: float) -> dict[str, Any]:
        """Carve `take` contracts off an open position into a row of their own; returns that row."""
        share = take / row["contracts"]
        part = {k: v for k, v in row.items() if k != "id"}
        part.update(contracts=take, cost=round(row["cost"] * share, 2), fees=round(row["fees"] * share, 2))
        part["id"] = self.db.insert("positions", part)
        self.db.update("positions", row["id"], {
            "contracts": round(row["contracts"] - take, 2),
            "cost": round(row["cost"] - part["cost"], 2),
            "fees": round(row["fees"] - part["fees"], 2),
        })
        return part

    async def sync_with_kalshi(self) -> list[dict[str, Any]]:
        """Close live positions you sold outside Courtside (on Kalshi's own app or site), at the
        prices Kalshi filled them. See `kalshi.sync`."""
        rows = self.db.query("SELECT * FROM positions WHERE status='open' AND mode='live'")
        closed: list[dict[str, Any]] = []
        for row, take, px, fees in await outside_sales(self.kalshi, rows, "over"):
            if take < row["contracts"] - DUST:
                row = self._split(row, take)
            closed.append(self._finish(row, px, "sold_on_kalshi", exit_fees=fees, game=self.by_id.get(row["game_id"])))
        for trade in closed:
            log.info("%s %s closed, sold on Kalshi at %sc", trade["game_label"], trade["label"], trade["exit_price"])
        return closed

    def _finish(
        self,
        row: dict[str, Any],
        exit_price: int,
        reason: str,
        *,
        exit_fees: float = 0.0,
        game: Optional[Game] = None,
        value: Optional[float] = None,
    ) -> dict[str, Any]:
        """Book a closed position and feed the result to the learner and memory."""
        proceeds = row["contracts"] * exit_price / 100.0 - exit_fees
        pnl = round(proceeds - row["cost"], 2)
        fields: dict[str, Any] = {
            "status": "closed",
            "exit_price": exit_price,
            "closed_at": now_iso(),
            "pnl": pnl,
            "exit_reason": reason,
            "fees": round(row["fees"] + exit_fees, 2),
        }
        if reason in ("settled_win", "settled_loss") and game is not None:
            fields["final_total"] = value if value is not None else game.total
            fields["counterfactual_pnl"] = pnl
        self.db.update("positions", row["id"], fields)
        row = {**row, **fields}
        self._marks.pop(row["id"], None)
        self._hold_noted.pop(row["id"], None)
        self._value_noted.pop(row["id"], None)
        self._watch_seen.pop(row["id"], None)
        self.watcher.forget(row["id"])
        if row.get("strategy_id") == "autonomous_brain" and reason in ("risk_exit", "stop_loss", "take_profit"):
            deadline = time.monotonic() + TICKER_EXIT_COOLDOWN_S
            self._ticker_cooldown[row["ticker"]] = deadline
            self._game_exit_cooldown[(row["game_id"], row["kind"])] = (deadline, self._label(row))
        if row.get("strategy_id") == "autonomous_brain" and not row.get("simulated"):
            rung_fin = game.rung(row["ticker"]) if game else None
            if reason in ("settled_win", "settled_loss"):
                if game is not None:
                    self.telemetry.record_watch_point(
                        position_id=row["id"], game=game, rung=rung_fin, ticker=row["ticker"],
                        side=row["side"], segment=row["segment"], kind=row["kind"],
                        strike=float(row["strike"]), is_open=False,
                        p_win=1.0 if reason == "settled_win" else 0.0,
                        ml_read=None, event="settle",
                    )
            else:
                self.telemetry.track_post_exit(row, game, rung_fin)

        ret = pnl / row["cost"] if row["cost"] else 0.0
        if row["opened_by"] == "agent" and reason != "sold_on_kalshi":  # your sale on Kalshi is not the agent's lesson
            self.learner.record(
                arm=row["arm_key"],
                exit_profile=row["exit_profile"],
                ret=ret,
                won=reason == "settled_win",
                p_model=row["p_win_entry"],
                price_cents=row["entry_price"],
                simulated=row["simulated"],
            )
            if reason in ("settled_win", "settled_loss"):  # held to the end: its exits cost nothing
                self.learner.grade_exit(row["exit_profile"], 0.0, row["simulated"])
            self.memory.reinforce(row["memory_ids"], positive=pnl > 0)
        self._remember_trade(row)
        trade = self.trade_api(row)
        self.hub.emit("trade", trade)
        self.hub.emit("positions", self.positions_api())
        self.hub.emit("account", self.account())
        self._snapshot_equity()
        verb = {"settled_win": "Won", "settled_loss": "Lost", "risk_exit": "Risk exit", "stop_loss": "Stopped out",
                "take_profit": "Took profit", "manual": "Closed", "sold_on_kalshi": "Sold on Kalshi"}[reason]
        self.hub.toast("success" if pnl > 0 else "warn", f"{verb}: {row['game_label']} {self._label(row)}", f"{pnl:+,.2f} at {exit_price}c")
        return trade

    # ----------------------------------------------------------------- memory
    def _tags_for(self, row: dict[str, Any]) -> list[str]:
        ctx = row["context"] or {}
        away, _, home = row["game_label"].partition(" @ ")
        pace_gap = (ctx.get("pace") or 0) - (ctx.get("pregame_total") or ctx.get("pace") or 0)
        patterns = [f"pattern:{k}" for k in ctx.get("patterns") or []]
        if not row["arm_key"]:
            tags = ["nba", home.lower(), away.lower(), "manual", row["kind"]]
            return tags + (["quarter", row["segment"]] if row["segment"] != "game" else ["full_game"]) + patterns
        return situation_tags(arm=row["arm_key"], home=home, away=away, p_ot=ctx.get("p_ot") or 0.0, pace_gap=pace_gap, extra=patterns)

    def _describe(self, row: dict[str, Any]) -> str:
        ctx = row["context"] or {}
        if ctx.get("buffer") is not None:
            where = (
                f"entered Q4 {ctx['clock']} left, total {ctx['total']}, {ctx['margin']}-pt game, "
                f"line {ctx['line']:g}, {ctx['buffer']:g} pts of cushion"
            )
        else:
            where = f"your trade, {ctx['when']}" if ctx.get("when") else "your trade"
        floor = ctx.get("on_floor") or []
        happening = f" On the floor: {' '.join(floor[:2])}" if floor else ""
        return f"{row['game_label']} {self._label(row)} at {row['entry_price']}c x{row['contracts']} ({where}).{happening}"

    def _remember_trade(self, row: dict[str, Any]) -> None:
        outcome = {
            "settled_win": "held until it settled and won",
            "settled_loss": "held until it settled and lost",
            "risk_exit": f"sold at {row['exit_price']}c when risk rose",
            "stop_loss": f"stopped out at {row['exit_price']}c",
            "take_profit": f"took profit at {row['exit_price']}c",
            "manual": f"closed by hand at {row['exit_price']}c",
            "sold_on_kalshi": f"sold by the owner on Kalshi's own app at {row['exit_price']}c",
        }[row["exit_reason"]]
        tags = self._tags_for(row)
        episode = self.memory.add(
            "episode",
            f"{self._describe(row)}: {outcome}, {row['pnl']:+,.2f}.",
            tags=tags + [row["exit_reason"]],
            importance=0.35 if row["pnl"] > 0 else 0.6,
            simulated=row["simulated"],
            trade_id=row["id"],
        )
        self.hub.emit("memory", episode)
        if row["exit_reason"] == "settled_loss" and row["opened_by"] == "agent":
            self._lesson(
                row,
                f"Full loss of ${-row['pnl']:,.2f}: {self._describe(row)} finished at {row['final_total']}. "
                f"No exit fired before it broke. Be warier of this spot or tighten the exit.",
                importance=0.9,
            )

    def _lesson(self, row: dict[str, Any], fallback: str, importance: float, claude_only: bool = False) -> None:
        """Store a lesson: Claude's reflection when available, otherwise the plain facts.

        With claude_only the plain facts are not stored on their own.
        """
        tags = self._tags_for(row)
        use_claude = bool(self.brain and self.brain.available) and not row["simulated"]
        if claude_only and not use_claude:
            return

        async def work() -> None:
            text, extra_tags, weight = fallback, [], importance
            if use_claude:
                try:
                    reflection = await self.brain.reflect(row, fallback)
                    text, extra_tags, weight = reflection["lesson"], reflection["tags"], reflection["importance"]
                except Exception as exc:
                    log.warning("reflection failed: %s", exc)
            mem = self.memory.add("lesson", text, tags=tags + extra_tags, importance=weight, simulated=row["simulated"], trade_id=row["id"])
            await self.hub.publish("memory", mem)

        try:
            asyncio.get_running_loop().create_task(work())
        except RuntimeError:
            self.memory.add("lesson", fallback, tags=tags, importance=importance, simulated=row["simulated"], trade_id=row["id"])

    # ------------------------------------------------------------- settlement
    async def _settle_finished(self) -> None:
        """Settle anything whose market has finished: games at the final, quarters when they end."""
        for row in self.open_rows():
            game = self.by_id.get(row["game_id"])
            value = game.settle_value(row["segment"], row["kind"], row["team"]) if game else None
            if value is None:
                continue
            won = self._won(row, value)
            self._finish(row, 100 if won else 0, "settled_win" if won else "settled_loss", game=game, value=value)
        if self.by_id:
            marks = ",".join("?" * len(self.by_id))
            ungraded = self.db.query(
                f"SELECT * FROM positions WHERE status='closed' AND training=0 AND counterfactual_pnl IS NULL AND game_id IN ({marks})",
                list(self.by_id),
            )
            for row in ungraded:
                value = self.by_id[row["game_id"]].settle_value(row["segment"], row["kind"], row["team"])
                if value is not None:
                    self._grade_exit(row, value)
            ungraded_favs = self.db.query(
                f"SELECT * FROM favs_log WHERE sport='nba' AND outcome IS NULL AND strike IS NOT NULL AND game_id IN ({marks})",
                list(self.by_id),
            )
            for row in ungraded_favs:
                value = self.by_id[row["game_id"]].settle_value(row["segment"], row["kind"], row["team"])
                if value is not None:
                    won = self._won(row, value)
                    self.db.execute(
                        "UPDATE favs_log SET outcome=?, final_value=?, graded_at=? WHERE id=?",
                        ["won" if won else "lost", value, now_iso(), row["id"]],
                    )
        finals = [g.id for g in self.games if g.state == "final"]
        for gid in finals:
            self._cooldown.discard(gid)
            self._last_skip.pop(gid, None)
            self._brain_scan_state.pop(gid, None)

    def _archive_finished(self) -> None:
        """Save each finished real game, with every play and the final box score, once its last
        play-by-play has been read. Practice games are not kept."""
        for g in self.games:
            if g.simulated or g.state != "final" or g.id in self._archived or not g.plays or not (g.context or {}).get("final"):
                continue
            ctx = {k: v for k, v in (g.context or {}).items() if k in ("players", "notes", "teams", "out")}
            self.db.execute("DELETE FROM game_archive WHERE game_id=?", [g.id])
            self.db.insert("game_archive", {
                "game_id": g.id, "label": g.label, "start_time": g.start_time,
                "away": g.away.abbr, "home": g.home.abbr, "away_score": g.away.score, "home_score": g.home.score,
                "by_quarter": {g.away.abbr: g.away.quarters, g.home.abbr: g.home.quarters},
                "pregame_total": g.pregame_total, "closing_line": g.fanduel.total_line if g.fanduel else None,
                "plays": g.plays, "context": ctx, "archived_at": now_iso(),
            })
            self._archived.add(g.id)
            from ..ml.predictor import get_predictor
            get_predictor().update_from_finished_game(g, db=self.db)
            log.info("archived %s: %d plays", g.label, len(g.plays))

    async def _refresh_live_priors(self) -> None:
        """Daily/startup ESPN scoreboard catch-up so live rest_days, B2B flags, and team ratings never go stale."""
        try:
            import httpx
            from ..feeds.live import ABBR_FIX, ESPN_SCOREBOARD
            from ..ml.features import slate_ymd
            from ..ml.predictor import get_predictor

            today_utc = datetime.now(timezone.utc)
            days = [(today_utc - timedelta(days=d)).strftime("%Y%m%d") for d in range(1, 8)]
            recent: list[dict[str, Any]] = []
            async with httpx.AsyncClient(timeout=12.0) as client:
                for ymd in reversed(days):
                    resp = await client.get(ESPN_SCOREBOARD, params={"dates": ymd})
                    if resp.status_code != 200:
                        continue
                    for ev in (resp.json().get("events") or []):
                        st_type = ((ev.get("status") or {}).get("type") or {})
                        if not st_type.get("completed"):
                            continue
                        comp = (ev.get("competitions") or [{}])[0]
                        sides = comp.get("competitors") or []
                        home_s = next((c for c in sides if c.get("homeAway") == "home"), None)
                        away_s = next((c for c in sides if c.get("homeAway") == "away"), None)
                        if not home_s or not away_s:
                            continue
                        h_abbr = ABBR_FIX.get((home_s.get("team") or {}).get("abbreviation", ""), (home_s.get("team") or {}).get("abbreviation", ""))
                        a_abbr = ABBR_FIX.get((away_s.get("team") or {}).get("abbreviation", ""), (away_s.get("team") or {}).get("abbreviation", ""))
                        hq = [int(float(x.get("value") or 0)) for x in (home_s.get("linescores") or [])]
                        aq = [int(float(x.get("value") or 0)) for x in (away_s.get("linescores") or [])]
                        if len(hq) < 4 or len(aq) < 4:
                            continue
                        st_iso = str(ev.get("date") or "")
                        recent.append({
                            "game_id": f"nba-{ev.get('id')}",
                            "start_time": st_iso,
                            "game_date": slate_ymd(st_iso, ymd),
                            "home": h_abbr,
                            "away": a_abbr,
                            "home_reg_pts": float(sum(hq[:4])),
                            "away_reg_pts": float(sum(aq[:4])),
                            "reg_total": float(sum(hq[:4]) + sum(aq[:4])),
                            "q4_total": float(hq[3] + aq[3]),
                        })
            n = get_predictor().sync_recent_games(recent, db=self.db)
            if n:
                log.info("Refreshed live Apollo team priors & rest dates from %d recent finished games", n)
        except Exception as exc:
            log.warning("Live Apollo priors refresh skipped (%s)", type(exc).__name__)
        finally:
            self._priors_syncing = False

    def archived_game(self, query: str) -> Optional[dict[str, Any]]:
        """The most recent archived game whose label or game id matches, e.g. 'MEM' or 'GSW @ MEM'."""
        like = f"%{query.strip()}%"
        return self.db.one(
            "SELECT * FROM game_archive WHERE label LIKE ? OR game_id = ? ORDER BY start_time DESC LIMIT 1", [like, query.strip()]
        )

    def _grade_exit(self, row: dict[str, Any], final_total: float) -> None:
        """Once the market has settled, compare an early exit with what holding would have paid."""
        would_win = self._won(row, final_total)
        held = round(row["contracts"] * (1.0 if would_win else 0.0) - (row["cost"]), 2)
        verdict = "saved" if row["pnl"] > held else "shaken_out"
        self.db.update("positions", row["id"], {"counterfactual_pnl": held, "exit_verdict": verdict, "final_total": final_total})
        row = {**row, "counterfactual_pnl": held, "exit_verdict": verdict, "final_total": final_total}
        self.hub.emit("trade", self.trade_api(row))
        if row["opened_by"] != "agent" or row["exit_reason"] == "manual":
            return
        self.learner.record_exit_verdict(row["exit_profile"], verdict)
        if row["cost"]:
            self.learner.grade_exit(row["exit_profile"], (row["pnl"] - held) / row["cost"], row["simulated"])
        if would_win:
            self.learner.credit_win(row["arm_key"], row["exit_profile"], row["simulated"])
        self._update_exit_scorecard(row["simulated"])
        # One exit proves little either way (a sound exit at 85% "sells a winner"
        # 85% of the time), so the standing lesson is the running scorecard.
        # Claude, when connected, still gets to reflect on the individual case.
        if verdict == "saved":
            facts = (
                f"Exit avoided a loss: {self._describe(row)}. Sold at {row['exit_price']}c for {row['pnl']:+,.2f}; the "
                f"game finished at {final_total}, so holding would have lost ${-held:,.2f}."
            )
        else:
            facts = (
                f"Exit sold an eventual winner: {self._describe(row)}. Sold at {row['exit_price']}c for {row['pnl']:+,.2f}; "
                f"the game finished at {final_total} and holding would have paid {held:+,.2f}."
            )
        self._lesson(row, facts, importance=0.6, claude_only=True)

    def _update_exit_scorecard(self, simulated: bool) -> None:
        """Keep one running lesson that says, in dollars, whether exiting early is paying."""
        rows = self.db.query(
            "SELECT exit_profile, exit_verdict, pnl, counterfactual_pnl FROM positions WHERE status='closed' AND training=0 "
            "AND opened_by='agent' AND exit_verdict IS NOT NULL AND simulated=?",
            [int(simulated)],
        )
        if not rows:
            return
        saved = [r for r in rows if r["exit_verdict"] == "saved"]
        sold = [r for r in rows if r["exit_verdict"] == "shaken_out"]
        net = sum(r["pnl"] - r["counterfactual_pnl"] for r in rows)
        by_style = []
        for style in EXIT_PROFILES:
            mine = [r for r in rows if r["exit_profile"] == style]
            if mine:
                by_style.append(f"{style} {sum(r['pnl'] - r['counterfactual_pnl'] for r in mine):+,.0f} over {len(mine)}")
        text = (
            f"Exit scorecard ({'simulator' if simulated else 'real markets'}): {len(rows)} early exits so far. "
            f"{len(saved)} avoided a full loss, saving ${sum(r['pnl'] - r['counterfactual_pnl'] for r in saved):,.0f}; "
            f"{len(sold)} sold a position that went on to win, giving up ${-sum(r['pnl'] - r['counterfactual_pnl'] for r in sold):,.0f}. "
            f"Net versus always holding: {net:+,.0f} dollars. By exit style: {'; '.join(by_style)}."
        )
        tags = ["nba", "q4_under", "exits", "scorecard"]
        existing = next(
            (m for m in self.memory.list(kind="lesson", limit=500) if "scorecard" in m["tags"] and m["simulated"] == simulated),
            None,
        )
        if existing:
            mem = self.memory.update(existing["id"], {"text": text})
        else:
            mem = self.memory.add("lesson", text, tags=tags, importance=0.7, simulated=simulated)
        self.hub.emit("memory", mem)

    # ------------------------------------------------------------------ exits
    async def _manage_exits(self) -> None:
        p = self.playbook.params(Q4_UNDER)
        for row in self.open_rows(agent_only=True):
            if row.get("watch"):
                # Live Apollo Autopilot positions are managed by Apollo-gated Watch (10s fast-wakeup + Sol).
                continue
            game = self.by_id.get(row["game_id"])
            rung = game.rung(row["ticker"]) if game else None
            if not game or not rung or game.state != "live":
                continue
            signal = exit_signal(
                side=row["side"], strike=row["strike"], entry_price=row["entry_price"],
                game=game, rung=rung, p=p, profile=row["exit_profile"] or "balanced",
            )
            if signal is None:
                self._note_hold(row, game, rung, p)
                continue
            if signal.hold:
                self._note_value_hold(row, game, signal)
                continue
            try:
                trade = await self.close_position(row["id"], reason=signal.reason)
            except TradeError as exc:
                log.warning("exit failed for %s: %s", row["ticker"], exc)
                continue
            self._cooldown.add(game.id)
            self._acted_at = time.monotonic()
            self.decide(
                "exit", signal.headline, signal.reasoning, game=game, ticker=row["ticker"],
                confidence=0.8, data={**signal.data, "pnl": f"{trade['pnl']:+.2f}"}, source="model",
                memory_ids=row["memory_ids"],
            )

    def _note_value_hold(self, row: dict[str, Any], game: Game, signal: ExitSignal) -> None:
        """Say once per warning why a position is kept although an exit rule fired: buyers pay less
        than it is worth held to the end."""
        if self._value_noted.get(row["id"]) == signal.reason:
            return
        self._value_noted[row["id"]] = signal.reason
        self.decide(
            "hold", signal.headline, signal.reasoning, game=game, ticker=row["ticker"],
            confidence=0.6, source="model", data=signal.data,
        )

    def _note_hold(self, row: dict[str, Any], game: Game, rung: Rung, p: dict[str, float]) -> None:
        """Say something once when a held position's game turns risky but no exit has fired."""
        level = game.risk.level
        if level != "high" or self._hold_noted.get(row["id"]) == level:
            if level == "low":
                self._hold_noted.pop(row["id"], None)
            return
        self._hold_noted[row["id"]] = level
        p_win = position_p_win(row["side"], rung)
        self.decide(
            "hold",
            f"Holding {game.label} {row['side']} {row['strike']:g}, watching closely",
            f"{_sentence('; '.join(game.risk.flags) or 'risk is rising')}. Win chance is still {p_win:.0%} against a "
            f"{p['min_p_win']:g}% floor and the bid is {rung.bid(row['side'])}c versus a {row['entry_price']}c entry, "
            f"so no exit yet.",
            game=game, ticker=row["ticker"], confidence=p_win, source="model",
            data={"win_chance": f"{p_win:.0%}", "bid": f"{rung.bid(row['side'])}c", "risk": level},
        )

    # ---------------------------------------------------------------- entries
    def _limit_block(self, stake: float) -> Optional[tuple[str, str]]:
        """(which limit, message) if a risk limit forbids another entry, else None."""
        acct = self.account()
        s = self.settings
        if acct["open_positions"] >= s["max_open_positions"]:
            return "positions", f"Already at the limit of {s['max_open_positions']} open positions."
        if acct["pnl_today"] <= -abs(s["max_daily_loss"]):
            return "daily_loss", f"Down ${-acct['pnl_today']:,.2f} today, past the ${s['max_daily_loss']:,.0f} daily loss limit. Done for the day."
        if acct["exposure"] + stake > s["max_total_exposure"] + 1e-6:
            return "exposure", f"${acct['exposure']:,.0f} already at risk; another ${stake:,.0f} would pass the ${s['max_total_exposure']:,.0f} exposure cap."
        return None

    def _game_realized_pnl(self, game_id: str) -> float:
        row = self.db.one(
            "SELECT COALESCE(SUM(pnl), 0) AS total FROM positions "
            "WHERE game_id=? AND status='closed' AND training=0 AND strategy_id='autonomous_brain'",
            [game_id],
        )
        return float((row or {}).get("total") or 0.0)

    def _game_budget_remaining(self, game_id: str) -> float:
        """Remaining per-game risk budget after realized losses + open exposure (gains don't expand cap)."""
        realized_loss = max(0.0, -self._game_realized_pnl(game_id))
        open_cost = sum(
            float(r["cost"])
            for r in self.open_rows()
            if r["game_id"] == game_id and r.get("strategy_id") == "autonomous_brain"
        )
        return max(0.0, round(MAX_GAME_BUDGET_DOLLARS - realized_loss - open_cost, 2))

    async def _scan_entries(self) -> None:
        open_all = self.open_rows()
        held_buckets = {(r["game_id"], r["segment"]) for r in open_all}
        held_game_totals = {r["game_id"] for r in open_all if r["segment"] == "game" and r["kind"] == "total"}
        can_review = bool(
            self.settings["claude_review"]
            and self.brain
            and getattr(self.brain, "nba_watch_available", self.brain.available)
        )

        for game in self.games:
            if self.settings["trading_mode"] == "live" and game.simulated:
                continue

            # Live NBA games with Apollo v3 + Autonomous Brain: zero hardcoded strategy if/else!
            if not game.simulated and game.ml_pred is not None:
                autonomous_brain = bool(can_review and hasattr(self.brain, "decide_trade"))
                if autonomous_brain:
                    if game.state != "live" or game.id in self._reviewing:
                        continue
                    if float((game.context or {}).get("feed_stale_until") or 0.0) > time.time():
                        continue
                    if self._game_budget_remaining(game.id) < 1.0:
                        continue
                    block = self._limit_block(1.0)
                    if block is not None:
                        continue
                    here = self.location()
                    if here and here["state"] == "expired":
                        self._skip(game, Skip(
                            "location", f"Pass on {game.label}: Kalshi needs your location",
                            f"Kalshi refuses buys until you verify your location again. {LOCATION_STEPS}",
                        ))
                        continue
                    now_mono = time.monotonic()
                    open_on_game = sum(1 for r in open_all if r["game_id"] == game.id)
                    min_cd = BRAIN_STACKED_COOLDOWN_S if open_on_game >= 2 else BRAIN_SCAN_COOLDOWN_S
                    prev = self._brain_scan_state.get(game.id)
                    if prev is not None:
                        last_t, last_p, last_tot = prev
                        elapsed = now_mono - last_t
                        if elapsed < min_cd:
                            continue
                        changed = (game.period != last_p) or (abs(game.total - last_tot) >= BRAIN_SCORE_TRIGGER_PTS)
                        if not changed and elapsed < BRAIN_ROUTINE_SCAN_S:
                            continue
                    self._brain_scan_state[game.id] = (now_mono, game.period, game.total)
                    self._reviewing.add(game.id)
                    asyncio.get_running_loop().create_task(self._autonomous_scan(game.id))
                    continue

                found = find_apollo_entries(game)
                if found is None:
                    for seg_k in ("game", "q1", "q2", "q3", "q4"):
                        self._confirm_entry.pop((game.id, seg_k), None)
                    continue
                if isinstance(found, Skip):
                    for seg_k in ("game", "q1", "q2", "q3", "q4"):
                        self._confirm_entry.pop((game.id, seg_k), None)
                    self._skip(game, found)
                    continue
                # Filter out buckets already held, on cooldown, under review, or recently vetoed;
                # also never open a Q4 quarter total if we already hold a Q4 full-game total (correlated!).
                eligible = []
                for c in found:
                    bucket = (game.id, c.rung.segment)
                    rkey = f"{game.id}:{c.rung.segment}"
                    if bucket in held_buckets or bucket in self._bucket_cooldown:
                        continue
                    if c.rung.segment == "q4" and (game.id, "game") in held_buckets:
                        continue
                    if c.rung.segment == "game" and game.id in self._cooldown:
                        continue
                    if rkey in self._reviewing or time.monotonic() < self._vetoed.get(rkey, 0.0):
                        continue
                    eligible.append(c)
                if not eligible:
                    continue
                # 2-tick (~4s) lag confirmation: edge & score must stay stable across ticks before ordering.
                top = eligible[0]
                ckey = (game.id, top.rung.segment)
                now_mono = time.monotonic()
                prev = self._confirm_entry.get(ckey)
                if prev is None or prev[0] != top.rung.ticker or prev[1] != game.total:
                    self._confirm_entry[ckey] = (top.rung.ticker, game.total, now_mono)
                    continue
                if now_mono - prev[2] < APOLLO_CONFIRM_S:
                    continue
                here = self.location()
                if here and here["state"] == "expired":
                    self._skip(game, Skip(
                        "location", f"Pass on {game.label}: Kalshi needs your location",
                        f"There is a play here, but Kalshi refuses buys until you verify your location again. {LOCATION_STEPS}",
                    ))
                    continue
                plan = self._plan_apollo_entry(game, eligible)
                if plan is None:
                    continue
                self._confirm_entry.pop(ckey, None)
                rkey = plan["review_key"]
                if can_review:
                    self._reviewing.add(rkey)
                    asyncio.get_running_loop().create_task(self._review_then_enter(game.id, plan))
                else:
                    await self._enter(game, plan)
                    held_buckets.add((game.id, plan["cand"].rung.segment))
                continue

            # Simulated / legacy games without Apollo v2: keep the original Q4 playbook path
            if not self.playbook.enabled(Q4_UNDER):
                continue
            p = self.playbook.params(Q4_UNDER)
            if game.id in held_game_totals or game.id in self._reviewing or game.id in self._cooldown:
                continue
            if time.monotonic() < self._vetoed.get(game.id, 0.0):
                continue
            found = find_entries(game, p)
            if found is None:
                continue
            if isinstance(found, Skip):
                self._skip(game, found)
                continue
            here = self.location()
            if here and here["state"] == "expired":  # Kalshi would refuse it, so don't ask Claude or order
                self._skip(game, Skip(
                    "location", f"Pass on {game.label}: Kalshi needs your location",
                    f"There is a play here, but Kalshi refuses buys until you verify your location again. {LOCATION_STEPS}",
                ))
                continue
            plan = self._plan_entry(game, found, p)
            if plan is None:
                continue
            # Claude reviews real-market entries only: no point paying to second-guess invented games.
            if can_review and not game.simulated:
                self._reviewing.add(game.id)
                asyncio.get_running_loop().create_task(self._review_then_enter(game.id, plan))
            else:
                await self._enter(game, plan)
                held_game_totals.add(game.id)

    def _plan_apollo_entry(self, game: Game, candidates: list[Candidate]) -> Optional[dict[str, Any]]:
        """Size the best Apollo v2 Autopilot candidate via Quarter-Kelly inside safety caps."""
        cand = candidates[0]
        acct = self.account()
        equity = float(acct.get("equity") or acct.get("cash") or 0.0)
        max_stake = float(self.settings["max_stake_per_trade"])
        is_qtr = cand.rung.segment != "game"
        stake = apollo_auto_stake(equity, cand.price, cand.edge * 100.0, max_stake, is_quarter=is_qtr)
        if self.book != "live":
            stake = min(stake, float(acct.get("cash") or 0.0))
        if stake <= 0:
            return None
        block = self._limit_block(stake)
        if block:
            which, message = block
            if self._limit_noted != which:
                self._limit_noted = which
                self.hub.toast("warn", "Risk limit reached", message)
            self._skip(game, Skip("limit", f"Pass on {game.label}: risk limit", message))
            return None
        self._limit_noted = ""
        contracts, cost, _ = size_order(stake, cand.price)
        if contracts <= 0:
            return None
        proj = game.projection
        pace_gap = (proj.pace - (game.pregame_total or proj.pace)) if proj else 0.0
        tags = situation_tags(
            arm=cand.arm, home=game.home.abbr, away=game.away.abbr, p_ot=proj.p_ot if proj else 0.0, pace_gap=pace_gap,
            extra=[f"pattern:{k}" for k in pattern_keys(game)] + [f"seg:{cand.rung.segment}", "apollo_v2"],
        )
        market_label = cand.context.get("market_label") or f"under {cand.rung.strike:g}"
        memories = self.memory.recall(tags, text=f"{game.label} {market_label}", k=4)
        view = self.learner.entry_view(cand.arm, cand.p_model, cand.price)
        return {
            "apollo": True,
            "review_key": f"{game.id}:{cand.rung.segment}",
            "ticker": cand.rung.ticker,
            "cand": cand,
            "view": view,
            "contracts": contracts,
            "cost": cost,
            "profile": "balanced",
            "memories": memories,
            "tags": tags,
        }

    def _plan_entry(self, game: Game, candidates: list[Candidate], p: dict[str, float]) -> Optional[dict[str, Any]]:
        views = [(c, self.learner.entry_view(c.arm, c.p_model, c.price)) for c in candidates]
        # The playbook sets how much negative model edge is tolerated; the learner
        # gets the same tolerance, so it only vetoes a spot its own results condemn.
        floor = min(0.0, p["min_edge"] / 100.0) - 0.005
        viable = [(c, v) for c, v in views if self.learner.allows(v, floor)]
        if not viable:
            c, v = max(views, key=lambda cv: cv[1]["ev"])
            self._skip(
                game,
                Skip(
                    "learned_avoid",
                    f"Pass on {game.label}: this spot has been losing",
                    f"Under {c.rung.strike:g} at {c.price}c passes the playbook ({c.edge * 100:+.1f}% model edge), but in "
                    f"this situation ({c.arm.replace('|', ', ')}) my own results average {v['mean_return']:+.1%} per trade "
                    f"over {v['n']:.0f} {'simulated' if game.simulated else 'real'} trades. Blended with the model that is {v['ev']:+.1%} expected, so I am staying out.",
                    {"spot": c.arm, "trades": int(v["n"]), "learned_ev": f"{v['ev']:+.1%}"},
                ),
                source="model",
            )
            return None
        cand, view = max(viable, key=lambda cv: self.learner.sample_ev(cv[0].arm, cv[0].p_model, cv[0].price))
        stake = min(p["stake"], float(self.settings["max_stake_per_trade"]))
        if self.book != "live":
            stake = min(stake, self.account()["cash"])
        block = self._limit_block(stake)
        if block:
            which, message = block
            if self._limit_noted != which:  # alert once per limit, not every time the dollar figure moves
                self._limit_noted = which
                self.hub.toast("warn", "Risk limit reached", message)
            self._skip(game, Skip("limit", f"Pass on {game.label}: risk limit", message))
            return None
        self._limit_noted = ""
        contracts, cost, _ = size_order(stake, cand.price)
        if contracts <= 0:
            return None
        proj = game.projection
        pace_gap = (proj.pace - (game.pregame_total or proj.pace)) if proj else 0.0
        tags = situation_tags(
            arm=cand.arm, home=game.home.abbr, away=game.away.abbr, p_ot=proj.p_ot if proj else 0.0, pace_gap=pace_gap,
            extra=[f"pattern:{k}" for k in pattern_keys(game)],
        )
        memories = self.memory.recall(tags, text=f"{game.label} fourth quarter under total", k=6)
        return {
            "ticker": cand.rung.ticker, "cand": cand, "view": view, "contracts": contracts, "cost": cost,
            "profile": self.learner.choose_exit_profile(), "memories": memories, "tags": tags,
        }

    async def _autonomous_scan(self, game_id: str) -> None:
        """Let the Agent's Brain (Apollo v3 + GPT-5.6 Sol) autonomously evaluate one live NBA game
        and decide whether to pass or buy any market/side/size inside hard account safety caps."""
        try:
            game = self.by_id.get(game_id)
            if game is None or game.state != "live":
                return
            snap_total, snap_period = game.total, game.period
            decision = await self.brain.decide_trade(game)
            game = self.by_id.get(game_id)
            if decision is None or game is None or game.state != "live":
                return
            decision_markets = list((decision.get("_markets") or {}).values())
            if decision.get("action") != "buy":
                self.telemetry.record_offers(
                    game, decision_markets, action="pass", reason=str(decision.get("reasoning") or ""),
                    llm_conf=decision.get("confidence"),
                )
                return
            if game.total != snap_total or game.period != snap_period:
                self.telemetry.record_offers(
                    game, decision_markets, action="scan",
                    chosen_key=f"{decision.get('ticker')}:{decision.get('side')}",
                    chosen_action="skip_stale_score", reason="score moved during LLM call",
                    llm_conf=decision.get("confidence"),
                )
                self._skip(
                    game,
                    Skip(
                        "stale_score",
                        f"Pass on {game.label}: score moved while Brain was deciding",
                        f"Game moved from Q{snap_period} total {snap_total} to Q{game.period} total {game.total} while the Brain was deciding; skipping stale entry.",
                    ),
                )
                return
            if float((game.context or {}).get("feed_stale_until") or 0.0) > time.time():
                self.telemetry.record_offers(
                    game, decision_markets, action="scan",
                    chosen_key=f"{decision.get('ticker')}:{decision.get('side')}",
                    chosen_action="skip_feed_stale", reason="feed stale",
                    llm_conf=decision.get("confidence"),
                )
                self._skip(
                    game,
                    Skip(
                        "feed_stale",
                        f"Pass on {game.label}: Kalshi moved ahead of ESPN",
                        str((game.context or {}).get("feed_stale_reason") or "Kalshi moved while ESPN score is catching up; skipping stale fill."),
                    ),
                )
                return

            ticker = str(decision.get("ticker") or "").strip()
            side = str(decision.get("side") or "").strip()
            if side not in ("under", "over") or not ticker:
                return
            if time.monotonic() < self._ticker_cooldown.get(ticker, 0.0):
                return
            rung = game.rung(ticker)
            if rung is None or game.settle_value(rung.segment, rung.kind, rung.team) is not None:
                return
            # Safety rail: after Watch exits a collapsing spread/total on this game, cool down the same
            # market kind on this game for 5 minutes so we don't immediately re-enter the next strike.
            gx = self._game_exit_cooldown.get((game.id, rung.kind))
            if gx is not None and time.monotonic() < gx[0]:
                self._skip(
                    game,
                    Skip(
                        "watch_exit_cooldown",
                        f"Pass on {game.label}: cooling down after Watch exit ({gx[1]})",
                        f"Watch just exited {gx[1]} on {game.label}; waiting out the 5-minute cooldown before entering another {rung.kind} on this game.",
                    ),
                )
                return
            # Safety rail: combined per-game risk budget (realized loss + open exposure + new bet <= $25),
            # never duplicate the exact same open ticker, and never stack correlated rungs in the same (segment, kind).
            remaining_game_budget = self._game_budget_remaining(game.id)
            if remaining_game_budget < 1.0:
                committed = MAX_GAME_BUDGET_DOLLARS - remaining_game_budget
                self._skip(
                    game,
                    Skip(
                        "game_loss_stop",
                        f"Pass on {game.label}: per-game ${MAX_GAME_BUDGET_DOLLARS:g} risk budget reached",
                        f"Autonomous Brain already has ${committed:.2f} of realized loss + open exposure on {game.label} "
                        f"(limit ${MAX_GAME_BUDGET_DOLLARS:.2f}); stopping new entries on this game.",
                    ),
                )
                return
            open_here = [r for r in self.open_rows() if r["game_id"] == game.id]
            if any(r["ticker"] == ticker for r in open_here):
                return
            if any(
                r.get("strategy_id") == "autonomous_brain"
                and r["segment"] == rung.segment
                and r["kind"] == rung.kind
                for r in open_here
            ):
                self._skip(
                    game,
                    Skip(
                        "correlated_bucket",
                        f"Pass on {game.label}: already holding a {rung.segment.upper()} {rung.kind}",
                        f"Already holding an open {rung.segment.upper()} {rung.kind} on {game.label}; avoiding correlated multi-rung stacking on the same outcome.",
                    ),
                )
                return

            acct = self.account()
            max_stake = float(self.settings["max_stake_per_trade"])
            stake = min(max(float(decision.get("stake_dollars") or 0.0), 1.0), max_stake, remaining_game_budget)
            if self.book != "live":
                stake = min(stake, float(acct.get("cash") or 0.0))
            if stake < 1.0:
                return
            block = self._limit_block(stake)
            if block:
                which, message = block
                if self._limit_noted != which:
                    self._limit_noted = which
                    self.hub.toast("warn", "Risk limit reached", message)
                return

            seen_meta = (decision.get("_markets") or {}).get(f"{ticker}:{side}")
            if not isinstance(seen_meta, dict) or seen_meta.get("ask_cents") is None:
                return
            if seen_meta.get("zone", "SAFE") != "SAFE":
                return
            seen_ask = int(round(float(seen_meta["ask_cents"])))
            if not (80 <= seen_ask <= 95):
                return

            # Strict <=1c execution integrity check: abort if Kalshi moved >1c in EITHER direction
            # while the Brain was deciding (both pricier and cheaper >1c moves signal stale info).
            chosen_key = f"{ticker}:{side}"
            cur_ask = rung.ask(side)
            cur_bid = rung.bid(side)
            if cur_ask is None or not (80 <= cur_ask <= 95) or abs(cur_ask - seen_ask) > MAX_ENTRY_QUOTE_DRIFT_CENTS:
                self.telemetry.record_offers(
                    game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="skip_drift",
                    reason=f"book moved {seen_ask}c->{cur_ask}c", llm_conf=decision.get("confidence"),
                    decision_ask=seen_ask, final_ask=cur_ask,
                )
                self._skip(
                    game,
                    Skip(
                        "live_book_slip",
                        f"Pass on {game.label}: book moved {seen_ask}c -> {cur_ask}c",
                        f"The Kalshi ask moved from {seen_ask}c to {cur_ask}c (>1c drift) while the Brain was deciding; skipping stale fill.",
                    ),
                )
                return
            if cur_bid is not None and (cur_ask - cur_bid) > 6:
                self.telemetry.record_offers(
                    game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="skip_spread",
                    reason=f"spread {cur_ask - cur_bid}c", llm_conf=decision.get("confidence"),
                    decision_ask=seen_ask, final_ask=cur_ask,
                )
                self._skip(
                    game,
                    Skip(
                        "wide_spread",
                        f"Pass on {game.label}: spread widened to {cur_ask - cur_bid}c",
                        f"The Kalshi bid/ask spread widened to {cur_bid}c/{cur_ask}c while the Brain was deciding; skipping illiquid fill.",
                    ),
                )
                return
            limit_px = int(round(cur_ask))

            # On live orders, also verify the millisecond Kalshi orderbook directly
            if self.settings["trading_mode"] == "live" and not game.simulated:
                live_bid, live_ask = await self._live_quote(ticker, side)
                if live_ask is None or not (80 <= live_ask <= 95) or abs(live_ask - seen_ask) > MAX_ENTRY_QUOTE_DRIFT_CENTS:
                    self.telemetry.record_offers(
                        game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="skip_drift",
                        reason=f"live book moved {seen_ask}c->{live_ask}c", llm_conf=decision.get("confidence"),
                        decision_ask=seen_ask, final_ask=live_ask,
                    )
                    self._skip(
                        game,
                        Skip(
                            "live_book_slip",
                            f"Pass on {game.label}: live book moved {seen_ask}c -> {live_ask}c",
                            f"The live Kalshi orderbook moved from {seen_ask}c to {live_ask}c (>1c drift) while the Brain was deciding; skipping stale fill.",
                        ),
                    )
                    return
                if live_bid is None or (live_ask - live_bid) > 6:
                    self.telemetry.record_offers(
                        game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="skip_spread",
                        reason=f"live spread {live_bid}/{live_ask}", llm_conf=decision.get("confidence"),
                        decision_ask=seen_ask, final_ask=live_ask,
                    )
                    self._skip(
                        game,
                        Skip(
                            "wide_spread",
                            f"Pass on {game.label}: live spread too wide ({live_bid}c/{live_ask}c)",
                            f"The live Kalshi bid/ask spread widened to {live_bid}c/{live_ask}c while the Brain was deciding; skipping illiquid fill.",
                        ),
                    )
                    return
                if side == "under":
                    rung.no_ask = live_ask
                    rung.no_bid = live_bid
                else:
                    rung.yes_ask = live_ask
                    rung.yes_bid = live_bid
                limit_px = live_ask

            # Deterministic pre-submit re-check: verify SAFE zone and positive post-fee EV at final quote.
            p_win_now = position_p_win(side, rung)
            fee_c_now = 7.0 * (limit_px / 100.0) * (1.0 - limit_px / 100.0)
            net_ev_now = p_win_now * 100.0 - limit_px - fee_c_now
            if p_win_now < 0.80 or net_ev_now < MIN_ENTRY_NET_EV_CENTS:
                self.telemetry.record_offers(
                    game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="skip_ev",
                    reason=f"net_ev={net_ev_now:+.1f}c at {limit_px}c", llm_conf=decision.get("confidence"),
                    decision_ask=seen_ask, final_ask=limit_px,
                )
                self._skip(
                    game,
                    Skip(
                        "stale_ev",
                        f"Pass on {game.label}: net EV dropped to {net_ev_now:+.1f}c at {limit_px}c",
                        f"At the final {limit_px}c quote, Apollo win chance {p_win_now:.1%} leaves {net_ev_now:+.1f}c post-fee EV; skipping.",
                    ),
                )
                return
            if game.ml_pred is not None:
                from .brain import Brain
                zone_now, _ = Brain._assess_zone(game, rung, side, p_win_now)
                if zone_now != "SAFE":
                    self.telemetry.record_offers(
                        game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="skip_zone",
                        reason=f"zone={zone_now}", llm_conf=decision.get("confidence"),
                        decision_ask=seen_ask, final_ask=limit_px,
                    )
                    self._skip(
                        game,
                        Skip(
                            "unsafe_zone",
                            f"Pass on {game.label}: market shifted to {zone_now}",
                            f"At execution time {rung.position_label(side)} shifted out of SAFE zone ({zone_now}); skipping.",
                        ),
                    )
                    return

            contracts, cost, _ = size_order(stake, limit_px)
            if contracts <= 0 or cost > remaining_game_budget + 1e-6 or self._limit_block(cost) is not None:
                return

            ctx = {
                "autonomous_brain": True,
                "segment": rung.segment,
                "kind": rung.kind,
                "market_label": rung.position_label(side),
                "period": game.period,
                "clock": f"Q{game.period} {game.clock}",
                "when": f"Q{game.period} {game.clock}",
                "total": game.total,
                "margin": game.margin,
                "decision_ask_cents": seen_ask,
                "final_ask_cents": limit_px,
                "apollo_p_win": round(p_win_now, 4),
                "net_ev_cents": round(net_ev_now, 2),
                "brain_confidence": decision.get("confidence"),
                "sharp_line": (game.context or {}).get("sharp_line"),
            }
            pos = await self.open_position(
                game,
                rung,
                side,
                contracts,
                limit_px,
                opened_by="agent",
                strategy_id="autonomous_brain",
                exit_profile="balanced",
                arm="",
                context=ctx,
                memory_ids=decision.get("_memory_ids") or [],
                watch=not game.simulated,
            )
            self.telemetry.record_offers(
                game, decision_markets, action="scan", chosen_key=chosen_key, chosen_action="buy",
                reason=str(decision.get("reasoning") or ""), llm_conf=decision.get("confidence"),
                decision_ask=seen_ask, final_ask=limit_px, fill_price=float(pos["entry_price"]),
                contracts=float(pos["contracts"]), position_id=int(pos["id"]),
            )
            self.telemetry.record_watch_point(
                position_id=int(pos["id"]), game=game, rung=rung, ticker=ticker, side=side,
                segment=rung.segment, kind=rung.kind, strike=float(rung.strike),
                is_open=True, p_win=p_win_now, ml_read=None, event="open",
            )
            reviewer = decision.get("_reviewer") or "Brain"
            label = rung.position_label(side)
            ap = seen_meta.get("apollo_p_win")
            ev = seen_meta.get("net_ev_cents")
            ev_s = f" · Apollo {ap:.1%} ({ev:+.1f}c net EV)" if (ap is not None and ev is not None) else ""
            self.decide(
                "enter",
                f"Brain bought {game.label} {label} at {pos['entry_price']}c",
                f"{decision['reasoning']} ({contracts}x @ {pos['entry_price']}c · ${pos['cost']:,.2f} to win ${pos['max_profit']:,.2f}{ev_s})",
                game=game,
                ticker=ticker,
                confidence=float(decision.get("confidence") or 0.7),
                source="claude",
                memory_ids=decision.get("_memory_ids") or [],
                data={
                    "market": label,
                    "price": f"{pos['entry_price']}c",
                    "stake": f"${pos['cost']:,.2f}",
                    "to_win": f"${pos['max_profit']:,.2f}",
                    "brain": reviewer,
                    "watch": "ON (autonomous)",
                },
            )
        except TradeError as exc:
            log.warning("autonomous trade rejected for %s: %s", game_id, exc)
        except Exception:
            log.exception("autonomous scan failed for %s", game_id)
        finally:
            self._reviewing.discard(game_id)

    async def _review_then_enter(self, game_id: str, plan: dict[str, Any]) -> None:
        rkey = plan.get("review_key") or game_id
        try:
            game = self.by_id.get(game_id)
            if game is None:
                return
            verdict = await self.brain.review_entry(game, plan, self.playbook.describe())
            game = self.by_id.get(game_id)
            if game is None or game.state != "live":
                return
            cand: Candidate = plan["cand"]
            is_apollo = bool(plan.get("apollo"))
            label = cand.context.get("market_label") or f"under {cand.rung.strike:g}"
            reviewer = "GPT-5.6 Sol" if (self.brain and self.cfg.has_openrouter) else "Claude"
            if verdict and not verdict["approve"]:
                self._vetoed[rkey] = time.monotonic() + 90
                self.decide(
                    "skip", f"{reviewer} passed on {game.label} {label}", verdict["reason"],
                    game=game, ticker=plan["ticker"], source="claude", confidence=0.7,
                    data={"price": f"{cand.price}c", "edge": f"{cand.edge * 100:+.1f}%"},
                    memory_ids=[m["id"] for m in plan["memories"]],
                )
                return
            # The market moved while reviewing: re-check rules & buckets before acting.
            if is_apollo:
                held_buckets = {(r["game_id"], r["segment"]) for r in self.open_rows()}
                if (game.id, cand.rung.segment) in held_buckets or (game.id, cand.rung.segment) in self._bucket_cooldown:
                    return
                fresh = find_apollo_entries(game)
            else:
                fresh = find_entries(game, self.playbook.params(Q4_UNDER))
            still = next((c for c in fresh if c.rung.ticker == plan["ticker"]), None) if isinstance(fresh, list) else None
            if still is None or still.price > cand.price + 1:
                return
            plan["cand"] = still
            if verdict:
                mult = min(max(float(verdict.get("size_multiplier", 1.0)), 0.25), 1.0)
                if mult < 1.0:
                    plan["contracts"] = max(1, int(plan["contracts"] * mult))
                plan["claude_reason"] = verdict["reason"]
                plan["reviewer"] = reviewer
            plan["cost"] = round(plan["contracts"] * still.price / 100.0 + kalshi_fee(plan["contracts"], still.price), 2)
            if self._limit_block(plan["cost"]) is None:
                await self._enter(game, plan)
        except Exception:
            log.exception("review/enter failed")
        finally:
            self._reviewing.discard(rkey)

    async def _live_quote(self, ticker: str, side: str) -> tuple[Optional[int], Optional[int]]:
        """Fetch millisecond-fresh (best_bid, best_ask) in cents directly from Kalshi's live orderbook,
        ignoring <1-contract dust levels so 0.01-contract resting quotes don't trigger fake fills."""
        try:
            book = await self.kalshi.orderbook(ticker)
        except Exception as exc:
            log.warning("live orderbook check failed for %s: %s", ticker, exc)
            return None, None
        no_lv = book.get("no") or []
        yes_lv = book.get("yes") or []

        def _best(levels: list[tuple[float, float]]) -> Optional[float]:
            for px, sz in levels:
                if sz >= 1.0:
                    return px
            return None

        if side == "under":
            b_px, a_other = _best(no_lv), _best(yes_lv)
            bid = int(round(b_px)) if b_px is not None else None
            ask = int(round(100.0 - a_other)) if a_other is not None else None
            return bid, ask
        b_px, a_other = _best(yes_lv), _best(no_lv)
        bid = int(round(b_px)) if b_px is not None else None
        ask = int(round(100.0 - a_other)) if a_other is not None else None
        return bid, ask

    @staticmethod
    def _late_winning_under(game: Game, row: dict[str, Any], *, ot_emergency: bool) -> bool:
        """True when a live NBA Under is still winning inside the final 45s (avoid dumping into thin closing books)."""
        if game.state != "live" or row["kind"] != "total" or row["side"] != "under":
            return False
        if game.period < 1 or game.period > 4 or game.clock_seconds > LATE_WINNING_LOCK_S:
            return False
        seg = row["segment"]
        if seg == "game":
            return game.period == 4 and not ot_emergency and game.margin > 4 and game.total < row["strike"]
        if seg.startswith("q") and len(seg) == 2 and seg[1].isdigit():
            q = int(seg[1])
            if game.period != q:
                return False
            a_pts = game.away.quarters[q - 1] if len(game.away.quarters) >= q else 0
            h_pts = game.home.quarters[q - 1] if len(game.home.quarters) >= q else 0
            return (a_pts + h_pts) < row["strike"]
        return False

    async def _enter(self, game: Game, plan: dict[str, Any]) -> None:
        cand: Candidate = plan["cand"]
        view = plan["view"]
        memory_ids = [m["id"] for m in plan["memories"]]
        is_apollo = bool(plan.get("apollo"))
        if is_apollo and self.settings["trading_mode"] == "live" and not game.simulated:
            live_bid, live_ask = await self._live_quote(cand.rung.ticker, "under")
            rkey = plan.get("review_key") or f"{game.id}:{cand.rung.segment}"
            is_qtr = cand.rung.segment != "game"
            max_sp = APOLLO_AUTO_Q_MAX_SPREAD_CENTS if is_qtr else APOLLO_AUTO_MAX_SPREAD_CENTS
            if live_ask is None or live_bid is None:
                self._vetoed[rkey] = time.monotonic() + 30
                self._skip(game, Skip("live_book_empty", f"Pass on {game.label}: live book empty", "Kalshi live orderbook had no active two-sided quote at order time."))
                return
            if cand.price - live_ask >= APOLLO_LIVE_BOOK_DROP_CENTS:
                self._vetoed[rkey] = time.monotonic() + 45
                self._skip(
                    game,
                    Skip(
                        "live_book_drop",
                        f"Pass on {game.label}: live ask dropped {cand.price}c -> {live_ask}c",
                        f"Live Kalshi orderbook ask plunged {cand.price - live_ask}c below the cached {cand.price}c quote — likely a live scoring burst. Skipping to avoid adverse selection.",
                    ),
                )
                return
            live_edge_c = cand.p_model * 100.0 - live_ask
            if (
                not (APOLLO_AUTO_MIN_ASK <= live_ask <= APOLLO_AUTO_MAX_ASK)
                or live_ask > cand.price + 1
                or (live_ask - live_bid) > max_sp
                or not (APOLLO_AUTO_MIN_EDGE_CENTS - 1e-9 <= live_edge_c <= APOLLO_AUTO_MAX_EDGE_CENTS + 1e-9)
            ):
                self._vetoed[rkey] = time.monotonic() + 30
                self._skip(
                    game,
                    Skip(
                        "live_book_moved",
                        f"Pass on {game.label}: live book moved ({live_bid}c/{live_ask}c)",
                        f"Live Kalshi quote ({live_bid}c bid / {live_ask}c ask, {live_edge_c:+.1f}c edge) no longer clears Autopilot gates.",
                    ),
                )
                return
            cand.rung.no_bid = live_bid
            cand.rung.no_ask = live_ask
            cand.price = live_ask
            cand.edge = live_edge_c / 100.0
        try:
            pos = await self.open_position(
                game, cand.rung, "under", plan["contracts"], cand.price,
                opened_by="agent",
                strategy_id="apollo_v2_auto" if is_apollo else Q4_UNDER,
                exit_profile=plan["profile"],
                arm=cand.arm,
                context=cand.context,
                memory_ids=memory_ids,
                watch=is_apollo and not game.simulated,
            )
        except TradeError as exc:
            self._skip(game, Skip("order_failed", f"{game.label}: order not placed", str(exc)))
            return
        self._last_skip.pop(game.id, None)
        if is_apollo:
            label = cand.context.get("market_label") or f"Under {cand.rung.strike:g}"
            proj_s = f"{cand.context['projection']:.1f}" if cand.context.get("projection") is not None else f"{cand.reference:g}"
            burst_s = f" · burst risk {cand.context['burst_prob']:.0%}" if cand.context.get("burst_prob") is not None else ""
            reviewer = plan.get("reviewer") or "GPT-5.6 Sol"
            rev_note = f" {reviewer}: {plan['claude_reason']}" if plan.get("claude_reason") else ""
            self.decide(
                "enter",
                f"Apollo Autopilot bought {game.label} {label} at {pos['entry_price']}c",
                f"At {cand.context.get('clock', game.clock)} ({game.away.abbr} {game.away.score}–{game.home.score} {game.home.abbr}), "
                f"Apollo v2 projects {proj_s} pts ({cand.buffer:+.1f} cushion) and rates {label} at {cand.p_model:.1%} "
                f"vs {pos['entry_price']}c ask ({cand.edge * 100:+.1f}c edge{burst_s}). "
                f"Quarter-Kelly stake: ${pos['cost']:,.2f} to win ${pos['max_profit']:,.2f}. "
                f"Apollo-gated Watch is ON (10s fast-wakeup).{rev_note}",
                game=game, ticker=cand.rung.ticker, confidence=cand.p_model,
                source="claude" if plan.get("claude_reason") else "model", memory_ids=memory_ids,
                data={
                    "market": label, "projection": proj_s, "cushion": f"{cand.buffer:+.1f} pts",
                    "price": f"{pos['entry_price']}c", "apollo": f"{cand.p_model:.1%}",
                    "edge": f"{cand.edge * 100:+.1f}c", "stake": f"${pos['cost']:,.2f}",
                    "to_win": f"${pos['max_profit']:,.2f}", "watch": "ON (10s)",
                },
            )
            return
        p = self.playbook.params(Q4_UNDER)
        prof = EXIT_PROFILES[plan["profile"]]
        record = (
            f"My record in this spot: {view['n']:.0f} {'simulated' if game.simulated else 'real'} trades averaging {view['mean_return']:+.1%}."
            if view["n"] else "No history in this spot yet, so going on the model and your playbook."
        )
        recalled = f" Kept in mind: {_clip(plan['memories'][0]['text'], 170)}" if plan["memories"] else ""
        claude = f" Claude: {plan['claude_reason']}" if plan.get("claude_reason") else ""
        self.decide(
            "enter",
            f"Bought {game.label} under {cand.rung.strike:g} at {pos['entry_price']}c",
            f"The {cand.reference_source} is {cand.reference:g} and the total is {game.total} with {game.q4_clock} left in "
            f"a {game.margin}-pt game. Under {cand.rung.strike:g} gives {cand.buffer:g} points of cushion: "
            f"${pos['cost']:,.2f} to win ${pos['max_profit']:,.2f}. Model says {cand.p_model:.1%} against a "
            f"{pos['entry_price']}% break-even ({cand.edge * 100:+.1f}% edge). {record} "
            f"Exit plan ({prof['label'].lower()}): sell if win chance drops under "
            f"{min(97, p['min_p_win'] + prof['p_shift']):g}% or the bid falls {p['stop_loss'] * prof['stop_mult']:g}c."
            f"{recalled}{claude}",
            game=game, ticker=cand.rung.ticker, confidence=view["p_win"],
            source="claude" if plan.get("claude_reason") else "model", memory_ids=memory_ids,
            data={
                "line": cand.reference, "strike": cand.rung.strike, "cushion": f"{cand.buffer:g} pts",
                "price": f"{pos['entry_price']}c", "model": f"{cand.p_model:.1%}", "edge": f"{cand.edge * 100:+.1f}%",
                "stake": f"${pos['cost']:,.0f}", "to_win": f"${pos['max_profit']:,.2f}", "exit": plan["profile"],
            },
        )

    # ------------------------------------------------------- watching your bets
    def set_watch(self, position_id: int, on: bool) -> dict[str, Any]:
        """Let the agent sell one of your bets if it goes badly wrong, or stop it doing so."""
        row = self.db.one("SELECT * FROM positions WHERE id=? AND status='open'", [position_id])
        if row is None:
            raise TradeError("That position is not open.")
        if row["opened_by"] != "user":
            raise TradeError("The agent already manages the bets it opened.")
        self.db.update("positions", row["id"], {"watch": bool(on)})
        self._watch_seen.pop(row["id"], None)
        self.watcher.forget(row["id"])
        game = self.by_id.get(row["game_id"])
        self.decide(
            "note", f"{'Watching' if on else 'Stopped watching'} your {row['game_label']} {self._label(row)}",
            WATCHING if on else NOT_WATCHING, game=game, ticker=row["ticker"], source="rules",
        )
        positions = self.positions_api()
        self.hub.emit("positions", positions)
        return next(p for p in positions if p["id"] == row["id"])

    async def _watch_user_bets(self) -> None:
        """Your watched bets: the trained ML Watch policy runs every tick (2s) on live NBA games to
        score Hold vs. Sell, wake Claude immediately on turnarounds, or execute directly when
        `ml_watch_autosell` is enabled (or when Claude is unavailable)."""
        from ..ml.predictor import get_predictor

        claude = bool(self.brain and getattr(self.brain, "nba_watch_available", self.brain.available))
        ml_autosell = bool(self.settings.get("ml_watch_autosell"))
        predictor = get_predictor()
        now = time.monotonic()
        for row in self.db.query("SELECT * FROM positions WHERE status='open' AND training=0 AND watch=1"):
            game = self.by_id.get(row["game_id"])
            rung = game.rung(row["ticker"]) if game else None
            if not game or not rung or game.state != "live":
                self._watch_seen.pop(row["id"], None)
                continue
            p_now = position_p_win(row["side"], rung)
            bid = rung.bid(row["side"])
            signal = watch_signal(entry_price=row["entry_price"], p_entry=row["p_win_entry"], p_now=p_now, bid=bid)

            # Live ML Watch trajectory scoring (runs in <0.2ms on live NBA games)
            ml_read: Optional[dict[str, Any]] = None
            ml_wake: Optional[str] = None
            if game.ml_pred is not None and bid is not None and not game.simulated:
                p_prev, p_3step, p_min = self.watcher.track_p(row["id"], p_now)
                ml_read = predictor.score_watch(
                    pred=game.ml_pred,
                    p_now=p_now,
                    p_entry=float(row["p_win_entry"] or row["entry_price"] / 100.0),
                    p_prev=p_prev,
                    p_3step=p_3step,
                    p_min=p_min,
                    bid_cents=bid,
                    segment=row["segment"],
                    kind=row["kind"],
                    side=row["side"],
                )
                st = self.watcher.states[row["id"]]
                st.ml_read = ml_read
                if ml_read is not None:
                    st.ml_streak = (st.ml_streak + 1) if ml_read["recommend_sell"] else 0
                    if now - st.last_snap_at >= 30.0:
                        st.last_snap_at = now
                        self.db.insert("watch_snapshots", {
                            "ts": now_iso(), "position_id": row["id"], "game_id": game.id,
                            "ticker": row["ticker"], "side": row["side"], "bid": bid,
                            "ask": rung.ask(row["side"]), "p_model": round(p_now, 4),
                            "ml_p_loss": ml_read["p_loss"], "ml_burst_prob": ml_read["burst_prob"],
                            "action": "sell_signal" if ml_read["recommend_sell"] else ("wake" if ml_read["wake_claude"] else "hold"),
                        })
                        if row.get("strategy_id") == "autonomous_brain":
                            self.telemetry.record_watch_point(
                                position_id=row["id"], game=game, rung=rung, ticker=row["ticker"],
                                side=row["side"], segment=row["segment"], kind=row["kind"],
                                strike=float(row["strike"]), is_open=True, p_win=p_now,
                                ml_read=ml_read, event="tick", now_mono=now,
                            )
                    if ml_read["wake_claude"]:
                        top_d = "; ".join(d["text"] for d in ml_read.get("drivers") or [])
                        z_tag = ml_read.get("zone") or "DANGER"
                        ml_wake = (
                            f"Apollo Watch [{z_tag}]: calibrated win chance is {ml_read['p_win']:.0%} vs {bid}c bid "
                            f"(sell advantage {ml_read['sell_advantage_cents']:+.1f}c, 3-min burst risk {ml_read['burst_prob']:.0%})"
                            + (f"; drivers: {top_d}." if top_d else ".")
                        )

            # Optional Direct ML Auto-Sell (zero latency, skips waiting on Claude when confirmed)
            if ml_autosell and ml_read and ml_read["recommend_sell"] and self.watcher.states[row["id"]].ml_streak >= ml_read["confirm_steps"]:
                try:
                    trade = await self.close_position(row["id"], reason="risk_exit")
                except TradeError as exc:
                    log.warning("apollo watch autosell failed for %s: %s", row["ticker"], exc)
                else:
                    if row["opened_by"] == "agent":
                        self._bucket_cooldown.add((row["game_id"], row["segment"]))
                    owner_word = "" if row["opened_by"] == "agent" else "your "
                    top_d = "; ".join(d["text"] for d in ml_read.get("drivers") or [])
                    self.decide(
                        "exit", f"Apollo Watch sold {owner_word}{row['game_label']} {self._label(row)} at {trade['exit_price']}c",
                        f"Apollo v2 rated win chance at {ml_read['p_win']:.0%} vs {bid}c bid "
                        f"({ml_read['bid_edge_cents']:+.1f}c over holding, burst risk {ml_read['burst_prob']:.0%}). "
                        f"{('Drivers: ' + top_d + '. ') if top_d else ''}{trade['pnl']:+,.2f} on the trade.",
                        game=game, ticker=row["ticker"], confidence=ml_read["p_loss"], source="model",
                        data={"apollo_win": f"{ml_read['p_win']:.0%}", "sold": f"{trade['exit_price']}c", "paid": f"{row['entry_price']}c"},
                    )
                    continue

            if claude and not game.simulated:
                where = f"Q{game.period}" if game.period <= 4 else "overtime"
                signature = f"{where}, risk {game.risk.level}"
                ml_gated = bool(row.get("strategy_id") == "autonomous_brain" and ml_read is not None)
                # Stale-feed / upward-rebound guard: never wake Watch right after a play that
                # moved Kalshi's bid UP before ESPN caught up (prevents selling rebounding winners).
                ctx_g = game.context or {}
                feed_stale = float(ctx_g.get("feed_stale_until") or 0.0) > time.time()
                bid_jump_up = int((ctx_g.get("bid_delta_30s") or {}).get(f"{row['ticker']}:{row['side']}", 0)) >= 5
                if ml_gated and (feed_stale or bid_jump_up):
                    continue
                urgent = bool(ml_read.get("wake_claude")) if ml_gated else bool(
                    (ml_read and (ml_read.get("recommend_sell") or ml_read.get("zone") == "DANGER")) or signal is not None
                )
                skip_routine = bool(ml_gated)
                why = self.watcher.why_now(
                    row["id"],
                    p_now=p_now,
                    signature=signature,
                    alarm=False if ml_gated else (signal is not None),
                    now=now,
                    ml_wake=ml_wake,
                    urgent=urgent,
                    skip_routine=skip_routine,
                    ml_gated=ml_gated,
                )
                if why:
                    self.watcher.start(
                        row["id"],
                        self._ask_about_bet(row["id"], why),
                        p_now=p_now,
                        signature=signature,
                        now=now,
                        urgent=urgent,
                    )
                if not self.watcher.failed(row["id"]):
                    self._watch_seen.pop(row["id"], None)
                    continue
            # The fixed rule (or ML fallback when Claude is unreachable): sell when trouble persists.
            if signal is None and not (ml_read and ml_read["recommend_sell"]):
                self._watch_seen.pop(row["id"], None)
                continue
            first = self._watch_seen.setdefault(row["id"], now)
            if now - first < WATCH_CONFIRM_S:
                continue  # wait to be sure it is not one bad quote
            if signal is not None:
                reason, why = signal
            else:
                reason = "risk_exit"
                why = f"ML Watch rated win chance at {ml_read['p_win']:.0%} against a {bid}c bid."
            try:
                trade = await self.close_position(row["id"], reason=reason)
            except TradeError as exc:
                log.warning("watch: could not sell %s: %s", row["ticker"], exc)
                continue
            if row["opened_by"] == "agent":
                self._bucket_cooldown.add((row["game_id"], row["segment"]))
            owner_word = "" if row["opened_by"] == "agent" else "your "
            self.decide(
                "exit", f"Sold {owner_word}{row['game_label']} {self._label(row)} at {trade['exit_price']}c",
                f"{why} Watch was watching this bet and sold to protect what was left: "
                f"{trade['pnl']:+,.2f} on the trade.",
                game=game, ticker=row["ticker"], confidence=0.8, source="rules",
                data={"entry": f"{row['entry_price']}c", "sold": f"{trade['exit_price']}c", "win_chance": f"{p_now:.0%}"},
            )

    def _watched_bet(self, row: dict[str, Any], game: Game, rung: Rung) -> dict[str, Any]:
        """The bet as Claude sees it when deciding whether to sell."""
        bid = rung.bid(row["side"])
        sell_now = None
        rt_fee_c = None
        if bid is not None:
            exit_fee = kalshi_fee(row["contracts"], bid)
            back = row["contracts"] * bid / 100.0 - exit_fee
            sell_now = {"bid_cents": bid, "you_get_back": round(back, 2), "profit_or_loss": round(back - row["cost"], 2)}
            if row["contracts"]:
                rt_fee_c = round((float(row.get("fees") or 0.0) + exit_fee) / float(row["contracts"]) * 100.0, 2)
        held_s = None
        try:
            opened_dt = datetime.fromisoformat(str(row["opened_at"]).replace("Z", "+00:00"))
            held_s = max(0, int((datetime.now(timezone.utc) - opened_dt).total_seconds()))
        except Exception:
            held_s = None
        return {
            "bet": self._label(row), "market": f"{rung.segment} {rung.kind}", "wins_if": self._wins_if(row, game),
            "contracts": row["contracts"], "paid_cents": row["entry_price"], "cost": row["cost"],
            "pays_if_it_wins": row["contracts"], "loses_if_wrong": row["cost"], "sell_now": sell_now,
            "held_seconds": held_s, "round_trip_fee_cents": rt_fee_c,
            "model_win_chance_now": round(position_p_win(row["side"], rung), 3),
            "model_win_chance_when_bought": row["p_win_entry"],
            "ml_watch_read": self.watcher.ml_note(row["id"]),
            "bought": (row["context"] or {}).get("when") or row["opened_at"],
        }

    @staticmethod
    def _wins_if(row: dict[str, Any], game: Game) -> str:
        seg = "the game" if row["segment"] == "game" else f"Q{row['segment'][1:]}"
        if row["kind"] == "spread":
            other = game.home.abbr if row["team"] == game.away.abbr else game.away.abbr
            if row["side"] == "over":
                return f"{row['team']} win {seg} by more than {row['strike']:g}"
            return f"{row['team']} do not win {seg} by more than {row['strike']:g} ({other} cover +{row['strike']:g})"
        return f"the total points in {seg} finish {'under' if row['side'] == 'under' else 'over'} {row['strike']:g}"

    async def _ask_about_bet(self, bet_id: int, why: str) -> None:
        row = self.db.one("SELECT * FROM positions WHERE id=? AND status='open'", [bet_id])
        game = self.by_id.get(row["game_id"]) if row else None
        rung = game.rung(row["ticker"]) if game else None
        if not row or not game or not rung:
            return
        is_autonomous = row.get("strategy_id") == "autonomous_brain"
        # For live autonomous positions, refresh the live orderbook bid BEFORE asking the Brain
        # so the Brain sees exact millisecond proceeds & calibrated Watch EV.
        if is_autonomous and row["mode"] == "live":
            live_bid, _ = await self._live_quote(row["ticker"], row["side"])
            if live_bid is not None:
                if row["side"] == "under":
                    rung.no_bid = live_bid
                else:
                    rung.yes_bid = live_bid
                if game.ml_pred is not None and not game.simulated:
                    from ..ml.predictor import get_predictor
                    p_now = position_p_win(row["side"], rung)
                    st = self.watcher.states.get(bet_id)
                    hist = st.p_history if st else []
                    p_prev = hist[-2] if len(hist) >= 2 else p_now
                    p_3step = hist[-4] if len(hist) >= 4 else (hist[0] if hist else p_now)
                    p_min = st.p_min if (st and st.p_min is not None) else p_now
                    fresh_ml = get_predictor().score_watch(
                        pred=game.ml_pred,
                        p_now=p_now,
                        p_entry=float(row["p_win_entry"] or row["entry_price"] / 100.0),
                        p_prev=p_prev,
                        p_3step=p_3step,
                        p_min=p_min,
                        bid_cents=live_bid,
                        segment=row["segment"],
                        kind=row["kind"],
                        side=row["side"],
                    )
                    if fresh_ml is not None and st is not None:
                        st.ml_read = fresh_ml

        pre_ask_bid = rung.bid(row["side"])
        verdict = await self.brain.review_watched(game.id, self._watched_bet(row, game, rung), why)
        row = self.db.one("SELECT * FROM positions WHERE id=? AND status='open'", [bet_id])
        game = self.by_id.get(row["game_id"]) if row else None
        rung = game.rung(row["ticker"]) if game else None
        if not row or not game or not rung:
            return  # sold or settled while Claude was thinking
        bid = rung.bid(row["side"])
        if verdict is not None:
            # Refresh millisecond-fresh live bid right before executing any live sell
            if verdict["action"] == "sell" and row["mode"] == "live":
                live_bid, _ = await self._live_quote(row["ticker"], row["side"])
                if live_bid is not None:
                    bid = live_bid
                    if row["side"] == "under":
                        rung.no_bid = live_bid
                    else:
                        rung.yes_bid = live_bid
                elif is_autonomous:
                    verdict = {**verdict, "action": "hold", "concern": "high",
                               "reason": f"{verdict['reason']} (No live bid on Kalshi book right now; holding.)"}
            # Abort stale-feed sell if live bid already crashed below the 35c Watch floor OR good news hit the court
            watch_ev = None
            if verdict["action"] == "sell" and is_autonomous and not game.simulated:
                if bid is None or bid < WATCH_MIN_EXIT_BID_CENTS:
                    watch_ev = "abort_floor"
                    verdict = {
                        **verdict,
                        "action": "hold",
                        "concern": "high",
                        "reason": f"{verdict['reason']} (Aborted sell: live bid {bid}c dropped below the {WATCH_MIN_EXIT_BID_CENTS}c Watch floor; holding.)",
                    }
            if verdict["action"] == "sell" and is_autonomous and not game.simulated:
                ctx_g = game.context or {}
                feed_stale = float(ctx_g.get("feed_stale_until") or 0.0) > time.time()
                bid_rebounded = (
                    (bid is not None and pre_ask_bid is not None and bid - pre_ask_bid >= 5)
                    or int((ctx_g.get("bid_delta_30s") or {}).get(f"{row['ticker']}:{row['side']}", 0)) >= 5
                )
                if feed_stale or bid_rebounded:
                    watch_ev = "abort_stale"
                    verdict = {
                        **verdict,
                        "action": "hold",
                        "concern": "high",
                        "reason": f"{verdict['reason']} (Aborted sell: Kalshi bid jumped or score feed is catching up.)",
                    }
            if is_autonomous and not game.simulated:
                self.telemetry.record_watch_point(
                    position_id=row["id"], game=game, rung=rung, ticker=row["ticker"],
                    side=row["side"], segment=row["segment"], kind=row["kind"],
                    strike=float(row["strike"]), is_open=True,
                    p_win=position_p_win(row["side"], rung),
                    ml_read=self.watcher.ml_note(bet_id),
                    event=watch_ev or verdict["action"],
                )

            if not is_autonomous:
                p_now = position_p_win(row["side"], rung)
                ml_read = self.watcher.ml_note(bet_id)
                if verdict["action"] == "sell" and row["mode"] == "live" and bid is not None and game.ml_pred is not None and not game.simulated:
                    from ..ml.predictor import get_predictor
                    st = self.watcher.states.get(bet_id)
                    hist = st.p_history if st else []
                    p_prev = hist[-2] if len(hist) >= 2 else p_now
                    p_3step = hist[-4] if len(hist) >= 4 else (hist[0] if hist else p_now)
                    p_min = st.p_min if (st and st.p_min is not None) else p_now
                    fresh_ml = get_predictor().score_watch(
                        pred=game.ml_pred,
                        p_now=p_now,
                        p_entry=float(row["p_win_entry"] or row["entry_price"] / 100.0),
                        p_prev=p_prev,
                        p_3step=p_3step,
                        p_min=p_min,
                        bid_cents=bid,
                        segment=row["segment"],
                        kind=row["kind"],
                        side=row["side"],
                    )
                    if fresh_ml is not None:
                        ml_read = fresh_ml
                        if st is not None:
                            st.ml_read = fresh_ml
                sig = watch_signal(entry_price=row["entry_price"], p_entry=row["p_win_entry"], p_now=p_now, bid=bid)
                p_ot = float(game.projection.p_ot) if game.projection else (float(game.ml_pred.p_ot) if game.ml_pred else 0.0)
                ot_emergency = bool(game.period == 4 and row["segment"] == "game" and p_ot >= AUTOPILOT_OT_OVERRIDE)
                is_autopilot = row["opened_by"] == "agent"
                if is_autopilot:
                    apollo_healthy = bool(
                        ml_read is not None
                        and not ml_read.get("recommend_sell")
                        and sig is None
                        and not ot_emergency
                    )
                else:
                    apollo_healthy = bool(
                        ml_read is not None
                        and not ml_read.get("recommend_sell")
                        and sig is None
                        and (
                            not ml_read.get("wake_claude")
                            or float(ml_read.get("p_win") or 0.0) >= HEALTHY_WIN_FLOOR
                        )
                    )
                late_winning = self._late_winning_under(game, row, ot_emergency=ot_emergency)
                verdict = checked(
                    verdict,
                    bid,
                    apollo_healthy=apollo_healthy,
                    apollo_p_win=ml_read["p_win"] if ml_read else None,
                    entry_price=row["entry_price"],
                    autopilot_under=(is_autopilot and row["side"] == "under"),
                    ot_emergency=ot_emergency,
                    late_winning=late_winning,
                )
        self.watcher.record(bet_id, verdict, now_iso())
        self.hub.emit("positions", self.positions_api())
        if verdict is None or not row["watch"]:
            return  # no answer (the rule covers it), or you switched watching off meanwhile
        label = f"{row['game_label']} {self._label(row)}"
        if verdict["action"] == "sell":
            watch_floor = WATCH_MIN_EXIT_BID_CENTS if (is_autonomous and not game.simulated) else None
            try:
                trade = await self.close_position(row["id"], reason="risk_exit", min_floor=watch_floor)
            except TradeError as exc:
                log.warning("watch: could not sell %s: %s", row["ticker"], exc)
                return
            if row["opened_by"] == "agent":
                self._bucket_cooldown.add((row["game_id"], row["segment"]))
            owner_word = "" if row["opened_by"] == "agent" else "your "
            self.decide(
                "exit", f"Sold {owner_word}{label} at {trade['exit_price']}c", f"{verdict['reason']} {trade['pnl']:+,.2f} on the trade.",
                game=game, ticker=row["ticker"], confidence=1 - verdict["win_chance"], source="claude",
                data={"its_read": f"{verdict['win_chance']:.0%}", "sold": f"{trade['exit_price']}c", "paid": f"{row['entry_price']}c"},
            )
        elif why != "Routine check." or verdict["concern"] == "high":
            owner_word = "" if row["opened_by"] == "agent" else "your "
            self.decide(
                "hold", f"Holding {owner_word}{label}", verdict["reason"],
                game=game, ticker=row["ticker"], confidence=verdict["win_chance"], source="claude",
                data={"its_read": f"{verdict['win_chance']:.0%}", "bid": f"{bid}c" if bid is not None else "none", "concern": verdict["concern"]},
            )

    # ------------------------------------------------------------ manual orders
    async def manual_order(self, ticker: str, side: str, contracts: int, price: int, watch: bool = False) -> dict[str, Any]:
        if side not in ("under", "over"):
            raise TradeError("Side must be 'under' or 'over'.")
        for game in self.games:
            rung = game.rung(ticker)
            if rung:
                pos = await self.open_position(
                    game, rung, side, int(contracts), int(price), opened_by="user",
                    context=self._manual_context(game, rung, side), watch=watch,
                )
                self.decide(
                    "note", f"You bought {game.label} {pos['label']} at {pos['entry_price']}c",
                    f"Your order. {WATCHING if watch else NOT_WATCHING}",
                    game=game, ticker=ticker, source="rules", confidence=pos["p_win"],
                    data={"contracts": pos["contracts"], "cost": f"${pos['cost']:,.2f}"},
                )
                return pos
        raise TradeError(f"No market with ticker {ticker}.")

    @staticmethod
    def _manual_context(game: Game, rung: Rung, side: str) -> dict[str, Any]:
        """What the game looked like when the user placed a trade, for the agent's memory."""
        ctx: dict[str, Any] = {
            "manual": True, "segment": rung.segment, "kind": rung.kind, "team": rung.team,
            "total": game.total, "margin": game.margin, "period": game.period,
            "model_p": round(position_p_win(side, rung), 4),
        }
        if game.state == "pre":
            ctx["when"] = "before tip-off"
        elif rung.segment == "game" and rung.kind == "spread":
            lead = f"{game.home.abbr} {game.home.score}-{game.away.score} {game.away.abbr}"
            ctx["when"] = f"Q{game.period} {game.clock}, {lead}" if game.period <= 4 else f"OT, {lead}"
        elif rung.segment == "game":
            ctx["when"] = f"Q{game.period} {game.clock}, total {game.total}" if game.period <= 4 else f"OT, total {game.total}"
        else:
            q = int(rung.segment[1])
            home_pts, away_pts = game.quarter_points(q)
            ctx["quarter_points"] = home_pts + away_pts
            ctx["when"] = (
                f"{game.clock} left in Q{q} with {home_pts + away_pts} scored in the quarter"
                if game.quarter_status(q) == "live" else f"before Q{q} started"
            )
        return ctx

    def learning_state(self) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT p_win_entry, strike, side, final_total, pnl, cost, exit_verdict, simulated, training "
            "FROM positions WHERE status='closed' AND segment='game' AND kind='total'"
        )
        real = [r for r in rows if not r["training"]]
        buckets = [(0.0, 0.85, "<85%"), (0.85, 0.90, "85-90%"), (0.90, 0.93, "90-93%"), (0.93, 0.96, "93-96%"), (0.96, 1.01, "96%+")]
        calibration = []
        for lo, hi, name in buckets:
            hits = [r for r in rows if r["final_total"] is not None and lo <= r["p_win_entry"] < hi]
            if hits:
                wins = sum(1 for r in hits if (r["final_total"] < r["strike"]) == (r["side"] == "under"))
                calibration.append({
                    "bucket": name, "n": len(hits),
                    "predicted": round(sum(r["p_win_entry"] for r in hits) / len(hits), 4),
                    "actual": round(wins / len(hits), 4),
                })
        wins = [r["pnl"] for r in real if r["pnl"] > 0]
        losses = [r["pnl"] for r in real if r["pnl"] <= 0]
        curve = self.db.query("SELECT ts, equity, book FROM equity WHERE book=? ORDER BY id DESC LIMIT 500", [self.book])
        return {
            "patterns": self._pattern_record(),
            "quarters": self.observer.summary(simulated=self.settings["data_source"] == "sim"),
            "arms": self.learner.arms(),
            "exit_arms": self.learner.exit_arms(),
            "calibration": calibration,
            "equity_curve": [{"ts": c["ts"], "equity": c["equity"], "simulated": c["book"] == "sim"} for c in reversed(curve)],
            "totals": {
                "trades": len(real),
                "win_rate": round(len(wins) / len(real), 4) if real else 0.0,
                "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
                "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
                "expectancy": round(sum(r["pnl"] for r in real) / len(real), 2) if real else 0.0,
                "exits_saved": sum(1 for r in real if r["exit_verdict"] == "saved"),
                "exits_shaken": sum(1 for r in real if r["exit_verdict"] == "shaken_out"),
                "sim_episodes": int(self.db.get("sim_episodes", 0)),
            },
        }

    def _pattern_record(self) -> list[dict[str, Any]]:
        """How trades went, yours and the agent's, grouped by what was happening when they were placed."""
        rows = self.db.query(
            "SELECT context, pnl, cost, opened_by FROM positions WHERE status='closed' AND training=0 AND simulated=?",
            [1 if self.settings["data_source"] == "sim" else 0],
        )
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            for key in (r["context"] or {}).get("patterns") or []:
                rec = out.setdefault(key, {"key": key, "label": PATTERN_LABELS.get(key, key), "trades": 0, "wins": 0,
                                           "pnl": 0.0, "yours": 0})
                rec["trades"] += 1
                rec["wins"] += r["pnl"] > 0
                rec["pnl"] = round(rec["pnl"] + r["pnl"], 2)
                rec["yours"] += r["opened_by"] == "user"
        base = {"key": "all", "label": "All trades", "trades": len(rows), "wins": sum(1 for r in rows if r["pnl"] > 0),
                "pnl": round(sum(r["pnl"] for r in rows), 2), "yours": sum(1 for r in rows if r["opened_by"] == "user")}
        return [base] + sorted(out.values(), key=lambda x: -x["trades"])

    async def aclose(self) -> None:
        self.telemetry.close()
        await self.feed.aclose()
        await self.kalshi.aclose()


def _sentence(text: str) -> str:
    """Start with a capital without lowering anything else (team codes stay upper case)."""
    return text[:1].upper() + text[1:]


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "…"
