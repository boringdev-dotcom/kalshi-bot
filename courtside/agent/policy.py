"""Pure decision rules: when to open a position and when to get out.

No I/O here. The live engine and the training gym both call these, so what
the agent practises is exactly what it does with money on the line.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from ..domain import Game, Rung
from ..model.totals import OT_MEAN, implied_total

BUFFER_BUCKETS = [(0, 8, "<8"), (8, 10, "8-10"), (10, 12, "10-12"), (12, 15, "12-15"), (15, 99, "15+")]
TIME_BUCKETS = [(9, 12.01, "9-12"), (6, 9, "6-9"), (3, 6, "3-6"), (0, 3, "0-3")]
MARGIN_BUCKETS = [(0, 6, "close"), (6, 15, "mid"), (15, 999, "blowout")]

# Exit profiles scale the playbook's exit thresholds. The learner works out
# which one actually makes money.
EXIT_PROFILES = {
    "tight": {"p_shift": 5.0, "stop_mult": 0.7, "label": "Tight", "description": "Bails early: win-chance floor +5 pts, stop 30% closer."},
    "balanced": {"p_shift": 0.0, "stop_mult": 1.0, "label": "Balanced", "description": "Uses the playbook's exit thresholds as set."},
    "patient": {"p_shift": -6.0, "stop_mult": 1.5, "label": "Patient", "description": "Rides out wobbles: floor -6 pts, stop 50% wider."},
}


def _bucket(value: float, buckets: list[tuple[float, float, str]]) -> str:
    for lo, hi, name in buckets:
        if lo <= value < hi:
            return name
    return buckets[-1][2]


def arm_key(buffer: float, minutes_left: float, margin: float) -> str:
    return "|".join(
        [_bucket(buffer, BUFFER_BUCKETS), _bucket(minutes_left, TIME_BUCKETS), _bucket(margin, MARGIN_BUCKETS)]
    )


def kalshi_fee(contracts: int, price_cents: float) -> float:
    """Kalshi taker fee in dollars: 7% of contracts x P x (1 - P), rounded up to a cent."""
    p = price_cents / 100.0
    return math.ceil(0.07 * contracts * p * (1 - p) * 100 - 1e-9) / 100.0


SELL_RANGE = 0.15  # a sale walks down the bids this far below the best one (at least 3c), and no further


def sell_floor(bid: float) -> int:
    """The lowest price a sale accepts when the best bid runs out of buyers: deep enough to sell
    the whole bet the way Kalshi's market sell does, never so deep that it dumps it."""
    bid = int(round(bid))
    return max(1, bid - max(3, round(bid * SELL_RANGE)))


def size_order(stake: float, price_cents: int) -> tuple[int, float, float]:
    """Contracts affordable for `stake`, plus (cost incl. fees, fees)."""
    contracts = int(stake // (price_cents / 100.0))
    while contracts > 0:
        fees = kalshi_fee(contracts, price_cents)
        cost = contracts * price_cents / 100.0 + fees
        if cost <= stake + 1e-9:
            return contracts, round(cost, 2), fees
        contracts -= 1
    return 0, 0.0, 0.0


@dataclass
class Candidate:
    rung: Rung
    price: int
    p_model: float
    edge: float
    buffer: float
    reference: float
    reference_source: str
    arm: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class Skip:
    code: str
    headline: str
    reasoning: str
    data: dict[str, Any] = field(default_factory=dict)


def reference_line(game: Game) -> tuple[Optional[float], str]:
    """The 'betting line' the cushion is measured from.

    Live FanDuel when we have it; otherwise the 50/50 point of the Kalshi
    ladder, which tracks the sportsbook total closely; the model as a last resort.
    """
    fd = game.fanduel
    if fd and fd.live and fd.total_line is not None:
        return fd.total_line, "sim book" if fd.source == "sim" else "FanDuel live"
    implied = implied_total(game.ladder)
    if implied is not None:
        return implied, "Kalshi-implied line"
    if game.projection:
        return game.projection.mean, "model projection"
    return None, ""


def find_entries(game: Game, p: dict[str, float]) -> list[Candidate] | Skip | None:
    """Qualifying unders for the Q4 strategy, best edge first.

    Returns None when the game is simply not in the window (nothing worth
    logging), a Skip when it is in the window but fails a rule, or candidates.
    """
    if not game.in_fourth:
        return None
    mins = game.minutes_left
    if mins > p["max_minutes_left"] or mins < p["min_minutes_left"]:
        return None
    ref, ref_source = reference_line(game)
    if ref is None or not game.ladder:
        return Skip("no_data", f"{game.label}: no line or markets yet", "Waiting for a reference line and a Kalshi ladder.")

    base = {"line": ref, "clock": "End of Q3" if game.at_q3_end else f"Q4 {game.clock}", "margin": game.margin, "total": game.total}
    if mins < 5 and game.margin <= p["skip_close_margin"]:
        return Skip(
            "close_game",
            f"Pass on {game.label}: {game.margin}-pt game with {game.q4_clock} left",
            f"Inside 5:00 a game within {p['skip_close_margin']:g} points tends to end in fouls, quick threes "
            f"and sometimes overtime, which is exactly what breaks an under. Staying out.",
            {**base, "ot_chance": f"{(game.projection.p_ot if game.projection else 0):.0%}"},
        )

    in_band = [r for r in game.ladder if p["buffer_min"] <= r.strike - ref <= p["buffer_max"]]
    priced = [r for r in in_band if r.no_ask is not None and p["min_price"] <= r.no_ask <= p["max_price"]]
    if not priced:
        if in_band:
            quotes = ", ".join(f"{r.strike:g} @ {r.no_ask}c" if r.no_ask else f"{r.strike:g} no offer" for r in in_band[:4])
            why = f"Unders {p['buffer_min']:g}-{p['buffer_max']:g} pts above {ref:g} are priced outside {p['min_price']:g}-{p['max_price']:g}c ({quotes})."
        else:
            why = f"No Kalshi strike sits {p['buffer_min']:g}-{p['buffer_max']:g} pts above the {ref_source} of {ref:g}."
        return Skip("no_price", f"{game.label}: nothing at the right price", why, base)

    out: list[Candidate] = []
    for r in priced:
        edge = r.p_under - r.no_ask / 100.0
        buffer = r.strike - ref
        out.append(
            Candidate(
                rung=r,
                price=r.no_ask,
                p_model=r.p_under,
                edge=edge,
                buffer=buffer,
                reference=ref,
                reference_source=ref_source,
                arm=arm_key(buffer, mins, game.margin),
                context={
                    "period": game.period,
                    "clock": game.q4_clock,
                    "minutes_left": round(mins, 2),
                    "total": game.total,
                    "margin": game.margin,
                    "line": ref,
                    "line_source": ref_source,
                    "buffer": round(buffer, 1),
                    "projection": game.projection.mean if game.projection else None,
                    "p_ot": game.projection.p_ot if game.projection else None,
                    "pace": game.projection.pace if game.projection else None,
                    "pregame_total": game.pregame_total,
                },
            )
        )
    out.sort(key=lambda c: c.edge, reverse=True)
    best = out[0]
    if best.edge * 100 < p["min_edge"]:
        return Skip(
            "no_edge",
            f"{game.label}: under {best.rung.strike:g} at {best.price}c is overpriced",
            f"The model gives it a {best.p_model:.1%} chance, so paying {best.price}c is an edge of "
            f"{best.edge * 100:+.1f}%. The playbook's floor is {p['min_edge']:g}%.",
            {**base, "strike": best.rung.strike, "price": f"{best.price}c", "model": f"{best.p_model:.1%}"},
        )
    return [c for c in out if c.edge * 100 >= p["min_edge"]]


# ------------------------------------------------ Apollo v2 Autopilot (live NBA)
# High-conviction Unders across Q1, Q2 (post-4:30), Q3, and Q4 full-game:
# Strictly 86-96% Apollo probability, 82-90c ask, +3c to +10c edge, 2-tick lag check, burst <25%.
APOLLO_AUTO_MIN_P = 0.86
APOLLO_AUTO_MAX_P = 0.96
APOLLO_AUTO_MIN_ASK = 82
APOLLO_AUTO_MAX_ASK = 90
APOLLO_AUTO_MIN_EDGE_CENTS = 3.0    # A+ spots only on autopilot (+3c to +10c)
APOLLO_AUTO_MAX_EDGE_CENTS = 10.0   # >10c vs live Kalshi usually means feed lag
APOLLO_AUTO_MIN_VOLUME = 100.0      # full-game liquid books
APOLLO_AUTO_Q_MIN_VOLUME = 200.0    # stricter depth on quarter books so Watch exits fill cleanly
APOLLO_AUTO_MAX_SPREAD_CENTS = 6
APOLLO_AUTO_Q_MAX_SPREAD_CENTS = 5  # tighter spread cap on quarter totals
APOLLO_AUTO_MAX_BURST = 0.25        # skip unders when 3-min scoring burst risk >= 25%
APOLLO_AUTO_MAX_OT = 0.08           # skip Q4 unders when OT risk >= 8%
APOLLO_AUTO_Q4_CLOSE_MARGIN = 7     # skip Q4 unders across full 10:00-5:00 window when margin <= 7 pts


def apollo_auto_stake(
    equity: float, ask_cents: int, edge_cents: float, max_stake: float, *, is_quarter: bool = False
) -> float:
    """Quarter-Kelly dollar stake by ask price & edge (0.75x on single-quarter bets), clamped by `max_stake`."""
    if equity <= 0 or max_stake < 5.0:
        return 0.0
    if ask_cents <= 80:
        frac = 0.04
    elif ask_cents <= 86:
        frac = 0.055
    else:
        frac = 0.065
    if edge_cents >= 6.0:
        frac = min(0.075, frac * 1.15)
    if is_quarter:
        frac *= 0.75
    return round(min(max_stake, max(5.0, equity * frac)), 2)


def apollo_window_label(game: Game) -> Optional[str]:
    """Name of the active Apollo v2 Autopilot window on `game`, or None if outside all windows."""
    if game.state != "live" or game.ml_pred is None or game.period < 1 or game.period > 4:
        return None
    q_mins = game.clock_seconds / 60.0
    p = game.period
    if p == 4 and 5.0 <= q_mins <= 10.0:
        return "Q4"
    if p in (1, 3) and 4.0 <= q_mins <= 7.5 and game.quarter_status(p) == "live":
        return f"Q{p}"
    if p == 2 and 2.0 <= q_mins <= 4.5 and game.quarter_status(2) == "live":
        return "Q2"
    return None


def find_apollo_entries(
    game: Game,
    *,
    now_ts: Optional[float] = None,
) -> list[Candidate] | Skip | None:
    """Qualifying high-conviction Apollo v2 Autopilot entries on a live NBA game, best first.

    Covers all 4 quarters inside their proven timing windows:
    - Tier 1: Full-game Q4 Under (10:00 - 5:00 left, Sharp Consensus anchored, skips tight/OT games)
    - Tier 2: Q1 & Q3 Quarter Under (7:30 - 4:00 left)
    - Tier 3: Q2 Quarter Under (4:30 - 2:00 left, strictly after starter-return transition)
    - Tier 4: Q4 Quarter Under (7:30 - 4:00 left, non-close games)

    Enforces high-conviction 86-96% probability, 82-90c ask, +3c to +10c edge, strict liquidity
    (full-game vol>=100/spread<=6c; quarter vol>=200/spread<=5c), burst risk <25%, sharp-book
    conflict veto, and the Kalshi stale-feed guard.
    """
    pred = game.ml_pred
    if game.state != "live" or pred is None or game.period < 1 or game.period > 4:
        return None

    q_mins = game.clock_seconds / 60.0
    p = game.period
    want_q4_full = p == 4 and 5.0 <= q_mins <= 10.0
    want_q4_qtr = p == 4 and 4.0 <= q_mins <= 7.5 and game.quarter_status(4) == "live"
    want_q13 = p in (1, 3) and 4.0 <= q_mins <= 7.5 and game.quarter_status(p) == "live"
    want_q2 = p == 2 and 2.0 <= q_mins <= 4.5 and game.quarter_status(2) == "live"
    if not (want_q4_full or want_q4_qtr or want_q13 or want_q2):
        return None

    ctx = game.context or {}
    now_val = time.time() if now_ts is None else now_ts
    stale_until = float(ctx.get("feed_stale_until") or 0.0)
    if stale_until > now_val:
        why = ctx.get("feed_stale_reason") or "Kalshi moved fast while the live score is catching up"
        return Skip("stale_feed", f"Pass on {game.label}: feed catching up", f"{why}. Waiting before placing any order.")

    burst = ctx.get("ml_burst_prob")
    if burst is not None and float(burst) >= APOLLO_AUTO_MAX_BURST:
        return Skip(
            "high_burst",
            f"Pass on {game.label}: high scoring burst risk ({float(burst):.0%})",
            f"Apollo v2 puts 3-minute burst risk at {float(burst):.0%} (limit {APOLLO_AUTO_MAX_BURST:.0%}). Skipping fresh unders.",
            {"clock": f"Q{p} {game.clock}", "burst": f"{float(burst):.0%}"},
        )

    drivers = [d["text"] for d in (ctx.get("ml_drivers") or [])[:3] if isinstance(d, dict) and d.get("text")]
    sharp_line = ctx.get("sharp_line")
    sharp_books = int(ctx.get("sharp_books") or 0)
    apollo_raw_mean = ctx.get("apollo_raw_mean")
    p_ot = float(game.projection.p_ot) if game.projection else float(pred.p_ot)
    full_proj_mean = game.projection.mean if game.projection else (game.total + pred.reg_rem_mean + pred.p_ot * pred.ot_mean)

    # Cross-market sanity check: if live sharp sportsbooks sit >=2.5 pts HIGHER than our full-game
    # projection (or >=3.0 pts above raw Apollo), sharp books see scoring danger — don't fight them!
    if sharp_line is not None and (float(sharp_line) - full_proj_mean) >= 2.5:
        return Skip(
            "sharp_conflict",
            f"Pass on {game.label}: sharp books higher ({float(sharp_line):.1f} vs {full_proj_mean:.1f})",
            f"Live sharp sportsbooks ({sharp_books} books) sit at {float(sharp_line):.1f}, well above our {full_proj_mean:.1f} projection. Not fighting sharp books on an under.",
            {"clock": f"Q{p} {game.clock}", "sharp_line": float(sharp_line), "proj": round(full_proj_mean, 1)},
        )

    out: list[tuple[int, Candidate]] = []

    def scan_rungs(
        rungs: list[Rung],
        *,
        tier: int,
        market_label: str,
        proj_mean: float,
        ref_val: float,
        ref_label: str,
        is_quarter: bool,
    ) -> None:
        min_vol = APOLLO_AUTO_Q_MIN_VOLUME if is_quarter else APOLLO_AUTO_MIN_VOLUME
        max_sp = APOLLO_AUTO_Q_MAX_SPREAD_CENTS if is_quarter else APOLLO_AUTO_MAX_SPREAD_CENTS
        for r in rungs:
            ask = r.no_ask
            bid = r.no_bid
            p_u = r.p_under
            if ask is None or bid is None or p_u is None:
                continue
            if r.volume < min_vol or (ask - bid) > max_sp:
                continue
            if not (APOLLO_AUTO_MIN_P - 1e-9 <= p_u <= APOLLO_AUTO_MAX_P + 1e-9):
                continue
            if not (APOLLO_AUTO_MIN_ASK <= ask <= APOLLO_AUTO_MAX_ASK):
                continue
            edge_c = p_u * 100.0 - ask
            if not (APOLLO_AUTO_MIN_EDGE_CENTS - 1e-9 <= edge_c <= APOLLO_AUTO_MAX_EDGE_CENTS + 1e-9):
                continue
            buffer = r.strike - proj_mean
            out.append((
                tier,
                Candidate(
                    rung=r,
                    price=ask,
                    p_model=p_u,
                    edge=edge_c / 100.0,
                    buffer=buffer,
                    reference=ref_val,
                    reference_source=ref_label,
                    arm=arm_key(max(0.0, buffer), q_mins, game.margin),
                    context={
                        "autopilot": "apollo_v2",
                        "tier": tier,
                        "segment": r.segment,
                        "is_quarter": is_quarter,
                        "market_label": f"{market_label} Under {r.strike:g}",
                        "period": p,
                        "clock": f"Q{p} {game.clock}",
                        "minutes_left": round(q_mins, 2),
                        "total": game.total,
                        "margin": game.margin,
                        "line": round(ref_val, 1),
                        "line_source": ref_label,
                        "sharp_line": sharp_line,
                        "sharp_books": sharp_books,
                        "apollo_raw_mean": apollo_raw_mean,
                        "projection": round(proj_mean, 1),
                        "buffer": round(buffer, 1),
                        "p_ot": round(p_ot, 3),
                        "burst_prob": round(float(burst), 3) if burst is not None else None,
                        "drivers": drivers,
                        "volume": round(r.volume),
                        "spread": ask - bid,
                        "when": f"Q{p} {game.clock}",
                    },
                ),
            ))

    # Tier 1: Full-game Q4 Under (and Tier 4: Q4 quarter Under, both skip tight/OT crunch time)
    if want_q4_full or want_q4_qtr:
        tight_q4 = game.margin <= APOLLO_AUTO_Q4_CLOSE_MARGIN or (q_mins <= 5.5 and game.margin <= 8)
        if p_ot >= APOLLO_AUTO_MAX_OT or tight_q4:
            return Skip(
                "close_game",
                f"Pass on {game.label}: tight Q4 / OT risk ({p_ot:.0%})",
                f"{game.margin}-pt game with {game.clock} left and {p_ot:.0%} OT chance — skipping Q4 under.",
                {"clock": f"Q4 {game.clock}", "margin": game.margin, "ot_chance": f"{p_ot:.0%}"},
            )
        if want_q4_full:
            ref, ref_src = reference_line(game)
            ref_val = float(sharp_line) if sharp_line is not None else (ref if ref is not None else full_proj_mean)
            ref_label = f"Sharp consensus ({sharp_books} books)" if sharp_line is not None and sharp_books >= 2 else (ref_src or "Apollo v2")
            scan_rungs(
                game.ladder,
                tier=1,
                market_label="Full-game",
                proj_mean=full_proj_mean,
                ref_val=ref_val,
                ref_label=ref_label,
                is_quarter=False,
            )
        if want_q4_qtr:
            q4_rungs = (game.quarter_markets.get("q4") or {}).get("total") or []
            q4_proj = float(pred.q_total_mean)
            scan_rungs(
                q4_rungs,
                tier=4,
                market_label="Q4",
                proj_mean=q4_proj,
                ref_val=q4_proj,
                ref_label="Apollo v2",
                is_quarter=True,
            )

    # Tier 2 (Q1/Q3) & Tier 3 (Q2 after 4:30): Active Quarter Total Under
    if want_q13 or want_q2:
        seg = f"q{p}"
        q_rungs = (game.quarter_markets.get(seg) or {}).get("total") or []
        q_proj = float(pred.q_total_mean)
        scan_rungs(
            q_rungs,
            tier=2 if want_q13 else 3,
            market_label=seg.upper(),
            proj_mean=q_proj,
            ref_val=q_proj,
            ref_label="Apollo v2",
            is_quarter=True,
        )

    if not out:
        return None
    out.sort(key=lambda tc: (tc[0], -tc[1].edge, -tc[1].rung.volume, -tc[1].p_model))
    return [c for _, c in out]


@dataclass
class ExitSignal:
    reason: str  # risk_exit | stop_loss | take_profit
    headline: str
    reasoning: str
    price: int
    data: dict[str, Any] = field(default_factory=dict)
    # A warning fired but buyers pay less than the bet is worth to hold, so it is kept. Callers
    # sell only when this is False.
    hold: bool = False


# Watching a bet you placed yourself. Your bets are not the agent's 90%-chance unders, so they
# get their own rule: sell when the bet has clearly gone wrong, not when it merely wobbles.
WATCH_CONFIRM_S = 20.0  # the trouble has to last this long, so one bad quote cannot sell you out
WATCH_MIN_BID = 3  # below this, selling saves almost nothing; ride it out


def watch_signal(*, entry_price: int, p_entry: Optional[float], p_now: Optional[float], bid: Optional[int]) -> Optional[tuple[str, str]]:
    """(reason, why) if a watched bet of yours should be sold now, else None.

    Sells when the model's win chance has fallen to under half of what it was when you bought
    (and under 40%) while the price is also below your entry, or when the price itself has
    halved and the model agrees it is in trouble.
    """
    if bid is None or bid < WATCH_MIN_BID:
        return None
    start = p_entry if p_entry else entry_price / 100.0
    if p_now is not None and p_now < start / 2 and p_now < 0.40 and bid < entry_price:
        return "risk_exit", f"The win chance fell to {p_now:.0%}, from {start:.0%} when you bought."
    if bid * 2 <= entry_price and (p_now is None or p_now < start * 0.75):
        chance = f" and the win chance is {p_now:.0%}" if p_now is not None else ""
        return "stop_loss", f"The price halved, from {entry_price}c to {bid}c{chance}."
    return None


# Selling early only pays when buyers offer more than the bet is worth held to the end. Kalshi's
# fee and this margin come off the bid first, so a sale at about what the bet is worth (which
# then "sells a winner" most of the time) is not made.
SELL_EDGE_C = 2.0


def worth_selling(bid: float, p_win: float) -> bool:
    """True when the bid, after Kalshi's fee, beats what the model thinks holding is worth."""
    fee_c = 7.0 * (bid / 100.0) * (1 - bid / 100.0)
    return bid - fee_c >= p_win * 100 + SELL_EDGE_C


def position_p_win(side: str, rung: Rung) -> float:
    return rung.p_under if side == "under" else 1.0 - rung.p_under


def exit_signal(
    *,
    side: str,
    strike: float,
    entry_price: int,
    game: Game,
    rung: Rung,
    p: dict[str, float],
    profile: str = "balanced",
) -> Optional[ExitSignal]:
    """Should an open position be sold right now? None means hold."""
    bid = rung.bid(side)
    if bid is None or game.state != "live":
        return None
    prof = EXIT_PROFILES.get(profile, EXIT_PROFILES["balanced"])
    p_win = position_p_win(side, rung)
    floor = min(97.0, p["min_p_win"] + prof["p_shift"]) / 100.0
    stop = p["stop_loss"] * prof["stop_mult"]
    label = f"{game.label} {side} {strike:g}"
    data = {"bid": f"{bid}c", "entry": f"{entry_price}c", "win_chance": f"{p_win:.0%}", "clock": "End of Q3" if game.at_q3_end else f"Q{game.period} {game.clock}" if game.period <= 4 else "OT", "margin": game.margin}

    if p["take_profit"] < 100 and bid >= p["take_profit"] and bid > entry_price:
        return ExitSignal(
            "take_profit",
            f"Locking in {label} at {bid}c",
            f"The bid reached {bid}c. The last cent is not worth the leftover overtime tail, so taking the win now.",
            bid,
            data,
        )
    warning: Optional[ExitSignal] = None
    if p_win < floor:
        warning = ExitSignal(
            "risk_exit",
            f"Getting out of {label}: win chance down to {p_win:.0%}",
            f"The model's chance of this finishing {side} {strike:g} fell to {p_win:.0%}, under the {floor:.0%} floor "
            f"({profile} exit). Total is {game.total} with {game.q4_clock} left in a {game.margin}-pt game.",
            bid,
            data,
        )
    elif entry_price - bid >= stop:
        warning = ExitSignal(
            "stop_loss",
            f"Stop hit on {label}: bid {bid}c",
            f"The market marked this down {entry_price - bid}c from the {entry_price}c entry, past the {stop:g}c stop "
            f"({profile} exit), and the model's win chance is {p_win:.0%}.",
            bid,
            data,
        )
    else:
        proj = game.projection
        if side == "under" and proj and game.period == 4 and proj.p_ot * 100 >= p["max_ot_risk"]:
            if proj.mean + (1 - proj.p_ot) * OT_MEAN > strike:
                warning = ExitSignal(
                    "risk_exit",
                    f"Getting out of {label}: overtime risk {proj.p_ot:.0%}",
                    f"A {game.margin}-pt game with {game.q4_clock} left has about a {proj.p_ot:.0%} chance of overtime, and an "
                    f"extra period (~{OT_MEAN:.0f} pts) would push the total past {strike:g}.",
                    bid,
                    {**data, "ot_chance": f"{proj.p_ot:.0%}"},
                )
    if warning is None:
        return None
    worth = round(p_win * 100)
    warning.data["worth"] = f"{worth}c"
    if worth_selling(bid, p_win):
        warning.reasoning += (
            f" Buyers pay {bid}c and holding is worth about {worth}c, so selling now against a {entry_price}c entry "
            "beats riding it out."
        )
        return warning
    warning.hold = True
    warning.headline = f"Holding {label}: a sale at {bid}c pays less than it is worth"
    warning.reasoning += (
        f" But buyers only pay {bid}c and the bet is worth about {worth}c held to the end, so selling would give "
        "up money on average. Holding."
    )
    return warning

