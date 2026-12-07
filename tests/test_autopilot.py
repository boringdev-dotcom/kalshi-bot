"""Apollo v2 + GPT-5.6 Sol Autopilot unit tests: Q4 benchmark band (86-96%, 82-90c, +3-10c),
2-tick ESPN-lag confirmation, Quarter-Kelly sizing, co-analyst confirmation, and Watch handoff."""

from __future__ import annotations

import asyncio
import time

from courtside.agent.engine import APOLLO_CONFIRM_S
from courtside.agent.policy import Skip, apollo_auto_stake, find_apollo_entries
from courtside.domain import Game, Projection, Rung, Team
from courtside.ml.predictor import NBAGamePred
from tests.test_core import make_engine


def _rung(ticker: str, seg: str, strike: float, ask: int, bid: int, p_under: float, vol: float = 200.0) -> Rung:
    return Rung(
        ticker=ticker, strike=strike, segment=seg, kind="total",
        no_ask=ask, no_bid=bid, yes_ask=100 - bid, yes_bid=100 - ask,
        p_under=p_under, volume=vol,
    )


def _live_game(
    *,
    period: int = 4,
    clock_seconds: float = 420.0,
    home_score: int = 92,
    away_score: int = 78,
    p_ot: float = 0.03,
    burst_prob: float = 0.14,
) -> Game:
    mins = int(clock_seconds // 60)
    secs = int(clock_seconds % 60)
    g = Game(
        id="nba-auto-1",
        home=Team(abbr="BOS", name="Celtics", score=home_score),
        away=Team(abbr="DET", name="Pistons", score=away_score),
        state="live",
        period=period,
        clock=f"{mins}:{secs:02d}",
        clock_seconds=clock_seconds,
        pregame_total=222.5,
        simulated=False,
        projection=Projection(mean=208.0, sd=8.5, p_ot=p_ot, pace=210.0),
        context={"ml_burst_prob": burst_prob, "ml_drivers": [{"text": "Slow 5-min pace (-2.4 pts)"}], "teams": []},
    )
    g.ml_pred = NBAGamePred(
        reg_rem_mean=36.0, reg_rem_sd=7.5, p_ot=p_ot, ot_mean=23.0, ot_sd=6.0,
        burst_prob=burst_prob, game_margin_mean=14.0, game_margin_sd=8.0,
        q_period=period, q_total_mean=52.0, q_total_sd=5.0, q_margin_mean=3.0, q_margin_sd=4.5,
    )
    return g


def test_apollo_auto_stake_quarter_kelly_and_caps():
    assert apollo_auto_stake(570.0, 78, 4.0, max_stake=50.0) == 22.8
    assert apollo_auto_stake(570.0, 84, 4.0, max_stake=50.0) == 31.35
    assert apollo_auto_stake(570.0, 89, 4.0, max_stake=50.0) == 37.05
    assert apollo_auto_stake(570.0, 89, 7.0, max_stake=35.0) == 35.0
    assert apollo_auto_stake(0.0, 84, 5.0, max_stake=35.0) == 0.0


def test_find_apollo_entries_locked_to_q4_benchmark_band():
    # 1. Q4 full-game Under (7:00 left, 89% @ 84c = +5c edge, liquid) qualifies!
    g = _live_game(period=4, clock_seconds=420.0)
    g.ladder = [
        _rung("FG-72C", "game", 216.5, ask=72, bid=69, p_under=0.80),      # 72c ask (< 82c) & 80% (< 86%) -> skipped!
        _rung("FG-LOWP", "game", 218.5, ask=82, bid=79, p_under=0.85),     # 85% (< 86% floor) -> skipped!
        _rung("FG-THIN", "game", 219.5, ask=86, bid=83, p_under=0.88),     # +2c edge (< +3c floor) -> skipped!
        _rung("FG-ILLIQ", "game", 220.5, ask=84, bid=81, p_under=0.90, vol=40.0),  # vol < 100 -> skipped!
        _rung("FG-WIDE", "game", 221.5, ask=85, bid=76, p_under=0.91),     # 9c spread > 6c -> skipped!
        _rung("FG-LAG", "game", 217.5, ask=82, bid=79, p_under=0.94),      # +12c > +10c lag cap -> skipped!
        _rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89),     # 89% @ 84c (+5c) -> VALID!
    ]
    found = find_apollo_entries(g)
    assert isinstance(found, list) and [c.rung.ticker for c in found] == ["FG-GOOD"]

    # 2. Q1, Q2, and Q3 quarter totals are strictly excluded from Autopilot (manual Show favs only)
    for period, secs in [(1, 360.0), (2, 210.0), (3, 360.0)]:
        gq = _live_game(period=period, clock_seconds=secs)
        gq.quarter_markets = {f"q{period}": {"total": [_rung(f"Q{period}-U58", f"q{period}", 58.5, ask=85, bid=82, p_under=0.90)]}}
        assert find_apollo_entries(gq) is None

    # 3. High 3-min burst risk (>= 25%) blocks fresh Q4 unders
    g_burst = _live_game(period=4, clock_seconds=420.0, burst_prob=0.28)
    g_burst.ladder = [_rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    skip = find_apollo_entries(g_burst)
    assert isinstance(skip, Skip) and skip.code == "high_burst"

    # 4. Stale-feed guard blocks fresh entries
    g_stale = _live_game(period=4, clock_seconds=420.0)
    g_stale.context["feed_stale_until"] = time.time() + 4.0
    g_stale.ladder = [_rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    skip_stale = find_apollo_entries(g_stale)
    assert isinstance(skip_stale, Skip) and skip_stale.code == "stale_feed"

    # 5. Tight Q4 with >=12% OT chance skips
    g_ot = _live_game(period=4, clock_seconds=420.0, home_score=90, away_score=89, p_ot=0.16)
    g_ot.ladder = [_rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    skip_ot = find_apollo_entries(g_ot)
    assert isinstance(skip_ot, Skip) and skip_ot.code == "close_game"


def test_apollo_autopilot_two_tick_lag_confirmation_and_watch_handoff():
    engine = make_engine()
    asyncio.run(engine.update_settings({
        "agent_enabled": True,
        "claude_review": True,
        "max_stake_per_trade": 35.0,
        "max_open_positions": 2,
        "max_total_exposure": 85.0,
    }))

    g = _live_game(period=4, clock_seconds=420.0)
    g.ladder = [_rung("FG-U222", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    engine.games, engine.by_id = [g], {g.id: g}

    verdicts = [{"approve": True, "size_multiplier": 1.0, "reason": "Slow pace and zero bonus fouls."}]

    class FakeSol:
        available = False
        nba_watch_available = True

        async def review_entry(self, game, plan, playbook):
            return verdicts.pop(0)

    engine.brain = FakeSol()

    async def run():
        # Tick 1: records candidate for 2-tick lag check, does NOT fire immediately!
        await engine._scan_entries()
        await asyncio.sleep(0.02)
        assert engine.positions_api() == []
        assert len(verdicts) == 1
        assert (g.id, "game") in engine._confirm_entry

        # If score changes while waiting (ESPN catching up), confirmation resets!
        g.home.score += 3
        await engine._scan_entries()
        await asyncio.sleep(0.02)
        assert engine.positions_api() == []

        # After APOLLO_CONFIRM_S with stable score & edge -> fires cleanly!
        ticker, tot, seen = engine._confirm_entry[(g.id, "game")]
        engine._confirm_entry[(g.id, "game")] = (ticker, tot, seen - APOLLO_CONFIRM_S - 0.5)
        await engine._scan_entries()
        await asyncio.sleep(0.05)

        positions = engine.positions_api()
        assert len(positions) == 1
        p = positions[0]
        assert p["ticker"] == "FG-U222"
        assert p["opened_by"] == "agent"
        assert p["strategy_id"] == "apollo_v2_auto"
        assert p["watch"] is True
        assert p["cost"] <= 35.01

        # Anti-stacking: scanning again does NOT open a second bet
        verdicts.append({"approve": True, "size_multiplier": 1.0, "reason": "Should never be called."})
        await engine._scan_entries()
        await asyncio.sleep(0.02)
        assert len(engine.positions_api()) == 1
        assert len(verdicts) == 1

        # Legacy _manage_exits ignores watch=True autopilot bets
        await engine._manage_exits()
        assert len(engine.positions_api()) == 1

    asyncio.run(run())


def test_apollo_autopilot_veto_blocks_entry_for_cooldown():
    engine = make_engine()
    asyncio.run(engine.update_settings({"agent_enabled": True, "claude_review": True, "max_stake_per_trade": 35.0}))
    g = _live_game(period=4, clock_seconds=420.0)
    g.ladder = [_rung("FG-U222", "game", 222.5, ask=85, bid=82, p_under=0.90)]
    engine.games, engine.by_id = [g], {g.id: g}

    calls = {"n": 0}

    class VetoSol:
        available = False
        nba_watch_available = True

        async def review_entry(self, game, plan, playbook):
            calls["n"] += 1
            return {"approve": False, "size_multiplier": 0.0, "reason": "Three straight 3-pointers in 40 seconds."}

    engine.brain = VetoSol()

    async def run():
        # Prime 2-tick confirmation
        await engine._scan_entries()
        ticker, tot, seen = engine._confirm_entry[(g.id, "game")]
        engine._confirm_entry[(g.id, "game")] = (ticker, tot, seen - APOLLO_CONFIRM_S - 0.5)
        await engine._scan_entries()
        await asyncio.sleep(0.05)
        assert engine.positions_api() == []
        assert calls["n"] == 1
        # Respects 90s veto cooldown
        await engine._scan_entries()
        await asyncio.sleep(0.02)
        assert calls["n"] == 1

    asyncio.run(run())


def test_agent_status_reflects_q4_apollo_window():
    engine = make_engine()
    asyncio.run(engine.update_settings({"agent_enabled": True}))
    g_q4 = _live_game(period=4, clock_seconds=420.0)  # Q4 7:00 -> inside Q4 window!
    g_q1 = _live_game(period=1, clock_seconds=360.0)  # Q1 6:00 -> manual only, not autopilot
    g_q1.id = "nba-auto-2"
    engine.games = [g_q1, g_q4]
    st = engine.agent_status()
    assert st["state"] == "watching"
    assert "Apollo scanning" in st["focus"] and "Q4 7:00" in st["focus"]

    g_q4.clock_seconds, g_q4.clock = 90.0, "1:30"
    st2 = engine.agent_status()
    assert st2["state"] == "idle"
    assert "Apollo buy window" in st2["focus"]
