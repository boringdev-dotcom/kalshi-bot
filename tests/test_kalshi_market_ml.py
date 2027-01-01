"""Unit tests for Phase 4 historical Kalshi NBA collector and Apollo Market / Real-Bid Watch trainer."""

from __future__ import annotations

import numpy as np

from courtside.ml.collect_kalshi import parse_candlesticks, parse_kalshi_nba_market
from courtside.ml.train_market import (
    MARKET_FEATURE_NAMES,
    REAL_WATCH_FEATURE_NAMES,
    _eval_maker_portfolio,
    _eval_portfolio,
    _game_bootstrap_ci,
)


def test_parse_kalshi_nba_market_covers_totals_and_spreads():
    m_tot = {
        "ticker": "KXNBATOTAL-26DEC31ORLIND-249",
        "event_ticker": "KXNBATOTAL-26DEC31ORLIND",
        "open_time": "2026-12-31T20:00:00Z",
        "close_time": "2026-12-31T22:30:00Z",
        "result": "no",
        "floor_strike": 248.5,
        "volume_fp": "123.5",
    }
    p_tot = parse_kalshi_nba_market(m_tot, "KXNBATOTAL", tier="live")
    assert p_tot is not None
    assert p_tot["slate_ymd"] == "20261231"
    assert p_tot["game_code"] == "ORLIND"
    assert p_tot["segment"] == "game" and p_tot["kind"] == "total"
    assert p_tot["strike"] == 248.5 and p_tot["result"] == "no" and p_tot["volume"] == 123.5

    m_qsp = {
        "ticker": "KXNBA3QSPREAD-26NOV24DALDEN-DEN5",
        "event_ticker": "KXNBA3QSPREAD-26NOV24DALDEN",
        "open_time": "2026-11-25T03:00:00Z",
        "close_time": "2026-11-25T04:00:00Z",
        "result": "yes",
        "floor_strike": 4.5,
        "volume": 55,
    }
    p_qsp = parse_kalshi_nba_market(m_qsp, "KXNBA3QSPREAD", tier="historical")
    assert p_qsp is not None
    assert p_qsp["slate_ymd"] == "20261124"
    assert p_qsp["segment"] == "q3" and p_qsp["kind"] == "spread" and p_qsp["team"] == "DEN"
    assert p_qsp["strike"] == 4.5 and p_qsp["result"] == "yes"

    # Unsettled market is ignored
    assert parse_kalshi_nba_market({**m_tot, "result": ""}, "KXNBATOTAL", tier="live") is None


def test_parse_candlesticks_normalizes_both_live_and_historical_schemas():
    live_raw = [
        {"end_period_ts": 1798755660, "yes_bid": {"close_dollars": "0.1400"}, "yes_ask": {"close_dollars": "0.1600"}, "volume_fp": "42.50"},
        {"end_period_ts": 1798755600, "yes_bid": {"close_dollars": "0.1200"}, "yes_ask": {"close_dollars": "0.1500"}, "volume_fp": "10.00"},
    ]
    hist_raw = [
        {"end_period_ts": 1795579920, "yes_bid": {"close": "0.7800"}, "yes_ask": {"close": "0.8100"}, "volume": "49.20"},
        {"end_period_ts": 1795579860, "yes_bid": {"close": "0.6500"}, "yes_ask": {"close": "0.9200"}, "volume": "0.00"},
    ]
    c_live = parse_candlesticks(live_raw)
    c_hist = parse_candlesticks(hist_raw)
    # Sorted chronologically, integer cents
    assert c_live == [[1798755600, 12, 15, 10.0], [1798755660, 14, 16, 42.5]]
    assert c_hist == [[1795579860, 65, 92, 0.0], [1795579920, 78, 81, 49.2]]


def test_market_portfolio_evaluator_enforces_bucket_dedup_and_slippage():
    assert len(MARKET_FEATURE_NAMES) == 29
    assert len(REAL_WATCH_FEATURE_NAMES) == 30

    # Two offers in the SAME (game=1, seg=2, total) bucket -> only the first chronological one is taken!
    probs = np.array([0.89, 0.91, 0.88], dtype=np.float64)
    asks = np.array([84, 85, 83], dtype=np.int16)
    y = np.array([1, 1, 0], dtype=np.int8)
    gids = np.array([1, 1, 2], dtype=np.int32)
    segs = np.array([2, 2, 0], dtype=np.int8)
    fams = np.array([1, 1, 0], dtype=np.int8)  # 1=q_total, 0=game_total
    tks = np.array([10, 11, 20], dtype=np.int32)
    ts = np.array([1000, 1060, 1120], dtype=np.int64)

    res0 = _eval_portfolio(probs, asks, y, gids, segs, fams, tks, ts, min_ev_cents=0.5, extra_slip_cents=0.0)
    res1 = _eval_portfolio(probs, asks, y, gids, segs, fams, tks, ts, min_ev_cents=0.5, extra_slip_cents=1.0)
    assert res0["entries"] == 2 and res0["games"] == 2
    assert res0["win_rate"] == 0.5
    assert res1["pnl_usd"] < res0["pnl_usd"]

    lo, hi = _game_bootstrap_ci(np.array([0.15, -0.84, 0.14, 0.16]), np.array([1, 2, 3, 4]), metric="sum")
    assert lo <= hi


def test_maker_portfolio_strict_vs_swept_and_ttl():
    # 3 chronological offers across 2 games:
    # i=0 (game 1, t=1000): bid=64, ask=68 -> improve_1c posts L=65. fut_ask=70, fut_bid_vol=67 -> NOT filled!
    # i=1 (game 1, t=1060): within 180s TTL of i=0 -> skipped because order still resting!
    # i=2 (game 1, t=1200): after TTL -> bid=64, ask=68 -> posts L=65. fut_ask=66, fut_bid_vol=64 -> swept fills, strict does NOT!
    # i=3 (game 2, t=1260): bid=70, ask=74 -> posts L=71. fut_ask=71, fut_bid_vol=70 -> BOTH strict & swept fill!
    probs = np.array([0.68, 0.68, 0.68, 0.74], dtype=np.float64)
    mids = np.array([0.66, 0.66, 0.66, 0.72], dtype=np.float64)
    bids = np.array([64, 64, 64, 70], dtype=np.int16)
    asks = np.array([68, 68, 68, 74], dtype=np.int16)
    fut_ask = np.array([70, 60, 66, 71], dtype=np.int16)
    fut_bid_v = np.array([67, 59, 64, 70], dtype=np.int16)
    y = np.array([1, 1, 1, 1], dtype=np.int8)
    gids = np.array([1, 1, 1, 2], dtype=np.int32)
    segs = np.array([0, 0, 0, 0], dtype=np.int8)
    fams = np.array([0, 0, 0, 0], dtype=np.int8)
    tks = np.array([10, 10, 10, 20], dtype=np.int32)
    ts = np.array([1000, 1060, 1200, 1260], dtype=np.int64)

    res_swept = _eval_maker_portfolio(
        probs, mids, bids, asks, fut_ask, fut_bid_v, y, gids, segs, fams, tks, ts,
        mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5,
    )
    res_strict = _eval_maker_portfolio(
        probs, mids, bids, asks, fut_ask, fut_bid_v, y, gids, segs, fams, tks, ts,
        mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5,
    )
    assert res_swept["posted"] == 3 and res_swept["filled"] == 2
    assert res_strict["posted"] == 3 and res_strict["filled"] == 1
    assert res_swept["pnl_usd"] > res_strict["pnl_usd"] > 0.0
