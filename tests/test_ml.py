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
