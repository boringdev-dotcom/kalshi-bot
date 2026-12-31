"""Non-blocking, batched, disk-bounded Apollo v4 market & Watch path telemetry.

Design guarantees (specifically built to avoid blocking the asyncio loop or filling Render's 1 GB disk):
  1. Isolated SQLite file (`v4_telemetry.sqlite` beside `courtside.db`) -> ZERO lock contention with live DB.
  2. Non-blocking `queue.Queue.put_nowait()` on the main loop (<0.05ms) -> if ever full, drops telemetry
     silently and increments `dropped` rather than slowing live ticks or order execution.
  3. Single daemon writer thread flushing in ONE batched transaction every 30s (`PRAGMA synchronous=NORMAL`).
  4. Automatic 14-day rolling retention + hard 120 MB disk ceiling with WAL truncation.
  5. Records BOTH accepted and rejected 80-95c offers AND continuous post-exit Watch bid paths until
     settlement so Apollo Market and Watch v4 can train without selection bias or exit censoring.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from ..domain import Game, Rung, now_iso

log = logging.getLogger(__name__)

TELEMETRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS game_states (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  game_id TEXT NOT NULL,
  game_label TEXT NOT NULL,
  source TEXT NOT NULL,
  period INTEGER,
  clock_s REAL,
  away_score INTEGER,
  home_score INTEGER,
  margin INTEGER,
  pregame_total REAL,
  pregame_spread REAL,
  sharp_line REAL,
  sharp_books INTEGER DEFAULT 0,
  proj_mean REAL,
  proj_sd REAL,
  p_ot REAL,
  burst_prob REAL,
  q_proj_mean REAL,
  q_proj_sd REAL,
  q_margin_mean REAL,
  q_margin_sd REAL,
  game_margin_mean REAL,
  game_margin_sd REAL,
  home_on_court TEXT,
  away_on_court TEXT,
  home_fouls INTEGER,
  away_fouls INTEGER,
  score_age_s REAL,
  feed_stale INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_gs_game_ts ON game_states(game_id, ts);
CREATE INDEX IF NOT EXISTS idx_gs_ts ON game_states(ts);

CREATE TABLE IF NOT EXISTS market_offers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  game_id TEXT NOT NULL,
  ticker TEXT NOT NULL,
  segment TEXT NOT NULL,
  kind TEXT NOT NULL,
  side TEXT NOT NULL,
  strike REAL NOT NULL,
  team TEXT,
  bid INTEGER,
  ask INTEGER,
  spread INTEGER,
  volume REAL,
  ask_delta_30s INTEGER,
  apollo_p REAL,
  fee_c REAL,
  net_ev_c REAL,
  zone TEXT,
  action TEXT NOT NULL,
  reason TEXT,
  llm_conf REAL,
  decision_ask INTEGER,
  final_ask INTEGER,
  fill_price REAL,
  contracts REAL,
  position_id INTEGER,
  outcome_win INTEGER
);
CREATE INDEX IF NOT EXISTS idx_mo_game_tk ON market_offers(game_id, ticker, side);
CREATE INDEX IF NOT EXISTS idx_mo_ts ON market_offers(ts);

CREATE TABLE IF NOT EXISTS watch_paths (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  position_id INTEGER NOT NULL,
  game_id TEXT NOT NULL,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  segment TEXT NOT NULL,
  kind TEXT NOT NULL,
  strike REAL NOT NULL,
  is_open INTEGER NOT NULL,
  bid INTEGER,
  ask INTEGER,
  p_win REAL,
  ml_p_loss REAL,
  ml_zone TEXT,
  ml_sell_adv REAL,
  burst_prob REAL,
  secs_left REAL,
  event TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wp_pos_ts ON watch_paths(position_id, ts);
CREATE INDEX IF NOT EXISTS idx_wp_ts ON watch_paths(ts);

CREATE TABLE IF NOT EXISTS settlements (
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  game_id TEXT NOT NULL,
  segment TEXT NOT NULL,
  kind TEXT NOT NULL,
  strike REAL NOT NULL,
  outcome_win INTEGER NOT NULL,
  actual_value REAL,
  settled_at TEXT NOT NULL,
  PRIMARY KEY (ticker, side)
);
CREATE INDEX IF NOT EXISTS idx_set_ts ON settlements(settled_at);
"""

_TABLES = ("game_states", "market_offers", "watch_paths", "settlements")


def telemetry_path_for(db_path: str) -> str:
    """Place `v4_telemetry.sqlite` beside `courtside.db` (or `:memory:` for in-memory test DBs)."""
    if not db_path or db_path == ":memory:":
        return ":memory:"
    p = Path(db_path)
    return str(p.with_name("v4_telemetry.sqlite"))


def _on_court_csv(game: Game) -> tuple[str, str, Optional[int], Optional[int]]:
    ctx = game.context or {}
    home_ids = ""
    away_ids = ""
    home_fouls = None
    away_fouls = None
    for t in ctx.get("teams") or []:
        if not isinstance(t, dict):
            continue
        abbr = t.get("abbr")
        ids = ",".join(str(x) for x in (t.get("on_court") or []) if x)
        if abbr == game.home.abbr:
            home_ids = ids
            home_fouls = t.get("fouls")
        elif abbr == game.away.abbr:
            away_ids = ids
            away_fouls = t.get("fouls")
    return home_ids, away_ids, home_fouls, away_fouls


class TelemetryLogger:
    """Async-safe, non-blocking background telemetry writer for Apollo v4."""

    def __init__(
        self,
        path: str,
        *,
        flush_interval_s: float = 30.0,
        max_queue_size: int = 4000,
        max_batch_size: int = 250,
        retention_days: int = 14,
        max_db_bytes: int = 120 * 1024 * 1024,
        maintenance_interval_s: float = 3600.0,
        start_thread: bool = True,
    ):
        self.path = path
        self.flush_interval_s = max(0.5, float(flush_interval_s))
        self.max_batch_size = max(10, int(max_batch_size))
        self.retention_days = max(1, int(retention_days))
        self.max_db_bytes = max(1024 * 1024, int(max_db_bytes))
        self.maintenance_interval_s = max(60.0, float(maintenance_interval_s))

        self._q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=max_queue_size)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._conn_lock = threading.RLock()
        self._conn = self._open_conn(path)
        self._last_maint = time.monotonic()

        # Lightweight runtime counters (lock-free approximations for status endpoint)
        self.enqueued = 0
        self.flushed_rows = 0
        self.dropped = 0
        self.write_errors = 0
        self.last_flush_ms = 0.0
        self.last_flush_at: Optional[str] = None
        self._last_err_log = 0.0

        # Post-exit tracking state: position_id -> dict (kept tiny in RAM, pruned on settlement)
        self._post_exit: dict[int, dict[str, Any]] = {}
        self._last_watch_tick: dict[int, float] = {}
        self._last_board_snap: float = 0.0
        self._graded_segments: set[tuple[str, str]] = set()

        self._thread: Optional[threading.Thread] = None
        if start_thread:
            self._thread = threading.Thread(target=self._worker_loop, name="apollo-v4-telemetry", daemon=True)
            self._thread.start()

    @staticmethod
    def _open_conn(path: str) -> sqlite3.Connection:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=2000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.executescript(TELEMETRY_SCHEMA)
        conn.commit()
        return conn

    def _put(self, kind: str, payload: Any) -> bool:
        try:
            self._q.put_nowait((kind, payload))
            self.enqueued += 1
            if self._q.qsize() >= self.max_batch_size:
                self._wake.set()
            return True
        except queue.Full:
            self.dropped += 1
            return False

    # ------------------------------------------------------------- public API (non-blocking)
    def record_game_state(self, game: Game, *, source: str = "board", ts: Optional[str] = None) -> None:
        if game.simulated or game.state != "live":
            return
        ctx = game.context or {}
        pred = game.ml_pred
        proj = game.projection
        home_on, away_on, hf, af = _on_court_csv(game)
        score_age = round(max(0.0, time.time() - float(ctx["score_changed_at"])), 1) if ctx.get("score_changed_at") else None
        stale = 1 if float(ctx.get("feed_stale_until") or 0.0) > time.time() else 0
        row = (
            ts or now_iso(),
            game.id,
            game.label,
            source,
            int(game.period),
            round(float(game.clock_seconds), 1),
            int(game.away.score),
            int(game.home.score),
            int(game.home.score - game.away.score),
            float(game.pregame_total) if game.pregame_total is not None else None,
            float(game.fanduel.spread) if (game.fanduel and game.fanduel.spread is not None) else None,
            float(ctx["sharp_line"]) if ctx.get("sharp_line") is not None else None,
            int(ctx.get("sharp_books") or 0),
            round(float(proj.mean), 2) if proj else None,
            round(float(proj.sd), 2) if proj else None,
            round(float(proj.p_ot), 4) if proj else None,
            round(float(pred.burst_prob), 4) if pred else None,
            round(float(pred.q_total_mean), 2) if (pred and pred.q_period == game.period) else None,
            round(float(pred.q_total_sd), 2) if (pred and pred.q_period == game.period) else None,
            round(float(pred.q_margin_mean), 2) if (pred and pred.q_period == game.period) else None,
            round(float(pred.q_margin_sd), 2) if (pred and pred.q_period == game.period) else None,
            round(float(pred.game_margin_mean), 2) if pred else None,
            round(float(pred.game_margin_sd), 2) if pred else None,
            home_on,
            away_on,
            hf,
            af,
            score_age,
            stale,
        )
        self._put("gs", row)

    def record_offers(
        self,
        game: Game,
        markets: list[dict[str, Any]],
        *,
        action: str = "snapshot",
        chosen_key: Optional[str] = None,
        chosen_action: Optional[str] = None,
        reason: Optional[str] = None,
        llm_conf: Optional[float] = None,
        decision_ask: Optional[int] = None,
        final_ask: Optional[int] = None,
        fill_price: Optional[float] = None,
        contracts: Optional[float] = None,
        position_id: Optional[int] = None,
        include_game_state: bool = True,
    ) -> None:
        """Record every evaluated 80-95c candidate offer (both accepted and rejected)."""
        if game.simulated or not markets:
            return
        ts = now_iso()
        if include_game_state:
            self.record_game_state(game, source=action, ts=ts)
        for m in markets:
            tk = str(m.get("ticker") or "")
            side = str(m.get("side") or "")
            if not tk or side not in ("under", "over"):
                continue
            key = f"{tk}:{side}"
            is_chosen = chosen_key is not None and key == chosen_key
            row_action = (chosen_action or action) if is_chosen else action
            rung = game.rung(tk)
            row = (
                ts,
                game.id,
                tk,
                str(m.get("segment") or (rung.segment if rung else "game")),
                str(m.get("kind") or (rung.kind if rung else "total")),
                side,
                float(m.get("strike") if m.get("strike") is not None else (rung.strike if rung else 0.0)),
                rung.team if rung else None,
                int(m["bid_cents"]) if m.get("bid_cents") is not None else None,
                int(m["ask_cents"]) if m.get("ask_cents") is not None else None,
                int(m["spread_cents"]) if m.get("spread_cents") is not None else None,
                float(m.get("volume") or 0.0),
                int(m["ask_delta_30s"]) if m.get("ask_delta_30s") is not None else None,
                float(m["apollo_p_win"]) if m.get("apollo_p_win") is not None else None,
                float(m["fee_cents"]) if m.get("fee_cents") is not None else None,
                float(m["net_ev_cents"]) if m.get("net_ev_cents") is not None else None,
                str(m.get("zone") or ""),
                row_action,
                (reason or "")[:200] if is_chosen else None,
                float(llm_conf) if (is_chosen and llm_conf is not None) else None,
                int(decision_ask) if (is_chosen and decision_ask is not None) else None,
                int(final_ask) if (is_chosen and final_ask is not None) else None,
                float(fill_price) if (is_chosen and fill_price is not None) else None,
                float(contracts) if (is_chosen and contracts is not None) else None,
                int(position_id) if (is_chosen and position_id is not None) else None,
                None,
            )
            self._put("mo", row)

    def record_watch_point(
        self,
        *,
        position_id: int,
        game: Game,
        rung: Optional[Rung],
        ticker: str,
        side: str,
        segment: str,
        kind: str,
        strike: float,
        is_open: bool,
        p_win: Optional[float],
        ml_read: Optional[dict[str, Any]],
        event: str,
        now_mono: Optional[float] = None,
    ) -> None:
        """Record one point on a position's Watch bid/EV path (while open OR post-exit)."""
        if game.simulated:
            return
        if event == "tick":
            now_m = now_mono if now_mono is not None else time.monotonic()
            if now_m - self._last_watch_tick.get(position_id, 0.0) < 30.0:
                return
            self._last_watch_tick[position_id] = now_m
        bid = rung.bid(side) if rung else None
        ask = rung.ask(side) if rung else None
        secs_left = float(game.clock_seconds) if segment != "game" else float(game.seconds_remaining)
        burst = float(game.ml_pred.burst_prob) if game.ml_pred is not None else None
        row = (
            now_iso(),
            int(position_id),
            game.id,
            ticker,
            side,
            segment,
            kind,
            float(strike),
            1 if is_open else 0,
            int(bid) if bid is not None else None,
            int(ask) if ask is not None else None,
            round(float(p_win), 4) if p_win is not None else None,
            round(float(ml_read["p_loss"]), 4) if (ml_read and ml_read.get("p_loss") is not None) else None,
            str(ml_read.get("zone") or "") if ml_read else None,
            round(float(ml_read["sell_advantage_cents"]), 2) if (ml_read and ml_read.get("sell_advantage_cents") is not None) else None,
            round(burst, 4) if burst is not None else None,
            round(secs_left, 1),
            event,
        )
        self._put("wp", row)

    def track_post_exit(self, row: dict[str, Any], game: Optional[Game], rung: Optional[Rung]) -> None:
        """Keep recording live quotes after an early exit so Watch v4 training has uncensored paths."""
        if not row or row.get("simulated") or row.get("strategy_id") != "autonomous_brain":
            return
        pid = int(row["id"])
        self._last_watch_tick.pop(pid, None)
        if game is not None and game.settle_value(row["segment"], row["kind"], row.get("team")) is not None:
            return
        now_m = time.monotonic()
        if len(self._post_exit) >= 64:
            # Drop oldest if somehow overflowing
            oldest = min(self._post_exit, key=lambda k: self._post_exit[k]["closed_at"])
            self._post_exit.pop(oldest, None)
        self._post_exit[pid] = {
            "position_id": pid,
            "game_id": row["game_id"],
            "ticker": row["ticker"],
            "side": row["side"],
            "segment": row["segment"],
            "kind": row["kind"],
            "team": row.get("team"),
            "strike": float(row["strike"]),
            "closed_at": now_m,
            "next_at": now_m + 15.0,  # capture +15s, +30s, +60s, then every 30s until settlement
            "step": 0,
        }

    def tick_post_exit_paths(self, by_id: dict[str, Game], now_mono: Optional[float] = None) -> None:
        """Called once per engine tick: non-blocking sampling of post-exit bids until settlement."""
        if not self._post_exit:
            return
        from ..agent.policy import position_p_win

        now_m = now_mono if now_mono is not None else time.monotonic()
        done: list[int] = []
        for pid, tr in list(self._post_exit.items()):
            game = by_id.get(tr["game_id"])
            if game is None or (now_m - tr["closed_at"]) > 7200.0:
                done.append(pid)
                continue
            settled_val = game.settle_value(tr["segment"], tr["kind"], tr["team"])
            rung = game.rung(tr["ticker"])
            if settled_val is not None:
                p_w = position_p_win(tr["side"], rung) if rung else None
                self.record_watch_point(
                    position_id=pid, game=game, rung=rung, ticker=tr["ticker"], side=tr["side"],
                    segment=tr["segment"], kind=tr["kind"], strike=tr["strike"],
                    is_open=False, p_win=p_w, ml_read=None, event="settle", now_mono=now_m,
                )
                done.append(pid)
                continue
            if now_m < tr["next_at"]:
                continue
            p_w = position_p_win(tr["side"], rung) if rung else None
            step = tr["step"]
            ev = "post_exit_15s" if step == 0 else ("post_exit_30s" if step == 1 else "post_exit")
            self.record_watch_point(
                position_id=pid, game=game, rung=rung, ticker=tr["ticker"], side=tr["side"],
                segment=tr["segment"], kind=tr["kind"], strike=tr["strike"],
                is_open=False, p_win=p_w, ml_read=None, event=ev, now_mono=now_m,
            )
            tr["step"] = step + 1
            tr["next_at"] = now_m + (15.0 if step == 0 else 30.0)
        for pid in done:
            self._post_exit.pop(pid, None)

    def maybe_snapshot_board(self, games: list[Game], brain: Any, now_mono: Optional[float] = None) -> None:
        """Every 60s, record a non-blocking snapshot of all 80-95c offers on live NBA games."""
        if brain is None or not hasattr(brain, "_live_board_markets"):
            return
        now_m = now_mono if now_mono is not None else time.monotonic()
        if now_m - self._last_board_snap < 60.0:
            return
        self._last_board_snap = now_m
        for g in games:
            if g.simulated or g.state != "live" or g.ml_pred is None:
                continue
            try:
                markets = brain._live_board_markets(g, limit=24)
            except Exception:
                continue
            if markets:
                self.record_offers(g, markets, action="snapshot", include_game_state=True)

    def grade_finished_segments(self, games: list[Game]) -> None:
        """When a quarter or full game settles, enqueue compact settlement rows to grade offers."""
        ts = now_iso()
        for g in games:
            if g.simulated:
                continue
            # Check each quarter + full game once per (game_id, segment)
            seg_rungs: list[tuple[str, list[Rung]]] = []
            if g.state == "final":
                seg_rungs.append(("game", list(g.ladder) + list(g.spreads)))
            for q in (1, 2, 3, 4):
                seg = f"q{q}"
                if g.quarter_status(q) == "final":
                    qm = g.quarter_markets.get(seg) or {}
                    seg_rungs.append((seg, list(qm.get("total") or []) + list(qm.get("spread") or [])))
            for seg, rungs in seg_rungs:
                key = (g.id, seg)
                if key in self._graded_segments or not rungs:
                    continue
                self._graded_segments.add(key)
                if len(self._graded_segments) > 2000:
                    self._graded_segments.clear()
                for r in rungs:
                    val = g.settle_value(r.segment, r.kind, r.team)
                    if val is None:
                        continue
                    won_under = 1 if val < r.strike else 0
                    won_over = 1 if val > r.strike else 0
                    self._put("set", (r.ticker, "under", g.id, r.segment, r.kind, float(r.strike), won_under, float(val), ts))
                    self._put("set", (r.ticker, "over", g.id, r.segment, r.kind, float(r.strike), won_over, float(val), ts))

    # ------------------------------------------------------------- background worker & flush
    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self.flush_interval_s)
            self._wake.clear()
            self.flush()
            now_m = time.monotonic()
            if now_m - self._last_maint >= self.maintenance_interval_s:
                self._last_maint = now_m
                self.run_maintenance()
        self.flush()

    def flush(self) -> int:
        """Drain queued telemetry items and commit in ONE batched SQLite transaction."""
        gs_rows: list[tuple[Any, ...]] = []
        mo_rows: list[tuple[Any, ...]] = []
        wp_rows: list[tuple[Any, ...]] = []
        set_rows: list[tuple[Any, ...]] = []
        while True:
            try:
                kind, payload = self._q.get_nowait()
            except queue.Empty:
                break
            if kind == "gs":
                gs_rows.append(payload)
            elif kind == "mo":
                mo_rows.append(payload)
            elif kind == "wp":
                wp_rows.append(payload)
            elif kind == "set":
                set_rows.append(payload)
        total = len(gs_rows) + len(mo_rows) + len(wp_rows) + len(set_rows)
        if total == 0:
            return 0

        t0 = time.monotonic()
        try:
            with self._conn_lock:
                cur = self._conn.cursor()
                cur.execute("BEGIN IMMEDIATE")
                if gs_rows:
                    cur.executemany(
                        "INSERT INTO game_states ("
                        "ts,game_id,game_label,source,period,clock_s,away_score,home_score,margin,"
                        "pregame_total,pregame_spread,sharp_line,sharp_books,proj_mean,proj_sd,p_ot,"
                        "burst_prob,q_proj_mean,q_proj_sd,q_margin_mean,q_margin_sd,game_margin_mean,"
                        "game_margin_sd,home_on_court,away_on_court,home_fouls,away_fouls,score_age_s,feed_stale"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        gs_rows,
                    )
                if mo_rows:
                    cur.executemany(
                        "INSERT INTO market_offers ("
                        "ts,game_id,ticker,segment,kind,side,strike,team,bid,ask,spread,volume,"
                        "ask_delta_30s,apollo_p,fee_c,net_ev_c,zone,action,reason,llm_conf,"
                        "decision_ask,final_ask,fill_price,contracts,position_id,outcome_win"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        mo_rows,
                    )
                if wp_rows:
                    cur.executemany(
                        "INSERT INTO watch_paths ("
                        "ts,position_id,game_id,ticker,side,segment,kind,strike,is_open,bid,ask,"
                        "p_win,ml_p_loss,ml_zone,ml_sell_adv,burst_prob,secs_left,event"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        wp_rows,
                    )
                if set_rows:
                    cur.executemany(
                        "INSERT OR REPLACE INTO settlements ("
                        "ticker,side,game_id,segment,kind,strike,outcome_win,actual_value,settled_at"
                        ") VALUES (?,?,?,?,?,?,?,?,?)",
                        set_rows,
                    )
                    cur.executemany(
                        "UPDATE market_offers SET outcome_win=? "
                        "WHERE game_id=? AND ticker=? AND side=? AND outcome_win IS NULL",
                        [(r[6], r[2], r[0], r[1]) for r in set_rows],
                    )
                self._conn.commit()
            self.flushed_rows += total
            self.last_flush_ms = round((time.monotonic() - t0) * 1000.0, 2)
            self.last_flush_at = now_iso()
            return total
        except Exception as exc:
            self.write_errors += 1
            try:
                self._conn.rollback()
            except Exception:
                pass
            now_m = time.monotonic()
            if now_m - self._last_err_log >= 60.0:
                self._last_err_log = now_m
                log.warning("Apollo v4 telemetry flush failed (%s): %s", type(exc).__name__, exc)
            return 0

    def _disk_bytes(self) -> int:
        if self.path == ":memory:":
            return 0
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = f"{self.path}{suffix}"
            if os.path.exists(p):
                try:
                    total += os.path.getsize(p)
                except OSError:
                    pass
        return total

    def run_maintenance(self) -> dict[str, int]:
        """Prune rows older than retention_days and enforce hard max_db_bytes disk cap."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.retention_days)).isoformat()
        deleted = 0
        try:
            with self._conn_lock:
                cur = self._conn.cursor()
                cur.execute("BEGIN IMMEDIATE")
                for tbl, col in (
                    ("game_states", "ts"),
                    ("market_offers", "ts"),
                    ("watch_paths", "ts"),
                    ("settlements", "settled_at"),
                ):
                    cur.execute(f"DELETE FROM {tbl} WHERE {col} < ?", (cutoff,))
                    deleted += cur.rowcount if cur.rowcount > 0 else 0
                self._conn.commit()

                # Hard disk-ceiling guard: trim oldest 25% if file exceeds max_db_bytes
                if self.path != ":memory:" and self._disk_bytes() > self.max_db_bytes:
                    cur.execute("BEGIN IMMEDIATE")
                    for tbl in ("market_offers", "watch_paths", "game_states"):
                        n = cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                        if n > 100:
                            trim = max(1, n // 4)
                            cur.execute(
                                f"DELETE FROM {tbl} WHERE id IN (SELECT id FROM {tbl} ORDER BY id ASC LIMIT ?)",
                                (trim,),
                            )
                            deleted += cur.rowcount if cur.rowcount > 0 else 0
                    self._conn.commit()
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as exc:
            self.write_errors += 1
            log.warning("Apollo v4 telemetry maintenance failed (%s): %s", type(exc).__name__, exc)
        return {"deleted": deleted, "disk_bytes": self._disk_bytes()}

    def status(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        graded_offers = 0
        with self._conn_lock:
            for tbl in _TABLES:
                counts[tbl] = int(self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            graded_offers = int(
                self._conn.execute("SELECT COUNT(*) FROM market_offers WHERE outcome_win IS NOT NULL").fetchone()[0]
            )
        disk_b = self._disk_bytes()
        return {
            "db_path": self.path,
            "disk_mb": round(disk_b / (1024 * 1024), 2),
            "disk_cap_mb": round(self.max_db_bytes / (1024 * 1024), 1),
            "retention_days": self.retention_days,
            "queue_depth": self._q.qsize(),
            "enqueued": self.enqueued,
            "flushed_rows": self.flushed_rows,
            "dropped": self.dropped,
            "write_errors": self.write_errors,
            "last_flush_ms": self.last_flush_ms,
            "last_flush_at": self.last_flush_at,
            "active_post_exit_tracks": len(self._post_exit),
            "counts": counts,
            "graded_offers": graded_offers,
        }

    def export_jsonl_gz(self, *, table: str = "all", since: Optional[str] = None, limit: int = 200000) -> bytes:
        """Export telemetry tables as compact gzipped JSONL for offline training on gaming PC."""
        self.flush()
        targets = _TABLES if table == "all" else ((table,) if table in _TABLES else ())
        if not targets:
            raise ValueError(f"Unknown telemetry table '{table}'")
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            with self._conn_lock:
                self._conn.row_factory = sqlite3.Row
                for tbl in targets:
                    ts_col = "settled_at" if tbl == "settlements" else "ts"
                    if since:
                        sql = f"SELECT * FROM {tbl} WHERE {ts_col} >= ? ORDER BY {ts_col} ASC LIMIT ?"
                        rows = self._conn.execute(sql, (since, limit)).fetchall()
                    else:
                        sql = f"SELECT * FROM {tbl} ORDER BY {ts_col} ASC LIMIT ?"
                        rows = self._conn.execute(sql, (limit,)).fetchall()
                    for r in rows:
                        rec = {"_table": tbl, **dict(r)}
                        gz.write((json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8"))
                self._conn.row_factory = None
        return buf.getvalue()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.flush()
        with self._conn_lock:
            try:
                self._conn.close()
            except Exception:
                pass
