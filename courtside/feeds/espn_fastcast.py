"""Real-time ESPN Fastcast WebSocket client (~150ms transport lag).

Streams live NBA play-by-play and score/clock updates directly from ESPN's
Gamecast pubsub socket (`gp-basketball-nba-<event_id>`), bypassing the 6s
Akamai CDN cache and REST polling delay on `site.api.espn.com`.
Automatically reconnects with backoff and safely coexists with REST fallback.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import zlib
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger(__name__)

FASTCAST_HOST_URL = "https://fastcast.semfs.engsvc.go.com/public/websockethost"

# Callback signature: (espn_event_id, play_dict)
FastcastPlayCallback = Callable[[str, dict[str, Any]], None]


def _clock_seconds(display: str) -> float:
    try:
        if ":" in display:
            m, s = display.split(":")
            return int(m) * 60 + float(s)
        return float(display)
    except (ValueError, TypeError):
        return 0.0


def decode_fastcast_ops(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Decode an ESPN Fastcast `op=P` or `op=R` frame into its list of JSON-Patch ops."""
    if data.get("op") not in ("P", "R"):
        return []
    raw_pl = data.get("pl")
    if raw_pl is None:
        return []
    try:
        inner = json.loads(raw_pl) if isinstance(raw_pl, str) else raw_pl
    except (TypeError, ValueError):
        return []
    if not isinstance(inner, dict):
        return []
    pl = inner.get("pl")
    if pl is None:
        return []
    try:
        if inner.get("~c") == 1 and isinstance(pl, str):
            pl = zlib.decompress(base64.b64decode(pl)).decode("utf-8")
        ops = json.loads(pl) if isinstance(pl, str) else pl
    except Exception:
        return []
    return ops if isinstance(ops, list) else []


def extract_play_updates(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract structured live NBA play & score updates from decoded Fastcast JSON-Patch ops."""
    updates: list[dict[str, Any]] = []
    for item in ops:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path.startswith("/entities/plays/"):
            continue
        val = item.get("value")
        if not isinstance(val, dict):
            continue
        period_obj = val.get("period") or {}
        period = int(period_obj.get("number") or 0) if isinstance(period_obj, dict) else 0
        if period <= 0:
            continue
        home_raw = val.get("homeScore")
        away_raw = val.get("awayScore")
        if home_raw is None or away_raw is None:
            continue
        try:
            home_score = int(home_raw)
            away_score = int(away_raw)
        except (TypeError, ValueError):
            continue
        clock_obj = val.get("clock") or {}
        clock_display = str(clock_obj.get("displayValue") or "0:00") if isinstance(clock_obj, dict) else "0:00"
        if isinstance(clock_obj, dict) and clock_obj.get("value") is not None:
            try:
                clock_sec = float(clock_obj["value"])
            except (TypeError, ValueError):
                clock_sec = _clock_seconds(clock_display)
        else:
            clock_sec = _clock_seconds(clock_display)

        team_obj = val.get("team") or {}
        team_id = ""
        if isinstance(team_obj, dict):
            team_id = str(team_obj.get("$key") or team_obj.get("id") or "")
        seq_raw = val.get("sequenceNumber")
        try:
            seq = int(seq_raw) if seq_raw is not None else 0
        except (TypeError, ValueError):
            seq = 0
        try:
            pts = int(val.get("scoreValue") or 0) if val.get("scoringPlay") else 0
        except (TypeError, ValueError):
            pts = 0

        updates.append({
            "play_id": str(val.get("id") or ""),
            "seq": seq,
            "period": period,
            "clock": clock_display,
            "clock_seconds": max(0.0, clock_sec),
            "away_score": away_score,
            "home_score": home_score,
            "team_id": team_id,
            "text": str(val.get("text") or val.get("shortText") or ""),
            "points": pts,
        })
    updates.sort(key=lambda u: (u["period"], -u["clock_seconds"], u["seq"]))
    return updates


class EspnFastcastStream:
    """Background ESPN Fastcast WebSocket subscriber for live NBA games."""

    def __init__(self, on_play: FastcastPlayCallback) -> None:
        self.on_play = on_play
        self._desired: set[str] = set()  # raw ESPN event IDs (e.g. "401910131")
        self._subscribed: set[str] = set()
        self._sid: Optional[str] = None
        self._ws: Any = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self.connected = False
        self.event_count = 0
        self.last_event_at = 0.0

    @property
    def healthy(self) -> bool:
        return self.connected and (self.event_count == 0 or (time.monotonic() - self.last_event_at) < 90.0)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="espn-fastcast-ws")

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

    def sync_games(self, espn_ids: set[str]) -> None:
        """Update the set of live ESPN NBA event IDs to stream."""
        cleaned = {str(eid).removeprefix("nba-") for eid in espn_ids if eid}
        if cleaned == self._desired:
            return
        self._desired = cleaned
        if cleaned and (self._task is None or self._task.done()):
            self.start()
        self._wake.set()

    async def _flush_subscriptions(self, ws: Any) -> None:
        if not self._sid:
            return
        to_add = sorted(self._desired - self._subscribed)
        for eid in to_add:
            tc = f"gp-basketball-nba-{eid}"
            await ws.send(json.dumps({"op": "S", "sid": self._sid, "tc": tc}))
            self._subscribed.add(eid)
        to_remove = sorted(self._subscribed - self._desired)
        for eid in to_remove:
            tc = f"gp-basketball-nba-{eid}"
            try:
                await ws.send(json.dumps({"op": "U", "sid": self._sid, "tc": tc}))
            except Exception:
                pass
            self._subscribed.discard(eid)

    async def _get_ws_uri(self) -> str:
        async with httpx.AsyncClient(timeout=8.0) as h:
            r = await h.get(FASTCAST_HOST_URL)
            r.raise_for_status()
            info = r.json()
        return (
            f"wss://{info['ip']}:{info['securePort']}"
            f"/FastcastService/pubsub/profiles/12000?TrafficManager-Token={info['token']}"
        )

    async def _run(self) -> None:
        try:
            import websockets
        except ImportError:
            log.info("websockets not installed; ESPN Fastcast disabled (using REST polling)")
            return

        backoff = 1.0
        while not self._stop.is_set():
            if not self._desired:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                ws_uri = await self._get_ws_uri()
                async with websockets.connect(
                    ws_uri,
                    open_timeout=10.0,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self._sid = None
                    self._subscribed.clear()
                    self.connected = True
                    backoff = 1.0
                    await ws.send(json.dumps({"op": "C"}))
                    last_hb = time.monotonic()

                    while not self._stop.is_set():
                        recv_task = asyncio.create_task(ws.recv())
                        wake_task = asyncio.create_task(self._wake.wait())
                        done, pending = await asyncio.wait(
                            {recv_task, wake_task},
                            timeout=20.0,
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
                            op = data.get("op")
                            if op == "C" and data.get("sid"):
                                self._sid = str(data["sid"])
                                log.info("ESPN Fastcast WS connected (%d live games)", len(self._desired))
                                await self._flush_subscriptions(ws)
                            elif op in ("P", "R"):
                                tc = str(data.get("tc") or "")
                                if tc.startswith("gp-basketball-nba-"):
                                    eid = tc[len("gp-basketball-nba-"):]
                                    ops = decode_fastcast_ops(data)
                                    for upd in extract_play_updates(ops):
                                        self.event_count += 1
                                        self.last_event_at = time.monotonic()
                                        self.on_play(eid, upd)
                        # Send Fastcast application heartbeat every 25s
                        now_m = time.monotonic()
                        if self._sid and now_m - last_hb >= 25.0:
                            last_hb = now_m
                            await ws.send(json.dumps({"op": "H", "sid": self._sid}))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("ESPN Fastcast WS disconnected (%s); reconnecting in %.1fs", exc, backoff)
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
