"""Live Zero-LLM Pre-Game NBA "Surprise Starter" Trader (`props-v1`).

Trades the structurally validated pre-game lineup-shock edge on Kalshi NBA Player Props:
  - Official NBA `Confirmed` starter (`stats.nba.com/js/data/leaders/00_daily_lineups_YYYYMMDD.json`)
  - True bench player: started <= 2 of last 10 non-DNP games (`starter_promo >= 0.80`, `prior_games >= 5`)
  - Strictly pre-tip (dual-verified: NBA `gameStatus == 1` AND ESPN `state == "pre"` AND `1..35m` before tip)
  - Target markets: `KXNBAPTS` (PTS) + `KXNBA3PT` (3PT), optionally `KXNBAREB` (`--include-reb`), never `KXNBAAST`
  - Sweet-spot rung: 1 rung per `(player, stat)` closest to `50c` mid inside `35-74c` ask, `spread <= 4c`,
    verified against live Kalshi orderbook depth before every order
  - Execution:
      * `hybrid` (default): post `post_only` Maker at `yes_bid + 1c` when `mins_to_tip > 5` and `spread >= 2c`;
        at `T-5m`, cancel any unfilled remainder and cross as Taker ONLY if ask hasn't run away (`<= initial + 2c`)
      * `taker`: immediate IOC via `KalshiClient.fill_order`
      * `maker`: `post_only` Maker at `yes_bid + 1c`, canceled cleanly before tip-off

Self-bootstrapping: caches the last 40 days of completed ESPN NBA boxscores into
`data/surprise_starter.sqlite` (~8s first run, <1s incremental) — no large training DB required.

Usage:
    # Pre-flight live scan (no orders sent):
    uv run python -m courtside.props.live_trader --scan-once

    # Live trading ($5/bet, $10/player, $50/slate, Hybrid Maker->Taker):
    uv run python -m courtside.props.live_trader --live --stake 5 --max-player 10 --max-slate 50

    # Check ledger & realized PnL:
    uv run python -m courtside.props.live_trader --status
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import signal
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from ..config import Config, get_config
from ..feeds.live import ABBR_FIX, ESPN_SCOREBOARD
from ..feeds.patterns import ESPN_SUMMARY
from ..kalshi.client import DUST, KalshiClient, KalshiError, LocationError, cents, offers, walk
from .collect_props import _EV_RE, _MONTHS, _iso_to_ts, _slate_ymd, normalize_player_name, parse_espn_boxscore

log = logging.getLogger("courtside.props.live_trader")

_ET = ZoneInfo("America/New_York")
NBA_DAILY_LINEUPS_URL = "https://stats.nba.com/js/data/leaders/00_daily_lineups_{ymd}.json"
NBA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://www.nba.com/",
    "Accept": "application/json",
}
DEFAULT_TRADER_DB = Path("data/surprise_starter.sqlite")

STAT_TO_SERIES: dict[str, str] = {
    "pts": "KXNBAPTS",
    "tpm": "KXNBA3PT",
    "reb": "KXNBAREB",
}

_TEAM_FIX = {**ABBR_FIX, "PHO": "PHX", "BRK": "BKN"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS espn_games_cache (
    espn_id TEXT PRIMARY KEY,
    slate_ymd TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    fetched_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS espn_player_logs (
    espn_id TEXT NOT NULL,
    player_id TEXT NOT NULL,
    player_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    team TEXT NOT NULL,
    slate_ymd TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    starter INTEGER NOT NULL,
    mins REAL NOT NULL,
    pts INTEGER NOT NULL,
    PRIMARY KEY (espn_id, player_id)
);
CREATE INDEX IF NOT EXISTS idx_epl_norm ON espn_player_logs(norm_name, start_ts);
CREATE INDEX IF NOT EXISTS idx_epl_slate ON espn_player_logs(slate_ymd);

CREATE TABLE IF NOT EXISTS promo_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slate_ymd TEXT NOT NULL,
    game_key TEXT NOT NULL,
    espn_id TEXT NOT NULL,
    team TEXT NOT NULL,
    opp TEXT NOT NULL,
    player_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    stat_kind TEXT NOT NULL,
    ticker TEXT NOT NULL,
    strike REAL NOT NULL,
    starter_promo REAL NOT NULL,
    starts_10 INTEGER NOT NULL,
    prior_games INTEGER NOT NULL,
    star_out_pts REAL NOT NULL DEFAULT 0.0,
    exec_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    limit_cents INTEGER NOT NULL,
    initial_ask_cents INTEGER NOT NULL,
    initial_bid_cents INTEGER NOT NULL,
    target_contracts INTEGER NOT NULL,
    filled_contracts REAL NOT NULL DEFAULT 0.0,
    avg_fill_cents REAL NOT NULL DEFAULT 0.0,
    fees_usd REAL NOT NULL DEFAULT 0.0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    order_id TEXT,
    fallback_order_id TEXT,
    start_ts INTEGER NOT NULL,
    market_result TEXT,
    realized_pnl_usd REAL,
    created_ts INTEGER NOT NULL,
    updated_ts INTEGER NOT NULL,
    note TEXT DEFAULT '',
    UNIQUE(slate_ymd, norm_name, stat_kind)
);
CREATE INDEX IF NOT EXISTS idx_po_slate ON promo_orders(slate_ymd, status);
"""


def norm_team(abbr: str) -> str:
    raw = (abbr or "").strip().upper()
    return _TEAM_FIX.get(raw, raw)


def current_slate_ymd(now_dt: Optional[datetime] = None) -> str:
    """US-Eastern NBA slate date YYYYMMDD (5 AM ET rollover so late West Coast games stay on today's slate)."""
    dt = (now_dt or datetime.now(_ET)).astimezone(_ET)
    if dt.hour < 5:
        dt = dt - timedelta(days=1)
    return dt.strftime("%Y%m%d")


def exact_kalshi_fee_usd(contracts: float, price_cents: int, *, maker: bool = False) -> float:
    """Exact Kalshi cent-rounded-up fee in dollars."""
    if contracts <= 0 or not (1 <= price_cents <= 99):
        return 0.0
    p = price_cents / 100.0
    rate = 0.0175 if maker else 0.07
    return math.ceil(rate * contracts * p * (1.0 - p) * 100.0 - 1e-9) / 100.0


def size_contracts(stake_usd: float, price_cents: int, *, maker: bool = False) -> int:
    """Largest whole contract count >= 1 whose price + exact Kalshi fee fits inside `stake_usd`."""
    if stake_usd <= 0 or not (1 <= price_cents <= 99):
        return 0
    p = price_cents / 100.0
    est = int(math.floor(stake_usd / max(p, 0.01)))
    while est > 0:
        if est * p + exact_kalshi_fee_usd(est, price_cents, maker=maker) <= stake_usd + 1e-9:
            return est
        est -= 1
    return 0


@dataclass
class PromoConfig:
    db_path: Path = DEFAULT_TRADER_DB
    live: bool = False
    exec_mode: str = "hybrid"  # "hybrid" | "taker" | "maker"
    stats: tuple[str, ...] = ("pts", "tpm")
    min_promo: float = 0.80
    min_prior_games: int = 5
    min_ask: int = 35
    max_ask: int = 74
    max_spread: int = 4
    max_slip_cents: int = 1
    max_chase_cents: int = 2
    window_max_mins: float = 35.0
    window_min_mins: float = 1.0
    maker_fallback_mins: float = 5.0
    maker_cancel_mins: float = 1.5
    stake_usd: float = 5.0
    max_per_player_usd: float = 10.0
    max_per_slate_usd: float = 50.0
    max_orders_per_slate: int = 12
    min_cash_buffer_usd: float = 50.0
    lookback_days: int = 40
    poll_fast_s: float = 15.0
    poll_idle_s: float = 60.0


# ---------------------------------------------------------------------------
# Pure, deterministic parsing & signal logic (100% unit-testable offline)
# ---------------------------------------------------------------------------


def parse_nba_daily_lineups(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse `stats.nba.com/js/data/leaders/00_daily_lineups_YYYYMMDD.json`."""
    games_out: list[dict[str, Any]] = []
    for g in payload.get("games") or []:
        away_obj = g.get("awayTeam") or {}
        home_obj = g.get("homeTeam") or {}
        away = norm_team(away_obj.get("teamAbbreviation") or "")
        home = norm_team(home_obj.get("teamAbbreviation") or "")
        if not away or not home:
            continue
        teams_data: dict[str, dict[str, Any]] = {}
        for team_code, tobj in ((away, away_obj), (home, home_obj)):
            starters: list[dict[str, Any]] = []
            inactives: list[dict[str, Any]] = []
            for p in tobj.get("players") or []:
                pname = str(p.get("playerName") or f"{p.get('firstName', '')} {p.get('lastName', '')}").strip()
                nname = normalize_player_name(pname)
                if not nname:
                    continue
                l_status = str(p.get("lineupStatus") or "").strip()
                r_status = str(p.get("rosterStatus") or "").strip()
                pos = str(p.get("position") or "").strip()
                if r_status.lower() == "inactive":
                    inactives.append({"player_name": pname, "norm_name": nname, "person_id": str(p.get("personId") or "")})
                elif l_status.lower() == "confirmed" and r_status.lower() == "active" and pos:
                    starters.append({
                        "player_name": pname,
                        "norm_name": nname,
                        "person_id": str(p.get("personId") or ""),
                        "position": pos,
                        "timestamp": str(p.get("timestamp") or ""),
                    })
            teams_data[team_code] = {"starters": starters, "inactives": inactives}
        games_out.append({
            "nba_game_id": str(g.get("gameId") or ""),
            "game_status": int(g.get("gameStatus") or 0),  # 1=pre, 2=live, 3=final
            "status_text": str(g.get("gameStatusText") or ""),
            "away": away,
            "home": home,
            "game_key": f"{away}@{home}",
            "teams": teams_data,
        })
    return games_out


def parse_espn_scoreboard(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract scheduled/live/final games from ESPN NBA scoreboard JSON."""
    out: list[dict[str, Any]] = []
    for ev in payload.get("events") or []:
        eid = str(ev.get("id") or "").strip()
        comps = ev.get("competitions") or []
        if not eid or not comps:
            continue
        comp = comps[0]
        away, home = "", ""
        for c in comp.get("competitors") or []:
            ab = norm_team((c.get("team") or {}).get("abbreviation") or "")
            if c.get("homeAway") == "home":
                home = ab
            elif c.get("homeAway") == "away":
                away = ab
        if not away or not home:
            continue
        st = (comp.get("status") or ev.get("status") or {}).get("type") or {}
        state = str(st.get("state") or "").lower()  # "pre", "in", "post"
        completed = bool(st.get("completed"))
        start_iso = comp.get("date") or ev.get("date") or ""
        start_ts = _iso_to_ts(start_iso) or 0
        out.append({
            "espn_id": eid,
            "away": away,
            "home": home,
            "game_key": f"{away}@{home}",
            "slate_ymd": _slate_ymd(start_iso),
            "start_ts": start_ts,
            "state": state,
            "completed": completed,
        })
    return out


def compute_player_starter_stats(
    rows: list[dict[str, Any]],
    before_slate_ymd: str,
) -> dict[str, Any]:
    """Compute strictly causal rolling 10-game starter rates & PPG prior to `before_slate_ymd`.

    Returns:
      - `by_team`: `{(norm_name, team): stats}` (exact team-scoped match)
      - `by_name`: `{norm_name: stats}` (for unambiguous players, seamlessly handling trades!)
    """
    by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r["slate_ymd"] >= before_slate_ymd:
            continue
        if float(r["mins"]) <= 0.0:
            continue
        by_pid[str(r["player_id"])].append(r)

    by_team: dict[tuple[str, str], dict[str, Any]] = {}
    name_pids: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for pid, logs in by_pid.items():
        logs.sort(key=lambda x: (int(x["start_ts"]), str(x["espn_id"])))
        last10 = logs[-10:]
        n_prior = len(logs)
        starts_10 = sum(int(x["starter"]) for x in last10)
        denom = max(len(last10), 1)
        starter_rate = starts_10 / denom
        promo = 1.0 - starter_rate
        ppg_10 = sum(float(x["pts"]) for x in last10) / denom
        latest = logs[-1]
        info = {
            "player_id": pid,
            "player_name": latest["player_name"],
            "norm_name": latest["norm_name"],
            "recent_team": norm_team(latest["team"]),
            "prior_games": n_prior,
            "starts_10": starts_10,
            "window_n": len(last10),
            "starter_promo": round(promo, 4),
            "ppg_10": round(ppg_10, 2),
        }
        # Map under all teams the player appeared for (latest wins if same name+team)
        for lg in logs:
            by_team[(latest["norm_name"], norm_team(lg["team"]))] = info
        name_pids[latest["norm_name"]].append(info)

    by_name: dict[str, dict[str, Any]] = {}
    for nname, plist in name_pids.items():
        if len(plist) == 1:
            by_name[nname] = plist[0]

    return {"by_team": by_team, "by_name": by_name}


def lookup_player_history(history: dict[str, Any], norm_name: str, team: str) -> Optional[dict[str, Any]]:
    """Team-scoped lookup first; unambiguous name fallback handles newly traded players."""
    hit = history["by_team"].get((norm_name, norm_team(team)))
    if hit is not None:
        return hit
    return history["by_name"].get(norm_name)


def detect_surprise_starters(
    nba_games: list[dict[str, Any]],
    espn_schedule: list[dict[str, Any]],
    history: dict[str, Any],
    cfg: PromoConfig,
    *,
    now_ts: int,
    ignore_window: bool = False,
) -> list[dict[str, Any]]:
    """Return every confirmed pre-game Surprise Starter matching all causal & timing rules."""
    espn_by_key = {g["game_key"]: g for g in espn_schedule}
    triggers: list[dict[str, Any]] = []

    for ng in nba_games:
        eg = espn_by_key.get(ng["game_key"])
        if eg is None:
            continue
        # Dual pre-game lock: NEVER enter once game is live or final!
        if ng["game_status"] != 1 or eg["state"] != "pre" or eg["completed"]:
            continue
        start_ts = int(eg["start_ts"])
        mins_to_tip = (start_ts - now_ts) / 60.0
        if not ignore_window:
            if not (cfg.window_min_mins <= mins_to_tip <= cfg.window_max_mins):
                continue

        for team_code, opp_code in ((ng["away"], ng["home"]), (ng["home"], ng["away"])):
            tdata = ng["teams"].get(team_code) or {}
            # Compute high-scoring inactive teammates (context telemetry)
            star_out_pts = 0.0
            for inact in tdata.get("inactives") or []:
                ih = lookup_player_history(history, inact["norm_name"], team_code)
                if ih and ih["prior_games"] >= 3 and ih["ppg_10"] >= 15.0:
                    star_out_pts += ih["ppg_10"]

            for st in tdata.get("starters") or []:
                ph = lookup_player_history(history, st["norm_name"], team_code)
                if ph is None:
                    continue
                if ph["prior_games"] < cfg.min_prior_games:
                    continue
                if ph["starter_promo"] < cfg.min_promo - 1e-9:
                    continue
                triggers.append({
                    "game_key": ng["game_key"],
                    "espn_id": eg["espn_id"],
                    "slate_ymd": eg["slate_ymd"],
                    "start_ts": start_ts,
                    "mins_to_tip": round(mins_to_tip, 1),
                    "team": team_code,
                    "opp": opp_code,
                    "player_name": st["player_name"],
                    "norm_name": st["norm_name"],
                    "position": st["position"],
                    "lineup_ts": st["timestamp"],
                    "prior_games": ph["prior_games"],
                    "starts_10": ph["starts_10"],
                    "window_n": ph["window_n"],
                    "starter_promo": ph["starter_promo"],
                    "ppg_10": ph["ppg_10"],
                    "star_out_pts": round(star_out_pts, 1),
                })
    return triggers


def parse_open_prop_market(raw: dict[str, Any], series_ticker: str) -> Optional[dict[str, Any]]:
    """Parse an active/open Kalshi NBA player prop market from `GET /events?with_nested_markets=true`."""
    status = str(raw.get("status") or "").lower()
    if status not in ("active", "open", "initialized"):
        return None
    ticker = str(raw.get("ticker") or "")
    ev = str(raw.get("event_ticker") or "")
    m = _EV_RE.match(ev.strip().upper())
    if not m:
        return None
    yy, mon, dd, gcode = int(m.group(1)), _MONTHS.get(m.group(2)), int(m.group(3)), m.group(4)
    if not mon:
        return None
    slate_ymd = f"{2000 + yy:04d}{mon:02d}{dd:02d}"

    fl = raw.get("floor_strike")
    if fl is None:
        return None
    try:
        strike = float(fl)
    except (TypeError, ValueError):
        return None

    title = str(raw.get("title") or raw.get("yes_sub_title") or "").strip()
    if ":" not in title:
        return None
    pname = title.split(":", 1)[0].strip()
    nname = normalize_player_name(pname)
    if not nname:
        return None

    yb = cents(raw.get("yes_bid_dollars"))
    ya = cents(raw.get("yes_ask_dollars"))
    if yb is None or ya is None or yb <= 0 or ya <= yb:
        return None

    parts = ticker.split("-")
    team_hint = norm_team(parts[2][:3]) if len(parts) >= 3 and len(parts[2]) >= 3 else ""

    stat_kind = next((k for k, v in STAT_TO_SERIES.items() if v == series_ticker), None)
    if stat_kind is None:
        return None

    return {
        "ticker": ticker,
        "event_ticker": ev,
        "series_ticker": series_ticker,
        "stat_kind": stat_kind,
        "slate_ymd": slate_ymd,
        "game_code": gcode,
        "away": norm_team(gcode[:3]),
        "home": norm_team(gcode[3:]),
        "player_name": pname,
        "norm_name": nname,
        "team_hint": team_hint,
        "strike": strike,
        "yes_bid": yb,
        "yes_ask": ya,
        "spread": ya - yb,
        "yes_mid": 0.5 * (yb + ya),
        "ask_size": float(raw.get("yes_ask_size_fp") or 0.0),
        "bid_size": float(raw.get("yes_bid_size_fp") or 0.0),
        "volume": float(raw.get("volume_fp") or 0.0),
    }


def select_best_rung(
    markets: list[dict[str, Any]],
    *,
    slate_ymd: str,
    norm_name: str,
    team: str,
    opp: str,
    stat_kind: str,
    cfg: PromoConfig,
) -> Optional[dict[str, Any]]:
    """Select the ONE rung closest to 50c mid within `[min_ask, max_ask]` and `spread <= max_spread`."""
    t_norm = norm_team(team)
    o_norm = norm_team(opp)
    best: Optional[dict[str, Any]] = None
    best_dist = 999.0

    for m in markets:
        if m["slate_ymd"] != slate_ymd or m["stat_kind"] != stat_kind or m["norm_name"] != norm_name:
            continue
        # Ensure market belongs to this exact matchup & team
        if {m["away"], m["home"]} != {t_norm, o_norm}:
            continue
        if m["team_hint"] and m["team_hint"] != t_norm:
            continue
        if not (cfg.min_ask <= m["yes_ask"] <= cfg.max_ask):
            continue
        if m["spread"] > cfg.max_spread:
            continue
        dist = abs(m["yes_mid"] - 50.0)
        if dist < best_dist:
            best_dist = dist
            best = m
    return best


# ---------------------------------------------------------------------------
# SQLite persistence & anti-duplicate order ledger
# ---------------------------------------------------------------------------


class SurpriseStarterDB:
    def __init__(self, path: Path | str = DEFAULT_TRADER_DB):
        self.path = Path(path) if str(path) != ":memory:" else Path(":memory:")
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def cached_espn_ids(self) -> set[str]:
        rows = self.conn.execute("SELECT espn_id FROM espn_games_cache").fetchall()
        return {str(r["espn_id"]) for r in rows}

    def save_espn_game(
        self,
        espn_id: str,
        slate_ymd: str,
        start_ts: int,
        away: str,
        home: str,
        box_rows: list[tuple[Any, ...]],
    ) -> None:
        now = int(time.time())
        self.conn.execute(
            "INSERT OR REPLACE INTO espn_games_cache (espn_id, slate_ymd, start_ts, away, home, fetched_ts) VALUES (?,?,?,?,?,?)",
            (espn_id, slate_ymd, start_ts, away, home, now),
        )
        # `parse_espn_boxscore` tuple layout:
        # (espn_id, pid, pname, norm_name, team, opp, is_home, starter, dnp, mins, pts, ...)
        ins = [
            (r[0], r[1], r[2], r[3], norm_team(r[4]), slate_ymd, start_ts, int(r[7]), float(r[9]), int(r[10]))
            for r in box_rows
        ]
        self.conn.executemany(
            """INSERT OR REPLACE INTO espn_player_logs
               (espn_id, player_id, player_name, norm_name, team, slate_ymd, start_ts, starter, mins, pts)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ins,
        )
        self.conn.commit()

    def load_history(self, before_slate_ymd: str) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT * FROM espn_player_logs WHERE slate_ymd < ? AND mins > 0",
            (before_slate_ymd,),
        ).fetchall()
        return compute_player_starter_stats([dict(r) for r in rows], before_slate_ymd)

    def has_order(self, slate_ymd: str, norm_name: str, stat_kind: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM promo_orders WHERE slate_ymd=? AND norm_name=? AND stat_kind=?",
            (slate_ymd, norm_name, stat_kind),
        ).fetchone()
        return row is not None

    def slate_exposure(self, slate_ymd: str) -> tuple[float, int, dict[str, float]]:
        """Return (total_committed_usd, active_order_count, per_player_committed_usd)."""
        rows = self.conn.execute(
            "SELECT norm_name, status, limit_cents, target_contracts, cost_usd FROM promo_orders WHERE slate_ymd=?",
            (slate_ymd,),
        ).fetchall()
        tot = 0.0
        cnt = 0
        by_player: dict[str, float] = defaultdict(float)
        for r in rows:
            if r["status"] in ("rejected", "failed", "canceled_empty"):
                continue
            committed = float(r["cost_usd"]) if float(r["cost_usd"]) > 0 else (
                int(r["target_contracts"]) * int(r["limit_cents"]) / 100.0
            )
            tot += committed
            cnt += 1
            by_player[str(r["norm_name"])] += committed
        return round(tot, 2), cnt, dict(by_player)

    def reserve_order(
        self,
        *,
        trigger: dict[str, Any],
        market: dict[str, Any],
        exec_mode: str,
        limit_cents: int,
        target_contracts: int,
    ) -> Optional[int]:
        """Atomically reserve `(slate_ymd, norm_name, stat_kind)` BEFORE sending any Kalshi HTTP order."""
        now = int(time.time())
        try:
            cur = self.conn.execute(
                """INSERT INTO promo_orders (
                    slate_ymd, game_key, espn_id, team, opp, player_name, norm_name, stat_kind,
                    ticker, strike, starter_promo, starts_10, prior_games, star_out_pts,
                    exec_mode, status, limit_cents, initial_ask_cents, initial_bid_cents,
                    target_contracts, start_ts, created_ts, updated_ts
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trigger["slate_ymd"], trigger["game_key"], trigger["espn_id"], trigger["team"], trigger["opp"],
                    trigger["player_name"], trigger["norm_name"], market["stat_kind"], market["ticker"],
                    float(market["strike"]), float(trigger["starter_promo"]), int(trigger["starts_10"]),
                    int(trigger["prior_games"]), float(trigger["star_out_pts"]), exec_mode, "pending",
                    int(limit_cents), int(market["yes_ask"]), int(market["yes_bid"]),
                    int(target_contracts), int(trigger["start_ts"]), now, now,
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def update_order(self, row_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_ts"] = int(time.time())
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [row_id]
        self.conn.execute(f"UPDATE promo_orders SET {cols} WHERE id=?", vals)
        self.conn.commit()

    def resting_orders(self, slate_ymd: Optional[str] = None) -> list[dict[str, Any]]:
        if slate_ymd:
            rows = self.conn.execute(
                "SELECT * FROM promo_orders WHERE slate_ymd=? AND status='resting'",
                (slate_ymd,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM promo_orders WHERE status='resting'").fetchall()
        return [dict(r) for r in rows]

    def unsettled_orders(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM promo_orders WHERE filled_contracts > 0 AND market_result IS NULL"
        ).fetchall()
        return [dict(r) for r in rows]

    def summary(self, slate_ymd: Optional[str] = None) -> dict[str, Any]:
        if slate_ymd:
            rows = [dict(r) for r in self.conn.execute("SELECT * FROM promo_orders WHERE slate_ymd=? ORDER BY id", (slate_ymd,)).fetchall()]
        else:
            rows = [dict(r) for r in self.conn.execute("SELECT * FROM promo_orders ORDER BY id").fetchall()]
        filled = [r for r in rows if float(r["filled_contracts"]) > 0]
        settled = [r for r in filled if r["market_result"] is not None]
        wins = sum(1 for r in settled if r["market_result"] == "yes")
        losses = sum(1 for r in settled if r["market_result"] == "no")
        voids = sum(1 for r in settled if r["market_result"] not in ("yes", "no"))
        pnl = sum(float(r["realized_pnl_usd"] or 0.0) for r in settled)
        cost = sum(float(r["cost_usd"] or 0.0) for r in settled)
        return {
            "total_rows": len(rows),
            "filled_orders": len(filled),
            "resting_orders": sum(1 for r in rows if r["status"] == "resting"),
            "settled_orders": len(settled),
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "settled_cost_usd": round(cost, 2),
            "realized_pnl_usd": round(pnl, 2),
            "roi_pct": round(pnl / cost * 100.0, 2) if cost > 0 else 0.0,
            "orders": rows,
        }


# ---------------------------------------------------------------------------
# Live Scanner & Order Execution Engine
# ---------------------------------------------------------------------------


class SurpriseStarterTrader:
    def __init__(
        self,
        cfg: PromoConfig,
        app_cfg: Optional[Config] = None,
        kalshi: Optional[KalshiClient] = None,
        *,
        owns_kalshi: Optional[bool] = None,
    ):
        self.cfg = cfg
        self.app_cfg = app_cfg or get_config()
        self.db = SurpriseStarterDB(cfg.db_path)
        self._owns_kalshi = (kalshi is None) if owns_kalshi is None else owns_kalshi
        self.kalshi = kalshi or KalshiClient(
            key_id=self.app_cfg.kalshi_api_key_id,
            private_key_pem=self.app_cfg.private_key,
            host=self.app_cfg.trading_host,
        )
        self._http = httpx.AsyncClient(timeout=15.0)
        self._history_slate: Optional[str] = None
        self._history: dict[str, Any] = {"by_team": {}, "by_name": {}}

    async def aclose(self) -> None:
        await self._http.aclose()
        if self._owns_kalshi:
            await self.kalshi.aclose()
        self.db.close()

    # -- External Data Fetchers ---------------------------------------------

    async def fetch_espn_scoreboard(self, ymd: str) -> list[dict[str, Any]]:
        r = await self._http.get(ESPN_SCOREBOARD, params={"dates": ymd, "limit": 50})
        r.raise_for_status()
        return parse_espn_scoreboard(r.json())

    async def fetch_nba_lineups(self, ymd: str) -> list[dict[str, Any]]:
        url = NBA_DAILY_LINEUPS_URL.format(ymd=ymd)
        r = await self._http.get(url, headers=NBA_HEADERS, follow_redirects=False)
        if r.status_code in (301, 302, 404):
            # NBA publishes the daily lineups file on the morning of the slate
            return []
        r.raise_for_status()
        return parse_nba_daily_lineups(r.json())

    async def fetch_open_prop_markets(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for stat in self.cfg.stats:
            series = STAT_TO_SERIES[stat]
            evs = await self.kalshi.events(series)
            for ev in evs:
                for raw_m in ev.get("markets") or []:
                    pm = parse_open_prop_market(raw_m, series)
                    if pm is not None:
                        out.append(pm)
        return out

    async def bootstrap_espn_history(self, today_slate: str) -> int:
        """Fetch & cache any uncached completed NBA games from the last `lookback_days`."""
        cached = self.db.cached_espn_ids()
        base_dt = datetime.strptime(today_slate, "%Y%m%d")
        dates = [(base_dt - timedelta(days=d)).strftime("%Y%m%d") for d in range(1, self.cfg.lookback_days + 1)]

        sem = asyncio.Semaphore(8)
        missing_games: list[dict[str, Any]] = []

        async def _scan_day(ymd: str) -> list[dict[str, Any]]:
            async with sem:
                try:
                    return await self.fetch_espn_scoreboard(ymd)
                except Exception as exc:
                    log.warning("ESPN scoreboard fetch failed for %s: %s", ymd, exc)
                    return []

        day_results = await asyncio.gather(*(_scan_day(d) for d in dates))
        seen: set[str] = set()
        for games in day_results:
            for g in games:
                if g["completed"] and g["espn_id"] not in cached and g["espn_id"] not in seen and g["slate_ymd"] < today_slate:
                    seen.add(g["espn_id"])
                    missing_games.append(g)

        if not missing_games:
            self._history = self.db.load_history(today_slate)
            self._history_slate = today_slate
            return 0

        log.info("Caching %d completed ESPN boxscores for rolling 10-game starter history...", len(missing_games))

        async def _fetch_box(g: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[Any, ...]]]:
            async with sem:
                try:
                    r = await self._http.get(ESPN_SUMMARY, params={"event": g["espn_id"]})
                    r.raise_for_status()
                    return g, parse_espn_boxscore(r.json(), g["espn_id"], g["home"], g["away"])
                except Exception as exc:
                    log.warning("ESPN boxscore fetch failed for %s: %s", g["espn_id"], exc)
                    return g, []

        box_results = await asyncio.gather(*(_fetch_box(g) for g in missing_games))
        saved = 0
        for g, rows in box_results:
            if rows:
                self.db.save_espn_game(g["espn_id"], g["slate_ymd"], g["start_ts"], g["away"], g["home"], rows)
                saved += 1

        self._history = self.db.load_history(today_slate)
        self._history_slate = today_slate
        log.info("Cached %d new boxscores (%d unique players tracked).", saved, len(self._history["by_name"]))
        return saved

    # -- Orderbook & Fill Helpers -------------------------------------------

    async def inspect_book_for_buy_yes(self, ticker: str, contracts: int) -> dict[str, Any]:
        """Inspect live Kalshi orderbook for buying YES contracts."""
        book = await self.kalshi.orderbook(ticker)
        yes_bids = book.get("yes") or []
        yes_asks = offers(book, "over", "buy")
        best_bid = int(round(yes_bids[0][0])) if yes_bids else 0
        best_ask = int(round(yes_asks[0][0])) if yes_asks else 100
        w = walk(yes_asks, float(contracts))
        return {
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": best_ask - best_bid,
            "bid_size": round(yes_bids[0][1], 2) if yes_bids else 0.0,
            "ask_size": round(yes_asks[0][1], 2) if yes_asks else 0.0,
            "walk_contracts": w["contracts"],
            "walk_avg": round(w["avg"], 2) if w["avg"] is not None else None,
            "walk_worst": round(w["worst"], 2) if w["worst"] is not None else None,
        }

    async def _sync_order_fills(self, ticker: str, order_ids: list[str]) -> tuple[float, float, float]:
        """Return (total_filled, weighted_avg_yes_cents, total_fees_usd) across `order_ids`."""
        wanted = {oid for oid in order_ids if oid}
        if not wanted:
            return 0.0, 0.0, 0.0
        fills = await self.kalshi.fills(ticker, limit=100)
        tot_n, tot_px_n, tot_fee = 0.0, 0.0, 0.0
        for f in fills:
            if f.get("order_id") in wanted and float(f.get("count") or 0) > 0:
                n = float(f["count"])
                tot_n += n
                tot_px_n += n * float(f["yes_price"])
                tot_fee += float(f["fee"])
        avg_c = (tot_px_n / tot_n) if tot_n > DUST else 0.0
        return round(tot_n, 2), round(avg_c, 2), round(tot_fee, 4)

    # -- Manage Resting Maker Orders & T-5m Hybrid Fallback -----------------

    async def manage_resting_orders(self, nba_by_key: dict[str, dict[str, Any]], now_ts: int) -> None:
        resting = self.db.resting_orders()
        if not resting:
            return

        for row in resting:
            oid = row["order_id"]
            ticker = row["ticker"]
            mins_left = (int(row["start_ts"]) - now_ts) / 60.0
            ng = nba_by_key.get(row["game_key"])
            game_started = (ng is not None and ng["game_status"] != 1) or mins_left <= self.cfg.maker_cancel_mins

            # Check whether resting order is still open or already filled
            try:
                open_ords = await self.kalshi.open_orders(ticker=ticker)
                still_open = any(str(o.get("order_id")) == str(oid) for o in open_ords)
            except KalshiError as exc:
                log.warning("Could not check open orders for %s: %s", ticker, exc)
                still_open = True

            filled_n, avg_c, fees = await self._sync_order_fills(ticker, [oid])
            rem = max(0.0, float(row["target_contracts"]) - filled_n)

            if not still_open or rem <= DUST:
                if not still_open and filled_n <= DUST:
                    await asyncio.sleep(0.5)
                    filled_n, avg_c, fees = await self._sync_order_fills(ticker, [oid])
                status = "filled" if filled_n > DUST else "canceled_empty"
                cost = round(filled_n * avg_c / 100.0 + fees, 4) if filled_n > DUST else 0.0
                self.db.update_order(
                    row["id"],
                    status=status,
                    filled_contracts=filled_n,
                    avg_fill_cents=avg_c,
                    fees_usd=fees,
                    cost_usd=cost,
                    note="maker_complete",
                )
                log.info("Maker %s %s (%s): %s %.2f cts @ %.1fc", row["player_name"], row["stat_kind"], ticker, status, filled_n, avg_c)
                continue

            # Hybrid T-5m fallback OR pre-tip cancel
            should_fallback = (row["exec_mode"] == "hybrid") and (mins_left <= self.cfg.maker_fallback_mins)
            if not (should_fallback or game_started):
                continue

            # Cancel resting order first!
            try:
                await self.kalshi.cancel_order(oid)
                await asyncio.sleep(0.5)
            except KalshiError as exc:
                log.warning("Cancel resting order %s (%s) returned: %s", oid, ticker, exc)

            # Re-sync fills after cancel so we never over-buy
            filled_n, avg_c, fees = await self._sync_order_fills(ticker, [oid])
            rem = max(0.0, float(row["target_contracts"]) - filled_n)
            fallback_oid = None
            note = "maker_canceled_pretip"

            if should_fallback and not game_started and rem >= 1.0 and mins_left >= self.cfg.window_min_mins:
                rem_int = int(math.floor(rem))
                try:
                    bk = await self.inspect_book_for_buy_yes(ticker, rem_int)
                    max_allowed_ask = min(self.cfg.max_ask, int(row["initial_ask_cents"]) + self.cfg.max_chase_cents)
                    if (
                        self.cfg.min_ask <= bk["best_ask"] <= max_allowed_ask
                        and bk["spread"] <= self.cfg.max_spread
                        and bk["walk_contracts"] >= 1.0
                        and bk["walk_avg"] is not None
                        and bk["walk_avg"] <= bk["best_ask"] + self.cfg.max_slip_cents
                    ):
                        limit_take = min(bk["best_ask"] + self.cfg.max_slip_cents, max_allowed_ask)
                        fill = await self.kalshi.fill_order(ticker, "over", "buy", rem_int, limit_take, tries=2, pause=1.0)
                        fallback_oid = fill.get("order_id")
                        if fill["filled"] > 0:
                            tot_n = filled_n + fill["filled"]
                            avg_c = (filled_n * avg_c + fill["filled"] * fill["price"]) / tot_n
                            filled_n = round(tot_n, 2)
                            fees = round(fees + fill["fees"], 4)
                            note = "hybrid_taker_fallback"
                    else:
                        note = f"fallback_skipped(ask={bk['best_ask']}c,max={max_allowed_ask}c,sp={bk['spread']}c)"
                except KalshiError as exc:
                    note = f"fallback_err:{str(exc)[:80]}"
                    log.warning("Hybrid taker fallback failed for %s: %s", ticker, exc)

            final_status = "filled" if filled_n > DUST else "canceled_empty"
            cost = round(filled_n * avg_c / 100.0 + fees, 4) if filled_n > DUST else 0.0
            self.db.update_order(
                row["id"],
                status=final_status,
                filled_contracts=filled_n,
                avg_fill_cents=round(avg_c, 2),
                fees_usd=fees,
                cost_usd=cost,
                fallback_order_id=fallback_oid,
                note=note,
            )
            log.info(
                "Finalized %s %s (%s): %s %.2f/%.0f cts @ %.1fc (cost $%.2f) [%s]",
                row["player_name"], row["stat_kind"], ticker, final_status, filled_n, row["target_contracts"], avg_c, cost, note,
            )

    async def cancel_all_resting(self) -> None:
        """Safety cleanup on shutdown: cancel every resting order we opened."""
        resting = self.db.resting_orders()
        for row in resting:
            oid = row["order_id"]
            if not oid:
                continue
            try:
                await self.kalshi.cancel_order(oid)
                log.info("Shutdown canceled resting order %s (%s)", oid, row["ticker"])
            except Exception as exc:
                log.warning("Shutdown cancel failed for %s: %s", oid, exc)
            try:
                filled_n, avg_c, fees = await self._sync_order_fills(row["ticker"], [oid])
                cost = round(filled_n * avg_c / 100.0 + fees, 4) if filled_n > DUST else 0.0
                self.db.update_order(
                    row["id"],
                    status="filled" if filled_n > DUST else "canceled_empty",
                    filled_contracts=filled_n,
                    avg_fill_cents=avg_c,
                    fees_usd=fees,
                    cost_usd=cost,
                    note="canceled_on_shutdown",
                )
            except Exception:
                pass

    # -- Auto-Settlement ----------------------------------------------------

    async def settle_finished_orders(self) -> int:
        """Check Kalshi settlement results for all filled unsettled orders."""
        unsettled = self.db.unsettled_orders()
        count = 0
        for row in unsettled:
            try:
                m = await self.kalshi.market(row["ticker"])
            except KalshiError:
                continue
            res = str(m.get("result") or "").lower().strip()
            if res not in ("yes", "no", "scalar", "void"):
                continue
            filled = float(row["filled_contracts"])
            cost = float(row["cost_usd"])
            if res == "yes":
                payout = filled * 1.0
            elif res == "no":
                payout = 0.0
            else:
                # DNP / voided markets refund at fair value (~cost ex-fee)
                payout = round(filled * float(row["avg_fill_cents"]) / 100.0, 4)
            pnl = round(payout - cost, 2)
            self.db.update_order(row["id"], market_result=res, realized_pnl_usd=pnl)
            log.info(
                "SETTLED %s %s (%s) -> %s | filled=%.2f @ %.1fc | PnL=$%+.2f",
                row["player_name"], row["stat_kind"], row["ticker"], res.upper(), filled, row["avg_fill_cents"], pnl,
            )
            count += 1
        return count

    # -- Main Scan & Execute Tick -------------------------------------------

    async def scan_and_trade_once(
        self,
        *,
        slate_ymd: Optional[str] = None,
        ignore_window: bool = False,
        espn_games: Optional[list[dict[str, Any]]] = None,
        nba_games: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        today = slate_ymd or current_slate_ymd()
        if self._history_slate != today:
            await self.bootstrap_espn_history(today)

        now_ts = int(time.time())
        if espn_games is None or nba_games is None:
            fetched_espn, fetched_nba = await asyncio.gather(
                self.fetch_espn_scoreboard(today),
                self.fetch_nba_lineups(today),
            )
            espn_games = fetched_espn if espn_games is None else espn_games
            nba_games = fetched_nba if nba_games is None else nba_games
        nba_by_key = {g["game_key"]: g for g in nba_games}

        # 1. Manage any active resting Maker orders first (live mode only)
        if self.cfg.live:
            await self.manage_resting_orders(nba_by_key, now_ts)

        # 2. Detect qualifying Surprise Starters
        triggers = detect_surprise_starters(
            nba_games, espn_games, self._history, self.cfg, now_ts=now_ts, ignore_window=ignore_window
        )

        # 3. Fetch open Kalshi prop markets only if we have triggers (or in scan-once mode)
        open_markets: list[dict[str, Any]] = []
        if triggers:
            open_markets = await self.fetch_open_prop_markets()

        # Fetch account balance & existing positions once if live & we have candidates
        cash_available: Optional[float] = None
        existing_pos: dict[str, float] = {}
        if self.cfg.live and triggers:
            bal = await self.kalshi.balance()
            cash_available = float(bal["cash"])
            existing_pos = await self.kalshi.positions()

        slate_spent, slate_cnt, per_player = self.db.slate_exposure(today)
        candidates_report: list[dict[str, Any]] = []
        orders_sent = 0

        for trig in triggers:
            for stat in self.cfg.stats:
                rung = select_best_rung(
                    open_markets,
                    slate_ymd=today,
                    norm_name=trig["norm_name"],
                    team=trig["team"],
                    opp=trig["opp"],
                    stat_kind=stat,
                    cfg=self.cfg,
                )
                if rung is None:
                    continue

                # Determine execution price & contract count
                use_maker = (
                    self.cfg.exec_mode == "maker"
                    or (self.cfg.exec_mode == "hybrid" and trig["mins_to_tip"] > self.cfg.maker_fallback_mins and rung["spread"] >= 2)
                )
                limit_c = (rung["yes_bid"] + 1) if use_maker else rung["yes_ask"]
                n_cts = size_contracts(self.cfg.stake_usd, limit_c, maker=use_maker)
                if n_cts < 1:
                    continue

                # Inspect live orderbook depth
                try:
                    bk = await self.inspect_book_for_buy_yes(rung["ticker"], n_cts)
                except KalshiError as exc:
                    log.warning("Orderbook check failed for %s: %s", rung["ticker"], exc)
                    continue

                # Refresh quotes from actual orderbook
                best_bid, best_ask, spread = bk["best_bid"], bk["best_ask"], bk["spread"]
                book_ok = (
                    self.cfg.min_ask <= best_ask <= self.cfg.max_ask
                    and best_bid > 0
                    and spread <= self.cfg.max_spread
                    and bk["walk_contracts"] >= min(n_cts, 3)
                    and bk["walk_avg"] is not None
                    and bk["walk_avg"] <= best_ask + self.cfg.max_slip_cents
                )

                cand_info = {
                    "game": trig["game_key"],
                    "mins_to_tip": trig["mins_to_tip"],
                    "player": trig["player_name"],
                    "team": trig["team"],
                    "starts_10": f"{trig['starts_10']}/{trig['window_n']}",
                    "promo": trig["starter_promo"],
                    "star_out_pts": trig["star_out_pts"],
                    "stat": stat,
                    "ticker": rung["ticker"],
                    "strike": rung["strike"],
                    "bid": best_bid,
                    "ask": best_ask,
                    "spread": spread,
                    "ask_size": bk["ask_size"],
                    "walk_avg": bk["walk_avg"],
                    "book_ok": book_ok,
                    "planned_mode": "maker_post_only" if (use_maker and spread >= 2) else "taker_ioc",
                    "contracts": n_cts,
                    "action": "dry_run",
                }
                candidates_report.append(cand_info)

                if not self.cfg.live:
                    continue

                # --- Live Risk & Anti-Duplicate Guardrails ---
                if not book_ok:
                    cand_info["action"] = "skipped_book_depth"
                    continue
                if self.db.has_order(today, trig["norm_name"], stat):
                    cand_info["action"] = "skipped_already_ordered"
                    continue
                if abs(existing_pos.get(rung["ticker"], 0.0)) > DUST:
                    cand_info["action"] = "skipped_existing_kalshi_pos"
                    continue
                if slate_cnt >= self.cfg.max_orders_per_slate:
                    cand_info["action"] = "skipped_max_slate_orders"
                    continue
                if slate_spent + self.cfg.stake_usd > self.cfg.max_per_slate_usd + 1e-9:
                    cand_info["action"] = "skipped_max_slate_cap"
                    continue
                p_spent = per_player.get(trig["norm_name"], 0.0)
                if p_spent + self.cfg.stake_usd > self.cfg.max_per_player_usd + 1e-9:
                    cand_info["action"] = "skipped_max_player_cap"
                    continue
                if cash_available is not None and (cash_available - self.cfg.stake_usd) < self.cfg.min_cash_buffer_usd:
                    cand_info["action"] = "skipped_cash_buffer"
                    continue

                # Re-compute exact limit & contracts against fresh orderbook
                use_maker_now = (
                    self.cfg.exec_mode == "maker"
                    or (self.cfg.exec_mode == "hybrid" and trig["mins_to_tip"] > self.cfg.maker_fallback_mins and spread >= 2)
                )
                exec_limit = (best_bid + 1) if use_maker_now else min(best_ask + self.cfg.max_slip_cents, self.cfg.max_ask)
                n_cts = size_contracts(self.cfg.stake_usd, exec_limit, maker=use_maker_now)
                if n_cts < 1:
                    cand_info["action"] = "skipped_size_zero"
                    continue

                # Atomic DB lock before sending order
                row_id = self.db.reserve_order(
                    trigger=trig,
                    market={**rung, "yes_bid": best_bid, "yes_ask": best_ask},
                    exec_mode=self.cfg.exec_mode,
                    limit_cents=exec_limit,
                    target_contracts=n_cts,
                )
                if row_id is None:
                    cand_info["action"] = "skipped_db_lock"
                    continue

                # Execute LIVE order on Kalshi!
                try:
                    if use_maker_now:
                        try:
                            res = await self.kalshi.place_resting_order(
                                rung["ticker"], "over", "buy", n_cts, exec_limit, post_only=True, fund=True
                            )
                            filled = float(res["filled"])
                            oid = res.get("order_id")
                            status = "filled" if filled >= n_cts - DUST else "resting"
                            cost = round(filled * res["price"] / 100.0 + res["fees"], 4) if filled > DUST else 0.0
                            self.db.update_order(
                                row_id,
                                status=status,
                                order_id=oid,
                                filled_contracts=filled,
                                avg_fill_cents=res["price"] if filled > DUST else 0.0,
                                fees_usd=res["fees"],
                                cost_usd=cost,
                                note="maker_posted",
                            )
                            cand_info["action"] = f"LIVE_MAKER_{status.upper()}@{exec_limit}c"
                        except KalshiError as m_exc:
                            # If post_only crossed the book in hybrid mode, fall back immediately to Taker!
                            if self.cfg.exec_mode == "hybrid" and "post" in str(m_exc).lower():
                                take_lim = min(best_ask + self.cfg.max_slip_cents, self.cfg.max_ask)
                                n_take = size_contracts(self.cfg.stake_usd, take_lim, maker=False)
                                res = await self.kalshi.fill_order(rung["ticker"], "over", "buy", n_take, take_lim, tries=2, pause=1.0)
                                filled = float(res["filled"])
                                cost = round(filled * res["price"] / 100.0 + res["fees"], 4) if filled > DUST else 0.0
                                self.db.update_order(
                                    row_id,
                                    status="filled" if filled > DUST else "canceled_empty",
                                    order_id=res.get("order_id"),
                                    limit_cents=take_lim,
                                    target_contracts=n_take,
                                    filled_contracts=filled,
                                    avg_fill_cents=res["price"] if filled > DUST else 0.0,
                                    fees_usd=res["fees"],
                                    cost_usd=cost,
                                    note="post_only_crossed_took_ioc",
                                )
                                cand_info["action"] = f"LIVE_TAKER_FALLBACK@{res['price']:.1f}c"
                            else:
                                raise
                    else:
                        res = await self.kalshi.fill_order(rung["ticker"], "over", "buy", n_cts, exec_limit, tries=2, pause=1.0)
                        filled = float(res["filled"])
                        cost = round(filled * res["price"] / 100.0 + res["fees"], 4) if filled > DUST else 0.0
                        self.db.update_order(
                            row_id,
                            status="filled" if filled > DUST else "canceled_empty",
                            order_id=res.get("order_id"),
                            filled_contracts=filled,
                            avg_fill_cents=res["price"] if filled > DUST else 0.0,
                            fees_usd=res["fees"],
                            cost_usd=cost,
                            note="taker_ioc",
                        )
                        cand_info["action"] = f"LIVE_TAKER@{res['price']:.1f}c({filled:.0f}cts)"

                    orders_sent += 1
                    slate_cnt += 1
                    committed = n_cts * exec_limit / 100.0
                    slate_spent += committed
                    per_player[trig["norm_name"]] = p_spent + committed
                    if cash_available is not None:
                        cash_available -= committed
                    log.info(
                        "ORDER %s | %s (%s, %s starts, star_out=%.0fpts) | %s %.1f+ | %s | %d cts @ %dc",
                        cand_info["action"], trig["player_name"], trig["team"], cand_info["starts_10"],
                        trig["star_out_pts"], stat.upper(), rung["strike"] + 0.5, rung["ticker"], n_cts, exec_limit,
                    )
                except LocationError as lex:
                    self.db.update_order(row_id, status="rejected", note="location_expired")
                    log.error("%s", lex)
                    raise
                except KalshiError as kex:
                    self.db.update_order(row_id, status="failed", note=str(kex)[:160])
                    cand_info["action"] = f"ERROR:{str(kex)[:60]}"
                    log.error("Kalshi order failed for %s: %s", rung["ticker"], kex)

        # 4. Settle any finished orders
        settled_n = await self.settle_finished_orders() if self.cfg.live else 0

        # Compute next poll cadence
        upcoming_mins = [
            (int(g["start_ts"]) - now_ts) / 60.0
            for g in espn_games
            if g["state"] == "pre" and not g["completed"]
        ]
        near_tip = any(-5.0 <= m <= 45.0 for m in upcoming_mins)
        has_resting = bool(self.db.resting_orders(today)) if self.cfg.live else False

        return {
            "slate_ymd": today,
            "espn_games": len(espn_games),
            "nba_lineup_games": len(nba_games),
            "confirmed_surprise_starters": len(triggers),
            "candidates": candidates_report,
            "orders_sent": orders_sent,
            "settled_now": settled_n,
            "near_tip": near_tip,
            "has_resting": has_resting,
        }

    async def preflight_live_account(self) -> None:
        if not self.kalshi.can_sign:
            raise KalshiError("KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PEM must be set in .env for --live mode.")
        bal = await self.kalshi.balance()
        exp = await self.kalshi.location_expires()
        exp_str = exp.isoformat(timespec="minutes") if exp else "UNKNOWN"
        log.info(
            "LIVE PREFLIGHT OK | Cash: $%.2f | Portfolio: $%.2f | Location check expires: %s",
            bal["cash"], bal["portfolio_value"], exp_str,
        )
        if exp is not None:
            hrs_left = (exp - datetime.now(timezone.utc)).total_seconds() / 3600.0
            if hrs_left <= 0:
                raise LocationError()
            if hrs_left < 24:
                log.warning("Kalshi API location check expires in %.1f hours — renew on kalshi.com soon!", hrs_left)

    async def run_forever(self) -> None:
        stop_ev = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_ev.set)
            except NotImplementedError:
                pass

        if self.cfg.live:
            await self.preflight_live_account()
            log.info(
                "LIVE SURPRISE STARTER TRADER ARMED | mode=%s | stats=%s | stake=$%.2f | player_cap=$%.2f | slate_cap=$%.2f | ask=%d-%dc | max_sp=%dc",
                self.cfg.exec_mode, ",".join(self.cfg.stats), self.cfg.stake_usd,
                self.cfg.max_per_player_usd, self.cfg.max_per_slate_usd,
                self.cfg.min_ask, self.cfg.max_ask, self.cfg.max_spread,
            )
        else:
            log.info("DRY-RUN MONITOR MODE (pass --live to send real Kalshi orders)")

        try:
            while not stop_ev.is_set():
                try:
                    res = await self.scan_and_trade_once()
                    if res["candidates"] or res["orders_sent"] or res["settled_now"]:
                        log.info(
                            "Tick %s | games=%d | triggers=%d | cands=%d | sent=%d | settled=%d",
                            res["slate_ymd"], res["espn_games"], res["confirmed_surprise_starters"],
                            len(res["candidates"]), res["orders_sent"], res["settled_now"],
                        )
                    wait_s = self.cfg.poll_fast_s if (res["near_tip"] or res["has_resting"]) else self.cfg.poll_idle_s
                except LocationError:
                    log.error("Stopping loop until Kalshi location verification is renewed.")
                    break
                except Exception as exc:
                    log.exception("Scan tick error: %s", exc)
                    wait_s = 30.0

                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
        finally:
            if self.cfg.live:
                await self.cancel_all_resting()


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Live Zero-LLM Pre-Game NBA Surprise Starter Trader")
    p.add_argument("--live", action="store_true", help="Send REAL live Kalshi orders (default is dry-run scan)")
    p.add_argument("--scan-once", action="store_true", help="Run a single pre-flight scan and print candidates")
    p.add_argument("--ignore-window", action="store_true", help="With --scan-once, show confirmed starters outside T-35m..T-1m")
    p.add_argument("--slate", type=str, default=None, help="Override slate YYYYMMDD (default: current ET NBA slate)")
    p.add_argument("--status", action="store_true", help="Print order ledger and realized PnL summary")
    p.add_argument("--settle-only", action="store_true", help="Grade unsettled filled orders against Kalshi and exit")
    p.add_argument("--exec", dest="exec_mode", choices=("hybrid", "taker", "maker"), default="hybrid")
    p.add_argument("--include-reb", action="store_true", help="Also trade KXNBAREB alongside KXNBAPTS + KXNBA3PT")
    p.add_argument("--stake", type=float, default=5.0, help="Max dollars per prop trade (default: $5)")
    p.add_argument("--max-player", type=float, default=10.0, help="Max dollars per player per slate (default: $10)")
    p.add_argument("--max-slate", type=float, default=50.0, help="Max dollars across entire slate (default: $50)")
    p.add_argument("--max-orders", type=int, default=12, help="Max trades per slate (default: 12)")
    p.add_argument("--min-cash", type=float, default=50.0, help="Min Kalshi cash buffer to keep untouched (default: $50)")
    p.add_argument("--min-ask", type=int, default=35)
    p.add_argument("--max-ask", type=int, default=74)
    p.add_argument("--max-spread", type=int, default=4)
    p.add_argument("--db", type=Path, default=DEFAULT_TRADER_DB)
    return p


async def _amain(args: argparse.Namespace) -> None:
    stats = ("pts", "tpm", "reb") if args.include_reb else ("pts", "tpm")
    cfg = PromoConfig(
        db_path=args.db,
        live=bool(args.live and not args.scan_once),
        exec_mode=args.exec_mode,
        stats=stats,
        stake_usd=args.stake,
        max_per_player_usd=args.max_player,
        max_per_slate_usd=args.max_slate,
        max_orders_per_slate=args.max_orders,
        min_cash_buffer_usd=args.min_cash,
        min_ask=args.min_ask,
        max_ask=args.max_ask,
        max_spread=args.max_spread,
    )
    trader = SurpriseStarterTrader(cfg)
    try:
        if args.status:
            s = trader.db.summary(args.slate)
            print(f"\n=== SURPRISE STARTER LEDGER ({args.slate or 'ALL TIME'}) ===")
            print(
                f"Orders: {s['total_rows']} total | {s['filled_orders']} filled | {s['resting_orders']} resting | "
                f"{s['settled_orders']} settled ({s['wins']}W-{s['losses']}L-{s['voids']}V)"
            )
            print(f"Settled Cost: ${s['settled_cost_usd']:.2f} | Realized PnL: ${s['realized_pnl_usd']:+.2f} ({s['roi_pct']:+.2f}% ROI)")
            for o in s["orders"][-25:]:
                res = (o["market_result"] or "OPEN").upper()
                pnl_s = f"${o['realized_pnl_usd']:+.2f}" if o["realized_pnl_usd"] is not None else "—"
                print(
                    f"  {o['slate_ymd']} {o['game_key']:7s} | {o['player_name']:20s} {o['stat_kind'].upper():3s} {o['strike']+0.5:4.0f}+ | "
                    f"{o['status']:14s} {o['filled_contracts']:5.1f}/{o['target_contracts']:2d} @ {o['avg_fill_cents']:4.1f}c | "
                    f"{res:5s} {pnl_s:>7s} | {o['note']}"
                )
            return

        if args.settle_only:
            n = await trader.settle_finished_orders()
            s = trader.db.summary(args.slate)
            print(f"Settled {n} order(s). Total Realized PnL: ${s['realized_pnl_usd']:+.2f} ({s['wins']}W-{s['losses']}L)")
            return

        if args.scan_once:
            res = await trader.scan_and_trade_once(slate_ymd=args.slate, ignore_window=args.ignore_window)
            print(
                f"\n=== SURPRISE STARTER SCAN ({res['slate_ymd']}) ===\n"
                f"ESPN games: {res['espn_games']} | NBA daily lineup games: {res['nba_lineup_games']} | "
                f"Qualifying Surprise Starters: {res['confirmed_surprise_starters']} | Matched Prop Rungs: {len(res['candidates'])}"
            )
            for c in res["candidates"]:
                print(
                    f"  {c['game']:7s} (T-{c['mins_to_tip']:4.1f}m) | {c['player']:20s} ({c['team']}, {c['starts_10']} starts, starOut={c['star_out_pts']:.0f}pts) | "
                    f"{c['stat'].upper():3s} {c['strike']+0.5:4.0f}+ | {c['bid']}/{c['ask']}c (sp={c['spread']}c, sz={c['ask_size']:.0f}, walk={c['walk_avg']}) | "
                    f"ok={c['book_ok']} | {c['planned_mode']} x{c['contracts']} | {c['ticker']}"
                )
            return

        await trader.run_forever()
    finally:
        await trader.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = _build_parser().parse_args()
    asyncio.run(_amain(args))


if __name__ == "__main__":
    main()
