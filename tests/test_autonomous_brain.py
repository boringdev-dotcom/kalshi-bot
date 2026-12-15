"""Unit tests for Apollo v3 probability calibration and Fully Autonomous Brain trading (zero strategy if/else)."""

from __future__ import annotations

import asyncio
import json
import time

import numpy as np

from courtside.agent.brain import Brain
from courtside.domain import Game, Projection, Rung, Team
from courtside.ml.predictor import NBAGamePred, NBAPredictor
from tests.test_core import make_engine


def _game_with_board() -> Game:
    g = Game(
        id="nba-brain-1",
        home=Team(abbr="BOS", name="Celtics", score=54, quarters=[28, 26]),
        away=Team(abbr="NYK", name="Knicks", score=50, quarters=[24, 26]),
        state="live",
        period=2,
        clock="5:30",
        clock_seconds=330.0,
        pregame_total=224.5,
        simulated=False,
        projection=Projection(mean=218.0, sd=9.0, p_ot=0.04, pace=216.0),
        context={"ml_model": "Apollo v3", "ml_burst_prob": 0.18, "ml_drivers": [{"text": "Fast 5-min pace (+2.1 pts)"}], "teams": []},
    )
    g.ml_pred = NBAGamePred(
        reg_rem_mean=114.0, reg_rem_sd=9.0, p_ot=0.04, ot_mean=23.0, ot_sd=6.0,
        burst_prob=0.18, game_margin_mean=4.0, game_margin_sd=8.0,
        q_period=2, q_total_mean=61.0, q_total_sd=4.5, q_margin_mean=1.0, q_margin_sd=4.0,
    )
    g.ladder = [
        Rung(ticker="KXNBATOTAL-BOSNYK-225", strike=225.5, segment="game", kind="total",
             no_ask=76, no_bid=74, yes_ask=26, yes_bid=24, p_under=0.81, volume=500.0),
    ]
    g.quarter_markets = {
        "q2": {
            "total": [
                # Notice: Q2 5:30 (previously blocked by hardcoded Q2 4:30 rule!), Over at 66c (previously blocked by Under-only & 82-90c rules!)
                Rung(ticker="KXNBA2QTOTAL-BOSNYK-58", strike=58.5, segment="q2", kind="total",
                     no_ask=36, no_bid=34, yes_ask=66, yes_bid=64, p_under=0.25, volume=400.0),
            ],
            "spread": [],
        }
    }
    return g


def test_apollo_v3_calibration_reduces_tail_overconfidence_and_stays_monotonic(tmp_path):
    # Create a tiny synthetic calibration.json matching real tail overconfidence (a < 1.0)
    cal = {
        "version": "apollo_v3",
        "families": {
            "game_total": {"a": 0.80, "b": -0.05, "w_iso": 0.0, "iso_x": [], "iso_y": []},
            "q_total": {"a": 0.85, "b": 0.0, "w_iso": 0.0, "iso_x": [], "iso_y": []},
        },
    }
    (tmp_path / "calibration.json").write_text(json.dumps(cal))
    pred = NBAPredictor(artifacts_dir=tmp_path)
    pred.calibration = cal["families"]

    p92 = pred.calibrate_prob("game_total", 0.92)
    p85 = pred.calibrate_prob("game_total", 0.85)
    p50 = pred.calibrate_prob("game_total", 0.50)
    # Tail overconfidence (0.92) is pulled down realistically while staying strictly monotonic!
    assert 0.84 < p92 < 0.91
    assert p50 < p85 < p92
    # Missing family gracefully returns raw probability unchanged
    assert pred.calibrate_prob("unknown_family", 0.87) == 0.87


def test_brain_live_board_exposes_overs_and_unders_across_all_quarters_with_net_ev():
    engine = make_engine()
    brain = Brain(engine.cfg, engine)
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}

    board = brain._live_board_markets(g)
    keys = {(m["ticker"], m["side"]) for m in board}
    assert ("KXNBA2QTOTAL-BOSNYK-58", "over") in keys
    assert ("KXNBATOTAL-BOSNYK-225", "under") in keys
    q2_over = next(m for m in board if m["ticker"] == "KXNBA2QTOTAL-BOSNYK-58" and m["side"] == "over")
    assert q2_over["apollo_p_win"] == 0.75
    assert q2_over["ask_cents"] == 66
    assert q2_over["net_ev_cents"] > 7.0  # 75 - 66 - ~1.57 fee = +7.43c net EV!


def test_autonomous_brain_trades_any_market_side_price_without_strategy_if_else():
    engine = make_engine()
    asyncio.run(engine.update_settings({
        "agent_enabled": True,
        "claude_review": True,
        "max_stake_per_trade": 20.0,
        "max_open_positions": 3,
        "max_total_exposure": 100.0,
    }))
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}

    class FakeAutonomousBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            # Picks Q2 5:30 OVER at 66c with $35 requested -> engine clamps to $20 hard safety cap, zero strategy veto!
            return {
                "action": "buy",
                "ticker": "KXNBA2QTOTAL-BOSNYK-58",
                "side": "over",
                "stake_dollars": 35.0,
                "confidence": 0.76,
                "reasoning": "Fast Q2 tempo with starters returning and +7.4c net EV on Over 58.5.",
                "_markets": {
                    "KXNBA2QTOTAL-BOSNYK-58:over": {
                        "ask_cents": 66, "apollo_p_win": 0.75, "net_ev_cents": 7.43
                    }
                },
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = FakeAutonomousBrain()

    async def run():
        await engine._scan_entries()
        await asyncio.sleep(0.05)

    asyncio.run(run())
    positions = engine.positions_api()
    assert len(positions) == 1
    p = positions[0]
    assert p["ticker"] == "KXNBA2QTOTAL-BOSNYK-58"
    assert p["side"] == "over"
    assert p["entry_price"] == 66
    assert p["strategy_id"] == "autonomous_brain"
    assert p["watch"] is True
    assert p["cost"] <= 20.01  # hard account safety cap enforced!
    engine._acted_at = 0.0
    assert "Autonomous Brain watching" in engine.agent_status()["focus"]


def test_autonomous_brain_watch_executes_sell_directly_without_python_overrides():
    from courtside.agent.watch import WatchState

    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}
    rung = g.quarter_markets["q2"]["total"][0]
    pos = asyncio.run(
        engine.open_position(
            g, rung, "over", 10, 66,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    # Even at bid=70c (> 65c old floor) and recommend_sell=False, Autonomous Brain's sell verdict executes directly!
    rung.yes_bid = 70
    st = engine.watcher.states.setdefault(pos["id"], WatchState())
    st.ml_read = {"p_win": 0.75, "p_loss": 0.25, "hold_ev_cents": 75.0, "sell_ev_cents": 68.5, "sell_advantage_cents": -6.5, "wake_claude": False, "recommend_sell": False}

    class DirectSellBrain:
        available = True
        nba_watch_available = True

        async def review_watched(self, game_id, bet, why):
            return {"action": "sell", "win_chance": 0.55, "concern": "high", "reason": "Star PG just left with injury; locking 70c bid."}

    engine.brain = DirectSellBrain()
    asyncio.run(engine._ask_about_bet(pos["id"], "Routine check."))
    assert engine.positions_api() == []
    assert engine.trades_api()[0]["exit_price"] == 70


def test_autonomous_scan_skips_when_score_moves_during_llm_call():
    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}

    class SlowScoreMoveBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            # Score changes while the LLM is thinking -> must abort stale thesis!
            game.away.score += 3
            return {
                "action": "buy",
                "ticker": "KXNBA2QTOTAL-GSWCLE-56",
                "side": "over",
                "stake_dollars": 15.0,
                "confidence": 0.72,
                "reasoning": "Q2 Over 55.5 looked good before the 3-pointer.",
                "_markets": {"KXNBA2QTOTAL-GSWCLE-56:over": {"ask_cents": 66, "apollo_p_win": 0.72, "net_ev_cents": 4.4}},
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = SlowScoreMoveBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert engine.positions_api() == []


def test_autonomous_scan_skips_when_ask_drops_adversely_in_paper_mode():
    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}
    rung = g.quarter_markets["q2"]["total"][0]

    class AdverseDropBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            # Ask collapses from 66c to 36c while LLM was thinking -> must skip adverse fill!
            rung.yes_ask = 36
            rung.yes_bid = 34
            return {
                "action": "buy",
                "ticker": "KXNBA2QTOTAL-GSWCLE-56",
                "side": "over",
                "stake_dollars": 15.0,
                "confidence": 0.72,
                "reasoning": "Thought ask was 66c.",
                "_markets": {"KXNBA2QTOTAL-GSWCLE-56:over": {"ask_cents": 66, "apollo_p_win": 0.72, "net_ev_cents": 4.4}},
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = AdverseDropBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert engine.positions_api() == []


def test_autonomous_open_seeds_watcher_no_instant_first_look():
    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}
    rung = g.quarter_markets["q2"]["total"][0]
    pos = asyncio.run(
        engine.open_position(
            g, rung, "over", 10, 66,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    # 2 seconds later with unchanged state, Watch must NOT wake up for a redundant "First look"!
    why = engine.watcher.why_now(
        pos["id"],
        p_now=pos["p_win_entry"],
        signature=f"Q{g.period}, risk {g.risk.level}",
        alarm=False,
        now=time.monotonic() + 2.0,
    )
    assert why is None


def test_autonomous_scan_skips_when_feed_stale():
    engine = make_engine()
    g = _game_with_board()
    g.context["feed_stale_until"] = time.time() + 10.0
    g.context["feed_stale_reason"] = "Kalshi dropped -8c while ESPN score is catching up"
    engine.games, engine.by_id = [g], {g.id: g}
    called = []

    class TrackingBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            called.append(game.id)
            return {"action": "pass", "ticker": "", "side": "under", "stake_dollars": 0, "confidence": 0.5, "reasoning": "pass"}

    engine.brain = TrackingBrain()
    asyncio.run(engine._scan_entries())
    assert called == []


def test_autonomous_exit_sets_ticker_cooldown():
    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}
    rung = g.quarter_markets["q2"]["total"][0]
    pos = asyncio.run(
        engine.open_position(
            g, rung, "over", 10, 66,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    asyncio.run(engine.close_position(pos["id"], reason="risk_exit"))
    assert engine._ticker_cooldown.get(rung.ticker, 0.0) > time.monotonic()

    class RebuyBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            return {
                "action": "buy",
                "ticker": rung.ticker,
                "side": "over",
                "stake_dollars": 12.0,
                "confidence": 0.72,
                "reasoning": "Re-enter same ticker immediately.",
                "_markets": {f"{rung.ticker}:over": {"ask_cents": 66, "apollo_p_win": 0.72, "net_ev_cents": 4.4}},
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = RebuyBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert engine.positions_api() == []


def test_live_quote_ignores_fractional_dust_levels():
    engine = make_engine()

    class DustKalshi:
        async def orderbook(self, ticker):
            return {
                "yes": [(81.0, 0.01), (48.0, 250.0)],
                "no": [(55.0, 0.01), (50.0, 300.0)],
            }

    engine.kalshi = DustKalshi()
    # Buying "under" (NO): bid comes from NO (50c, skipping 0.01 @ 55c); ask = 100 - YES best >=1.0 = 100 - 48 = 52c
    bid, ask = asyncio.run(engine._live_quote("KXNBATOTAL-TEST", "under"))
    assert bid == 50
    assert ask == 52


def test_score_watch_no_false_alarm_on_sub55_entry():
    from courtside.ml.predictor import get_predictor

    pred_model = get_predictor()
    if not pred_model.available:
        return
    g = _game_with_board()
    pred = g.ml_pred
    pred.feat = np.zeros(len(pred_model.gbdt_meta.get("feature_names") or [0] * 60), dtype=np.float32)
    # Fresh 38c entry (p_entry=0.40, p_now=0.40, bid=36c) must NOT immediately scream wake_claude!
    res = pred_model.score_watch(
        pred=pred,
        p_now=0.40,
        p_entry=0.40,
        p_prev=0.40,
        p_3step=0.40,
        p_min=0.40,
        bid_cents=36,
        segment="q2",
        kind="total",
        side="over",
    )
    assert res is not None
    assert res["wake_claude"] is False
    assert res["recommend_sell"] is False
