"""Unit tests for Pre-Game NBA Player Props collector, injury/trade state tracking, and backtester."""

from __future__ import annotations

import numpy as np

from courtside.props.collect_props import (
    normalize_player_name,
    parse_espn_boxscore,
    parse_prop_candles,
    parse_prop_market,
)
from courtside.props.train_props import (
    PF_IDX,
    PlayerHistoryState,
    _pregame_quote_and_future,
    eval_props_maker,
    eval_props_taker,
)


def test_parse_prop_market_and_name_normalization():
    assert normalize_player_name("Nikola Jokić") == "nikola jokic"
    assert normalize_player_name("Jaren Jackson Jr.") == "jaren jackson"
    assert normalize_player_name("Shai Gilgeous-Alexander") == "shai gilgeous alexander"

    raw = {
        "ticker": "KXNBAPTS-27JAN01SASWAS-SASTHARRIS23-25",
        "event_ticker": "KXNBAPTS-27JAN01SASWAS",
        "title": "Tobias Harris: 25+ points",
        "floor_strike": 24.5,
        "result": "no",
        "open_time": "2027-01-01T18:00:00Z",
        "close_time": "2027-01-02T03:00:00Z",
    }
    p = parse_prop_market(raw, "KXNBAPTS", "live")
    assert p is not None
    assert p["stat_kind"] == "pts" and p["slate_ymd"] == "20270101" and p["game_code"] == "SASWAS"
    assert p["norm_name"] == "tobias harris" and p["strike"] == 24.5 and p["team_hint"] == "SAS"

    # Strictly pre-game candle filter drops anything after tip-off!
    cands = parse_prop_candles([
        {"end_period_ts": 1000, "yes_bid": {"close_dollars": "0.42"}, "yes_ask": {"close_dollars": "0.44"}, "volume_fp": "12"},
        {"end_period_ts": 2000, "yes_bid": {"close_dollars": "0.95"}, "yes_ask": {"close_dollars": "0.97"}, "volume_fp": "999"},
    ], max_ts=1500)
    assert len(cands) == 1 and cands[0][0] == 1000


def test_player_history_tracks_injury_return_and_midseason_trade_causally():
    st = PlayerHistoryState()
    t0 = 1790000000
    # Game 1: Player P1 plays 34 mins, 24 pts for BOS
    st.update_after_game(t0, [{
        "player_id": "p1", "team": "BOS", "opp": "NYK", "is_home": 1, "starter": 1, "dnp": 0,
        "mins": 34.0, "pts": 24, "reb": 6, "ast": 5, "tpm": 3, "fga": 18, "tpa": 8, "fta": 4, "tov": 2,
    }])
    # Games 2, 3, 4: BOS plays 3 games while P1 is injured (DNP)!
    for k in (1, 2, 3):
        st.update_after_game(t0 + k * 2 * 86400, [{
            "player_id": "p1", "team": "BOS", "opp": "MIA", "is_home": 1, "starter": 0, "dnp": 1,
            "mins": 0.0, "pts": 0, "reb": 0, "ast": 0, "tpm": 0, "fga": 0, "tpa": 0, "fta": 0, "tov": 0,
        }])

    # Game 5: P1 returns from injury for BOS!
    f_ret = st.build_features(
        pid="p1", team="BOS", opp="LAL", is_home=1, is_starter=1, start_ts=t0 + 8 * 86400,
        pregame_total=225.0, team_spread=-4.5, missing_stats={"mins": 0.0, "pts": 0.0, "reb": 0.0, "ast": 0.0, "tpa": 0.0},
    )
    assert f_ret[PF_IDX["team_games_missed"]] == 3.0
    assert f_ret[PF_IDX["games_since_return"]] == 0.0  # 1st game back!
    assert f_ret[PF_IDX["days_since_last_played"]] == 8.0
    assert f_ret[PF_IDX["games_with_team"]] == 1.0

    # Game 6: P1 gets TRADED to LAL! Skill rates persist, tenure resets to 0!
    f_trade = st.build_features(
        pid="p1", team="LAL", opp="DEN", is_home=0, is_starter=1, start_ts=t0 + 10 * 86400,
        pregame_total=230.0, team_spread=3.5, missing_stats={"mins": 32.0, "pts": 26.0, "reb": 7.0, "ast": 6.0, "tpa": 7.0},
    )
    assert f_trade[PF_IDX["games_with_team"]] == 0.0
    assert f_trade[PF_IDX["pts_p36_40g"]] > 20.0  # Personal talent carried over!
    assert f_trade[PF_IDX["missing_team_pts"]] == 26.0


def test_pregame_quote_never_reads_in_game_candles_and_evaluators_work():
    tip = 10000
    candles = [
        [tip - 3000, 40, 42, 10.0],
        [tip - 1200, 44, 46, 25.0],  # T - 20m entry
        [tip - 300, 43, 45, 15.0],   # T - 5m strictly pre-game future candle
        [tip + 600, 10, 12, 500.0],  # IN-GAME candle -> MUST be ignored!
    ]
    q = _pregame_quote_and_future(candles, tip)
    assert q is not None
    assert q["entry_ts"] == tip - 1200 and q["yb"] == 44 and q["ya"] == 46
    assert len(q["fut_pre"]) == 1 and q["fut_pre"][0][0] == tip - 300

    # Evaluator dedupes multiple strikes for same (slate, player, stat)
    probs = np.array([0.55, 0.52, 0.65], dtype=np.float64)
    mids = np.array([0.45, 0.46, 0.58], dtype=np.float64)
    bids = np.array([44, 45, 57], dtype=np.int16)
    asks = np.array([46, 47, 59], dtype=np.int16)
    fask = np.array([45, 48, 60], dtype=np.int16)
    fbidv = np.array([44, 46, 56], dtype=np.int16)
    y = np.array([1, 0, 1], dtype=np.int8)
    dids = np.array([1, 1, 2], dtype=np.int32)
    psids = np.array([0, 0, 1], dtype=np.int32)
    ts = np.array([1000, 1000, 2000], dtype=np.int64)

    tk = eval_props_taker(probs, asks, y, dids, psids, ts, min_ev_cents=1.0)
    assert tk["entries"] == 2 and tk["win_rate"] == 1.0 and tk["pnl_usd"] > 0.0

    mk_sw = eval_props_maker(probs, mids, bids, asks, fask, fbidv, y, dids, psids, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5)
    mk_st = eval_props_maker(probs, mids, bids, asks, fask, fbidv, y, dids, psids, mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5)
    assert mk_sw["filled"] == 2 and mk_st["filled"] == 1


def test_parse_espn_boxscore_extracts_stats_and_dnp():
    summary = {
        "boxscore": {
            "players": [{
                "team": {"abbreviation": "SA"},
                "statistics": [{
                    "labels": ["MIN", "PTS", "FG", "3PT", "FT", "REB", "AST", "TO", "STL", "BLK"],
                    "athletes": [
                        {"athlete": {"id": "101", "displayName": "Victor Wembanyama"}, "starter": True, "didNotPlay": False, "stats": ["32", "31", "12-22", "3-7", "4-5", "13", "3", "4", "1", "4"]},
                        {"athlete": {"id": "102", "displayName": "Bench Player"}, "starter": False, "didNotPlay": True, "stats": []},
                    ],
                }],
            }]
        }
    }
    rows = parse_espn_boxscore(summary, "401999", "SAS", "CHA")
    assert len(rows) == 2
    assert rows[0][3] == "victor wembanyama" and rows[0][4] == "SAS" and rows[0][9] == 32.0 and rows[0][10] == 31 and rows[0][13] == 3
    assert rows[1][8] == 1 and rows[1][9] == 0.0
