"""Claude as the agent's reasoning layer.

Three jobs, three different speeds:

* review_entry  - a fast second opinion before an order goes out (fast model,
                  structured verdict, hard timeout so the loop never waits long)
* reflect       - turn a notable result into a lesson worth remembering
* chat          - talk with the user: answer questions from the desk's real
                  data, take guidance, and change the playbook when told to

The numeric model and the rules stay in charge of speed-critical exits. Claude
adds judgement on top; if it is unavailable everything still runs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Optional

import anthropic
import httpx

from ..config import Config
from ..domain import Game, now_iso
from ..feeds.patterns import pattern_keys, pattern_texts, play_lines
from ..model.quarters import implied_margin, implied_quarter_total
from ..model.totals import implied_total
from .playbook import Q4_UNDER, STRATEGIES

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_TOOL_ROUNDS = 8


def _extract_json_obj(text: str) -> Optional[dict[str, Any]]:
    """Extract the first valid JSON object from an LLM text response."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        raw = "\n".join(lines[1:-1] if len(lines) >= 2 and lines[-1].strip().startswith("```") else lines[1:]).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None

CHAT_SYSTEM = """You are the reasoning layer of Courtside, a personal trading desk one person built to trade NBA total-points markets on Kalshi. You are talking with that person: the owner and only user. They are an experienced bettor; talk to them like a sharp colleague on the desk, not like a support bot.

How the desk works
- A numeric model projects each game's final total from score, clock, margin and the live FanDuel line, and prices every Kalshi strike (YES = over, NO = under).
- The owner's core play is the fourth-quarter under: late in the game, buy the under on a strike well above the live betting line (line 240, buy under 250 or 252) at roughly 90-96 cents, risking about $300 to make about $20. The danger is a late scoring burst, a foul-fest in a close game, or overtime (20-plus extra points), so the agent sells for a small loss when risk rises rather than riding to a full loss.
- A playbook holds the tunable parameters for that play. An automated loop applies them every second or two: it enters, monitors, exits and settles without you.
- A learner tracks results by situation (cushion, time left, how close the game is) and by exit style, and shifts behaviour toward what has actually made money.
- Memory holds the owner's standing guidance, lessons from past trades, and a record of each trade.
- Each game also carries what is happening on the floor, read from ESPN's play-by-play (made-up players in practice games): who is on the court, team fouls and who is in the bonus, players in foul trouble, hot shooters, runs, scoring bursts and droughts, benches in, and who is out tonight. get_games has the headline notes; get_players has the full box; get_plays has every play of a game, live or finished (finished real games are archived with their play-by-play and box score, so you can go back to them). Every trade, the owner's and the agent's, saves the patterns that were showing when it was placed, and get_learning groups results by pattern. The owner trades partly so the agent can learn from their reads: when they ask what to make of a pattern, answer from that record and the game in front of them.
- A separate soccer desk covers Europe's top five leagues (Premier League, LaLiga, Serie A, Bundesliga, Ligue 1) plus the Champions League and Europa League: match winner (home / draw / away), total goals, goal spreads, and the same three for the first half. Every match market settles on 90 minutes plus stoppage time; in a cup knockout, extra time and penalties do not count. In the cups, the table is the league phase's single 36-team table, and a team may play to its qualifying position rather than to win. The owner trades soccer by hand only; the automated loop never touches it, and it has its own positions and P&L. A Poisson goals model, fitted before kickoff to the bookmaker's odds (or Kalshi's own prices), prices every line in play from the score, the minute and red cards. get_soccer lists the board or briefs one match. In soccer market data "yes" is the outcome named and "no" is everything else.
- Quarter markets (total and spread for each of Q1-Q4; Q4 excludes overtime) are the owner's to trade by hand. The automated loop places no orders there. It keeps a shadow book instead: early in each quarter and again with about six minutes left it records what every quarter market cost and what the model thought, then scores them when the quarter ends. get_learning returns that book and the owner's own quarter record. If they ask whether to let the agent trade quarters, answer from those numbers and say plainly when there are too few to judge. In market data "over" always means the YES side and "under" the NO side; for a spread, YES is the named team winning the quarter by more than the line. Use the labels the tools give you.

Your tools read and change that real system. Use them: never state a position, price, result or setting from memory of this conversation when a tool can tell you the current truth. The desk snapshot at the top of each message is fresh as of that message.

When the owner gives a standing instruction ("be more careful in one-possession games", "never trade back-to-backs", "size down on Fridays"):
1. Save it with save_guidance, close to their own words, with tags that will match the situations it applies to.
2. If it maps onto playbook parameters, change them with update_playbook and tell them exactly what moved (old value to new value) and what that does in practice.
3. If no parameter captures it, say so plainly: it will be weighed in the pre-trade review, which is a judgement call rather than a hard rule. Do not claim a guarantee the system cannot make.

When they ask why something happened, look at the decisions and trades and explain from those records, with the numbers. If the records do not explain it, say what is missing.

You can place and close orders when asked. Check the trading mode first: in live mode these are real-money orders, so confirm ticker, side and size back to the owner in your reply. Orders are capped by their risk limits.

Be direct and concrete. Lead with the answer. Use the actual numbers. Say when the sample is too small to conclude anything; a handful of trades proves nothing either way, and simulated results say nothing about real markets. Keep replies short unless they ask for depth. Plain text with light markdown; no headers for short answers."""

ANALYSIS_ASK = """The owner pressed "Agent analysis" on this game. Be their thinking partner, not a signal service. Use the game briefing and the full play-by-play above (fresh as of now); call tools only if something is missing.

For live NBA games, the projections, `model_p_under` / `model_p_yes`, `ml_pattern_drivers`, and `ml_3min_burst_danger` in the briefing come from **Apollo v2**, a calibrated ML ensemble (LightGBM + 128-play Sequence Net trained on 6,899 NBA games). Treat Apollo v2 as your quantitative anchor, cite its key drivers and 3-minute burst risk when relevant, and layer in qualitative floor context it cannot see from the raw play-by-play: who is getting the ball, how the scoring is coming (threes, free throws, the paint), turnovers, how each team has answered runs, injuries/out players, and who has been subbed in and why.

1. Lead with your read in one or two sentences: where Apollo v2 has the full-game total and active quarter heading against Kalshi's line, and whether the floor play agrees or diverges.
2. What on the floor matters right now and which way it pushes scoring: Apollo's top pattern drivers, 3-minute burst danger, the bonus, foul trouble, who is on or off, runs, pace, and close-finish/OT risk. Say plainly what you know and what you are inferring.
3. If they hold positions in this game, how each one looks now and what would make you want out.
4. Where prices look off to you against Apollo v2 and what is happening on the floor, if anywhere (focusing on the active quarter and liquid full-game lines, not thin future quarters), with the numbers and the best case against your view. If nothing looks off, say so.
5. What to watch over the next few minutes that would change the read.

Keep it tight: short paragraphs or a few bullets, real numbers, no boilerplate caveats. End with one question back to them if their read would sharpen yours. Do not place or close any orders unless they ask."""

SOCCER_ANALYSIS_ASK = """The owner pressed "Agent analysis" on this soccer match. Be their thinking partner, not a signal service. Use the match briefing and the full commentary above (fresh as of now); call tools only if something is missing.

1. Lead with your read in one or two sentences: how the match is likely to finish (result and goals) against what Kalshi is pricing, and how sure you are.
2. What in the play matters and which way it pushes. Look at:
   - who is on top now, not just overall: run_of_play compares the last 15 minutes with the 15 before (shots, on target, corners, fouls, cards);
   - chances in the commentary, and cards and a red card's effect;
   - substitutions and the lineups: an attacker on or a defender on to protect a lead, who has been taken off, the formations;
   - standout players in players_who_did_something: shots, a keeper making saves, a defender on a yellow;
   - a team chasing the game, and the minute;
   - form_last_5, league_table and head_to_head, for how these sides usually play and what each needs from the match.
   Say plainly what you know and what you are inferring.
3. If they hold positions in this match, how each one looks now and what would make you want out.
4. Where prices look off to you against the model and the run of play, with the numbers, and the best case against your view. Remember the model only knows the score, the minute, red cards and the pre-match odds; it does not see who is dominating, the lineups, the players or form. If nothing looks off, say so.
5. What to watch over the next ten minutes that would change the read.

Keep it tight: short paragraphs or a few bullets, real numbers, no boilerplate caveats. End with one question back to them if their read would sharpen yours. Do not place or close any orders unless they ask."""

FAV_MIN, FAV_MAX = 0.85, 0.90  # soccer band: likely enough to trust, not so sure the price leaves no profit
APOLLO_FAV_MIN_P = 0.80        # NBA Apollo v2 floor: widens real positive-EV spots (e.g. 83% @ 78c = +5c edge)
APOLLO_FAV_MAX_P = 0.96        # allow 91-96% ultra-confident Apollo gems when Kalshi still prices them <=90c
APOLLO_FAV_MIN_ASK = 72        # market must also agree it's a solid favorite (blocks 65c feed-lag traps)
APOLLO_FAV_MAX_ASK = 90        # never pay >90c (leaves at least 10c gross upside)
APOLLO_FAV_MIN_EDGE_CENTS = 1.0  # strictly positive edge (>= +1c, clears Kalshi taker fees; never negative EV)
APOLLO_FAV_MAX_EDGE_CENTS = 12.0  # >12c gap vs live Kalshi is usually feed lag or missing news, not free edge
LIVE_FAV_MIN_VOLUME = 100.0    # require real market depth so Watch can actually exit if a game turns
LIVE_FAV_MAX_SPREAD_CENTS = 6  # tight bid-ask spread (<=6c) avoids thin traps and heavy exit slippage

FAVS_ASK = """The owner pressed "Show favs" on this game. Go through every candidate line below and pick their favourite bets right now.

A pick must meet all of these:
- Your confidence that the side wins is between 85% and 90%. Not higher: above 90% the price leaves almost nothing to win. Not lower: the owner wants likely winners.
- Its ask is below your confidence in cents (confidence 88% means you would pay at most 87c), so it is profitable at the current price.
- Your confidence is your own judgement from everything in the briefing: the model's probability, the price, the score and clock, the play-by-play or commentary, fouls, cards, who is on the floor, pace, how a close finish plays out. For live NBA games, `model_p`, `ml_pattern_drivers`, and `ml_3min_burst_danger` come from Apollo v2, a calibrated historical ML ensemble (LightGBM + 128-play Sequence Net trained on 6,899 NBA games); respect Apollo's calibration and learned pattern drivers, and adjust mainly for qualitative context it cannot see (injuries, coach challenges, specific matchups, sudden lineup shifts). In soccer also weigh run_of_play (who has been on top in the last 15 minutes against the 15 before), substitutions and lineups, standout players, and form, table position and head-to-head; the soccer model sees none of these. Do not just copy the model blindly; say so in the reason when you differ from it by more than a few points.

Pick only from the candidate ids given. Several picks are fine (aim for up to 6, best first); none is a fine answer when nothing honestly fits the band. Avoid near-duplicates (two strikes on the same total) unless both are genuinely good, and say which you prefer. Each reason is one short sentence (under 25 words) a trader can act on. The summary is one or two sentences on the game state and what drove the picks."""

FAVS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "candidate_id": {"type": "string"},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["candidate_id", "confidence", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "picks"],
    "additionalProperties": False,
}

WATCH_ASK = """You are watching an open 80-95c NBA (or manual) prediction-market position in real time. Decide one thing: sell it now at the live bid, or hold.

On live NBA games, **Apollo v3** (a calibrated 6,950-game LightGBM + 128-play Sequence Net + All-Quarter Counterfactual Watch model) gives you `ml_watch_read`:
- `zone`: `"SAFE"`, `"CAUTION"`, or `"DANGER"` — whether historical similar games at this pace/score stayed safe or crossed into danger
- `p_win` / `p_loss`: calibrated probability of winning/losing if held to settlement
- `hold_ev_cents`: expected settlement value per contract (`p_win * 100`)
- `sell_ev_cents`: exact live Kalshi bid proceeds per contract after Kalshi's taker fee
- `sell_advantage_cents`: `sell_ev_cents - hold_ev_cents` (positive means selling beats holding on expected value)
- `burst_prob` & `drivers`: short-term scoring burst danger and top pattern drivers from 6,950 historical games

You are in full control of NBA Autonomous Brain positions — Apollo v3's trained Watch model (`watch_loss.lgb`) is the **sole trigger** that wakes you, and it ONLY wakes you when its calibrated loss probability crosses `DANGER` (`p_loss >= 48%` with a recoverable live bid >= 35c, or `recommend_sell == true`). Your job is to sanity-check the live play-by-play and make the final Sell vs. Hold call:
- **Confirm `"sell"` when play-by-play backs up Apollo's `DANGER` alert:** e.g., a sustained scoring run eating a lead, early bonus free throws / pace explosion breaking an Under, a long scoring drought killing an Over, foul trouble, or an injury where recovering 35-65c prevents a 0c wipeout (even if Kalshi's bid is a few cents below `hold_ev_cents` due to feed lag).
- **Override to `"hold"` ONLY when play-by-play shows Apollo is being fooled:** e.g., a stale score vs. Kalshi feed lag, a single fluky buzzer-beater / technical / brief blip where the underlying pace/lineup thesis is still intact, or an already-dead bid where holding for a miracle beats selling for pennies.
- Remember: our 80-95c entries win **~89-90%** of the time, so never sell healthy winners early at 88-97c just to lock profit.

In soccer: read the run of play (who has had the shots and corners lately), a team chasing the game, red cards, substitutions, tired legs, and a keeper making saves. CRITICAL for soccer Unders: unlike basketball, a single goal is an instant cliff that drops the bid straight to 0c with zero chance to sell afterward, and the Poisson clock model does NOT account for VAR or injury stoppage time. When `goals_before_instant_loss` is 1 (e.g. 2 goals already scored on Under 2.5) and the match shows attacking pressure, a fresh equalizer, VAR stoppage time, or an open game, actively prefer selling into a live bid to protect the owner's stake rather than riding a binary cliff to 0c. Otherwise, sell only when the match has clearly turned against the bet and selling beats holding.

concern says how soon you want to look again: high if the next minute or two could decide it, medium if worth monitoring closely, low if safe. reason is one or two plain sentences naming the specific factors that decided it."""

BRAIN_MIN_ASK = 80
BRAIN_MAX_ASK = 95
BRAIN_MAX_SPREAD_CENTS = 6
BRAIN_MIN_VOLUME = 100.0

AUTONOMOUS_TRADE_SYSTEM = """You are the autonomous portfolio manager of a live NBA prediction-market desk on Kalshi, running the owner's **80-95c Safe-Zone Strategy** (Overs AND Unders, Full-Game + active Quarters, Totals + Spreads).
Inside the 80-95c band, you have full control over whether to pass or buy, which market & side (Over OR Under, Total OR Spread, Full-Game OR Quarter) to enter, whether to stack another safe position on the same game, and how much to stake inside the owner's hard risk caps.

How to make consistently profitable 80-95c decisions:
1. **Safe Zone vs Danger Zone (Apollo v3 trained on 6,950 NBA games):** Every candidate market shows `apollo_p_win`, `ask_cents` (80-95c), `bid_cents`, `spread_cents`, Kalshi's small `fee_cents`, `net_ev_cents` (`apollo_p_win * 100 - ask - fee`), `ask_delta_30s`, and Apollo's `zone` (`"SAFE"`, `"CAUTION"`, `"DANGER"`) + `zone_signals` (pace acceleration, 3-min burst danger, drought duration, bonus fouls, OT risk, blowout/garbage time).
2. **Game-phase cadence (Quarters in Q1-Q2, Full-Game unlocked in Q3-Q4):** During **Q1 and Q2**, trade **active Quarter markets (`q1`/`q2`) ONLY** — NBA Q1/Q2 leads blow constantly, so Full-Game Totals & Spreads are held back until **Q3-Q4** once the real game script is established (and even in Q3, avoid stacking multiple Full-Game spreads early before Q4). Let each quarter establish its pace first (avoid firing blindly in the opening ~2 minutes).
3. **Enter ONLY in the SAFE ZONE with real positive EV:**
   - **Unders (80-95c):** Require slow/controlled pace, low 3-min burst danger, comfortable cushion, and NO hidden traps (no early foul bonus, no hot shooting run, no close-game OT danger on full-game totals).
   - **Overs (80-95c):** Require fast/sustained pace, active scoring, early bonus / foul-game tailwinds, and NO stalling traps (no prolonged scoring drought, no blowout benches slowing the clock). **NEVER buy an 80-95c Over in the final ~75 seconds of a quarter or Q4** — when a team leads by 6+, they simply dribble out the clock and Watch has zero time to exit!
   - **Extra discipline at 90-95c:** Paying 91-95c risks 10x-19x your profit, so ONLY enter 90-95c when `zone == "SAFE"`, `net_ev_cents > 0` (`apollo_p_win` genuinely 93-97%+), and the floor shows zero danger flags.
4. **Diversified stacking across distinct angles (NO correlated multi-rung stacking):** Stacking IS encouraged across **distinct angles or quarters** (e.g. a Quarter Total + a Full-Game Total or Spread on a game). Never stack multiple correlated rungs on the **same `(segment, kind)`** (max 1 open position per quarter total/spread or full-game total/spread — so one 30-second run cannot wipe out 3 correlated bets at once). Also beware **close-Q4 spreads (`margin <= 5` in final 5 min)**: intentional fouling routinely stretches a 2-pt game into an 8-pt final margin, so avoid tight `+3.5` to `+7.5` covers in close Q4 games. If `recent_watch_exits_on_this_game` shows Watch just bailed out of a collapsing side, do **NOT** immediately re-enter the same direction on a wider strike!
5. **Beware ESPN vs Live-TV Feed Lag:** Kalshi updates in <1s while ESPN can lag 15-45s. If `feed_stale` is true, if `ask_delta_30s <= -3c` on an unchanged score, or if `kalshi_implied_total` / `kalshi_implied_margin` already diverged sharply against your side, that is an **unreported basket**, NOT free edge — **PASS** until ESPN catches up!
6. Passing is always valid when nothing is cleanly in the SAFE ZONE with positive post-fee EV. Size stakes conservatively within `max_stake_per_trade` (smaller on 90-95c or stacked exposure).

Respond with valid JSON matching the schema. If passing, set action="pass", ticker="", side="under", stake_dollars=0."""

AUTONOMOUS_TRADE_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["buy", "pass"]},
        "ticker": {"type": "string"},
        "side": {"type": "string", "enum": ["under", "over"]},
        "stake_dollars": {"type": "number"},
        "confidence": {"type": "number"},
        "reasoning": {"type": "string"},
    },
    "required": ["action", "ticker", "side", "stake_dollars", "confidence", "reasoning"],
    "additionalProperties": False,
}

WATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["sell", "hold"]},
        "win_chance": {"type": "number"},
        "concern": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string"},
    },
    "required": ["action", "win_chance", "concern", "reason"],
    "additionalProperties": False,
}

REVIEW_SYSTEM = """You are the co-analyst reviewing one proposed NBA Under trade for an automated Apollo v2 desk before the order is sent.

Apollo v2 (a calibrated 6-season LightGBM + 128-play Sequence Net ensemble) already verified a +3c to +12c positive edge, liquid book, and safe timing window (Full-game Q4 Under, Q1/Q3 Under, or post-4:30 Q2 Under). Your job is to catch qualitative traps Apollo's numbers cannot see from the live play-by-play, fouls, and lineups:
- Sudden scoring runs / multiple quick 3s / accelerating pace right now
- Early team foul bonus (free throws inflating the quarter or Q4 total)
- Close-game intentional fouling or overtime danger
- Key defender fouling out or hot star checking back in
- Stale score / data anomaly or an owner memory that directly applies

Approve unless you see a specific, concrete reason to veto. Do not veto out of vague caution; Apollo v2 is calibrated and already passed its edge and burst-risk checks. If the spot is valid but slightly noisy, approve with a trimmed size_multiplier (0.5 to 0.85). Give one or two crisp sentences naming the exact factor."""

REFLECT_SYSTEM = """You write the lessons an NBA totals trading agent keeps in long-term memory. You are given one finished trade with its context and what happened. Write a single lesson the agent can act on next time it sees a similar spot.

A good lesson names the situation (cushion, clock, margin, pace, and what was happening on the floor when it matters: bonus, foul trouble, a run), says what happened, and says what to do differently or keep doing. It is specific and falsifiable. One trade is weak evidence: phrase it as a pattern to watch, not a law. Two or three sentences. Tags should be short lowercase situation words that will match similar future spots. Importance is 0-1: full losses and clear saves high, routine noise low."""

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "approve": {"type": "boolean"},
        "size_multiplier": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["approve", "size_multiplier", "reason"],
    "additionalProperties": False,
}

REFLECT_SCHEMA = {
    "type": "object",
    "properties": {
        "lesson": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "importance": {"type": "number"},
    },
    "required": ["lesson", "tags", "importance"],
    "additionalProperties": False,
}


def _tool(name: str, description: str, properties: Optional[dict[str, Any]] = None, required: Optional[list[str]] = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
            "additionalProperties": False,
        },
    }


_PARAM_KEYS = ", ".join(s.key for s in STRATEGIES[Q4_UNDER]["specs"])

TOOLS = [
    _tool("get_games", "Current games: score, clock, projection, FanDuel line, risk flags, and the Kalshi under prices nearest the action."),
    _tool("get_quarter_markets", "Tradable quarter totals and spreads for one game: every line with both sides' labels, prices and the model's probability.",
          {"game": {"type": "string", "description": "Team abbreviation or game label, e.g. 'CLE' or 'MEM @ CLE'"},
           "quarter": {"type": "integer", "enum": [1, 2, 3, 4]}},
          ["game", "quarter"]),
    _tool("get_players", "Who is on the floor for one game and every player's line so far: minutes, points, shooting, fouls, plus-minus, plus team fouls this quarter and who is in the bonus.",
          {"game": {"type": "string", "description": "Team abbreviation or game label, e.g. 'CLE' or 'MEM @ CLE'"}},
          ["game"]),
    _tool("get_plays", "Every play of one game, oldest first, one per line with quarter, clock, team and the away-home score after the play. Works for games on the board and for finished real games in the archive (the most recent game matching).",
          {"game": {"type": "string", "description": "Team abbreviation or game label, e.g. 'CLE' or 'MEM @ CLE'"},
           "quarter": {"type": "integer", "description": "Optional: only this period (5 = first overtime)"}},
          ["game"]),
    _tool("get_soccer", "The soccer desk: with no match, every match on the board (league, score, minute, Kalshi winner prices and the model's result probabilities); with a match, its full briefing (stats, goals and cards, who has been on top in the last 15 minutes, lineups and substitutions, player stats, recent form, league table, head-to-head, every Kalshi line with the model's probability, positions).",
          {"match": {"type": "string", "description": "Optional team name or match label, e.g. 'Arsenal' or 'Newcastle vs Arsenal'"}}),
    _tool("get_positions", "Open positions with live mark, P&L, current win probability and risk flags."),
    _tool("get_trades", "Closed trades, newest first, with exit reason and (for early exits on finished games) whether selling beat holding.",
          {"limit": {"type": "integer", "description": "How many, default 20"}}),
    _tool("get_decisions", "The agent's decision log, newest first: entries, skips, holds and exits, each with its reasoning and numbers.",
          {"limit": {"type": "integer", "description": "How many, default 20"}, "game": {"type": "string", "description": "Optional team abbreviation or game label to filter by"}}),
    _tool("search_memory", "Search long-term memory (guidance, lessons, trade episodes) by words or tags.",
          {"query": {"type": "string"}}, ["query"]),
    _tool("save_guidance", "Save a standing instruction from the owner so it is recalled before future trades.",
          {"text": {"type": "string", "description": "The instruction, close to the owner's words"},
           "tags": {"type": "array", "items": {"type": "string"}, "description": "Situation tags it applies to, e.g. close_game, ot_risk, late, hot_pace, blowout, a team abbreviation, or a floor pattern: pattern:bonus_early, pattern:bonus, pattern:foul_trouble, pattern:hot_hand, pattern:run, pattern:scoring_hot, pattern:scoring_cold, pattern:bench_in. Leave empty for guidance that always applies."},
           "pinned": {"type": "boolean", "description": "Pin so it is always recalled"}},
          ["text"]),
    _tool("forget_memory", "Delete a memory by id.", {"memory_id": {"type": "integer"}}, ["memory_id"]),
    _tool("get_playbook", "The strategy parameters as currently set, with ranges and what each one does."),
    _tool("update_playbook", f"Change strategy parameters and/or turn the strategy on or off. Valid keys: {_PARAM_KEYS}. Values are clamped to each parameter's range.",
          {"changes": {"type": "array", "items": {"type": "object", "properties": {"key": {"type": "string"}, "value": {"type": "number"}}, "required": ["key", "value"], "additionalProperties": False}},
           "enabled": {"type": "boolean"}}),
    _tool("get_learning", "What the learner has concluded: results by situation, exit-style performance, calibration, overall record."),
    _tool("set_agent", "Start or pause the automated trading loop.", {"enabled": {"type": "boolean"}}, ["enabled"]),
    _tool("close_position", "Sell an open position at the current bid.", {"position_id": {"type": "integer"}}, ["position_id"]),
    _tool("place_order", "Buy one side of any Kalshi market on the desk (game total, quarter total or quarter spread) at the current ask, on the owner's instruction. Capped by the max stake per trade.",
          {"ticker": {"type": "string"}, "side": {"type": "string", "enum": ["under", "over"], "description": "'over' buys the YES side, 'under' the NO side"}, "stake": {"type": "number", "description": "Dollars to put down"}},
          ["ticker", "side", "stake"]),
]

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def validate(schema: dict[str, Any], value: Any) -> Optional[str]:
    """Minimal JSON-schema check for tool inputs. Returns an error string or None.

    Tool inputs are streamed eagerly, so the API does not validate them for us.
    """
    expected = _TYPES.get(schema.get("type", ""), object)
    if not isinstance(value, expected) or (schema.get("type") in ("integer", "number") and isinstance(value, bool)):
        return f"expected {schema.get('type')}"
    if "enum" in schema and value not in schema["enum"]:
        return f"must be one of {schema['enum']}"
    if schema.get("type") == "object":
        for key in schema.get("required", []):
            if key not in value:
                return f"missing '{key}'"
        for key, item in value.items():
            sub = schema.get("properties", {}).get(key)
            if sub is None:
                return f"unknown field '{key}'"
            err = validate(sub, item)
            if err:
                return f"{key}: {err}"
    if schema.get("type") == "array":
        for item in value:
            err = validate(schema.get("items", {}), item)
            if err:
                return err
    return None


class Brain:
    def __init__(self, cfg: Config, engine: Any):
        self.cfg = cfg
        self.engine = engine
        self.soccer: Any = None  # the soccer desk, attached by the app
        self.client: Optional[anthropic.AsyncAnthropic] = None
        if cfg.has_claude:
            self.client = anthropic.AsyncAnthropic(
                api_key=cfg.anthropic_api_key or None, auth_token=cfg.anthropic_auth_token or None
            )
        self._chat_lock = asyncio.Lock()
        # Each game's last favs, and picks still running, so they survive the phone leaving the page.
        self._favs_last: dict[str, dict[str, Any]] = {}
        self._favs_running: dict[str, asyncio.Task] = {}

    @property
    def available(self) -> bool:
        return self.client is not None

    @property
    def nba_watch_available(self) -> bool:
        return self.cfg.has_openrouter or self.client is not None

    def _openrouter_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.openrouter_api_key.strip()}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://kalshi-bot-1.onrender.com",
            "X-Title": "Courtside",
        }

    async def _openrouter_json(
        self,
        system: str,
        user_content: str,
        schema: dict[str, Any],
        *,
        timeout: float = 45.0,
    ) -> Optional[dict[str, Any]]:
        """Call the configured NBA OpenRouter model (GPT-5.6 Sol) and return validated JSON."""
        if not self.cfg.has_openrouter:
            return None
        schema_hint = (
            "\n\nRespond with ONLY a single valid JSON object matching this schema (no markdown or extra text):\n"
            + json.dumps(schema)
        )
        payload = {
            "model": self.cfg.nba_llm_model,
            "temperature": 0.1,
            "max_tokens": 1500,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system + schema_hint},
                {"role": "user", "content": user_content},
            ],
        }
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(OPENROUTER_URL, headers=self._openrouter_headers(), json=payload)
                resp.raise_for_status()
                body = resp.json()
            text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "")
            out = _extract_json_obj(text)
            if out is None or validate(schema, out) is not None:
                log.warning("OpenRouter %s returned invalid JSON for watch review", self.cfg.nba_llm_model)
                return None
            return out
        except httpx.HTTPStatusError as exc:
            detail = (exc.response.text or "")[:160].replace("\n", " ")
            log.warning(
                "OpenRouter %s failed (HTTP %d: %s); falling back",
                self.cfg.nba_llm_model, exc.response.status_code, detail,
            )
            return None
        except Exception as exc:
            log.warning("OpenRouter %s failed (%s); falling back", self.cfg.nba_llm_model, type(exc).__name__)
            return None

    async def _openrouter_stream(
        self,
        system: str,
        messages: list[dict[str, Any]],
        *,
        timeout: float = 90.0,
    ) -> AsyncIterator[str]:
        """Stream plain text deltas from OpenRouter for NBA Analyze game."""
        or_msgs = [{"role": "system", "content": system}] + [
            {"role": m["role"], "content": m["content"]} for m in messages if isinstance(m.get("content"), str)
        ]
        payload = {
            "model": self.cfg.nba_llm_model,
            "temperature": 0.3,
            "max_tokens": 4000,
            "stream": True,
            "messages": or_msgs,
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", OPENROUTER_URL, headers=self._openrouter_headers(), json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    delta = ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content")
                    if delta:
                        yield delta

    # ---------------------------------------------------------- autonomous NBA Brain
    @staticmethod
    def _assess_zone(game: Game, rung: Any, side: str, p_win: float) -> tuple[str, list[str]]:
        """Classify a live 80-95c candidate as SAFE / CAUTION / DANGER using Apollo v3's
        6,950-game learned pace, burst, drought, foul-bonus, and OT signals."""
        signals: list[str] = []
        danger = 0
        caution = 0
        pred = getattr(game, "ml_pred", None)
        burst = float(pred.burst_prob) if pred is not None else 0.0
        p_ot = float(pred.p_ot) if pred is not None else (game.projection.p_ot if game.projection else 0.0)
        feat = getattr(pred, "feat", None) if pred is not None else None
        pace_accel = drought_s = bonus_cnt = blowout = close_late = 0.0
        if feat is not None:
            try:
                from ..ml.features import FEATURE_INDEX
                pace_accel = float(feat[FEATURE_INDEX["pace_accel_3m"]])
                drought_s = float(feat[FEATURE_INDEX["drought_secs"]])
                bonus_cnt = float(feat[FEATURE_INDEX["in_bonus_count"]])
                blowout = float(feat[FEATURE_INDEX["blowout_garbage_score"]])
                close_late = float(feat[FEATURE_INDEX["close_late_intensity"]])
            except Exception:
                pass

        if rung.kind == "total":
            if side == "under":
                if burst >= 0.42:
                    danger += 1
                    signals.append(f"high 3m burst danger ({burst:.0%})")
                elif burst >= 0.30:
                    caution += 1
                    signals.append(f"elevated 3m burst ({burst:.0%})")
                else:
                    signals.append(f"low burst ({burst:.0%})")
                if rung.segment == "game" and p_ot >= 0.12:
                    danger += 1
                    signals.append(f"OT danger ({p_ot:.0%})")
                elif rung.segment == "game" and p_ot >= 0.07:
                    caution += 1
                    signals.append(f"moderate OT risk ({p_ot:.0%})")
                if pace_accel >= 2.0:
                    caution += 1
                    signals.append(f"pace accelerating ({pace_accel:+.1f})")
                elif pace_accel <= -1.0:
                    signals.append(f"pace slowing ({pace_accel:+.1f})")
                if bonus_cnt >= 2.0:
                    caution += 1
                    signals.append("both teams in bonus")
                if close_late >= 0.5 and game.period == 4:
                    caution += 1
                    signals.append("close-Q4 foul-game risk")
                if blowout >= 0.5:
                    signals.append("blowout/garbage-time tailwind")
            else:  # Over
                if game.clock_seconds < 75.0 and (rung.segment != "game" or game.period >= 4):
                    danger += 1
                    signals.append(f"final {int(game.clock_seconds)}s — dribble-out & no Watch exit window")
                if drought_s >= 120.0:
                    danger += 1
                    signals.append(f"scoring drought ({int(drought_s)}s)")
                elif drought_s >= 75.0:
                    caution += 1
                    signals.append(f"slow stretch ({int(drought_s)}s)")
                if pace_accel <= -2.0:
                    caution += 1
                    signals.append(f"pace dropping ({pace_accel:+.1f})")
                elif pace_accel >= 1.0:
                    signals.append(f"fast pace ({pace_accel:+.1f})")
                if blowout >= 0.6:
                    caution += 1
                    signals.append("blowout bench/clock-milk risk")
                if burst >= 0.35:
                    signals.append(f"burst tailwind ({burst:.0%})")
                if bonus_cnt >= 1.0:
                    signals.append("bonus free-throw tailwind")
        else:  # Spread
            if game.period >= 4 and game.margin <= 5 and game.clock_seconds <= 300.0 and rung.strike <= 7.5:
                danger += 1
                signals.append("close-Q4 intentional-foul spread risk")
            elif game.margin <= 4 and game.period >= 4:
                caution += 1
                signals.append("tight late-game margin volatility")
            elif blowout >= 0.5:
                signals.append("stable blowout margin")

        if p_win < 0.80:
            danger += 1
            signals.append(f"Apollo win chance {p_win:.1%} below 80%")
        zone = "DANGER" if danger >= 1 else ("CAUTION" if caution >= 2 else "SAFE")
        return zone, signals[:4]

    def _live_board_markets(self, game: Game, limit: int = 24) -> list[dict[str, Any]]:
        """Every tradable 80-95c live Kalshi market side on `game` (Totals + Spreads, Overs + Unders),
        scored with calibrated Apollo v3 probability, Safe/Danger zone, and exact net EV after Kalshi fee."""
        items: list[dict[str, Any]] = []
        ctx = game.context or {}
        ask_deltas = ctx.get("ask_delta_30s") or {}
        proj_tot = game.projection.mean if game.projection else None
        q_seg = f"q{game.period}" if 1 <= game.period <= 4 else ""
        q_proj_tot = float(game.ml_pred.q_total_mean) if (game.ml_pred and game.ml_pred.q_period == game.period) else None

        groups: list[tuple[list[Any], Optional[float]]] = []
        # Q1-Q2 focus on active Quarter markets; unlock Full-Game totals & spreads in Q3+ once script holds.
        if game.period >= 3:
            groups.append((game.ladder, proj_tot))
            groups.append((game.spreads, None))
        if q_seg and game.quarter_status(game.period) == "live":
            qm = game.quarter_markets.get(q_seg) or {}
            groups.append((qm.get("total") or [], q_proj_tot))
            groups.append((qm.get("spread") or [], None))

        open_buckets = {
            (r["segment"], r["kind"])
            for r in (self.engine.open_rows() if hasattr(self.engine, "open_rows") else [])
            if r["game_id"] == game.id and r.get("strategy_id") == "autonomous_brain"
        }
        for rungs, proj_mean in groups:
            for r in rungs:
                if (r.segment, r.kind) in open_buckets:
                    continue
                if r.p_under is None or r.volume < BRAIN_MIN_VOLUME:
                    continue
                for side, ask, bid, p_win in (
                    ("under", r.no_ask, r.no_bid, float(r.p_under)),
                    ("over", r.yes_ask, r.yes_bid, 1.0 - float(r.p_under)),
                ):
                    # Skip Full-Game Spread YES (58.8% live WR vs 83.7% BE — Q4 garbage-time backdoor covers).
                    if r.segment == "game" and r.kind == "spread" and side == "over":
                        continue
                    if ask is None or bid is None or not (BRAIN_MIN_ASK <= ask <= BRAIN_MAX_ASK):
                        continue
                    spread = ask - bid
                    if spread > BRAIN_MAX_SPREAD_CENTS:
                        continue
                    fee_c = 7.0 * (ask / 100.0) * (1.0 - ask / 100.0)
                    net_ev_c = p_win * 100.0 - ask - fee_c
                    zone, zone_signals = self._assess_zone(game, r, side, p_win)
                    row: dict[str, Any] = {
                        "ticker": r.ticker,
                        "label": r.position_label(side),
                        "segment": r.segment,
                        "kind": r.kind,
                        "side": side,
                        "strike": r.strike,
                        "ask_cents": ask,
                        "bid_cents": bid,
                        "spread_cents": spread,
                        "volume": round(r.volume),
                        "apollo_p_win": round(p_win, 4),
                        "fee_cents": round(fee_c, 2),
                        "net_ev_cents": round(net_ev_c, 2),
                        "zone": zone,
                        "zone_signals": zone_signals,
                    }
                    d30 = ask_deltas.get(f"{r.ticker}:{side}")
                    if d30 is not None:
                        row["ask_delta_30s"] = int(d30)
                    if proj_mean is not None and r.kind == "total":
                        row["cushion_pts"] = round((r.strike - proj_mean) if side == "under" else (proj_mean - r.strike), 1)
                    items.append(row)

        items.sort(key=lambda x: (0 if x["zone"] == "SAFE" else (1 if x["zone"] == "CAUTION" else 2), -x["net_ev_cents"], -x["volume"]))
        return items[:limit]

    async def decide_trade(self, game: Game) -> Optional[dict[str, Any]]:
        """Fully autonomous portfolio-manager decision on one live NBA game.

        Returns validated dict matching AUTONOMOUS_TRADE_SCHEMA, or None if no LLM is reachable.
        """
        if not self.nba_watch_available:
            return None
        markets = self._live_board_markets(game, limit=12)
        if not markets or not any(m["zone"] == "SAFE" and m["net_ev_cents"] >= 0.5 for m in markets):
            return None

        acct = self.engine.account()
        s = self.engine.settings
        ctx = game.context or {}
        open_here = [
            {k: p[k] for k in ("ticker", "label", "segment", "side", "contracts", "entry_price", "mark_price", "cost", "pnl", "p_win")}
            for p in self.engine.positions_api()
            if p["game_id"] == game.id
        ]
        recalled = self.engine.memory.recall(
            [game.home.abbr.lower(), game.away.abbr.lower()] + [f"pattern:{k}" for k in pattern_keys(game)],
            text=f"{game.label} {' '.join(pattern_texts(game))}",
            k=5,
            touch=False,
        )
        now_m = time.monotonic()
        recent_watch_exits = [
            {"kind": kind, "label": lbl, "cooldown_secs_left": round(deadline - now_m)}
            for (gid, kind), (deadline, lbl) in (getattr(self.engine, "_game_exit_cooldown", {}) or {}).items()
            if gid == game.id and deadline > now_m
        ]
        payload: dict[str, Any] = {
            "account": {
                "mode": s["trading_mode"],
                "equity": round(float(acct.get("equity") or 0.0), 2),
                "cash": round(float(acct.get("cash") or 0.0), 2),
                "pnl_today": round(float(acct.get("pnl_today") or 0.0), 2),
                "open_positions": int(acct.get("open_positions") or 0),
                "exposure": round(float(acct.get("exposure") or 0.0), 2),
                "hard_limits": {
                    "max_stake_per_trade": float(s["max_stake_per_trade"]),
                    "max_open_positions": int(s["max_open_positions"]),
                    "max_total_exposure": float(s["max_total_exposure"]),
                    "max_daily_loss": float(s["max_daily_loss"]),
                },
            },
            "game": {
                "label": game.label,
                "clock": f"Q{game.period} {game.clock}" if 1 <= game.period <= 4 else f"OT {game.clock}",
                "secs_left_in_period": round(float(game.clock_seconds), 1),
                "period": game.period,
                "score": f"{game.away.abbr} {game.away.score} - {game.home.score} {game.home.abbr}",
                "total": game.total,
                "margin": game.margin,
                "by_quarter": {game.away.abbr: game.away.quarters, game.home.abbr: game.home.quarters},
                "pregame_total": game.pregame_total,
                "sharp_consensus_line": ctx.get("sharp_line"),
                "sharp_books": ctx.get("sharp_books"),
                "apollo_model": ctx.get("ml_model") or "Apollo v2",
                "projection_total": game.projection.mean if game.projection else None,
                "projection_sd": game.projection.sd if game.projection else None,
                "ot_chance": game.projection.p_ot if game.projection else None,
                "pace_per_48": game.projection.pace if game.projection else None,
                "q_projection_total": float(game.ml_pred.q_total_mean) if (game.ml_pred and game.ml_pred.q_period == game.period) else None,
                "ml_burst_prob": ctx.get("ml_burst_prob"),
                "ml_drivers": [d.get("text") for d in (ctx.get("ml_drivers") or [])[:4] if isinstance(d, dict)],
                "team_fouls_this_period": [
                    {"team": t["abbr"], "fouls": t["fouls"], "in_bonus": t["penalty"], "pts_last_5m": t["last5"], "starters_on": t["starters_on"]}
                    for t in (ctx.get("teams") or [])
                ],
                "risk_flags": game.risk.flags,
                "on_the_floor": pattern_texts(game),
                "kalshi_implied_total": implied_total(game.ladder) if game.ladder else None,
                "kalshi_implied_q_total": implied_quarter_total((game.quarter_markets.get(f"q{game.period}") or {}).get("total") or []) if 1 <= game.period <= 4 else None,
                "kalshi_implied_margin": implied_margin(game.spreads, game.home.abbr) if game.spreads else None,
                "score_age_s": round(max(0.0, time.time() - float(ctx["score_changed_at"])), 1) if ctx.get("score_changed_at") else None,
                "feed_stale": bool(float(ctx.get("feed_stale_until") or 0.0) > time.time()),
                "feed_stale_reason": ctx.get("feed_stale_reason") if float(ctx.get("feed_stale_until") or 0.0) > time.time() else None,
            },
            "open_positions_on_this_game": open_here,
            "recent_watch_exits_on_this_game": recent_watch_exits,
            "markets_ranked_by_net_ev": markets,
            "recalled_memories": [
                {"kind": m["kind"], "text": m["text"], "from_owner": m["source"] == "user"}
                for m in recalled
            ],
        }
        recent_plays = play_lines(game.plays[-25:]) if game.plays else ""
        user_msg = json.dumps(payload, default=str)
        if recent_plays:
            user_msg += f"\n\n[latest play-by-play ({game.away.abbr}-{game.home.abbr})]\n{recent_plays}"

        out: Optional[dict[str, Any]] = None
        used_openrouter = False
        if self.cfg.has_openrouter:
            out = await self._openrouter_json(AUTONOMOUS_TRADE_SYSTEM, user_msg, AUTONOMOUS_TRADE_SCHEMA, timeout=25.0)
            used_openrouter = out is not None
        if out is None and self.available:
            try:
                resp = await asyncio.wait_for(
                    self.client.beta.messages.create(
                        model=self.cfg.claude_model,
                        max_tokens=2000,
                        betas=[FALLBACK_BETA],
                        fallbacks="default",
                        system=[{"type": "text", "text": AUTONOMOUS_TRADE_SYSTEM, "cache_control": {"type": "ephemeral"}}],
                        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": AUTONOMOUS_TRADE_SCHEMA}},
                        messages=[{"role": "user", "content": user_msg}],
                    ),
                    timeout=45.0,
                )
                if resp.stop_reason == "end_turn":
                    parsed = json.loads(next(b.text for b in resp.content if b.type == "text"))
                    if validate(AUTONOMOUS_TRADE_SCHEMA, parsed) is None:
                        out = parsed
            except Exception as exc:
                log.warning("autonomous trade decision failed (%s)", type(exc).__name__)
                return None
        if out is None:
            return None
        conf = float(out["confidence"])
        out["confidence"] = round(min(max(conf / 100.0 if conf > 1 else conf, 0.0), 1.0), 3)
        out["stake_dollars"] = max(0.0, round(float(out["stake_dollars"]), 2))
        out["reasoning"] = " ".join(str(out["reasoning"]).split())
        out["_markets"] = {f"{m['ticker']}:{m['side']}": m for m in markets}
        out["_memory_ids"] = [m["id"] for m in recalled]
        out["_reviewer"] = "GPT-5.6 Sol" if used_openrouter else "Claude"
        return out

    # ---------------------------------------------------------- pre-trade review
    async def review_entry(self, game: Game, plan: dict[str, Any], playbook: str) -> Optional[dict[str, Any]]:
        """A fast yes/no on a proposed autopilot entry.

        Uses GPT-5.6 Sol via OpenRouter when configured (falling back to Claude if unavailable).
        None means 'no opinion' and the rules decide.
        """
        cand, view = plan["cand"], plan["view"]
        ctx = game.context or {}
        market_label = cand.context.get("market_label") or f"under {cand.rung.strike:g}"
        recent_plays = play_lines(game.plays[-40:]) if game.plays else ""
        proposal: dict[str, Any] = {
            "game": game.label,
            "state": {
                "clock": f"Q{game.period} {game.clock}",
                "score": f"{game.away.abbr} {game.away.score} - {game.home.score} {game.home.abbr}",
                "total": game.total,
                "margin": game.margin,
                "projection": cand.context.get("projection") or (game.projection.mean if game.projection else None),
                "ot_chance": game.projection.p_ot if game.projection else None,
                "pace_per_48": game.projection.pace if game.projection else None,
                "pregame_total": game.pregame_total,
                "ml_burst_prob": ctx.get("ml_burst_prob"),
                "ml_drivers": [d.get("text") for d in (ctx.get("ml_drivers") or [])[:4] if isinstance(d, dict)],
                "team_fouls_this_period": [
                    {"team": t["abbr"], "fouls": t["fouls"], "in_bonus": t["penalty"], "pts_last_5m": t["last5"], "starters_on": t["starters_on"]}
                    for t in (ctx.get("teams") or [])
                ],
                "risk_flags": game.risk.flags,
                "on_the_floor": pattern_texts(game),
            },
            "trade": {
                "buy": market_label,
                "segment": cand.rung.segment,
                "price_cents": cand.price,
                "bid_cents": cand.rung.no_bid,
                "volume": round(cand.rung.volume),
                "line": cand.reference,
                "line_source": cand.reference_source,
                "cushion_pts": round(cand.buffer, 1),
                "apollo_win_prob": round(cand.p_model, 4),
                "edge": round(cand.edge, 4),
                "stake": plan["cost"],
            },
            "own_record_in_this_spot": {
                "trades": round(view["n"], 1),
                "mean_return": round(view["mean_return"], 4),
                "blended_expected_return": round(view["ev"], 4),
            },
            "recalled_memories": [
                {"kind": m["kind"], "text": m["text"], "confidence": m["confidence"], "from_user": m["source"] == "user",
                 "simulated": m["simulated"]}
                for m in plan["memories"]
            ],
        }
        if not plan.get("apollo"):
            proposal["playbook"] = playbook
        user_msg = json.dumps(proposal)
        if recent_plays:
            user_msg += f"\n\n[latest play-by-play ({game.away.abbr}-{game.home.abbr})]\n{recent_plays}"

        if self.cfg.has_openrouter:
            verdict = await self._openrouter_json(REVIEW_SYSTEM, user_msg, REVIEW_SCHEMA, timeout=18.0)
            if verdict is not None:
                return verdict

        if not self.available:
            return None
        try:
            resp = await asyncio.wait_for(
                self.client.messages.create(
                    model=self.cfg.claude_fast_model,
                    max_tokens=2000,
                    system=REVIEW_SYSTEM,
                    output_config={"effort": "low", "format": {"type": "json_schema", "schema": REVIEW_SCHEMA}},
                    messages=[{"role": "user", "content": user_msg}],
                ),
                timeout=15,
            )
            if resp.stop_reason != "end_turn":
                return None
            verdict = json.loads(next(b.text for b in resp.content if b.type == "text"))
            return verdict if validate(REVIEW_SCHEMA, verdict) is None else None
        except (asyncio.TimeoutError, anthropic.APIError, StopIteration, json.JSONDecodeError) as exc:
            log.warning("entry review unavailable (%s); rules decide", type(exc).__name__)
            return None

    # ---------------------------------------------------------------- reflection
    async def reflect(self, row: dict[str, Any], facts: str) -> dict[str, Any]:
        similar = self.engine.memory.recall(self.engine._tags_for(row), text=facts, k=4, touch=False)
        payload = {
            "facts": facts,
            "trade": {k: row.get(k) for k in ("game_label", "side", "strike", "entry_price", "exit_price", "contracts",
                                              "cost", "pnl", "exit_reason", "exit_profile", "p_win_entry",
                                              "counterfactual_pnl", "exit_verdict", "final_total", "simulated")},
            "context_at_entry": row.get("context"),
            "playbook": self.engine.playbook.describe(),
            "existing_related_memories": [m["text"] for m in similar],
        }
        resp = await self.client.beta.messages.create(
            model=self.cfg.claude_model,
            max_tokens=4000,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            system=REFLECT_SYSTEM,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": REFLECT_SCHEMA}},
            messages=[{"role": "user", "content": json.dumps(payload, default=str)}],
        )
        if resp.stop_reason != "end_turn":
            raise RuntimeError(f"reflection stopped: {resp.stop_reason}")
        out = json.loads(next(b.text for b in resp.content if b.type == "text"))
        err = validate(REFLECT_SCHEMA, out)
        if err:
            raise ValueError(err)
        out["importance"] = min(max(float(out["importance"]), 0.0), 1.0)
        out["tags"] = [t.lower().strip() for t in out["tags"][:8]]
        return out

    # ---------------------------------------------------------------------- chat
    def history(self) -> list[dict[str, Any]]:
        return self.engine.db.query("SELECT id, role, text, ts, tools FROM chat ORDER BY id")

    def _snapshot(self) -> str:
        e = self.engine
        acct, s = e.account(), e.settings
        live = [g for g in e.games if g.state == "live"]
        lines = [
            f"mode={s['trading_mode']} data={s['data_source']} agent={'on' if s['agent_enabled'] else 'paused'} "
            f"equity=${acct['equity']:,.2f} today={acct['pnl_today']:+,.2f} record={acct['wins']}-{acct['losses']} "
            f"open={acct['open_positions']} exposure=${acct['exposure']:,.0f}",
            f"limits: stake<=${s['max_stake_per_trade']:g} positions<={s['max_open_positions']} "
            f"daily_loss<=${s['max_daily_loss']:g} exposure<=${s['max_total_exposure']:g}",
            f"playbook: {e.playbook.describe()}",
            "live games: " + ("; ".join(f"{g.label} Q{g.period} {g.clock} total {g.total} margin {g.margin}" for g in live[:8]) or "none"),
        ]
        return "[desk snapshot " + now_iso() + "]\n" + "\n".join(lines)

    def game_briefing(self, game: Game) -> dict[str, Any]:
        """Everything about one game in one place, for an analysis or a follow-up about it."""
        e = self.engine
        fd = game.fanduel
        ctx = game.context or {}
        ladder = sorted(game.ladder, key=lambda r: r.strike)
        anchor = (fd.total_line if fd and fd.total_line else None) or implied_total(ladder) or game.pregame_total or 0
        near = [r for r in ladder if abs(r.strike - anchor) <= 25 and (r.no_ask or r.yes_ask)][:16]
        quarters = []
        for view in game.quarter_view:
            markets = game.quarter_markets.get(view["segment"], {})
            quarters.append({
                **{k: view[k] for k in ("label", "status", "home_points", "away_points", "seconds_remaining", "projection")},
                "kalshi_total_line": implied_quarter_total(markets.get("total", [])),
                "kalshi_margin_line_home": implied_margin(markets.get("spread", []), game.home.abbr),
            })
        q_now = f"q{min(max(game.period, 1), 4)}"
        q_markets = game.quarter_markets.get(q_now, {})

        def rung_rows(rungs: list[Any], limit: int) -> list[dict[str, Any]]:
            rows = [r for r in rungs if r.yes_ask or r.no_ask]
            return [{"yes": r.label("over"), "yes_ask": r.yes_ask, "no": r.label("under"), "no_ask": r.no_ask,
                     "model_p_yes": round(1 - r.p_under, 3)} for r in rows[:limit]]

        players = [
            {k: p[k] for k in ("name", "team", "on_court", "starter", "points", "fgm", "fga", "tpm", "tpa", "ftm", "fta", "fouls", "plus_minus")}
            | {"minutes": round(p["minutes"])}
            for p in ctx.get("players", []) if p["minutes"] > 0 or p["on_court"]
        ]
        recalled = e.memory.recall(
            [game.home.abbr.lower(), game.away.abbr.lower()] + [f"pattern:{k}" for k in pattern_keys(game)],
            text=f"{game.label} {' '.join(pattern_texts(game))}", k=5, touch=False,
        )
        return {
            "game": game.label, "home": game.home.abbr, "away": game.away.abbr, "state": game.state,
            "clock": f"Q{game.period} {game.clock}" if 1 <= game.period <= 4 else ("OT " + game.clock if game.period > 4 else "pre-game"),
            "score": {game.away.abbr: game.away.score, game.home.abbr: game.home.score},
            "by_quarter": {game.away.abbr: game.away.quarters, game.home.abbr: game.home.quarters},
            "simulated": game.simulated,
            "pregame_total": game.pregame_total,
            "sportsbook": fd.__dict__ if fd else None,
            "kalshi_total_line": implied_total(ladder),
            "projection": game.projection.__dict__ if game.projection else None,
            "full_game_margin_projection_home": game.margin_projection,
            "kalshi_full_game_margin_line_home": implied_margin(game.spreads, game.home.abbr),
            "full_game_spreads": rung_rows([r for r in game.spreads if r.yes_ask and 8 <= r.yes_ask <= 92], 14),
            "risk": {"level": game.risk.level, "flags": game.risk.flags},
            "on_the_floor": [{"text": n["text"], "pushes_scoring": n["lean"]} for n in ctx.get("notes", [])],
            "ml_pattern_drivers": ctx.get("ml_drivers") or [],
            "ml_3min_burst_danger": ctx.get("ml_burst_prob"),
            "team_fouls_this_period": [{"team": t["abbr"], "fouls": t["fouls"], "next_foul_is_free_throws": t["penalty"],
                                         "points_last_5_min": t["last5"], "starters_on_floor": t["starters_on"]} for t in ctx.get("teams", [])],
            "out_tonight": ctx.get("out", []),
            "players": players,
            "full_game_ladder_near_line": [{"strike": r.strike, "under_ask": r.no_ask, "under_bid": r.no_bid, "over_ask": r.yes_ask,
                                            "over_bid": r.yes_bid, "model_p_under": round(r.p_under, 3)} for r in near],
            "quarters": quarters,
            f"{q_now}_markets": {"totals": rung_rows(q_markets.get("total", []), 12), "spreads": rung_rows(q_markets.get("spread", []), 12)},
            "my_positions_here": [
                {k: p[k] for k in ("label", "contracts", "entry_price", "mark_price", "cost", "pnl", "p_win", "p_win_entry", "opened_by")}
                for p in e.positions_api() if p["game_id"] == game.id
            ],
            "record_by_pattern": e._pattern_record(),
            "recalled_memories": [{"kind": m["kind"], "text": m["text"], "from_owner": m["source"] == "user"} for m in recalled],
        }

    # ------------------------------------------------------------------- favs
    def _fav_candidates(self, game_id: str) -> tuple[str, str, list[dict[str, Any]]]:
        """(label, context text, candidates): every side of every open line on this game worth a look.

        A candidate is one side of one market with an offer, whose model probability is in a wide band
        around the owner's 85-90%, so Claude can disagree with the model in either direction.
        """
        out: list[dict[str, Any]] = []

        def add(ticker: str, side: str, label: str, where: str, ask: Optional[int], bid: Optional[int], p: Optional[float], volume: float) -> None:
            if ask is None or p is None or not 55 <= ask <= 93 or not 0.72 <= p <= 0.97:
                return
            out.append({"id": f"C{len(out) + 1}", "ticker": ticker, "side": side, "label": label, "where": where,
                        "ask": ask, "bid": bid, "model_p": round(p, 3), "volume": round(volume)})

        match = self.soccer.by_id.get(game_id) if self.soccer is not None else None
        if match is not None:
            label, context = self.context(game_id)
            for m in match.markets:
                if match.settles_yes(m) is not None or m.p_yes is None:
                    continue
                where = f"{'1st half' if m.segment == '1h' else 'full match'} {m.kind}"
                add(m.ticker, "yes", m.label("yes", match), where, m.yes_ask, m.yes_bid, m.p_yes, m.volume)
                add(m.ticker, "no", m.label("no", match), where, m.no_ask, m.no_bid, 1 - m.p_yes, m.volume)
            return label, context, out

        game = self.engine.by_id.get(game_id)
        if game is None:
            raise ValueError("No such game on the board")

        live = game.state == "live"
        in_ot = live and game.period > 4
        close_late_q4 = live and game.period == 4 and game.clock_seconds <= 210 and game.margin <= 8
        include_full_game = not (live and game.period == 1)

        rungs: list[tuple[Any, str]] = []
        if include_full_game:
            rungs += [(r, "full game total") for r in game.ladder] + [(r, "full game spread") for r in game.spreads]
        if live and not in_ot:
            for seg, kinds in game.quarter_markets.items():
                if game.quarter_status(int(seg[1])) != "live":
                    continue
                # Quarter spreads on Kalshi have thin books (Watch can get trapped on exits) and
                # much higher variance than totals — keep Show favs on liquid quarter totals.
                for kind, rs in kinds.items():
                    if kind == "spread":
                        continue
                    rungs += [(r, f"{seg.upper()} {kind}") for r in rs]

        def add_nba(r: Any, side: str, where: str, ask: Optional[int], bid: Optional[int], p: Optional[float]) -> None:
            # Skip fresh unders in overtime or tight late Q4 foul/OT windows (matches Timing rules).
            if side == "under" and "total" in where and (in_ot or close_late_q4):
                return
            # Require real exit liquidity on live Kalshi markets (sim games have volume=0).
            if not game.simulated:
                if r.volume < LIVE_FAV_MIN_VOLUME or bid is None or ask is None or (ask - bid) > LIVE_FAV_MAX_SPREAD_CENTS:
                    return
            add(r.ticker, side, r.label(side), where, ask, bid, p, r.volume)

        for r, where in rungs:
            add_nba(r, "under", where, r.no_ask, r.no_bid, r.p_under)
            add_nba(r, "over", where, r.yes_ask, r.yes_bid, (1 - r.p_under) if r.p_under is not None else None)
        label, context = self.context(game_id)
        return label, context, out

    def context(self, game_id: str, tail: Optional[int] = None) -> tuple[str, str]:
        """(label, text): the briefing plus the play-by-play or commentary for one game or match.
        `tail` keeps only the latest lines, for quick looks."""
        match = self.soccer.by_id.get(game_id) if self.soccer is not None else None
        if match is not None:
            parts = [f"[soccer match briefing: {match.label}]\n{json.dumps(self.soccer.briefing(match), default=str)}"]
            lines = match.commentary[-tail:] if tail else match.commentary
            if lines:
                text = "\n".join(f"{c['minute'] or '-'} {c['text']}" for c in lines)
                parts.append(f"[commentary: {match.label}, {'latest ' if tail else 'all '}{len(lines)} lines, oldest first]\n{text}")
            return match.label, "\n\n".join(parts)
        game = self.engine.by_id.get(game_id)
        if game is None:
            raise ValueError("No such game on the board")
        parts = [f"[game briefing: {game.label}]\n{json.dumps(self.game_briefing(game), default=str)}"]
        plays = game.plays[-tail:] if tail else game.plays
        if plays:
            parts.append(f"[play-by-play: {game.label}, {'latest ' if tail else 'all '}{len(plays)} plays, oldest first; "
                         f"score is {game.away.abbr}-{game.home.abbr}]\n{play_lines(plays)}")
        return game.label, "\n\n".join(parts)

    # ------------------------------------------------------------ watching
    async def review_watched(self, game_id: str, bet: dict[str, Any], why: str) -> Optional[dict[str, Any]]:
        """Sell or hold on a bet the owner asked the agent to watch. None means no answer (the rule
        takes over until the next look).

        Live NBA uses OpenRouter GPT-5.6 Sol when OPENROUTER_API_KEY is configured (falling back to
        Claude if unavailable). Soccer stays on Claude.
        """
        is_soccer = self.soccer is not None and game_id in self.soccer.by_id
        use_openrouter = (not is_soccer) and self.cfg.has_openrouter
        if not use_openrouter and not self.available:
            return None
        try:
            _, context = self.context(game_id, tail=150 if is_soccer else 35)
        except ValueError:
            return None
        content = (f"{context}\n\n[the bet you are watching]\n{json.dumps(bet, default=str)}\n\n"
                   f"[why you are looking now] {why}")
        sys_prompt = CHAT_SYSTEM if is_soccer else WATCH_ASK
        if is_soccer:
            content += f"\n\n{WATCH_ASK}"
        out: Optional[dict[str, Any]] = None
        if use_openrouter:
            out = await self._openrouter_json(sys_prompt, content, WATCH_SCHEMA, timeout=45.0)
        if out is None and self.available:
            try:
                resp = await asyncio.wait_for(
                    self.client.beta.messages.create(
                        model=self.cfg.claude_model,
                        max_tokens=2000,
                        betas=[FALLBACK_BETA],
                        fallbacks="default",
                        system=[{"type": "text", "text": sys_prompt, "cache_control": {"type": "ephemeral"}}],
                        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": WATCH_SCHEMA}},
                        messages=[{"role": "user", "content": content}],
                    ),
                    timeout=90,
                )
                if resp.stop_reason != "end_turn":
                    log.warning("watch review stopped: %s", resp.stop_reason)
                    return None
                parsed = json.loads(next(b.text for b in resp.content if b.type == "text"))
                if validate(WATCH_SCHEMA, parsed) is None:
                    out = parsed
            except (asyncio.TimeoutError, anthropic.APIError, StopIteration, json.JSONDecodeError, ValueError) as exc:
                log.warning("watch review unavailable (%s); the fixed rule covers this bet", type(exc).__name__)
                return None
        if out is None:
            return None
        chance = float(out["win_chance"])
        out["win_chance"] = round(min(max(chance / 100.0 if chance > 1 else chance, 0.0), 1.0), 3)
        out["reason"] = " ".join(out["reason"].split())
        return out

    def _apollo_favs(self, game: Game, candidates: list[dict[str, Any]]) -> dict[str, Any]:
        """Instant pure Apollo v2 Show favs for live NBA games (<5ms, zero LLM override)."""
        pred = game.ml_pred
        ctx = game.context or {}
        drivers = ctx.get("ml_drivers") or []
        top_driver = drivers[0]["text"] if drivers else ""
        burst = ctx.get("ml_burst_prob")
        clock_str = f"Q{game.period} {game.clock}" if 1 <= game.period <= 4 else f"OT {game.clock}"
        base = {"game": game.label, "generated_at": now_iso(), "candidates": len(candidates), "dropped": 0}

        # Stale-feed protection: if Kalshi just jumped >=3 pts while live score is catching up, pause 4s.
        stale_until = float(ctx.get("feed_stale_until") or 0.0)
        if stale_until > time.time():
            why = ctx.get("feed_stale_reason") or "Kalshi just moved fast while live score is catching up"
            return {
                **base,
                "summary": f"Apollo v2 · {why} — retry in a few seconds so you don't buy a stale line.",
                "picks": [],
            }

        # Filter strictly to Apollo v2's calibrated 80-96% band with ask in 72-90c (good payout)
        # and a strictly positive, believable edge (+1c to +12c; larger gaps usually mean feed lag).
        qualifying = []
        skipped_gap = 0
        for c in candidates:
            if not (APOLLO_FAV_MIN_P - 1e-9 <= c["model_p"] <= APOLLO_FAV_MAX_P + 1e-9):
                continue
            if c["ask"] > APOLLO_FAV_MAX_ASK:
                continue
            edge_c = c["model_p"] * 100.0 - c["ask"]
            if edge_c < APOLLO_FAV_MIN_EDGE_CENTS - 1e-9:
                continue
            if c["ask"] < APOLLO_FAV_MIN_ASK or edge_c > APOLLO_FAV_MAX_EDGE_CENTS + 1e-9:
                skipped_gap += 1
                continue
            qualifying.append(c)
        # Keep the best strike per (where, side) bucket to avoid near-duplicates.
        best_by_bucket: dict[tuple[str, str], dict[str, Any]] = {}
        for c in qualifying:
            edge = round(c["model_p"] - c["ask"] / 100.0, 4)
            key = (c["where"], c["side"])
            prev = best_by_bucket.get(key)
            if prev is None or (edge, c["volume"], c["model_p"]) > (prev["_edge"], prev["volume"], prev["model_p"]):
                best_by_bucket[key] = {**c, "_edge": edge}

        ranked = sorted(best_by_bucket.values(), key=lambda x: (-x["_edge"], -x["volume"], -x["model_p"]))[:6]
        picks = []
        for c in ranked:
            edge = round(c["model_p"] - c["ask"] / 100.0, 3)
            where = c["where"]
            side = c["side"]
            rung = game.rung(c["ticker"])
            strike = rung.strike if rung else None
            bits: list[str] = []
            if pred is not None and "total" in where:
                proj_mean = (
                    pred.q_total_mean
                    if where.startswith("Q")
                    else (game.projection.mean if game.projection else (game.total + pred.reg_rem_mean + pred.p_ot * pred.ot_mean))
                )
                if strike is not None:
                    cushion = (strike - proj_mean) if side == "under" else (proj_mean - strike)
                    bits.append(f"Apollo v2 projects {proj_mean:.1f} pts ({cushion:+.1f} cushion)")
                else:
                    bits.append(f"Apollo v2 projects {proj_mean:.1f} pts")
                if not where.startswith("Q") and ctx.get("sharp_line") is not None:
                    sb = int(ctx.get("sharp_books") or 1)
                    bits.append(f"Sharp line {float(ctx['sharp_line']):.1f} ({sb} {'book' if sb == 1 else 'books'})")
                if side == "under" and burst is not None:
                    bits.append(f"{burst:.0%} burst risk")
                elif not where.startswith("Q") and side == "under":
                    bits.append(f"{pred.p_ot:.0%} OT risk")
            elif pred is not None and "spread" in where:
                m_mean = pred.q_margin_mean if where.startswith("Q") else pred.game_margin_mean
                m_sd = pred.q_margin_sd if where.startswith("Q") else pred.game_margin_sd
                bits.append(f"Apollo v2 projects {game.home.abbr} {m_mean:+.1f} margin (±{m_sd:.1f})")
            else:
                bits.append(f"Apollo v2 rates this {c['model_p']:.0%}")
            if top_driver:
                bits.append(top_driver)
            elif c["volume"] > 0:
                bits.append(f"vol {c['volume']}")
            reason = "; ".join(bits) + "."
            picks.append({
                "ticker": c["ticker"],
                "side": side,
                "label": c["label"],
                "where": where,
                "ask": c["ask"],
                "confidence": round(c["model_p"], 3),
                "model_p": c["model_p"],
                "edge": edge,
                "reason": reason,
            })

        score_str = f"{game.away.abbr} {game.away.score}–{game.home.score} {game.home.abbr} ({clock_str})"
        burst_str = f" · 3-min burst risk {burst:.0%}" if burst is not None else ""
        if picks:
            n = len(picks)
            summary = f"Apollo v2 · {score_str} · {n} calibrated {'pick' if n == 1 else 'picks'} (ask ≤{APOLLO_FAV_MAX_ASK}c){burst_str}."
        elif skipped_gap:
            summary = (
                f"Apollo v2 · {score_str} · Skipped {skipped_gap} wide-gap "
                f"{'line' if skipped_gap == 1 else 'lines'} (ask <{APOLLO_FAV_MIN_ASK}c or >{int(APOLLO_FAV_MAX_EDGE_CENTS)}c off market — likely feed lag){burst_str}."
            )
        else:
            summary = f"Apollo v2 · {score_str} · No active liquid line is mispriced (ask ≤{APOLLO_FAV_MAX_ASK}c) right now{burst_str}."
        return {**base, "summary": summary, "picks": picks, "dropped": max(0, len(qualifying) - len(picks)) + skipped_gap}

    def _log_favs(self, game_id: str, result: dict[str, Any], *, source: str) -> None:
        """Persist Show favs picks to `favs_log` (deduping repeated clicks within 60s)."""
        picks = result.get("picks") or []
        if not picks or not hasattr(self.engine, "db"):
            return
        db = self.engine.db
        is_soccer = self.soccer is not None and game_id in self.soccer.by_id
        game = None if is_soccer else self.engine.by_id.get(game_id)
        match = self.soccer.by_id.get(game_id) if is_soccer else None
        if game is not None and game.simulated:
            return
        ts = result.get("generated_at") or now_iso()
        period = game.period if game is not None else (match.period if match is not None else None)
        clock = game.clock if game is not None else (f"{match.minute}'" if match is not None else None)
        score = (
            f"{game.away.abbr} {game.away.score}–{game.home.score} {game.home.abbr}"
            if game is not None
            else (f"{match.home.abbr} {match.home.score}–{match.away.score} {match.away.abbr}" if match is not None else None)
        )
        burst = (game.context or {}).get("ml_burst_prob") if game is not None else None
        for p in picks:
            rung = game.rung(p["ticker"]) if game is not None else None
            # Avoid duplicating identical picks if the user double-taps Show favs within 60s
            recent = db.one(
                "SELECT ts FROM favs_log WHERE game_id=? AND ticker=? AND side=? AND ask=? ORDER BY id DESC LIMIT 1",
                [game_id, p["ticker"], p["side"], p["ask"]],
            )
            if recent and recent.get("ts") and str(recent["ts"])[:16] == str(ts)[:16]:
                continue
            db.insert("favs_log", {
                "ts": ts,
                "game_id": game_id,
                "game_label": result.get("game") or (game.label if game else (match.label if match else game_id)),
                "sport": "soccer" if is_soccer else "nba",
                "source": source,
                "period": period,
                "clock": clock,
                "score": score,
                "ticker": p["ticker"],
                "segment": rung.segment if rung else "game",
                "kind": rung.kind if rung else "total",
                "team": rung.team if rung else None,
                "strike": rung.strike if rung else None,
                "side": p["side"],
                "label": p["label"],
                "where_label": p["where"],
                "ask": int(p["ask"]),
                "bid": rung.bid(p["side"]) if rung else None,
                "model_p": float(p["model_p"]),
                "confidence": float(p["confidence"]),
                "edge": float(p["edge"]),
                "burst_prob": float(burst) if burst is not None else None,
                "volume": float(rung.volume) if rung else 0.0,
                "reason": p["reason"],
            })

    def favs_log(self, limit: int = 100) -> dict[str, Any]:
        """Return persisted Show favs history and live graded hit-rate stats."""
        rows = self.engine.db.query("SELECT * FROM favs_log ORDER BY id DESC LIMIT ?", [limit])
        all_rows = self.engine.db.query("SELECT ask, outcome FROM favs_log")
        won = sum(1 for r in all_rows if r["outcome"] == "won")
        lost = sum(1 for r in all_rows if r["outcome"] == "lost")
        graded = won + lost
        sim_pnl = 0.0
        for r in all_rows:
            if r["outcome"] not in ("won", "lost"):
                continue
            ask = float(r["ask"])
            fee = 7.0 * (ask / 100.0) * (1.0 - ask / 100.0)
            sim_pnl += (100.0 if r["outcome"] == "won" else 0.0) - (ask + fee)
        return {
            "summary": {
                "total": len(all_rows),
                "graded": graded,
                "won": won,
                "lost": lost,
                "pending": len(all_rows) - graded,
                "win_rate": round(won / graded, 4) if graded else None,
                "sim_pnl_cents": round(sim_pnl, 1),
            },
            "items": rows,
        }

    async def favs(self, game_id: str) -> dict[str, Any]:
        """The agent's favourite bets on one game right now: confidence 85-90%, priced below it, with a reason each.

        A pick keeps running if the asker goes away, and joining one already running waits for it.
        The answer is kept so the page can show it again later (see `favs_state`).
        """
        task = self._favs_running.get(game_id)
        if task is None:
            task = asyncio.create_task(self._pick_favs(game_id))
            self._favs_running[game_id] = task

            def done(t: asyncio.Task, gid: str = game_id) -> None:
                self._favs_running.pop(gid, None)
                if not t.cancelled() and t.exception() is None:
                    self._favs_last[gid] = t.result()
                    while len(self._favs_last) > 200:
                        self._favs_last.pop(next(iter(self._favs_last)))

            task.add_done_callback(done)
        return await asyncio.shield(task)

    def favs_state(self, game_id: str) -> dict[str, Any]:
        """The last favs on this game (or None) and whether a pick is running now."""
        return {"result": self._favs_last.get(game_id), "picking": game_id in self._favs_running}

    async def _pick_favs(self, game_id: str) -> dict[str, Any]:
        is_soccer = self.soccer is not None and game_id in self.soccer.by_id
        game = None if is_soccer else self.engine.by_id.get(game_id)
        if game is not None and game.state == "live" and game.ml_pred is not None:
            _, _, candidates = self._fav_candidates(game_id)
            out = self._apollo_favs(game, candidates)
            self._log_favs(game_id, out, source="apollo_v2")
            return out
        if not self.available:
            raise ValueError("Claude is not connected. Add ANTHROPIC_API_KEY to the server.")
        label, context, candidates = self._fav_candidates(game_id)
        base = {"game": label, "generated_at": now_iso(), "candidates": len(candidates), "dropped": 0}
        if not candidates:
            return {**base, "summary": "No line is priced in a range where an 85-90% favourite could still pay. Try again as the game moves.", "picks": []}
        schema = json.loads(json.dumps(FAVS_SCHEMA))
        schema["properties"]["picks"]["items"]["properties"]["candidate_id"]["enum"] = [c["id"] for c in candidates]
        lines = [{k: c[k] for k in ("id", "label", "where", "ask", "bid", "model_p", "volume")} for c in candidates]
        content = f"{self._snapshot()}\n\n{context}\n\n[candidate lines: ask/bid in cents for that side, model_p = the numeric model's chance that side wins]\n{json.dumps(lines)}\n\n{FAVS_ASK}"
        async with self.client.beta.messages.stream(
            model=self.cfg.claude_model,
            max_tokens=16000,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            system=[{"type": "text", "text": CHAT_SYSTEM, "cache_control": {"type": "ephemeral"}}],
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": content}],
        ) as stream:
            response = await stream.get_final_message()
        if response.stop_reason == "refusal":
            raise ValueError("The agent declined to pick on this game.")
        if response.stop_reason == "max_tokens":
            raise ValueError("The agent ran out of room before finishing; try again.")
        text = next((b.text for b in response.content if b.type == "text"), "")
        data = json.loads(text)
        by_id = {c["id"]: c for c in candidates}
        picks, seen, dropped = [], set(), 0
        for p in data.get("picks") or []:
            c = by_id.get(p.get("candidate_id"))
            conf = float(p.get("confidence") or 0)
            conf = conf / 100.0 if conf > 1 else conf  # accept 88 as 0.88
            # The band and the profit test are the owner's rules, so they are enforced here, not trusted.
            if c is None or (c["ticker"], c["side"]) in seen or not FAV_MIN - 1e-9 <= conf <= FAV_MAX + 1e-9 or c["ask"] > conf * 100 - 1:
                dropped += 1
                continue
            seen.add((c["ticker"], c["side"]))
            picks.append({
                "ticker": c["ticker"], "side": c["side"], "label": c["label"], "where": c["where"], "ask": c["ask"],
                "confidence": round(conf, 3), "model_p": c["model_p"], "edge": round(conf - c["ask"] / 100.0, 3),
                "reason": " ".join(str(p.get("reason") or "").split()),
            })
        out = {**base, "summary": " ".join(str(data.get("summary") or "").split()), "picks": picks, "dropped": dropped}
        self._log_favs(game_id, out, source="claude")
        return out

    async def chat(self, message: str, game_id: Optional[str] = None, analysis: bool = False) -> AsyncIterator[dict[str, Any]]:
        """Run one user turn. Yields ChatEvent dicts; persists both sides of the turn.

        With `game_id`, a fresh briefing on that game rides along with the message (it is not
        stored in the transcript). With `analysis`, the turn asks for a full read of the game.
        """
        db = self.engine.db
        game = self.engine.by_id.get(game_id) if game_id else None
        match = self.soccer.by_id.get(game_id) if (game_id and self.soccer is not None) else None
        use_openrouter_analysis = (game is not None and match is None and analysis and self.cfg.has_openrouter)
        if not self.available and not use_openrouter_analysis:
            yield {"type": "error", "message": "No LLM connected. Add ANTHROPIC_API_KEY or OPENROUTER_API_KEY to the server."}
            return
        async with self._chat_lock:
            prior = self.history()[-16:]
            db.insert("chat", {"role": "user", "text": message, "ts": now_iso(), "tools": []})
            messages: list[dict[str, Any]] = [{"role": m["role"], "content": m["text"]} for m in prior if m["text"]]
            parts = [self._snapshot()]
            if match is not None:
                parts.append(f"[soccer match briefing: {match.label}]\n{json.dumps(self.soccer.briefing(match), default=str)}")
                if match.commentary:
                    parts.append(f"[commentary: {match.label}, all {len(match.commentary)} lines so far, oldest first]\n{self.soccer.commentary_text(match)}")
                if analysis:
                    parts.append(SOCCER_ANALYSIS_ASK)
            if game is not None:
                parts.append(f"[game briefing: {game.label}]\n{json.dumps(self.game_briefing(game), default=str)}")
                if game.plays:
                    parts.append(
                        f"[play-by-play: {game.label}, all {len(game.plays)} plays so far, oldest first; "
                        f"score after each play is {game.away.abbr}-{game.home.abbr}]\n{play_lines(game.plays)}"
                    )
            if game is not None and analysis:
                parts.append(ANALYSIS_ASK)
            parts.append(message)
            messages.append({"role": "user", "content": "\n\n".join(parts)})
            text_parts: list[str] = []
            used: list[dict[str, str]] = []

            if use_openrouter_analysis:
                try:
                    async for delta in self._openrouter_stream(CHAT_SYSTEM, messages, timeout=90.0):
                        text_parts.append(delta)
                        yield {"type": "text", "delta": delta}
                    text = "".join(text_parts).strip() or "(no reply)"
                    row = {"role": "assistant", "text": text, "ts": now_iso(), "tools": used}
                    row["id"] = db.insert("chat", row)
                    yield {"type": "done", "message": row}
                    return
                except Exception as exc:
                    log.warning("OpenRouter %s NBA analysis failed (%s); falling back to Claude", self.cfg.nba_llm_model, type(exc).__name__)
                    if text_parts or not self.available:
                        yield {"type": "error", "message": f"{self.cfg.nba_llm_model} could not finish analysis ({type(exc).__name__})."}
                        return

            try:
                for _ in range(MAX_TOOL_ROUNDS):
                    async with self.client.beta.messages.stream(
                        model=self.cfg.claude_model,
                        max_tokens=16000,
                        betas=[FALLBACK_BETA],
                        fallbacks="default",
                        system=[{"type": "text", "text": CHAT_SYSTEM, "cache_control": {"type": "ephemeral"}}],
                        tools=TOOLS,
                        output_config={"effort": "medium"},
                        messages=messages,
                    ) as stream:
                        async for event in stream:
                            if event.type == "content_block_delta" and event.delta.type == "text_delta":
                                text_parts.append(event.delta.text)
                                yield {"type": "text", "delta": event.delta.text}
                        response = await stream.get_final_message()

                    if response.stop_reason == "refusal":
                        note = "\n\nI can't help with that request."
                        text_parts.append(note)
                        yield {"type": "text", "delta": note}
                        break
                    if response.stop_reason == "pause_turn":
                        messages.append({"role": "assistant", "content": response.content})
                        continue
                    calls = [b for b in response.content if b.type == "tool_use"]
                    if not calls:
                        break
                    if response.stop_reason == "max_tokens":
                        # A truncated tool input can parse as a valid partial object. Do not run it.
                        note = "\n\n(That reply was cut off before I could finish; please ask again.)"
                        text_parts.append(note)
                        yield {"type": "text", "delta": note}
                        break
                    results = []
                    for call in calls:
                        summary, content, is_error = await self._run_tool(call.name, call.input)
                        used.append({"name": call.name, "summary": summary})
                        yield {"type": "tool", "name": call.name, "summary": summary}
                        results.append({"type": "tool_result", "tool_use_id": call.id, "content": content, "is_error": is_error})
                    messages.append({"role": "assistant", "content": response.content})
                    messages.append({"role": "user", "content": results})
                    if text_parts and not text_parts[-1].endswith("\n"):
                        text_parts.append("\n\n")
                        yield {"type": "text", "delta": "\n\n"}
            except anthropic.AuthenticationError:
                yield {"type": "error", "message": "Claude rejected the API key. Check ANTHROPIC_API_KEY in .env."}
                return
            except anthropic.RateLimitError:
                yield {"type": "error", "message": "Claude is rate limited right now. Try again in a moment."}
                return
            except anthropic.APIStatusError as exc:
                yield {"type": "error", "message": f"Claude API error {exc.status_code}: {exc.message}"}
                return
            except anthropic.APIConnectionError:
                yield {"type": "error", "message": "Could not reach Claude. Check your connection."}
                return
            except ValueError as exc:  # tool input the SDK could not parse at all
                yield {"type": "error", "message": f"Claude sent a malformed tool call ({exc}). Please try again."}
                return

            text = "".join(text_parts).strip() or "(no reply)"
            row = {"role": "assistant", "text": text, "ts": now_iso(), "tools": used}
            row["id"] = db.insert("chat", row)
            yield {"type": "done", "message": row}

    async def interpret_guidance(self, text: str, memory_id: int) -> None:
        """Let Claude act on guidance typed into the memory box (not the chat)."""
        prompt = (
            f"New standing guidance from me: \"{text}\"\n\nIt is already saved as memory #{memory_id}, so do not save it "
            "again. If it implies playbook changes, make them. Reply in one or two sentences saying what you changed, "
            "or how it will be applied if no parameter fits."
        )
        reply = ""
        async for event in self.chat(prompt):
            if event["type"] == "done":
                reply = event["message"]["text"]
            elif event["type"] == "error":
                reply = ""
                break
        if reply:
            self.engine.decide("note", "Took your guidance on board", reply, source="claude", confidence=0.9, memory_ids=[memory_id])

    # --------------------------------------------------------------------- tools
    async def _run_tool(self, name: str, args: Any) -> tuple[str, str, bool]:
        """Returns (one-line summary for the UI, result content for Claude, is_error)."""
        spec = next((t for t in TOOLS if t["name"] == name), None)
        if spec is None:
            return f"unknown tool {name}", f"Unknown tool '{name}'", True
        err = validate(spec["input_schema"], args)
        if err:
            return f"{name}: invalid input", json.dumps({"INVALID_JSON": json.dumps(args, default=str), "error": err}), True
        try:
            summary, result = await getattr(self, f"_t_{name}")(**args)
            return summary, json.dumps(result, default=str), False
        except Exception as exc:  # report the failure to Claude rather than dropping the result
            return f"{name} failed", f"{type(exc).__name__}: {exc}", True

    async def _t_get_games(self) -> tuple[str, Any]:
        out = []
        for g in self.engine.games:
            ref = g.fanduel.total_line if g.fanduel else None
            near = [r for r in g.ladder if r.no_ask and ref and 4 <= r.strike - ref <= 20][:8]
            out.append({
                "game": g.label, "state": g.state, "period": g.period, "clock": g.clock, "total": g.total,
                "margin": g.margin, "pregame_total": g.pregame_total, "simulated": g.simulated,
                "projection": g.projection.__dict__ if g.projection else None,
                "fanduel": {"total_line": ref, "live": g.fanduel.live, "source": g.fanduel.source} if g.fanduel else None,
                "risk": {"level": g.risk.level, "flags": g.risk.flags},
                "on_the_floor": pattern_texts(g),
                "unders": [{"ticker": r.ticker, "strike": r.strike, "ask": r.no_ask, "bid": r.no_bid,
                            "model_p": round(r.p_under, 3), "edge": r.edge_under} for r in near],
                "quarters": [{k: v[k] for k in ("label", "status", "home_points", "away_points", "seconds_remaining", "projection")}
                             for v in g.quarter_view],
            })
        return f"looked at {len(out)} games", out

    async def _t_get_quarter_markets(self, game: str, quarter: int) -> tuple[str, Any]:
        found = next((g for g in self.engine.games if game.lower() in g.label.lower()), None)
        if found is None:
            raise ValueError(f"No game matching '{game}'")
        markets = found.quarter_markets.get(f"q{quarter}", {})
        view = found.quarter_view[quarter - 1] if len(found.quarter_view) >= quarter else {}

        def rows(kind: str) -> list[dict[str, Any]]:
            return [{"ticker": r.ticker, "yes": r.label("over"), "yes_ask": r.yes_ask, "no": r.label("under"), "no_ask": r.no_ask,
                     "model_p_yes": round(1 - r.p_under, 3)} for r in markets.get(kind, [])]

        return f"looked at Q{quarter} markets for {found.label}", {"game": found.label, "quarter": view, "totals": rows("total"), "spreads": rows("spread")}

    async def _t_get_players(self, game: str) -> tuple[str, Any]:
        found = next((g for g in self.engine.games if game.lower() in g.label.lower()), None)
        if found is None:
            raise ValueError(f"No game matching '{game}'")
        ctx = found.context or {}
        if not ctx:
            return f"no player data yet for {found.label}", {"game": found.label, "players": []}
        keep = ("name", "team", "on_court", "starter", "minutes", "points", "fgm", "fga", "tpm", "tpa", "ftm", "fta", "fouls", "plus_minus")
        players = [{k: p[k] for k in keep} for p in ctx.get("players", [])]
        return f"looked at the players in {found.label}", {
            "game": found.label, "teams": ctx.get("teams"), "notes": [n["text"] for n in ctx.get("notes", [])],
            "out_tonight": ctx.get("out"), "players": players,
        }

    async def _t_get_plays(self, game: str, quarter: Optional[int] = None) -> tuple[str, Any]:
        found = next((g for g in self.engine.games if game.lower() in g.label.lower()), None)
        if found is not None and found.plays:
            label, away, home, plays, source = found.label, found.away.abbr, found.home.abbr, found.plays, "live board"
        else:
            row = self.engine.archived_game(game)
            if row is None:
                if found is not None:
                    return f"no plays yet for {found.label}", {"game": found.label, "plays": ""}
                raise ValueError(f"No game matching '{game}' on the board or in the archive")
            label, away, home, plays, source = row["label"], row["away"], row["home"], row["plays"], f"archive ({row['start_time'][:10]})"
        text = play_lines(plays, quarter)
        n = text.count("\n") + 1 if text else 0
        where = f"Q{quarter}" if quarter and quarter <= 4 else f"OT{quarter - 4}" if quarter else "the game"
        return f"read {n} plays from {where} in {label}", {"game": label, "source": source, "score_order": f"{away}-{home}", "plays": text}

    async def _t_get_soccer(self, match: str = "") -> tuple[str, Any]:
        desk = self.soccer
        if desk is None:
            raise ValueError("The soccer desk is not running")
        if match:
            found = desk.find(match)
            if found is None:
                raise ValueError(f"No soccer match matching '{match}'")
            return f"briefed on {found.label}", desk.briefing(found)
        rows = []
        for m in desk.matches:
            card = desk.card(m)
            rows.append({
                "match": m.label, "league": card["league_name"], "state": m.state, "minute": m.clock, "kickoff": m.start_time,
                "score": f"{m.home.score}-{m.away.score}",
                "winner_yes_asks": {k: v["yes_ask"] for k, v in (card["winner"] or {}).items()},
                "kalshi_total_line": card["total_line"],
                "model": (m.projection or {}).get("match"),
            })
        return f"looked at {len(rows)} soccer matches", rows

    async def _t_get_positions(self) -> tuple[str, Any]:
        rows = self.engine.positions_api()
        return f"checked {len(rows)} open positions", rows

    async def _t_get_trades(self, limit: int = 20) -> tuple[str, Any]:
        rows = self.engine.trades_api(min(max(limit, 1), 100))
        return f"read {len(rows)} closed trades", rows

    async def _t_get_decisions(self, limit: int = 20, game: str = "") -> tuple[str, Any]:
        rows = self.engine.db.query("SELECT * FROM decisions ORDER BY id DESC LIMIT 300")
        if game:
            rows = [r for r in rows if game.lower() in (r["game_label"] or "").lower()]
        rows = rows[: min(max(limit, 1), 100)]
        return f"read {len(rows)} decisions", rows

    async def _t_search_memory(self, query: str) -> tuple[str, Any]:
        rows = self.engine.memory.list(q=query, limit=400)[:15] or self.engine.memory.recall([], text=query, k=10, touch=False)
        return f"searched memory for \"{query[:40]}\"", rows

    async def _t_save_guidance(self, text: str, tags: Optional[list[str]] = None, pinned: bool = False) -> tuple[str, Any]:
        mem = self.engine.memory.add("guidance", text, tags=[t.lower() for t in (tags or [])], importance=0.85, source="user", pinned=pinned)
        self.engine.hub.emit("memory", mem)
        return "saved guidance to memory", mem

    async def _t_forget_memory(self, memory_id: int) -> tuple[str, Any]:
        self.engine.memory.delete(memory_id)
        return f"deleted memory #{memory_id}", {"ok": True}

    async def _t_get_playbook(self) -> tuple[str, Any]:
        return "read the playbook", self.engine.playbook.to_api()

    async def _t_update_playbook(self, changes: Optional[list[dict[str, Any]]] = None, enabled: Optional[bool] = None) -> tuple[str, Any]:
        changed = self.engine.playbook.update(Q4_UNDER, enabled=enabled, params={c["key"]: c["value"] for c in (changes or [])})
        pretty = ", ".join(f"{k} {old:g} to {new:g}" for k, (old, new) in changed.items())
        if enabled is not None:
            pretty = (pretty + ", " if pretty else "") + ("strategy on" if enabled else "strategy off")
        if pretty:
            self.engine.decide("note", "Playbook updated", pretty, source="claude", confidence=1.0)
        return f"changed playbook: {pretty or 'nothing'}", {"changed": {k: {"old": o, "new": n} for k, (o, n) in changed.items()}, "enabled": self.engine.playbook.enabled(Q4_UNDER)}

    async def _t_get_learning(self) -> tuple[str, Any]:
        state = self.engine.learning_state()
        state["arms"] = [a for a in state["arms"] if a["n"] or a["sim_n"]]
        state["quarters"]["cells"] = [c for c in state["quarters"]["cells"] if c["n"] >= 10]
        state.pop("equity_curve")
        return "read what the learner has concluded", state

    async def _t_set_agent(self, enabled: bool) -> tuple[str, Any]:
        await self.engine.update_settings({"agent_enabled": enabled})
        return "started the agent" if enabled else "paused the agent", {"agent_enabled": enabled}

    async def _t_close_position(self, position_id: int) -> tuple[str, Any]:
        trade = await self.engine.close_position(position_id, reason="manual")
        return f"closed position #{position_id} for {trade['pnl']:+.2f}", trade

    async def _t_place_order(self, ticker: str, side: str, stake: float) -> tuple[str, Any]:
        from .policy import size_order

        game = next((g for g in self.engine.games if g.rung(ticker)), None)
        if game is None:
            raise ValueError(f"No market with ticker {ticker}")
        ask = game.rung(ticker).ask(side)
        if ask is None:
            raise ValueError("No offer on that side right now")
        stake = min(float(stake), float(self.engine.settings["max_stake_per_trade"]))
        contracts, _, _ = size_order(stake, ask)
        pos = await self.engine.manual_order(ticker, side, contracts, ask)
        return f"bought {pos['contracts']} {side} {pos['strike']:g} at {pos['entry_price']}c", pos
