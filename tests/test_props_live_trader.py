"""Unit tests for the live zero-LLM Surprise Starter trader and Kalshi Maker/cancel methods."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from courtside.kalshi.client import KalshiClient
from courtside.props.live_trader import (
    PromoConfig,
    SurpriseStarterDB,
    SurpriseStarterTrader,
    compute_player_starter_stats,
    detect_surprise_starters,
    exact_kalshi_fee_usd,
    parse_nba_daily_lineups,
    parse_open_prop_market,
    select_best_rung,
    size_contracts,
)


def _mock_kalshi_client(handler) -> KalshiClient:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    k = KalshiClient("key-id", pem)
    k._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    k._next_read = 0.0
    return k


def test_kalshi_resting_maker_and_cancel_with_shard_funding():
    calls: list[tuple[str, str, dict[str, Any]]] = []
    shards = {0: 5.0, 3: 200.0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/trade-api/v2")
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, path, body))
        if path.startswith("/markets/"):
            return httpx.Response(200, json={"market": {"ticker": "KXNBAPTS-X", "exchange_index": 0}})
        if path == "/portfolio/balance":
            return httpx.Response(
                200,
                json={
                    "balance": round(sum(shards.values()) * 100),
                    "balance_breakdown": [{"exchange_index": i, "balance": f"{b:.4f}"} for i, b in shards.items()],
                },
            )
        if path == "/portfolio/intra_exchange_instance_transfer":
            amt = body["amount"] / 10_000
            shards[body["source_exchange_shard"]] -= amt
            shards[body["destination_exchange_shard"]] += amt
            return httpx.Response(200, json={"transfer_id": "tr1"})
        if request.method == "POST" and path == "/portfolio/events/orders":
            assert body["time_in_force"] == "good_till_canceled"
            assert body["post_only"] is True
            assert body["side"] == "bid"
            assert body["price"] == "0.4900"
            return httpx.Response(201, json={"order_id": "ord-m1", "status": "resting", "fill_count": "0"})
        if request.method == "GET" and path == "/portfolio/orders":
            return httpx.Response(200, json={"orders": [{"order_id": "ord-m1", "status": "resting"}]})
        if request.method == "DELETE" and path == "/portfolio/events/orders/ord-m1":
            return httpx.Response(200, json={"order_id": "ord-m1", "status": "canceled"})
        return httpx.Response(404, json={})

    async def _run():
        k = _mock_kalshi_client(handler)
        try:
            res = await k.place_resting_order("KXNBAPTS-X", "over", "buy", 15, 49, post_only=True)
            assert res["order_id"] == "ord-m1"
            assert res["status"] == "resting"
            assert res["filled"] == 0.0
            ords = await k.open_orders(ticker="KXNBAPTS-X")
            assert len(ords) == 1 and ords[0]["order_id"] == "ord-m1"
            c = await k.cancel_order("ord-m1")
            assert c["status"] == "canceled"
        finally:
            await k.aclose()

    asyncio.run(_run())
    assert any(m == "POST" and p == "/portfolio/intra_exchange_instance_transfer" for m, p, _ in calls)
    assert any(m == "DELETE" and p == "/portfolio/events/orders/ord-m1" for m, p, _ in calls)


def test_size_contracts_respects_exact_kalshi_fee_cap():
    for stake in (5.0, 10.0, 25.0):
        for price in (35, 49, 50, 65, 74):
            for maker in (False, True):
                n = size_contracts(stake, price, maker=maker)
                assert n >= 1
                total = n * (price / 100.0) + exact_kalshi_fee_usd(n, price, maker=maker)
                assert total <= stake + 1e-9
                nxt = (n + 1) * (price / 100.0) + exact_kalshi_fee_usd(n + 1, price, maker=maker)
                assert nxt > stake - 1e-9


def test_surprise_starter_detection_and_causal_filters():
    now_ts = 1_800_000_000
    tip_ts = now_ts + 15 * 60  # T-15m

    # Build 10 prior games strictly before 20270102
    rows: list[dict[str, Any]] = []
    for i in range(10):
        ymd = f"202612{10 + i:02d}"
        ts = now_ts - (20 - i) * 86400
        # Bench wing: 1/10 starts -> promo = 0.90 (QUALIFIES!)
        rows.append({
            "espn_id": f"g{i}", "player_id": "p_bench", "player_name": "Isaiah Joe",
            "norm_name": "isaiah joe", "team": "DET", "slate_ymd": ymd, "start_ts": ts,
            "starter": 1 if i == 0 else 0, "mins": 22.0, "pts": 11,
        })
        # Swing starter: 3/10 starts -> promo = 0.70 (REJECT!)
        rows.append({
            "espn_id": f"g{i}", "player_id": "p_swing", "player_name": "Duncan Robinson",
            "norm_name": "duncan robinson", "team": "DET", "slate_ymd": ymd, "start_ts": ts,
            "starter": 1 if i < 3 else 0, "mins": 24.0, "pts": 12,
        })
        # Inactive star: 25 PPG
        rows.append({
            "espn_id": f"g{i}", "player_id": "p_star", "player_name": "Cade Cunningham",
            "norm_name": "cade cunningham", "team": "DET", "slate_ymd": ymd, "start_ts": ts,
            "starter": 1, "mins": 35.0, "pts": 25,
        })
    # Also add a row ON today's slate that MUST be ignored by causal filter
    rows.append({
        "espn_id": "g_today", "player_id": "p_bench", "player_name": "Isaiah Joe",
        "norm_name": "isaiah joe", "team": "DET", "slate_ymd": "20270102", "start_ts": tip_ts,
        "starter": 1, "mins": 30.0, "pts": 20,
    })

    hist = compute_player_starter_stats(rows, before_slate_ymd="20270102")

    nba_payload = {
        "games": [
            {
                "gameId": "0022600500",
                "gameStatus": 1,
                "gameStatusText": "7:00 pm ET",
                "awayTeam": {"teamAbbreviation": "ORL", "players": []},
                "homeTeam": {
                    "teamAbbreviation": "DET",
                    "players": [
                        {"personId": 1, "playerName": "Isaiah Joe", "lineupStatus": "Confirmed", "rosterStatus": "Active", "position": "SG", "timestamp": "2027-01-02T18:45:00"},
                        {"personId": 2, "playerName": "Duncan Robinson", "lineupStatus": "Confirmed", "rosterStatus": "Active", "position": "SF", "timestamp": "2027-01-02T18:45:00"},
                        {"personId": 3, "playerName": "Cade Cunningham", "lineupStatus": "Confirmed", "rosterStatus": "Inactive", "position": "", "timestamp": "2027-01-02T18:45:00"},
                        {"personId": 4, "playerName": "Bench Guy", "lineupStatus": "Expected", "rosterStatus": "Active", "position": "PF", "timestamp": ""},
                    ],
                },
            }
        ]
    }
    nba_games = parse_nba_daily_lineups(nba_payload)
    espn_sched = [{"espn_id": "401", "away": "ORL", "home": "DET", "game_key": "ORL@DET", "slate_ymd": "20270102", "start_ts": tip_ts, "state": "pre", "completed": False}]
    cfg = PromoConfig()

    trigs = detect_surprise_starters(nba_games, espn_sched, hist, cfg, now_ts=now_ts)
    assert len(trigs) == 1
    assert trigs[0]["player_name"] == "Isaiah Joe"
    assert trigs[0]["starter_promo"] == 0.9
    assert trigs[0]["star_out_pts"] == 25.0

    # Once game goes live (gameStatus=2 or ESPN state="in"), MUST trigger 0!
    nba_games[0]["game_status"] = 2
    assert detect_surprise_starters(nba_games, espn_sched, hist, cfg, now_ts=now_ts) == []


def test_select_best_rung_filters_band_spread_and_team_hint():
    raw_markets = [
        # Too expensive (78c > 74c)
        {"ticker": "KXNBAPTS-27JAN02ORLDET-DETIJOE11-10", "event_ticker": "KXNBAPTS-27JAN02ORLDET", "title": "Isaiah Joe: 10+ points", "floor_strike": 9.5, "yes_bid_dollars": "0.75", "yes_ask_dollars": "0.78", "status": "active"},
        # Closest to 50c inside band (48/51c, sp=3c) -> WINNER!
        {"ticker": "KXNBAPTS-27JAN02ORLDET-DETIJOE11-15", "event_ticker": "KXNBAPTS-27JAN02ORLDET", "title": "Isaiah Joe: 15+ points", "floor_strike": 14.5, "yes_bid_dollars": "0.48", "yes_ask_dollars": "0.51", "status": "active"},
        # Wide spread (34/40c, sp=6c > 4c) -> REJECT
        {"ticker": "KXNBAPTS-27JAN02ORLDET-DETIJOE11-20", "event_ticker": "KXNBAPTS-27JAN02ORLDET", "title": "Isaiah Joe: 20+ points", "floor_strike": 19.5, "yes_bid_dollars": "0.34", "yes_ask_dollars": "0.40", "status": "active"},
        # Wrong team hint (ORL instead of DET) -> REJECT
        {"ticker": "KXNBAPTS-27JAN02ORLDET-ORLIJOE11-14", "event_ticker": "KXNBAPTS-27JAN02ORLDET", "title": "Isaiah Joe: 14+ points", "floor_strike": 13.5, "yes_bid_dollars": "0.49", "yes_ask_dollars": "0.51", "status": "active"},
    ]
    parsed = [m for m in (parse_open_prop_market(r, "KXNBAPTS") for r in raw_markets) if m]
    best = select_best_rung(parsed, slate_ymd="20270102", norm_name="isaiah joe", team="DET", opp="ORL", stat_kind="pts", cfg=PromoConfig())
    assert best is not None
    assert best["ticker"] == "KXNBAPTS-27JAN02ORLDET-DETIJOE11-15"


def test_end_to_end_hybrid_maker_then_t5m_fallback_and_settlement(tmp_path: Path):
    db_path = tmp_path / "promo.sqlite"
    now_ts = int(time.time())
    tip_ts = now_ts + 15 * 60  # T-15m -> posts Maker!

    # Seed 10 prior games in SQLite so no ESPN bootstrap is needed
    db = SurpriseStarterDB(db_path)
    for i in range(10):
        db.save_espn_game(
            f"g{i}", f"202612{10 + i:02d}", now_ts - (20 - i) * 86400, "ORL", "DET",
            [(f"g{i}", "p1", "Isaiah Joe", "isaiah joe", "DET", "ORL", 1, 1 if i == 0 else 0, 0, 22.0, 12, 2, 1, 2, 8, 5, 1, 1, 0, 0)],
        )
    db.close()

    ticker = "KXNBAPTS-27JAN02ORLDET-DETIJOE11-15"
    state = {"maker_posted": False, "maker_canceled": False, "taker_called": False, "settled": False}

    def kalshi_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/trade-api/v2")
        body = json.loads(request.content) if request.content else {}
        if path == "/events":
            if request.url.params.get("series_ticker") == "KXNBAPTS":
                return httpx.Response(200, json={"events": [{"event_ticker": "KXNBAPTS-27JAN02ORLDET", "markets": [
                    {"ticker": ticker, "event_ticker": "KXNBAPTS-27JAN02ORLDET", "title": "Isaiah Joe: 15+ points", "floor_strike": 14.5, "yes_bid_dollars": "0.48", "yes_ask_dollars": "0.51", "status": "active", "yes_ask_size_fp": "50", "yes_bid_size_fp": "40", "volume_fp": "120"}
                ]}]})
            return httpx.Response(200, json={"events": []})
        if path == f"/markets/{ticker}/orderbook":
            # Yes bids @ 48c, No bids @ 49c -> Yes asks @ 51c (50 cts)
            return httpx.Response(200, json={"orderbook_fp": {"yes_dollars": [["0.4800", "40.00"]], "no_dollars": [["0.4900", "50.00"]]}})
        if path == f"/markets/{ticker}":
            return httpx.Response(200, json={"market": {"ticker": ticker, "exchange_index": 0, "result": "yes" if state["settled"] else ""}})
        if path == "/portfolio/balance":
            return httpx.Response(200, json={"balance": 35000, "balance_breakdown": [{"exchange_index": 0, "balance": "350.0000"}]})
        if path == "/portfolio/positions":
            return httpx.Response(200, json={"market_positions": []})
        if request.method == "POST" and path == "/portfolio/events/orders":
            if body.get("time_in_force") == "good_till_canceled":
                state["maker_posted"] = True
                assert body["price"] == "0.4900"
                assert body["post_only"] is True
                return httpx.Response(201, json={"order_id": "maker-1", "status": "resting", "fill_count": "0"})
            else:
                state["taker_called"] = True
                # Remaining 6 contracts fill at 51c
                return httpx.Response(201, json={"order_id": "taker-1", "fill_count": body["count"], "average_fill_price": "0.5100", "average_fee_paid": "0.0175"})
        if request.method == "GET" and path == "/portfolio/orders":
            return httpx.Response(200, json={"orders": [] if state["maker_canceled"] else [{"order_id": "maker-1", "status": "resting"}]})
        if request.method == "DELETE" and path == "/portfolio/events/orders/maker-1":
            state["maker_canceled"] = True
            return httpx.Response(200, json={"order_id": "maker-1", "status": "canceled"})
        if request.method == "GET" and path == "/portfolio/fills":
            # Simulate 4 contracts filled on the resting Maker @ 49c before T-5m cancel!
            return httpx.Response(200, json={"fills": [{"order_id": "maker-1", "count_fp": "4.00", "yes_price_dollars": "0.4900", "no_price_dollars": "0.5100", "fee_cost": "0.02"}]})
        return httpx.Response(404, json={})

    async def _run():
        cfg = PromoConfig(db_path=db_path, live=True, exec_mode="hybrid", stake_usd=5.0, max_per_player_usd=10.0, max_per_slate_usd=50.0)
        trader = SurpriseStarterTrader(cfg, kalshi=_mock_kalshi_client(kalshi_handler))
        # Patch ESPN + NBA fetchers cleanly
        trader._history = trader.db.load_history("20270102")
        trader._history_slate = "20270102"

        async def _espn(_ymd):
            return [{"espn_id": "401", "away": "ORL", "home": "DET", "game_key": "ORL@DET", "slate_ymd": "20270102", "start_ts": tip_ts, "state": "pre", "completed": False}]

        async def _nba(_ymd):
            return parse_nba_daily_lineups({
                "games": [{
                    "gameId": "0022600500", "gameStatus": 1, "gameStatusText": "7:00 pm ET",
                    "awayTeam": {"teamAbbreviation": "ORL", "players": []},
                    "homeTeam": {"teamAbbreviation": "DET", "players": [
                        {"personId": 1, "playerName": "Isaiah Joe", "lineupStatus": "Confirmed", "rosterStatus": "Active", "position": "SG", "timestamp": "2027-01-02T18:45:00"}
                    ]},
                }]
            })

        trader.fetch_espn_scoreboard = _espn  # type: ignore[method-assign]
        trader.fetch_nba_lineups = _nba  # type: ignore[method-assign]

        try:
            # Tick 1 at T-15m -> posts Maker @ 49c for 10 cts ($4.90 + $0.05 fee <= $5)
            r1 = await trader.scan_and_trade_once(slate_ymd="20270102")
            assert r1["orders_sent"] == 1
            assert state["maker_posted"] is True
            assert len(trader.db.resting_orders("20270102")) == 1

            # Tick 2 at T-14m -> MUST NOT duplicate order!
            r2 = await trader.scan_and_trade_once(slate_ymd="20270102")
            assert r2["orders_sent"] == 0

            # Now simulate clock moving to T-4m -> cancels Maker (4 filled) & crosses remaining 6 as Taker!
            nba_by_key = {g["game_key"]: g for g in await _nba("20270102")}
            await trader.manage_resting_orders(nba_by_key, tip_ts - 4 * 60)
            assert state["maker_canceled"] is True
            assert state["taker_called"] is True

            s = trader.db.summary("20270102")
            assert s["filled_orders"] == 1
            assert s["resting_orders"] == 0
            row = s["orders"][0]
            assert row["filled_contracts"] == 10.0  # 4 maker + 6 taker
            assert row["note"] == "hybrid_taker_fallback"

            # Now game finishes and settles YES -> verifies realized PnL!
            state["settled"] = True
            n_set = await trader.settle_finished_orders()
            assert n_set == 1
            s2 = trader.db.summary("20270102")
            assert s2["wins"] == 1 and s2["realized_pnl_usd"] > 4.5
        finally:
            await trader.aclose()

    asyncio.run(_run())


def test_props_fastapi_endpoints_and_live_arming_guard(tmp_path: Path):
    from fastapi.testclient import TestClient

    from courtside.api.app import create_app
    from courtside.config import Config

    app = create_app(
        db_path=str(tmp_path / "courtside.db"),
        start_engine=False,
        cfg=Config(db_path=str(tmp_path / "courtside.db"), app_password=""),
    )
    with TestClient(app) as client:
        # 1. Default board: safe disabled state, paper mode -> NOT armed
        r = client.get("/api/props")
        assert r.status_code == 200
        b = r.json()
        assert b["settings"]["enabled"] is False
        assert b["armed"] is False
        assert b["settings"]["exec_mode"] == "hybrid"
        assert b["settings"]["stake_usd"] == 5.0

        # 2. Update settings & enable while still in paper mode -> enabled=True, armed=False!
        r2 = client.put(
            "/api/props/settings",
            json={"enabled": True, "stake_usd": 7.5, "max_per_slate_usd": 40.0, "include_reb": True, "exec_mode": "taker"},
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["settings"]["enabled"] is True
        assert b2["settings"]["stake_usd"] == 7.5
        assert b2["settings"]["include_reb"] is True
        assert b2["settings"]["exec_mode"] == "taker"
        assert b2["armed"] is False  # Global trading_mode is still paper!

        # 3. Flip global trading_mode to live on engine -> armed=True!
        app.state.engine.settings["trading_mode"] = "live"
        b3 = client.get("/api/props").json()
        assert b3["armed"] is True

        # 4. Settle & cancel-resting endpoints respond cleanly
        assert client.post("/api/props/settle").status_code == 200
        assert client.post("/api/props/cancel-resting").status_code == 200

        # Verify surprise_starter.sqlite was created right next to courtside.db (persistent disk path!)
        assert (tmp_path / "surprise_starter.sqlite").exists()

