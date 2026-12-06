"""Apollo v2 + GPT-5.6 Sol Autopilot unit tests: timing windows, A+ filters, Quarter-Kelly sizing,
co-analyst confirmation, anti-stacking, and Apollo-gated Watch exit handoff."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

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
    # On $570 equity: 4% at 78c (~$22.80), 5.5% at 84c (~$31.35), 6.5% at 89c (~$37.05)
    assert apollo_auto_stake(570.0, 78, 4.0, max_stake=50.0) == 22.8
    assert apollo_auto_stake(570.0, 84, 4.0, max_stake=50.0) == 31.35
    assert apollo_auto_stake(570.0, 89, 4.0, max_stake=50.0) == 37.05
    # High edge (>= +6c) gets 1.15x boost, still clamped by max_stake_per_trade
    assert apollo_auto_stake(570.0, 78, 6.5, max_stake=50.0) == 26.22
    assert apollo_auto_stake(570.0, 89, 7.0, max_stake=35.0) == 35.0
    assert apollo_auto_stake(0.0, 80, 5.0, max_stake=35.0) == 0.0


def test_find_apollo_entries_windows_and_safety_gates():
    # 1. Q4 full-game Under (7:00 left, +5c edge, liquid) qualifies as Tier 1
    g = _live_game(period=4, clock_seconds=420.0)
    g.ladder = [
        _rung("FG-THIN", "game", 218.5, ask=86, bid=83, p_under=0.88),     # +2c edge (< +3c autopilot floor) -> skipped
        _rung("FG-ILLIQ", "game", 219.5, ask=82, bid=79, p_under=0.88, vol=40.0),  # vol < 100 -> skipped
        _rung("FG-WIDE", "game", 220.5, ask=84, bid=75, p_under=0.90),     # 9c spread > 6c -> skipped
        _rung("FG-LAG", "game", 217.5, ask=74, bid=71, p_under=0.90),      # +16c > 12c lag cap -> skipped
        _rung("FG-GOOD", "game", 221.5, ask=83, bid=80, p_under=0.88),     # +5c edge -> VALID!
    ]
    found = find_apollo_entries(g)
    assert isinstance(found, list) and [c.rung.ticker for c in found] == ["FG-GOOD"]

    # 2. High 3-min burst risk (>= 25%) blocks fresh unders
    g_burst = _live_game(period=4, clock_seconds=420.0, burst_prob=0.28)
    g_burst.ladder = [_rung("FG-GOOD", "game", 221.5, ask=83, bid=80, p_under=0.88)]
    skip = find_apollo_entries(g_burst)
    assert isinstance(skip, Skip) and skip.code == "high_burst"

    # 3. Stale-feed guard blocks fresh entries
    g_stale = _live_game(period=4, clock_seconds=420.0)
    g_stale.context["feed_stale_until"] = time.time() + 4.0
    g_stale.ladder = [_rung("FG-GOOD", "game", 221.5, ask=83, bid=80, p_under=0.88)]
    skip_stale = find_apollo_entries(g_stale)
    assert isinstance(skip_stale, Skip) and skip_stale.code == "stale_feed"

    # 4. Q2 starter-return window (5:30 left) returns None; after 4:30 (3:30 left) qualifies!
    g_q2_early = _live_game(period=2, clock_seconds=330.0)  # 5:30 left -> starter return wait!
    g_q2_early.quarter_markets = {"q2": {"total": [_rung("Q2-U58", "q2", 58.5, ask=82, bid=79, p_under=0.87)]}}
    assert find_apollo_entries(g_q2_early) is None

    g_q2_open = _live_game(period=2, clock_seconds=210.0)  # 3:30 left -> clean post-starter window!
    g_q2_open.quarter_markets = {"q2": {"total": [_rung("Q2-U58", "q2", 58.5, ask=82, bid=79, p_under=0.87)]}}
    found_q2 = find_apollo_entries(g_q2_open)
    assert isinstance(found_q2, list) and [c.rung.ticker for c in found_q2] == ["Q2-U58"]

    # 5. Tight Q4 with >=12% OT chance skips
    g_ot = _live_game(period=4, clock_seconds=420.0, home_score=90, away_score=89, p_ot=0.16)
    g_ot.ladder = [_rung("FG-GOOD", "game", 221.5, ask=83, bid=80, p_under=0.88)]
    skip_ot = find_apollo_entries(g_ot)
    assert isinstance(skip_ot, Skip) and skip_ot.code == "close_game"


def test_apollo_autopilot_entry_review_antistacking_and_watch_handoff():
    engine = make_engine()
    asyncio.run(engine.update_settings({
        "agent_enabled": True,
        "claude_review": True,
        "max_stake_per_trade": 35.0,
        "max_open_positions": 2,
        "max_total_exposure": 85.0,
    }))

    g = _live_game(period=1, clock_seconds=360.0)  # Q1 6:00 -> Tier 2 window
    g.quarter_markets = {
        "q1": {"total": [_rung("Q1-U59", "q1", 59.5, ask=80, bid=77, p_under=0.85)]},
    }
    engine.games, engine.by_id = [g], {g.id: g}

    # Fake co-analyst (GPT-5.6 Sol) that approves first, then checks Watch
    verdicts = [{"approve": True, "size_multiplier": 1.0, "reason": "Slow pace and zero bonus fouls."}]

    class FakeSol:
        available = False
        nba_watch_available = True

        async def review_entry(self, game, plan, playbook):
            return verdicts.pop(0)

    engine.brain = FakeSol()

    async def run():
        await engine._scan_entries()
        # Let the scheduled _review_then_enter task finish
        await asyncio.sleep(0.05)
        positions = engine.positions_api()
        assert len(positions) == 1
        p = positions[0]
        assert p["ticker"] == "Q1-U59"
        assert p["opened_by"] == "agent"
        assert p["strategy_id"] == "apollo_v2_auto"
        assert p["watch"] is True  # Apollo-gated Watch auto-enabled!
        assert p["cost"] <= 35.01

        # Second scan in the same (game, q1) bucket must NOT stack another bet
        verdicts.append({"approve": True, "size_multiplier": 1.0, "reason": "Should never be called."})
        await engine._scan_entries()
        await asyncio.sleep(0.05)
        assert len(engine.positions_api()) == 1
        assert len(verdicts) == 1  # never called again

        # Legacy _manage_exits ignores watch=True autopilot bets (Apollo Watch owns exits!)
        await engine._manage_exits()
        assert len(engine.positions_api()) == 1

    asyncio.run(run())


def test_apollo_autopilot_veto_blocks_entry_for_cooldown():
    engine = make_engine()
    asyncio.run(engine.update_settings({"agent_enabled": True, "claude_review": True, "max_stake_per_trade": 35.0}))
    g = _live_game(period=3, clock_seconds=360.0)
    g.quarter_markets = {"q3": {"total": [_rung("Q3-U60", "q3", 60.5, ask=82, bid=79, p_under=0.87)]}}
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
        await engine._scan_entries()
        await asyncio.sleep(0.05)
        assert engine.positions_api() == []
        assert calls["n"] == 1
        # Immediately re-scanning respects the 90s veto cooldown
        await engine._scan_entries()
        await asyncio.sleep(0.05)
        assert calls["n"] == 1

    asyncio.run(run())


def test_agent_status_reflects_apollo_quarter_windows():
    engine = make_engine()
    asyncio.run(engine.update_settings({"agent_enabled": True}))
    # Q1 6:00 live game is inside Apollo window -> status says watching + scanning it
    g_mil = _live_game(period=1, clock_seconds=360.0)
    g_hou = _live_game(period=4, clock_seconds=90.0)  # Q4 1:30 -> past window
    g_hou.id = "nba-auto-2"
    engine.games = [g_hou, g_mil]
    st = engine.agent_status()
    assert st["state"] == "watching"
    assert "Apollo scanning" in st["focus"] and "Q1 6:00" in st["focus"]

    # Between windows (Q1 10:00 + Q4 1:30) -> shows waiting for next Apollo buy window, not "fourth quarter"
    g_mil.clock_seconds, g_mil.clock = 600.0, "10:00"
    st2 = engine.agent_status()
    assert st2["state"] == "idle"
    assert "Apollo buy window" in st2["focus"] and "Q1 10:00" in st2["focus"]
