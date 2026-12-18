"""Real-time Kalshi V2 WebSocket ticker stream (~50ms book latency).

Replaces 8-45s REST polling for active NBA markets with instant bid/ask/volume
updates via `wss://<host>/trade-api/ws/v2` (`ticker` channel). Automatically
reconnects with backoff and safely falls back to REST polling if disconnected.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable, Optional

from .client import KalshiClient, cents

log = logging.getLogger(__name__)

# Callback signature: (ticker, yes_bid, yes_ask, no_bid, no_ask, volume)
TickerCallback = Callable[[str, Optional[int], Optional[int], Optional[int], Optional[int], Optional[float]], None]


def parse_ticker_message(raw: dict[str, Any]) -> Optional[tuple[str, Optional[int], Optional[int], Optional[int], Optional[int], Optional[float]]]:
    """Parse a Kalshi V2 WebSocket `ticker` payload into (ticker, yb, ya, nb, na, volume)."""
    if raw.get("type") != "ticker":
        return None
    msg = raw.get("msg")
    if not isinstance(msg, dict):
        return None
    ticker = msg.get("market_ticker")
    if not ticker:
        return None

    # Kalshi V2 sends dollar strings (`yes_bid_dollars`, `yes_ask_dollars`) or integer cents (`yes_bid`, `yes_ask`).
    yb = cents(msg.get("yes_bid_dollars"))
    if yb is None and msg.get("yes_bid") is not None:
        try:
            yb = int(round(float(msg["yes_bid"])))
        except (TypeError, ValueError):
            yb = None
    ya = cents(msg.get("yes_ask_dollars"))
    if ya is None and msg.get("yes_ask") is not None:
        try:
            ya = int(round(float(msg["yes_ask"])))
        except (TypeError, ValueError):
            ya = None

    nb = (100 - ya) if ya is not None else cents(msg.get("no_bid_dollars"))
    na = (100 - yb) if yb is not None else cents(msg.get("no_ask_dollars"))
    if yb is not None and not (0 <= yb <= 100):
        yb = None
    if ya is not None and not (0 <= ya <= 100):
        ya = None
    if nb is not None and not (0 <= nb <= 100):
        nb = None
    if na is not None and not (0 <= na <= 100):
        na = None

    vol: Optional[float] = None
    raw_vol = msg.get("volume_fp") if msg.get("volume_fp") is not None else msg.get("volume")
    if raw_vol is not None:
        try:
            vol = float(raw_vol)
        except (TypeError, ValueError):
            vol = None

    return ticker, yb, ya, nb, na, vol


class KalshiStream:
    """Background Kalshi V2 WebSocket client for live NBA market tickers."""

    def __init__(self, kalshi: KalshiClient, on_ticker: TickerCallback) -> None:
        self.kalshi = kalshi
        self.on_ticker = on_ticker
        self._desired: set[str] = set()
        self._subscribed: set[str] = set()
        self._sid: Optional[int] = None
        self._ws: Any = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._msg_id = 0
        self.connected = False
        self.tick_count = 0
        self.last_tick_at = 0.0

    @property
    def healthy(self) -> bool:
        return self.connected and (self.tick_count == 0 or (time.monotonic() - self.last_tick_at) < 45.0)

    def start(self) -> None:
        if not self.kalshi.can_sign:
            return
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="kalshi-ws")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self.connected = False

    def sync_tickers(self, tickers: set[str]) -> None:
        """Update the set of active market tickers to stream."""
        cleaned = {t for t in tickers if t}
        if cleaned == self._desired:
            return
        self._desired = cleaned
        if cleaned and self.kalshi.can_sign and (self._task is None or self._task.done()):
            self.start()
        self._wake.set()

    def _ws_url(self) -> str:
        base = self.kalshi.host.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):] + "/trade-api/ws/v2"
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):] + "/trade-api/ws/v2"
        return base + "/trade-api/ws/v2"

    def _next_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    async def _flush_subscriptions(self, ws: Any) -> None:
        to_add = sorted(self._desired - self._subscribed)
        if not to_add:
            return
        # Batch subscriptions in chunks of 100 tickers to stay well under WS frame limits
        for i in range(0, len(to_add), 100):
            chunk = to_add[i : i + 100]
            if self._sid is not None:
                payload = {
                    "id": self._next_id(),
                    "cmd": "update_subscription",
                    "params": {
                        "sids": [self._sid],
                        "market_tickers": chunk,
                        "action": "add_markets",
                    },
                }
            else:
                payload = {
                    "id": self._next_id(),
                    "cmd": "subscribe",
                    "params": {
                        "channels": ["ticker"],
                        "market_tickers": chunk,
                    },
                }
            await ws.send(json.dumps(payload))
            self._subscribed.update(chunk)

    async def _run(self) -> None:
        try:
            import websockets
        except ImportError:
            log.info("websockets not installed; Kalshi WS disabled (using REST polling)")
            return

        backoff = 1.0
        while not self._stop.is_set():
            if not self._desired or not self.kalshi.can_sign:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
                continue

            url = self._ws_url()
            try:
                headers = self.kalshi._headers("GET", "/trade-api/ws/v2")
                async with websockets.connect(
                    url,
                    additional_headers=headers,
                    open_timeout=10.0,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    max_size=2 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self._sid = None
                    self._subscribed.clear()
                    self.connected = True
                    backoff = 1.0
                    log.info("Kalshi WS connected (%d tickers queued)", len(self._desired))
                    await self._flush_subscriptions(ws)

                    while not self._stop.is_set():
                        recv_task = asyncio.create_task(ws.recv())
                        wake_task = asyncio.create_task(self._wake.wait())
                        done, pending = await asyncio.wait(
                            {recv_task, wake_task},
                            timeout=30.0,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if wake_task in done:
                            self._wake.clear()
                            await self._flush_subscriptions(ws)
                        if recv_task in done:
                            raw_msg = recv_task.result()
                            data = json.loads(raw_msg)
                            mtype = data.get("type")
                            if mtype == "subscribed":
                                sid = (data.get("msg") or {}).get("sid")
                                if sid is not None:
                                    self._sid = int(sid)
                                await self._flush_subscriptions(ws)
                            elif mtype == "ticker":
                                parsed = parse_ticker_message(data)
                                if parsed is not None:
                                    self.tick_count += 1
                                    self.last_tick_at = time.monotonic()
                                    self.on_ticker(*parsed)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("Kalshi WS disconnected (%s); reconnecting in %.1fs", exc, backoff)
            finally:
                self._ws = None
                self._sid = None
                self._subscribed.clear()
                self.connected = False

            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2.0, 15.0)
