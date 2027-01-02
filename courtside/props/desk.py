"""Props Desk: embeds the zero-LLM Surprise Starter trader inside the Courtside web app.

Mirrors `SoccerDesk`: runs its own background loop, shares `engine.kalshi` for paced
API access and shard funding, persists its ledger alongside `courtside.db` (so Render's
`/var/data` persistent disk keeps it across deploys), and exposes clean JSON for `/api/props`.

Independent toggle: `settings["enabled"]` can be turned ON even when the main NBA LLM
agent (`engine.settings["agent_enabled"]`) is PAUSED — $0/day OpenRouter spend!
Live orders only fire when BOTH `props.settings["enabled"] == True` AND
`engine.settings["trading_mode"] == "live"`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ..config import Config
from ..db import DB
from ..domain import now_iso
from ..kalshi.client import KalshiError, LocationError
from .live_trader import (
    PromoConfig,
    SurpriseStarterTrader,
    current_slate_ymd,
    detect_surprise_starters,
)

if TYPE_CHECKING:
    from ..agent.engine import Engine

log = logging.getLogger(__name__)

KV_KEY = "props_settings"

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,  # Safe default: user arms live trading explicitly from the Props tab
    "exec_mode": "hybrid",  # "hybrid" | "taker" | "maker"
    "include_reb": False,
    "stake_usd": 5.0,
    "max_per_player_usd": 10.0,
    "max_per_slate_usd": 50.0,
    "max_orders_per_slate": 12,
    "min_cash_buffer_usd": 50.0,
    "min_ask": 35,
    "max_ask": 74,
    "max_spread": 4,
}


class PropsDesk:
    def __init__(self, cfg: Config, db: DB, engine: "Engine"):
        self.cfg = cfg
        self.db = db
        self.engine = engine

        saved = db.get(KV_KEY) or {}
        self.settings: dict[str, Any] = {**DEFAULT_SETTINGS, **saved}
        self._lock = asyncio.Lock()

        ledger_path: Path | str = (
            ":memory:"
            if str(db.path) == ":memory:"
            else Path(db.path).with_name("surprise_starter.sqlite")
        )
        self.ledger_path = ledger_path
        self.trader = SurpriseStarterTrader(
            self._build_promo_cfg(),
            app_cfg=cfg,
            kalshi=engine.kalshi,
            owns_kalshi=False,
        )

        # Latest live board snapshot for the dashboard
        self.last_tick: Optional[str] = None
        self.last_error: Optional[str] = None
        self.slate_ymd: str = current_slate_ymd()
        self.games: list[dict[str, Any]] = []
        self.upcoming_triggers: list[dict[str, Any]] = []
        self.candidates: list[dict[str, Any]] = []
        self._near_tip: bool = False
        self._bootstrapped: bool = False

    def _is_live_armed(self) -> bool:
        return bool(self.settings.get("enabled")) and self.engine.settings.get("trading_mode") == "live"

    def _build_promo_cfg(self) -> PromoConfig:
        s = self.settings
        stats = ("pts", "tpm", "reb") if s.get("include_reb") else ("pts", "tpm")
        return PromoConfig(
            db_path=self.ledger_path if isinstance(self.ledger_path, Path) else Path(self.ledger_path),
            live=self._is_live_armed(),
            exec_mode=str(s.get("exec_mode") or "hybrid"),
            stats=stats,
            stake_usd=float(s.get("stake_usd", 5.0)),
            max_per_player_usd=float(s.get("max_per_player_usd", 10.0)),
            max_per_slate_usd=float(s.get("max_per_slate_usd", 50.0)),
            max_orders_per_slate=int(s.get("max_orders_per_slate", 12)),
            min_cash_buffer_usd=float(s.get("min_cash_buffer_usd", 50.0)),
            min_ask=int(s.get("min_ask", 35)),
            max_ask=int(s.get("max_ask", 74)),
            max_spread=int(s.get("max_spread", 4)),
        )

    def _sync_cfg(self) -> None:
        self.trader.cfg = self._build_promo_cfg()

    # ------------------------------------------------------------------ loop
    async def run(self) -> None:
        # Short initial delay so primary NBA/health startup finishes first
        await asyncio.sleep(2.0)
        while True:
            try:
                await self.scan_now()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                log.exception("props desk tick failed")
            has_resting = bool(self.trader.db.resting_orders(self.slate_ymd))
            wait_s = self.trader.cfg.poll_fast_s if (self._near_tip or has_resting) else self.trader.cfg.poll_idle_s
            await asyncio.sleep(wait_s)

    async def aclose(self) -> None:
        try:
            if self._is_live_armed():
                await self.trader.cancel_all_resting()
        except Exception:
            log.exception("props desk shutdown cancel failed")
        await self.trader.aclose()

    # --------------------------------------------------------------- actions
    async def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        for k, v in patch.items():
            if k in DEFAULT_SETTINGS and v is not None:
                self.settings[k] = v
        # Keep min_ask <= max_ask sane
        if int(self.settings["min_ask"]) > int(self.settings["max_ask"]):
            self.settings["min_ask"], self.settings["max_ask"] = self.settings["max_ask"], self.settings["min_ask"]
        self.db.set(KV_KEY, self.settings)
        self._sync_cfg()
        # If user turned off enabled while Maker orders were resting, cancel them safely
        if not self.settings["enabled"] and self.trader.db.resting_orders():
            await self.trader.cancel_all_resting()
        return self.board()

    async def scan_now(self) -> dict[str, Any]:
        async with self._lock:
            self._sync_cfg()
            today = current_slate_ymd()
            self.slate_ymd = today
            now_ts = int(time.time())

            try:
                if self.trader._history_slate != today:
                    await self.trader.bootstrap_espn_history(today)
                    self._bootstrapped = True

                # Fetch schedule + NBA lineups for UI visibility regardless of trade window
                espn_games, nba_games = await asyncio.gather(
                    self.trader.fetch_espn_scoreboard(today),
                    self.trader.fetch_nba_lineups(today),
                )
                nba_by_key = {g["game_key"]: g for g in nba_games}

                # Build clean game cards showing confirmed starter status
                game_cards: list[dict[str, Any]] = []
                for eg in sorted(espn_games, key=lambda x: x["start_ts"]):
                    ng = nba_by_key.get(eg["game_key"])
                    away_st = len((ng["teams"].get(eg["away"]) or {}).get("starters") or []) if ng else 0
                    home_st = len((ng["teams"].get(eg["home"]) or {}).get("starters") or []) if ng else 0
                    mins_to_tip = round((int(eg["start_ts"]) - now_ts) / 60.0, 1)
                    game_cards.append({
                        "espn_id": eg["espn_id"],
                        "game_key": eg["game_key"],
                        "away": eg["away"],
                        "home": eg["home"],
                        "start_ts": eg["start_ts"],
                        "mins_to_tip": mins_to_tip,
                        "state": eg["state"],
                        "nba_status": ng["game_status"] if ng else 0,
                        "away_confirmed": away_st,
                        "home_confirmed": home_st,
                        "lineups_confirmed": away_st >= 5 and home_st >= 5,
                    })
                self.games = game_cards

                # All confirmed surprise starters on tonight's pre-game slate (for visibility even if T-45m)
                self.upcoming_triggers = detect_surprise_starters(
                    nba_games, espn_games, self.trader._history, self.trader.cfg, now_ts=now_ts, ignore_window=True
                )

                # Run the strict trade/manage/settle tick (reusing fetched ESPN & NBA payloads)
                res = await self.trader.scan_and_trade_once(
                    slate_ymd=today,
                    ignore_window=False,
                    espn_games=espn_games,
                    nba_games=nba_games,
                )
                self.candidates = res["candidates"]
                self._near_tip = bool(res["near_tip"])
                self.last_tick = now_iso()
                self.last_error = None
            except LocationError as lex:
                self.last_error = str(lex)
                self.last_tick = now_iso()
            except KalshiError as kex:
                self.last_error = str(kex)
                self.last_tick = now_iso()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.last_tick = now_iso()
                log.exception("props scan_now error")

            return self.board()

    async def settle_now(self) -> dict[str, Any]:
        async with self._lock:
            self._sync_cfg()
            await self.trader.settle_finished_orders()
            return self.board()

    async def cancel_resting(self) -> dict[str, Any]:
        async with self._lock:
            self._sync_cfg()
            await self.trader.cancel_all_resting()
            return self.board()

    # ------------------------------------------------------------------ view
    def board(self) -> dict[str, Any]:
        today = self.slate_ymd or current_slate_ymd()
        slate_spent, slate_cnt, per_player = self.trader.db.slate_exposure(today)
        slate_sum = self.trader.db.summary(today)
        all_sum = self.trader.db.summary(None)
        armed = self._is_live_armed()
        trading_mode = self.engine.settings.get("trading_mode", "paper")

        return {
            "slate_ymd": today,
            "armed": armed,
            "trading_mode": trading_mode,
            "can_sign": self.engine.kalshi.can_sign,
            "bootstrapped": self._bootstrapped,
            "tracked_players": len(self.trader._history.get("by_name") or {}),
            "last_tick": self.last_tick,
            "last_error": self.last_error,
            "settings": dict(self.settings),
            "exposure": {
                "slate_spent_usd": slate_spent,
                "slate_cap_usd": float(self.settings["max_per_slate_usd"]),
                "slate_orders": slate_cnt,
                "max_orders": int(self.settings["max_orders_per_slate"]),
                "per_player": per_player,
            },
            "games": self.games,
            "triggers": self.upcoming_triggers,
            "candidates": self.candidates,
            "resting": self.trader.db.resting_orders(today),
            "today_summary": {k: v for k, v in slate_sum.items() if k != "orders"},
            "all_time_summary": {k: v for k, v in all_sum.items() if k != "orders"},
            "today_orders": list(reversed(slate_sum["orders"])),
            "recent_orders": list(reversed(all_sum["orders"][-100:])),
        }
