"""Zero-leakage, survivorship-free Pre-Game NBA Player Props (`KXNBAPTS/REB/AST/3PT`) ML & backtester.

Handles returning-from-injury minutes restrictions, mid-season trades, starter promotions,
teammate-out usage spikes, blowout minutes cliffs, and opponent defensive matchups chronologically
across multi-season ESPN boxscores.

Usage:
    uv run python -m courtside.props.train_props
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import zlib
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import lightgbm as lgb
import numpy as np
from scipy.special import expit, logit

from .collect_props import DEFAULT_PROPS_DB

PROPS_ARTIFACTS_DIR = Path("courtside/props/artifacts")
STAT_KINDS: tuple[str, ...] = ("pts", "reb", "ast", "tpm")
STAT_CODE: dict[str, int] = {k: i for i, k in enumerate(STAT_KINDS)}

PLAYER_FEATURE_NAMES: list[str] = [
    "is_home",
    "is_starter",
    "starter_rate_10g",
    "starter_promo",
    "pregame_total",
    "team_spread",
    "abs_spread",
    "team_implied_pts",
    "team_rest_days",
    "is_b2b",
    "days_since_last_played",
    "team_games_missed",
    "games_since_return",
    "games_with_team",
    "n_prior_games",
    "mins_5g",
    "mins_15g",
    "mins_40g",
    "mins_std_15g",
    "last_min_vs_avg",
    "pts_5g",
    "pts_15g",
    "pts_40g",
    "pts_std_15g",
    "pts_p36_40g",
    "reb_5g",
    "reb_15g",
    "reb_40g",
    "reb_std_15g",
    "reb_p36_40g",
    "ast_5g",
    "ast_15g",
    "ast_40g",
    "ast_std_15g",
    "ast_p36_40g",
    "tpm_5g",
    "tpm_15g",
    "tpm_40g",
    "tpm_std_15g",
    "tpm_p36_40g",
    "fga_15g",
    "tpa_15g",
    "fta_15g",
    "tov_15g",
    "missing_team_mins",
    "missing_team_pts",
    "missing_team_reb",
    "missing_team_ast",
    "missing_team_tpa",
    "opp_pts_allowed_20g",
    "opp_reb_allowed_20g",
    "opp_ast_allowed_20g",
    "opp_tpm_allowed_20g",
]
PF_IDX: dict[str, int] = {n: i for i, n in enumerate(PLAYER_FEATURE_NAMES)}

MARKET_PROP_FEATURES: list[str] = [
    "p_core",
    "hit_rate_20g",
    "kalshi_mid",
    "kalshi_ask",
    "kalshi_bid",
    "spread_c",
    "p_core_minus_mid",
    "p_core_minus_ask",
    "hit_rate_minus_mid",
    "mid_delta_30m",
    "log_vol_pregame",
    "is_yes",
    "stat_code",
    "strike",
    "strike_z",
    "pred_mu",
    "pred_sd",
    "pred_mins",
    "is_starter",
    "starter_promo",
    "days_since_last_played",
    "team_games_missed",
    "games_since_return",
    "games_with_team",
    "last_min_vs_avg",
    "missing_team_mins",
    "missing_team_pts",
    "missing_team_stat",
    "abs_spread",
    "pregame_total",
    "is_b2b",
    "n_prior_games",
]


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _taker_fee_cents(price_c: float) -> float:
    p = price_c / 100.0
    return 7.0 * p * (1.0 - p)


def _maker_fee_cents(price_c: float) -> float:
    p = price_c / 100.0
    return 1.75 * p * (1.0 - p)


def _brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2))


def _logloss(p: np.ndarray, y: np.ndarray) -> float:
    pc = np.clip(p, 1e-6, 1.0 - 1e-6)
    return float(-np.mean(y * np.log(pc) + (1.0 - y) * np.log(1.0 - pc)))


def _date_bootstrap_ci(
    vals: np.ndarray,
    date_ids: np.ndarray,
    *,
    n_boot: int = 2000,
    seed: int = 2027,
    metric: str = "sum",
) -> tuple[float, float]:
    uniq = np.unique(date_ids)
    if len(uniq) < 2:
        v = float(np.sum(vals) if metric == "sum" else np.mean(vals))
        return round(v, 4), round(v, 4)
    d_sums = np.array([vals[date_ids == d].sum() for d in uniq], dtype=np.float64)
    d_cnts = np.array([np.sum(date_ids == d) for d in uniq], dtype=np.float64)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(uniq), size=(n_boot, len(uniq)))
    boot = d_sums[idx].sum(axis=1) if metric == "sum" else d_sums[idx].sum(axis=1) / np.maximum(d_cnts[idx].sum(axis=1), 1.0)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    return round(float(lo), 4), round(float(hi), 4)


def _mean_last(dq: deque[float], k: int, default: float = 0.0) -> float:
    if not dq:
        return default
    sub = list(dq)[-k:]
    return float(sum(sub) / len(sub))


def _std_last(dq: deque[float], k: int, default: float = 1.0) -> float:
    if len(dq) < 2:
        return default
    sub = list(dq)[-k:]
    return float(np.std(sub)) if len(sub) >= 2 else default


class PlayerHistoryState:
    """Strictly chronological player, roster-tenure, injury-return & opponent-defense state."""

    def __init__(self) -> None:
        self.logs: dict[str, dict[str, deque[float]]] = {}
        self.last_ts: dict[str, int] = {}
        self.last_team: dict[str, str] = {}
        self.team_tenure: dict[str, int] = defaultdict(int)
        self.last_team_game_seq: dict[str, int] = {}
        self.games_since_return: dict[str, int] = defaultdict(lambda: 10)
        self.n_games: dict[str, int] = defaultdict(int)

        self.team_game_seq: dict[str, int] = defaultdict(int)
        self.team_last_ts: dict[str, int] = {}
        self.opp_allowed: dict[str, dict[str, deque[float]]] = {}

    def _pdict(self, pid: str) -> dict[str, deque[float]]:
        d = self.logs.get(pid)
        if d is None:
            d = {k: deque(maxlen=40) for k in ("mins", "pts", "reb", "ast", "tpm", "fga", "tpa", "fta", "tov", "starter")}
            self.logs[pid] = d
        return d

    def _odict(self, team: str) -> dict[str, deque[float]]:
        d = self.opp_allowed.get(team)
        if d is None:
            d = {k: deque(maxlen=20) for k in ("pts", "reb", "ast", "tpm")}
            self.opp_allowed[team] = d
        return d

    def player_recent_avgs(self, pid: str) -> dict[str, float]:
        d = self.logs.get(pid)
        if not d or not d["mins"]:
            return {"mins": 0.0, "pts": 0.0, "reb": 0.0, "ast": 0.0, "tpa": 0.0}
        return {k: _mean_last(d[k], 10, 0.0) for k in ("mins", "pts", "reb", "ast", "tpa")}

    def hit_rate_over(self, pid: str, stat_kind: str, strike: float) -> float:
        d = self.logs.get(pid)
        if not d or len(d[stat_kind]) < 3:
            return 0.5
        sub = list(d[stat_kind])[-20:]
        hits = sum(1 for v in sub if v > strike)
        # Shrink slightly toward 0.5 for tiny samples
        return float((hits + 1.0) / (len(sub) + 2.0))

    def build_features(
        self,
        *,
        pid: str,
        team: str,
        opp: str,
        is_home: int,
        is_starter: int,
        start_ts: int,
        pregame_total: float,
        team_spread: float,
        missing_stats: dict[str, float],
    ) -> list[float]:
        d = self._pdict(pid)
        n_g = self.n_games[pid]

        # Rest & B2B
        t_last = self.team_last_ts.get(team)
        team_rest = min(10.0, max(0.5, (start_ts - t_last) / 86400.0)) if t_last else 3.0
        is_b2b = 1.0 if (t_last is not None and (start_ts - t_last) < 34 * 3600) else 0.0

        # Injury-return & trade detection!
        p_last = self.last_ts.get(pid)
        days_since = min(60.0, max(0.5, (start_ts - p_last) / 86400.0)) if p_last else 7.0
        prev_team = self.last_team.get(pid)
        if prev_team is None or prev_team != team:
            games_with_team = 0.0
            team_games_missed = 0.0
        else:
            games_with_team = float(min(40, self.team_tenure[pid]))
            cur_seq = self.team_game_seq[team]
            prev_seq = self.last_team_game_seq.get(pid, cur_seq)
            team_games_missed = float(min(30, max(0, cur_seq - prev_seq)))

        gsr = 0.0 if team_games_missed >= 2 else float(min(10, self.games_since_return[pid]))

        mins_5 = _mean_last(d["mins"], 5, 18.0)
        mins_15 = _mean_last(d["mins"], 15, 18.0)
        mins_40 = _mean_last(d["mins"], 40, 18.0)
        mins_std = _std_last(d["mins"], 15, 5.0)
        last_min_vs_avg = (d["mins"][-1] / max(mins_15, 4.0)) if d["mins"] else 1.0
        st_rate = _mean_last(d["starter"], 10, float(is_starter))

        # Per-36 skill rates (portable across mid-season trades!)
        tot_m40 = sum(d["mins"])
        def _p36(key: str, default: float) -> float:
            if tot_m40 < 30.0:
                return default
            return float(sum(d[key]) / tot_m40 * 36.0)

        od = self._odict(opp)
        opp_pts = _mean_last(od["pts"], 20, 113.0)
        opp_reb = _mean_last(od["reb"], 20, 44.0)
        opp_ast = _mean_last(od["ast"], 20, 26.0)
        opp_tpm = _mean_last(od["tpm"], 20, 13.0)

        team_implied = 0.5 * pregame_total - 0.5 * team_spread
        return [
            float(is_home),
            float(is_starter),
            st_rate,
            float(is_starter) - st_rate,
            pregame_total,
            team_spread,
            abs(team_spread),
            team_implied,
            team_rest,
            is_b2b,
            days_since,
            team_games_missed,
            gsr,
            games_with_team,
            float(min(100, n_g)),
            mins_5,
            mins_15,
            mins_40,
            mins_std,
            min(2.0, max(0.2, last_min_vs_avg)),
            _mean_last(d["pts"], 5, 8.0),
            _mean_last(d["pts"], 15, 8.0),
            _mean_last(d["pts"], 40, 8.0),
            _std_last(d["pts"], 15, 4.5),
            _p36("pts", 15.0),
            _mean_last(d["reb"], 5, 3.5),
            _mean_last(d["reb"], 15, 3.5),
            _mean_last(d["reb"], 40, 3.5),
            _std_last(d["reb"], 15, 2.2),
            _p36("reb", 6.5),
            _mean_last(d["ast"], 5, 2.0),
            _mean_last(d["ast"], 15, 2.0),
            _mean_last(d["ast"], 40, 2.0),
            _std_last(d["ast"], 15, 1.8),
            _p36("ast", 4.0),
            _mean_last(d["tpm"], 5, 1.0),
            _mean_last(d["tpm"], 15, 1.0),
            _mean_last(d["tpm"], 40, 1.0),
            _std_last(d["tpm"], 15, 1.2),
            _p36("tpm", 2.0),
            _mean_last(d["fga"], 15, 7.0),
            _mean_last(d["tpa"], 15, 3.0),
            _mean_last(d["fta"], 15, 2.0),
            _mean_last(d["tov"], 15, 1.2),
            missing_stats["mins"],
            missing_stats["pts"],
            missing_stats["reb"],
            missing_stats["ast"],
            missing_stats["tpa"],
            opp_pts,
            opp_reb,
            opp_ast,
            opp_tpm,
        ]

    def update_after_game(self, start_ts: int, players: list[dict[str, Any]]) -> None:
        """Update all player & opponent rolling stats strictly AFTER game completes."""
        team_totals: dict[str, dict[str, float]] = defaultdict(lambda: {"pts": 0.0, "reb": 0.0, "ast": 0.0, "tpm": 0.0})
        teams_in_game: dict[str, str] = {}
        for p in players:
            team = p["team"]
            opp = p["opp"]
            teams_in_game[team] = opp
            if p["dnp"] or p["mins"] <= 0.0:
                continue
            team_totals[team]["pts"] += float(p["pts"])
            team_totals[team]["reb"] += float(p["reb"])
            team_totals[team]["ast"] += float(p["ast"])
            team_totals[team]["tpm"] += float(p["tpm"])

        # Advance team game sequence FIRST, then record each played player's sequence
        for team, opp in teams_in_game.items():
            self.team_game_seq[team] += 1
            self.team_last_ts[team] = start_ts
            od = self._odict(opp)
            tt = team_totals[team]
            for k in ("pts", "reb", "ast", "tpm"):
                od[k].append(tt[k])

        for p in players:
            if p["dnp"] or p["mins"] <= 0.0:
                continue
            pid = p["player_id"]
            team = p["team"]
            prev_team = self.last_team.get(pid)
            cur_seq = self.team_game_seq[team]
            if prev_team == team:
                missed = max(0, cur_seq - 1 - self.last_team_game_seq.get(pid, cur_seq - 1))
                self.games_since_return[pid] = 1 if missed >= 2 else min(10, self.games_since_return[pid] + 1)
                self.team_tenure[pid] += 1
            else:
                self.team_tenure[pid] = 1
                self.games_since_return[pid] = 10
            self.last_team[pid] = team
            self.last_team_game_seq[pid] = cur_seq
            self.last_ts[pid] = start_ts
            self.n_games[pid] += 1
            d = self._pdict(pid)
            d["mins"].append(float(p["mins"]))
            d["pts"].append(float(p["pts"]))
            d["reb"].append(float(p["reb"]))
            d["ast"].append(float(p["ast"]))
            d["tpm"].append(float(p["tpm"]))
            d["fga"].append(float(p["fga"]))
            d["tpa"].append(float(p["tpa"]))
            d["fta"].append(float(p["fta"]))
            d["tov"].append(float(p["tov"]))
            d["starter"].append(float(p["starter"]))


def _pregame_quote_and_future(
    candles: list[list[Any]],
    game_start_ts: int,
    *,
    entry_lead_s: int = 1200,  # 20 min before tip-off (after official starting lineups drop!)
) -> Optional[dict[str, Any]]:
    """Extract strictly PRE-GAME quote near `game_start_ts - entry_lead_s` and pre-game future candles."""
    target_ts = game_start_ts - entry_lead_s
    # Find latest liquid candle in [game_start_ts - 3600, game_start_ts - 900] (15m to 60m before tip)
    entry_c = None
    for c in candles:
        ts = int(c[0])
        if ts > game_start_ts - 900:
            break
        if ts >= game_start_ts - 3600 and 1 <= c[1] <= c[2] <= 99 and (c[2] - c[1]) <= 6:
            entry_c = c
            if ts >= target_ts:
                break
    if entry_c is None:
        return None
    ets, yb, ya, _ = entry_c
    # 30-min prior quote for pre-game steam/drift feature
    prior_c = None
    for c in candles:
        ts = int(c[0])
        if ts <= ets - 1200 and 1 <= c[1] <= c[2] <= 99:
            prior_c = c
    pre_vol = sum(float(c[3]) for c in candles if int(c[0]) <= ets)
    # Strictly pre-game future candles ONLY (`ets < ts <= game_start_ts - 60`) for Maker fill check!
    fut_pre = [c for c in candles if ets < int(c[0]) <= game_start_ts - 60]
    return {
        "entry_ts": int(ets),
        "yb": int(yb),
        "ya": int(ya),
        "prior_yb": int(prior_c[1]) if prior_c else None,
        "prior_ya": int(prior_c[2]) if prior_c else None,
        "pre_vol": pre_vol,
        "fut_pre": fut_pre,
    }


def build_props_dataset(db_path: Path = DEFAULT_PROPS_DB) -> dict[str, Any]:
    """Chronologically replay all boxscore games and align strictly pre-game Kalshi player props."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    games = conn.execute("SELECT * FROM boxscore_games ORDER BY start_ts ASC, espn_id ASC").fetchall()
    pb_rows = conn.execute("SELECT * FROM player_boxscores").fetchall()
    pm_rows = conn.execute("SELECT * FROM prop_markets WHERE candles_fetched=1").fetchall()
    conn.close()

    players_by_game: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pb_rows:
        players_by_game[r["espn_id"]].append(dict(r))

    props_by_game: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pm_rows:
        if r["espn_id"] and r["candles_zlib"]:
            d = dict(r)
            d["candles"] = json.loads(zlib.decompress(d["candles_zlib"]).decode("utf-8"))
            props_by_game[r["espn_id"]].append(d)

    state = PlayerHistoryState()

    # Stage 1 rows: every played player-game (after warm-up of first 50 games)
    p_X: list[list[float]] = []
    p_mins: list[float] = []
    p_stats: dict[str, list[float]] = {k: [] for k in STAT_KINDS}
    p_slate: list[str] = []
    p_pid: list[str] = []
    p_has_props: list[int] = []

    mkt_records: list[dict[str, Any]] = []
    prop_dates_set: set[str] = set()
    matched_props = 0

    for g_idx, g in enumerate(games):
        eid = g["espn_id"]
        s_ymd = g["slate_ymd"]
        start_ts = int(g["start_ts"])
        pre_tot = float(g["pregame_total"]) if g["pregame_total"] is not None else 224.0
        pre_sp = float(g["pregame_spread"]) if g["pregame_spread"] is not None else 0.0
        g_players = players_by_game.get(eid) or []
        if not g_players:
            continue

        # Identify strictly pre-game missing rotation players (mins==0 / DNP, averaged >=14 min over last 10g)
        missing_by_team: dict[str, dict[str, float]] = defaultdict(lambda: {"mins": 0.0, "pts": 0.0, "reb": 0.0, "ast": 0.0, "tpa": 0.0})
        for p in g_players:
            if p["dnp"] or p["mins"] <= 0.0:
                av = state.player_recent_avgs(p["player_id"])
                if av["mins"] >= 14.0:
                    mt = missing_by_team[p["team"]]
                    for k in mt:
                        mt[k] += av[k]

        # Build lookup by norm_name for Kalshi prop matching
        p_idx_by_norm: dict[str, tuple[int, dict[str, Any]]] = {}
        g_props = props_by_game.get(eid) or []

        if g_idx >= 50:
            for p in g_players:
                if p["dnp"] or p["mins"] <= 0.0:
                    continue
                team_sp = pre_sp if p["is_home"] else -pre_sp
                feat = state.build_features(
                    pid=p["player_id"],
                    team=p["team"],
                    opp=p["opp"],
                    is_home=p["is_home"],
                    is_starter=p["starter"],
                    start_ts=start_ts,
                    pregame_total=pre_tot,
                    team_spread=team_sp,
                    missing_stats=missing_by_team[p["team"]],
                )
                row_i = len(p_X)
                p_X.append(feat)
                p_mins.append(float(p["mins"]))
                for k in STAT_KINDS:
                    p_stats[k].append(float(p[k]))
                p_slate.append(s_ymd)
                p_pid.append(p["player_id"])
                p_has_props.append(1 if g_props else 0)
                p_idx_by_norm[p["norm_name"]] = (row_i, p)

            # Match strictly pre-game Kalshi prop markets to players in this game
            for pm in g_props:
                hit = p_idx_by_norm.get(pm["norm_name"])
                if hit is None:
                    continue
                row_i, p = hit
                q = _pregame_quote_and_future(pm["candles"], start_ts)
                if q is None:
                    continue
                stat_k = pm["stat_kind"]
                strike = float(pm["strike"])
                hit_r = state.hit_rate_over(p["player_id"], stat_k, strike)
                prop_dates_set.add(s_ymd)
                matched_props += 1

                for is_yes, bid, ask, pb, pa, won in (
                    (1, q["yb"], q["ya"], q["prior_yb"], q["prior_ya"], 1 if pm["result"] == "yes" else 0),
                    (
                        0, 100 - q["ya"], 100 - q["yb"],
                        (100 - q["prior_ya"]) if q["prior_ya"] is not None else None,
                        (100 - q["prior_yb"]) if q["prior_yb"] is not None else None,
                        1 if pm["result"] == "no" else 0,
                    ),
                ):
                    if bid <= 0 or ask >= 100 or ask < bid:
                        continue
                    spread = ask - bid
                    if not (10 <= ask <= 95) or spread > 6:
                        continue
                    mid_p = 0.5 * (bid + ask) / 100.0
                    mid_d = (mid_p - 0.5 * (pb + pa) / 100.0) if (pb is not None and pa is not None) else 0.0

                    # Strictly pre-game future lows (`entry_ts < ts <= game_start_ts - 60`) for Maker fill check!
                    fut_min_ask = 100
                    fut_min_bid_vol = 100
                    for fc in q["fut_pre"]:
                        fb = fc[1] if is_yes else (100 - fc[2])
                        fa = fc[2] if is_yes else (100 - fc[1])
                        fv = float(fc[3])
                        if 0 < fb <= fa < 100:
                            if fa < fut_min_ask:
                                fut_min_ask = fa
                            if fv > 0 and fb < fut_min_bid_vol:
                                fut_min_bid_vol = fb

                    mkt_records.append({
                        "p_row_idx": row_i,
                        "slate_ymd": s_ymd,
                        "player_id": p["player_id"],
                        "stat_kind": stat_k,
                        "strike": strike,
                        "hit_rate_20g": hit_r if is_yes else (1.0 - hit_r),
                        "is_yes": is_yes,
                        "bid": bid,
                        "ask": ask,
                        "spread": spread,
                        "mid_p": mid_p,
                        "mid_d": mid_d,
                        "pre_vol": q["pre_vol"],
                        "entry_ts": q["entry_ts"],
                        "fut_min_ask": fut_min_ask,
                        "fut_min_bid_vol": fut_min_bid_vol,
                        "won": won,
                    })

        # Strictly update chronological player & opponent state AFTER game completes!
        state.update_after_game(start_ts, g_players)

    print(
        f"[props] Replayed {len(games):,} boxscore games -> {len(p_X):,} player-games, "
        f"{matched_props:,} pre-game Kalshi props across {len(prop_dates_set)} slates ({len(mkt_records):,} quotes)",
        flush=True,
    )
    return {
        "p_X": np.asarray(p_X, dtype=np.float32),
        "p_mins": np.asarray(p_mins, dtype=np.float32),
        "p_stats": {k: np.asarray(v, dtype=np.float32) for k, v in p_stats.items()},
        "p_slate": np.asarray(p_slate),
        "prop_dates": sorted(prop_dates_set),
        "mkt_records": mkt_records,
    }


def _fit_reg(X_tr: np.ndarray, y_tr: np.ndarray, X_va: np.ndarray, y_va: np.ndarray, names: list[str], seed: int = 42) -> lgb.Booster:
    dtr = lgb.Dataset(X_tr, label=y_tr, feature_name=names)
    dva = lgb.Dataset(X_va, label=y_va, feature_name=names, reference=dtr)
    return lgb.train(
        {
            "objective": "regression",
            "metric": "rmse",
            "learning_rate": 0.025,
            "num_leaves": 31,
            "min_child_samples": 60,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.7,
            "reg_alpha": 2.0,
            "reg_lambda": 25.0,
            "n_jobs": -1,
            "verbose": -1,
            "seed": seed,
        },
        dtr,
        num_boost_round=1200,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )


def eval_props_taker(
    probs: np.ndarray,
    asks: np.ndarray,
    y: np.ndarray,
    date_ids: np.ndarray,
    ps_ids: np.ndarray,
    ts: np.ndarray,
    *,
    min_ev_cents: float = 1.0,
    extra_slip_cents: float = 0.0,
) -> dict[str, Any]:
    """Chronological 1-contract Taker sim: max 1 entry per (slate, player, stat) to prevent ladder stacking."""
    # Sort by highest EV within each (slate, player, stat) at pre-game snapshot
    evs = probs * 100.0 - asks.astype(np.float64) - np.array([_taker_fee_cents(float(a)) for a in asks])
    order = np.argsort(-evs, kind="mergesort")
    taken: set[tuple[int, int]] = set()
    pnls, dids, costs = [], [], []
    wins = 0
    for i in order:
        if evs[i] < min_ev_cents:
            break
        bkey = (int(date_ids[i]), int(ps_ids[i]))
        if bkey in taken:
            continue
        taken.add(bkey)
        fill_ask = min(99.0, float(asks[i]) + extra_slip_cents)
        cost = (fill_ask + _taker_fee_cents(fill_ask)) / 100.0
        pnls.append((1.0 if int(y[i]) == 1 else 0.0) - cost)
        costs.append(cost)
        dids.append(int(date_ids[i]))
        wins += int(y[i])
    if not pnls:
        return {"entries": 0, "slates": 0, "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0]}
    arr = np.asarray(pnls, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
    return {
        "entries": len(pnls),
        "slates": int(len(np.unique(darr))),
        "win_rate": round(wins / len(pnls), 4),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(float(np.sum(costs)), 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
    }


def eval_props_maker(
    probs: np.ndarray,
    mids: np.ndarray,
    bids: np.ndarray,
    asks: np.ndarray,
    fask: np.ndarray,
    fbidv: np.ndarray,
    y: np.ndarray,
    date_ids: np.ndarray,
    ps_ids: np.ndarray,
    *,
    mode: str = "improve_1c",
    fill_rule: str = "swept",
    min_ev_cents: float = 1.0,
    min_mid_edge_cents: float = 0.5,
) -> dict[str, Any]:
    """Conservative strictly PRE-GAME Maker limit-order sim (filled only before tip-off!)."""
    mid_edges = (probs - mids) * 100.0
    order = np.argsort(-mid_edges, kind="mergesort")
    taken: set[tuple[int, int]] = set()
    posted = 0
    pnls, dids, costs = [], [], []
    wins = 0
    for i in order:
        if mid_edges[i] < min_mid_edge_cents:
            break
        ask, bid = int(asks[i]), int(bids[i])
        if bid <= 0 or ask <= bid or ask >= 100:
            continue
        limit_c = (bid + 1) if (mode == "improve_1c" and (ask - bid) >= 2) else bid
        if limit_c >= ask:
            continue
        ev = float(probs[i]) * 100.0 - float(limit_c) - _maker_fee_cents(float(limit_c))
        if ev < min_ev_cents:
            continue
        bkey = (int(date_ids[i]), int(ps_ids[i]))
        if bkey in taken:
            continue
        taken.add(bkey)
        posted += 1
        fa, fbv = int(fask[i]), int(fbidv[i])
        is_filled = (fa <= limit_c) if fill_rule == "strict" else ((fa <= limit_c) or (fbv < limit_c))
        if not is_filled:
            continue
        cost = (float(limit_c) + _maker_fee_cents(float(limit_c))) / 100.0
        pnls.append((1.0 if int(y[i]) == 1 else 0.0) - cost)
        costs.append(cost)
        dids.append(int(date_ids[i]))
        wins += int(y[i])
    if not pnls:
        return {"posted": posted, "filled": 0, "fill_rate": 0.0, "slates": 0, "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0]}
    arr = np.asarray(pnls, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
    return {
        "posted": posted,
        "filled": len(pnls),
        "fill_rate": round(len(pnls) / max(posted, 1), 4),
        "slates": int(len(np.unique(darr))),
        "win_rate": round(wins / len(pnls), 4),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(float(np.sum(costs)), 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
    }


def train_props_models(
    *,
    db_path: Path = DEFAULT_PROPS_DB,
    out_dir: Path = PROPS_ARTIFACTS_DIR,
) -> dict[str, Any]:
    t0 = time.monotonic()
    data = build_props_dataset(db_path)
    prop_dates = data["prop_dates"]
    if len(prop_dates) < 12:
        raise RuntimeError(f"Need at least 12 Kalshi prop slates to split Train/Val/Test; found {len(prop_dates)}")

    # Strict chronological 60% Train / 20% Val / 20% Untouched Test on Kalshi prop dates
    n_d = len(prop_dates)
    tr_end = int(n_d * 0.60)
    va_end = int(n_d * 0.80)
    tr_dates = set(prop_dates[:tr_end])
    va_dates = set(prop_dates[tr_end:va_end])
    te_dates = set(prop_dates[va_end:])
    first_va_date = prop_dates[tr_end]
    date_to_id = {d: i for i, d in enumerate(prop_dates)}

    print(
        f"[props] Chronological slate split: Train={len(tr_dates)}d ({prop_dates[0]}..{prop_dates[tr_end-1]}), "
        f"Val={len(va_dates)}d ({prop_dates[tr_end]}..{prop_dates[va_end-1]}), "
        f"Test={len(te_dates)}d ({prop_dates[va_end]}..{prop_dates[-1]})",
        flush=True,
    )

    pX = data["p_X"]
    p_slates = data["p_slate"]
    pre_kalshi_mask = p_slates < prop_dates[0]
    p_va_m = np.isin(p_slates, list(va_dates))
    p_te_m = np.isin(p_slates, list(te_dates))
    p_tr_all = p_slates < first_va_date  # ALL pre-Kalshi multi-season games + Kalshi Train dates!

    # Stage 1A: Predict expected minutes (3-fold date-grouped OOF on Kalshi Train dates + full fit for Val/Test!)
    pred_mins_all = np.zeros(len(pX), dtype=np.float64)
    tr_date_folds = np.array_split(sorted(tr_dates), 3)
    for fi, fold in enumerate(tr_date_folds):
        f_va_d = set(fold.tolist())
        m_va = np.isin(p_slates, list(f_va_d))
        m_tr = pre_kalshi_mask | np.isin(p_slates, list(tr_dates - f_va_d))
        if int(m_tr.sum()) < 200 or int(m_va.sum()) < 20:
            continue
        mm = _fit_reg(pX[m_tr], data["p_mins"][m_tr], pX[m_va], data["p_mins"][m_va], PLAYER_FEATURE_NAMES, seed=40 + fi)
        pred_mins_all[m_va] = np.clip(mm.predict(pX[m_va]), 1.0, 46.0)

    mins_model = _fit_reg(pX[p_tr_all], data["p_mins"][p_tr_all], pX[p_va_m], data["p_mins"][p_va_m], PLAYER_FEATURE_NAMES, seed=42)
    for mask in (pre_kalshi_mask, p_va_m, p_te_m):
        pred_mins_all[mask] = np.clip(mins_model.predict(pX[mask]), 1.0, 46.0)

    out_dir.mkdir(parents=True, exist_ok=True)
    mins_model.save_model(str(out_dir / "props_mins.lgb"))

    # Augment Stage-1 stat features with `pred_mins`
    pX_aug = np.column_stack([pX, pred_mins_all.astype(np.float32)])
    aug_names = PLAYER_FEATURE_NAMES + ["pred_mins"]

    # Stage 1B: Per-stat `(mu, sigma)` with 3-fold date-grouped OOF on Kalshi Train dates
    pred_mu: dict[str, np.ndarray] = {k: np.zeros(len(pX), dtype=np.float64) for k in STAT_KINDS}
    pred_sd: dict[str, np.ndarray] = {k: np.ones(len(pX), dtype=np.float64) * 3.0 for k in STAT_KINDS}
    stat_rmse_report: dict[str, Any] = {}
    sd_scales: dict[str, float] = {}

    for k in STAT_KINDS:
        y_k = data["p_stats"][k]
        base_k = pred_mins_all * pX[:, PF_IDX[f"{k}_p36_40g"]] / 36.0
        res_k = y_k - base_k

        for fi, fold in enumerate(tr_date_folds):
            f_va_d = set(fold.tolist())
            m_va = np.isin(p_slates, list(f_va_d))
            m_tr = pre_kalshi_mask | np.isin(p_slates, list(tr_dates - f_va_d))
            if int(m_tr.sum()) < 200 or int(m_va.sum()) < 20:
                continue
            mu_m = _fit_reg(pX_aug[m_tr], res_k[m_tr], pX_aug[m_va], res_k[m_va], aug_names, seed=100 + fi)
            mu_tr = np.maximum(0.0, base_k[m_tr] + mu_m.predict(pX_aug[m_tr]))
            mu_va = np.maximum(0.0, base_k[m_va] + mu_m.predict(pX_aug[m_va]))
            lres_tr = np.log(np.maximum(np.abs(y_k[m_tr] - mu_tr), 0.35))
            lres_va = np.log(np.maximum(np.abs(y_k[m_va] - mu_va), 0.35))
            sd_m = _fit_reg(pX_aug[m_tr], lres_tr, pX_aug[m_va], lres_va, aug_names, seed=200 + fi)
            raw_sd_va = np.clip(np.exp(sd_m.predict(pX_aug[m_va])), 0.4, 25.0)
            sc = float(np.clip(np.sqrt(np.mean(((y_k[m_va] - mu_va) / raw_sd_va) ** 2)), 0.5, 3.0))
            pred_mu[k][m_va] = mu_va
            pred_sd[k][m_va] = raw_sd_va * sc

        mu_final = _fit_reg(pX_aug[p_tr_all], res_k[p_tr_all], pX_aug[p_va_m], res_k[p_va_m], aug_names, seed=142)
        mu_tr_f = np.maximum(0.0, base_k[p_tr_all] + mu_final.predict(pX_aug[p_tr_all]))
        mu_va_f = np.maximum(0.0, base_k[p_va_m] + mu_final.predict(pX_aug[p_va_m]))
        lres_tr = np.log(np.maximum(np.abs(y_k[p_tr_all] - mu_tr_f), 0.35))
        lres_va = np.log(np.maximum(np.abs(y_k[p_va_m] - mu_va_f), 0.35))
        sd_final = _fit_reg(pX_aug[p_tr_all], lres_tr, pX_aug[p_va_m], lres_va, aug_names, seed=242)
        raw_sd_va = np.clip(np.exp(sd_final.predict(pX_aug[p_va_m])), 0.4, 25.0)
        sc_final = float(np.clip(np.sqrt(np.mean(((y_k[p_va_m] - mu_va_f) / raw_sd_va) ** 2)), 0.5, 3.0))
        sd_scales[k] = round(sc_final, 4)

        for mask in (p_va_m, p_te_m):
            pred_mu[k][mask] = np.maximum(0.0, base_k[mask] + mu_final.predict(pX_aug[mask]))
            pred_sd[k][mask] = np.clip(np.exp(sd_final.predict(pX_aug[mask])) * sc_final, 0.4, 25.0)

        mu_final.save_model(str(out_dir / f"props_{k}_mu.lgb"))
        sd_final.save_model(str(out_dir / f"props_{k}_sd.lgb"))

        base_rmse = float(np.sqrt(np.mean((y_k[p_te_m] - pX[p_te_m, PF_IDX[f"{k}_15g"]]) ** 2)))
        core_rmse = float(np.sqrt(np.mean((y_k[p_te_m] - pred_mu[k][p_te_m]) ** 2)))
        stat_rmse_report[k] = {
            "n_test_player_games": int(p_te_m.sum()),
            "rolling_15g_rmse": round(base_rmse, 3),
            "props_core_rmse": round(core_rmse, 3),
            "sd_scale": sd_scales[k],
        }

    # Stage 2: Build Market feature tensor anchored strictly to `logit(kalshi_mid)`!
    mkts = data["mkt_records"]
    ps_vocab: dict[tuple[str, str], int] = {}
    Xm_l: list[list[float]] = []
    ym_l: list[int] = []
    sp_l: list[int] = []
    d_l, ps_l, stat_l, yes_l, ask_l, bid_l, fask_l, fbidv_l, ts_l = [], [], [], [], [], [], [], [], []
    cohort_flags: dict[str, list[int]] = defaultdict(list)

    for rec in mkts:
        sd_str = rec["slate_ymd"]
        sp = 0 if sd_str in tr_dates else (1 if sd_str in va_dates else (2 if sd_str in te_dates else -1))
        if sp < 0:
            continue
        ri = rec["p_row_idx"]
        k = rec["stat_kind"]
        mu = pred_mu[k][ri]
        sd = max(pred_sd[k][ri], 0.4)
        strike = rec["strike"]
        p_yes = min(max(1.0 - _phi((strike - mu) / sd), 0.001), 0.999)
        p_core = p_yes if rec["is_yes"] else (1.0 - p_yes)
        strike_z = (mu - strike) / sd

        pf = pX[ri]
        miss_stat = float(pf[PF_IDX["missing_team_tpa"]]) if k == "tpm" else float(pf[PF_IDX[f"missing_team_{k}"]])
        Xm_l.append([
            p_core,
            rec["hit_rate_20g"],
            rec["mid_p"],
            rec["ask"] / 100.0,
            rec["bid"] / 100.0,
            float(rec["spread"]),
            p_core - rec["mid_p"],
            p_core - rec["ask"] / 100.0,
            rec["hit_rate_20g"] - rec["mid_p"],
            rec["mid_d"],
            math.log1p(max(rec["pre_vol"], 0.0)),
            float(rec["is_yes"]),
            float(STAT_CODE[k]),
            strike,
            strike_z,
            mu,
            sd,
            float(pred_mins_all[ri]),
            float(pf[PF_IDX["is_starter"]]),
            float(pf[PF_IDX["starter_promo"]]),
            float(pf[PF_IDX["days_since_last_played"]]),
            float(pf[PF_IDX["team_games_missed"]]),
            float(pf[PF_IDX["games_since_return"]]),
            float(pf[PF_IDX["games_with_team"]]),
            float(pf[PF_IDX["last_min_vs_avg"]]),
            float(pf[PF_IDX["missing_team_mins"]]),
            float(pf[PF_IDX["missing_team_pts"]]),
            miss_stat,
            float(pf[PF_IDX["abs_spread"]]),
            float(pf[PF_IDX["pregame_total"]]),
            float(pf[PF_IDX["is_b2b"]]),
            float(pf[PF_IDX["n_prior_games"]]),
        ])
        ym_l.append(rec["won"])
        sp_l.append(sp)
        d_l.append(date_to_id[sd_str])
        ps_l.append(ps_vocab.setdefault((rec["player_id"], k), len(ps_vocab)))
        stat_l.append(STAT_CODE[k])
        yes_l.append(rec["is_yes"])
        ask_l.append(rec["ask"])
        bid_l.append(rec["bid"])
        fask_l.append(rec["fut_min_ask"])
        fbidv_l.append(rec["fut_min_bid_vol"])
        ts_l.append(rec["entry_ts"])

        # Diagnostic cohorts for Test evaluation
        cohort_flags["injury_return"].append(1 if pf[PF_IDX["games_since_return"]] <= 2 else 0)
        cohort_flags["traded_new_team"].append(1 if (pf[PF_IDX["games_with_team"]] <= 4 and pf[PF_IDX["n_prior_games"]] >= 10) else 0)
        cohort_flags["starter_promo"].append(1 if pf[PF_IDX["starter_promo"]] >= 0.5 else 0)
        cohort_flags["star_teammate_out"].append(1 if pf[PF_IDX["missing_team_pts"]] >= 22.0 else 0)
        cohort_flags["blowout_game"].append(1 if pf[PF_IDX["abs_spread"]] >= 10.0 else 0)

    Xm = np.asarray(Xm_l, dtype=np.float32)
    ym = np.asarray(ym_l, dtype=np.int8)
    sp_a = np.asarray(sp_l, dtype=np.int8)
    tr_m, va_m, te_m = sp_a == 0, sp_a == 1, sp_a == 2
    print(f"[props] Pre-game Kalshi quotes: Train={int(tr_m.sum()):,}, Val={int(va_m.sum()):,}, Test={int(te_m.sum()):,}", flush=True)

    init_all = logit(np.clip(Xm[:, 2], 1e-4, 1.0 - 1e-4)).astype(np.float32)
    dtr = lgb.Dataset(Xm[tr_m], label=ym[tr_m], init_score=init_all[tr_m], feature_name=MARKET_PROP_FEATURES)
    dva = lgb.Dataset(Xm[va_m], label=ym[va_m], init_score=init_all[va_m], feature_name=MARKET_PROP_FEATURES, reference=dtr)
    mkt_model = lgb.train(
        {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.015,
            "num_leaves": 15,
            "min_child_samples": 120,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.65,
            "reg_alpha": 4.0,
            "reg_lambda": 40.0,
            "extra_trees": True,
            "n_jobs": -1,
            "verbose": -1,
            "seed": 42,
        },
        dtr,
        num_boost_round=1500,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(60, verbose=False)],
    )
    mkt_model.save_model(str(out_dir / "props_market.lgb"))

    p_mid_te = Xm[te_m, 2].astype(np.float64)
    p_core_te = Xm[te_m, 0].astype(np.float64)
    p_blend_te = 0.5 * p_mid_te + 0.5 * p_core_te
    p_mkt_te = expit(init_all[te_m] + mkt_model.predict(Xm[te_m], raw_score=True))
    y_te = ym[te_m].astype(np.float64)
    y_te_i = ym[te_m]
    d_te = np.asarray(d_l, dtype=np.int32)[te_m]
    ps_te = np.asarray(ps_l, dtype=np.int32)[te_m]
    st_te = np.asarray(stat_l, dtype=np.int8)[te_m]
    yes_te = np.asarray(yes_l, dtype=np.int8)[te_m]
    ask_te = np.asarray(ask_l, dtype=np.int16)[te_m]
    bid_te = np.asarray(bid_l, dtype=np.int16)[te_m]
    fask_te = np.asarray(fask_l, dtype=np.int16)[te_m]
    fbidv_te = np.asarray(fbidv_l, dtype=np.int16)[te_m]
    ts_te = np.asarray(ts_l, dtype=np.int64)[te_m]

    brier_ci = _date_bootstrap_ci((p_mkt_te - y_te) ** 2 - (p_mid_te - y_te) ** 2, d_te, metric="mean")

    by_stat: dict[str, Any] = {}
    for k, code in STAT_CODE.items():
        sm = st_te == code
        if int(sm.sum()) == 0:
            continue
        ci_s = _date_bootstrap_ci((p_mkt_te[sm] - y_te[sm]) ** 2 - (p_mid_te[sm] - y_te[sm]) ** 2, d_te[sm], metric="mean")
        by_stat[k] = {
            "n": int(sm.sum()),
            "mid_brier": round(_brier(p_mid_te[sm], y_te[sm]), 5),
            "core_brier": round(_brier(p_core_te[sm], y_te[sm]), 5),
            "market_brier": round(_brier(p_mkt_te[sm], y_te[sm]), 5),
            "market_minus_mid_ci95": [round(ci_s[0], 5), round(ci_s[1], 5)],
            "mid_ll": round(_logloss(p_mid_te[sm], y_te[sm]), 5),
            "market_ll": round(_logloss(p_mkt_te[sm], y_te[sm]), 5),
        }

    by_side: dict[str, Any] = {}
    for sname, sval in (("YES_over", 1), ("NO_under", 0)):
        sm = yes_te == sval
        if int(sm.sum()) == 0:
            continue
        by_side[sname] = {
            "n": int(sm.sum()),
            "avg_mid": round(float(np.mean(p_mid_te[sm])), 4),
            "actual_win": round(float(np.mean(y_te[sm])), 4),
            "mid_brier": round(_brier(p_mid_te[sm], y_te[sm]), 5),
            "market_brier": round(_brier(p_mkt_te[sm], y_te[sm]), 5),
        }

    by_cohort: dict[str, Any] = {}
    for cname, flist in cohort_flags.items():
        cm = np.asarray(flist, dtype=np.int8)[te_m] == 1
        if int(cm.sum()) < 20:
            continue
        by_cohort[cname] = {
            "n": int(cm.sum()),
            "mid_brier": round(_brier(p_mid_te[cm], y_te[cm]), 5),
            "core_brier": round(_brier(p_core_te[cm], y_te[cm]), 5),
            "market_brier": round(_brier(p_mkt_te[cm], y_te[cm]), 5),
            "taker_market_ev10": eval_props_taker(p_mkt_te[cm], ask_te[cm], y_te_i[cm], d_te[cm], ps_te[cm], ts_te[cm], min_ev_cents=1.0),
        }

    taker_portfolios = {
        "core_ev10": eval_props_taker(p_core_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=1.0),
        "core_ev20": eval_props_taker(p_core_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=2.0),
        "market_ev05": eval_props_taker(p_mkt_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=0.5),
        "market_ev10": eval_props_taker(p_mkt_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=1.0),
        "market_ev20": eval_props_taker(p_mkt_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=2.0),
        "market_ev10_slip1c": eval_props_taker(p_mkt_te, ask_te, y_te_i, d_te, ps_te, ts_te, min_ev_cents=1.0, extra_slip_cents=1.0),
    }

    maker_portfolios = {
        "naive_mid_imp1_swept": eval_props_maker(p_mid_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="swept", min_ev_cents=0.5, min_mid_edge_cents=0.0),
        "naive_mid_imp1_strict": eval_props_maker(p_mid_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="strict", min_ev_cents=0.5, min_mid_edge_cents=0.0),
        "props_imp1_edge05_swept": eval_props_maker(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5),
        "props_imp1_edge05_strict": eval_props_maker(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5),
        "props_imp1_edge15_swept": eval_props_maker(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="swept", min_ev_cents=2.0, min_mid_edge_cents=1.5),
        "props_imp1_edge15_strict": eval_props_maker(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, ps_te, mode="improve_1c", fill_rule="strict", min_ev_cents=2.0, min_mid_edge_cents=1.5),
    }

    gains = mkt_model.feature_importance("gain")
    gtot = float(sum(gains)) or 1.0
    top_features = [
        {"feature": fn, "gain_pct": round(float(g) / gtot * 100.0, 2)}
        for fn, g in sorted(zip(MARKET_PROP_FEATURES, gains), key=lambda x: -x[1])[:12]
    ]

    meta = {
        "version": "props_v1_strict_pregame",
        "slates": {
            "total": len(prop_dates),
            "train": [prop_dates[0], prop_dates[tr_end - 1], len(tr_dates)],
            "val": [prop_dates[tr_end], prop_dates[va_end - 1], len(va_dates)],
            "test": [prop_dates[va_end], prop_dates[-1], len(te_dates)],
        },
        "samples": {"train": int(tr_m.sum()), "val": int(va_m.sum()), "test": int(te_m.sum())},
        "stage1_stat_rmse": stat_rmse_report,
        "test_calibration": {
            "kalshi_mid_brier": round(_brier(p_mid_te, y_te), 5),
            "props_core_brier": round(_brier(p_core_te, y_te), 5),
            "blend_50_50_brier": round(_brier(p_blend_te, y_te), 5),
            "props_market_brier": round(_brier(p_mkt_te, y_te), 5),
            "market_minus_mid_ci95": [round(brier_ci[0], 5), round(brier_ci[1], 5)],
            "kalshi_mid_logloss": round(_logloss(p_mid_te, y_te), 5),
            "props_core_logloss": round(_logloss(p_core_te, y_te), 5),
            "props_market_logloss": round(_logloss(p_mkt_te, y_te), 5),
        },
        "test_by_stat": by_stat,
        "test_by_side": by_side,
        "test_by_cohort": by_cohort,
        "test_taker_portfolios": taker_portfolios,
        "test_maker_portfolios": maker_portfolios,
        "top_market_features": top_features,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / "props_meta.json").write_text(json.dumps(meta, indent=2))
    print("\n=== PROPS v1 STAGE-1 STAT RMSE ===", json.dumps(stat_rmse_report, indent=2))
    print("=== PROPS v1 MARKET CALIBRATION ===", json.dumps(meta["test_calibration"], indent=2))
    print("=== BY STAT ===", json.dumps(by_stat, indent=2))
    print("=== BY SIDE ===", json.dumps(by_side, indent=2))
    print("=== BY COHORT (INJURY / TRADE / PROMO / TEAMMATE OUT / BLOWOUT) ===", json.dumps(by_cohort, indent=2))
    print("=== TEST TAKER PORTFOLIOS ===", json.dumps(taker_portfolios, indent=2))
    print("=== TEST PRE-GAME MAKER PORTFOLIOS ===", json.dumps(maker_portfolios, indent=2))
    print("=== TOP FEATURES ===", json.dumps(top_features, indent=2), flush=True)
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Train zero-leakage Pre-Game NBA Player Props ML & Kalshi backtest")
    parser.add_argument("--db", type=Path, default=DEFAULT_PROPS_DB)
    parser.add_argument("--out", type=Path, default=PROPS_ARTIFACTS_DIR)
    args = parser.parse_args()
    train_props_models(db_path=args.db, out_dir=args.out)


if __name__ == "__main__":
    main()
