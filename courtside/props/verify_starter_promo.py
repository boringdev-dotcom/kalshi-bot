"""Strict zero-stale-candle verification of the `starter_promo` (+2.86c YES bias) & `injury_missed_5g` signals.

Checks whether `starter_promo` (bench player promoted to tonight's starting lineup) STILL beats Kalshi
after fees when restricting strictly to FRESH post-lineup candles (`T-20m..T-15m`, `T-15m..T-10m`,
`T-10m..T-1m`) — ZERO fallback to pre-lineup `T-40m` quotes!

Usage:
    uv run python -m courtside.props.verify_starter_promo
"""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

import numpy as np

from .collect_props import DEFAULT_PROPS_DB
from .train_props import (
    PF_IDX,
    STAT_KINDS,
    PlayerHistoryState,
    _date_bootstrap_ci,
    _taker_fee_cents,
)


def _fresh_candle_in_window(
    candles: list[list[Any]],
    min_ts: int,
    max_ts: int,
    *,
    require_vol: bool = False,
) -> Optional[list[Any]]:
    """Return latest liquid candle STRICTLY inside `[min_ts, max_ts]` (NO stale fallback!)."""
    best = None
    for c in candles:
        ts = int(c[0])
        if ts < min_ts:
            continue
        if ts > max_ts:
            break
        yb, ya, vol = int(c[1]), int(c[2]), float(c[3])
        if 1 <= yb <= ya <= 99 and (ya - yb) <= 6:
            if require_vol and vol <= 0:
                continue
            best = c
    return best


def verify_starter_promo(db_path: Path = DEFAULT_PROPS_DB) -> None:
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
    # Collect matched pre-game records with full candle arrays
    records: list[dict[str, Any]] = []
    for g_idx, g in enumerate(games):
        eid = g["espn_id"]
        s_ymd = g["slate_ymd"]
        start_ts = int(g["start_ts"])
        pre_tot = float(g["pregame_total"]) if g["pregame_total"] is not None else 224.0
        pre_sp = float(g["pregame_spread"]) if g["pregame_spread"] is not None else 0.0
        g_players = players_by_game.get(eid) or []
        if not g_players:
            continue

        g_props = props_by_game.get(eid) or []
        if g_idx >= 50 and g_props:
            p_by_norm = {}
            for p in g_players:
                if p["dnp"] or p["mins"] <= 0.0:
                    continue
                team_sp = pre_sp if p["is_home"] else -pre_sp
                feat = state.build_features(
                    pid=p["player_id"], team=p["team"], opp=p["opp"],
                    is_home=p["is_home"], is_starter=p["starter"],
                    start_ts=start_ts, pregame_total=pre_tot, team_spread=team_sp,
                    missing_stats={"mins": 0.0, "pts": 0.0, "reb": 0.0, "ast": 0.0, "tpa": 0.0},
                )
                p_by_norm[p["norm_name"]] = (p, feat)

            for pm in g_props:
                hit = p_by_norm.get(pm["norm_name"])
                if not hit:
                    continue
                p, feat = hit
                records.append({
                    "slate": s_ymd,
                    "start_ts": start_ts,
                    "pid": p["player_id"],
                    "player_name": p["player_name"],
                    "stat": pm["stat_kind"],
                    "strike": float(pm["strike"]),
                    "won_yes": 1 if pm["result"] == "yes" else 0,
                    "candles": pm["candles"],
                    "starter_promo": float(feat[PF_IDX["starter_promo"]]),
                    "is_starter": int(p["starter"]),
                    "n_prior": float(feat[PF_IDX["n_prior_games"]]),
                    "team_games_missed": float(feat[PF_IDX["team_games_missed"]]),
                })
        state.update_after_game(start_ts, g_players)

    all_slates = sorted({r["slate"] for r in records})
    s_to_id = {s: i for i, s in enumerate(all_slates)}

    # Test strictly FRESH candles in exact post-lineup time windows (NO stale fallback!)
    windows = [
        ("T-45m..T-30m (PRE-LINEUP - expect lookahead!)", 2700, 1800, False),
        ("T-25m..T-15m (POST-LINEUP early)", 1500, 900, False),
        ("T-15m..T-5m  (POST-LINEUP locked)", 900, 300, False),
        ("T-5m..T-1m   (TIPOFF LOCKED, any quote)", 300, 60, False),
        ("T-10m..T-1m  (TIPOFF LOCKED, vol>0 traded!)", 600, 60, True),
    ]

    print(f"Total matched pre-game player props: {len(records):,} across {len(all_slates)} slates ({all_slates[0]}..{all_slates[-1]})")

    for cohort_name, pred_fn in [
        ("STARTER_PROMO >= 0.5 (bench -> starter, n_prior>=5)", lambda r: r["starter_promo"] >= 0.5 and r["n_prior"] >= 5),
        ("STARTER_PROMO >= 0.8 (true bench -> starter, n_prior>=5)", lambda r: r["starter_promo"] >= 0.8 and r["n_prior"] >= 5),
        ("INJURY_MISSED >= 5g (returning after 5+ missed)", lambda r: r["team_games_missed"] >= 5 and r["n_prior"] >= 5),
        ("BASELINE_ALL_NORMAL (starter_promo < 0.5)", lambda r: r["starter_promo"] < 0.5 and r["n_prior"] >= 5),
    ]:
        print(f"\n================ {cohort_name} ================")
        sub = [r for r in records if pred_fn(r)]
        for wlabel, hi_lead, lo_lead, req_vol in windows:
            # Dedupe max 1 prop per (slate, player, stat): pick closest to 50c mid so we don't double-count ladders!
            best_by_ps: dict[tuple[str, str, str], tuple[float, int, int, int, str]] = {}
            all_diffs = []
            for r in sub:
                c = _fresh_candle_in_window(r["candles"], r["start_ts"] - hi_lead, r["start_ts"] - lo_lead, require_vol=req_vol)
                if c is None:
                    continue
                yb, ya = int(c[1]), int(c[2])
                if not (15 <= ya <= 85):
                    continue
                mid = 0.5 * (yb + ya)
                all_diffs.append((r["won_yes"] * 100.0 - mid, s_to_id[r["slate"]]))
                key = (r["slate"], r["pid"], r["stat"])
                dist50 = abs(mid - 50.0)
                if key not in best_by_ps or dist50 < best_by_ps[key][0]:
                    best_by_ps[key] = (dist50, yb, ya, r["won_yes"], r["slate"])

            if not best_by_ps:
                print(f"  {wlabel:45s} | n=0")
                continue

            pnls, pnls_slip, dids, costs, wins, mids, sps = [], [], [], [], [], [], []
            for _, yb, ya, wy, sl in best_by_ps.values():
                cost = (ya + _taker_fee_cents(float(ya))) / 100.0
                c_sl = (min(99, ya + 1) + _taker_fee_cents(float(min(99, ya + 1)))) / 100.0
                pnls.append((1.0 if wy else 0.0) - cost)
                pnls_slip.append((1.0 if wy else 0.0) - c_sl)
                costs.append(cost)
                dids.append(s_to_id[sl])
                wins.append(wy)
                mids.append(0.5 * (yb + ya))
                sps.append(ya - yb)

            arr = np.asarray(pnls, dtype=np.float64)
            arr_s = np.asarray(pnls_slip, dtype=np.float64)
            darr = np.asarray(dids, dtype=np.int32)
            ci = _date_bootstrap_ci(arr, darr, metric="sum")
            ci_s = _date_bootstrap_ci(arr_s, darr, metric="sum")
            avg_mid = float(np.mean(mids))
            wr = float(np.mean(wins)) * 100.0
            roi = float(arr.sum()) / max(float(np.sum(costs)), 1e-6) * 100.0
            roi_s = float(arr_s.sum()) / max(float(np.sum(costs)), 1e-6) * 100.0
            print(
                f"  {wlabel:45s} | n={len(pnls):4d} ({len(np.unique(darr)):2d}d) | mid={avg_mid:4.1f}c (sp={np.mean(sps):.1f}c) "
                f"wr={wr:5.1f}% (bias={wr-avg_mid:+5.2f}c) | BuyYES=${arr.sum():+6.2f} ({roi:+5.1f}%, CI[{ci[0]:+5.1f},{ci[1]:+5.1f}]) "
                f"| +1c=${arr_s.sum():+6.2f} ({roi_s:+5.1f}%)"
            )

        # Weekly stability breakdown for `T-10m..T-1m (vol>0)` on STARTER_PROMO >= 0.5
        if "STARTER_PROMO >= 0.5" in cohort_name:
            print("  --- Weekly Stability (T-15m..T-5m POST-LINEUP, Buy YES 15-85c, 1 per player-stat) ---")
            blocks = np.array_split(all_slates, 5)
            for bi, blk in enumerate(blocks):
                bset = set(blk.tolist())
                b_map = {}
                for r in sub:
                    if r["slate"] not in bset:
                        continue
                    c = _fresh_candle_in_window(r["candles"], r["start_ts"] - 900, r["start_ts"] - 300, require_vol=False)
                    if c is None:
                        continue
                    yb, ya = int(c[1]), int(c[2])
                    if not (15 <= ya <= 85):
                        continue
                    key = (r["slate"], r["pid"], r["stat"])
                    d50 = abs(0.5 * (yb + ya) - 50.0)
                    if key not in b_map or d50 < b_map[key][0]:
                        b_map[key] = (d50, ya, r["won_yes"])
                if not b_map:
                    continue
                wp = [(1.0 if wy else 0.0) - (ya + _taker_fee_cents(float(ya))) / 100.0 for _, ya, wy in b_map.values()]
                wc = [(ya + _taker_fee_cents(float(ya))) / 100.0 for _, ya, _ in b_map.values()]
                ww = sum(wy for _, _, wy in b_map.values())
                print(f"    Week {bi+1} ({blk[0]}..{blk[-1]}): n={len(wp):3d} | wr={ww/len(wp)*100:5.1f}% | BuyYES=${sum(wp):+6.2f} ({sum(wp)/max(sum(wc),1e-6)*100:+5.1f}%)")


if __name__ == "__main__":
    verify_starter_promo()
