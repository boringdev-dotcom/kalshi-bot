"""Unit tests for Phase 1 non-blocking, batched, disk-bounded Apollo v4 telemetry."""

from __future__ import annotations

import asyncio
import gzip
import json
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from courtside.api.app import create_app
from courtside.config import Config
from courtside.domain import Game, Projection, Rung, Team
from courtside.ml.predictor import NBAGamePred
from courtside.ml.telemetry import TelemetryLogger, telemetry_path_for
from tests.test_core import make_engine


def _live_game() -> Game:
    g = Game(
        id="nba-tel-1",
        home=Team(abbr="BOS", name="Celtics", score=54, quarters=[28, 26]),
        away=Team(abbr="NYK", name="Knicks", score=50, quarters=[24, 26]),
        state="live",
        period=2,
        clock="5:30",
        clock_seconds=330.0,
        pregame_total=224.5,
        simulated=False,
        projection=Projection(mean=218.0, sd=9.0, p_ot=0.04, pace=216.0),
        context={
            "ml_model": "Apollo v3",
            "ml_burst_prob": 0.18,
            "sharp_line": 220.5,
            "sharp_books": 3,
            "teams": [
                {"abbr": "BOS", "side": "home", "fouls": 2, "penalty": False, "on_court": ["101", "102", "103", "104", "105"], "starters_on": 5, "last5": 10},
                {"abbr": "NYK", "side": "away", "fouls": 3, "penalty": False, "on_court": ["201", "202", "203", "204", "205"], "starters_on": 4, "last5": 8},
            ],
        },
    )
    g.ml_pred = NBAGamePred(
        reg_rem_mean=114.0, reg_rem_sd=9.0, p_ot=0.04, ot_mean=23.0, ot_sd=6.0,
        burst_prob=0.18, game_margin_mean=4.0, game_margin_sd=8.0,
        q_period=2, q_total_mean=61.0, q_total_sd=4.5, q_margin_mean=1.0, q_margin_sd=4.0,
    )
    g.quarter_markets = {
        "q2": {
            "total": [
                Rung(ticker="KXNBA2QTOTAL-BOSNYK-52", strike=52.5, segment="q2", kind="total",
                     no_ask=18, no_bid=16, yes_ask=84, yes_bid=82, p_under=0.11, volume=400.0),
            ],
            "spread": [],
        }
    }
    return g


def test_telemetry_path_isolation_and_queue_overflow_drops_safely(tmp_path):
    assert telemetry_path_for(":memory:") == ":memory:"
    db_file = tmp_path / "courtside.db"
    tel_file = telemetry_path_for(str(db_file))
    assert tel_file == str(tmp_path / "v4_telemetry.sqlite")

    # Small max_queue_size with background thread disabled -> overflow must drop silently, never block/raise
    tel = TelemetryLogger(tel_file, max_queue_size=3, start_thread=False)
    try:
        g = _live_game()
        for _ in range(10):
            tel.record_game_state(g, source="board")
        assert tel.enqueued == 3
        assert tel.dropped == 7
        flushed = tel.flush()
        assert flushed == 3
        st = tel.status()
        assert st["counts"]["game_states"] == 3
        assert st["dropped"] == 7
        assert st["write_errors"] == 0
    finally:
        tel.close()


def test_telemetry_records_offers_grades_settlements_and_tracks_post_exit_paths(tmp_path):
    tel_file = str(tmp_path / "v4_telemetry.sqlite")
    tel = TelemetryLogger(tel_file, start_thread=False)
    try:
        g = _live_game()
        rung = g.quarter_markets["q2"]["total"][0]
        markets = [{
            "ticker": rung.ticker, "segment": "q2", "kind": "total", "side": "over",
            "strike": 52.5, "bid_cents": 82, "ask_cents": 84, "spread_cents": 2,
            "volume": 400.0, "ask_delta_30s": 0, "apollo_p_win": 0.89,
            "fee_cents": 0.94, "net_ev_cents": 4.06, "zone": "SAFE",
        }]
        tel.record_offers(
            g, markets, action="scan", chosen_key=f"{rung.ticker}:over", chosen_action="buy",
            reason="Fast Q2 pace", llm_conf=0.89, decision_ask=84, final_ask=84,
            fill_price=84.0, contracts=12.0, position_id=42,
        )
        # Simulate early exit -> track uncensored post-exit bid path at +15s, +30s, then settle
        pos_row = {
            "id": 42, "game_id": g.id, "ticker": rung.ticker, "side": "over",
            "segment": "q2", "kind": "total", "team": None, "strike": 52.5,
            "simulated": False, "strategy_id": "autonomous_brain",
        }
        tel.track_post_exit(pos_row, g, rung)
        t0 = tel._post_exit[42]["closed_at"]
        rung.yes_bid = 58
        tel.tick_post_exit_paths({g.id: g}, now_mono=t0 + 16.0)
        rung.yes_bid = 64
        tel.tick_post_exit_paths({g.id: g}, now_mono=t0 + 32.0)

        # Now Q2 finishes at 30 + 28 = 58 pts (> 52.5 -> Over WINS!)
        g.period = 3
        g.home.quarters = [28, 30, 0]
        g.away.quarters = [24, 28, 0]
        tel.tick_post_exit_paths({g.id: g}, now_mono=t0 + 65.0)
        tel.grade_finished_segments([g])
        tel.flush()

        st = tel.status()
        assert st["counts"]["game_states"] == 1
        assert st["counts"]["market_offers"] == 1
        assert st["graded_offers"] == 1
        assert st["counts"]["watch_paths"] == 3  # post_exit_15s, post_exit_30s, settle
        assert st["active_post_exit_tracks"] == 0

        # Verify gzip JSONL export contains player on_court IDs, graded offer, and uncensored post-exit path
        raw = gzip.decompress(tel.export_jsonl_gz(table="all")).decode("utf-8")
        recs = [json.loads(line) for line in raw.strip().splitlines()]
        gs = next(r for r in recs if r["_table"] == "game_states")
        assert gs["home_on_court"] == "101,102,103,104,105"
        assert gs["away_on_court"] == "201,202,203,204,205"
        mo = next(r for r in recs if r["_table"] == "market_offers")
        assert mo["action"] == "buy"
        assert mo["outcome_win"] == 1
        wps = [r for r in recs if r["_table"] == "watch_paths"]
        assert [w["event"] for w in wps] == ["post_exit_15s", "post_exit_30s", "settle"]
        assert [w["bid"] for w in wps[:2]] == [58, 64]
    finally:
        tel.close()


def test_telemetry_retention_pruning(tmp_path):
    tel_file = str(tmp_path / "v4_telemetry.sqlite")
    tel = TelemetryLogger(tel_file, retention_days=7, start_thread=False)
    try:
        g = _live_game()
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        tel.record_game_state(g, source="old", ts=old_ts)
        tel.record_game_state(g, source="fresh")
        tel.flush()
        assert tel.status()["counts"]["game_states"] == 2

        res = tel.run_maintenance()
        assert res["deleted"] == 1
        assert tel.status()["counts"]["game_states"] == 1
    finally:
        tel.close()


def test_engine_and_api_telemetry_endpoints(tmp_path):
    cfg = Config(db_path=str(tmp_path / "courtside.db"), app_password="", hosted=False)
    app = create_app(db_path=cfg.db_path, start_engine=False, cfg=cfg)
    engine = app.state.engine
    try:
        g = _live_game()
        engine.games, engine.by_id = [g], {g.id: g}
        rung = g.quarter_markets["q2"]["total"][0]

        class PassBrain:
            available = True
            nba_watch_available = True

            async def decide_trade(self, game):
                return {
                    "action": "pass", "ticker": "", "side": "under", "stake_dollars": 0.0,
                    "confidence": 0.5, "reasoning": "Waiting for cleaner cushion.",
                    "_markets": {f"{rung.ticker}:over": {
                        "ticker": rung.ticker, "segment": "q2", "kind": "total", "side": "over",
                        "strike": 52.5, "bid_cents": 82, "ask_cents": 84, "spread_cents": 2,
                        "volume": 400.0, "apollo_p_win": 0.89, "fee_cents": 0.94, "net_ev_cents": 4.06, "zone": "SAFE",
                    }},
                }

        engine.brain = PassBrain()
        asyncio.run(engine._autonomous_scan(g.id))
        engine.telemetry.flush()

        client = TestClient(app)
        r_st = client.get("/api/ml/telemetry/status")
        assert r_st.status_code == 200
        body = r_st.json()
        assert body["counts"]["market_offers"] == 1
        assert body["counts"]["game_states"] == 1

        r_exp = client.get("/api/ml/telemetry/export?table=market_offers")
        assert r_exp.status_code == 200
        lines = gzip.decompress(r_exp.content).decode("utf-8").strip().splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["action"] == "pass"
        assert rec["ticker"] == rung.ticker
    finally:
        asyncio.run(engine.aclose())
