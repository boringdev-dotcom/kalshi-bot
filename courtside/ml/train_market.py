"""Phase 4: Train `Apollo Market` (market-calibrated residual over Kalshi mid) & Real-Bid `Watch v4`.

Joins official historical Kalshi 1-minute two-sided quotes (`data/ml/kalshi_nba.sqlite`) with exact
wallclock-aligned ESPN play-by-play (`espn_wallclocks` + `espn_games.sqlite`), enforcing a realistic
feed delay (`--feed-delay-s 10`, zero lookahead) and strictly chronological game-grouped Train/Val/Test splits.

Key design choices directly informed by our Dec 30-31 audits:
  1. `Apollo Market` (`market_cal.lgb`) is anchored to `logit(kalshi_mid)` so LightGBM learns ONLY
     genuine residual edge above Kalshi's live price and automatically suppresses stale-feed / >=3c traps.
  2. Evaluates strictly out-of-sample on untouched Test games vs. Kalshi Midpoint, Raw Apollo v4 Core,
     and 50/50 Blend on Brier, LogLoss, and executable post-fee portfolio P&L (with +1c slippage stress
     and game-clustered 95% bootstrap confidence intervals).
  3. Trains `watch_real.lgb` on REAL 1-minute Kalshi bid paths through settlement (no synthetic bids,
     no exit censoring, universal 35c floor), evaluated head-to-head against Holding on identical Test bets.

Usage:
    uv run python -m courtside.ml.train_market
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import zlib
from pathlib import Path
from typing import Any, Optional

import lightgbm as lgb
import numpy as np
from scipy.special import expit, logit

from ..domain import QUARTER_SECONDS
from ..feeds.live import ABBR_FIX
from .collect import DEFAULT_DB as ESPN_DB
from .collect_kalshi import DEFAULT_KALSHI_DB
from .features import (
    FEATURE_INDEX,
    PlayerPriorState,
    RunningGameState,
    TeamPriorState,
    replay_game_samples,
    slate_ymd,
)
from .predictor import ARTIFACTS_DIR, NBAPredictor

MARKET_FEATURE_NAMES: list[str] = [
    "apollo_p",
    "kalshi_mid",
    "kalshi_ask",
    "kalshi_bid",
    "spread_c",
    "apollo_minus_mid",
    "apollo_minus_ask",
    "ask_delta_1m",
    "ask_delta_3m",
    "mid_delta_1m",
    "log_vol_1m",
    "log_cum_vol",
    "play_age_s",
    "secs_left_seg",
    "seg_frac_left",
    "period",
    "is_total",
    "is_quarter",
    "is_under",
    "abs_margin",
    "margin_z",
    "burst_prob",
    "p_ot",
    "in_bonus_count",
    "pace_accel_3m",
    "drought_secs",
    "lineup_net_diff",
    "home_lineup_vs_starters",
    "away_lineup_vs_starters",
]

REAL_WATCH_FEATURE_NAMES: list[str] = [
    "p_mkt_now",
    "apollo_p_now",
    "kalshi_bid_p",
    "kalshi_mid_p",
    "spread_c",
    "bid_minus_entry",
    "bid_delta_1m",
    "bid_delta_3m",
    "bid_min_so_far",
    "bid_rebound_from_min",
    "apollo_minus_mid",
    "p_mkt_minus_bid",
    "play_age_s",
    "secs_left_seg",
    "seg_frac_left",
    "log_secs_left",
    "period",
    "is_total",
    "is_quarter",
    "is_under",
    "abs_margin",
    "margin_z",
    "burst_prob",
    "p_ot",
    "in_bonus_count",
    "pace_accel_3m",
    "drought_secs",
    "lineup_net_diff",
    "home_lineup_vs_starters",
    "away_lineup_vs_starters",
]

MIN_EXIT_BID_CENTS = 35


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _fee_cents(price_c: float) -> float:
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


def _game_bootstrap_ci(
    vals: np.ndarray,
    game_ids: np.ndarray,
    *,
    n_boot: int = 2000,
    seed: int = 1231,
    metric: str = "sum",
) -> tuple[float, float]:
    """Paired game-clustered 95% bootstrap interval."""
    uniq = np.unique(game_ids)
    if len(uniq) < 2:
        v = float(np.sum(vals) if metric == "sum" else np.mean(vals))
        return v, v
    # Pre-aggregate per game for instant vectorized bootstrapping
    g_sums = np.array([vals[game_ids == g].sum() for g in uniq], dtype=np.float64)
    g_cnts = np.array([np.sum(game_ids == g) for g in uniq], dtype=np.float64)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(uniq), size=(n_boot, len(uniq)))
    if metric == "sum":
        boot = g_sums[idx].sum(axis=1)
    else:
        boot = g_sums[idx].sum(axis=1) / np.maximum(g_cnts[idx].sum(axis=1), 1.0)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    return round(float(lo), 4), round(float(hi), 4)


def _apollo_core_prob(
    predictor: NBAPredictor,
    feat: np.ndarray,
    seq: np.ndarray,
    *,
    segment: str,
    kind: str,
    side: str,
    team: Optional[str],
    strike: float,
    home: str,
    cur_tot: float,
    cur_m: float,
    q_pts: float,
    q_m: float,
    q_period: int,
    cached_heads: dict[str, float],
) -> float:
    """Compute calibrated Apollo v4 Core win probability for one market/side from cached game-minute heads."""
    if kind == "total":
        if segment == "game":
            if cur_tot > strike:
                p_u_raw = 0.0
            else:
                mu = cached_heads["reg_mu"]
                sd = cached_heads["reg_sd"]
                pot = cached_heads["p_ot"]
                ot_m = cached_heads["ot_mean"]
                ot_s = cached_heads["ot_sd"]
                p_reg = _phi((strike - (cur_tot + mu)) / sd)
                p_ot_b = _phi((strike - (cur_tot + mu + ot_m)) / math.sqrt(sd * sd + ot_s * ot_s))
                p_u_raw = (1.0 - pot) * p_reg + pot * p_ot_b
            p_u = predictor.calibrate_prob("game_total", p_u_raw)
        else:
            if q_pts > strike:
                p_u_raw = 0.0
            else:
                p_u_raw = _phi((strike - (q_pts + cached_heads["qt_rem"])) / cached_heads["qt_sd"])
            p_u = predictor.calibrate_prob("q_total", p_u_raw)
        return p_u if side == "under" else (1.0 - p_u)

    # Spread: YES = named team wins segment by > strike; NO = named team does NOT win by > strike
    if segment == "game":
        m_mean = cur_m + cached_heads["gm_rem"]
        m_sd = cached_heads["gm_sd"]
        fam = "game_spread"
    else:
        m_mean = q_m + cached_heads["qm_rem"]
        m_sd = cached_heads["qm_sd"]
        fam = "q_spread"
    signed_mean = m_mean if team == home else -m_mean
    p_no_raw = _phi((strike - signed_mean) / m_sd)
    p_no = predictor.calibrate_prob(fam, p_no_raw)
    return p_no if side == "under" else (1.0 - p_no)


def _predict_heads_from_state(predictor: NBAPredictor, feat: np.ndarray, seq: np.ndarray, pre_tot: float, pre_sp: float) -> dict[str, float]:
    """Run loaded Apollo v4 LightGBM + ONNX heads once for a game-minute snapshot."""
    n_gbdt = len(predictor._model_feature_names)
    X = feat[:n_gbdt].reshape(1, -1)
    scales = predictor.gbdt_meta["scales"]
    ot_mean = float(predictor.gbdt_meta["ot_mean"])
    ot_sd = float(predictor.gbdt_meta["ot_sd"])
    ot_a = float(predictor.gbdt_meta["ot_platt_a"])
    ot_b = float(predictor.gbdt_meta["ot_platt_b"])

    base_reg = float(feat[FEATURE_INDEX["baseline_reg_rem_mean"]])
    reg_mu = max(0.0, base_reg + float(predictor._boosters["reg_total_mean"].predict(X)[0]))
    reg_sd = float(np.clip(math.exp(float(predictor._boosters["reg_total_sd"].predict(X)[0])) * scales["reg_total"], 0.35, 60.0))

    base_ot = min(max(float(feat[FEATURE_INDEX["baseline_p_ot"]]), 1e-4), 0.90)
    ot_raw = math.log(base_ot / (1.0 - base_ot)) + float(predictor._boosters["p_ot"].predict(X, raw_score=True)[0])
    p_ot_logit = ot_a * ot_raw + ot_b
    p_ot = float(expit(p_ot_logit))

    secs_g = float(feat[FEATURE_INDEX["secs_left_game"]])
    secs_q = float(feat[FEATURE_INDEX["secs_left_q"]])
    gm_rem = (-pre_sp / 2880.0) * secs_g + float(predictor._boosters["game_margin_mean"].predict(X)[0])
    gm_sd = float(np.clip(math.exp(float(predictor._boosters["game_margin_sd"].predict(X)[0])) * scales["game_margin"], 0.35, 45.0))
    qt_rem = max(0.0, secs_q * pre_tot / 2880.0 + float(predictor._boosters["q_total_mean"].predict(X)[0]))
    qt_sd = float(np.clip(math.exp(float(predictor._boosters["q_total_sd"].predict(X)[0])) * scales["q_total"], 0.35, 35.0))
    qm_rem = (-pre_sp / 2880.0) * secs_q + float(predictor._boosters["q_margin_mean"].predict(X)[0])
    qm_sd = float(np.clip(math.exp(float(predictor._boosters["q_margin_sd"].predict(X)[0])) * scales["q_margin"], 0.35, 25.0))

    burst_prob = 0.0
    if predictor._ort_sess is not None and predictor._seq_mean is not None and predictor._seq_std is not None:
        n_tab = len(predictor._seq_mean)
        x_norm = np.clip((feat[:n_tab] - predictor._seq_mean) / predictor._seq_std, -8.0, 8.0).astype(np.float32).reshape(1, -1)
        so = predictor._ort_sess.run(["out"], {"seq": seq[None, :, :], "tab": x_norm})[0][0]
        reg_mu = max(0.0, reg_mu + 6.0 * math.tanh(float(so[0]) / 6.0))
        reg_sd = float(np.clip(reg_sd * math.exp(0.25 * math.tanh(float(so[1]))), 0.35, 60.0))
        d_ot = 0.35 * math.tanh(float(so[2])) if len(so) >= 10 else 0.6 * math.tanh(float(so[2]))
        p_ot = float(expit(p_ot_logit + d_ot))
        burst_prob = float(expit(float(so[3])))
        if len(so) >= 10:
            qt_rem = max(0.0, qt_rem + 4.0 * math.tanh(float(so[4]) / 4.0))
            qt_sd = float(np.clip(qt_sd * math.exp(0.25 * math.tanh(float(so[5]))), 0.35, 35.0))
            gm_rem = gm_rem + 4.5 * math.tanh(float(so[6]) / 4.5)
            gm_sd = float(np.clip(gm_sd * math.exp(0.25 * math.tanh(float(so[7]))), 0.35, 45.0))
            qm_rem = qm_rem + 3.5 * math.tanh(float(so[8]) / 3.5)
            qm_sd = float(np.clip(qm_sd * math.exp(0.25 * math.tanh(float(so[9]))), 0.35, 25.0))

    return {
        "reg_mu": reg_mu, "reg_sd": reg_sd, "p_ot": min(max(p_ot, 0.0), 0.90),
        "ot_mean": ot_mean, "ot_sd": ot_sd, "burst_prob": burst_prob,
        "gm_rem": gm_rem, "gm_sd": gm_sd, "qt_rem": qt_rem, "qt_sd": qt_sd,
        "qm_rem": qm_rem, "qm_sd": qm_sd,
    }


def _reconstruct_priors_up_to(espn_db: Path, cutoff_ymd: str) -> tuple[TeamPriorState, PlayerPriorState, dict[str, dict[str, Any]]]:
    """Chronologically warm TeamPriorState & PlayerPriorState on all ESPN games strictly before `cutoff_ymd`."""
    conn = sqlite3.connect(str(espn_db))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM games ORDER BY start_time ASC, game_date ASC, espn_id ASC").fetchall()
    conn.close()

    tp = TeamPriorState()
    pp = PlayerPriorState()
    espn_by_id: dict[str, dict[str, Any]] = {}
    warmed = 0
    for r in rows:
        d = dict(r)
        gdate = slate_ymd(d.get("start_time"), d.get("game_date") or "")
        if gdate < cutoff_ymd:
            _, summary = replay_game_samples(d, tp, player_priors=pp, include_seq=False, q13_step_sec=600.0, q4_step_sec=600.0)
            if summary:
                tp.update_after_game(
                    d["home"], d["away"], summary["reg_total"], summary["q4_total"],
                    summary["three_rate"], summary["fta_rate"],
                    home_reg_pts=summary.get("home_reg_pts"), away_reg_pts=summary.get("away_reg_pts"),
                    team_poss=summary.get("team_poss"), game_date=gdate,
                )
                if summary.get("player_stints"):
                    pp.update_after_game(summary["player_stints"])
                warmed += 1
        else:
            espn_by_id[d["game_id"]] = d
    print(f"[market] Warmed zero-leakage priors on {warmed:,} pre-window games ({len(espn_by_id)} window games available)", flush=True)
    return tp, pp, espn_by_id


def build_real_market_samples(
    *,
    kalshi_db: Path = DEFAULT_KALSHI_DB,
    espn_db: Path = ESPN_DB,
    art_dir: Path = ARTIFACTS_DIR,
    feed_delay_s: int = 10,
    max_play_age_s: int = 90,
    min_ask: int = 50,
    max_ask: int = 95,
    collect_watch: bool = True,
) -> dict[str, Any]:
    """Replay all matched Kalshi + ESPN games chronologically to produce real-quote Market & Watch tensors."""
    predictor = NBAPredictor(art_dir)
    if not predictor.available:
        raise RuntimeError(f"Apollo v4 artifacts not available in {art_dir}")

    kc = sqlite3.connect(str(kalshi_db))
    kc.row_factory = sqlite3.Row
    wc_rows = kc.execute("SELECT * FROM espn_wallclocks ORDER BY start_time ASC, game_id ASC").fetchall()
    if not wc_rows:
        kc.close()
        raise RuntimeError(f"No ESPN wallclock games in {kalshi_db}. Run `python -m courtside.ml.collect_kalshi` first.")

    min_slate = min(r["slate_ymd"] for r in wc_rows)
    tp, pp, espn_by_id = _reconstruct_priors_up_to(espn_db, min_slate)

    X_mkt: list[list[float]] = []
    y_mkt: list[int] = []
    meta_game: list[int] = []
    meta_slate: list[str] = []
    meta_fam: list[int] = []  # 0=game_total, 1=q_total, 2=game_spread, 3=q_spread
    meta_seg: list[int] = []  # 0=FG, 1..4=Q1..Q4
    meta_ask: list[int] = []
    meta_bid: list[int] = []
    meta_fut_ask_3m: list[int] = []
    meta_fut_bid_vol_3m: list[int] = []
    meta_tk_idx: list[int] = []
    meta_ts: list[int] = []
    meta_side: list[int] = []  # 0=under/no, 1=over/yes

    # Store real post-entry bid trajectories for Watch v4 training
    watch_trajs: list[dict[str, Any]] = []

    fam_map = {("game", "total"): 0, ("q", "total"): 1, ("game", "spread"): 2, ("q", "spread"): 3}
    ticker_vocab: dict[str, int] = {}
    matched_games = 0

    for g_ord, wr in enumerate(wc_rows):
        gid = wr["game_id"]
        espn_row = espn_by_id.get(gid)
        if espn_row is None:
            continue
        s_ymd = wr["slate_ymd"]
        away = ABBR_FIX.get(wr["away"], wr["away"])
        home = ABBR_FIX.get(wr["home"], wr["home"])
        gcode = f"{away}{home}"

        m_rows = kc.execute(
            "SELECT * FROM kalshi_markets WHERE slate_ymd=? AND game_code=? AND candles_fetched=1",
            (s_ymd, gcode),
        ).fetchall()
        if not m_rows:
            continue

        # Decode wallclock-tagged plays
        plays = json.loads(zlib.decompress(wr["plays_wt_zlib"]).decode("utf-8"))
        # Filter to regulation plays with valid wallclock timestamps
        reg_plays = [p for p in plays if int(p.get("p") or 0) <= 4 and int(p.get("wt") or 0) > 0]
        if len(reg_plays) < 20:
            continue
        matched_games += 1

        # Decode all markets' 1-minute candles and collect distinct game-minute timestamps
        parsed_markets: list[dict[str, Any]] = []
        minute_set: set[int] = set()
        for mr in m_rows:
            if not mr["candles_zlib"]:
                continue
            candles = json.loads(zlib.decompress(mr["candles_zlib"]).decode("utf-8"))
            if not candles:
                continue
            by_ts = {int(c[0]): (int(c[1]), int(c[2]), float(c[3])) for c in candles}
            parsed_markets.append({
                "ticker": mr["ticker"],
                "segment": mr["segment"],
                "kind": mr["kind"],
                "team": mr["team"],
                "strike": float(mr["strike"]),
                "result": mr["result"],
                "by_ts": by_ts,
                "ts_sorted": [int(c[0]) for c in candles],
            })
            minute_set.update(by_ts.keys())

        first_wt = min(int(p["wt"]) for p in reg_plays)
        last_wt = max(int(p["wt"]) for p in reg_plays)
        live_minutes = sorted(t for t in minute_set if first_wt + 90 <= t <= last_wt + 30)
        if not live_minutes:
            continue

        starters = json.loads(wr["starters_json"])
        priors = tp.pair_priors(home, away)
        matchup_p = tp.matchup_priors(home, away, s_ymd)
        st = RunningGameState(
            home=home, away=away,
            pregame_total=espn_row["pregame_total"],
            pregame_spread=espn_row["pregame_spread"],
            starters=starters, team_priors=priors, matchup_priors=matchup_p, player_priors=pp,
        )

        # Step through live minutes strictly chronologically (only plays with wt <= ts - feed_delay_s!)
        play_ptr = 0
        last_play_wt = 0
        cum_vol_by_tk: dict[str, float] = {}
        active_watch: dict[tuple[str, str], dict[str, Any]] = {}

        for ts in live_minutes:
            cutoff_wt = ts - feed_delay_s
            while play_ptr < len(reg_plays) and int(reg_plays[play_ptr]["wt"]) <= cutoff_wt:
                st.apply(reg_plays[play_ptr])
                last_play_wt = int(reg_plays[play_ptr]["wt"])
                play_ptr += 1
            if play_ptr < 5 or last_play_wt <= 0:
                continue
            play_age = float(cutoff_wt - last_play_wt)
            if play_age < 0 or play_age > max_play_age_s:
                continue
            if not (1 <= st.period <= 4):
                continue

            feat = st.features()
            seq = st.sequence()
            heads = _predict_heads_from_state(predictor, feat, seq, st.pregame_total, st.pregame_spread)
            cur_tot = float(st.home_score + st.away_score)
            cur_m = float(st.home_score - st.away_score)
            q_pts = float(feat[FEATURE_INDEX["q_points"]])
            q_m = float(feat[FEATURE_INDEX["q_margin"]])
            secs_g = float(feat[FEATURE_INDEX["secs_left_game"]])
            secs_q = float(feat[FEATURE_INDEX["secs_left_q"]])
            q_seg_now = f"q{st.period}"

            for pm in parsed_markets:
                c_now = pm["by_ts"].get(ts)
                if c_now is None:
                    continue
                yb, ya, vol_1m = c_now
                tk = pm["ticker"]
                cum_v = cum_vol_by_tk.get(tk, 0.0) + vol_1m
                cum_vol_by_tk[tk] = cum_v

                seg = pm["segment"]
                kind = pm["kind"]
                # Only active quarter markets OR full-game markets in Q3-Q4
                if seg != "game" and seg != q_seg_now:
                    continue
                if seg == "game" and st.period < 3:
                    continue
                secs_seg = secs_q if seg != "game" else secs_g
                if secs_seg < 20.0:
                    continue

                seg_len = 720.0 if seg != "game" else 2880.0
                c_1m = pm["by_ts"].get(ts - 60)
                c_3m = pm["by_ts"].get(ts - 180)
                tk_id = ticker_vocab.setdefault(tk, len(ticker_vocab))

                for side, bid, ask, b1, a1, b3, a3, won in (
                    (
                        "under", 100 - ya, 100 - yb,
                        (100 - c_1m[1]) if c_1m else None, (100 - c_1m[0]) if c_1m else None,
                        (100 - c_3m[1]) if c_3m else None, (100 - c_3m[0]) if c_3m else None,
                        1 if pm["result"] == "no" else 0,
                    ),
                    (
                        "over", yb, ya,
                        c_1m[0] if c_1m else None, c_1m[1] if c_1m else None,
                        c_3m[0] if c_3m else None, c_3m[1] if c_3m else None,
                        1 if pm["result"] == "yes" else 0,
                    ),
                ):
                    if bid <= 0 or ask >= 100 or ask < bid:
                        continue
                    spread = ask - bid
                    mid_p = 0.5 * (bid + ask) / 100.0
                    ap_p = _apollo_core_prob(
                        predictor, feat, seq,
                        segment=seg, kind=kind, side=side, team=pm["team"], strike=pm["strike"],
                        home=home, cur_tot=cur_tot, cur_m=cur_m, q_pts=q_pts, q_m=q_m,
                        q_period=st.period, cached_heads=heads,
                    )

                    # Append step to any already-active real-bid Watch trajectory for this (tk, side)
                    wkey = (tk, side)
                    if collect_watch and wkey in active_watch:
                        tr = active_watch[wkey]
                        tr["min_bid"] = min(tr["min_bid"], bid)
                        tr["steps"].append({
                            "ts": ts, "bid": bid, "ask": ask, "spread": spread, "mid_p": mid_p,
                            "apollo_p": ap_p, "b1": b1, "b3": b3, "min_bid": tr["min_bid"],
                            "play_age": play_age, "secs_seg": secs_seg, "seg_len": seg_len,
                            "period": st.period, "abs_margin": float(feat[FEATURE_INDEX["abs_margin"]]),
                            "margin_z": float(feat[FEATURE_INDEX["margin_z"]]),
                            "burst": heads["burst_prob"], "p_ot": heads["p_ot"],
                            "bonus": float(feat[FEATURE_INDEX["in_bonus_count"]]),
                            "accel": float(feat[FEATURE_INDEX["pace_accel_3m"]]),
                            "drought": float(feat[FEATURE_INDEX["drought_secs"]]),
                            "lnd": float(feat[FEATURE_INDEX["lineup_net_diff"]]),
                            "hls": float(feat[FEATURE_INDEX["home_lineup_vs_starters"]]),
                            "als": float(feat[FEATURE_INDEX["away_lineup_vs_starters"]]),
                        })

                    # Market calibration sample: all liquid [min_ask..max_ask] offers (spread <= 6c)
                    if min_ask >= 80 and seg == "game" and kind == "spread" and side == "over":
                        continue
                    if not (min_ask <= ask <= max_ask) or spread > 6:
                        continue
                    ask_d1 = float(ask - a1) if a1 is not None else 0.0
                    ask_d3 = float(ask - a3) if a3 is not None else 0.0
                    mid_d1 = (mid_p - 0.5 * (b1 + a1) / 100.0) if (b1 is not None and a1 is not None) else 0.0

                    # Future 1..3 min market lows for post-order Maker fill verification ONLY (NEVER a model feature!)
                    fut_min_ask = 100
                    fut_min_bid_vol = 100
                    for dt_f in (60, 120, 180):
                        cf = pm["by_ts"].get(ts + dt_f)
                        if cf is None:
                            continue
                        yb_f, ya_f, vol_f = cf
                        bid_f = (100 - ya_f) if side == "under" else yb_f
                        ask_f = (100 - yb_f) if side == "under" else ya_f
                        if 0 < bid_f <= ask_f < 100:
                            if ask_f < fut_min_ask:
                                fut_min_ask = ask_f
                            if vol_f > 0 and bid_f < fut_min_bid_vol:
                                fut_min_bid_vol = bid_f

                    X_mkt.append([
                        ap_p,
                        mid_p,
                        ask / 100.0,
                        bid / 100.0,
                        float(spread),
                        ap_p - mid_p,
                        ap_p - ask / 100.0,
                        ask_d1,
                        ask_d3,
                        mid_d1,
                        math.log1p(max(vol_1m, 0.0)),
                        math.log1p(max(cum_v, 0.0)),
                        play_age,
                        secs_seg,
                        secs_seg / seg_len,
                        float(st.period),
                        1.0 if kind == "total" else 0.0,
                        1.0 if seg != "game" else 0.0,
                        1.0 if side == "under" else 0.0,
                        float(feat[FEATURE_INDEX["abs_margin"]]),
                        float(feat[FEATURE_INDEX["margin_z"]]),
                        heads["burst_prob"],
                        heads["p_ot"],
                        float(feat[FEATURE_INDEX["in_bonus_count"]]),
                        float(feat[FEATURE_INDEX["pace_accel_3m"]]),
                        float(feat[FEATURE_INDEX["drought_secs"]]),
                        float(feat[FEATURE_INDEX["lineup_net_diff"]]),
                        float(feat[FEATURE_INDEX["home_lineup_vs_starters"]]),
                        float(feat[FEATURE_INDEX["away_lineup_vs_starters"]]),
                    ])
                    y_mkt.append(won)
                    meta_game.append(matched_games)
                    meta_slate.append(s_ymd)
                    meta_fam.append(fam_map[("game" if seg == "game" else "q", kind)])
                    meta_seg.append(0 if seg == "game" else int(seg[1]))
                    meta_ask.append(ask)
                    meta_bid.append(bid)
                    meta_fut_ask_3m.append(fut_min_ask)
                    meta_fut_bid_vol_3m.append(fut_min_bid_vol)
                    meta_tk_idx.append(tk_id)
                    meta_ts.append(ts)
                    meta_side.append(0 if side == "under" else 1)

                    # Seed one real-bid Watch trajectory per (ticker, side) when entering 80-95c with >=3m left
                    if collect_watch and wkey not in active_watch and 80 <= ask <= 95 and secs_seg >= 180.0 and ap_p >= 0.80:
                        active_watch[wkey] = {
                            "game_idx": matched_games,
                            "slate": s_ymd,
                            "fam": fam_map[("game" if seg == "game" else "q", kind)],
                            "seg": 0 if seg == "game" else int(seg[1]),
                            "is_total": 1.0 if kind == "total" else 0.0,
                            "is_quarter": 1.0 if seg != "game" else 0.0,
                            "is_under": 1.0 if side == "under" else 0.0,
                            "entry_ask": ask,
                            "won": won,
                            "min_bid": bid,
                            "steps": [],
                        }

        for tr in active_watch.values():
            if len(tr["steps"]) >= 2:
                watch_trajs.append(tr)

        # Strictly update chronological team & player priors AFTER this game finishes!
        hq = json.loads(espn_row["home_quarters"]) if isinstance(espn_row["home_quarters"], str) else espn_row["home_quarters"]
        aq = json.loads(espn_row["away_quarters"]) if isinstance(espn_row["away_quarters"], str) else espn_row["away_quarters"]
        if len(hq) >= 4 and len(aq) >= 4:
            reg_h, reg_a = float(sum(hq[:4])), float(sum(aq[:4]))
            t_poss = max(70.0, 0.5 * (st.fga + 0.44 * st.fta - st.oreb + st.tov))
            tp.update_after_game(
                home, away, reg_h + reg_a, float(hq[3] + aq[3]),
                st.tpa / max(st.fga, 1), st.fta / max(st.fga, 1),
                home_reg_pts=reg_h, away_reg_pts=reg_a, team_poss=t_poss, game_date=s_ymd,
            )
            if st.player_stints:
                pp.update_after_game(st.player_stints)

        if matched_games % 40 == 0:
            print(f"  [market] Replayed {matched_games} matched games -> {len(X_mkt):,} {min_ask}-{max_ask}c offers, {len(watch_trajs):,} watch paths", flush=True)

    kc.close()
    return {
        "matched_games": matched_games,
        "X": np.asarray(X_mkt, dtype=np.float32),
        "y": np.asarray(y_mkt, dtype=np.int8),
        "game_idx": np.asarray(meta_game, dtype=np.int32),
        "slate": np.asarray(meta_slate),
        "fam": np.asarray(meta_fam, dtype=np.int8),
        "seg": np.asarray(meta_seg, dtype=np.int8),
        "ask": np.asarray(meta_ask, dtype=np.int16),
        "bid": np.asarray(meta_bid, dtype=np.int16),
        "fut_min_ask_3m": np.asarray(meta_fut_ask_3m, dtype=np.int16),
        "fut_min_bid_vol_3m": np.asarray(meta_fut_bid_vol_3m, dtype=np.int16),
        "tk_idx": np.asarray(meta_tk_idx, dtype=np.int32),
        "ts": np.asarray(meta_ts, dtype=np.int64),
        "side": np.asarray(meta_side, dtype=np.int8),
        "watch_trajs": watch_trajs,
    }


def _eval_maker_portfolio(
    probs: np.ndarray,
    mids: np.ndarray,
    bids: np.ndarray,
    asks: np.ndarray,
    fut_min_ask_3m: np.ndarray,
    fut_min_bid_vol_3m: np.ndarray,
    y: np.ndarray,
    game_idx: np.ndarray,
    seg: np.ndarray,
    fam: np.ndarray,
    tk_idx: np.ndarray,
    ts: np.ndarray,
    *,
    mode: str = "improve_1c",
    fill_rule: str = "swept",
    min_ev_cents: float = 0.5,
    min_mid_edge_cents: float = 0.0,
    min_ask: int = 50,
    max_ask: int = 95,
    ttl_s: int = 180,
) -> dict[str, Any]:
    """Conservative passive Maker limit-order simulator (preserves adverse selection!).

    - Posts strictly passive limit price L < ask (`improve_1c`: bid+1 if spread>=2 else bid; `join_bid`: bid).
    - Charges Kalshi's maker fee `1.75 * p * (1 - p)` cents.
    - `strict` fill: fills ONLY if future ask drops to <= L within 1..3 min (guaranteed fill, max adverse selection).
    - `swept` fill: fills if future ask <= L OR (future bid < L on a candle with real traded volume > 0).
    - Enforces max 1 filled position per (game, seg, kind) bucket and no overlapping resting order within TTL.
    """
    order = np.argsort(ts, kind="mergesort")
    filled_buckets: set[tuple[int, int, int]] = set()
    filled_tickers: set[int] = set()
    bucket_busy_until: dict[tuple[int, int, int], int] = {}
    posted = 0
    pnls: list[float] = []
    gids: list[int] = []
    costs: list[float] = []
    wins = 0
    for i in order:
        ask = int(asks[i])
        bid = int(bids[i])
        if not (min_ask <= ask <= max_ask) or bid <= 0 or ask <= bid:
            continue
        spread = ask - bid
        if mode == "improve_1c":
            limit_c = (bid + 1) if spread >= 2 else bid
        else:
            limit_c = bid
        if limit_c >= ask:
            continue
        mid_edge_c = (float(probs[i]) - float(mids[i])) * 100.0
        if mid_edge_c < min_mid_edge_cents:
            continue
        maker_ev = float(probs[i]) * 100.0 - float(limit_c) - _maker_fee_cents(float(limit_c))
        if maker_ev < min_ev_cents:
            continue

        is_tot = 1 if int(fam[i]) in (0, 1) else 0
        bkey = (int(game_idx[i]), int(seg[i]), is_tot)
        tk = int(tk_idx[i])
        t_now = int(ts[i])
        if bkey in filled_buckets or tk in filled_tickers:
            continue
        if t_now < bucket_busy_until.get(bkey, 0):
            continue

        posted += 1
        bucket_busy_until[bkey] = t_now + ttl_s

        f_ask = int(fut_min_ask_3m[i])
        f_bid_v = int(fut_min_bid_vol_3m[i])
        if fill_rule == "strict":
            is_filled = f_ask <= limit_c
        else:
            is_filled = (f_ask <= limit_c) or (f_bid_v < limit_c)
        if not is_filled:
            continue

        filled_buckets.add(bkey)
        filled_tickers.add(tk)
        cost = (float(limit_c) + _maker_fee_cents(float(limit_c))) / 100.0
        payout = 1.0 if int(y[i]) == 1 else 0.0
        pnls.append(payout - cost)
        costs.append(cost)
        gids.append(int(game_idx[i]))
        wins += int(y[i])

    if not pnls:
        return {
            "posted": posted, "filled": 0, "fill_rate": 0.0, "games": 0,
            "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0],
        }
    arr = np.asarray(pnls, dtype=np.float64)
    garr = np.asarray(gids, dtype=np.int32)
    tot_cost = float(np.sum(costs))
    ci = _game_bootstrap_ci(arr, garr, metric="sum")
    return {
        "posted": posted,
        "filled": len(pnls),
        "fill_rate": round(len(pnls) / max(posted, 1), 4),
        "games": int(len(np.unique(garr))),
        "win_rate": round(wins / len(pnls), 4),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(tot_cost, 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
    }


def _eval_portfolio(
    probs: np.ndarray,
    asks: np.ndarray,
    y: np.ndarray,
    game_idx: np.ndarray,
    seg: np.ndarray,
    fam: np.ndarray,
    tk_idx: np.ndarray,
    ts: np.ndarray,
    *,
    min_ev_cents: float = 0.5,
    extra_slip_cents: float = 0.0,
) -> dict[str, Any]:
    """Chronological 1-contract executable portfolio sim: max 1 entry per (game, seg, kind), deduped by ticker."""
    order = np.argsort(ts, kind="mergesort")
    taken_buckets: set[tuple[int, int, int]] = set()
    taken_tickers: set[int] = set()
    pnls: list[float] = []
    gids: list[int] = []
    costs: list[float] = []
    wins = 0
    for i in order:
        ask = float(asks[i])
        ev = float(probs[i]) * 100.0 - ask - _fee_cents(ask)
        if ev < min_ev_cents:
            continue
        is_tot = 1 if int(fam[i]) in (0, 1) else 0
        bkey = (int(game_idx[i]), int(seg[i]), is_tot)
        tk = int(tk_idx[i])
        if bkey in taken_buckets or tk in taken_tickers:
            continue
        taken_buckets.add(bkey)
        taken_tickers.add(tk)
        fill_ask = min(99.0, ask + extra_slip_cents)
        cost = (fill_ask + _fee_cents(fill_ask)) / 100.0
        payout = 1.0 if int(y[i]) == 1 else 0.0
        pnls.append(payout - cost)
        costs.append(cost)
        gids.append(int(game_idx[i]))
        wins += int(y[i])
    if not pnls:
        return {"entries": 0, "games": 0, "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0]}
    arr = np.asarray(pnls, dtype=np.float64)
    garr = np.asarray(gids, dtype=np.int32)
    tot_cost = float(np.sum(costs))
    ci = _game_bootstrap_ci(arr, garr, metric="sum")
    return {
        "entries": len(pnls),
        "games": int(len(np.unique(garr))),
        "win_rate": round(wins / len(pnls), 4),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(tot_cost, 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
    }


def _train_real_watch(
    watch_trajs: list[dict[str, Any]],
    market_model: lgb.Booster,
    split_by_game: dict[int, int],
    out_dir: Path,
) -> dict[str, Any]:
    """Train Watch v4 (`watch_real.lgb`) on REAL 1-minute Kalshi bid paths (universal 35c floor)."""
    rows: list[list[float]] = []
    y_lost: list[int] = []
    splits: list[int] = []
    bet_ids: list[int] = []
    game_ids: list[int] = []
    bids: list[int] = []
    entry_asks: list[int] = []
    fam_codes: list[int] = []
    seg_codes: list[int] = []

    for bid_idx, tr in enumerate(watch_trajs):
        sp = split_by_game.get(tr["game_idx"])
        if sp is None:
            continue
        ent_ask = float(tr["entry_ask"])
        lost = 0 if tr["won"] == 1 else 1
        for s in tr["steps"]:
            bid = int(s["bid"])
            if bid < 3:
                continue
            mid_p = float(s["mid_p"])
            ap_p = float(s["apollo_p"])
            # Evaluate Market-calibrated probability at this Watch checkpoint when ask in band; else anchor to mid
            p_mkt = mid_p
            if 80 <= int(s["ask"]) <= 95 and int(s["spread"]) <= 6:
                mv = np.array([[
                    ap_p, mid_p, s["ask"] / 100.0, bid / 100.0, float(s["spread"]),
                    ap_p - mid_p, ap_p - s["ask"] / 100.0, 0.0, 0.0, 0.0, 0.0, 0.0,
                    s["play_age"], s["secs_seg"], s["secs_seg"] / s["seg_len"], float(s["period"]),
                    tr["is_total"], tr["is_quarter"], tr["is_under"],
                    s["abs_margin"], s["margin_z"], s["burst"], s["p_ot"], s["bonus"],
                    s["accel"], s["drought"], s["lnd"], s["hls"], s["als"],
                ]], dtype=np.float32)
                base_l = float(logit(min(max(mid_p, 1e-4), 1.0 - 1e-4)))
                p_mkt = float(expit(base_l + float(market_model.predict(mv, raw_score=True)[0])))

            b_d1 = float(bid - s["b1"]) if s["b1"] is not None else 0.0
            b_d3 = float(bid - s["b3"]) if s["b3"] is not None else 0.0
            rows.append([
                p_mkt, ap_p, bid / 100.0, mid_p, float(s["spread"]),
                (bid - ent_ask) / 100.0, b_d1, b_d3,
                s["min_bid"] / 100.0, (bid - s["min_bid"]) / 100.0,
                ap_p - mid_p, p_mkt - bid / 100.0, s["play_age"],
                s["secs_seg"], s["secs_seg"] / s["seg_len"], math.log(max(s["secs_seg"], 15.0)),
                float(s["period"]), tr["is_total"], tr["is_quarter"], tr["is_under"],
                s["abs_margin"], s["margin_z"], s["burst"], s["p_ot"], s["bonus"],
                s["accel"], s["drought"], s["lnd"], s["hls"], s["als"],
            ])
            y_lost.append(lost)
            splits.append(sp)
            bet_ids.append(bid_idx)
            game_ids.append(tr["game_idx"])
            bids.append(bid)
            entry_asks.append(int(ent_ask))
            fam_codes.append(int(tr["fam"]))
            seg_codes.append(int(tr["seg"]))

    if len(rows) < 500:
        return {"status": "insufficient_watch_paths", "rows": len(rows)}

    W = np.asarray(rows, dtype=np.float32)
    yl = np.asarray(y_lost, dtype=np.int8)
    sp_arr = np.asarray(splits, dtype=np.int8)
    b_arr = np.asarray(bet_ids, dtype=np.int32)
    g_arr = np.asarray(game_ids, dtype=np.int32)
    bid_arr = np.asarray(bids, dtype=np.int16)
    eask_arr = np.asarray(entry_asks, dtype=np.int16)

    tr_m, va_m, te_m = sp_arr == 0, sp_arr == 1, sp_arr == 2
    if int(tr_m.sum()) < 100 or int(va_m.sum()) < 50 or int(te_m.sum()) < 50:
        return {"status": "insufficient_split_rows", "train": int(tr_m.sum()), "val": int(va_m.sum()), "test": int(te_m.sum())}

    # Anchor loss probability to real Kalshi midpoint `logit(1 - kalshi_mid_p)`
    init_all = logit(np.clip(1.0 - W[:, 3], 1e-4, 1.0 - 1e-4)).astype(np.float32)
    dtr = lgb.Dataset(W[tr_m], label=yl[tr_m], init_score=init_all[tr_m], feature_name=REAL_WATCH_FEATURE_NAMES)
    dva = lgb.Dataset(W[va_m], label=yl[va_m], init_score=init_all[va_m], feature_name=REAL_WATCH_FEATURE_NAMES, reference=dtr)
    model = lgb.train(
        {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.015,
            "num_leaves": 15,
            "min_child_samples": 200,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.6,
            "reg_alpha": 6.0,
            "reg_lambda": 60.0,
            "extra_trees": True,
            "n_jobs": -1,
            "verbose": -1,
            "seed": 77,
        },
        dtr,
        num_boost_round=1500,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(60, verbose=False)],
    )
    model.save_model(str(out_dir / "watch_real.lgb"))

    p_loss_va = expit(init_all[va_m] + model.predict(W[va_m], raw_score=True))
    p_loss_te = expit(init_all[te_m] + model.predict(W[te_m], raw_score=True))

    def sim_real(pl_arr: np.ndarray, mask: np.ndarray, min_lp: float, min_edge: float) -> dict[str, Any]:
        sub_b = b_arr[mask]
        sub_g = g_arr[mask]
        sub_bid = bid_arr[mask]
        sub_yl = yl[mask]
        sub_ea = eask_arr[mask]
        starts = np.flatnonzero(np.concatenate(([True], sub_b[1:] != sub_b[:-1])))
        ends = np.concatenate((starts[1:], [len(sub_b)]))
        hold_pnls, watch_pnls, gids = [], [], []
        exits = saved = shaken = 0
        for a, b in zip(starts, ends):
            lost_i = int(sub_yl[a])
            cost = (float(sub_ea[a]) + _fee_cents(float(sub_ea[a]))) / 100.0
            h_ret = (0.0 if lost_i else 1.0) - cost
            w_ret = h_ret
            for i in range(a, b):
                bd = float(sub_bid[i])
                if bd < MIN_EXIT_BID_CENTS:
                    continue
                pl = float(pl_arr[i])
                sell_v = bd - _fee_cents(bd)
                if pl >= min_lp and sell_v >= (1.0 - pl) * 100.0 + min_edge:
                    w_ret = sell_v / 100.0 - cost
                    exits += 1
                    if lost_i:
                        saved += 1
                    else:
                        shaken += 1
                    break
            hold_pnls.append(h_ret)
            watch_pnls.append(w_ret)
            gids.append(int(sub_g[a]))
        h_a = np.asarray(hold_pnls, dtype=np.float64)
        w_a = np.asarray(watch_pnls, dtype=np.float64)
        g_a = np.asarray(gids, dtype=np.int32)
        ci = _game_bootstrap_ci(w_a - h_a, g_a, metric="sum")
        return {
            "bets": len(starts),
            "exits": exits,
            "saved": saved,
            "shaken": shaken,
            "precision": round(saved / max(exits, 1), 4),
            "hold_usd": round(float(h_a.sum()), 2),
            "watch_usd": round(float(w_a.sum()), 2),
            "gain_usd": round(float((w_a - h_a).sum()), 2),
            "gain_ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
        }

    best = None
    best_gain = -1e18
    for min_lp in (0.48, 0.52, 0.56, 0.60, 0.65):
        for min_edge in (1.5, 2.5, 3.5, 5.0):
            r = sim_real(p_loss_va, va_m, min_lp, min_edge)
            if r["exits"] >= 10 and r["gain_usd"] > best_gain:
                best_gain = r["gain_usd"]
                best = {"min_loss_prob": min_lp, "edge_cents": min_edge, "val": r}
    if best is None:
        best = {"min_loss_prob": 0.55, "edge_cents": 2.5, "val": sim_real(p_loss_va, va_m, 0.55, 2.5)}

    test_res = sim_real(p_loss_te, te_m, best["min_loss_prob"], best["edge_cents"])
    meta = {
        "version": "apollo_v4_real_watch",
        "feature_names": REAL_WATCH_FEATURE_NAMES,
        "anchored_to_kalshi_mid": True,
        "min_exit_bid_cents": MIN_EXIT_BID_CENTS,
        "policy": {"min_loss_prob": best["min_loss_prob"], "edge_cents": best["edge_cents"]},
        "val_metrics": best["val"],
        "test_metrics": test_res,
    }
    (out_dir / "watch_real_meta.json").write_text(json.dumps(meta, indent=2))
    return meta


def train_apollo_market(
    *,
    kalshi_db: Path = DEFAULT_KALSHI_DB,
    espn_db: Path = ESPN_DB,
    out_dir: Path = ARTIFACTS_DIR,
    feed_delay_s: int = 10,
    min_ask: int = 50,
    max_ask: int = 95,
    skip_watch: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    data = build_real_market_samples(
        kalshi_db=kalshi_db,
        espn_db=espn_db,
        art_dir=out_dir,
        feed_delay_s=feed_delay_s,
        min_ask=min_ask,
        max_ask=max_ask,
        collect_watch=not skip_watch,
    )
    X, y = data["X"], data["y"]
    gidx = data["game_idx"]
    uniq_games = np.unique(gidx)
    if len(uniq_games) < 15:
        raise RuntimeError(f"Need at least 15 matched games to split Train/Val/Test; found {len(uniq_games)}")

    # Strictly chronological game-grouped 60% Train / 20% Val / 20% Untouched Test
    n_g = len(uniq_games)
    tr_end = int(n_g * 0.60)
    va_end = int(n_g * 0.80)
    tr_games = set(uniq_games[:tr_end].tolist())
    va_games = set(uniq_games[tr_end:va_end].tolist())
    te_games = set(uniq_games[va_end:].tolist())

    tr_m = np.isin(gidx, list(tr_games))
    va_m = np.isin(gidx, list(va_games))
    te_m = np.isin(gidx, list(te_games))

    print(
        f"[market] Chronological game split: Train={len(tr_games)}g ({int(tr_m.sum()):,}), "
        f"Val={len(va_games)}g ({int(va_m.sum()):,}), Test={len(te_games)}g ({int(te_m.sum()):,})",
        flush=True,
    )

    # Anchor strictly to Kalshi live midpoint `logit(kalshi_mid)` so trees learn ONLY true residual edge!
    init_all = logit(np.clip(X[:, 1], 1e-4, 1.0 - 1e-4)).astype(np.float32)
    dtr = lgb.Dataset(X[tr_m], label=y[tr_m], init_score=init_all[tr_m], feature_name=MARKET_FEATURE_NAMES)
    dva = lgb.Dataset(X[va_m], label=y[va_m], init_score=init_all[va_m], feature_name=MARKET_FEATURE_NAMES, reference=dtr)

    model = lgb.train(
        {
            "objective": "binary",
            "metric": "binary_logloss",
            "learning_rate": 0.015,
            "num_leaves": 15,
            "min_child_samples": 350,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.6,
            "reg_alpha": 8.0,
            "reg_lambda": 80.0,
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
    out_dir.mkdir(parents=True, exist_ok=True)
    model.save_model(str(out_dir / "market_cal.lgb"))

    p_mid_te = X[te_m, 1].astype(np.float64)
    p_core_te = X[te_m, 0].astype(np.float64)
    p_blend_te = 0.5 * p_mid_te + 0.5 * p_core_te
    p_mkt_te = expit(init_all[te_m] + model.predict(X[te_m], raw_score=True))
    y_te = y[te_m].astype(np.float64)
    g_te = gidx[te_m]

    # Paired game-clustered Brier CI: Apollo Market minus Kalshi Midpoint (negative = beats market!)
    brier_diff_ci = _game_bootstrap_ci((p_mkt_te - y_te) ** 2 - (p_mid_te - y_te) ** 2, g_te, metric="mean")

    by_family: dict[str, Any] = {}
    for code, name in ((0, "game_total"), (1, "q_total"), (2, "game_spread"), (3, "q_spread")):
        fm = data["fam"][te_m] == code
        if int(fm.sum()) == 0:
            continue
        by_family[name] = {
            "n": int(fm.sum()),
            "mid_brier": round(_brier(p_mid_te[fm], y_te[fm]), 5),
            "core_brier": round(_brier(p_core_te[fm], y_te[fm]), 5),
            "market_brier": round(_brier(p_mkt_te[fm], y_te[fm]), 5),
            "mid_ll": round(_logloss(p_mid_te[fm], y_te[fm]), 5),
            "market_ll": round(_logloss(p_mkt_te[fm], y_te[fm]), 5),
        }

    by_price_band: dict[str, Any] = {}
    asks_te = data["ask"][te_m]
    for bname, lo_c, hi_c in (("50_64c", 50, 64), ("65_79c", 65, 79), ("80_95c", 80, 95)):
        bm = (asks_te >= lo_c) & (asks_te <= hi_c)
        if int(bm.sum()) == 0:
            continue
        bci = _game_bootstrap_ci((p_mkt_te[bm] - y_te[bm]) ** 2 - (p_mid_te[bm] - y_te[bm]) ** 2, g_te[bm], metric="mean")
        by_price_band[bname] = {
            "n": int(bm.sum()),
            "mid_brier": round(_brier(p_mid_te[bm], y_te[bm]), 5),
            "core_brier": round(_brier(p_core_te[bm], y_te[bm]), 5),
            "market_brier": round(_brier(p_mkt_te[bm], y_te[bm]), 5),
            "market_minus_mid_ci95": [round(bci[0], 5), round(bci[1], 5)],
            "mid_ll": round(_logloss(p_mid_te[bm], y_te[bm]), 5),
            "market_ll": round(_logloss(p_mkt_te[bm], y_te[bm]), 5),
        }

    # Executable 1-contract Taker Test portfolios (recorded ask + 1c slippage stress)
    portfolios = {
        "core_ev05": _eval_portfolio(p_core_te, asks_te, y[te_m], g_te, data["seg"][te_m], data["fam"][te_m], data["tk_idx"][te_m], data["ts"][te_m], min_ev_cents=0.5),
        "market_ev05": _eval_portfolio(p_mkt_te, asks_te, y[te_m], g_te, data["seg"][te_m], data["fam"][te_m], data["tk_idx"][te_m], data["ts"][te_m], min_ev_cents=0.5),
        "market_ev10": _eval_portfolio(p_mkt_te, asks_te, y[te_m], g_te, data["seg"][te_m], data["fam"][te_m], data["tk_idx"][te_m], data["ts"][te_m], min_ev_cents=1.0),
        "market_ev05_slip1c": _eval_portfolio(p_mkt_te, asks_te, y[te_m], g_te, data["seg"][te_m], data["fam"][te_m], data["tk_idx"][te_m], data["ts"][te_m], min_ev_cents=0.5, extra_slip_cents=1.0),
    }

    # Conservative Passive Maker Limit-Order Test portfolios (vs. Naive Midpoint Control!)
    bids_te = data["bid"][te_m]
    fask_te = data["fut_min_ask_3m"][te_m]
    fbidv_te = data["fut_min_bid_vol_3m"][te_m]
    seg_te = data["seg"][te_m]
    fam_te = data["fam"][te_m]
    tk_te = data["tk_idx"][te_m]
    ts_te = data["ts"][te_m]
    y_te_i = y[te_m]

    maker_portfolios = {
        "naive_mid_imp1_swept": _eval_maker_portfolio(p_mid_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=0.5, min_mid_edge_cents=0.0, min_ask=min_ask, max_ask=max_ask),
        "naive_mid_imp1_strict": _eval_maker_portfolio(p_mid_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=0.5, min_mid_edge_cents=0.0, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_ev05_swept": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=0.5, min_mid_edge_cents=0.0, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_ev05_strict": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=0.5, min_mid_edge_cents=0.0, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_edge05_swept": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_edge05_strict": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_edge10_swept": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.5, min_mid_edge_cents=1.0, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_edge10_strict": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=1.5, min_mid_edge_cents=1.0, min_ask=min_ask, max_ask=max_ask),
        "apollo_bid_edge05_swept": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="join_bid", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5, min_ask=min_ask, max_ask=max_ask),
        "apollo_bid_edge05_strict": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="join_bid", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5, min_ask=min_ask, max_ask=max_ask),
        "apollo_imp1_50_79_swept": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5, min_ask=50, max_ask=79),
        "apollo_imp1_80_95_swept": _eval_maker_portfolio(p_mkt_te, p_mid_te, bids_te, asks_te, fask_te, fbidv_te, y_te_i, g_te, seg_te, fam_te, tk_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5, min_ask=80, max_ask=95),
    }

    split_by_game = {g: 0 for g in tr_games} | {g: 1 for g in va_games} | {g: 2 for g in te_games}
    real_watch_meta = {"status": "skipped"} if skip_watch else _train_real_watch(data["watch_trajs"], model, split_by_game, out_dir)

    meta = {
        "version": "apollo_v4_market",
        "feed_delay_s": feed_delay_s,
        "price_band": [min_ask, max_ask],
        "feature_names": MARKET_FEATURE_NAMES,
        "anchored_to_kalshi_mid": True,
        "games": {"matched": data["matched_games"], "train": len(tr_games), "val": len(va_games), "test": len(te_games)},
        "samples": {"train": int(tr_m.sum()), "val": int(va_m.sum()), "test": int(te_m.sum())},
        "test_calibration": {
            "kalshi_mid_brier": round(_brier(p_mid_te, y_te), 5),
            "apollo_core_brier": round(_brier(p_core_te, y_te), 5),
            "blend_50_50_brier": round(_brier(p_blend_te, y_te), 5),
            "apollo_market_brier": round(_brier(p_mkt_te, y_te), 5),
            "market_minus_mid_brier_ci95": [round(brier_diff_ci[0], 5), round(brier_diff_ci[1], 5)],
            "kalshi_mid_logloss": round(_logloss(p_mid_te, y_te), 5),
            "apollo_core_logloss": round(_logloss(p_core_te, y_te), 5),
            "apollo_market_logloss": round(_logloss(p_mkt_te, y_te), 5),
        },
        "test_by_price_band": by_price_band,
        "test_by_family": by_family,
        "test_portfolios": portfolios,
        "test_maker_portfolios": maker_portfolios,
        "real_watch": real_watch_meta,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / "market_meta.json").write_text(json.dumps(meta, indent=2))
    print("\n=== APOLLO MARKET v4 OUT-OF-SAMPLE TEST ===", flush=True)
    print(json.dumps(meta["test_calibration"], indent=2))
    print("=== BY PRICE BAND ===", json.dumps(by_price_band, indent=2))
    print("=== BY FAMILY ===", json.dumps(by_family, indent=2))
    print("=== TEST TAKER PORTFOLIOS (1-contract) ===", json.dumps(portfolios, indent=2))
    print("=== TEST MAKER LIMIT PORTFOLIOS (1-contract, 3m TTL, adverse-selection preserved) ===", json.dumps(maker_portfolios, indent=2))
    print("=== REAL-BID WATCH v4 ===", json.dumps(real_watch_meta, indent=2), flush=True)
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Apollo Market v4 & Real-Bid Watch v4 on historical Kalshi quotes")
    parser.add_argument("--kalshi-db", type=Path, default=DEFAULT_KALSHI_DB)
    parser.add_argument("--espn-db", type=Path, default=ESPN_DB)
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR)
    parser.add_argument("--feed-delay-s", type=int, default=10)
    parser.add_argument("--min-ask", type=int, default=50)
    parser.add_argument("--max-ask", type=int, default=95)
    parser.add_argument("--skip-watch", action="store_true")
    args = parser.parse_args()
    train_apollo_market(
        kalshi_db=args.kalshi_db,
        espn_db=args.espn_db,
        out_dir=args.out,
        feed_delay_s=args.feed_delay_s,
        min_ask=args.min_ask,
        max_ask=args.max_ask,
        skip_watch=args.skip_watch,
    )


if __name__ == "__main__":
    main()
