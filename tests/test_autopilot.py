"""Apollo v2 + GPT-5.6 Sol Autopilot unit tests: high-conviction Q1-Q4 band (86-96%, 82-90c, +3-10c),
strict quarter liquidity (vol>=200, spread<=5c), Q2 starter-return block, 2-tick lag confirmation,
0.75x quarter Quarter-Kelly sizing, co-analyst confirmation, and Watch handoff."""

from __future__ import annotations

import asyncio
import time

from courtside.agent.engine import APOLLO_CONFIRM_S
from courtside.agent.policy import Skip, apollo_auto_stake, find_apollo_entries
from courtside.domain import Game, Projection, Rung, Team
from courtside.ml.predictor import NBAGamePred
from tests.test_core import make_engine


def _rung(ticker: str, seg: str, strike: float, ask: int, bid: int, p_under: float, vol: float = 250.0) -> Rung:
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


def test_apollo_auto_stake_quarter_kelly_and_quarter_scaling():
    assert apollo_auto_stake(570.0, 84, 4.0, max_stake=50.0) == 31.35
    assert apollo_auto_stake(570.0, 89, 4.0, max_stake=50.0) == 37.05
    assert apollo_auto_stake(570.0, 89, 7.0, max_stake=35.0) == 35.0
    # Quarter bets automatically scale to 0.75x of full-game Quarter-Kelly
    assert apollo_auto_stake(570.0, 84, 4.0, max_stake=50.0, is_quarter=True) == 23.51
    assert apollo_auto_stake(0.0, 84, 5.0, max_stake=35.0) == 0.0


def test_find_apollo_entries_all_quarters_with_strict_high_conviction_gates():
    # 1. Q4 full-game Under (7:00 left, 89% @ 84c = +5c edge) beats Q4 quarter total in tier priority
    g = _live_game(period=4, clock_seconds=420.0)
    g.ladder = [
        _rung("FG-72C", "game", 216.5, ask=72, bid=69, p_under=0.80),      # 72c ask (<82c) -> skipped!
        _rung("FG-LOWP", "game", 218.5, ask=82, bid=79, p_under=0.85),     # 85% (<86%) -> skipped!
        _rung("FG-THIN", "game", 219.5, ask=86, bid=83, p_under=0.88),     # +2c (<+3c) -> skipped!
        _rung("FG-ILLIQ", "game", 220.5, ask=84, bid=81, p_under=0.90, vol=40.0),  # vol < 100 -> skipped!
        _rung("FG-WIDE", "game", 221.5, ask=85, bid=76, p_under=0.91),     # 9c spread -> skipped!
        _rung("FG-LAG", "game", 217.5, ask=82, bid=79, p_under=0.94),      # +12c > +10c lag cap -> skipped!
        _rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89),     # Tier 1 VALID!
    ]
    g.quarter_markets = {
        "q4": {"total": [_rung("Q4-GOOD", "q4", 58.5, ask=84, bid=80, p_under=0.91, vol=300.0)]},  # Tier 4 VALID!
    }
    found = find_apollo_entries(g)
    assert isinstance(found, list) and [c.rung.ticker for c in found] == ["FG-GOOD", "Q4-GOOD"]

    # 2. Q1 & Q3 qualify ONLY with 82-90c ask, >=86% Apollo, vol>=200, spread<=5c
    for period in (1, 3):
        gq = _live_game(period=period, clock_seconds=360.0)  # 6:00 left
        gq.quarter_markets = {
            f"q{period}": {
                "total": [
                    _rung("Q-72C", f"q{period}", 56.5, ask=72, bid=69, p_under=0.80, vol=500.0),      # 72c -> blocked!
                    _rung("Q-LOWVOL", f"q{period}", 58.5, ask=85, bid=82, p_under=0.90, vol=150.0),   # vol<200 -> blocked!
                    _rung("Q-WIDESP", f"q{period}", 59.5, ask=86, bid=80, p_under=0.91, vol=300.0),   # 6c spread > 5c -> blocked!
                    _rung("Q-GOOD", f"q{period}", 60.5, ask=85, bid=81, p_under=0.90, vol=250.0),     # VALID!
                ]
            }
        }
        res_q = find_apollo_entries(gq)
        assert isinstance(res_q, list) and [c.rung.ticker for c in res_q] == ["Q-GOOD"]

    # 3. Q2 blocks starter-return window (5:30 left), allows clean post-4:30 (3:30 left)
    g_q2_early = _live_game(period=2, clock_seconds=330.0)
    g_q2_early.quarter_markets = {"q2": {"total": [_rung("Q2-U58", "q2", 58.5, ask=85, bid=82, p_under=0.90, vol=300.0)]}}
    assert find_apollo_entries(g_q2_early) is None

    g_q2_open = _live_game(period=2, clock_seconds=210.0)
    g_q2_open.quarter_markets = {"q2": {"total": [_rung("Q2-U58", "q2", 58.5, ask=85, bid=82, p_under=0.90, vol=300.0)]}}
    res_q2 = find_apollo_entries(g_q2_open)
    assert isinstance(res_q2, list) and [c.rung.ticker for c in res_q2] == ["Q2-U58"]

    # 4. Burst risk >= 25% and stale-feed guard block all quarters
    g_burst = _live_game(period=1, clock_seconds=360.0, burst_prob=0.28)
    g_burst.quarter_markets = {"q1": {"total": [_rung("Q1-U60", "q1", 60.5, ask=85, bid=82, p_under=0.90, vol=300.0)]}}
    skip = find_apollo_entries(g_burst)
    assert isinstance(skip, Skip) and skip.code == "high_burst"

    g_stale = _live_game(period=4, clock_seconds=420.0)
    g_stale.context["feed_stale_until"] = time.time() + 4.0
    g_stale.ladder = [_rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    skip_stale = find_apollo_entries(g_stale)
    assert isinstance(skip_stale, Skip) and skip_stale.code == "stale_feed"

    # 5. Tight Q4 game (margin <= 7 or p_ot >= 8%) is blocked across the ENTIRE Q4 10:00-5:00 window (e.g. 8:00 left)
    g_tight_early_q4 = _live_game(period=4, clock_seconds=480.0, home_score=95, away_score=90, p_ot=0.06)
    g_tight_early_q4.ladder = [_rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    skip_tight = find_apollo_entries(g_tight_early_q4)
    assert isinstance(skip_tight, Skip) and skip_tight.code == "close_game"

    g_ot_q4 = _live_game(period=4, clock_seconds=480.0, home_score=100, away_score=90, p_ot=0.09)
    g_ot_q4.ladder = [_rung("FG-GOOD", "game", 222.5, ask=84, bid=81, p_under=0.89)]
    skip_ot = find_apollo_entries(g_ot_q4)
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
    g.quarter_markets = {"q4": {"total": [_rung("Q4-U58", "q4", 58.5, ask=85, bid=82, p_under=0.90, vol=300.0)]}}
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

        # After APOLLO_CONFIRM_S with stable score & edge -> fires Tier 1 (FG-U222) cleanly!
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

        # Anti-stacking: holding Q4 full-game blocks BOTH another full-game AND correlated Q4 quarter total!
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
    g = _live_game(period=3, clock_seconds=360.0)
    g.quarter_markets = {"q3": {"total": [_rung("Q3-U60", "q3", 60.5, ask=85, bid=82, p_under=0.90, vol=300.0)]}}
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
        ticker, tot, seen = engine._confirm_entry[(g.id, "q3")]
        engine._confirm_entry[(g.id, "q3")] = (ticker, tot, seen - APOLLO_CONFIRM_S - 0.5)
        await engine._scan_entries()
        await asyncio.sleep(0.05)
        assert engine.positions_api() == []
        assert calls["n"] == 1
        await engine._scan_entries()
        await asyncio.sleep(0.02)
        assert calls["n"] == 1

    asyncio.run(run())


def test_agent_status_reflects_all_quarter_apollo_windows():
    engine = make_engine()
    asyncio.run(engine.update_settings({"agent_enabled": True}))
    g_q1 = _live_game(period=1, clock_seconds=360.0)  # Q1 6:00 -> inside Q1 window!
    g_q4 = _live_game(period=4, clock_seconds=90.0)   # Q4 1:30 -> past window
    g_q4.id = "nba-auto-2"
    engine.games = [g_q4, g_q1]
    st = engine.agent_status()
    assert st["state"] == "watching"
    assert "Apollo scanning" in st["focus"] and "Q1 6:00" in st["focus"]

    g_q1.clock_seconds, g_q1.clock = 600.0, "10:00"
    st2 = engine.agent_status()
    assert st2["state"] == "idle"
    assert "Apollo buy window" in st2["focus"] and "Q1 10:00" in st2["focus"]


def test_predictor_state_cache_avoids_redundant_inference():
    from courtside.ml.predictor import NBAPredictor

    pred = NBAPredictor()
    if not pred.available:
        return
    g = _live_game(period=4, clock_seconds=420.0, home_score=118, away_score=100, p_ot=0.005, burst_prob=0.10)
    g.plays = [
        {"period": 1, "clock": "10:00", "team": "BOS", "text": "BOS 2pt", "away": 0, "home": 2, "points": 2, "kind": "Layup", "shooting": True, "pts_att": 2}
    ] * 8
    p1 = pred.predict_game(g)
    p2 = pred.predict_game(g)
    assert p1 is p2  # instant cache hit when state hasn't changed!
    g.home.score += 2
    p3 = pred.predict_game(g)
    assert p3 is not p1  # invalidated immediately on score change!


def test_apollo_live_orderbook_aborts_adverse_selection_drop():
    engine = make_engine()
    engine.settings["trading_mode"] = "live"
    engine.settings["data_source"] = "live"
    g = _live_game(period=1, clock_seconds=360.0)
    r = _rung("KXNBA1Q-ATLPOR-65", "q1", 64.5, ask=82, bid=79, p_under=0.88, vol=300.0)
    g.quarter_markets = {"q1": {"total": [r]}}
    engine.games, engine.by_id = [g], {g.id: g}

    found = find_apollo_entries(g)
    assert isinstance(found, list) and len(found) == 1
    cand = found[0]
    plan = {
        "apollo": True,
        "review_key": f"{g.id}:q1",
        "ticker": r.ticker,
        "cand": cand,
        "view": {"n": 0},
        "contracts": 10,
        "cost": 8.35,
        "profile": "balanced",
        "memories": [],
        "tags": [],
    }

    # ATL@POR pattern: cached ask was 82c, but live Kalshi orderbook plunged to 72c (yes_bid=28c) during layup barrage!
    filled_calls = []

    async def fake_orderbook_drop(ticker):
        return {"no": [(70.0, 50.0)], "yes": [(28.0, 50.0)]}  # live no_ask = 100 - 28 = 72c (-10c drop!)

    async def fake_fill(*args, **kwargs):
        filled_calls.append(args)
        return {"filled": 10, "price": 82.0, "fees": 0.10}

    engine.kalshi.orderbook = fake_orderbook_drop
    engine.kalshi.fill_order = fake_fill

    asyncio.run(engine._enter(g, plan))
    assert filled_calls == []  # aborted before hitting Kalshi!
    assert engine.positions_api() == []
    assert f"{g.id}:q1" in engine._vetoed

    # When live orderbook stays stable at 83c (yes_bid=17c, no_bid=80c, spread=3c, edge=+5c) -> fills cleanly at 83c!
    async def fake_orderbook_ok(ticker):
        return {"no": [(80.0, 50.0)], "yes": [(17.0, 50.0)]}  # live no_ask = 83c

    engine.kalshi.orderbook = fake_orderbook_ok
    asyncio.run(engine._enter(g, plan))
    assert len(filled_calls) == 1
    assert filled_calls[0][4] == 83  # live ask passed as limit!
    assert len(engine.positions_api()) == 1
