"""SQLite persistence: one file, one connection, a lock around writes."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- One row per position, open or closed. A closed position is a "trade".
CREATE TABLE IF NOT EXISTS positions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  status TEXT NOT NULL DEFAULT 'open',
  game_id TEXT NOT NULL,
  game_label TEXT NOT NULL,
  ticker TEXT NOT NULL,
  strike REAL NOT NULL,
  side TEXT NOT NULL,
  segment TEXT NOT NULL DEFAULT 'game',
  kind TEXT NOT NULL DEFAULT 'total',
  team TEXT,
  label TEXT,
  contracts INTEGER NOT NULL,
  entry_price INTEGER NOT NULL,
  cost REAL NOT NULL,
  fees REAL NOT NULL DEFAULT 0,
  opened_at TEXT NOT NULL,
  opened_by TEXT NOT NULL,
  mode TEXT NOT NULL,
  simulated INTEGER NOT NULL DEFAULT 0,
  training INTEGER NOT NULL DEFAULT 0,
  strategy_id TEXT,
  exit_profile TEXT,
  arm_key TEXT,
  p_win_entry REAL NOT NULL DEFAULT 0,
  context TEXT NOT NULL DEFAULT '{}',
  memory_ids TEXT NOT NULL DEFAULT '[]',
  exit_price INTEGER,
  closed_at TEXT,
  pnl REAL,
  exit_reason TEXT,
  counterfactual_pnl REAL,
  exit_verdict TEXT,
  final_total INTEGER
);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status, training);

CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  game_id TEXT,
  game_label TEXT,
  kind TEXT NOT NULL,
  ticker TEXT,
  headline TEXT NOT NULL,
  reasoning TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0,
  data TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT 'rules',
  memory_ids TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '[]',
  importance REAL NOT NULL DEFAULT 0.5,
  support INTEGER NOT NULL DEFAULT 0,
  against INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'agent',
  simulated INTEGER NOT NULL DEFAULT 0,
  trade_id INTEGER,
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  uses INTEGER NOT NULL DEFAULT 0
);

-- Learner statistics. kind = 'entry' | 'exit'. Real and simulated evidence
-- are kept apart so simulated practice can be down-weighted.
CREATE TABLE IF NOT EXISTS arms (
  key TEXT NOT NULL,
  kind TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  wins INTEGER NOT NULL DEFAULT 0,
  sum_ret REAL NOT NULL DEFAULT 0,
  sim_n INTEGER NOT NULL DEFAULT 0,
  sim_wins INTEGER NOT NULL DEFAULT 0,
  sim_sum_ret REAL NOT NULL DEFAULT 0,
  sum_prior REAL NOT NULL DEFAULT 0,
  sum_price REAL NOT NULL DEFAULT 0,
  saved INTEGER NOT NULL DEFAULT 0,
  shaken INTEGER NOT NULL DEFAULT 0,
  -- Exit styles only: each finished trade's P&L minus what holding to the end would have paid,
  -- per dollar risked (0 for a trade that was held).
  edge_n INTEGER NOT NULL DEFAULT 0,
  sum_edge REAL NOT NULL DEFAULT 0,
  sim_edge_n INTEGER NOT NULL DEFAULT 0,
  sim_sum_edge REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (key, kind)
);

CREATE TABLE IF NOT EXISTS chat (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  role TEXT NOT NULL,
  text TEXT NOT NULL,
  ts TEXT NOT NULL,
  tools TEXT NOT NULL DEFAULT '[]'
);

-- The shadow book: quarter markets the agent watched but did not trade.
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  game_id TEXT NOT NULL,
  game_label TEXT NOT NULL,
  simulated INTEGER NOT NULL DEFAULT 0,
  segment TEXT NOT NULL,
  kind TEXT NOT NULL,
  ticker TEXT NOT NULL,
  team TEXT,
  strike REAL NOT NULL,
  checkpoint TEXT NOT NULL,
  yes_ask INTEGER NOT NULL,
  no_ask INTEGER NOT NULL,
  p_yes REAL NOT NULL,
  outcome_yes INTEGER,
  created_at TEXT NOT NULL,
  UNIQUE (ticker, checkpoint)
);
CREATE INDEX IF NOT EXISTS idx_observations_game ON observations(game_id, segment);

-- Finished real games, kept after they leave the board: every play, the box score, the lines.
CREATE TABLE IF NOT EXISTS game_archive (
  game_id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  start_time TEXT NOT NULL,
  away TEXT NOT NULL,
  home TEXT NOT NULL,
  away_score INTEGER NOT NULL,
  home_score INTEGER NOT NULL,
  by_quarter TEXT NOT NULL DEFAULT '{}',
  pregame_total REAL,
  closing_line REAL,
  plays TEXT NOT NULL DEFAULT '[]',
  context TEXT,
  archived_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_game_archive_start ON game_archive(start_time);

-- Soccer trades, kept apart from the NBA book. side is 'yes' or 'no'.
CREATE TABLE IF NOT EXISTS soccer_positions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  match_id TEXT NOT NULL,
  match_label TEXT NOT NULL,
  league TEXT NOT NULL,
  ticker TEXT NOT NULL,
  segment TEXT NOT NULL,
  kind TEXT NOT NULL,
  outcome TEXT,
  strike REAL,
  side TEXT NOT NULL,
  label TEXT NOT NULL,
  contracts INTEGER NOT NULL,
  entry_price INTEGER NOT NULL,
  cost REAL NOT NULL,
  fees REAL NOT NULL DEFAULT 0,
  mode TEXT NOT NULL,
  status TEXT NOT NULL,
  exit_price INTEGER,
  exit_reason TEXT,
  pnl REAL,
  p_entry REAL,
  context TEXT,
  opened_at TEXT NOT NULL,
  closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_soccer_positions_status ON soccer_positions(status, mode);

CREATE TABLE IF NOT EXISTS equity (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  book TEXT NOT NULL,
  equity REAL NOT NULL
);

-- Money moved in or out of the Kalshi account (deposits +, withdrawals -), so the chart can leave it out.
CREATE TABLE IF NOT EXISTS cash_flows (
  id TEXT PRIMARY KEY,
  book TEXT NOT NULL,
  ts TEXT NOT NULL,
  amount REAL NOT NULL
);

-- Live Kalshi bid + ML Watch snapshots on watched bets, for future real-orderbook recalibration.
CREATE TABLE IF NOT EXISTS watch_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  position_id INTEGER NOT NULL,
  game_id TEXT NOT NULL,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  bid INTEGER,
  ask INTEGER,
  p_model REAL,
  ml_p_loss REAL,
  ml_burst_prob REAL,
  action TEXT
);
CREATE INDEX IF NOT EXISTS idx_watch_snapshots_pos ON watch_snapshots(position_id);

-- Permanent audit log of every Show favs pick (at what clock/score, why, ask price, and Won/Lost outcome).
CREATE TABLE IF NOT EXISTS favs_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  game_id TEXT NOT NULL,
  game_label TEXT NOT NULL,
  sport TEXT NOT NULL DEFAULT 'nba',
  source TEXT NOT NULL DEFAULT 'apollo_v2',
  period INTEGER,
  clock TEXT,
  score TEXT,
  ticker TEXT NOT NULL,
  segment TEXT NOT NULL DEFAULT 'game',
  kind TEXT NOT NULL DEFAULT 'total',
  team TEXT,
  strike REAL,
  side TEXT NOT NULL,
  label TEXT NOT NULL,
  where_label TEXT NOT NULL,
  ask INTEGER NOT NULL,
  bid INTEGER,
  model_p REAL NOT NULL,
  confidence REAL NOT NULL,
  edge REAL NOT NULL,
  burst_prob REAL,
  volume REAL DEFAULT 0,
  reason TEXT NOT NULL,
  outcome TEXT,
  final_value REAL,
  graded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_favs_log_game ON favs_log(game_id, outcome);
CREATE INDEX IF NOT EXISTS idx_favs_log_ts ON favs_log(ts);

-- Persisted pregame closing lines so server restarts/deploys never wipe pregame_total or spread.
CREATE TABLE IF NOT EXISTS game_lines (
  game_id TEXT PRIMARY KEY,
  pregame_total REAL,
  pregame_spread REAL,
  source TEXT,
  updated_at TEXT NOT NULL
);

-- Real live Kalshi + Sharp Consensus + Apollo v2 snapshots (every 30s) for real-market benchmarking.
CREATE TABLE IF NOT EXISTS kalshi_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  game_id TEXT NOT NULL,
  game_label TEXT NOT NULL,
  period INTEGER,
  clock TEXT,
  score_total INTEGER,
  margin INTEGER,
  pregame_total REAL,
  sharp_line REAL,
  sharp_books INTEGER DEFAULT 0,
  apollo_raw_mean REAL,
  proj_mean REAL,
  proj_sd REAL,
  p_ot REAL,
  burst_prob REAL,
  kalshi_implied REAL,
  best_under_strike REAL,
  best_under_ask INTEGER,
  best_under_bid INTEGER,
  best_under_p REAL,
  best_under_edge REAL,
  best_under_vol REAL
);
CREATE INDEX IF NOT EXISTS idx_kalshi_snap_game ON kalshi_snapshots(game_id, ts);

-- Phase 0 Apollo v4 passive telemetry: all liquid 75-96c live Kalshi market sides + outcomes.
CREATE TABLE IF NOT EXISTS apollo_v4_markets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  game_id TEXT NOT NULL,
  game_label TEXT NOT NULL,
  ticker TEXT NOT NULL,
  segment TEXT NOT NULL,
  kind TEXT NOT NULL,
  team TEXT,
  side TEXT NOT NULL,
  strike REAL NOT NULL,
  period INTEGER,
  clock_seconds REAL,
  score_total INTEGER,
  margin INTEGER,
  q_points INTEGER,
  q_margin INTEGER,
  ask INTEGER NOT NULL,
  bid INTEGER NOT NULL,
  spread INTEGER NOT NULL,
  volume REAL NOT NULL DEFAULT 0,
  ask_delta_30s INTEGER,
  bid_delta_30s INTEGER,
  kalshi_implied REAL,
  sharp_line REAL,
  apollo_p_win REAL NOT NULL,
  net_ev_cents REAL NOT NULL,
  burst_prob REAL,
  p_ot REAL,
  feed_stale INTEGER NOT NULL DEFAULT 0,
  features_json TEXT NOT NULL DEFAULT '{}',
  outcome_won INTEGER,
  final_value REAL,
  cushion_pts REAL,
  graded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_v4_markets_game_grade ON apollo_v4_markets(game_id, outcome_won);
CREATE INDEX IF NOT EXISTS idx_v4_markets_ts ON apollo_v4_markets(ts);
"""

# Columns added after a database may already exist: (table, column, definition).
MIGRATIONS = [
    ("positions", "segment", "TEXT NOT NULL DEFAULT 'game'"),
    ("positions", "kind", "TEXT NOT NULL DEFAULT 'total'"),
    ("positions", "team", "TEXT"),
    ("positions", "label", "TEXT"),
    ("positions", "watch", "INTEGER NOT NULL DEFAULT 0"),
    ("soccer_positions", "watch", "INTEGER NOT NULL DEFAULT 0"),
    ("arms", "edge_n", "INTEGER NOT NULL DEFAULT 0"),
    ("arms", "sum_edge", "REAL NOT NULL DEFAULT 0"),
    ("arms", "sim_edge_n", "INTEGER NOT NULL DEFAULT 0"),
    ("arms", "sim_sum_edge", "REAL NOT NULL DEFAULT 0"),
    ("watch_snapshots", "bid_delta_30s", "INTEGER"),
    ("watch_snapshots", "period", "INTEGER"),
    ("watch_snapshots", "clock_seconds", "REAL"),
    ("watch_snapshots", "score_total", "INTEGER"),
    ("watch_snapshots", "margin", "INTEGER"),
    ("watch_snapshots", "feed_stale", "INTEGER"),
]

JSON_COLUMNS = {"context", "memory_ids", "data", "tags", "tools", "plays", "by_quarter"}
BOOL_COLUMNS = {"simulated", "training", "pinned", "watch"}


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            if path != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            for table, column, definition in MIGRATIONS:
                have = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                if column not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # -- generic -----------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, tuple(params))
            return cur.lastrowid or 0

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [_decode(r) for r in rows]

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[dict[str, Any]]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def insert(self, table: str, row: dict[str, Any]) -> int:
        cols = list(row)
        sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
        return self.execute(sql, [_encode(c, row[c]) for c in cols])

    def update(self, table: str, row_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        sets = ",".join(f"{c}=?" for c in fields)
        self.execute(
            f"UPDATE {table} SET {sets} WHERE id=?",
            [_encode(c, v) for c, v in fields.items()] + [row_id],
        )

    # -- key/value ---------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key=?", [key])
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [key, json.dumps(value)],
        )


def _encode(col: str, value: Any) -> Any:
    if col in JSON_COLUMNS:
        return json.dumps(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    for col in out:
        if col in JSON_COLUMNS and isinstance(out[col], str):
            out[col] = json.loads(out[col])
        elif col in BOOL_COLUMNS and out[col] is not None:
            out[col] = bool(out[col])
    return out
