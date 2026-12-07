"""Unit tests for Foundation Fixes + Path A:
- ESPN pickcenter closing line recovery + SQLite persistence across restarts
- 4-book sharp consensus de-vigging and weighting
- Sharp-anchored ml_distribution + freshness cutoff + sharp conflict veto
- Thin-book Watch exit walk-down rescue (0-fill & partial-fill)
- 30s kalshi_snapshots logging
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from courtside.agent.policy import Skip, find_apollo_entries
from courtside.config import Config
from courtside.db import DB
from courtside.domain import FanDuelOdds, Game, Projection, Rung, Team
from courtside.feeds.live import LiveFeed, devig_total_line
from courtside.ml.predictor import NBAGamePred
from courtside.model.totals import live_sharp_line, ml_distribution, refresh_game
from tests.test_core import make_engine


def test_devig_total_line_adjusts_for_asymmetric_juice():
    assert devig_total_line(220.5, -110, -110) == 220.5
    assert devig_total_line(220.5, -125, +105) > 220.5
    assert devig_total_line(220.5, +105, -125) < 220.5
    # Clamped smoothly even under extreme prices
    assert 218.0 <= devig_total_line(220.5, +400, -600) <= 223.0


def test_pickcenter_persists_pregame_lines_across_restarts(tmp_path):
    db = DB(tmp_path / "lines.db")
    cfg = Config(db_path=str(tmp_path / "lines.db"))

    class FakeHttp:
        async def get(self, url, params=None, timeout=None):
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "pickcenter": [{"overUnder": 216.5, "spread": -9.5}],
                    "boxscore": {"teams": [], "players": []},
                    "plays": [],
                },
            )
        async def aclose(self):
            pass

    feed1 = LiveFeed(cfg, kalshi=SimpleNamespace(), db=db)
    feed1._http = FakeHttp()
    g1 = Game(id="nba-401", home=Team("NYK", "Knicks", score=56), away=Team("WAS", "Wizards", score=55), state="live", period=2, clock="1:00", clock_seconds=60.0)
    asyncio.run(feed1._load_patterns(g1))
    assert g1.pregame_total == 216.5
    assert g1.fanduel is not None and g1.fanduel.spread == -9.5

    # Simulate a full Render deploy / process restart with a brand-new LiveFeed & empty in-memory state
    feed2 = LiveFeed(cfg, kalshi=SimpleNamespace(), db=db)
    g2 = Game(id="nba-401", home=Team("NYK", "Knicks", score=80), away=Team("WAS", "Wizards", score=79), state="live", period=3, clock="4:00", clock_seconds=240.0)
    feed2._hydrate_saved_line(g2)
    assert g2.pregame_total == 216.5
    assert feed2._espn_lines["nba-401"].spread == -9.5


def test_four_book_sharp_consensus_and_ml_distribution_anchoring(tmp_path):
    db = DB(tmp_path / "sharp.db")
    cfg = Config(db_path=str(tmp_path / "sharp.db"), odds_api_key="test-key")
    feed = LiveFeed(cfg, kalshi=SimpleNamespace(), db=db)
    g = Game(
        id="nba-999",
        home=Team("OKC", "Oklahoma City Thunder", score=84),
        away=Team("LAL", "Los Angeles Lakers", score=83),
        state="live", period=4, clock="8:00", clock_seconds=480.0,
        pregame_total=222.5,
        context={},
    )
    feed.games[g.id] = g

    fake_resp = SimpleNamespace(
        raise_for_status=lambda: None,
        headers={"x-requests-remaining": "420"},
        json=lambda: [{
            "home_team": "Oklahoma City Thunder",
            "away_team": "Los Angeles Lakers",
            "bookmakers": [
                {"key": "pinnacle", "last_update": "2026-12-06T01:00:00Z", "markets": [
                    {"key": "totals", "outcomes": [{"name": "Over", "point": 220.5, "price": -110}, {"name": "Under", "point": 220.5, "price": -110}]}
                ]},
                {"key": "fanduel", "last_update": "2026-12-06T01:00:00Z", "markets": [
                    {"key": "totals", "outcomes": [{"name": "Over", "point": 221.5, "price": -110}, {"name": "Under", "point": 221.5, "price": -110}]}
                ]},
                {"key": "draftkings", "last_update": "2026-12-06T01:00:00Z", "markets": [
                    {"key": "totals", "outcomes": [{"name": "Over", "point": 221.0, "price": -110}, {"name": "Under", "point": 221.0, "price": -110}]}
                ]},
                {"key": "betmgm", "last_update": "2026-12-06T01:00:00Z", "markets": [
                    {"key": "totals", "outcomes": [{"name": "Over", "point": 221.5, "price": -110}, {"name": "Under", "point": 221.5, "price": -110}]}
                ]},
            ],
        }],
    )

    class FakeHttp:
        async def get(self, url, params=None, timeout=None):
            return fake_resp
        async def aclose(self):
            pass

    feed._http = FakeHttp()
    detail = asyncio.run(feed._refresh_fanduel())
    assert "sharp consensus" in detail
    assert g.fanduel is not None
    assert g.fanduel.books_count == 4
    assert g.fanduel.source == "sharp"
    # Pinnacle (2x weight at 220.5) pulls fair_total below 221.2
    assert 220.7 <= g.fanduel.fair_total <= 221.2

    # Sharp-anchored ml_distribution pulls a 227.0 raw Apollo mean strongly toward ~221.0 sharp consensus
    pred = NBAGamePred(
        reg_rem_mean=58.0, reg_rem_sd=9.0, p_ot=0.08, ot_mean=23.6, ot_sd=9.0,
        burst_prob=0.10, game_margin_mean=1.0, game_margin_sd=6.0,
        q_period=4, q_total_mean=58.0, q_total_sd=6.0, q_margin_mean=0.5, q_margin_sd=4.0,
    )
    dist = ml_distribution(g, pred)
    assert dist.mean < 223.2  # heavily anchored toward sharp consensus ~221!
    assert g.context["sharp_books"] == 4
    assert g.context["apollo_raw_mean"] > 226.0

    # Stale sharp line (>75s old) is ignored so stale books never corrupt live pricing
    g.fanduel.fetched_mono = time.monotonic() - 120.0
    assert live_sharp_line(g) == (None, 0)


def test_sharp_conflict_veto_blocks_fighting_sharp_books():
    g = Game(
        id="nba-conflict",
        home=Team("BOS", "Celtics", score=92),
        away=Team("DET", "Pistons", score=78),
        state="live", period=4, clock="7:00", clock_seconds=420.0,
        pregame_total=220.0, simulated=False,
        projection=Projection(mean=210.0, sd=8.5, p_ot=0.02, pace=210.0),
        context={"ml_burst_prob": 0.12, "sharp_line": 214.0, "sharp_books": 3},
    )
    g.ml_pred = NBAGamePred(
        reg_rem_mean=39.0, reg_rem_sd=7.5, p_ot=0.02, ot_mean=23.0, ot_sd=6.0,
        burst_prob=0.12, game_margin_mean=14.0, game_margin_sd=7.0,
        q_period=4, q_total_mean=50.0, q_total_sd=5.0, q_margin_mean=2.0, q_margin_sd=4.0,
    )
    g.ladder = [Rung(ticker="FG-221", strike=221.5, no_ask=85, no_bid=82, yes_ask=18, yes_bid=15, p_under=0.90, volume=500.0)]
    res = find_apollo_entries(g)
    assert isinstance(res, Skip) and res.code == "sharp_conflict"


def test_watch_thin_book_sell_walkdown_rescues_zero_and_partial_fills():
    engine = make_engine()
    rung = Rung(ticker="KXNBA3Q-TEST", strike=49.5, no_bid=42, no_ask=48, yes_bid=52, yes_ask=58, volume=150.0)
    row = {"ticker": rung.ticker, "side": "under", "contracts": 60.0, "mode": "live"}

    # Scenario A: 0 filled at first floor (36c), rescue walk-down (29c) fills all 60 at 32c!
    calls = []

    class FakeKalshiA:
        async def fill_order(self, ticker, side, action, count, limit):
            calls.append((count, limit))
            if len(calls) == 1:
                return {"filled": 0.0, "price": 0.0, "fees": 0.0}
            return {"filled": count, "price": 32.0, "fees": 0.91}

    engine.kalshi = FakeKalshiA()
    filled, px, fees = asyncio.run(engine._sell(row, rung, None))
    assert filled == 60.0 and px == 32.0 and len(calls) == 2
    assert calls[1][1] < calls[0][1] and calls[1][1] >= 5

    # Scenario B: Partial fill (40 at 37c) on pass 1, remaining 20 filled at 31c on rescue pass -> weighted avg 35c!
    calls_b = []

    class FakeKalshiB:
        async def fill_order(self, ticker, side, action, count, limit):
            calls_b.append((count, limit))
            if len(calls_b) == 1:
                return {"filled": 40.0, "price": 37.0, "fees": 0.65}
            return {"filled": count, "price": 31.0, "fees": 0.30}

    engine.kalshi = FakeKalshiB()
    filled_b, px_b, fees_b = asyncio.run(engine._sell(row, rung, None, urgent_exit=True))
    assert filled_b == 60.0 and px_b == 35.0 and round(fees_b, 2) == 0.95


def test_kalshi_snapshots_logger_persists_live_rows():
    engine = make_engine()
    g = Game(
        id="nba-snap-1",
        home=Team("MIN", "Timberwolves", score=70),
        away=Team("LAC", "Clippers", score=69),
        state="live", period=3, clock="3:00", clock_seconds=180.0,
        pregame_total=219.5, simulated=False,
        projection=Projection(mean=209.0, sd=11.0, p_ot=0.08, pace=208.0),
        context={"sharp_line": 208.5, "sharp_books": 4, "apollo_raw_mean": 210.2, "ml_burst_prob": 0.11},
        ladder=[
            Rung(ticker="L208", strike=208.5, yes_bid=48, yes_ask=52, no_bid=48, no_ask=52, p_under=0.50, volume=5000.0),
            Rung(ticker="L221", strike=221.5, yes_bid=14, yes_ask=16, no_bid=84, no_ask=86, p_under=0.89, volume=12000.0),
        ],
    )
    engine.games = [g]
    engine._log_kalshi_snapshots(time.monotonic())
    rows = engine.db.query("SELECT * FROM kalshi_snapshots WHERE game_id='nba-snap-1'")
    assert len(rows) == 1
    assert rows[0]["sharp_line"] == 208.5 and rows[0]["sharp_books"] == 4
    assert rows[0]["best_under_strike"] == 221.5 and rows[0]["best_under_ask"] == 86
