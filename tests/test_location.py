"""Kalshi's location check: live buys stop when it runs out, so Courtside warns before and explains after."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from courtside.agent.engine import TradeError
from courtside.kalshi.client import KalshiError, LocationError
from tests.test_core import make_engine
from tests.test_game_spreads import spread_game
from tests.test_kalshi_shards import client

REFUSED = {"error": {"code": "Your_location_attestation_for_API_trading_is_missing_or_expired",
                     "message": "Your location attestation for API trading is missing or expired."}}


def in_hours(h: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=h)


class Account:
    """Kalshi reporting when the location check runs out."""

    def __init__(self, ends):
        self.ends, self.reads = ends, 0

    async def location_expires(self):
        self.reads += 1
        if isinstance(self.ends, Exception):
            raise self.ends
        return self.ends


def live_engine(ends):
    engine = make_engine()
    engine.settings["trading_mode"] = "live"
    engine.kalshi = Account(ends)
    asyncio.run(engine._refresh_location())
    return engine


def test_a_refused_buy_says_what_to_do_instead_of_kalshis_raw_error():
    k = client(lambda request: httpx.Response(403, json=REFUSED))
    with pytest.raises(LocationError) as err:
        asyncio.run(k.fill_order("KXNBATOTAL-X-220", "over", "sell", 10, 50, pause=0))
    assert "verify your location" in str(err.value) and "{" not in str(err.value)
    other = client(lambda request: httpx.Response(403, json={"error": {"code": "permission_denied"}}))
    with pytest.raises(KalshiError) as err:
        asyncio.run(other.balance())
    assert not isinstance(err.value, LocationError)


def test_the_expiry_is_read_from_the_account():
    k = client(lambda request: httpx.Response(200, json={"api_keys": [], "api_key_region_expiration_ts": 1796870411}))
    assert asyncio.run(k.location_expires()) == datetime.fromtimestamp(1796870411, timezone.utc)
    never = client(lambda request: httpx.Response(200, json={"api_keys": []}))
    assert asyncio.run(never.location_expires()) is None


def test_the_app_hears_before_it_runs_out_and_after():
    assert live_engine(in_hours(100)).health()["location"]["state"] == "ok"
    assert live_engine(in_hours(5)).health()["location"]["state"] == "soon"
    assert live_engine(in_hours(-1)).health()["location"]["state"] == "expired"
    assert live_engine(None).health()["location"] == {"state": "expired", "expires_at": None}


def test_nothing_is_claimed_in_paper_or_when_kalshi_cannot_be_asked():
    assert live_engine(KalshiError("down")).health()["location"] is None
    engine = live_engine(in_hours(-1))
    engine.settings["trading_mode"] = "paper"
    assert engine.health()["location"] is None


def test_a_renewal_is_noticed_within_half_a_minute():
    engine = live_engine(in_hours(-1))
    engine.kalshi.ends = in_hours(168)
    asyncio.run(engine._refresh_location())
    assert engine.kalshi.reads == 1  # just asked
    engine._location_at -= 31
    asyncio.run(engine._refresh_location())
    assert engine.location()["state"] == "ok"
    engine._location_at -= 31
    asyncio.run(engine._refresh_location())
    assert engine.kalshi.reads == 2  # all is well, so no hurry


def test_the_agent_does_not_try_buys_kalshi_will_refuse(monkeypatch):
    engine = live_engine(in_hours(-1))
    game = spread_game(home=100, away=90, state="live", period=4, clock=200.0)
    game.simulated = False
    engine.games, engine.by_id = [game], {game.id: game}
    monkeypatch.setattr("courtside.agent.engine.find_entries", lambda g, p: ["a play"])
    planned = []
    monkeypatch.setattr(engine, "_plan_entry", lambda *a: planned.append(a))
    for _ in range(3):
        asyncio.run(engine._scan_entries())
    notes = engine.db.query("SELECT headline FROM decisions WHERE kind='skip'")
    assert planned == [] and len(notes) == 1 and "location" in notes[0]["headline"]
    engine.kalshi.ends, engine._location_at = in_hours(168), -1e9
    asyncio.run(engine._refresh_location())
    asyncio.run(engine._scan_entries())
    assert len(planned) == 1


def test_your_own_order_passes_the_explanation_on():
    engine = live_engine(in_hours(100))
    game = spread_game(home=50, away=48, state="live", period=2, clock=300.0)
    game.simulated = False
    engine.games, engine.by_id = [game], {game.id: game}

    async def refuse(*args, **kw):
        raise LocationError()

    engine.kalshi.fill_order = refuse
    with pytest.raises(TradeError, match="Verify location"):
        asyncio.run(engine.manual_order(game.spreads[0].ticker, "over", 10, 52))
