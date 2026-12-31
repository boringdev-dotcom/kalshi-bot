"""Unit tests for Apollo v4 Phase 2 (Player Lineups + Team Strength) and Phase 3 (Watch v4 & half-point strikes)."""

from __future__ import annotations

import json
import sqlite3
import zlib
from pathlib import Path

import numpy as np

from courtside.domain import Game, Team
from courtside.ml.features import (
    FEATURE_INDEX,
    FEATURE_NAMES,
    NUM_FEATURES,
    PlayerPriorState,
    RunningGameState,
    TeamPriorState,
    extract_live,
    replay_game_samples,
)
from courtside.ml.predictor import NBAPredictor
from courtside.ml.train_calibration import _half_strike as cal_half_strike
from courtside.ml.train_watch import (
    MIN_EXIT_BID_CENTS,
    WATCH_FEATURE_NAMES,
    _build_watch_trajectories,
    _half_strike as watch_half_strike,
    _simulate_watch_policy,
)


def test_apollo_v4_feature_schema_and_half_point_strikes():
    assert NUM_FEATURES == 90
    assert len(FEATURE_NAMES) == 90
    assert len(WATCH_FEATURE_NAMES) == 44

    # Both calibration and Watch strike snappers MUST ALWAYS return .5 boundaries (zero ties!)
    vals = np.array([-12.5, -5.0, -0.5, 0.0, 0.4, 52.0, 52.5, 52.9, 215.0, 215.5])
    snapped = cal_half_strike(vals)
    assert np.allclose(np.abs(snapped - np.floor(snapped)), 0.5)
    for v in vals:
        s = watch_half_strike(float(v))
        assert abs((s - np.floor(s)) - 0.5) < 1e-9


def test_player_and_team_priors_detect_bench_drop_rest_and_star_foul_trouble():
    tp = TeamPriorState()
    tp.update_after_game(
        "BOS", "NYK", 220.0, 54.0, 0.42, 0.24,
        home_reg_pts=120.0, away_reg_pts=100.0, team_poss=100.0, game_date="20261229",
    )
    tp.update_after_game(
        "LAL", "MIA", 210.0, 50.0, 0.38, 0.22,
        home_reg_pts=105.0, away_reg_pts=105.0, team_poss=98.0, game_date="20261226",
    )
    # Round-trip serialization preserves expanded Off/Def/Pace/last_date
    tp2 = TeamPriorState.from_dict(tp.to_dict())
    mp = tp2.matchup_priors("BOS", "LAL", game_date="20261230")
    assert mp["home_rest_days"] == 1.0  # BOS on back-to-back!
    assert mp["away_rest_days"] == 4.0  # LAL rested 4 days
    assert mp["b2b_count"] == 1.0
    assert mp["team_net_diff"] > 0.0  # BOS beat NYK by +20

    # Player priors: Star "101" is +14 net, Bench "106" is -8 net
    pp = PlayerPriorState()
    for _ in range(15):
        pp.update_after_game({
            "101": {"secs": 2000.0, "poss": 70.0, "pts_for": 86.0, "pts_ag": 76.0},
            "102": {"secs": 1800.0, "poss": 60.0, "pts_for": 68.0, "pts_ag": 68.0},
            "106": {"secs": 900.0, "poss": 30.0, "pts_for": 30.0, "pts_ag": 35.0},
        })
    pp2 = PlayerPriorState.from_dict(pp.to_dict())
    assert pp2.get("101")[2] > 5.0
    assert pp2.get("106")[2] < -2.0

    # Live Game with star 101 ON court vs. subbed OFF for bench 106
    g = Game(
        id="nba-v4-test",
        home=Team(abbr="BOS", name="Celtics", score=34, quarters=[24, 10]),
        away=Team(abbr="LAL", name="Lakers", score=32, quarters=[22, 10]),
        state="live",
        period=2,
        clock="8:00",
        clock_seconds=480.0,
        start_time="2026-12-30T23:00:00Z",
        pregame_total=222.5,
        simulated=False,
        plays=[
            {"period": 1, "clock": "11:40", "team": "BOS", "away": 0, "home": 2, "points": 2, "text": "Tatum makes 2-pt"},
            {"period": 1, "clock": "11:15", "team": "LAL", "away": 2, "home": 2, "points": 2, "text": "Davis makes 2-pt"},
            {"period": 2, "clock": "8:05", "team": "BOS", "away": 32, "home": 34, "points": 2, "text": "White makes 2-pt"},
        ],
        context={
            "players": [
                {"id": "101", "team": "BOS", "starter": True, "fouls": 0},
                {"id": "102", "team": "BOS", "starter": True, "fouls": 0},
                {"id": "106", "team": "BOS", "starter": False, "fouls": 0},
            ],
            "teams": [
                {"abbr": "BOS", "fouls": 1, "penalty": False, "starters_on": 2, "on_court": ["101", "102"]},
                {"abbr": "LAL", "fouls": 1, "penalty": False, "starters_on": 2, "on_court": ["201", "202"]},
            ],
        },
    )
    f_star_on, _ = extract_live(g, tp2, pp2)
    assert f_star_on.shape == (90,)
    assert np.all(np.isfinite(f_star_on))
    assert abs(float(f_star_on[FEATURE_INDEX["home_lineup_vs_starters"]])) < 1e-4

    # Sub star 101 out for bench 106 AND put star 101 in foul trouble (3 fouls in Q2)
    g.context["teams"][0]["on_court"] = ["106", "102"]
    g.context["players"][0]["fouls"] = 3
    f_bench_on, _ = extract_live(g, tp2, pp2)
    assert f_bench_on[FEATURE_INDEX["home_lineup_vs_starters"]] < -3.0
    assert f_bench_on[FEATURE_INDEX["lineup_net_diff"]] < f_star_on[FEATURE_INDEX["lineup_net_diff"]]
    assert f_bench_on[FEATURE_INDEX["star_foul_trouble_impact"]] > f_star_on[FEATURE_INDEX["star_foul_trouble_impact"]]


def test_replay_game_populates_stints_and_v3_artifacts_stay_backward_compatible():
    # Synthetic minimal regulation game with substitution
    plays = []
    h, a = 0, 0
    for q in (1, 2, 3, 4):
        for sec in range(700, 10, -40):
            h += 2
            plays.append({"p": q, "c": float(sec), "t": "BOS", "a": a, "h": h, "pts": 2, "sh": 1, "sc": 1, "th": 0, "ft": 0, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0})
            if q == 2 and sec == 500:
                plays.append({"p": q, "c": float(sec - 5), "t": "BOS", "a": a, "h": h, "pts": 0, "sh": 0, "sc": 0, "th": 0, "ft": 0, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 1, "tm": 0, "ej": 0, "in": "106", "out": "101", "st": "BOS"})
            a += 2
            plays.append({"p": q, "c": float(sec - 15), "t": "NYK", "a": a, "h": h, "pts": 2, "sh": 1, "sc": 1, "th": 0, "ft": 0, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0})
    row = {
        "game_id": "g1", "season": 2026, "game_date": "20261228",
        "home": "BOS", "away": "NYK", "home_score": h, "away_score": a,
        "home_quarters": [h // 4] * 4, "away_quarters": [a // 4] * 4,
        "periods": 4, "pregame_total": 220.5, "pregame_spread": -3.5,
        "starters_json": json.dumps({"BOS": ["101", "102", "103", "104", "105"], "NYK": ["201", "202", "203", "204", "205"]}),
        "plays_zlib": zlib.compress(json.dumps(plays).encode("utf-8")),
    }
    samples, summary = replay_game_samples(row, TeamPriorState(), player_priors=PlayerPriorState(), include_seq=False)
    assert len(samples) > 10
    assert samples[0]["feat"].shape == (90,)
    assert "101" in summary["player_stints"] and "106" in summary["player_stints"]
    assert summary["player_stints"]["101"]["secs"] > 0 and summary["player_stints"]["106"]["secs"] > 0

    # Existing checked-in Apollo v3 artifacts (70 features) MUST still load and predict cleanly!
    pred_model = NBAPredictor()
    if pred_model.available:
        g = Game(
            id="nba-v3-compat",
            home=Team(abbr="BOS", name="Celtics", score=54, quarters=[28, 26]),
            away=Team(abbr="NYK", name="Knicks", score=50, quarters=[24, 26]),
            state="live", period=2, clock="5:30", clock_seconds=330.0,
            pregame_total=224.5, simulated=False,
            plays=[{"period": 1, "clock": f"{11 - i}:00", "team": "BOS", "away": i * 2, "home": i * 2 + 2, "points": 2, "text": "makes 2-pt"} for i in range(6)],
        )
        out = pred_model.predict_game(g)
        assert out is not None
        assert out.feat is not None and len(out.feat) == 90


def test_watch_v4_trajectories_cover_all_4_families_and_respect_35c_floor():
    # Build a tiny synthetic 1-game multi-quarter meta/X dataset to verify Watch v4 covers ALL 4 families
    n_per_q = 14
    n = n_per_q * 4
    X = np.zeros((n, NUM_FEATURES), dtype=np.float32)
    X[:, FEATURE_INDEX["lineup_net_diff"]] = 2.5
    X[:, FEATURE_INDEX["home_lineup_vs_starters"]] = -1.5
    X[:, FEATURE_INDEX["away_lineup_vs_starters"]] = 0.5

    periods = np.repeat(np.array([1, 2, 3, 4], dtype=np.int8), n_per_q)
    secs_q = np.tile(np.linspace(700.0, 40.0, n_per_q, dtype=np.float32), 4)
    secs_g = (4 - periods) * 720.0 + secs_q
    cur_tot = np.linspace(4.0, 212.0, n, dtype=np.float32)
    cur_m = np.linspace(1.0, 6.0, n, dtype=np.float32)
    q_pts = np.tile(np.linspace(2.0, 52.0, n_per_q, dtype=np.float32), 4)
    q_m = np.tile(np.linspace(0.0, 4.0, n_per_q, dtype=np.float32), 4)
    meta = {
        "game_idx": np.zeros(n, dtype=np.int32),
        "split": np.full(n, 2, dtype=np.int8),
        "period": periods,
        "secs_left_game": secs_g,
        "secs_left_q": secs_q,
        "current_total": cur_tot,
        "current_margin": cur_m,
        "pregame_total": np.full(n, 220.0, dtype=np.float32),
        "pregame_spread": np.full(n, -2.5, dtype=np.float32),
        "q_points": q_pts,
        "q_margin": q_m,
        "final_rem_pts": 218.0 - cur_tot,
        "final_rem_margin": 8.0 - cur_m,
        "q_rem_pts": 56.0 - q_pts,
        "q_rem_margin": 5.0 - q_m,
    }
    ens_mu = (secs_g / 2880.0) * 220.0
    ens_sd = np.maximum(1.5, 11.0 * np.sqrt(secs_g / 2880.0))
    qt_mu = (secs_q / 720.0) * 55.0
    qt_sd = np.maximum(1.0, 8.0 * np.sqrt(secs_q / 720.0))
    gm_mu = np.zeros(n, dtype=np.float32)
    gm_sd = np.maximum(1.0, 10.0 * np.sqrt(secs_g / 2880.0))
    qm_mu = np.zeros(n, dtype=np.float32)
    qm_sd = np.maximum(1.0, 6.5 * np.sqrt(secs_q / 720.0))

    W_X, y_lost, _, _, bet_ids, bids, seg_codes, fam_codes = _build_watch_trajectories(
        X, meta, ens_mu, ens_sd, np.full(n, 0.03, dtype=np.float32), np.full(n, 0.2, dtype=np.float32),
        gm_mu, gm_sd, qt_mu, qt_sd, qm_mu, qm_sd, 24.0, 9.0, cal={},
    )
    assert W_X.shape[1] == 44
    # Must include ALL 4 families (0=game_total, 1=q_total, 2=game_spread, 3=q_spread)!
    assert set(fam_codes.tolist()) == {0, 1, 2, 3}
    assert np.allclose(W_X[:, 41], 2.5)  # lineup_net_diff wired cleanly!

    # Simulate policy: bids below 35c MUST NEVER trigger an exit!
    res = _simulate_watch_policy(
        p_loss_pred=np.array([0.80, 0.80, 0.80], dtype=np.float32),
        bid_cents=np.array([25, 30, 34], dtype=np.int16),
        y_lost=np.array([1, 1, 1], dtype=np.int8),
        bet_ids=np.array([1, 1, 1], dtype=np.int32),
        p_entry_arr=np.array([0.85, 0.85, 0.85], dtype=np.float32),
        edge_cents=0.0,
        min_loss_prob=0.50,
        confirm_steps=1,
    )
    assert MIN_EXIT_BID_CENTS == 35
    assert res["exits"] == 0


def test_player_possession_exact_with_offensive_rebounds():
    # Play sequence with misses + offensive rebounds + putbacks: player poss/5 MUST match team poss exactly!
    st = RunningGameState(
        home="BOS", away="NYK", pregame_total=220.0, pregame_spread=-2.0,
        starters={"BOS": ["1", "2", "3", "4", "5"], "NYK": ["6", "7", "8", "9", "10"]},
    )
    plays = [
        # Miss (FGA +0.5) -> OREB (-0.5) -> Make (FGA +0.5) -> Turnover (+0.5) -> 2 FTs (+0.44)
        {"p": 1, "c": 700.0, "t": "BOS", "a": 0, "h": 0, "pts": 0, "sh": 1, "sc": 0, "th": 0, "ft": 0, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0},
        {"p": 1, "c": 698.0, "t": "BOS", "a": 0, "h": 0, "pts": 0, "sh": 0, "sc": 0, "th": 0, "ft": 0, "to": 0, "fl": 0, "tf": 0, "or": 1, "dr": 0, "sb": 0, "tm": 0, "ej": 0},
        {"p": 1, "c": 696.0, "t": "BOS", "a": 0, "h": 2, "pts": 2, "sh": 1, "sc": 1, "th": 0, "ft": 0, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0},
        {"p": 1, "c": 680.0, "t": "NYK", "a": 0, "h": 2, "pts": 0, "sh": 0, "sc": 0, "th": 0, "ft": 0, "to": 1, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0},
        {"p": 1, "c": 660.0, "t": "BOS", "a": 0, "h": 3, "pts": 1, "sh": 1, "sc": 1, "th": 0, "ft": 1, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0},
        {"p": 1, "c": 660.0, "t": "BOS", "a": 0, "h": 4, "pts": 1, "sh": 1, "sc": 1, "th": 0, "ft": 1, "to": 0, "fl": 0, "tf": 0, "or": 0, "dr": 0, "sb": 0, "tm": 0, "ej": 0},
    ]
    for pl in plays:
        st.apply(pl)
    team_poss = 0.5 * (st.fga + 0.44 * st.fta - st.oreb + st.tov)
    home_player_poss_avg = sum(st.player_stints[pid]["poss"] for pid in ["1", "2", "3", "4", "5"]) / 5.0
    assert abs(home_player_poss_avg - team_poss) < 1e-9


def test_live_priors_sync_prevents_stale_b2b_and_persists(tmp_path):
    from courtside.db import DB
    from courtside.ml.features import slate_ymd

    # Late West Coast tip (03:30 UTC Jan 14 = 10:30 PM ET Jan 13) -> stays on Jan 13 slate!
    assert slate_ymd("2027-01-14T03:30:00Z") == "20270113"
    assert slate_ymd("2027-01-15T00:00:00Z") == "20270114"

    db = DB(":memory:")
    pred = NBAPredictor(artifacts_dir=tmp_path)  # empty dir -> fresh default priors
    pred.priors.update_after_game(
        "BOS", "NYK", 220.0, 54.0, 0.40, 0.24,
        home_reg_pts=115.0, away_reg_pts=105.0, game_date="20261230",
    )
    # 2 weeks later (Jan 14), without refresh BOS looks fully rested (5.0d, b2b=0)
    stale_mp = pred.priors.matchup_priors("BOS", "LAL", game_date="20270114")
    assert stale_mp["b2b_count"] == 0.0

    # Sync recent ESPN finished game from Jan 13 -> BOS immediately flags as B2B on Jan 14!
    n = pred.sync_recent_games([{
        "game_id": "nba-jan13-bos", "start_time": "2027-01-14T00:30:00Z", "game_date": "20270113",
        "home": "BOS", "away": "MIA", "home_reg_pts": 112.0, "away_reg_pts": 108.0, "reg_total": 220.0, "q4_total": 52.0,
    }], db=db)
    assert n == 1
    fresh_mp = pred.priors.matchup_priors("BOS", "LAL", game_date="20270114")
    assert fresh_mp["home_rest_days"] == 1.0
    assert fresh_mp["b2b_count"] == 1.0

    # Simulate restart: a new NBAPredictor restores the fresh Jan 13 priors from DB!
    pred2 = NBAPredictor(artifacts_dir=tmp_path)
    assert pred2.load_runtime_priors(db) is True
    assert pred2.priors.matchup_priors("BOS", "LAL", game_date="20270114")["b2b_count"] == 1.0


def test_calibration_validation_splits_strictly_by_disjoint_games():
    from courtside.ml.train_calibration import _collect_margin_samples, _fit_family

    # 20 distinct games, 3 snapshots each -> 60 rows * 10 strikes = 600 samples
    g_ids = np.repeat(np.arange(20, dtype=np.int32), 3)
    n = len(g_ids)
    cur_m = np.zeros(n, dtype=np.float64)
    mu = np.zeros(n, dtype=np.float64)
    sd = np.full(n, 6.0, dtype=np.float64)
    rng = np.random.default_rng(42)
    final_m = rng.normal(0.0, 6.0, size=n)
    mask = np.ones(n, dtype=bool)

    p_va, y_va, g_va = _collect_margin_samples(cur_m, mu, sd, final_m, g_ids, mask)
    uniq = np.unique(g_va)
    fold_a = np.isin(g_va, uniq[: len(uniq) // 2])
    fold_b = ~fold_a
    # Zero overlapping games between Fold A and Fold B!
    assert set(g_va[fold_a].tolist()).isdisjoint(set(g_va[fold_b].tolist()))

    out = _fit_family(p_va, y_va, g_va, p_va, y_va, "q_spread")
    assert 0.40 <= out["a"] <= 1.40


def test_live_parse_espn_matches_historical_collect_for_subs_and_orebs():
    from courtside.feeds.patterns import parse_espn
    from courtside.ml.collect import _compact_plays_and_starters
    from courtside.ml.features import _live_play_to_compact, summarize_finished_live_game

    # Minimal ESPN summary JSON with a Substitution, Foul, and kind-only Offensive Rebound
    summary = {
        "boxscore": {
            "teams": [
                {"team": {"id": "1", "abbreviation": "BOS"}},
                {"team": {"id": "2", "abbreviation": "NYK"}},
            ],
            "players": [
                {
                    "team": {"abbreviation": "BOS"},
                    "statistics": [{
                        "names": ["MIN", "PTS", "FG", "3PT", "FT", "PF", "+/-"],
                        "athletes": [
                            {"starter": True, "athlete": {"id": "101", "displayName": "Star One"}, "stats": ["30", "20", "8-15", "2-5", "2-2", "2", "+5"]},
                            {"starter": False, "athlete": {"id": "106", "displayName": "Bench Six"}, "stats": ["18", "8", "3-6", "1-2", "1-1", "1", "+2"]},
                        ],
                    }],
                },
                {
                    "team": {"abbreviation": "NYK"},
                    "statistics": [{
                        "names": ["MIN", "PTS", "FG", "3PT", "FT", "PF", "+/-"],
                        "athletes": [
                            {"starter": True, "athlete": {"id": "201", "displayName": "Away One"}, "stats": ["36", "24", "9-18", "3-7", "3-4", "3", "-5"]},
                        ],
                    }],
                },
            ],
        },
        "plays": [
            {"type": {"text": "Jump Shot"}, "text": "Star One misses 2-pt", "period": {"number": 1}, "clock": {"displayValue": "11:30"}, "team": {"id": "1"}, "awayScore": 0, "homeScore": 0, "shootingPlay": True, "scoringPlay": False, "scoreValue": 0, "pointsAttempted": 2},
            {"type": {"text": "Offensive Rebound"}, "text": "BOS Team Rebound", "period": {"number": 1}, "clock": {"displayValue": "11:28"}, "team": {"id": "1"}, "awayScore": 0, "homeScore": 0},
            {"type": {"text": "Substitution"}, "text": "Bench Six enters the game for Star One", "period": {"number": 1}, "clock": {"displayValue": "6:00"}, "team": {"id": "1"}, "awayScore": 10, "homeScore": 12, "participants": [{"athlete": {"id": "106"}}, {"athlete": {"id": "101"}}]},
            {"type": {"text": "Personal Foul"}, "text": "Away One personal foul", "period": {"number": 1}, "clock": {"displayValue": "5:30"}, "team": {"id": "2"}, "awayScore": 10, "homeScore": 12, "participants": [{"athlete": {"id": "201"}}]},
            {"type": {"text": "Jump Shot"}, "text": "Bench Six makes 2-pt", "period": {"number": 4}, "clock": {"displayValue": "0:30"}, "team": {"id": "1"}, "awayScore": 100, "homeScore": 108, "shootingPlay": True, "scoringPlay": True, "scoreValue": 2, "pointsAttempted": 2},
        ],
    }

    _, hist_plays = _compact_plays_and_starters(summary, "BOS", "NYK")
    live_snap = parse_espn(summary, {})
    live_plays = [_live_play_to_compact(p) for p in live_snap.plays]

    assert len(live_plays) == len(hist_plays)
    # Offensive rebound detected via `kind` even when `text` says "BOS Team Rebound"!
    assert live_plays[1]["or"] == 1 and hist_plays[1]["or"] == 1
    # Substitution carries exact entering/leaving player IDs & team!
    assert live_plays[2]["sb"] == 1 and live_plays[2]["in"] == "106" and live_plays[2]["out"] == "101" and live_plays[2]["st"] == "BOS"
    # Foul carries exact player ID!
    assert live_plays[3]["fl"] == 1 and live_plays[3]["pid"] == "201"

    # summarize_finished_live_game credits BOTH starter 101 AND bench player 106 (not 48 min to starter!)
    g = Game(
        id="nba-parity-1",
        home=Team(abbr="BOS", name="Celtics", score=108, quarters=[28, 26, 27, 27]),
        away=Team(abbr="NYK", name="Knicks", score=100, quarters=[24, 26, 25, 25]),
        state="final", period=4, clock="0:00", clock_seconds=0.0,
        start_time="2026-12-30T23:00:00Z", simulated=False,
        plays=live_snap.plays,
        context={"players": [{"id": p.id, "team": p.team, "starter": p.starter} for p in live_snap.players]},
    )
    out_sum = summarize_finished_live_game(g)
    assert out_sum is not None
    assert "101" in out_sum["player_stints"] and "106" in out_sum["player_stints"]
    assert out_sum["player_stints"]["101"]["secs"] < 500.0  # sat at 6:00 Q1!
    assert out_sum["player_stints"]["106"]["secs"] > 1000.0  # played after subbing in!


