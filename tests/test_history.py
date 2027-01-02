"""The account chart: ranges, and deposits/withdrawals left out of the gains."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from courtside.api.app import create_app
from courtside.history import adjusted_history, pacific_day_start
from tests.test_core import bare_config, make_engine

T0 = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)


def at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def test_pacific_day_uses_midnight_even_when_the_offset_changes_during_the_day():
    # Winter, summer, the 23-hour spring day and both instances of 1:30 AM in fall.
    cases = {
        "2027-01-02T00:00:00Z": "2027-01-01T08:00:00Z",
        "2027-01-02T07:59:59Z": "2027-01-01T08:00:00Z",
        "2027-01-02T08:00:00Z": "2027-01-02T08:00:00Z",
        "2027-07-02T07:00:00Z": "2027-07-02T07:00:00Z",
        "2027-03-14T10:01:00Z": "2027-03-14T08:00:00Z",
        "2027-03-15T07:00:00Z": "2027-03-15T07:00:00Z",
        "2027-11-07T08:30:00Z": "2027-11-07T07:00:00Z",
        "2027-11-07T09:30:00Z": "2027-11-07T07:00:00Z",
        "2027-11-08T07:59:59Z": "2027-11-07T07:00:00Z",
        "2027-11-08T08:00:00Z": "2027-11-08T08:00:00Z",
    }
    for instant, expected in cases.items():
        assert pacific_day_start(datetime.fromisoformat(instant)) == datetime.fromisoformat(expected)


def test_a_deposit_is_not_a_gain():
    # 900 -> 880 (a loss), then $250 deposited (seen a minute after Kalshi's stamp), then 1140 (a $10 gain).
    rows = [{"ts": at(0), "equity": 900.0}, {"ts": at(10), "equity": 880.0}, {"ts": at(21), "equity": 1130.0}, {"ts": at(30), "equity": 1140.0}]
    flows = [{"ts": at(20), "amount": 250.0}]
    h = adjusted_history(rows, flows, {"ts": at(40), "equity": 1140.0})
    values = [p["value"] for p in h["points"]]
    assert values == [1150.0, 1130.0, 1130.0, 1140.0, 1140.0]  # no jump; ends at today's value
    assert h["change"] == -10.0 and h["net_deposits"] == 250.0 and h["end"] == 1140.0

    # A range that starts after the deposit is untouched by it.
    late = adjusted_history(rows, flows, {"ts": at(40), "equity": 1140.0}, since=T0 + timedelta(minutes=25))
    assert [p["value"] for p in late["points"]] == [1130.0, 1140.0, 1140.0] and late["net_deposits"] == 0.0
    assert late["points"][0]["ts"] == at(25) and late["change"] == 10.0


def test_a_withdrawal_and_thinning_a_long_history():
    rows = [{"ts": at(i), "equity": 500.0 + i * 0.1} for i in range(1000)]
    for r in rows[600:]:
        r["equity"] -= 200.0  # $200 withdrawn at minute 600
    h = adjusted_history(rows, [{"ts": at(599.5), "amount": -200.0}], {"ts": at(1000), "equity": rows[-1]["equity"]}, max_points=120)
    assert len(h["points"]) <= 121
    steps = [b["value"] - a["value"] for a, b in zip(h["points"], h["points"][1:])]
    assert max(abs(s) for s in steps) < 5  # the withdrawal leaves no cliff
    assert h["net_deposits"] == -200.0 and abs(h["change"] - 99.9) < 0.01


def test_history_route_by_range(tmp_path, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    app = create_app(db_path=str(tmp_path / "a.db"), start_engine=False, cfg=bare_config())
    with TestClient(app) as client:
        engine = app.state.engine
        now = datetime.now(timezone.utc)
        for days, eq in ((40, 10000.0), (5, 10100.0), (0.01, 10150.0)):
            engine.db.insert("equity", {"ts": (now - timedelta(days=days)).isoformat(timespec="seconds"), "book": engine.book, "equity": eq})
        all_ = client.get("/api/account/history").json()
        week = client.get("/api/account/history", params={"since": (now - timedelta(days=7)).isoformat().replace("+00:00", "Z")}).json()
        assert client.get("/api/account/history", params={"since": "soon"}).status_code == 422
    assert [p["value"] for p in all_["points"][:3]] == [10000.0, 10100.0, 10150.0] and len(all_["points"]) == 4
    # A week starts at what the account held a week ago.
    assert [p["value"] for p in week["points"][:3]] == [10000.0, 10100.0, 10150.0] and len(week["points"]) == 4
    assert week["points"][1]["ts"] > week["points"][0]["ts"]


def test_live_snapshots_wait_for_kalshis_balance():
    engine = make_engine()
    engine.settings["trading_mode"], engine.settings["data_source"] = "live", "live"
    assert engine.book == "live"
    engine._snapshot_equity()
    assert engine.db.query("SELECT * FROM equity") == []  # no fake $0 point before the balance is read


def test_transient_settlement_double_count_spike_is_scrubbed():
    # Brief 1-point +$100 settlement double-count spike that snaps right back in 2 minutes is dropped.
    rows = [
        {"ts": at(0), "equity": 690.0},
        {"ts": at(10), "equity": 695.0},
        {"ts": at(11), "equity": 795.0},  # fake double-count spike
        {"ts": at(12), "equity": 696.0},
        {"ts": at(20), "equity": 680.0},
    ]
    h = adjusted_history(rows, [], {"ts": at(25), "equity": 679.69})
    assert [p["value"] for p in h["points"]] == [690.0, 695.0, 696.0, 680.0, 679.69]

    # A real sustained win that stays up is NOT dropped.
    real_win = [
        {"ts": at(0), "equity": 690.0},
        {"ts": at(10), "equity": 790.0},
        {"ts": at(20), "equity": 792.0},
    ]
    h2 = adjusted_history(real_win, [], {"ts": at(25), "equity": 792.0})
    assert [p["value"] for p in h2["points"]] == [690.0, 790.0, 792.0, 792.0]


def test_live_equity_does_not_double_count_when_kalshi_portfolio_value_is_zero():
    engine = make_engine()
    engine.settings["trading_mode"], engine.settings["data_source"] = "live", "live"
    engine._live_balance = {"cash": 700.0, "portfolio_value": 0.0}
    engine._live_balance_ok = True
    # Simulate a still-open local row whose payout Kalshi already credited into cash
    engine.db.insert("positions", {
        "status": "open", "game_id": "g1", "game_label": "A @ B", "ticker": "T1",
        "strike": 220.5, "side": "under", "contracts": 100, "entry_price": 85,
        "cost": 85.0, "opened_at": at(0), "opened_by": "user", "mode": "live", "simulated": 0,
    })
    acct = engine.account()
    assert acct["cash"] == 700.0
    assert acct["equity"] == 700.0  # must NOT double-count local position value on top of settled cash!
