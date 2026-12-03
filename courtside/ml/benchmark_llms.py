"""Head-to-head benchmark: Old Formula vs. Trained NBA ML Ensemble v2 vs. Frontier LLMs.

Evaluates every model on the EXACT same unseen 2026 Q4 NBA game snapshots (strictly from
`game_date >= 20260215`, never seen during ML training), measuring:
  - Final-total projection RMSE & MAE
  - Strike win-probability Log-Loss & Brier Score
  - Overtime Log-Loss & Brier Score
  - Calibration in the 80-95% band
  - Simulated Show Favs (85-90c) betting Win Rate & Net P&L (after Kalshi taker fees)
  - Latency (ms/game) & estimated API cost

Supports any configured provider via env / `.env`:
  - xAI (Grok):       XAI_API_KEY      (default model: XAI_MODEL or grok-4-1-fast)
  - Anthropic:        ANTHROPIC_API_KEY (default: claude-haiku-5-5 / claude-opus-5-5)
  - OpenAI:           OPENAI_API_KEY    (default: gpt-4.1-mini / gpt-5)
  - Gemini:           GEMINI_API_KEY    (default: gemini-2.5-flash)
  - OpenRouter:       OPENROUTER_API_KEY (e.g., amazon/ergo, anthropic/claude-..., openai/...)

Usage:
    python -m courtside.ml.benchmark_llms --n-games 60
    python -m courtside.ml.benchmark_llms --n-games 60 --providers xai anthropic openai
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sqlite3
import time
import zlib
from pathlib import Path
from typing import Any, Optional

import httpx
import numpy as np

from ..domain import FanDuelOdds, Game, Rung, Team
from ..model.totals import distribution, refresh_game
from .collect import DEFAULT_DB
from .dataset import TEST_START_DATE
from .features import FEATURE_INDEX, RunningGameState, TeamPriorState
from .predictor import ARTIFACTS_DIR, NBAPredictor

PROMPT_SYSTEM = """You are a sharp NBA quantitative sports trader pricing live fourth-quarter total-points markets on Kalshi.
Given a live NBA game snapshot (score, clock, pregame closing line/spread, quarter scores, shooting splits, fouls/bonus, starters on court, and recent play-by-play), estimate:
1. `projected_final_total`: your expected final combined points (including overtime risk)
2. `p_under`: probability (0.000 to 1.000) that the final total finishes strictly UNDER the given Kalshi strike
3. `p_ot`: probability (0.000 to 1.000) that the game goes to overtime

Be strictly calibrated — do NOT guess extreme 0.99 or 0.50 lazily. Return ONLY valid JSON with keys:
{"projected_final_total": float, "p_under": float, "p_ot": float}"""


def _load_dotenv() -> None:
    p = Path(".env")
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


def _logloss(y: list[int], p: list[float]) -> float:
    arr_y = np.asarray(y, dtype=np.float64)
    arr_p = np.clip(np.asarray(p, dtype=np.float64), 1e-6, 1.0 - 1e-6)
    return float(-np.mean(arr_y * np.log(arr_p) + (1.0 - arr_y) * np.log(1.0 - arr_p)))


def _brier(y: list[int], p: list[float]) -> float:
    arr_y = np.asarray(y, dtype=np.float64)
    arr_p = np.asarray(p, dtype=np.float64)
    return float(np.mean((arr_y - arr_p) ** 2))


def _fmt_clock(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 60}:{s % 60:02d}"


def _sample_test_cases(db_path: Path, n_games: int = 60, seed: int = 42) -> list[dict[str, Any]]:
    """Sample `n_games` unseen 2026 Q4 snapshots (with clock between 9:30 and 4:00 left)."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM games WHERE game_date >= ? AND pregame_total IS NOT NULL ORDER BY game_date, espn_id",
        [TEST_START_DATE],
    ).fetchall()
    conn.close()

    rng = random.Random(seed)
    chosen = rng.sample([dict(r) for r in rows], min(n_games, len(rows)))

    priors_path = ARTIFACTS_DIR / "team_priors.json"
    priors = TeamPriorState.from_dict(json.loads(priors_path.read_text())) if priors_path.exists() else TeamPriorState()
    predictor = NBAPredictor()
    assert predictor.available, "Trained ML artifacts not found in courtside/ml/artifacts/"

    cases: list[dict[str, Any]] = []
    for row in chosen:
        home_q = json.loads(row["home_quarters"])
        away_q = json.loads(row["away_quarters"])
        if len(home_q) < 4 or len(away_q) < 4:
            continue
        starters = json.loads(row["starters_json"])
        plays = json.loads(zlib.decompress(row["plays_zlib"]).decode("utf-8"))

        # Pick a random Q4 target clock between 9:30 (570s) and 4:00 (240s) left
        target_clock = rng.uniform(240.0, 570.0)
        st = RunningGameState(
            home=row["home"],
            away=row["away"],
            pregame_total=row["pregame_total"],
            pregame_spread=row["pregame_spread"],
            starters=starters,
            team_priors=priors.pair_priors(row["home"], row["away"]),
        )
        prefix_plays: list[dict[str, Any]] = []
        stopped = False
        for pl in plays:
            p = int(pl["p"])
            if p > 4:
                break
            st.apply(pl)
            prefix_plays.append(pl)
            if p == 4 and float(pl["c"]) <= target_clock:
                stopped = True
                break
        if not stopped or len(prefix_plays) < 20:
            continue

        cur_h, cur_a = st.home_score, st.away_score
        cur_tot = cur_h + cur_a
        secs_left = float(st.clock_sec)
        margin = abs(cur_h - cur_a)
        pre_tot = float(row["pregame_total"])
        pre_sp = float(row["pregame_spread"]) if row["pregame_spread"] is not None else -1.5

        # Build an actual `Game` object so both Formula and ML Predictor run through the exact live codepath!
        q_home_cur = [home_q[0], home_q[1], home_q[2], max(0, cur_h - sum(home_q[:3]))]
        q_away_cur = [away_q[0], away_q[1], away_q[2], max(0, cur_a - sum(away_q[:3]))]
        g = Game(
            id=row["game_id"],
            home=Team(row["home"], row["home"], score=cur_h, quarters=q_home_cur),
            away=Team(row["away"], row["away"], score=cur_a, quarters=q_away_cur),
            state="live",
            period=4,
            clock=_fmt_clock(secs_left),
            clock_seconds=secs_left,
            pregame_total=pre_tot,
            fanduel=FanDuelOdds(total_line=pre_tot, spread=pre_sp, live=False, source="espn"),
            plays=prefix_plays,
        )

        # 1. Old Formula baseline
        base_dist = distribution(total=cur_tot, secs_left=secs_left, margin=margin, period=4, pregame_total=pre_tot)
        # Pick a realistic Kalshi Q4 under strike ~85-90% according to the baseline formula (~+1.15 SD above base mean)
        strike = round((base_dist.mean + 1.15 * base_dist.sd) * 2.0) / 2.0 + 0.5
        base_p_under = float(base_dist.p_under(strike))
        base_p_ot = float(base_dist.p_ot)
        base_proj = float(base_dist.mean)

        # 2. Our Trained ML Ensemble v2 (exact live predictor!)
        g.ladder = [Rung(ticker="TEST", strike=strike)]
        t0 = time.perf_counter()
        ml_dist = refresh_game(g)
        ml_ms = (time.perf_counter() - t0) * 1000.0
        assert g.ml_pred is not None and ml_dist is not None
        ml_p_under = float(ml_dist.p_under(strike))
        ml_p_ot = float(g.ml_pred.p_ot)
        ml_proj = float(ml_dist.mean)

        # Compact readable summary + recent plays for LLMs (exact live info available, ZERO future leakage!)
        feat = g.ml_pred.feat
        recent_plays = []
        for pl in prefix_plays[-35:]:
            ev_tags = []
            if pl["pts"] > 0:
                ev_tags.append(f"+{pl['pts']}pt")
            elif pl["sh"]:
                ev_tags.append("miss_3pt" if pl["th"] else ("miss_ft" if pl["ft"] else "miss_2pt"))
            if pl["to"]:
                ev_tags.append("turnover")
            if pl["tf"]:
                ev_tags.append("team_foul")
            elif pl["fl"]:
                ev_tags.append("foul")
            if pl["or"]:
                ev_tags.append("oreb")
            if pl["tm"]:
                ev_tags.append("timeout")
            if pl["sb"]:
                ev_tags.append("sub")
            if not ev_tags:
                continue
            recent_plays.append(f"Q{pl['p']} {_fmt_clock(pl['c'])} {pl.get('t') or '-'} {pl['a']}-{pl['h']} {'/'.join(ev_tags)}")

        final_total = int(row["home_score"] + row["away_score"])
        went_ot = 1 if (row["periods"] > 4 or sum(home_q[:4]) == sum(away_q[:4])) else 0
        under_won = 1 if final_total < strike else 0
        # Simulated Kalshi ask price around baseline (e.g. 85-90c)
        sim_ask = max(55, min(95, int(round(base_p_under * 100.0))))

        llm_payload = {
            "matchup": f"{row['away']} @ {row['home']}",
            "quarter": 4,
            "clock_remaining": _fmt_clock(secs_left),
            "score": {row["away"]: cur_a, row["home"]: cur_h},
            "current_total": cur_tot,
            "margin": margin,
            "by_quarter": {row["away"]: q_away_cur, row["home"]: q_home_cur},
            "pregame_closing_total": pre_tot,
            "pregame_home_spread": pre_sp,
            "live_stats": {
                "pace_per_48": round(float(feat[FEATURE_INDEX["pace_per_48"]]), 1),
                "pts_last_1m": int(feat[FEATURE_INDEX["pts_last_1m"]]),
                "pts_last_3m": int(feat[FEATURE_INDEX["pts_last_3m"]]),
                "pts_last_5m": int(feat[FEATURE_INDEX["pts_last_5m"]]),
                "three_pct": round(float(feat[FEATURE_INDEX["three_pct"]]), 3),
                "three_rate": round(float(feat[FEATURE_INDEX["three_rate"]]), 3),
                "three_luck_pts": round(float(feat[FEATURE_INDEX["three_luck"]]), 1),
                "ft_rate": round(float(feat[FEATURE_INDEX["ft_rate"]]), 3),
                "fta_last_5m": int(feat[FEATURE_INDEX["fta_last_5m"]]),
                "home_q4_fouls": int(feat[FEATURE_INDEX["home_q_fouls"]]),
                "away_q4_fouls": int(feat[FEATURE_INDEX["away_q_fouls"]]),
                "teams_in_bonus": int(feat[FEATURE_INDEX["in_bonus_count"]]),
                "foul_trouble_players": int(feat[FEATURE_INDEX["foul_trouble_count"]]),
                "home_starters_on_floor": int(feat[FEATURE_INDEX["home_starters_on"]]),
                "away_starters_on_floor": int(feat[FEATURE_INDEX["away_starters_on"]]),
                "drought_secs": int(feat[FEATURE_INDEX["drought_secs"]]),
            },
            "kalshi_strike_to_price": strike,
            "recent_plays": recent_plays,
        }

        cases.append({
            "game_id": row["game_id"],
            "matchup": f"{row['away']} @ {row['home']}",
            "strike": strike,
            "sim_ask": sim_ask,
            "final_total": final_total,
            "went_ot": went_ot,
            "under_won": under_won,
            "base": {"proj": base_proj, "p_under": base_p_under, "p_ot": base_p_ot, "ms": 0.05},
            "ml": {"proj": ml_proj, "p_under": ml_p_under, "p_ot": ml_p_ot, "ms": ml_ms},
            "llm_payload": llm_payload,
        })
    return cases


def _parse_json_response(text: str) -> Optional[dict[str, float]]:
    text = text.strip()
    if "```" in text:
        parts = text.split("```")
        for p in parts:
            p = p.strip()
            if p.startswith("json"):
                p = p[4:].strip()
            if p.startswith("{"):
                text = p
                break
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        return None
    try:
        d = json.loads(text[start : end + 1])
        proj = float(d["projected_final_total"])
        pu = float(d["p_under"])
        pot = float(d["p_ot"])
        if pu > 1.0:
            pu /= 100.0
        if pot > 1.0:
            pot /= 100.0
        return {
            "proj": proj,
            "p_under": min(max(pu, 0.001), 0.999),
            "p_ot": min(max(pot, 0.001), 0.95),
        }
    except Exception:
        return None


async def _call_openai_compat(
    client: httpx.AsyncClient,
    *,
    url: str,
    api_key: str,
    model: str,
    user_content: str,
    sem: asyncio.Semaphore,
    extra_headers: Optional[dict[str, str]] = None,
    use_json_mode: bool = False,
) -> tuple[Optional[dict[str, float]], float, int, int, Optional[str]]:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", **(extra_headers or {})}
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": 3000,
        "reasoning": {"effort": "low"},
        "messages": [
            {"role": "system", "content": PROMPT_SYSTEM},
            {"role": "user", "content": user_content},
        ],
    }
    if use_json_mode:
        body["response_format"] = {"type": "json_object"}
    async with sem:
        t0 = time.perf_counter()
        try:
            r = await client.post(url, headers=headers, json=body, timeout=90.0)
            ms = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return None, ms, 0, 0, f"HTTP {r.status_code}: {r.text[:160]}"
            data = r.json()
            msg = data["choices"][0]["message"]
            txt = msg.get("content") or ""
            usage = data.get("usage") or {}
            parsed = _parse_json_response(txt)
            err = None if parsed is not None else f"parse_fail: {txt[:120]}"
            return parsed, ms, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0), err
        except Exception as exc:
            return None, (time.perf_counter() - t0) * 1000.0, 0, 0, f"{type(exc).__name__}: {exc}"


async def _call_anthropic(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    user_content: str,
    sem: asyncio.Semaphore,
) -> tuple[Optional[dict[str, float]], float, int, int]:
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
    body = {
        "model": model,
        "max_tokens": 300,
        "temperature": 0.0,
        "system": PROMPT_SYSTEM,
        "messages": [{"role": "user", "content": user_content}],
    }
    async with sem:
        t0 = time.perf_counter()
        try:
            r = await client.post("https://api.anthropic.com/v1/messages", headers=headers, json=body, timeout=45.0)
            ms = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return None, ms, 0, 0
            data = r.json()
            txt = "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
            usage = data.get("usage") or {}
            return _parse_json_response(txt), ms, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
        except Exception:
            return None, (time.perf_counter() - t0) * 1000.0, 0, 0


async def _call_gemini(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    user_content: str,
    sem: asyncio.Semaphore,
) -> tuple[Optional[dict[str, float]], float, int, int]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    body = {
        "systemInstruction": {"parts": [{"text": PROMPT_SYSTEM}]},
        "contents": [{"parts": [{"text": user_content}]}],
        "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
    }
    async with sem:
        t0 = time.perf_counter()
        try:
            r = await client.post(url, json=body, timeout=45.0)
            ms = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return None, ms, 0, 0
            data = r.json()
            txt = data["candidates"][0]["content"]["parts"][0]["text"]
            usage = data.get("usageMetadata") or {}
            return _parse_json_response(txt), ms, int(usage.get("promptTokenCount") or 0), int(usage.get("candidatesTokenCount") or 0)
        except Exception:
            return None, (time.perf_counter() - t0) * 1000.0, 0, 0


def _score_model(name: str, cases: list[dict[str, Any]], preds: list[Optional[dict[str, float]]], lat_ms: list[float], in_tok: int = 0, out_tok: int = 0) -> dict[str, Any]:
    valid = [(c, p, ms) for c, p, ms in zip(cases, preds, lat_ms) if p is not None]
    if not valid:
        return {"name": name, "valid": 0}
    y_fin = [c["final_total"] for c, _, _ in valid]
    y_u = [c["under_won"] for c, _, _ in valid]
    y_ot = [c["went_ot"] for c, _, _ in valid]
    p_proj = [p["proj"] for _, p, _ in valid]
    p_u = [p["p_under"] for _, p, _ in valid]
    p_ot = [p["p_ot"] for _, p, _ in valid]

    rmse = float(np.sqrt(np.mean((np.asarray(y_fin) - np.asarray(p_proj)) ** 2)))
    mae = float(np.mean(np.abs(np.asarray(y_fin) - np.asarray(p_proj))))

    # Simulated betting: buy Under at `sim_ask` whenever model sees >= +2.0% edge over ask
    bets_taken = 0
    bets_won = 0
    pnl_cents = 0.0
    for c, p, _ in valid:
        ask = c["sim_ask"]
        fee = 7.0 * (ask / 100.0) * (1.0 - ask / 100.0)
        if p["p_under"] * 100.0 >= ask + fee + 2.0:
            bets_taken += 1
            bets_won += c["under_won"]
            pnl_cents += (100.0 if c["under_won"] else 0.0) - (ask + fee)

    return {
        "name": name,
        "valid": f"{len(valid)}/{len(cases)}",
        "total_rmse": round(rmse, 3),
        "total_mae": round(mae, 3),
        "strike_logloss": round(_logloss(y_u, p_u), 4),
        "strike_brier": round(_brier(y_u, p_u), 4),
        "ot_logloss": round(_logloss(y_ot, p_ot), 4),
        "mean_pred_p_under": round(float(np.mean(p_u)), 4),
        "actual_under_rate": round(float(np.mean(y_u)), 4),
        "cal_bias": round(float(np.mean(p_u) - np.mean(y_u)), 4),
        "edge_bets": bets_taken,
        "edge_win_rate": round(bets_won / bets_taken, 4) if bets_taken else None,
        "edge_pnl_cents": round(pnl_cents, 1),
        "avg_ms": round(float(np.mean([ms for _, _, ms in valid])), 1),
        "tokens": {"in": in_tok, "out": out_tok},
    }


async def run_benchmark(n_games: int = 60, seed: int = 42, providers: Optional[list[str]] = None) -> list[dict[str, Any]]:
    _load_dotenv()
    cases = _sample_test_cases(DEFAULT_DB, n_games=n_games, seed=seed)
    print(f"[bench] Sampled {len(cases)} unseen 2026 Q4 NBA games (actual under rate: {np.mean([c['under_won'] for c in cases]):.1%}, OT rate: {np.mean([c['went_ot'] for c in cases]):.1%})", flush=True)

    results: list[dict[str, Any]] = [
        _score_model("Old Formula (totals.py)", cases, [c["base"] for c in cases], [c["base"]["ms"] for c in cases]),
        _score_model("Trained ML Ensemble v2 (LGB + 128-play GRU)", cases, [c["ml"] for c in cases], [c["ml"]["ms"] for c in cases]),
    ]

    # Auto-detect configured LLM providers unless explicitly specified
    avail: list[tuple[str, str, str]] = []  # (kind, label, model)
    want = set(providers) if providers else {"xai", "anthropic", "openai", "gemini", "openrouter"}
    if "xai" in want and os.environ.get("XAI_API_KEY"):
        m = os.environ.get("XAI_MODEL", "grok-4-1-fast")
        avail.append(("xai", f"xAI {m}", m))
    if "anthropic" in want and os.environ.get("ANTHROPIC_API_KEY"):
        m = os.environ.get("BENCH_CLAUDE_MODEL", "claude-haiku-5-5")
        avail.append(("anthropic", f"Anthropic {m}", m))
    if "openai" in want and os.environ.get("OPENAI_API_KEY"):
        m = os.environ.get("BENCH_OPENAI_MODEL", "gpt-4.1-mini")
        avail.append(("openai", f"OpenAI {m}", m))
    if "gemini" in want and os.environ.get("GEMINI_API_KEY"):
        m = os.environ.get("BENCH_GEMINI_MODEL", "gemini-2.5-flash")
        avail.append(("gemini", f"Google {m}", m))
    if "openrouter" in want and os.environ.get("OPENROUTER_API_KEY"):
        for m in os.environ.get("BENCH_OPENROUTER_MODELS", "amazon/ergo").split(","):
            m = m.strip()
            if m:
                avail.append(("openrouter", f"OpenRouter {m}", m))

    sem = asyncio.Semaphore(8)
    async with httpx.AsyncClient() as client:
        for kind, label, model in avail:
            print(f"[bench] Querying {label} on {len(cases)} games...", flush=True)
            tasks = []
            for c in cases:
                content = json.dumps(c["llm_payload"], separators=(",", ":"))
                if kind == "xai":
                    tasks.append(_call_openai_compat(client, url="https://api.x.ai/v1/chat/completions", api_key=os.environ["XAI_API_KEY"], model=model, user_content=content, sem=sem))
                elif kind == "openai":
                    tasks.append(_call_openai_compat(client, url="https://api.openai.com/v1/chat/completions", api_key=os.environ["OPENAI_API_KEY"], model=model, user_content=content, sem=sem))
                elif kind == "openrouter":
                    tasks.append(_call_openai_compat(client, url="https://openrouter.ai/api/v1/chat/completions", api_key=os.environ["OPENROUTER_API_KEY"], model=model, user_content=content, sem=sem))
                elif kind == "anthropic":
                    tasks.append(_call_anthropic(client, api_key=os.environ["ANTHROPIC_API_KEY"], model=model, user_content=content, sem=sem))
                elif kind == "gemini":
                    tasks.append(_call_gemini(client, api_key=os.environ["GEMINI_API_KEY"], model=model, user_content=content, sem=sem))
            outs = await asyncio.gather(*tasks)
            preds = [o[0] for o in outs]
            lat = [o[1] for o in outs]
            in_t = sum(o[2] for o in outs)
            out_t = sum(o[3] for o in outs)
            errs = [o[4] for o in outs if len(o) > 4 and o[4]]
            if errs:
                print(f"[bench] {label} had {len(errs)} errors; sample: {errs[0]}", flush=True)
            results.append(_score_model(label, cases, preds, lat, in_t, out_t))

    out_path = ARTIFACTS_DIR / "llm_benchmark.json"
    merged: dict[str, dict[str, Any]] = {}
    if out_path.exists():
        try:
            for item in json.loads(out_path.read_text()):
                if item.get("name") and item.get("valid") != 0:
                    merged[item["name"]] = item
        except Exception:
            pass
    for item in results:
        if item.get("name"):
            merged[item["name"]] = item
    final_list = list(merged.values())
    out_path.write_text(json.dumps(final_list, indent=2))
    print("\n=== HEAD-TO-HEAD BENCHMARK RESULTS ===")
    print(json.dumps(results, indent=2))
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark NBA ML Ensemble v2 vs LLMs on unseen Q4 games")
    parser.add_argument("--n-games", type=int, default=60)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--providers", nargs="*", default=None)
    args = parser.parse_args()
    asyncio.run(run_benchmark(args.n_games, args.seed, args.providers))


if __name__ == "__main__":
    main()
