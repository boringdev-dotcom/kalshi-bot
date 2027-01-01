"""Unit tests for Daily Weather (`KXHIGH*`) bucket math, collector parsers & zero-leakage backtester."""

from __future__ import annotations

import math

import numpy as np

from courtside.weather.collect_weather import parse_weather_candles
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


def test_d_minus_1_checkpoint_never_leaks_day0_forecast_or_same_day_obs():
    st = STATION_BY_SERIES["KXHIGHNY"]
    bias = StationBiasState()
    # Deliberately plant wildly different Day-0 (99F) vs Day-1 (50F) values to prove D-1 ignores Day-0!
    om = {
        "hour": list(range(24)),
        "temperature_2m_gfs_seamless": [99.0] * 24,
        "temperature_2m_previous_day1_gfs_seamless": [50.0] * 24,
        "temperature_2m_previous_day2_gfs_seamless": [48.0] * 24,
        "temperature_2m_ecmwf_ifs025": [99.0] * 24,
        "temperature_2m_previous_day1_ecmwf_ifs025": [52.0] * 24,
        "temperature_2m_previous_day2_ecmwf_ifs025": [50.0] * 24,
    }
    fake_obs = [[1798730000, 99.0, 40.0, 5.0, 180.0, 0]]
    feat_dm1, ens_dm1, obs_max_dm1, _ = _extract_temp_features(st, "2026-12-31", -1, 18, 1798671600, om, fake_obs, bias)
    # Must see ONLY 50F & 52F -> mean 51.0F (never 99F!) and obs_max must be None!
    assert math.isclose(ens_dm1, 51.0, abs_tol=1e-6)
    assert obs_max_dm1 is None
    assert feat_dm1[2] == 0.0 and feat_dm1[3] == 0.0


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
