"""The agent watching bets you placed yourself: it sells only when you switched it on and the bet
has clearly gone wrong, for a while, not on one bad quote."""

from __future__ import annotations

import asyncio

import pytest

from courtside.agent.engine import TradeError
from courtside.agent.policy import WATCH_CONFIRM_S, watch_signal
from courtside.soccer import model
from tests.test_core import make_engine
from tests.test_game_spreads import spread_game
from tests.test_soccer import a_match, make_desk, with_markets


def test_the_rule_sells_a_bet_gone_wrong_not_a_wobble():
    # Bought at 60c with a 60% chance.
    assert watch_signal(entry_price=60, p_entry=0.60, p_now=0.45, bid=44) is None  # a wobble
    reason, why = watch_signal(entry_price=60, p_entry=0.60, p_now=0.25, bid=24)
    assert reason == "risk_exit" and "25%" in why and "60%" in why
    # The price halved and the model agrees it is in trouble.
    assert watch_signal(entry_price=60, p_entry=0.60, p_now=0.42, bid=30)[0] == "stop_loss"
    # The price halved but the model still likes it: a thin book, not a bet gone wrong.
    assert watch_signal(entry_price=60, p_entry=0.60, p_now=0.58, bid=30) is None
    # The model has given up but the market still pays more than you paid: nothing to protect.
    assert watch_signal(entry_price=60, p_entry=0.60, p_now=0.20, bid=65) is None
    # Almost worthless already: selling saves nothing.
    assert watch_signal(entry_price=60, p_entry=0.60, p_now=0.02, bid=2) is None
    assert watch_signal(entry_price=60, p_entry=0.60, p_now=0.02, bid=None) is None


def nba_setup():
    engine = make_engine()
    asyncio.run(engine.update_settings({"agent_enabled": False}))  # watching your bets does not need the agent on
    game = spread_game(home=50, away=48, state="live", period=2, clock=300.0)
    for r in game.spreads:
        r.yes_bid, r.no_bid, r.p_under = 48, 50, 0.5
    engine.games, engine.by_id = [game], {game.id: game}
    return engine, game


def test_a_watched_nba_bet_is_sold_once_the_trouble_lasts():
    engine, game = nba_setup()
    rung, other = game.spreads[0], game.spreads[1]
    watched = asyncio.run(engine.manual_order(rung.ticker, "over", 10, 50, watch=True))
    plain = asyncio.run(engine.manual_order(other.ticker, "over", 10, 50))
    assert watched["watch"] is True and plain["watch"] is False
    assert "watching" in engine.db.one("SELECT reasoning FROM decisions ORDER BY id LIMIT 1")["reasoning"]

    # The game turns: both bets now look like losers.
    for r in (rung, other):
        r.yes_bid, r.p_under = 20, 0.82
    asyncio.run(engine._watch_user_bets())
    assert len(engine.positions_api()) == 2  # not on the first bad look

    engine._watch_seen[watched["id"]] -= WATCH_CONFIRM_S + 1  # it stayed bad
    asyncio.run(engine._watch_user_bets())
    left = engine.positions_api()
    assert [p["id"] for p in left] == [plain["id"]]  # the bet you did not ask it to watch is left alone
    trade = engine.trades_api()[0]
    assert trade["exit_reason"] == "risk_exit" and trade["exit_price"] == 20
    sold = engine.db.one("SELECT * FROM decisions WHERE kind='exit'")
    assert "Sold your" in sold["headline"] and "watch" in sold["reasoning"]


def test_recovery_resets_the_clock_and_the_switch_flips_both_ways():
    engine, game = nba_setup()
    rung = game.spreads[0]
    pos = asyncio.run(engine.manual_order(rung.ticker, "over", 10, 50))
    assert engine.set_watch(pos["id"], True)["watch"] is True

    rung.yes_bid, rung.p_under = 20, 0.82
    asyncio.run(engine._watch_user_bets())
    rung.yes_bid, rung.p_under = 47, 0.52  # it came back
    asyncio.run(engine._watch_user_bets())
    assert pos["id"] not in engine._watch_seen

    rung.yes_bid, rung.p_under = 20, 0.82
    asyncio.run(engine._watch_user_bets())
    engine._watch_seen[pos["id"]] -= WATCH_CONFIRM_S + 1
    assert engine.set_watch(pos["id"], False)["watch"] is False  # you switched it off in time
    asyncio.run(engine._watch_user_bets())
    assert len(engine.positions_api()) == 1


def test_only_your_own_open_bets_can_be_watched():
    engine, game = nba_setup()
    rung = game.spreads[0]
    pos = asyncio.run(engine.open_position(game, rung, "over", 5, 50, opened_by="agent"))
    with pytest.raises(TradeError, match="already manages"):
        engine.set_watch(pos["id"], True)
    with pytest.raises(TradeError, match="not open"):
        engine.set_watch(999, True)


def test_a_watched_soccer_bet_is_sold_when_the_match_turns():
    desk, _ = make_desk()
    m = with_markets(a_match(lam_home=1.6, lam_away=1.1))
    model.price(m)
    desk.matches, desk.by_id = [m], {m.id: m}
    home = next(x for x in m.markets if x.kind == "winner" and x.outcome == "home")
    watched = asyncio.run(desk.order(home.ticker, "yes", 10, 47, watch=True))
    assert watched["watch"] is True

    # Mainz score twice; the market and the model both turn on Augsburg.
    m.state, m.period = "live", 2
    home.yes_bid, home.yes_ask, home.p_yes = 12, 13, 0.12
    asyncio.run(desk._watch_bets())
    assert desk.positions_api()
    desk._watch_seen[watched["id"]] -= WATCH_CONFIRM_S + 1
    asyncio.run(desk._watch_bets())
    assert desk.positions_api() == []
    trade = desk.trades_api()[0]
    assert trade["exit_reason"] == "risk_exit" and trade["exit_price"] == 12

    # The switch on a bet placed without it.
    other = asyncio.run(desk.order(home.ticker, "yes", 5, 13))
    assert other["watch"] is False and desk.set_watch(other["id"], True)["watch"] is True


# ----------------------------------------------------------------- Claude decides
from courtside.agent.watch import MIN_GAP_S, URGENT_GAP_S, BetWatcher, checked  # noqa: E402


class FakeBrain:
    """Stands in for Claude: answers each look with the next verdict in line."""

    available = True

    def __init__(self, *verdicts):
        self.verdicts = list(verdicts)
        self.asked: list[tuple[str, dict, str]] = []

    async def review_watched(self, game_id, bet, why):
        self.asked.append((game_id, bet, why))
        return self.verdicts.pop(0) if self.verdicts else None


def verdict(action, chance, concern="medium", reason="Because."):
    return {"action": action, "win_chance": chance, "concern": concern, "reason": reason}


async def look(owner, tick):
    """One watch pass, then wait for any look it started."""
    await tick()
    for st in list(owner.watcher.states.values()):
        if st.task is not None:
            await st.task


def test_when_the_agent_looks_again():
    w = BetWatcher()
    assert "First look" in w.why_now(1, p_now=0.6, signature="Q2, risk low", alarm=False, now=0.0)
    st = w.states[1]
    st.reviewed_at, st.p_at_review, st.signature = 0.0, 0.6, "Q2, risk low"
    w.record(1, verdict("hold", 0.6, "low"), "t")
    # Normal slide / signature change still waits for the 45s cooldown
    assert w.why_now(1, p_now=0.48, signature="Q3, risk high", alarm=False, now=MIN_GAP_S - 1) is None  # too soon
    assert "Alarm" in w.why_now(1, p_now=0.6, signature="Q2, risk low", alarm=True, now=MIN_GAP_S)
    assert "game changed" in w.why_now(1, p_now=0.6, signature="Q3, risk low", alarm=False, now=MIN_GAP_S)
    assert "slid from 60% to 48%" in w.why_now(1, p_now=0.48, signature="Q2, risk low", alarm=False, now=MIN_GAP_S)
    assert w.why_now(1, p_now=0.58, signature="Q2, risk low", alarm=False, now=MIN_GAP_S) is None  # calm and rated low
    assert w.why_now(1, p_now=0.58, signature="Q2, risk low", alarm=False, now=421) == "Routine check."


def test_urgent_watch_fast_wakeup_bypasses_45s_cooldown_without_spam():
    w = BetWatcher()
    assert "First look" in w.why_now(1, p_now=0.88, signature="Q2, risk low", alarm=False, now=0.0)
    st = w.states[1]
    st.reviewed_at, st.p_at_review, st.signature, st.urgent_at_review = 0.0, 0.88, "Q2, risk low", False

    # Even a >=20% plunge respects the 10s floor, then wakes immediately at 10s
    assert w.why_now(1, p_now=0.60, signature="Q2, risk low", alarm=False, now=URGENT_GAP_S - 1) is None
    msg = w.why_now(1, p_now=0.60, signature="Q2, risk low", alarm=False, now=URGENT_GAP_S)
    assert msg is not None and "Urgent plunge" in msg

    # Fresh Apollo sell escalation also wakes at 10s (without needing a 20% plunge)
    msg2 = w.why_now(1, p_now=0.75, signature="Q2, risk low", alarm=False, now=URGENT_GAP_S, ml_wake="Apollo Watch alert", urgent=True)
    assert msg2 is not None and "Apollo Watch alert" in msg2

    # Once already reviewed under urgent=True, steady state falls back to MIN_GAP_S (no 10s spam loop)
    st.reviewed_at, st.p_at_review, st.urgent_at_review = 20.0, 0.55, True
    assert w.why_now(1, p_now=0.52, signature="Q2, risk low", alarm=False, now=20.0 + URGENT_GAP_S, ml_wake="Apollo Watch alert", urgent=True) is None
    assert w.why_now(1, p_now=0.52, signature="Q2, risk low", alarm=False, now=20.0 + MIN_GAP_S, ml_wake="Apollo Watch alert", urgent=True) is not None
    # Another fresh >=20% plunge (55% -> 30%) still breaks through at 10s
    msg3 = w.why_now(1, p_now=0.30, signature="Q2, risk low", alarm=False, now=20.0 + URGENT_GAP_S, ml_wake="Apollo Watch alert", urgent=True)
    assert msg3 is not None and "Urgent plunge" in msg3


def test_a_sell_its_own_numbers_argue_against_is_held():
    assert checked(verdict("sell", 0.30), bid=25)["action"] == "sell"
    held = checked(verdict("sell", 0.55), bid=25)
    assert held["action"] == "hold" and held["concern"] == "high" and "55%" in held["reason"]


def test_apollo_gate_and_healthy_favorite_floor_block_premature_sells():
    # While Apollo says the bet is healthy, Claude cannot sell it
    blocked = checked(verdict("sell", 0.65), bid=87, apollo_healthy=True, apollo_p_win=0.84, entry_price=90)
    assert blocked["action"] == "hold"
    assert "Apollo v2" in blocked["reason"]

    # Even without Apollo, a healthy >=70% favorite on a tiny 3c wobble (90c -> 87c) is held
    wobble = checked(verdict("sell", 0.80), bid=87, apollo_healthy=False, entry_price=90)
    assert wobble["action"] == "hold"
    assert "normal wobble" in wobble["reason"]

    # If the LLM panics (65%) on a 5c dip (87c -> 82c) while Apollo still rates 76%, it is held as a wobble
    apollo_wobble = checked(verdict("sell", 0.65), bid=82, apollo_healthy=False, apollo_p_win=0.76, entry_price=87)
    assert apollo_wobble["action"] == "hold"
    assert "normal wobble" in apollo_wobble["reason"]

    # Once Apollo flags danger (apollo_healthy=False) and win chance genuinely drops, sell goes through
    real_exit = checked(verdict("sell", 0.45), bid=62, apollo_healthy=False, apollo_p_win=0.52, entry_price=90)
    assert real_exit["action"] == "sell"

    # Autopilot Under breakdown floor: blocks premature 66c-75c shake-outs (IND@WAS 80->75c, SA@MEM 85->66c),
    # allows real <=65c & -15c crashes (BKN@CHI 79->51c, NO@BKN 82->24c) and Q4 OT emergencies
    held_75 = checked(verdict("sell", 0.62), bid=75, entry_price=80, autopilot_under=True)
    assert held_75["action"] == "hold" and "breakdown floor" in held_75["reason"]

    held_66 = checked(verdict("sell", 0.58), bid=66, entry_price=85, autopilot_under=True)
    assert held_66["action"] == "hold" and "breakdown floor" in held_66["reason"]

    sold_51 = checked(verdict("sell", 0.45), bid=51, entry_price=79, autopilot_under=True)
    assert sold_51["action"] == "sell"

    sold_ot = checked(verdict("sell", 0.62), bid=74, entry_price=84, autopilot_under=True, ot_emergency=True)
    assert sold_ot["action"] == "sell"

    # Late-winning lock: never sell an Under still winning inside the final 45s
    held_late = checked(verdict("sell", 0.45), bid=55, entry_price=89, autopilot_under=True, late_winning=True)
    assert held_late["action"] == "hold" and "final 45s" in held_late["reason"]


def test_autopilot_watch_obeys_trained_recommend_sell_and_live_orderbook_recheck():
    from courtside.agent.watch import WatchState
    from courtside.domain import Rung

    engine, game = nba_setup()
    game.period, game.clock_seconds, game.clock = 2, 180.0, "3:00"
    game.away.quarters, game.home.quarters = [25, 20], [25, 22]  # Q2 total = 42 < 56.5
    rung = Rung(ticker="KXNBA2Q-NYKMIA-57", strike=56.5, segment="q2", kind="total", no_bid=83, no_ask=85, yes_bid=15, yes_ask=17, p_under=0.88)
    game.quarter_markets = {"q2": {"total": [rung]}}
    pos = asyncio.run(engine.open_position(game, rung, "under", 10, 85, opened_by="agent", watch=True))

    # 1. NYK@MIA pattern: bid drops to 56c and LLM panics (52%), but trained Apollo Watch says recommend_sell=False -> HELD!
    rung.no_bid, rung.p_under = 56, 0.62
    engine.brain = FakeBrain(
        verdict("sell", 0.52, "high", "Quick 3-pointer flurry, bail at 56c."),
        verdict("sell", 0.50, "high", "Stale cached 58c bid looks scary."),
        verdict("sell", 0.42, "high", "Real breakdown confirmed by Apollo."),
    )
    st = engine.watcher.states.setdefault(pos["id"], WatchState())
    st.ml_read = {"p_win": 0.62, "p_loss": 0.38, "burst_prob": 0.52, "wake_claude": True, "recommend_sell": False}
    asyncio.run(engine._ask_about_bet(pos["id"], "Apollo Watch alert"))
    assert len(engine.positions_api()) == 1
    assert "trained Watch model says Hold" in engine.positions_api()[0]["watch_note"]["reason"]

    # 2. GSW@CLE 6.8s bug: cached bid is stale 58c and recommend_sell=True, but live orderbook snapped back to 88c + final 45s -> HELD!
    engine.db.update("positions", pos["id"], {"mode": "live"})
    game.clock_seconds, game.clock = 12.0, "0:12"
    rung.no_bid = 58

    async def fake_orderbook(ticker):
        return {"no": [(88.0, 50.0)], "yes": [(10.0, 50.0)]}

    engine.kalshi.orderbook = fake_orderbook
    st.ml_read = {"p_win": 0.48, "p_loss": 0.52, "burst_prob": 0.60, "wake_claude": True, "recommend_sell": True}
    asyncio.run(engine._ask_about_bet(pos["id"], "Apollo Watch alert"))
    assert len(engine.positions_api()) == 1
    assert rung.no_bid == 88  # live orderbook refreshed stale rung bid!
    assert "final 45s" in engine.positions_api()[0]["watch_note"]["reason"]

    # 3. Genuine dying bet (BKN@CHI pattern): clock > 45s, trained Watch recommend_sell=True, live bid 51c <= 65c -> SOLD!
    engine.db.update("positions", pos["id"], {"mode": "paper"})
    game.clock_seconds, game.clock = 180.0, "3:00"
    rung.no_bid, rung.p_under = 51, 0.45
    st.ml_read = {"p_win": 0.45, "p_loss": 0.55, "burst_prob": 0.65, "wake_claude": True, "recommend_sell": True}
    asyncio.run(engine._ask_about_bet(pos["id"], "Apollo Watch alert"))
    assert engine.positions_api() == []
    assert engine.trades_api()[0]["exit_price"] == 51


def test_burst_only_wake_does_not_unlock_sell_while_apollo_still_healthy():
    engine, game = nba_setup()
    engine.brain = FakeBrain(
        verdict("sell", 0.65, "high", "Quick two-basket burst, bail at 82c."),
        verdict("sell", 0.48, "high", "Win chance actually broke down to 52%."),
    )
    rung = game.spreads[0]
    rung.yes_bid, rung.no_bid, rung.p_under = 87, 13, 0.13
    pos = asyncio.run(engine.manual_order(rung.ticker, "over", 10, 87, watch=True))
    rung.yes_bid, rung.p_under = 82, 0.22  # 5c dip, still 78% favorite

    # Burst-only wake_claude=True while Apollo still rates p_win=0.78 (>= 0.70) and recommend_sell=False
    st = engine.watcher.states.setdefault(pos["id"], engine.watcher.states.get(pos["id"]) or __import__("courtside.agent.watch", fromlist=["WatchState"]).WatchState())
    st.ml_read = {"p_win": 0.78, "p_loss": 0.22, "burst_prob": 0.50, "wake_claude": True, "recommend_sell": False}
    asyncio.run(engine._ask_about_bet(pos["id"], "Apollo Watch alert: 3-min burst risk 50%."))
    assert len(engine.positions_api()) == 1
    assert "Held by Apollo v2" in engine.positions_api()[0]["watch_note"]["reason"]

    # Once Apollo's p_win genuinely falls below 70% (0.52) with wake_claude=True and bid drops to 55c, sell goes through
    rung.yes_bid, rung.p_under = 55, 0.48
    st.ml_read = {"p_win": 0.52, "p_loss": 0.48, "burst_prob": 0.55, "wake_claude": True, "recommend_sell": False}
    asyncio.run(engine._ask_about_bet(pos["id"], "Apollo Watch alert: calibrated win chance is 52%."))
    assert engine.positions_api() == []
    assert engine.trades_api()[0]["exit_price"] == 55


def test_claude_holds_through_an_alarm_and_sells_when_it_judges_the_bet_gone():
    engine, game = nba_setup()
    engine.brain = FakeBrain(
        verdict("hold", 0.55, "low", "Lakers just went cold but the pace is fine."),
        verdict("hold", 0.40, "high", "A 9-0 run, but their best scorer sat with four fouls and is coming back."),
        verdict("sell", 0.15, "high", "The run reached 18-2 and the starters are out for good."),
    )
    rung = game.spreads[0]
    pos = asyncio.run(engine.manual_order(rung.ticker, "over", 10, 50, watch=True))

    async def run():
        await look(engine, engine._watch_user_bets)  # first look
        note = engine.positions_api()[0]["watch_note"]
        assert note["action"] == "hold" and "went cold" in note["reason"]

        rung.yes_bid, rung.p_under = 20, 0.82  # the rule's alarm fires...
        for st in list(engine.watcher.states.values()):
            st.reviewed_at -= MIN_GAP_S
        await look(engine, engine._watch_user_bets)
        engine._watch_seen.clear()
        for _ in range(3):
            await look(engine, engine._watch_user_bets)
        assert engine.positions_api(), "...but Claude said hold, and the rule does not overrule it"
        assert engine.db.one("SELECT * FROM decisions WHERE kind='hold'")["source"] == "claude"

        for st in list(engine.watcher.states.values()):
            st.reviewed_at -= MIN_GAP_S
        await look(engine, engine._watch_user_bets)

    asyncio.run(run())
    assert engine.positions_api() == []
    whys = [why for _, _, why in engine.brain.asked]
    assert whys[0] == "First look: the owner just asked you to watch this bet." and whys[1].startswith("Alarm")
    bet = engine.brain.asked[0][1]
    assert bet["sell_now"]["bid_cents"] == 48 and bet["paid_cents"] == pos["entry_price"] and "win the game by more than" in bet["wins_if"]
    sold = engine.db.one("SELECT * FROM decisions WHERE kind='exit'")
    assert sold["source"] == "claude" and "18-2" in sold["reasoning"]


def test_with_no_answer_from_claude_the_fixed_rule_covers_the_bet():
    engine, game = nba_setup()
    engine.brain = FakeBrain()  # never answers
    rung = game.spreads[0]
    asyncio.run(engine.manual_order(rung.ticker, "over", 10, 50, watch=True))
    rung.yes_bid, rung.p_under = 20, 0.82

    async def run():
        await look(engine, engine._watch_user_bets)
        assert engine.watcher.failed(engine.positions_api()[0]["id"])
        await look(engine, engine._watch_user_bets)  # the rule picks it up...
        for k in engine._watch_seen:
            engine._watch_seen[k] -= WATCH_CONFIRM_S + 1  # ...and the trouble lasts
        await look(engine, engine._watch_user_bets)

    asyncio.run(run())
    assert engine.positions_api() == [] and engine.trades_api()[0]["exit_reason"] == "risk_exit"


def test_practice_games_use_the_rule_not_claude():
    engine, game = nba_setup()
    game.simulated = True
    engine.brain = FakeBrain(verdict("sell", 0.1))
    asyncio.run(engine.manual_order(game.spreads[0].ticker, "over", 10, 50, watch=True))
    asyncio.run(look(engine, engine._watch_user_bets))
    assert engine.brain.asked == [] and engine.positions_api()


def test_claude_sells_a_watched_soccer_bet_when_the_match_turns():
    desk, engine = make_desk()
    engine.brain = FakeBrain(verdict("hold", 0.5, "medium", "Even game."), verdict("sell", 0.1, "high", "Mainz scored twice and Augsburg are down to ten."))
    m = with_markets(a_match(lam_home=1.6, lam_away=1.1))
    model.price(m)
    desk.matches, desk.by_id = [m], {m.id: m}
    home = next(x for x in m.markets if x.kind == "winner" and x.outcome == "home")
    pos = asyncio.run(desk.order(home.ticker, "yes", 10, 47, watch=True))
    m.state, m.period = "live", 1

    async def run():
        await look(desk, desk._watch_bets)
        assert desk.positions_api()[0]["watch_note"]["reason"] == "Even game."
        m.away.score, m.home.red_cards = 2, 1
        home.yes_bid, home.yes_ask, home.p_yes = 12, 13, 0.12
        for st in desk.watcher.states.values():
            st.reviewed_at -= MIN_GAP_S
        await look(desk, desk._watch_bets)

    asyncio.run(run())
    assert desk.positions_api() == []
    assert "game changed" in engine.brain.asked[1][2] and "0-2" in engine.brain.asked[1][2]
    assert engine.brain.asked[0][1]["paid_cents"] == pos["entry_price"]
    assert desk.trades_api()[0]["exit_reason"] == "risk_exit"


def test_soccer_watch_urgent_1_goal_cliff_and_walkdown_rescue():
    desk, engine = make_desk()
    engine.brain = FakeBrain(
        verdict("hold", 0.90, "low", "Quiet opening."),
        verdict("sell", 0.65, "high", "1-1 with VAR stoppage and home team pressing — bail before 3rd goal cliff."),
    )
    m = with_markets(a_match(lam_home=1.3, lam_away=1.0))
    model.price(m)
    desk.matches, desk.by_id = [m], {m.id: m}
    # Pick 1H Under 2.5 goals (side="no" on total strike 2.5)
    u25 = next(x for x in m.markets if x.kind == "total" and x.strike == 2.5)
    u25.no_ask, u25.no_bid, u25.yes_ask, u25.yes_bid, u25.p_yes = 90, 88, 12, 10, 0.10
    asyncio.run(desk.order(u25.ticker, "no", 20, 90, watch=True))
    m.state, m.period = "live", 1

    async def run():
        await look(desk, desk._watch_bets)  # first look at 0-0
        assert engine.brain.asked[0][1]["goals_before_instant_loss"] == 3

        # Score jumps to 1-1 -> 1 goal from instant 0c loss! Wakes in 10s (not 45s!)
        m.home.score, m.away.score = 1, 1
        u25.no_bid, u25.no_ask, u25.p_yes = 72, 75, 0.25
        for st in desk.watcher.states.values():
            st.reviewed_at -= URGENT_GAP_S + 1  # only 11s elapsed (< 45s!)
        await look(desk, desk._watch_bets)

    asyncio.run(run())
    assert desk.positions_api() == []
    assert "1 goal from instant 0c loss" in engine.brain.asked[1][2]
    assert engine.brain.asked[1][1]["goals_before_instant_loss"] == 1
    assert desk.trades_api()[0]["exit_price"] == 72
