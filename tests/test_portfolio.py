"""The portfolio joins game trades and filled player props without changing either ledger."""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from courtside.api.app import create_app
from tests.test_core import bare_config


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    app = create_app(db_path=str(tmp_path / "desk.db"), start_engine=False, cfg=bare_config())
    with TestClient(app) as c:
        yield c


def put_game(engine, when, **changes):
    stamp = datetime.fromtimestamp(when, timezone.utc).isoformat()
    row = dict(
        mode="live", simulated=0, game_id="boston", game_label="BOS @ PHX", status="closed",
        opened_by="agent", opened_at=stamp, closed_at=stamp, ticker="TOTAL", side="under",
        strike=229.5, entry_price=50, contracts=10, cost=5.1, fees=.1,
        exit_price=100, exit_reason="settled_win", pnl=4.9,
    )
    return engine.db.insert("positions", {**row, **changes})


def put_prop(desk, name, when, **changes):
    db = desk.trader.db
    row = db.reserve_order(
        trigger=dict(
            slate_ymd="20270101", game_key="NYK@ATL", espn_id="new-york", team="NYK",
            opp="ATL", player_name=name, norm_name=name.lower(), starter_promo=0.8,
            starts_10=1, prior_games=20, star_out_pts=0, start_ts=when,
        ),
        market=dict(stat_kind="pts", ticker=f"PROP-{name}", strike=14.5, yes_ask=50, yes_bid=49),
        exec_mode="maker", limit_cents=50, target_contracts=10,
    )
    assert row is not None
    values = dict(status="filled", filled_contracts=10, avg_fill_cents=50, cost_usd=5.1, fees_usd=.1, created_ts=when)
    db.update_order(row, **{**values, **changes})
    db.conn.execute("UPDATE promo_orders SET updated_ts=? WHERE id=?", (when, row))
    db.conn.commit()
    return row


def test_includes_partial_and_old_fills_but_never_unfilled_orders(client):
    desk = client.app.state.props
    put_prop(desk, "Old", 1)
    put_prop(desk, "Partial", 2, status="resting", filled_contracts=3, cost_usd=1.53, fees_usd=.03)
    put_prop(desk, "Won", 3, market_result="yes", realized_pnl_usd=4.9)
    put_prop(desk, "Lost", 4, market_result="no", realized_pnl_usd=-5.1)
    put_prop(desk, "Void", 5, market_result="void", realized_pnl_usd=-.1)
    put_prop(desk, "Scalar", 6, market_result="scalar", realized_pnl_usd=-.1)
    for n in range(105):
        status = ["pending", "resting", "canceled_empty", "rejected", "failed"][n % 5]
        put_prop(desk, f"Skipped-{n}", n + 10, status=status, filled_contracts=0, cost_usd=0)
    props = client.get("/api/portfolio").json()["props"]
    assert [(p["player_name"], p["filled_contracts"]) for p in props.pop("positions")] == [("Partial", 3), ("Old", 10)]
    assert props == {"pnl_total": -.4, "wins": 1, "losses": 1, "voids": 2, "exposure": 6.63}
    assert props["pnl_total"] == desk.board()["all_time_summary"]["realized_pnl_usd"]
    rows = client.get("/api/portfolio/history?scope=props").json()["items"]
    assert [p["player_name"] for p in rows] == ["Scalar", "Void", "Lost", "Won"]


def test_mixed_history_uses_settlement_time_across_pages_and_separates_accounts(client):
    engine, desk = client.app.state.engine, client.app.state.props
    engine.settings.update(trading_mode="live", data_source="live")
    put_game(engine, 80, game_id="second")
    put_game(engine, 40, game_id="fourth", opened_by="user")
    put_game(engine, 35, game_id="practice", mode="paper", simulated=1)
    put_game(engine, 36, game_id="paper", mode="paper")
    put_game(engine, 100, training=1)
    put_game(engine, 101, status="open", closed_at=None)
    put_prop(desk, "First", 90, created_ts=1, market_result="yes", realized_pnl_usd=4.9)
    put_prop(desk, "Third", 70, market_result="no", realized_pnl_usd=-5.1)
    put_prop(desk, "Fifth", 10, market_result="void", realized_pnl_usd=-.1)
    put_prop(desk, "Unsettled", 102)

    def page(scope="all", offset=0, limit=25):
        res = client.get("/api/portfolio/history", params=dict(scope=scope, offset=offset, limit=limit))
        assert res.status_code == 200
        data = res.json()
        return [r.get("game_id") or r["player_name"] for r in data["items"]], data["has_more"]

    assert page() == (["First", "second", "Third", "fourth", "Fifth"], False)
    assert page(limit=2) == (["First", "second"], True)
    assert page(offset=2, limit=2) == (["Third", "fourth"], True)
    assert page(offset=4, limit=2) == (["Fifth"], False)
    assert page("games") == (["second", "fourth"], False)
    assert page("agent") == (["second"], False)
    assert page("user") == (["fourth"], False)
    assert page("props", offset=1, limit=1) == (["Third"], True)
    assert page("soccer") == ([], False)

    engine.settings["trading_mode"] = "paper"
    assert page() == (["paper"], False)
    assert client.get("/api/portfolio").json()["live_games"] == {
        "pnl_total": 9.8, "wins": 2, "losses": 0, "exposure": 5.1,
    }
    live = client.get("/api/portfolio/history?live_only=true").json()
    assert [t.get("player_name") or t["game_id"] for t in live["items"]] == ["First", "second", "Third", "fourth", "Fifth"]
    assert engine.book == "paper"
    engine.settings["data_source"] = "sim"
    assert page() == (["practice"], False)
    assert page("props") == (["First", "Third", "Fifth"], False)
    assert client.get("/api/portfolio/history?scope=other").status_code == 422
    assert client.get("/api/portfolio/history?offset=-1").status_code == 422
    assert client.get("/api/portfolio/history?limit=0").status_code == 422


def test_pnl_chart_follows_the_market_and_uses_close_times_and_net_amounts(client):
    engine, desk = client.app.state.engine, client.app.state.props
    engine.settings.update(trading_mode="live", data_source="live")
    put_game(engine, 30, pnl=-1.15, exit_reason="manual", opened_by="user")
    put_game(engine, 10, pnl=6.02)
    put_game(engine, 31, training=1, pnl=100)
    put_game(engine, 32, status="open", closed_at=None, pnl=100)
    put_game(engine, 33, mode="paper", pnl=200)
    put_prop(desk, "Void", 40, market_result="void", realized_pnl_usd=-.10)
    put_prop(desk, "Won", 30, market_result="yes", created_ts=4, realized_pnl_usd=1.47,
             filled_contracts=3, cost_usd=1.53)
    put_prop(desk, "Lost", 20, market_result="no", created_ts=5, realized_pnl_usd=-7.11)
    put_prop(desk, "Open", 34)
    put_prop(desk, "Unfilled", 35, filled_contracts=0, market_result="yes", realized_pnl_usd=500)
    engine.db.insert("cash_flows", dict(id="deposit", book="live", ts="1970-01-01T00:00:22+00:00", amount=2000))

    def chart(**params):
        response = client.get("/api/portfolio/pnl", params=params)
        assert response.status_code == 200
        data = response.json()
        points = data.pop("points")
        times = [datetime.fromisoformat(p["ts"]).timestamp() for p in points]
        assert times == sorted(times)
        values = [p["value"] for p in points]
        if values:
            assert values[0] == 0 and values[-1] == data["change"]
        return data, times[:-1], values[:-1]

    assert chart() == ({"count": 5, "change": -.87}, [4, 10, 20, 30, 40], [0, 6.02, -1.09, -.77, -.87])
    games, _, game_values = chart(scope="games")
    props, _, prop_values = chart(scope="props")
    assert games["change"] == engine.account()["pnl_total"] == 4.87
    assert props["change"] == client.get("/api/portfolio").json()["props"]["pnl_total"] == -5.74
    assert game_values == [0, 6.02, 4.87]
    assert prop_values == [0, -7.11, -5.64, -5.74]
    # Local midnight offsets and exact boundaries should count both trades at t=30.
    assert chart(since="1970-01-01T01:00:30+01:00") == (
        {"count": 3, "change": .22}, [30, 30, 40], [0, .32, .22],
    )
    assert chart(since="1970-01-01T00:00:30.001Z") == (
        {"count": 1, "change": -.1}, [30.001, 40], [0, -.1],
    )
    assert chart(since="1970-01-01T00:00:41") == ({"count": 0, "change": 0}, [], [])
    assert client.get("/api/portfolio/pnl?since=soon").status_code == 422
    assert client.get("/api/portfolio/pnl?scope=other").status_code == 422


def test_pnl_chart_keeps_practice_paper_live_and_soccer_separate(client):
    engine, desk = client.app.state.engine, client.app.state.props
    put_game(engine, 10, mode="paper", pnl=-4.34)
    put_game(engine, 11, mode="paper", simulated=1, pnl=11)
    put_game(engine, 12, pnl=4.22)
    put_prop(desk, "Won", 13, market_result="yes", realized_pnl_usd=5.15)
    for mode, amount in [("paper", -1.01), ("live", 3.05)]:
        engine.db.insert("soccer_positions", dict(
            match_id="s1", match_label="FUL v WHU", league="eng.1", ticker="SOCCER", segment="match",
            kind="total", side="yes", label="Over 2.5", contracts=8, entry_price=50, cost=4.09, mode=mode,
            status="closed", pnl=amount, opened_at="1970-01-01T00:00:05Z", closed_at="1970-01-01T00:00:10Z",
        ))

    def change(scope="all", live=False):
        return client.get("/api/portfolio/pnl", params={"scope": scope, "live_only": live}).json()["change"]

    engine.settings.update(trading_mode="paper", data_source="live")
    assert change() == change("games") == -4.34
    assert change("props") == 5.15
    assert change("soccer") == -1.01
    assert change(live=True) == 9.37
    assert change("games", live=True) == 4.22
    assert engine.book == "paper"
    engine.settings["data_source"] = "sim"
    assert change() == 11
    assert change(live=True) == 9.37
    engine.settings.update(trading_mode="live", data_source="live")
    assert change() == 9.37
    assert change("soccer") == 3.05


def test_pnl_chart_keeps_extremes_and_total_beyond_the_history_page(client):
    engine = client.app.state.engine
    engine.settings.update(trading_mode="live", data_source="live")
    for i in range(1000):
        put_game(engine, 1000 + i, pnl={422: 100, 423: -150, 424: 50}.get(i, .01))
    chart = client.get("/api/portfolio/pnl").json()
    values = [p["value"] for p in chart["points"]]
    assert chart["count"] == 1000
    assert len(values) < 610
    assert values[0] == 0 and values[-1] == chart["change"] == 9.97
    assert max(values) == 104.22 and min(values) == -45.78


def test_today_matches_combined_settlements_from_pacific_midnight(client, monkeypatch):
    engine, desk = client.app.state.engine, client.app.state.props
    engine.settings.update(trading_mode="live", data_source="live", max_daily_loss=10)
    midnight = datetime.fromisoformat("2027-01-02T08:00:00+00:00")
    start = int(midnight.timestamp())

    class Clock(datetime):
        instant = start - 8 * 3600  # 4 PM Pacific, midnight UTC

        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(cls.instant, tz)

    monkeypatch.setattr("courtside.agent.engine.datetime", Clock)
    monkeypatch.setattr("courtside.api.portfolio.datetime", Clock)
    monkeypatch.setattr("courtside.agent.engine.now_iso", lambda: Clock.now(timezone.utc).isoformat())
    put_game(engine, Clock.instant - 60, pnl=-15)
    assert engine._limit_block(1)[0] == "daily_loss"  # The cutoff no longer moves at 4 PM.
    Clock.instant = start - 1
    put_prop(desk, "Yesterday", start - 1, market_result="yes", realized_pnl_usd=4.90)
    assert engine._limit_block(1)[0] == "daily_loss"
    Clock.instant = start
    assert engine._limit_block(1) is None
    assert engine.account()["pnl_today"] == 0

    Clock.instant = start + 5640  # 1:34 AM Pacific
    put_game(engine, start, pnl=4.90)
    put_game(engine, start + 900, pnl=-2.30)
    put_prop(desk, "Today", start, created_ts=start - 600, market_result="yes", realized_pnl_usd=3.25)
    put_game(engine, start + 300, mode="paper", pnl=99)
    put_game(engine, start + 360, training=1, pnl=99)
    # Open losses still count against the NBA agent limit. They cannot change settled P&L.
    pos = put_game(engine, start + 1200, status="open", closed_at=None, contracts=40, cost=20, pnl=None)
    engine._marks[pos] = 10
    account = client.get("/api/state").json()["account"]
    assert account["pnl_day_start"] == midnight.isoformat()
    assert account["pnl_today"] == -13.40
    assert engine._limit_block(1)[0] == "daily_loss"

    def today(scope):
        return client.get("/api/portfolio/pnl", params={"scope": scope, "since": account["pnl_day_start"]}).json()

    assert today("games")["change"] == 2.60
    assert today("props")["change"] == 3.25
    combined = today("all")
    assert combined["count"] == 3 and combined["change"] == 5.85
    assert combined["points"][0] == {"ts": midnight.isoformat(), "value": 0}
    assert combined["points"][-1]["value"] == combined["change"]

    # The separate whole-account graph starts at the same instant and excludes transfers.
    engine.db.insert("equity", dict(book="live", ts="2027-01-02T07:50:00+00:00", equity=360.0))
    engine.db.insert("equity", dict(book="live", ts="2027-01-02T08:30:00+00:00", equity=380.0))
    engine.db.insert("cash_flows", dict(id="deposit", book="live", ts="2027-01-02T08:30:00+00:00", amount=20))
    engine._live_balance_ok = True
    engine._live_balance = {"cash": 380.0, "portfolio_value": 4.0}
    h = client.get("/api/account/history", params={"since": account["pnl_day_start"]}).json()
    assert h["points"][0]["ts"] == midnight.isoformat()
    assert h["change"] == 4.0 and h["net_deposits"] == 20
