"""The soccer desk: the board, orders by hand, positions, settlement.

Separate from the NBA engine: its own loop, its own positions table and its own
paper bankroll. It follows the site's trading mode (paper or live) and risk cap per
trade, and places live orders through the same Kalshi client.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Optional

from ..agent.policy import WATCH_CONFIRM_S, kalshi_fee, sell_floor, watch_signal
from ..agent.watch import BetWatcher, checked
from ..config import Config
from ..db import DB
from ..domain import now_iso
from ..kalshi.client import DUST, KalshiError
from ..kalshi.sync import SYNC_EVERY_S, outside_sales
from .context import run_of_play
from .domain import LEAGUE_BY_KEY, LEAGUES, Match, SMarket
from .feed import SoccerFeed

if TYPE_CHECKING:
    from ..agent.engine import Engine

log = logging.getLogger(__name__)




class SoccerTradeError(Exception):
    pass


def implied_line(markets: list[SMarket]) -> Optional[float]:
    """The goal total Kalshi's prices put at 50/50, interpolated between lines."""
    pts = sorted(
        (m.strike, (m.yes_bid + m.yes_ask) / 200.0)
        for m in markets if m.kind == "total" and m.strike is not None and m.yes_bid and m.yes_ask
    )
    for (lo_x, lo_p), (hi_x, hi_p) in zip(pts, pts[1:]):
        if lo_p >= 0.5 >= hi_p and lo_p != hi_p:
            return round(lo_x + (lo_p - 0.5) / (lo_p - hi_p) * (hi_x - lo_x), 2)
    return None


def market_dict(m: SMarket, match: Match) -> dict[str, Any]:
    return {
        "ticker": m.ticker, "segment": m.segment, "kind": m.kind, "outcome": m.outcome, "strike": m.strike,
        "yes_label": m.label("yes", match), "no_label": m.label("no", match),
        "yes_bid": m.yes_bid, "yes_ask": m.yes_ask, "no_bid": m.no_bid, "no_ask": m.no_ask,
        "volume": m.volume, "p_yes": m.p_yes, "result": m.result,
        "edge_yes": round(m.p_yes - m.yes_ask / 100.0, 4) if m.p_yes is not None and m.yes_ask else None,
        "edge_no": round((1 - m.p_yes) - m.no_ask / 100.0, 4) if m.p_yes is not None and m.no_ask else None,
    }


class SoccerDesk:
    def __init__(self, cfg: Config, db: DB, engine: "Engine"):
        self.cfg = cfg
        self.db = db
        self.engine = engine
        self.feed = SoccerFeed(engine.kalshi)
        self.matches: list[Match] = []
        self.by_id: dict[str, Match] = {}
        self.last_tick: Optional[str] = None
        self._last_sync = 0.0
        self._watch_seen: dict[int, float] = {}  # watched bet id -> when its trouble started (fixed rule)
        self.watcher = BetWatcher()  # Claude's looks at your watched bets

    @property
    def mode(self) -> str:
        return "live" if self.engine.settings["trading_mode"] == "live" else "paper"

    # --------------------------------------------------------------------- loop
    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("soccer tick failed")
            await asyncio.sleep(2.0)

    async def tick(self) -> None:
        self.matches = await self.feed.refresh()
        self.by_id = {m.id: m for m in self.matches}
        self._settle()
        await self._watch_bets()
        if self.mode == "live" and time.monotonic() - self._last_sync > SYNC_EVERY_S:
            self._last_sync = time.monotonic()
            try:
                await self.sync_with_kalshi()
            except KalshiError as exc:
                log.warning("soccer: Kalshi position sync failed: %s", exc)
        self.last_tick = now_iso()

    async def aclose(self) -> None:
        await self.feed.aclose()

    # ------------------------------------------------------------------- orders
    def _find(self, ticker: str) -> tuple[Match, SMarket]:
        for match in self.matches:
            market = match.market(ticker)
            if market:
                return match, market
        raise SoccerTradeError(f"No soccer market with ticker {ticker}.")

    async def order(self, ticker: str, side: str, contracts: int, price: int, watch: bool = False) -> dict[str, Any]:
        if side not in ("yes", "no"):
            raise SoccerTradeError("Side must be 'yes' or 'no'.")
        contracts, price = int(contracts), int(price)
        if contracts < 1 or not 1 <= price <= 99:
            raise SoccerTradeError("Pick at least one contract at a price between 1c and 99c.")
        match, market = self._find(ticker)
        if match.state == "final" or match.settles_yes(market) is not None:
            raise SoccerTradeError("That market is already decided.")
        stake = contracts * price / 100.0
        cap = float(self.engine.settings["max_stake_per_trade"])
        if stake > cap + 1e-6:
            raise SoccerTradeError(f"${stake:,.2f} is over your ${cap:,.0f} limit per trade (Settings).")
        mode = self.mode
        if mode == "live":
            if not self.engine.kalshi.can_sign:
                raise SoccerTradeError("Live trading needs Kalshi API keys on the server.")
            try:
                fill = await self.engine.kalshi.fill_order(ticker, "over" if side == "yes" else "under", "buy", contracts, price)
            except KalshiError as exc:
                raise SoccerTradeError(str(exc)) from exc
            if fill["filled"] <= 0:
                raise SoccerTradeError(f"Nobody on Kalshi was selling at {price}c or less, so nothing was bought.")
            filled, px = fill["filled"], round(fill["price"], 2)
            fees = fill["fees"] or kalshi_fee(filled, px)
        else:
            ask = market.ask(side)
            if ask is None:
                raise SoccerTradeError("No offer on that side right now.")
            if ask > price:
                raise SoccerTradeError(f"The price moved to {ask}c, above your {price}c limit.")
            filled, px, fees = contracts, ask, kalshi_fee(contracts, ask)
        p_yes = market.p_yes
        row = {
            "match_id": match.id, "match_label": match.label, "league": match.league, "ticker": ticker,
            "segment": market.segment, "kind": market.kind, "outcome": market.outcome, "strike": market.strike,
            "side": side, "label": market.label(side, match), "contracts": filled, "entry_price": px,
            "cost": round(filled * px / 100.0 + fees, 2), "fees": fees, "mode": mode, "status": "open",
            "p_entry": None if p_yes is None else round(p_yes if side == "yes" else 1 - p_yes, 4),
            "context": self._context(match), "opened_at": now_iso(), "watch": bool(watch),
        }
        row["id"] = self.db.insert("soccer_positions", row)
        short = round(contracts - filled, 2)
        if short > DUST:
            self.engine.hub.toast(
                "warn", f"Only {filled:g} of {contracts:g} bought: {match.label} {row['label']}",
                f"Kalshi ran out of sellers at {price}c or less. You hold {filled:g} at {px:.0f}c "
                f"(${row['cost']:,.2f}); the other {short:g} were not bought and nothing was spent on them.",
            )
        return {**self._position(row), "asked": contracts}

    async def close(self, position_id: int, reason: str = "sold") -> dict[str, Any]:
        row = self.db.one("SELECT * FROM soccer_positions WHERE id=? AND status='open'", [position_id])
        if row is None:
            raise SoccerTradeError("No open soccer position with that id.")
        match = self.by_id.get(row["match_id"])
        market = match.market(row["ticker"]) if match else None
        bid = market.bid(row["side"]) if market else None
        if bid is None:
            raise SoccerTradeError("No bid to sell into right now.")
        if row["mode"] == "live":
            floor = sell_floor(bid)
            order_side = "over" if row["side"] == "yes" else "under"
            try:
                fill = await self.engine.kalshi.fill_order(row["ticker"], order_side, "sell", row["contracts"], floor)
            except KalshiError as exc:
                raise SoccerTradeError(str(exc)) from exc
            sold = float(fill["filled"] or 0.0)
            avg_px = float(fill["price"] or 0.0)
            fees = float(fill["fees"] or 0.0)
            rem = float(row["contracts"]) - sold
            urgent_exit = reason in ("risk_exit", "stop_loss")
            if (urgent_exit or sold <= 0) and rem > DUST and bid >= 12:
                rescue_floor = max(5, min(floor - 3, int(round(bid * 0.70))))
                if rescue_floor < floor:
                    try:
                        fill2 = await self.engine.kalshi.fill_order(row["ticker"], order_side, "sell", rem, rescue_floor)
                    except KalshiError:
                        fill2 = {"filled": 0.0, "price": 0.0, "fees": 0.0}
                    f2 = float(fill2.get("filled") or 0.0)
                    if f2 > 0:
                        p2 = float(fill2.get("price") or 0.0)
                        avg_px = (sold * avg_px + f2 * p2) / (sold + f2)
                        sold += f2
                        fees += float(fill2.get("fees") or 0.0)
                        floor = rescue_floor
            if sold <= 0:
                raise SoccerTradeError(f"Nobody on Kalshi was buying at {floor}c or more, so nothing sold. All {row['contracts']:g} contracts are still yours.")
            px = round(avg_px, 2)
            fees = fees or kalshi_fee(sold, px)
        else:
            sold, px, fees = row["contracts"], bid, kalshi_fee(row["contracts"], bid)
        keep = round(row["contracts"] - sold, 2)
        if keep > DUST:
            row = self._split(row, sold)  # partly sold: the rest stays open (and watched, if it was)
        trade = self._finish(row, px, reason, fees)
        trade["left"] = keep if keep > DUST else 0
        if keep > DUST:
            self.engine.hub.toast(
                "warn", f"Only {sold:g} of {sold + keep:g} sold: {row['match_label']} {row['label']}",
                f"Kalshi ran out of buyers. {keep:g} contracts are still yours and still open in Courtside.",
            )
        return trade

    # ------------------------------------------------------- watching your bets
    def set_watch(self, position_id: int, on: bool) -> dict[str, Any]:
        """Let the agent sell this bet if it goes badly wrong, or stop it doing so."""
        row = self.db.one("SELECT * FROM soccer_positions WHERE id=? AND status='open'", [position_id])
        if row is None:
            raise SoccerTradeError("No open soccer position with that id.")
        self.db.update("soccer_positions", row["id"], {"watch": bool(on)})
        self._watch_seen.pop(row["id"], None)
        self.watcher.forget(row["id"])  # a fresh first look if it is switched back on
        return self._position({**row, "watch": bool(on)})

    @staticmethod
    def _goals_before_loss(row: dict[str, Any], match: Match) -> Optional[int]:
        """For a Soccer total Under (`side == 'no'`), how many more goals cause an instant 0c loss."""
        if row.get("kind") != "total" or row.get("side") != "no" or row.get("strike") is None:
            return None
        cur_goals = (
            match.home.half_score + match.away.half_score
            if (row.get("segment") == "1h" and match.period > 1)
            else match.home.score + match.away.score
        )
        return max(0, math.ceil(float(row["strike"])) - int(cur_goals))

    async def _watch_bets(self) -> None:
        """Watched bets: Claude reads the match and says sell or hold. The fixed rule only acts when
        Claude is not connected or its last look got no answer."""
        brain = self.engine.brain
        claude = bool(brain and brain.available)
        now = time.monotonic()
        rows = self.db.query("SELECT * FROM soccer_positions WHERE status='open' AND mode=? AND watch=1", [self.mode])
        for row in rows:
            match = self.by_id.get(row["match_id"])
            market = match.market(row["ticker"]) if match else None
            if not match or not market or match.state != "live":
                self._watch_seen.pop(row["id"], None)
                continue
            p_now = None if market.p_yes is None else (market.p_yes if row["side"] == "yes" else 1 - market.p_yes)
            signal = watch_signal(entry_price=row["entry_price"], p_entry=row["p_entry"], p_now=p_now, bid=market.bid(row["side"]))
            if claude:
                signature = (f"{match.home.short} {match.home.score}-{match.away.score} {match.away.short}, "
                             f"red cards {match.home.red_cards}-{match.away.red_cards}")
                gbl = self._goals_before_loss(row, match)
                prev_st = self.watcher.states.get(row["id"])
                score_changed = bool(prev_st and prev_st.signature and prev_st.signature != signature)
                cliff_wake = (
                    f"CRITICAL (1 goal from instant 0c loss): {row['label']} has only 1 goal of cushion left — "
                    f"one more shot drops the bid straight to 0c; weigh VAR stoppage time and attacking momentum."
                    if gbl == 1 else None
                )
                urgent = bool(signal is not None or score_changed or gbl == 1)
                why = self.watcher.why_now(
                    row["id"],
                    p_now=p_now,
                    signature=signature,
                    alarm=signal is not None,
                    now=now,
                    ml_wake=cliff_wake,
                    urgent=urgent,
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
            if signal is None:
                self._watch_seen.pop(row["id"], None)
                continue
            first = self._watch_seen.setdefault(row["id"], now)
            if now - first < WATCH_CONFIRM_S:
                continue  # wait to be sure it is not one bad quote
            await self._sell_watched(row, signal[0], signal[1])

    async def _ask_about_bet(self, bet_id: int, why: str) -> None:
        row = self.db.one("SELECT * FROM soccer_positions WHERE id=? AND status='open'", [bet_id])
        match = self.by_id.get(row["match_id"]) if row else None
        market = match.market(row["ticker"]) if match else None
        if not row or not match or not market:
            return
        bid = market.bid(row["side"])
        sell_now = None
        if bid is not None:
            back = row["contracts"] * bid / 100.0 - kalshi_fee(row["contracts"], bid)
            sell_now = {"bid_cents": bid, "you_get_back": round(back, 2), "profit_or_loss": round(back - row["cost"], 2)}
        p_now = None if market.p_yes is None else (market.p_yes if row["side"] == "yes" else 1 - market.p_yes)
        gbl = self._goals_before_loss(row, match)
        bet = {
            "bet": row["label"], "market": f"{'1st half' if row['segment'] == '1h' else 'full match'} {row['kind']}",
            "contracts": row["contracts"], "paid_cents": row["entry_price"], "cost": row["cost"],
            "pays_if_it_wins": row["contracts"], "loses_if_wrong": row["cost"], "sell_now": sell_now,
            "goals_model_win_chance_now": None if p_now is None else round(p_now, 3),
            "goals_model_win_chance_when_bought": row["p_entry"],
            "goals_before_instant_loss": gbl,
            "bought_at": f"{(row['context'] or {}).get('minute') or 'before kickoff'}, score then {(row['context'] or {}).get('score')}",
        }
        verdict = await self.engine.brain.review_watched(match.id, bet, why)
        row = self.db.one("SELECT * FROM soccer_positions WHERE id=? AND status='open'", [bet_id])
        if not row:
            return  # sold or settled while Claude was thinking
        bid = market.bid(row["side"])
        if verdict is not None:
            verdict = checked(verdict, bid)
        self.watcher.record(bet_id, verdict, now_iso())
        if verdict is None or not row["watch"] or verdict["action"] != "sell":
            return
        await self._sell_watched(row, "risk_exit", verdict["reason"])

    async def _sell_watched(self, row: dict[str, Any], reason: str, why: str) -> None:
        try:
            trade = await self.close(row["id"], reason=reason)
        except SoccerTradeError as exc:
            log.warning("soccer watch: could not sell %s: %s", row["ticker"], exc)
            return
        if not trade.get("left"):
            self._watch_seen.pop(row["id"], None)
            self.watcher.forget(row["id"])
        log.info("soccer watch: sold %s %s at %sc (%s)", row["match_label"], row["label"], trade["exit_price"], why)
        self.engine.hub.toast("warn", f"Agent sold {row['match_label']}: {row['label']}",
                              f"{why} {trade['pnl']:+,.2f} at {trade['exit_price']}c.")

    def _finish(self, row: dict[str, Any], exit_price: int, reason: str, exit_fees: float = 0.0) -> dict[str, Any]:
        pnl = round(row["contracts"] * exit_price / 100.0 - row["cost"] - exit_fees, 2)  # cost includes the entry fee
        fields = {"status": "closed", "exit_price": exit_price, "exit_reason": reason, "pnl": pnl,
                  "fees": round(row["fees"] + exit_fees, 2), "closed_at": now_iso()}
        self.db.update("soccer_positions", row["id"], fields)
        return self._trade({**row, **fields})

    async def sync_with_kalshi(self) -> list[dict[str, Any]]:
        """Close live positions you sold outside Courtside (on Kalshi's own app or site), at the
        prices Kalshi filled them. See `kalshi.sync`."""
        rows = self.db.query("SELECT * FROM soccer_positions WHERE status='open' AND mode='live'")
        closed: list[dict[str, Any]] = []
        for row, take, px, fees in await outside_sales(self.engine.kalshi, rows, "yes"):
            if take < row["contracts"] - DUST:
                row = self._split(row, take)
            closed.append(self._finish(row, px, "sold_on_kalshi", fees))
        for trade in closed:
            log.info("soccer: %s %s closed, sold on Kalshi at %sc", trade["match_label"], trade["label"], trade["exit_price"])
        return closed

    def _split(self, row: dict[str, Any], take: float) -> dict[str, Any]:
        """Carve `take` contracts off an open position into a row of their own; returns that row."""
        share = take / row["contracts"]
        part = {k: v for k, v in row.items() if k != "id"}
        part.update(contracts=take, cost=round(row["cost"] * share, 2), fees=round(row["fees"] * share, 2))
        part["id"] = self.db.insert("soccer_positions", part)
        self.db.update("soccer_positions", row["id"], {
            "contracts": round(row["contracts"] - take, 2),
            "cost": round(row["cost"] - part["cost"], 2),
            "fees": round(row["fees"] - part["fees"], 2),
        })
        return part

    def _settle(self) -> None:
        if not self.by_id:
            return
        for row in self.db.query("SELECT * FROM soccer_positions WHERE status='open'"):
            match = self.by_id.get(row["match_id"])
            if match is None:
                continue
            market = match.market(row["ticker"]) or SMarket(
                ticker=row["ticker"], segment=row["segment"], kind=row["kind"], outcome=row["outcome"], strike=row["strike"]
            )
            yes = match.settles_yes(market)
            if yes is None:
                continue
            won = yes == (row["side"] == "yes")
            self._finish(row, 100 if won else 0, "settled_win" if won else "settled_loss")

    @staticmethod
    def _context(match: Match) -> dict[str, Any]:
        """What the match looked like when the trade was placed."""
        return {
            "minute": match.clock or None, "state": match.state,
            "score": f"{match.home.score}-{match.away.score}",
            "red_cards": {"home": match.home.red_cards, "away": match.away.red_cards},
            "stats": match.stats, "projection": (match.projection or {}).get("match"),
        }

    # ------------------------------------------------------------- read models
    def _position(self, row: dict[str, Any]) -> dict[str, Any]:
        match = self.by_id.get(row["match_id"])
        market = match.market(row["ticker"]) if match else None
        bid = market.bid(row["side"]) if market else None
        mark = bid if bid is not None else row["entry_price"]
        p_yes = market.p_yes if market else None
        value = row["contracts"] * mark / 100.0
        return {
            "id": row["id"], "match_id": row["match_id"], "match_label": row["match_label"], "league": row["league"],
            "ticker": row["ticker"], "segment": row["segment"], "kind": row["kind"], "side": row["side"], "label": row["label"],
            "contracts": row["contracts"], "entry_price": row["entry_price"], "mark_price": mark, "cost": row["cost"],
            "value": round(value, 2), "pnl": round(value - row["cost"], 2),
            "max_profit": round(row["contracts"] - row["cost"], 2),
            "p_win": None if p_yes is None else round(p_yes if row["side"] == "yes" else 1 - p_yes, 4),
            "p_entry": row["p_entry"], "mode": row["mode"], "opened_at": row["opened_at"], "can_sell": bid is not None,
            "watch": bool(row.get("watch")),
            "watch_note": self.watcher.note(row["id"]) if row.get("watch") else None,
        }

    @staticmethod
    def _trade(row: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "match_id", "match_label", "league", "ticker", "segment", "kind", "side", "label", "contracts",
                "entry_price", "exit_price", "cost", "fees", "pnl", "exit_reason", "mode", "opened_at", "closed_at", "p_entry")
        return {k: row.get(k) for k in keys}

    def positions_api(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM soccer_positions WHERE status='open' AND mode=? ORDER BY id DESC", [self.mode])
        return [self._position(r) for r in rows]

    def trades_api(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM soccer_positions WHERE status='closed' AND mode=? ORDER BY closed_at DESC LIMIT ?", [self.mode, limit])
        return [self._trade(r) for r in rows]

    def account(self) -> dict[str, Any]:
        mode = self.mode
        closed = self.db.one(
            "SELECT COALESCE(SUM(pnl),0) pnl, COALESCE(SUM(pnl>0),0) wins, COALESCE(SUM(pnl<=0),0) losses "
            "FROM soccer_positions WHERE status='closed' AND mode=?", [mode],
        )
        open_rows = self.positions_api()
        exposure = sum(p["cost"] for p in open_rows)
        value = sum(p["value"] for p in open_rows)
        if mode == "live":
            cash = self.engine._live_balance["cash"]
        else:
            cash = self.cfg.paper_starting_cash + closed["pnl"] - exposure
        return {
            "mode": mode, "cash": round(cash, 2), "exposure": round(exposure, 2),
            "open_value": round(value, 2), "pnl_open": round(value - exposure, 2), "pnl_total": round(closed["pnl"], 2),
            "wins": int(closed["wins"]), "losses": int(closed["losses"]), "open_positions": len(open_rows),
            "paper_bankroll": self.cfg.paper_starting_cash,
        }

    def card(self, m: Match) -> dict[str, Any]:
        """One match for the board."""
        winner = {mk.outcome: market_dict(mk, m) for mk in m.markets if mk.segment == "match" and mk.kind == "winner"}
        side = lambda s: {"name": s.name, "short": s.short, "abbr": s.abbr, "color": s.color, "logo": s.logo,  # noqa: E731
                          "score": s.score, "half_score": s.half_score, "red_cards": s.red_cards}
        goals = [e for e in m.events if e["goal"]]
        return {
            "id": m.id, "league": m.league, "league_name": LEAGUE_BY_KEY[m.league].name, "label": m.label,
            "home": side(m.home), "away": side(m.away), "start_time": m.start_time, "state": m.state,
            "period": m.period, "minute": m.minute, "clock": m.clock, "status": m.status, "halftime": m.halftime,
            "winner": winner or None, "total_line": implied_line([x for x in m.markets if x.segment == "match"]),
            "projection": m.projection, "last_goal": goals[-1] if goals else None, "has_markets": bool(m.markets),
        }

    def detail(self, m: Match) -> dict[str, Any]:
        return {
            "match": self.card(m),
            "markets": [market_dict(x, m) for x in m.markets],
            "first_half_line": implied_line([x for x in m.markets if x.segment == "1h"]),
            "events": m.events, "stats": m.stats, "commentary": m.commentary[-80:],
            "prior": {"home_goals": m.lam_home, "away_goals": m.lam_away, "source": m.prior_source},
            "positions": [p for p in self.positions_api() if p["match_id"] == m.id],
            "account": self.account(),
        }

    def board(self) -> dict[str, Any]:
        return {
            "leagues": [{"key": lg.key, "name": lg.name} for lg in LEAGUES],
            "matches": [self.card(m) for m in self.matches],
            "account": self.account(),
            "positions": self.positions_api(),
            "feeds": self.feed.status,
            "updated_at": self.last_tick,
        }

    # ---------------------------------------------------------------- the agent
    def briefing(self, m: Match) -> dict[str, Any]:
        """Everything about one match, for Agent analysis."""
        by_name = lambda d: {(m.home.short if k == "home" else m.away.short): v for k, v in d.items()} or None  # noqa: E731
        return {
            "match": f"{m.home.name} (home) vs {m.away.name} (away)", "league": LEAGUE_BY_KEY[m.league].name,
            "state": m.state, "minute": m.clock, "status": m.status, "kickoff": m.start_time,
            "score": {m.home.short: m.home.score, m.away.short: m.away.score},
            "first_half_score": {m.home.short: m.home.half_score, m.away.short: m.away.half_score} if m.home.half_score is not None else None,
            "red_cards": {m.home.short: m.home.red_cards, m.away.short: m.away.red_cards},
            "stats": {k: {m.home.short: v.get("home"), m.away.short: v.get("away")} for k, v in m.stats.items()},
            "events": [f"{e['minute']} {({'home': m.home.short, 'away': m.away.short}).get(e['team'] or '', '')} {e['type']}: {e['text']}" for e in m.events],
            "run_of_play": run_of_play(m),
            "lineups": by_name(m.lineups),
            "players_who_did_something": by_name(m.players),
            "form_last_5": by_name(m.form),
            "league_table": by_name(m.table),
            "head_to_head": m.head_to_head,
            "pre_match_expected_goals": {m.home.short: m.lam_home, m.away.short: m.lam_away, "source": m.prior_source},
            "model_projection": m.projection,
            "kalshi_total_line": implied_line([x for x in m.markets if x.segment == "match"]),
            "kalshi_first_half_total_line": implied_line([x for x in m.markets if x.segment == "1h"]),
            "markets": [
                {"yes": x.label("yes", m), "yes_ask": x.yes_ask, "no": x.label("no", m), "no_ask": x.no_ask,
                 "model_p_yes": x.p_yes, "segment": x.segment, "kind": x.kind}
                for x in m.markets if x.yes_ask or x.no_ask
            ],
            "my_positions_here": [
                {k: p[k] for k in ("label", "contracts", "entry_price", "mark_price", "cost", "pnl", "p_win", "p_entry")}
                for p in self.positions_api() if p["match_id"] == m.id
            ],
            "soccer_record": self.account(),
        }

    def commentary_text(self, m: Match) -> str:
        return "\n".join(f"{c['minute'] or '-'} {c['text']}" for c in m.commentary)

    def find(self, query: str) -> Optional[Match]:
        q = query.lower().strip()
        return self.by_id.get(query) or next(
            (m for m in self.matches if q in m.label.lower() or q in f"{m.home.name} {m.away.name}".lower()), None
        )

