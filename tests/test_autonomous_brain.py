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
        Rung(ticker="KXNBATOTAL-BOSNYK-235", strike=235.5, segment="game", kind="total",
             no_ask=85, no_bid=83, yes_ask=17, yes_bid=15, p_under=0.90, volume=500.0),
        Rung(ticker="KXNBATOTAL-BOSNYK-225", strike=225.5, segment="game", kind="total",
             no_ask=76, no_bid=74, yes_ask=26, yes_bid=24, p_under=0.81, volume=500.0),
    ]
    g.quarter_markets = {
        "q2": {
            "total": [
                # Notice: Q2 5:30 Over in 80-95c band (84c ask, Apollo 89% -> SAFE zone + positive EV!)
                Rung(ticker="KXNBA2QTOTAL-BOSNYK-52", strike=52.5, segment="q2", kind="total",
                     no_ask=18, no_bid=16, yes_ask=84, yes_bid=82, p_under=0.11, volume=400.0),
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


def test_brain_live_board_exposes_80_to_95c_overs_and_unders_with_safe_zone():
    engine = make_engine()
    brain = Brain(engine.cfg, engine)
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}

    # In Q2 (period <= 2), active Quarter markets are shown while Full-Game markets stay held back until Q3+!
    board_q2 = brain._live_board_markets(g)
    keys_q2 = {(m["ticker"], m["side"]) for m in board_q2}
    assert ("KXNBA2QTOTAL-BOSNYK-52", "over") in keys_q2
    assert ("KXNBATOTAL-BOSNYK-235", "under") not in keys_q2
    q2_over = next(m for m in board_q2 if m["ticker"] == "KXNBA2QTOTAL-BOSNYK-52" and m["side"] == "over")
    assert q2_over["apollo_p_win"] == 0.89
    assert q2_over["ask_cents"] == 84
    assert q2_over["zone"] == "SAFE"
    assert q2_over["net_ev_cents"] > 3.5  # 89 - 84 - ~0.94 fee = +4.06c net EV!

    # In Q3+, Full-Game 80-95c markets unlock (while 76c lines remain outside the 80-95c owner band).
    # FG Spread YES is excluded (Q4 garbage-time backdoor covers), while FG Spread NO and QTR Spread YES stay active.
    g.period = 3
    g.spreads = [
        Rung(ticker="KXNBASPREAD-BOSNYK-BOS8", strike=8.5, segment="game", kind="spread", team="BOS", other_team="NYK",
             yes_ask=85, yes_bid=83, no_ask=17, no_bid=15, p_under=0.11, volume=500.0),
        Rung(ticker="KXNBASPREAD-BOSNYK-NYK6", strike=6.5, segment="game", kind="spread", team="NYK", other_team="BOS",
             no_ask=86, no_bid=84, yes_ask=16, yes_bid=14, p_under=0.90, volume=500.0),
    ]
    g.quarter_markets["q3"] = {
        "total": [
            Rung(ticker="KXNBA3QTOTAL-BOSNYK-54", strike=54.5, segment="q3", kind="total",
                 no_ask=18, no_bid=16, yes_ask=84, yes_bid=82, p_under=0.11, volume=400.0),
        ],
        "spread": [
            Rung(ticker="KXNBA3QSPREAD-BOSNYK-BOS3", strike=3.5, segment="q3", kind="spread", team="BOS", other_team="NYK",
                 yes_ask=84, yes_bid=82, no_ask=18, no_bid=16, p_under=0.11, volume=400.0),
        ],
    }
    board_q3 = brain._live_board_markets(g)
    keys_q3 = {(m["ticker"], m["side"]) for m in board_q3}
    assert ("KXNBATOTAL-BOSNYK-235", "under") in keys_q3
    assert ("KXNBATOTAL-BOSNYK-225", "under") not in keys_q3
    assert ("KXNBASPREAD-BOSNYK-BOS8", "over") not in keys_q3  # FG Spread YES filtered out
    assert ("KXNBASPREAD-BOSNYK-NYK6", "under") in keys_q3     # FG Spread NO kept
    assert ("KXNBA3QSPREAD-BOSNYK-BOS3", "over") in keys_q3    # QTR Spread YES kept
    assert ("KXNBA3QTOTAL-BOSNYK-54", "over") in keys_q3       # QTR Total OVER kept

    # Final-75s Over dribble-out guard: Q4 Over with 33s left MUST be stamped DANGER!
    g.period = 4
    g.clock = "0:33"
    g.clock_seconds = 33.0
    q4_over_rung = Rung(
        ticker="KXNBA4QTOTAL-BOSNYK-56", strike=56.5, segment="q4", kind="total",
        no_ask=15, no_bid=13, yes_ask=87, yes_bid=85, p_under=0.10, volume=400.0,
    )
    zone, sigs = brain._assess_zone(g, q4_over_rung, "over", 0.90)
    assert zone == "DANGER"
    assert any("dribble-out" in s for s in sigs)

    # Close-Q4 intentional-foul spread guard: 4-pt game with 3:00 left on tight +5.5 spread MUST be DANGER!
    g.clock = "3:00"
    g.clock_seconds = 180.0
    q4_tight_spread = Rung(
        ticker="KXNBASPREAD-BOSNYK-BOS5", strike=5.5, segment="game", kind="spread", team="BOS", other_team="NYK",
        no_ask=85, no_bid=83, yes_ask=17, yes_bid=15, p_under=0.88, volume=400.0,
    )
    z_sp, sigs_sp = brain._assess_zone(g, q4_tight_spread, "under", 0.88)
    assert z_sp == "DANGER"
    assert any("intentional-foul" in s for s in sigs_sp)


def test_autonomous_brain_trades_80_to_95c_over_and_allows_stacking_on_same_game():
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

    picks = iter([
        {
            "action": "buy",
            "ticker": "KXNBA2QTOTAL-BOSNYK-52",
            "side": "over",
            "stake_dollars": 35.0,
            "confidence": 0.89,
            "reasoning": "Fast Q2 tempo with SAFE zone +4.1c net EV on Over 52.5.",
            "_markets": {"KXNBA2QTOTAL-BOSNYK-52:over": {"ask_cents": 84, "apollo_p_win": 0.89, "net_ev_cents": 4.06}},
            "_memory_ids": [],
            "_reviewer": "GPT-5.6 Sol",
        },
        {
            "action": "buy",
            "ticker": "KXNBATOTAL-BOSNYK-235",
            "side": "under",
            "stake_dollars": 15.0,
            "confidence": 0.90,
            "reasoning": "Stacking full-game SAFE zone Under 235.5 at 85c on the same game.",
            "_markets": {"KXNBATOTAL-BOSNYK-235:under": {"ask_cents": 85, "apollo_p_win": 0.90, "net_ev_cents": 4.11}},
            "_memory_ids": [],
            "_reviewer": "GPT-5.6 Sol",
        },
    ])

    class FakeAutonomousBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            return next(picks)

    engine.brain = FakeAutonomousBrain()

    async def run():
        await engine._scan_entries()
        await asyncio.sleep(0.05)
        engine._brain_scan_state.pop(g.id, None)
        await engine._scan_entries()
        await asyncio.sleep(0.05)

    asyncio.run(run())
    positions = engine.positions_api()
    assert len(positions) == 2
    by_tk = {p["ticker"]: p for p in positions}
    assert by_tk["KXNBA2QTOTAL-BOSNYK-52"]["side"] == "over"
    assert by_tk["KXNBA2QTOTAL-BOSNYK-52"]["entry_price"] == 84
    assert by_tk["KXNBA2QTOTAL-BOSNYK-52"]["cost"] <= 20.01  # hard account safety cap enforced!
    assert by_tk["KXNBATOTAL-BOSNYK-235"]["side"] == "under"
    assert by_tk["KXNBATOTAL-BOSNYK-235"]["entry_price"] == 85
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
            g, rung, "over", 10, 84,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    # Even at bid=70c and recommend_sell=False, Autonomous Brain's sell verdict executes directly!
    rung.yes_bid = 70
    st = engine.watcher.states.setdefault(pos["id"], WatchState())
    st.ml_read = {"zone": "DANGER", "p_win": 0.65, "p_loss": 0.35, "hold_ev_cents": 65.0, "sell_ev_cents": 68.5, "sell_advantage_cents": 3.5, "wake_claude": True, "recommend_sell": False}

    class DirectSellBrain:
        available = True
        nba_watch_available = True

        async def review_watched(self, game_id, bet, why):
            return {"action": "sell", "win_chance": 0.55, "concern": "high", "reason": "Scoring stalled into DANGER zone; locking 70c bid."}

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
                "ticker": "KXNBA2QTOTAL-BOSNYK-52",
                "side": "over",
                "stake_dollars": 15.0,
                "confidence": 0.89,
                "reasoning": "Q2 Over 52.5 looked good before the 3-pointer.",
                "_markets": {"KXNBA2QTOTAL-BOSNYK-52:over": {"ask_cents": 84, "apollo_p_win": 0.89, "net_ev_cents": 4.0}},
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
            # Ask collapses from 84c to 72c while LLM was thinking -> must skip adverse fill!
            rung.yes_ask = 72
            rung.yes_bid = 70
            return {
                "action": "buy",
                "ticker": "KXNBA2QTOTAL-BOSNYK-52",
                "side": "over",
                "stake_dollars": 15.0,
                "confidence": 0.89,
                "reasoning": "Thought ask was 84c.",
                "_markets": {"KXNBA2QTOTAL-BOSNYK-52:over": {"ask_cents": 84, "apollo_p_win": 0.89, "net_ev_cents": 4.0}},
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
            g, rung, "over", 10, 84,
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
    # Even 5 minutes later, if ml_gated=True and quarter/risk flips, hardcoded alarm fires,
    # or win chance plunges >=22% WITHOUT Apollo firing ml_wake, stay silent ($0 tokens)!
    why_safe = engine.watcher.why_now(
        pos["id"],
        p_now=pos["p_win_entry"] - 0.25,
        signature="Q3, risk high",
        alarm=True,
        now=time.monotonic() + 300.0,
        skip_routine=True,
        ml_gated=True,
    )
    assert why_safe is None
    # The moment Apollo itself flags DANGER (ml_wake), Watch wakes immediately!
    why_danger = engine.watcher.why_now(
        pos["id"],
        p_now=pos["p_win_entry"] - 0.22,
        signature="Q3, risk high",
        alarm=False,
        now=time.monotonic() + 300.0,
        ml_wake="Apollo Watch [DANGER]",
        urgent=True,
        skip_routine=True,
        ml_gated=True,
    )
    assert why_danger is not None and "DANGER" in why_danger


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
            g, rung, "over", 10, 84,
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
                "confidence": 0.89,
                "reasoning": "Re-enter same ticker immediately.",
                "_markets": {f"{rung.ticker}:over": {"ask_cents": 84, "apollo_p_win": 0.89, "net_ev_cents": 4.0}},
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

    # Healthy ~82% favorite with a high 87c bid must NOT be stamped DANGER (should stay SAFE/CAUTION).
    res_healthy = pred_model.score_watch(
        pred=pred,
        p_now=0.83,
        p_entry=0.86,
        p_prev=0.84,
        p_3step=0.85,
        p_min=0.83,
        bid_cents=87,
        segment="q2",
        kind="total",
        side="under",
    )
    assert res_healthy is not None
    assert res_healthy["zone"] != "DANGER"

    # Mild wobble (88% -> 72%) is still a 72% favorite — must stay CAUTION/SAFE and NOT wake Watch!
    res_wobble = pred_model.score_watch(
        pred=pred,
        p_now=0.72,
        p_entry=0.88,
        p_prev=0.78,
        p_3step=0.84,
        p_min=0.72,
        bid_cents=73,
        segment="q2",
        kind="total",
        side="under",
    )
    assert res_wobble is not None
    assert res_wobble["zone"] != "DANGER"
    assert res_wobble["wake_claude"] is False

    # Dying bet where Kalshi's bid (42c) already dropped slightly ahead of ESPN (p_now=0.48):
    # Apollo MUST still flag DANGER and wake Watch so we catch losers at 40-55c instead of 13c or 0c!
    res_lagging_loser = pred_model.score_watch(
        pred=pred,
        p_now=0.48,
        p_entry=0.88,
        p_prev=0.65,
        p_3step=0.80,
        p_min=0.48,
        bid_cents=42,
        segment="q2",
        kind="total",
        side="under",
    )
    assert res_lagging_loser is not None
    assert res_lagging_loser["zone"] == "DANGER"
    assert res_lagging_loser["wake_claude"] is True

    # Sub-35c Quarter bid (26c): do NOT dump volatile Quarter bets for pennies right before settlement!
    res_qtr_low_bid = pred_model.score_watch(
        pred=pred,
        p_now=0.48,
        p_entry=0.88,
        p_prev=0.65,
        p_3step=0.80,
        p_min=0.48,
        bid_cents=26,
        segment="q2",
        kind="total",
        side="under",
    )
    assert res_qtr_low_bid is not None
    assert res_qtr_low_bid["recommend_sell"] is False
    assert res_qtr_low_bid["wake_claude"] is False

    # Same 26c bid on Full-Game ALSO respects the universal 35c floor (do NOT dump for 20-34c pennies)!
    res_fg_26_bid = pred_model.score_watch(
        pred=pred,
        p_now=0.48,
        p_entry=0.88,
        p_prev=0.65,
        p_3step=0.80,
        p_min=0.48,
        bid_cents=26,
        segment="game",
        kind="spread",
        side="under",
    )
    assert res_fg_26_bid is not None
    assert res_fg_26_bid["recommend_sell"] is False
    assert res_fg_26_bid["wake_claude"] is False

    # Recoverable 42c bid on Full-Game (>=35c floor) STILL wakes Watch to save real Full-Game losers!
    res_fg_42_bid = pred_model.score_watch(
        pred=pred,
        p_now=0.48,
        p_entry=0.88,
        p_prev=0.65,
        p_3step=0.80,
        p_min=0.48,
        bid_cents=42,
        segment="game",
        kind="spread",
        side="under",
    )
    assert res_fg_42_bid is not None
    assert res_fg_42_bid["wake_claude"] is True

    # Real Apollo recommend_sell (win chance ~48% vs generous 58c bid) MUST flag DANGER and wake Watch!
    res_danger = pred_model.score_watch(
        pred=pred,
        p_now=0.48,
        p_entry=0.88,
        p_prev=0.65,
        p_3step=0.80,
        p_min=0.48,
        bid_cents=58,
        segment="q2",
        kind="total",
        side="under",
    )
    assert res_danger is not None
    assert res_danger["recommend_sell"] is True
    assert res_danger["zone"] == "DANGER"
    assert res_danger["wake_claude"] is True


def test_kalshi_ws_and_fastcast_decoders():
    import base64
    import json
    import zlib
    from courtside.kalshi.ws import parse_ticker_message
    from courtside.feeds.espn_fastcast import decode_fastcast_ops, extract_play_updates

    # Kalshi V2 ticker parsing
    parsed = parse_ticker_message({
        "type": "ticker",
        "msg": {
            "market_ticker": "KXNBA2QSPREAD-26DEC17DALPHI-PHI6",
            "yes_bid_dollars": "0.1700",
            "yes_ask_dollars": "0.1800",
            "volume_fp": "1234.5",
        },
    })
    assert parsed == ("KXNBA2QSPREAD-26DEC17DALPHI-PHI6", 17, 18, 82, 83, 1234.5)

    # ESPN Fastcast compressed (~c=1) JSON-Patch decoding
    raw_ops = [{
        "op": "add",
        "path": "/entities/plays/401910131383",
        "value": {
            "id": "401910131383",
            "text": "Cooper Flagg makes 1-foot dunk",
            "period": {"number": 3},
            "clock": {"value": 495, "displayValue": "8:15"},
            "team": {"$key": "6"},
            "scoreValue": 2,
            "scoringPlay": True,
            "sequenceNumber": "383",
            "homeScore": 66,
            "awayScore": 69,
        },
    }]
    b64 = base64.b64encode(zlib.compress(json.dumps(raw_ops).encode())).decode()
    frame = {"op": "P", "tc": "gp-basketball-nba-401910131", "pl": json.dumps({"ts": 123, "~c": 1, "pl": b64})}
    ops = decode_fastcast_ops(frame)
    upds = extract_play_updates(ops)
    assert len(upds) == 1
    assert upds[0]["away_score"] == 69 and upds[0]["home_score"] == 66
    assert upds[0]["period"] == 3 and upds[0]["clock"] == "8:15" and upds[0]["points"] == 2


def test_same_game_watch_exit_blocks_immediate_reentry_on_next_strike():
    engine = make_engine()
    asyncio.run(engine.update_settings({
        "agent_enabled": True,
        "claude_review": True,
        "max_stake_per_trade": 20.0,
        "max_open_positions": 4,
        "max_total_exposure": 100.0,
    }))
    g = _game_with_board()
    g.period = 3
    g.spreads = [
        Rung(ticker="KXNBASPREAD-BOSNYK-BOS6", strike=6.5, segment="game", kind="spread", team="BOS", other_team="NYK",
             yes_ask=81, yes_bid=79, no_ask=21, no_bid=19, p_under=0.14, volume=500.0),
        Rung(ticker="KXNBASPREAD-BOSNYK-NYK7", strike=7.5, segment="game", kind="spread", team="NYK", other_team="BOS",
             no_ask=86, no_bid=84, yes_ask=16, yes_bid=14, p_under=0.90, volume=500.0),
    ]
    engine.games, engine.by_id = [g], {g.id: g}

    # Open BOS6 and close it via Watch risk_exit -> sets 5-min same-game spread cooldown
    pos = asyncio.run(
        engine.open_position(
            g, g.spreads[0], "over", 10, 81,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    asyncio.run(engine.close_position(pos["id"], reason="risk_exit"))
    assert (g.id, "spread") in engine._game_exit_cooldown

    # 9 seconds later, Brain tries to immediately re-enter NYK7 NO (another spread on same game) -> blocked!
    class ReentryBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            return {
                "action": "buy",
                "ticker": "KXNBASPREAD-BOSNYK-NYK7",
                "side": "under",
                "stake_dollars": 10.0,
                "confidence": 0.90,
                "reasoning": "Re-entering wider spread immediately.",
                "_markets": {"KXNBASPREAD-BOSNYK-NYK7:under": {"ask_cents": 86, "apollo_p_win": 0.90, "net_ev_cents": 3.0}},
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = ReentryBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert len(engine.open_rows()) == 0


def test_correlated_bucket_cap_and_per_game_loss_stop():
    engine = make_engine()
    asyncio.run(engine.update_settings({
        "agent_enabled": True,
        "claude_review": True,
        "max_stake_per_trade": 20.0,
        "max_open_positions": 4,
        "max_total_exposure": 100.0,
    }))
    g = _game_with_board()
    g.quarter_markets["q2"]["total"].append(
        Rung(ticker="KXNBA2QTOTAL-BOSNYK-54", strike=54.5, segment="q2", kind="total",
             no_ask=18, no_bid=16, yes_ask=85, yes_bid=83, p_under=0.10, volume=400.0)
    )
    engine.games, engine.by_id = [g], {g.id: g}

    # Open first Q2 total -> succeeds
    asyncio.run(
        engine.open_position(
            g, g.quarter_markets["q2"]["total"][0], "over", 10, 84,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )

    # Attempt to stack a second correlated Q2 total on the exact same game -> blocked!
    class StackSameBucketBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            return {
                "action": "buy",
                "ticker": "KXNBA2QTOTAL-BOSNYK-54",
                "side": "over",
                "stake_dollars": 10.0,
                "confidence": 0.90,
                "reasoning": "Correlated second Q2 Over.",
                "_markets": {"KXNBA2QTOTAL-BOSNYK-54:over": {"ask_cents": 85, "apollo_p_win": 0.90, "net_ev_cents": 4.0}},
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = StackSameBucketBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert len(engine.open_rows()) == 1

    # Also test per-game loss stop (-$18 realized loss stops new entries on this game!)
    engine.db.insert("positions", {
        "game_id": g.id, "game_label": g.label, "ticker": "KXNBA1QTOTAL-BOSNYK-50",
        "strike": 50.5, "side": "over", "segment": "q1", "kind": "total", "team": None,
        "label": "Q1 Over 50.5", "contracts": 25.0, "entry_price": 85, "cost": 21.50,
        "fees": 0.25, "opened_at": "2026-12-19T00:00:00Z", "closed_at": "2026-12-19T00:15:00Z",
        "opened_by": "agent", "mode": "paper", "simulated": False, "strategy_id": "autonomous_brain",
        "status": "closed", "exit_price": 0, "pnl": -21.50, "training": 0,
    })
    assert engine._game_realized_pnl(g.id) <= -18.0
    g.period = 3
    class TryFullGameAfterLossStop:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            return {
                "action": "buy",
                "ticker": "KXNBATOTAL-BOSNYK-235",
                "side": "under",
                "stake_dollars": 10.0,
                "confidence": 0.90,
                "reasoning": "Trying after loss stop.",
                "_markets": {"KXNBATOTAL-BOSNYK-235:under": {"ask_cents": 85, "apollo_p_win": 0.90, "net_ev_cents": 4.0}},
                "_memory_ids": [],
                "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = TryFullGameAfterLossStop()
    asyncio.run(engine._autonomous_scan(g.id))
    assert len(engine.open_rows()) == 1  # blocked by -$18 per-game loss stop!


def test_analytics_aggregation_by_cent_spread_total_over_under():
    from courtside.api.analytics import (
        aggregate_trades,
        classify_nba_ticker,
        enrich_trades_with_scores,
        parse_ticker_target,
    )

    assert classify_nba_ticker("KXNBA2QTOTAL-26DEC20SACMIA-60") == ("Q2", "total", "SACMIA")
    assert classify_nba_ticker("KXNBASPREAD-26DEC20UTACLE-CLE6") == ("FG", "spread", "UTACLE")
    assert classify_nba_ticker("KXSOCCERTOTAL-26DEC20ARSMUN-7") is None

    assert parse_ticker_target("KXNBA2QTOTAL-26DEC20SACMIA-60", "total") == ("20261220", 59.5, None)
    assert parse_ticker_target("KXNBASPREAD-26DEC20UTACLE-CLE6", "spread") == ("20261220", 5.5, "CLE")

    sample = [
        {
            "t": "2026-12-20T01:00:00Z", "tk": "KXNBA2QTOTAL-26DEC20SACMIA-60", "game": "SACMIA",
            "seg": "Q2", "kind": "total", "side": "yes", "cnt": 10.0, "entry_px": 81.0,
            "cost": 8.20, "exited": False, "exit_px": None, "won_held": False,
            "actual_pnl": -8.20, "held_pnl": -8.20, "watch_delta": 0.0, "fees": 0.10,
        },
        {
            "t": "2026-12-20T02:00:00Z", "tk": "KXNBASPREAD-26DEC20UTACLE-CLE6", "game": "UTACLE",
            "seg": "FG", "kind": "spread", "side": "no", "cnt": 10.0, "entry_px": 85.0,
            "cost": 8.60, "exited": True, "exit_px": 48.0, "won_held": False,
            "actual_pnl": -3.90, "held_pnl": -8.60, "watch_delta": 4.70, "fees": 0.20,
        },
        {
            "t": "2026-12-20T03:00:00Z", "tk": "KXNBATOTAL-26DEC20UTACLE-228", "game": "UTACLE",
            "seg": "FG", "kind": "total", "side": "no", "cnt": 10.0, "entry_px": 89.0,
            "cost": 8.97, "exited": False, "exit_px": None, "won_held": True,
            "actual_pnl": 1.03, "held_pnl": 1.03, "watch_delta": 0.0, "fees": 0.07,
        },
    ]
    score_map = {
        ("20261220", "SACMIA"): {
            "away": "SAC", "home": "MIA", "away_score": 110, "home_score": 115,
            "away_q": [28, 25, 30, 27], "home_q": [30, 31, 26, 28], "final": True,
        },
        ("20261220", "UTACLE"): {
            "away": "UTA", "home": "CLE", "away_score": 102, "home_score": 112,
            "away_q": [25, 24, 28, 25], "home_q": [29, 27, 26, 30], "final": True,
        },
    }
    enrich_trades_with_scores(sample, score_map)
    assert sample[0]["target_label"] == "Over 59.5" and sample[0]["actual_label"] == "56 pts" and sample[0]["cushion_pts"] == -3.5
    assert sample[1]["target_label"] == "UTA +5.5" and sample[1]["actual_label"] == "UTA -10" and sample[1]["cushion_pts"] == -4.5
    assert sample[2]["target_label"] == "Under 227.5" and sample[2]["actual_label"] == "214 pts" and sample[2]["cushion_pts"] == 13.5

    out = aggregate_trades(sample, source="kalshi", days=7)
    assert out["summary"]["trades"] == 3
    assert out["summary"]["wins"] == 1 and out["summary"]["losses"] == 2
    assert {g["label"] for g in out["by_cent_bucket"]} == {"80-82c", "83-85c", "89-91c"}
    assert {g["label"] for g in out["by_kind"]} == {"Spread", "Total"}
    assert {g["label"] for g in out["by_side"]} == {"Over / YES", "Under / NO"}
    assert len(out["by_watch_exit"]) == 1 and out["by_watch_exit"][0]["label"] == "45-55c"
    assert out["by_watch_exit"][0]["watch_delta"] == 4.70
    assert out["recent_trades"][0]["target_label"] == "Under 227.5"
    assert out["recent_trades"][0]["cushion_pts"] == 13.5


def test_autonomous_scan_enforces_1c_quote_drift_and_post_fee_ev():
    # 1) Ask moves +2c (84 -> 86) while Brain thinks -> aborted
    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}
    rung = g.quarter_markets["q2"]["total"][0]

    class DriftUp2Brain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            rung.yes_ask = 86
            rung.yes_bid = 84
            return {
                "action": "buy", "ticker": rung.ticker, "side": "over",
                "stake_dollars": 10.0, "confidence": 0.89, "reasoning": "Drift up 2c.",
                "_markets": {f"{rung.ticker}:over": {"ask_cents": 84, "apollo_p_win": 0.89, "net_ev_cents": 4.0, "zone": "SAFE"}},
                "_memory_ids": [], "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = DriftUp2Brain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert engine.positions_api() == []

    # 2) Ask drops -2c (84 -> 82) while Brain thinks -> ALSO aborted (adverse selection)
    rung.yes_ask, rung.yes_bid = 84, 82

    class DriftDown2Brain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            rung.yes_ask = 82
            rung.yes_bid = 80
            return {
                "action": "buy", "ticker": rung.ticker, "side": "over",
                "stake_dollars": 10.0, "confidence": 0.89, "reasoning": "Drift down 2c.",
                "_markets": {f"{rung.ticker}:over": {"ask_cents": 84, "apollo_p_win": 0.89, "net_ev_cents": 4.0, "zone": "SAFE"}},
                "_memory_ids": [], "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = DriftDown2Brain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert engine.positions_api() == []

    # 3) Ask moves +1c (84 -> 85) and net EV drops below +0.5c (p_win=0.86 -> 86 - 85 - 0.89 = +0.11c) -> aborted
    rung.yes_ask, rung.yes_bid, rung.p_under = 84, 82, 0.14

    class StaleEvBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            rung.yes_ask = 85
            rung.yes_bid = 83
            return {
                "action": "buy", "ticker": rung.ticker, "side": "over",
                "stake_dollars": 10.0, "confidence": 0.86, "reasoning": "Thin EV.",
                "_markets": {f"{rung.ticker}:over": {"ask_cents": 84, "apollo_p_win": 0.86, "net_ev_cents": 1.0, "zone": "SAFE"}},
                "_memory_ids": [], "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = StaleEvBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    assert engine.positions_api() == []

    # 4) Ask moves +1c (84 -> 85) with healthy p_win=0.90 (+4.1c EV) -> allowed at 85c!
    rung.yes_ask, rung.yes_bid, rung.p_under = 84, 82, 0.10

    class Drift1cOkBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            rung.yes_ask = 85
            rung.yes_bid = 83
            return {
                "action": "buy", "ticker": rung.ticker, "side": "over",
                "stake_dollars": 10.0, "confidence": 0.90, "reasoning": "1c drift still +4c EV.",
                "_markets": {f"{rung.ticker}:over": {"ask_cents": 84, "apollo_p_win": 0.90, "net_ev_cents": 5.0, "zone": "SAFE"}},
                "_memory_ids": [], "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = Drift1cOkBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    pos = engine.positions_api()
    assert len(pos) == 1
    assert pos[0]["entry_price"] == 85


def test_combined_25_per_game_budget_counts_open_plus_realized_loss():
    engine = make_engine()
    asyncio.run(engine.update_settings({
        "agent_enabled": True,
        "claude_review": True,
        "max_stake_per_trade": 20.0,
        "max_open_positions": 5,
        "max_total_exposure": 100.0,
    }))
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}

    # Realized profit (+$12) must NOT expand the $25 per-game budget above $25
    engine.db.insert("positions", {
        "game_id": g.id, "game_label": g.label, "ticker": "KXNBA1QTOTAL-BOSNYK-50",
        "strike": 50.5, "side": "over", "segment": "q1", "kind": "total", "team": None,
        "label": "Q1 Over 50.5", "contracts": 10.0, "entry_price": 85, "cost": 8.59,
        "fees": 0.09, "opened_at": "2026-12-30T00:00:00Z", "closed_at": "2026-12-30T00:15:00Z",
        "opened_by": "agent", "mode": "paper", "simulated": False, "strategy_id": "autonomous_brain",
        "status": "closed", "exit_price": 100, "pnl": 12.00, "training": 0,
    })
    assert engine._game_budget_remaining(g.id) == 25.0

    # Replace with a -$14.00 net realized loss + $8.49 open position -> only $2.51 remaining!
    engine.db.insert("positions", {
        "game_id": g.id, "game_label": g.label, "ticker": "KXNBA1QSPREAD-BOSNYK-BOS3",
        "strike": 3.5, "side": "over", "segment": "q1", "kind": "spread", "team": "BOS",
        "label": "Q1 BOS -3.5", "contracts": 26.0, "entry_price": 85, "cost": 26.00,
        "fees": 0.25, "opened_at": "2026-12-30T00:01:00Z", "closed_at": "2026-12-30T00:16:00Z",
        "opened_by": "agent", "mode": "paper", "simulated": False, "strategy_id": "autonomous_brain",
        "status": "closed", "exit_price": 0, "pnl": -26.00, "training": 0,
    })
    # Net realized = +12 - 26 = -14.00 -> remaining $11.00 before open trade
    assert engine._game_budget_remaining(g.id) == 11.0

    # Open a $8.49 Q2 total -> remaining drops to $2.51
    asyncio.run(
        engine.open_position(
            g, g.quarter_markets["q2"]["total"][0], "over", 10, 84,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    rem = engine._game_budget_remaining(g.id)
    assert 2.40 <= rem <= 2.60

    # Brain tries to stake $15 on FG total -> clamped to remaining ~$2.51 (total game risk <= $25.00!)
    g.period = 3

    class BigStakeBrain:
        available = True
        nba_watch_available = True

        async def decide_trade(self, game):
            return {
                "action": "buy", "ticker": "KXNBATOTAL-BOSNYK-235", "side": "under",
                "stake_dollars": 15.0, "confidence": 0.90, "reasoning": "FG Under.",
                "_markets": {"KXNBATOTAL-BOSNYK-235:under": {"ask_cents": 85, "apollo_p_win": 0.90, "net_ev_cents": 4.0, "zone": "SAFE"}},
                "_memory_ids": [], "_reviewer": "GPT-5.6 Sol",
            }

    engine.brain = BigStakeBrain()
    asyncio.run(engine._autonomous_scan(g.id))
    open_now = engine.positions_api()
    assert len(open_now) == 2
    total_open_cost = sum(p["cost"] for p in open_now)
    assert 14.0 + total_open_cost <= 25.0 + 1e-6
    assert engine._game_budget_remaining(g.id) < 1.0


def test_watch_exit_aborts_when_bid_drops_below_35c_during_llm_call():
    from courtside.agent.watch import WatchState

    engine = make_engine()
    g = _game_with_board()
    engine.games, engine.by_id = [g], {g.id: g}
    rung = g.quarter_markets["q2"]["total"][0]
    pos = asyncio.run(
        engine.open_position(
            g, rung, "over", 10, 84,
            opened_by="agent", strategy_id="autonomous_brain", watch=True,
        )
    )
    rung.yes_bid = 38
    st = engine.watcher.states.setdefault(pos["id"], WatchState())
    st.ml_read = {"zone": "DANGER", "p_win": 0.45, "p_loss": 0.55, "wake_claude": True, "recommend_sell": True}

    class LateCrashSellBrain:
        available = True
        nba_watch_available = True

        async def review_watched(self, game_id, bet, why):
            # Bid crashes from 38c to 12c while the LLM is thinking -> MUST abort sell and hold!
            rung.yes_bid = 12
            return {"action": "sell", "win_chance": 0.35, "concern": "high", "reason": "DANGER alert; sell."}

    engine.brain = LateCrashSellBrain()
    asyncio.run(engine._ask_about_bet(pos["id"], "Apollo Watch [DANGER]"))
    # Position must STILL be open (no 12c panic dump!)
    assert len(engine.positions_api()) == 1
    assert engine.trades_api() == []





