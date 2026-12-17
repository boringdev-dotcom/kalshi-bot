"""Watching bets the owner placed themselves.

Claude makes the call: it reads the game and says sell or hold. This module decides when it is
worth asking (first look, the game turning, the win chance sliding, the numbers raising an
alarm, or simply time passing, sooner the more worried it was last time) and keeps its last read
for the app. The fixed rule in policy.watch_signal only steps in when Claude cannot be reached.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Optional

MIN_GAP_S = 45.0  # normal cooldown between Watch reviews of the same bet
URGENT_GAP_S = 10.0  # fast-wakeup cooldown when Apollo flags a sell or win chance plunges
EVERY_S = {"low": 420.0, "medium": 180.0, "high": 60.0}  # look again sooner the more worried the last read was
SLIDE = 0.10  # a fall in win chance this big since the last look is worth a fresh one
PLUNGE = 0.20  # a steep fall this big since the last look bypasses the 45s cooldown
CONSISTENCY_CENTS = 10  # a "sell" whose own win estimate is worth this much more than the bid is not a sell


@dataclass
class WatchState:
    reviewed_at: float = -1e9  # time.monotonic() of the last look
    p_at_review: Optional[float] = None
    signature: str = ""
    urgent_at_review: bool = False  # whether the previous review was already escalated
    every: float = EVERY_S["medium"]
    task: Optional[asyncio.Task] = None
    note: Optional[dict[str, Any]] = None  # Claude's last read, shown on the bet
    failed: bool = False  # the last look got no answer, so the fixed rule is on duty
    # Live ML trajectory tracking for the trained Watch Hold/Sell model
    p_history: list[float] = field(default_factory=list)
    p_min: Optional[float] = None
    ml_streak: int = 0
    ml_read: Optional[dict[str, Any]] = None
    last_snap_at: float = -1e9


class BetWatcher:
    def __init__(self) -> None:
        self.states: dict[int, WatchState] = {}

    def track_p(self, bet_id: int, p_now: float) -> tuple[float, float, float]:
        """Update win-probability trajectory for `bet_id`; returns (p_prev, p_3step, p_min)."""
        st = self.states.setdefault(bet_id, WatchState())
        p_prev = st.p_history[-1] if st.p_history else p_now
        p_3step = st.p_history[-3] if len(st.p_history) >= 3 else (st.p_history[0] if st.p_history else p_now)
        st.p_history.append(p_now)
        if len(st.p_history) > 30:
            st.p_history = st.p_history[-30:]
        st.p_min = p_now if st.p_min is None else min(st.p_min, p_now)
        return p_prev, p_3step, st.p_min

    def why_now(
        self,
        bet_id: int,
        *,
        p_now: Optional[float],
        signature: str,
        alarm: bool,
        now: float,
        ml_wake: Optional[str] = None,
        urgent: bool = False,
        skip_routine: bool = False,
        ml_gated: bool = False,
    ) -> Optional[str]:
        """Why the agent should look at this bet now, or None if it is not time."""
        st = self.states.setdefault(bet_id, WatchState())
        if st.task is not None and not st.task.done():
            return None
        since = now - st.reviewed_at
        if ml_gated:
            # Pure Apollo-gated mode: ONLY Apollo's trained watch_loss.lgb (ml_wake) wakes the LLM.
            # No hardcoded alarm, plunge, slide, signature, or routine-timer wakeups.
            if not ml_wake:
                return None
            fresh_urgent = urgent and not st.urgent_at_review
            min_gap = URGENT_GAP_S if fresh_urgent else MIN_GAP_S
            if since < min_gap:
                return None
            return ml_wake

        plunge = (
            p_now is not None
            and st.p_at_review is not None
            and st.p_at_review - p_now >= PLUNGE
        )
        # Fast-wakeup (10s) on a fresh sell escalation or a >=20% probability plunge,
        # without tight-looping if the agent already reviewed this alert and chose hold.
        fresh_urgent = (urgent and not st.urgent_at_review) or plunge
        min_gap = URGENT_GAP_S if fresh_urgent else MIN_GAP_S
        if since < min_gap:
            return None
        if st.reviewed_at < 0:
            return "First look: the owner just asked you to watch this bet."
        reasons = []
        if alarm:
            reasons.append("Alarm: the price and the model have both moved hard against this bet.")
        if ml_wake:
            reasons.append(ml_wake)
        if signature != st.signature:
            reasons.append(f"The game changed: now {signature} (was {st.signature}).")
        if p_now is not None and st.p_at_review is not None and st.p_at_review - p_now >= SLIDE:
            if plunge:
                reasons.append(
                    f"Urgent plunge: the model's win chance dropped from {st.p_at_review:.0%} to {p_now:.0%} since your last look."
                )
            else:
                reasons.append(f"The model's win chance slid from {st.p_at_review:.0%} to {p_now:.0%} since your last look.")
        if reasons:
            return " ".join(reasons)
        if skip_routine:
            return None
        return "Routine check." if since >= st.every else None

    def ml_note(self, bet_id: int) -> Optional[dict[str, Any]]:
        st = self.states.get(bet_id)
        return st.ml_read if st else None

    def seed_opened(self, bet_id: int, *, p_now: float, signature: str, now: float) -> None:
        """Initialize WatchState for a bet the Autonomous Brain just opened so it does not
        immediately trigger a redundant 'First look' review seconds after entry."""
        st = self.states.setdefault(bet_id, WatchState())
        st.reviewed_at = now
        st.p_at_review = p_now
        st.signature = signature
        st.urgent_at_review = False
        st.every = EVERY_S["medium"]

    def start(
        self,
        bet_id: int,
        job: Awaitable[Any],
        *,
        p_now: Optional[float],
        signature: str,
        now: float,
        urgent: bool = False,
    ) -> None:
        st = self.states.setdefault(bet_id, WatchState())
        st.reviewed_at, st.p_at_review, st.signature, st.urgent_at_review = now, p_now, signature, urgent
        st.task = asyncio.ensure_future(job)

    def record(self, bet_id: int, verdict: Optional[dict[str, Any]], at: str) -> None:
        st = self.states.setdefault(bet_id, WatchState())
        if verdict is None:
            st.failed = True
            return
        st.failed = False
        st.every = EVERY_S.get(verdict["concern"], EVERY_S["medium"])
        st.note = {"action": verdict["action"], "reason": verdict["reason"], "concern": verdict["concern"],
                   "win_chance": verdict["win_chance"], "at": at}

    def failed(self, bet_id: int) -> bool:
        st = self.states.get(bet_id)
        return bool(st and st.failed)

    def note(self, bet_id: int) -> Optional[dict[str, Any]]:
        st = self.states.get(bet_id)
        return st.note if st else None

    def forget(self, bet_id: int) -> None:
        self.states.pop(bet_id, None)


HEALTHY_WIN_FLOOR = 0.70  # never sell a watched bet rated >= 70% on a minor wobble
MINOR_WOBBLE_CENTS = 8    # within 8c of entry is a normal wobble, not a collapse
AUTOPILOT_SELL_MAX_BID = 65   # NBA Autopilot Unders only sell on real breakdowns (bid <= 65c and >= 15c drop)
AUTOPILOT_SELL_MIN_DROP = 15
AUTOPILOT_OT_OVERRIDE = 0.15  # live Q4 full-game OT risk >= 15% can bypass the 65c floor
LATE_WINNING_LOCK_S = 45.0    # never dump an Under that is still winning inside the final 45s


def checked(
    verdict: dict[str, Any],
    bid: Optional[int],
    *,
    apollo_healthy: bool = False,
    apollo_p_win: Optional[float] = None,
    entry_price: Optional[int] = None,
    autopilot_under: bool = False,
    ot_emergency: bool = False,
    late_winning: bool = False,
) -> dict[str, Any]:
    """Enforce hard Watch guardrails on a Claude sell verdict.

    1. Late-winning lock: never sell an Under still winning inside the final 45s (thin closing book).
    2. Consistency: never sell when Claude's own win estimate beats the bid by 10c+.
    3. Apollo gate (NBA): on Autopilot bets, only unlock sells when Apollo's trained Watch model
       fires `recommend_sell` (or hard alarm / Q4 OT emergency); never let the LLM overrule Hold.
    4. Healthy-favorite floor: never sell a bet still rated >= 70% on a minor wobble near entry.
    5. Autopilot breakdown floor: live NBA Autopilot Unders only exit once bid <= 65c and down >= 15c
       from entry (unless live Q4 full-game OT danger >= 15%).
    """
    if verdict["action"] != "sell":
        return verdict
    if late_winning:
        return {**verdict, "action": "hold", "concern": "medium",
                "reason": f"{verdict['reason']} (Held: still winning inside the final {int(LATE_WINNING_LOCK_S)}s — not crossing a thin closing book.)"}
    if bid is None or verdict["win_chance"] * 100 >= bid + CONSISTENCY_CENTS:
        worth = f"{verdict['win_chance']:.0%}"
        return {**verdict, "action": "hold", "concern": "high",
                "reason": f"{verdict['reason']} (Held anyway: it rates the bet at {worth}, worth more than the "
                          f"{'missing' if bid is None else f'{bid}c'} bid.)"}
    if apollo_healthy:
        ap = f" at {apollo_p_win:.0%}" if apollo_p_win is not None else ""
        return {**verdict, "action": "hold", "concern": "medium",
                "reason": f"{verdict['reason']} (Held by Apollo v2: trained Watch model says Hold{ap} — selling at {bid}c does not beat holding.)"}
    best_p = max(verdict["win_chance"], apollo_p_win or 0.0)
    if entry_price is not None and best_p >= HEALTHY_WIN_FLOOR and bid >= entry_price - MINOR_WOBBLE_CENTS:
        return {**verdict, "action": "hold", "concern": "medium",
                "reason": f"{verdict['reason']} (Held anyway: {best_p:.0%} win chance at {bid}c vs {entry_price}c entry is a normal wobble, not a collapse.)"}
    if autopilot_under and not ot_emergency:
        drop = (entry_price - bid) if entry_price is not None else AUTOPILOT_SELL_MIN_DROP
        if bid > AUTOPILOT_SELL_MAX_BID or drop < AUTOPILOT_SELL_MIN_DROP:
            vs = f" vs {entry_price}c entry" if entry_price is not None else ""
            return {**verdict, "action": "hold", "concern": "medium",
                    "reason": f"{verdict['reason']} (Held by breakdown floor: {bid}c bid{vs} has not broken below "
                              f"{AUTOPILOT_SELL_MAX_BID}c / -{AUTOPILOT_SELL_MIN_DROP}c yet.)"}
    return verdict
