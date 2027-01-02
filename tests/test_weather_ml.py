"""Unit tests for Daily Weather (`KXHIGH*`) bucket math, collector parsers & zero-leakage backtester."""

from __future__ import annotations

import math

import numpy as np

from courtside.weather.collect_weather import parse_iem_nbs_csv, parse_weather_candles
from courtside.weather.stations import (
    STATION_BY_SERIES,
    WEATHER_STATIONS,
    bucket_prob_yes,
    parse_event_date,
    parse_weather_market,
)
from courtside.weather.train_weather import (
    StationBiasState,
    _extract_temp_features,
    eval_weather_maker_portfolio,
    eval_weather_taker_portfolio,
)


def test_weather_bucket_probabilities_partition_unity_and_respect_obs_floor():
    # Exact 6-bucket Kalshi KXHIGHNY partition: <=41, 42-43, 44-45, 46-47, 48-49, >=50
    buckets = [(None, 41), (42, 43), (44, 45), (46, 47), (48, 49), (50, None)]
    probs = [bucket_prob_yes(46.2, 2.1, lo, hi) for lo, hi in buckets]
    assert math.isclose(sum(probs), 1.0, abs_tol=1e-3)
    # Peak bucket 46-47 has highest probability
    assert probs[3] == max(probs)

    # Once airport thermometer already hit 48.6F (clearing 0.5F METAR/CLI rounding tolerance -> T >= 48),
    # all buckets <= 46-47 are near-zero and 48-49 + >=50 capture >99%!
    probs_obs = [bucket_prob_yes(46.2, 2.1, lo, hi, obs_max_so_far=48.6) for lo, hi in buckets]
    assert probs_obs[0] < 0.01 and probs_obs[1] < 0.01 and probs_obs[2] < 0.01 and probs_obs[3] < 0.01
    assert probs_obs[4] + probs_obs[5] > 0.99


def test_parse_weather_market_and_candles():
    assert len(WEATHER_STATIONS) == 10
    assert parse_event_date("KXHIGHNY-26DEC31") == "2026-12-31"

    m_less = {
        "ticker": "KXHIGHNY-26DEC31-T42", "event_ticker": "KXHIGHNY-26DEC31",
        "strike_type": "less", "floor_strike": None, "cap_strike": 42,
        "result": "no", "open_time": "2026-12-30T15:00:00Z", "close_time": "2027-01-01T04:59:00Z",
        "volume_fp": "1200.0",
    }
    m_bet = {**m_less, "ticker": "KXHIGHNY-26DEC31-B46.5", "strike_type": "between", "floor_strike": 46, "cap_strike": 47, "result": "yes"}
    m_gt = {**m_less, "ticker": "KXHIGHNY-26DEC31-T49", "strike_type": "greater", "floor_strike": 49, "cap_strike": None, "result": "no"}

    p_l = parse_weather_market(m_less, "KXHIGHNY", "live")
    p_b = parse_weather_market(m_bet, "KXHIGHNY", "live")
    p_g = parse_weather_market(m_gt, "KXHIGHNY", "live")
    assert p_l["lo_int"] is None and p_l["hi_int"] == 41
    assert p_b["lo_int"] == 46 and p_b["hi_int"] == 47
    assert p_g["lo_int"] == 50 and p_g["hi_int"] is None

    cands = parse_weather_candles([
        {"end_period_ts": 200, "yes_bid": {"close_dollars": "0.42"}, "yes_ask": {"close_dollars": "0.44"}, "volume_fp": "50"},
        {"end_period_ts": 100, "yes_bid": {"close": "0.38"}, "yes_ask": {"close": "0.41"}, "volume": "25"},
    ])
    assert cands == [[100, 38, 41, 25.0], [200, 42, 44, 50.0]]


def test_openmeteo_day0_and_future_mos_are_strictly_banned_at_all_checkpoints():
    st = STATION_BY_SERIES["KXHIGHNY"]
    bias = StationBiasState()
    # Plant poisoned 999.0F in Open-Meteo Day-0 to prove it is NEVER read at D-1, 08:00, OR 14:00!
    om = {
        "hour": list(range(24)),
        "temperature_2m_gfs_seamless": [999.0] * 24,
        "temperature_2m_previous_day1_gfs_seamless": [50.0] * 24,
        "temperature_2m_previous_day2_gfs_seamless": [48.0] * 24,
        "temperature_2m_ecmwf_ifs025": [999.0] * 24,
        "temperature_2m_previous_day1_ecmwf_ifs025": [52.0] * 24,
        "temperature_2m_previous_day2_ecmwf_ifs025": [50.0] * 24,
    }
    cp_ts_08h = 1798722000  # 2026-12-31 08:00 EST (13:00Z)
    mos_runs = [
        {"rt": cp_ts_08h - 7 * 3600, "txn": 53.0, "xnd": 1.5, "max_tmp": 52.0, "aft_sky": 40.0, "aft_wsp": 8.0, "aft_sol": 25.0, "hr": {"8": 44.0}},
        # Issued only 30 min before checkpoint (inside 90-min publication buffer!) -> MUST be ignored!
        {"rt": cp_ts_08h - 1800, "txn": 999.0, "xnd": 1.0, "max_tmp": 999.0, "aft_sky": 0.0, "aft_wsp": 0.0, "aft_sol": 0.0, "hr": {"8": 999.0}},
        # Issued after checkpoint -> MUST be ignored!
        {"rt": cp_ts_08h + 3600, "txn": 999.0, "xnd": 1.0, "max_tmp": 999.0, "aft_sky": 0.0, "aft_wsp": 0.0, "aft_sol": 0.0, "hr": {"8": 999.0}},
    ]
    fake_obs = [[cp_ts_08h - 1200, 46.0, 35.0, 6.0, 180.0, 20]]

    # 1. D-1 18:00: no obs, no Day-0, no future MOS
    feat_dm1, base_dm1, obs_max_dm1, _ = _extract_temp_features(st, "2026-12-31", -1, 18, cp_ts_08h - 14 * 3600, om, fake_obs, bias, mos_runs=mos_runs)
    assert math.isclose(base_dm1, 51.0, abs_tol=1e-6)
    assert obs_max_dm1 is None and feat_dm1[2] == 0.0 and feat_dm1[3] == 0.0

    # 2. D 08:00: uses strictly causal 06Z NBS (`53.0F`) + causal ASOS (`46.0F`), NEVER 999.0F!
    feat_08, base_08, obs_max_08, obs_res_08 = _extract_temp_features(st, "2026-12-31", 0, 8, cp_ts_08h, om, fake_obs, bias, mos_runs=mos_runs)
    assert math.isclose(base_08, 53.0, abs_tol=1e-6)
    assert math.isclose(obs_max_08 or 0.0, 46.0, abs_tol=1e-6)
    assert math.isclose(obs_res_08, 2.0, abs_tol=1e-6)  # 46F actual - 44F NBS 8am pred!
    assert all(abs(x) < 200.0 for x in feat_08)


def test_parse_iem_nbs_csv_extracts_daytime_high_and_west_coast_local_hours():
    sample_csv = (
        "runtime,ftime,model,tmp,dpt,wdr,wsp,sky,sol,txn,xnd\n"
        "2026-12-30 06:00:00,2026-12-30 18:00:00,NBS,61,48,240,8,20,45,,\n"
        "2026-12-30 06:00:00,2026-12-30 21:00:00,NBS,65,49,250,10,15,50,,\n"
        "2026-12-30 06:00:00,2026-12-31 00:00:00,NBS,63,50,250,9,10,10,66.0,1.5\n"
        "2026-12-30 06:00:00,2026-12-31 12:00:00,NBS,54,48,200,4,30,0,53.0,3.0\n"
    )
    parsed = parse_iem_nbs_csv(sample_csv, "America/Los_Angeles")
    assert "2026-12-30" in parsed
    run = parsed["2026-12-30"][0]
    assert run["txn"] == 66.0 and run["xnd"] == 1.5
    assert run["max_tmp"] == 65.0
    assert run["hr"].get("13") == 65.0  # 21:00Z = 13:00 PST!


def test_weather_taker_and_maker_evaluators():
    probs = np.array([0.62, 0.65, 0.72], dtype=np.float64)
    mids = np.array([0.55, 0.56, 0.68], dtype=np.float64)
    bids = np.array([54, 55, 67], dtype=np.int16)
    asks = np.array([56, 57, 69], dtype=np.int16)
    fask = np.array([55, 58, 70], dtype=np.int16)
    fbidv = np.array([54, 56, 66], dtype=np.int16)
    y = np.array([1, 0, 1], dtype=np.int8)
    dids = np.array([1, 1, 2], dtype=np.int32)
    cids = np.array([0, 0, 0], dtype=np.int32)
    ts = np.array([1000, 1100, 50000], dtype=np.int64)

    # Max 1 entry per (date, city) -> i=0 taken, i=1 deduped, i=2 taken -> 2 wins!
    tk = eval_weather_taker_portfolio(probs, asks, y, dids, cids, ts, min_ev_cents=1.0)
    assert tk["entries"] == 2 and tk["win_rate"] == 1.0 and tk["pnl_usd"] > 0.0

    # Maker improve_1c: i=0 posts L=55 -> fask=55 fills strict & swept; i=2 posts L=68 -> fask=70, fbidv=66 fills swept ONLY!
    mk_sw = eval_weather_maker_portfolio(probs, mids, bids, asks, fask, fbidv, y, dids, cids, ts, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5)
    mk_st = eval_weather_maker_portfolio(probs, mids, bids, asks, fask, fbidv, y, dids, cids, ts, mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5)
    assert mk_sw["filled"] == 2 and mk_st["filled"] == 1
