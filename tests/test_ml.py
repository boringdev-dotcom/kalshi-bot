"""Tests for the NBA live pattern recognition & Watch ML pipeline."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from courtside.domain import FanDuelOdds, Game, Rung, Team
from courtside.ml.features import NUM_FEATURES, SEQ_DIM, SEQ_LEN, extract_live
from courtside.ml.predictor import NBAPredictor


def _live_nba_game(*, simulated: bool = False) -> Game:
    g = Game(
        id="nba-test-1",
        home=Team("BOS", "Boston Celtics", score=92, color="007a33", quarters=[28, 26, 24, 14]),
        away=Team("NYK", "New York Knicks", score=86, color="f58426", quarters=[24, 25, 25, 12]),
        state="live",
        period=4,
        clock="5:30",
        clock_seconds=330.0,
        pregame_total=224.5,
        fanduel=FanDuelOdds(total_line=221.5, spread=-4.5, live=True, source="fanduel"),
        simulated=simulated,
    )
    g.plays = [
        {"period": 4, "clock": "7:10", "team": "BOS", "text": "Jayson Tatum makes 26-foot three point jumper", "away": 82, "home": 87, "points": 3, "shooting": True, "pts_att": 3},
        {"period": 4, "clock": "6:45", "team": "NYK", "text": "Jalen Brunson misses 18-foot pullup jump shot", "away": 82, "home": 87, "points": 0, "shooting": True, "pts_att": 2},
        {"period": 4, "clock": "6:42", "team": "BOS", "text": "Al Horford defensive rebound", "away": 82, "home": 87, "points": 0},
        {"period": 4, "clock": "6:20", "team": "NYK", "text": "Josh Hart personal foul", "away": 82, "home": 87, "points": 0, "kind": "Personal Foul"},
        {"period": 4, "clock": "6:00", "team": "BOS", "text": "Jaylen Brown makes driving layup", "away": 82, "home": 89, "points": 2, "shooting": True, "pts_att": 2},
        {"period": 4, "clock": "5:45", "team": "NYK", "text": "Karl-Anthony Towns makes free throw 1 of 2", "away": 83, "home": 89, "points": 1, "shooting": True, "pts_att": 1},
        {"period": 4, "clock": "5:35", "team": "BOS", "text": "Derrick White makes 25-foot three point jumper", "away": 86, "home": 92, "points": 3, "shooting": True, "pts_att": 3},
    ]
    g.context = {
        "teams": [
            {"abbr": "NYK", "side": "away", "fouls": 4, "penalty": True, "starters_on": 5, "last5": 11},
            {"abbr": "BOS", "side": "home", "fouls": 2, "penalty": False, "starters_on": 5, "last5": 14},
        ],
        "players": [
            {"id": "1", "name": "Jayson Tatum", "team": "BOS", "starter": True, "on_court": True, "fouls": 3},
            {"id": "2", "name": "Josh Hart", "team": "NYK", "starter": True, "on_court": True, "fouls": 5},
        ],
        "notes": [],
    }
    g.ladder = [Rung(ticker="KXNBA-225", strike=225.5, no_ask=88, no_bid=85, yes_ask=15, yes_bid=12)]
    return g


def test_extract_live_feature_and_sequence_shapes():
    g = _live_nba_game()
    feat, seq = extract_live(g)
    assert feat.shape == (NUM_FEATURES,)
    assert seq.shape == (SEQ_LEN, SEQ_DIM)
    assert np.all(np.isfinite(feat))
    assert np.all(np.isfinite(seq))
    # Trailing plays are populated at the end of the sequence buffer
    assert np.any(seq[-1] != 0.0)


def test_predictor_falls_back_cleanly_when_artifacts_missing(tmp_path: Path):
    pred = NBAPredictor(tmp_path / "does_not_exist")
    assert pred.available is False
    assert pred.predict_game(_live_nba_game()) is None


def test_predictor_skips_simulated_games():
    pred = NBAPredictor()
    if not pred.available:
        return
    assert pred.predict_game(_live_nba_game(simulated=True)) is None


def test_predictor_inference_and_watch_scoring_when_trained():
    pred = NBAPredictor()
    if not pred.available:
        return
    g = _live_nba_game()
    t0 = time.monotonic()
    out = pred.predict_game(g)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert out is not None
    assert 0.0 <= out.p_ot <= 0.90
    assert 0.0 <= out.burst_prob <= 1.0
    assert out.reg_rem_mean >= 0.0 and out.reg_rem_sd >= 0.35
    assert out.q_total_mean >= 26.0 and out.q_total_sd >= 0.35
    assert elapsed_ms < 100.0  # fast CPU inference

    w = pred.score_watch(
        pred=out,
        p_now=0.84,
        p_entry=0.89,
        p_prev=0.87,
        p_3step=0.89,
        p_min=0.84,
        bid_cents=82,
        segment="game",
        kind="total",
        side="under",
    )
    if w is not None:
        assert 0.0 <= w["p_loss"] <= 1.0
        assert abs(w["p_win"] - (1.0 - w["p_loss"])) < 1e-3


def test_refresh_game_populates_ml_predictions_and_drivers():
    from courtside.model.totals import refresh_game

    pred = NBAPredictor()
    if not pred.available:
        return
    g = _live_nba_game()
    refresh_game(g)
    assert g.ml_pred is not None
    assert g.projection is not None
    assert 0.0 <= g.ladder[0].p_under <= 1.0
    assert "ml_drivers" in g.context
    assert "ml_burst_prob" in g.context
    # No-PBP live games gracefully fall back to the formula model
    g_empty = _live_nba_game()
    g_empty.plays = []
    refresh_game(g_empty)
    assert g_empty.ml_pred is None
    assert g_empty.projection is not None


def test_benchmarks_payload_and_weekly_record(tmp_path):
    import shutil
    from courtside.ml.predictor import ARTIFACTS_DIR
    from courtside.ml.record_benchmark import load_benchmarks_payload, record_snapshot

    payload = load_benchmarks_payload()
    assert payload["current_version"] == "Apollo v2"
    assert len(payload["weekly_runs"]) >= 3
    assert any(m["kind"] == "apollo" and m["name"] == "Apollo v2" for m in payload["frontier_models"])
    assert len(payload["frontier_models"]) >= 7

    # Verify weekly recorder appends cleanly without touching real artifacts
    for fname in ("benchmark_history.json", "eval_report.json", "watch_meta.json", "llm_benchmark.json"):
        src = ARTIFACTS_DIR / fname
        if src.exists():
            shutil.copy2(src, tmp_path / fname)

    snap = record_snapshot(
        version="Apollo v2.1",
        week_label="W2 · Dec 10",
        notes="Test weekly checkpoint",
        run_date="2026-12-10",
        artifacts_dir=tmp_path,
    )
    assert snap["version"] == "Apollo v2.1"
    updated = load_benchmarks_payload(tmp_path)
    assert updated["current_version"] == "Apollo v2.1"
    assert updated["weekly_runs"][-1]["week_label"] == "W2 · Dec 10"


def test_show_favs_nba_timing_and_liquidity_gates(tmp_path):
    from types import SimpleNamespace
    from courtside.agent.brain import Brain
    from courtside.config import Config
    from courtside.db import DB
    from courtside.domain import Rung

    def _mk_rung(ticker: str, seg: str, kind: str, strike: float, ask: int = 84, bid: int = 80, vol: float = 50.0):
        return Rung(
            ticker=ticker,
            strike=strike,
            segment=seg,
            kind=kind,
            no_ask=ask,
            no_bid=bid,
            yes_ask=100 - bid,
            yes_bid=100 - ask,
            p_under=0.89,
            volume=vol,
        )

    g = _live_nba_game()
    g.simulated = False
    g.context["players"] = []
    g.period = 1
    g.clock = "7:08"
    g.clock_seconds = 428.0
    g.home.score, g.away.score = 8, 10
    g.ladder = [_mk_rung("FG-U228", "game", "total", 228.5)]
    g.spreads = [_mk_rung("FG-S5", "game", "spread", 5.5)]
    g.quarter_markets = {
        "q1": {
            "total": [_mk_rung("Q1-U60", "q1", "total", 60.5, ask=84, bid=80, vol=40.0)],
            "spread": [
                _mk_rung("Q1-ZERO-VOL", "q1", "spread", 6.5, ask=84, bid=80, vol=0.0),
                _mk_rung("Q1-WIDE", "q1", "spread", 7.5, ask=84, bid=65, vol=25.0),
            ],
        },
        "q2": {"spread": [_mk_rung("Q2-S10", "q2", "spread", 10.5, ask=84, bid=80, vol=50.0)]},
        "q3": {"spread": [_mk_rung("Q3-S10", "q3", "spread", 10.5, ask=83, bid=80, vol=50.0)]},
        "q4": {"total": [_mk_rung("Q4-U58", "q4", "total", 58.5, ask=84, bid=80, vol=50.0)]},
    }

    db = DB(tmp_path / "test.db")
    engine = SimpleNamespace(
        db=db,
        by_id={g.id: g},
        games=[g],
        positions=[],
        trades=[],
        account=SimpleNamespace(),
        settings=SimpleNamespace(),
        memory=SimpleNamespace(recall=lambda *a, **k: []),
        positions_api=lambda: [],
        _pattern_record=lambda: {},
    )
    brain = Brain(Config(db_path=str(tmp_path / "test.db"), anthropic_api_key=""), engine)

    # 1. Q1 live: ONLY liquid live Q1 market passes (no Q2/Q3/Q4, no full-game, no zero-vol/wide books)
    _, _, cands_q1 = brain._fav_candidates(g.id)
    assert [c["ticker"] for c in cands_q1] == ["Q1-U60"]

    # 2. Q3 live: live Q3 + full-game pass; Q1/Q2 (final) and Q4 (upcoming) excluded
    g.period = 3
    g.clock = "5:30"
    g.clock_seconds = 330.0
    _, _, cands_q3 = brain._fav_candidates(g.id)
    tickers_q3 = {c["ticker"] for c in cands_q3}
    assert tickers_q3 == {"FG-U228", "FG-S5", "Q3-S10"}

    # 3. Close late Q4 (<=3:30, margin <=8): fresh unders on totals excluded, spreads still allowed
    g.period = 4
    g.clock = "2:45"
    g.clock_seconds = 165.0
    g.home.score, g.away.score = 102, 98
    _, _, cands_q4_close = brain._fav_candidates(g.id)
    assert not any(c["side"] == "under" and "total" in c["where"] for c in cands_q4_close)
    assert any(c["ticker"] == "FG-S5" for c in cands_q4_close)


def test_pure_apollo_nba_show_favs_and_openrouter_routing(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from courtside.agent.brain import Brain
    from courtside.config import Config
    from courtside.db import DB
    from courtside.domain import Rung
    from courtside.ml.predictor import NBAGamePred

    def _mk_rung(ticker: str, seg: str, kind: str, strike: float, ask: int, bid: int, p_under: float, vol: float = 50.0):
        return Rung(
            ticker=ticker, strike=strike, segment=seg, kind=kind,
            no_ask=ask, no_bid=bid, yes_ask=100 - bid, yes_bid=100 - ask,
            p_under=p_under, volume=vol,
        )

    g = _live_nba_game()
    g.simulated = False
    g.context["players"] = []
    g.context["ml_drivers"] = [{"text": "Slow 5-min pace (-2.1 pts)"}]
    g.context["ml_burst_prob"] = 0.14
    g.period = 1
    g.clock = "6:40"
    g.clock_seconds = 400.0
    g.home.score, g.away.score = 10, 12
    g.ml_pred = NBAGamePred(
        reg_rem_mean=196.5, reg_rem_sd=11.0, p_ot=0.06, ot_mean=23.0, ot_sd=6.0,
        burst_prob=0.14, game_margin_mean=2.0, game_margin_sd=9.5,
        q_period=1, q_total_mean=54.2, q_total_sd=5.2, q_margin_mean=-1.8, q_margin_sd=4.8,
        drivers=[{"text": "Slow 5-min pace (-2.1 pts)"}],
    )
    g.quarter_markets = {
        "q1": {
            "total": [
                _mk_rung("Q1-U60", "q1", "total", 60.5, ask=84, bid=81, p_under=0.89),   # +5c edge (valid!)
                _mk_rung("Q1-U61", "q1", "total", 61.5, ask=88, bid=85, p_under=0.90),   # +2c edge (duplicate bucket)
                _mk_rung("Q1-U65", "q1", "total", 65.5, ask=92, bid=90, p_under=0.95),   # >90% excluded
                _mk_rung("Q1-U58-LAG", "q1", "total", 58.5, ask=65, bid=62, p_under=0.88),  # 65c / +23c gap -> blocked!
                _mk_rung("Q1-U59-THIN", "q1", "total", 59.5, ask=88, bid=85, p_under=0.89),  # +1c edge -> blocked!
            ],
            "spread": [_mk_rung("Q1-S9", "q1", "spread", 9.5, ask=83, bid=80, p_under=0.87)],  # +4c edge
        }
    }

    db = DB(tmp_path / "test.db")
    engine = SimpleNamespace(
        db=db, by_id={g.id: g}, games=[g], positions=[], trades=[],
        account=lambda: {"cash": 500.0, "equity": 700.0, "pnl_today": 10.0, "wins": 5, "losses": 1, "open_positions": 0, "exposure": 0.0},
        settings={
            "trading_mode": "live", "data_source": "live", "agent_enabled": False,
            "max_stake_per_trade": 25.0, "max_open_positions": 3, "max_daily_loss": 50.0, "max_total_exposure": 75.0,
        },
        memory=SimpleNamespace(recall=lambda *a, **k: []),
        playbook=SimpleNamespace(list=lambda: [], describe=lambda: "q4_under"),
        positions_api=lambda: [],
        _pattern_record=lambda: {},
        state=lambda: {"account": {"equity": 700.0, "cash": 500.0, "pnl_today": 10.0}, "settings": {"trading_mode": "live"}},
    )

    # 1. Pure Apollo v2 Show favs works with NO Anthropic or OpenRouter keys at all
    brain = Brain(Config(db_path=str(tmp_path / "test.db"), anthropic_api_key="", openrouter_api_key=""), engine)
    res = asyncio.run(brain.favs(g.id))
    assert "Apollo v2" in res["summary"]
    assert [p["ticker"] for p in res["picks"]] == ["Q1-U60", "Q1-S9"]
    assert res["picks"][0]["confidence"] == 0.89
    assert "Apollo v2" in res["picks"][0]["reason"]
    assert "Slow 5-min pace" in res["picks"][0]["reason"]

    # Verify picks were persisted to favs_log (and 65c lag trap was NOT logged)
    logged = brain.favs_log()
    assert logged["summary"]["total"] == 2
    assert {it["ticker"] for it in logged["items"]} == {"Q1-U60", "Q1-S9"}
    assert all(it["period"] == 1 and it["clock"] == "6:40" and it["source"] == "apollo_v2" for it in logged["items"])

    # 2. With OPENROUTER_API_KEY, NBA Watch and NBA Analyze route through OpenRouter (GPT-5.6 Sol)
    or_brain = Brain(
        Config(db_path=str(tmp_path / "test.db"), anthropic_api_key="", openrouter_api_key="test-or-key"),
        engine,
    )
    assert or_brain.nba_watch_available is True

    called = {"watch": False, "analyze": False}

    async def fake_or_json(system, user_content, schema, *, timeout=45.0):
        called["watch"] = True
        return {"action": "hold", "win_chance": 0.86, "concern": "low", "reason": "GPT-5.6 Sol confirms healthy hold."}

    async def fake_or_stream(system, messages, *, timeout=90.0):
        called["analyze"] = True
        yield "Apollo v2 has Q1 heading under 60.5; "
        yield "pace is genuinely slow."

    or_brain._openrouter_json = fake_or_json
    or_brain._openrouter_stream = fake_or_stream

    verdict = asyncio.run(or_brain.review_watched(g.id, {"bet": "Q1 Under 60.5"}, "Apollo Watch check"))
    assert called["watch"] is True
    assert verdict is not None and verdict["action"] == "hold" and verdict["win_chance"] == 0.86

    async def run_chat():
        events = []
        async for ev in or_brain.chat("Analyze this game", game_id=g.id, analysis=True):
            events.append(ev)
        return events

    events = asyncio.run(run_chat())
    assert called["analyze"] is True
    assert any(e["type"] == "done" and "Apollo v2" in e["message"]["text"] for e in events)
