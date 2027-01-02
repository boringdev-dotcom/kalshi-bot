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
