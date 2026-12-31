"""Shared zero-skew feature extraction and play-by-play sequence builder.

Used identically during:
  1. Historical replay (`replay_game`) on `data/ml/espn_games.sqlite`
  2. Live inference (`extract_live`) on `courtside.domain.Game`

Every feature at timestamp `t` uses strictly information observable at or before `t`.
"""

from __future__ import annotations

import json
import math
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional

import numpy as np

from ..domain import QUARTER_SECONDS, REG_SECONDS, Game
from ..feeds.patterns import FOUL_EXCLUDE, _clock, elapsed_at
from ..model.quarters import QUARTER_SHARE
from ..model.totals import LEAGUE_TOTAL, LINE_EXTRAS, p_overtime

SEQ_LEN = 128
SEQ_DIM = 17

LEAGUE_3P_PCT = 0.362
LEAGUE_2P_PCT = 0.542
LEAGUE_EFG = 0.545
LEAGUE_3PA_RATE = 0.40
LEAGUE_FTA_RATE = 0.25
LEAGUE_Q4_SHARE = 0.236
LEAGUE_ORTG = 113.5
LEAGUE_PACE = 98.5
PLAYER_PRIOR_POSS = 400.0  # Bayesian shrinkage weight (~8 full games of possessions)

FEATURE_NAMES: list[str] = [
    # A. Core Game & Clock State (12)
    "period",
    "secs_left_game",
    "secs_left_q",
    "elapsed_frac",
    "q_elapsed_frac",
    "total",
    "signed_margin",
    "abs_margin",
    "pregame_total",
    "pregame_spread",
    "has_pregame_total",
    "expected_total_by_now",
    # B. Pace, Trajectory & Quarter Progression (11)
    "pace_per_48",
    "pace_vs_pregame",
    "q_points",
    "q_margin",
    "q_pace_per_12",
    "q_pace_vs_game",
    "prev_q_total",
    "pts_last_1m",
    "pts_last_3m",
    "pts_last_5m",
    "pace_accel_3m",
    # C. Runs, Momentum & Volatility (6)
    "margin_delta_3m",
    "margin_delta_5m",
    "abs_run_5m",
    "drought_secs",
    "lead_changes_5m",
    "margin_vs_spread",
    # D. Shooting Mix & Regression Signals (11)
    "fga_rate_per_min",
    "fga_rate_last_5m",
    "three_rate",
    "three_pct",
    "three_luck",
    "two_pct",
    "efg_vs_league",
    "ft_rate",
    "fta_last_5m",
    "tov_rate_per_min",
    "oreb_rate",
    # E. Fouls, Bonus, Lineups & Crunch-Time Regime (10)
    "home_q_fouls",
    "away_q_fouls",
    "in_bonus_count",
    "bonus_secs_exposure",
    "foul_trouble_count",
    "home_starters_on",
    "away_starters_on",
    "timeouts_last_3m",
    "close_late_intensity",
    "blowout_garbage_score",
    # F. Expanding Team Priors & Physical Anchors (6)
    "team_pace_prior",
    "team_q4_share_prior",
    "team_3pa_rate_prior",
    "team_fta_rate_prior",
    "baseline_reg_rem_mean",
    "baseline_p_ot",
    # G. Possession Decomposition, Whistle Tempo & Crunch-Time Z-Scores (14)
    "poss_per_48",
    "ppp_live",
    "poss_rate_last_5m",
    "pts_per_shot_last_5m",
    "fouls_last_3m",
    "fouls_last_5m",
    "fouls_to_bonus_min",
    "margin_z",
    "q_margin_z",
    "abs_margin_delta_3m",
    "starters_total_on",
    "total_minus_expected",
    "three_luck_last_5m",
    "q_share_rem_anchor",
    # H. Player Lineups, Team Strength & Rest/Fatigue (20) — Apollo v4
    "home_team_off_rtg",
    "home_team_def_rtg",
    "away_team_off_rtg",
    "away_team_def_rtg",
    "team_net_diff",
    "team_expected_pace",
    "home_rest_days",
    "away_rest_days",
    "rest_diff",
    "b2b_count",
    "home_on_off_rtg",
    "home_on_def_rtg",
    "away_on_off_rtg",
    "away_on_def_rtg",
    "lineup_net_diff",
    "matchup_scoring_rtg",
    "on_court_pace_avg",
    "home_lineup_vs_starters",
    "away_lineup_vs_starters",
    "star_foul_trouble_impact",
]

FEATURE_INDEX: dict[str, int] = {name: i for i, name in enumerate(FEATURE_NAMES)}
NUM_FEATURES = len(FEATURE_NAMES)

# Human-readable labels for SHAP pattern drivers shown to Claude / UI
FEATURE_LABELS: dict[str, str] = {
    "pace_vs_pregame": "game pace vs pregame line",
    "pace_accel_3m": "scoring acceleration over last 3 min",
    "pts_last_1m": "scoring burst in last minute",
    "pts_last_3m": "scoring over last 3 min",
    "pts_last_5m": "scoring over last 5 min",
    "q_pace_vs_game": "current quarter pace vs game pace",
    "three_luck": "3-point shooting regression signal",
    "three_rate": "3-point attempt volume",
    "three_pct": "live 3-point shooting percentage",
    "efg_vs_league": "overall shooting efficiency vs baseline",
    "two_pct": "2-point / paint finishing efficiency",
    "fga_rate_per_min": "shot attempt tempo",
    "fga_rate_last_5m": "recent 5-min shot tempo",
    "ft_rate": "free-throw rate / whistle frequency",
    "fta_last_5m": "recent free-throw attempts",
    "tov_rate_per_min": "turnover tempo",
    "oreb_rate": "offensive rebounding / extra possessions",
    "home_q_fouls": "home team quarter fouls",
    "away_q_fouls": "away team quarter fouls",
    "in_bonus_count": "teams currently in the bonus",
    "bonus_secs_exposure": "time left playing in the bonus",
    "foul_trouble_count": "players in foul trouble",
    "home_starters_on": "home starters on the floor",
    "away_starters_on": "away starters on the floor",
    "timeouts_last_3m": "recent timeouts / late stoppages",
    "close_late_intensity": "close late-game foul-fest pressure",
    "blowout_garbage_score": "blowout / garbage-time bench effect",
    "abs_run_5m": "recent scoring run",
    "drought_secs": "current scoring drought",
    "lead_changes_5m": "back-and-forth lead changes",
    "margin_vs_spread": "score margin vs pregame favorite expectation",
    "team_pace_prior": "both teams' historical scoring pace",
    "team_q4_share_prior": "both teams' historical Q4 scoring share",
    "team_3pa_rate_prior": "both teams' historical 3-point rate",
    "team_fta_rate_prior": "both teams' historical free-throw rate",
    "poss_per_48": "true possession tempo per 48 min",
    "ppp_live": "live points per possession efficiency",
    "poss_rate_last_5m": "possession pace over last 5 min",
    "pts_per_shot_last_5m": "recent 5-min shooting heat",
    "fouls_last_3m": "whistle frequency over last 3 min",
    "fouls_last_5m": "whistle frequency over last 5 min",
    "fouls_to_bonus_min": "fouls away from entering bonus",
    "margin_z": "lead size relative to time left",
    "q_margin_z": "quarter lead size relative to clock",
    "abs_margin_delta_3m": "lead closing/widening over last 3 min",
    "starters_total_on": "total starters currently on floor",
    "total_minus_expected": "points ahead/behind pregame pace",
    "three_luck_last_5m": "recent 5-min 3-point shooting streak",
    "home_team_off_rtg": "home team rolling offensive rating",
    "home_team_def_rtg": "home team rolling defensive rating",
    "away_team_off_rtg": "away team rolling offensive rating",
    "away_team_def_rtg": "away team rolling defensive rating",
    "team_net_diff": "overall team net-rating matchup edge",
    "team_expected_pace": "expected matchup pace from both teams",
    "home_rest_days": "home team days of rest",
    "away_rest_days": "away team days of rest",
    "rest_diff": "rest advantage between teams",
    "b2b_count": "teams playing on a back-to-back",
    "home_on_off_rtg": "home active 5-man lineup offensive strength",
    "home_on_def_rtg": "home active 5-man lineup defensive strength",
    "away_on_off_rtg": "away active 5-man lineup offensive strength",
    "away_on_def_rtg": "away active 5-man lineup defensive strength",
    "lineup_net_diff": "live on-court 5v5 lineup quality edge",
    "matchup_scoring_rtg": "live on-court offense vs defense scoring efficiency",
    "on_court_pace_avg": "pace profile of the 10 players on court",
    "home_lineup_vs_starters": "home active lineup strength vs starters (bench drop)",
    "away_lineup_vs_starters": "away active lineup strength vs starters (bench drop)",
    "star_foul_trouble_impact": "impact-weighted foul trouble on key players",
}


def slate_ymd(start_time: Optional[str], fallback: str = "") -> str:
    """Convert an ISO UTC start_time to the NBA US-Eastern slate date (YYYYMMDD).

    Subtracting 6 hours from UTC keeps late West Coast tip-offs (e.g. 10:30 PM ET = 03:30 UTC next day)
    on their true NBA slate day so rest days and back-to-backs match exactly between training and live.
    """
    if start_time:
        try:
            from datetime import datetime, timedelta

            s = str(start_time).strip()
            if "T" in s:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                return (dt - timedelta(hours=6)).strftime("%Y%m%d")
            if len(s) >= 8:
                return s[:10].replace("-", "")
        except ValueError:
            pass
    return str(fallback or "")[:10].replace("-", "")


def _days_between(prev_ymd: str, cur_ymd: str) -> float:
    """Exact calendar days between two YYYYMMDD date strings (clamped 0..5, default 2.0)."""
    if not prev_ymd or not cur_ymd or len(prev_ymd) < 8 or len(cur_ymd) < 8:
        return 2.0
    try:
        from datetime import date

        d0 = date(int(prev_ymd[:4]), int(prev_ymd[4:6]), int(prev_ymd[6:8]))
        d1 = date(int(cur_ymd[:4]), int(cur_ymd[4:6]), int(cur_ymd[6:8]))
        diff = (d1 - d0).days
        if diff < 0 or diff > 30:
            return 2.0
        return float(min(max(diff, 0), 5))
    except ValueError:
        return 2.0


@dataclass
class TeamPriorState:
    """Strictly chronological exponentially-weighted priors per NBA team."""
    alpha: float = 0.08
    stats: dict[str, dict[str, Any]] = field(default_factory=dict)

    def get(self, team: str) -> dict[str, Any]:
        raw = self.stats.get(team) or {}
        return {
            "total": float(raw.get("total", LEAGUE_TOTAL)),
            "q4_share": float(raw.get("q4_share", LEAGUE_Q4_SHARE)),
            "three_rate": float(raw.get("three_rate", LEAGUE_3PA_RATE)),
            "fta_rate": float(raw.get("fta_rate", LEAGUE_FTA_RATE)),
            "off_rtg": float(raw.get("off_rtg", LEAGUE_ORTG)),
            "def_rtg": float(raw.get("def_rtg", LEAGUE_ORTG)),
            "pace": float(raw.get("pace", LEAGUE_PACE)),
            "games": float(raw.get("games", 0.0)),
            "last_date": str(raw.get("last_date") or ""),
        }

    def pair_priors(self, home: str, away: str) -> tuple[float, float, float, float]:
        hp, ap = self.get(home), self.get(away)
        return (
            0.5 * (hp["total"] + ap["total"]),
            0.5 * (hp["q4_share"] + ap["q4_share"]),
            0.5 * (hp["three_rate"] + ap["three_rate"]),
            0.5 * (hp["fta_rate"] + ap["fta_rate"]),
        )

    def matchup_priors(self, home: str, away: str, game_date: str = "") -> dict[str, float]:
        """Return strictly pre-game team Off/Def/Net ratings, pace, and rest/B2B features."""
        hp, ap = self.get(home), self.get(away)
        h_off, h_def = hp["off_rtg"], hp["def_rtg"]
        a_off, a_def = ap["off_rtg"], ap["def_rtg"]
        h_rest = _days_between(hp["last_date"], game_date) if game_date else 2.0
        a_rest = _days_between(ap["last_date"], game_date) if game_date else 2.0
        b2b = float(int(h_rest <= 1.0) + int(a_rest <= 1.0)) if game_date else 0.0
        return {
            "home_off_rtg": h_off,
            "home_def_rtg": h_def,
            "away_off_rtg": a_off,
            "away_def_rtg": a_def,
            "team_net_diff": (h_off - h_def) - (a_off - a_def),
            "team_expected_pace": 0.5 * (hp["pace"] + ap["pace"]),
            "home_rest_days": h_rest,
            "away_rest_days": a_rest,
            "rest_diff": h_rest - a_rest,
            "b2b_count": b2b,
        }

    def update_after_game(
        self,
        home: str,
        away: str,
        reg_total: float,
        q4_total: float,
        three_rate: float,
        fta_rate: float,
        *,
        home_reg_pts: Optional[float] = None,
        away_reg_pts: Optional[float] = None,
        team_poss: Optional[float] = None,
        game_date: str = "",
    ) -> None:
        if reg_total <= 120 or reg_total >= 340:
            return
        q4_sh = min(max(q4_total / max(reg_total, 1.0), 0.14), 0.34)
        poss_per_team = float(team_poss) if (team_poss is not None and 70.0 <= team_poss <= 135.0) else LEAGUE_PACE
        for is_home, team in ((True, home), (False, away)):
            cur = dict(self.get(team))
            n = cur["games"]
            w = max(self.alpha, 1.0 / (n + 6.0))
            cur["total"] = (1 - w) * cur["total"] + w * reg_total
            cur["q4_share"] = (1 - w) * cur["q4_share"] + w * q4_sh
            cur["three_rate"] = (1 - w) * cur["three_rate"] + w * min(max(three_rate, 0.2), 0.65)
            cur["fta_rate"] = (1 - w) * cur["fta_rate"] + w * min(max(fta_rate, 0.1), 0.5)
            if home_reg_pts is not None and away_reg_pts is not None:
                pts_for = float(home_reg_pts if is_home else away_reg_pts)
                pts_ag = float(away_reg_pts if is_home else home_reg_pts)
                off_g = min(max(100.0 * pts_for / poss_per_team, 80.0), 150.0)
                def_g = min(max(100.0 * pts_ag / poss_per_team, 80.0), 150.0)
                cur["off_rtg"] = (1 - w) * cur["off_rtg"] + w * off_g
                cur["def_rtg"] = (1 - w) * cur["def_rtg"] + w * def_g
                cur["pace"] = (1 - w) * cur["pace"] + w * poss_per_team
            cur["games"] = n + 1.0
            if game_date:
                cur["last_date"] = game_date
            self.stats[team] = cur

    def to_dict(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for k, v in self.stats.items():
            out[k] = {sk: (round(float(sv), 4) if isinstance(sv, (int, float)) else sv) for sk, sv in v.items()}
        return out

    @classmethod
    def from_dict(cls, data: dict[str, dict[str, Any]]) -> "TeamPriorState":
        return cls(stats={k: dict(v) for k, v in data.items()})


@dataclass
class PlayerPriorState:
    """Strictly chronological Bayesian-shrunk on-court impact priors per ESPN player ID.

    Tracks per-player rolling OffRtg, DefRtg, NetRtg (+/- per 100 poss), and Pace from exact
    10-man stints in play-by-play. Updated strictly AFTER each finished game (zero lookahead).
    """

    alpha: float = 0.04
    prior_poss: float = PLAYER_PRIOR_POSS
    # pid -> {"off_rtg", "def_rtg", "pace", "poss"}
    stats: dict[str, dict[str, float]] = field(default_factory=dict)

    def get(self, pid: str) -> tuple[float, float, float, float]:
        """Return Bayesian-shrunk (off_rtg, def_rtg, net_rtg, pace) for one ESPN player ID."""
        rec = self.stats.get(pid)
        if not rec:
            return LEAGUE_ORTG, LEAGUE_ORTG, 0.0, LEAGUE_PACE
        poss = float(rec.get("poss", 0.0))
        shrink = poss / (poss + self.prior_poss)
        off_r = LEAGUE_ORTG + shrink * (float(rec.get("off_rtg", LEAGUE_ORTG)) - LEAGUE_ORTG)
        def_r = LEAGUE_ORTG + shrink * (float(rec.get("def_rtg", LEAGUE_ORTG)) - LEAGUE_ORTG)
        pace = LEAGUE_PACE + shrink * (float(rec.get("pace", LEAGUE_PACE)) - LEAGUE_PACE)
        return off_r, def_r, off_r - def_r, pace

    def lineup_stats(self, on_court_ids: set[str] | list[str]) -> tuple[float, float, float, float]:
        """Average (off_rtg, def_rtg, net_rtg, pace) of the active players on court (defaults to league avg)."""
        ids = [str(x) for x in on_court_ids if x]
        if not ids:
            return LEAGUE_ORTG, LEAGUE_ORTG, 0.0, LEAGUE_PACE
        vals = [self.get(pid) for pid in ids]
        n = float(len(vals))
        off_r = sum(v[0] for v in vals) / n
        def_r = sum(v[1] for v in vals) / n
        pace = sum(v[3] for v in vals) / n
        return off_r, def_r, off_r - def_r, pace

    def update_after_game(self, stints: dict[str, dict[str, float]]) -> None:
        """Update player impact priors strictly AFTER a game ends.

        `stints[pid]` = {"secs": float, "poss": float, "pts_for": float, "pts_ag": float}
        """
        for pid, st in stints.items():
            if not pid:
                continue
            poss = float(st.get("poss", 0.0))
            secs = float(st.get("secs", 0.0))
            if poss < 4.0 or secs < 60.0:
                continue
            off_g = min(max(100.0 * float(st.get("pts_for", 0.0)) / poss, 75.0), 155.0)
            def_g = min(max(100.0 * float(st.get("pts_ag", 0.0)) / poss, 75.0), 155.0)
            pace_g = min(max(poss * (2880.0 / secs), 75.0), 125.0)
            cur = self.stats.get(pid)
            if cur is None:
                self.stats[pid] = {
                    "off_rtg": off_g,
                    "def_rtg": def_g,
                    "pace": pace_g,
                    "poss": poss,
                }
            else:
                prev_poss = float(cur["poss"])
                eff_w = min(0.35, max(self.alpha * (poss / 50.0), poss / (prev_poss + poss + 20.0)))
                cur["off_rtg"] = (1.0 - eff_w) * cur["off_rtg"] + eff_w * off_g
                cur["def_rtg"] = (1.0 - eff_w) * cur["def_rtg"] + eff_w * def_g
                cur["pace"] = (1.0 - eff_w) * cur["pace"] + eff_w * pace_g
                cur["poss"] = prev_poss + poss

    def to_dict(self) -> dict[str, list[float]]:
        """Compact serialized dict (`pid -> [off_rtg, def_rtg, pace, poss]`) keeping file <1 MB."""
        return {
            pid: [
                round(float(v["off_rtg"]), 2),
                round(float(v["def_rtg"]), 2),
                round(float(v["pace"]), 2),
                round(float(v["poss"]), 1),
            ]
            for pid, v in self.stats.items()
            if float(v.get("poss", 0.0)) >= 15.0
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlayerPriorState":
        stats: dict[str, dict[str, float]] = {}
        for pid, v in (data or {}).items():
            if isinstance(v, list) and len(v) >= 4:
                stats[str(pid)] = {"off_rtg": float(v[0]), "def_rtg": float(v[1]), "pace": float(v[2]), "poss": float(v[3])}
            elif isinstance(v, dict):
                stats[str(pid)] = {
                    "off_rtg": float(v.get("off_rtg", LEAGUE_ORTG)),
                    "def_rtg": float(v.get("def_rtg", LEAGUE_ORTG)),
                    "pace": float(v.get("pace", LEAGUE_PACE)),
                    "poss": float(v.get("poss", 0.0)),
                }
        return cls(stats=stats)


def _play_elapsed(period: int, clock_sec: float) -> float:
    return elapsed_at(max(period, 1), max(clock_sec, 0.0))


def _played_share(period: int, clock_sec: float) -> float:
    if period <= 0:
        return 0.0
    if period > 4:
        return 1.0
    done = sum(QUARTER_SHARE[q] for q in range(1, period))
    cur = QUARTER_SHARE[period] * (1.0 - max(clock_sec, 0.0) / QUARTER_SECONDS)
    return min(max(done + cur, 0.0), 1.0)


def _baseline_reg_rem(total: float, elapsed: float, secs_left: float, pregame_total: float) -> float:
    prior_rate = (pregame_total - LINE_EXTRAS) / REG_SECONDS
    if elapsed <= 0:
        return pregame_total
    obs_rate = total / elapsed
    w = elapsed / (elapsed + 10000.0)
    rate = w * obs_rate + (1.0 - w) * prior_rate
    return rate * secs_left


def _live_play_to_compact(p: dict[str, Any]) -> dict[str, Any]:
    """Convert a live `game.plays` record (from `parse_espn`) into compact play dict format."""
    if "p" in p and "c" in p:
        return p
    text = (p.get("text") or "").lower()
    kind = (p.get("kind") or "").lower()
    pts = int(p.get("points") or 0)
    is_scoring = pts > 0 or ("makes" in text)
    is_ft = "free throw" in text or "free throw" in kind or p.get("pts_att") == 1
    is_three = (p.get("pts_att") == 3 or "three point" in text or "3-pt" in text or "3pt" in text or pts == 3) and not is_ft
    is_shooting = bool(p.get("shooting")) or (
        ("makes" in text or "misses" in text or "shot" in text or "layup" in text or "dunk" in text or "jumper" in text or "free throw" in text)
        and "turnover" not in text
    )
    is_foul = "foul" in kind or "foul" in text
    counts_tf = is_foul and bool(p.get("team")) and not any(x in kind or x in text for x in FOUL_EXCLUDE)
    is_sub = kind == "substitution" or "enters the game" in text
    rec: dict[str, Any] = {
        "p": int(p.get("period") or 1),
        "c": round(_clock(str(p.get("clock") or "0:00")), 1),
        "t": p.get("team"),
        "a": int(p.get("away") or 0),
        "h": int(p.get("home") or 0),
        "pts": pts,
        "sh": int(is_shooting),
        "sc": int(is_scoring),
        "th": int(is_three),
        "ft": int(is_ft),
        "to": int("turnover" in kind or "turnover" in text or "shot clock" in kind or "shot clock" in text),
        "fl": int(is_foul),
        "tf": int(counts_tf),
        "or": int("offensive rebound" in kind or "offensive rebound" in text),
        "dr": int("defensive rebound" in kind or "defensive rebound" in text),
        "sb": int(is_sub),
        "tm": int("timeout" in kind or "timeout" in text),
        "ej": int("ejected" in text),
    }
    if p.get("in") and p.get("out"):
        rec["in"] = str(p["in"])
        rec["out"] = str(p["out"])
        rec["st"] = p.get("st") or p.get("team")
    if p.get("pid"):
        rec["pid"] = str(p["pid"])
    return rec


def _encode_seq_row(play: dict[str, Any], home_abbr: str, prev_elapsed: float) -> tuple[np.ndarray, float]:
    """Encode one compact play into a 17-dim float32 vector."""
    el = _play_elapsed(play["p"], play["c"])
    dt = max(0.0, min(el - prev_elapsed, 120.0))
    team = play.get("t")
    team_sign = 1.0 if team == home_abbr else (-1.0 if team else 0.0)
    margin = (play["h"] - play["a"]) / 20.0
    row = np.array(
        [
            team_sign,
            play["pts"] / 3.0,
            float(play["sh"]),
            float(play["sc"]),
            float(play["th"]),
            float(play["ft"]),
            float(play["to"]),
            float(play["fl"]),
            float(play["tf"]),
            float(play["or"]),
            float(play["sb"]),
            float(play["tm"]),
            dt / 30.0,
            max(-2.5, min(2.5, margin)),
            float(min(max(play["p"], 1), 5)) / 4.0,
            max(0.0, min(float(play["c"]), 720.0)) / 720.0,
            float(play["dr"]),
        ],
        dtype=np.float32,
    )
    return row, el


class RunningGameState:
    """Incrementally maintains zero-leakage live game state as plays arrive."""

    def __init__(
        self,
        *,
        home: str,
        away: str,
        pregame_total: Optional[float],
        pregame_spread: Optional[float],
        starters: Optional[dict[str, list[str]]] = None,
        team_priors: tuple[float, float, float, float] = (LEAGUE_TOTAL, LEAGUE_Q4_SHARE, LEAGUE_3PA_RATE, LEAGUE_FTA_RATE),
        matchup_priors: Optional[dict[str, float]] = None,
        player_priors: Optional[PlayerPriorState] = None,
    ):
        self.home = home
        self.away = away
        self.has_pregame_total = pregame_total is not None
        self.pregame_total = float(pregame_total) if pregame_total is not None else LEAGUE_TOTAL
        self.pregame_spread = float(pregame_spread) if pregame_spread is not None else -1.5
        self.team_priors = team_priors
        self.matchup_priors = matchup_priors or {
            "home_off_rtg": LEAGUE_ORTG,
            "home_def_rtg": LEAGUE_ORTG,
            "away_off_rtg": LEAGUE_ORTG,
            "away_def_rtg": LEAGUE_ORTG,
            "team_net_diff": 0.0,
            "team_expected_pace": LEAGUE_PACE,
            "home_rest_days": 2.0,
            "away_rest_days": 2.0,
            "rest_diff": 0.0,
            "b2b_count": 0.0,
        }
        self.player_priors = player_priors or PlayerPriorState()

        self.starters: dict[str, set[str]] = {
            home: set((starters or {}).get(home, [])),
            away: set((starters or {}).get(away, [])),
        }
        self.on_court: dict[str, set[str]] = {
            home: set(self.starters[home]),
            away: set(self.starters[away]),
        }
        self.player_fouls: dict[str, int] = {}
        # Strictly chronological per-player on-court stint accumulator for post-game prior updates
        self.player_stints: dict[str, dict[str, float]] = {}
        self._stint_prev_elapsed = 0.0
        self._stint_prev_home = 0
        self._stint_prev_away = 0
        self._stint_prev_poss = 0.0

        self.period = 1
        self.clock_sec = float(QUARTER_SECONDS)
        self.elapsed = 0.0
        self.home_score = 0
        self.away_score = 0
        self.q_start_home = {1: 0}
        self.q_start_away = {1: 0}
        self.q_totals: dict[int, int] = {}

        # Cumulative box stats
        self.fga = 0
        self.fgm = 0
        self.tpa = 0
        self.tpm = 0
        self.fta = 0
        self.ftm = 0
        self.tov = 0
        self.oreb = 0
        self.dreb = 0

        # Quarter fouls: period -> team -> list of clock_secs
        self.q_fouls: dict[int, dict[str, list[float]]] = {}

        # Rolling event history: (elapsed, pts, team, home_score, away_score, is_fga, is_fta, is_tm, is_to, is_or, is_fl, is_tpa, is_tpm)
        self.history: list[tuple[float, int, Optional[str], int, int, int, int, int, int, int, int, int, int]] = []
        self.last_score_elapsed = 0.0

        # Rolling play sequence buffer
        self.seq_rows: list[np.ndarray] = []
        self._prev_play_elapsed = 0.0

    def apply(self, play: dict[str, Any]) -> None:
        p = int(play["p"])
        c = float(play["c"])
        if p <= 0:
            return
        if p > self.period:
            # Close out previous period total
            prev_p = self.period
            self.q_totals[prev_p] = (self.home_score - self.q_start_home.get(prev_p, 0)) + (
                self.away_score - self.q_start_away.get(prev_p, 0)
            )
            self.q_start_home[p] = self.home_score
            self.q_start_away[p] = self.away_score
            self.period = p

        self.clock_sec = c
        el = _play_elapsed(p, c)
        if el >= self.elapsed:
            self.elapsed = el

        h, a = int(play["h"]), int(play["a"])
        if h >= self.home_score:
            self.home_score = h
        if a >= self.away_score:
            self.away_score = a

        pts = int(play["pts"])
        team = play.get("t")
        is_ft = bool(play["ft"])
        is_sh = bool(play["sh"])
        is_sc = bool(play["sc"])
        is_th = bool(play["th"])

        is_fga = 1 if (is_sh and not is_ft) else 0
        is_fta = 1 if is_ft else 0
        if is_fga:
            self.fga += 1
            if is_sc:
                self.fgm += 1
            if is_th:
                self.tpa += 1
                if is_sc:
                    self.tpm += 1
        elif is_fta:
            self.fta += 1
            if is_sc:
                self.ftm += 1

        if play["to"]:
            self.tov += 1
        if play["or"]:
            self.oreb += 1
        if play["dr"]:
            self.dreb += 1

        if play["tf"] and team:
            self.q_fouls.setdefault(p, {}).setdefault(team, []).append(c)
        if play["fl"] and play.get("pid"):
            pid = play["pid"]
            self.player_fouls[pid] = self.player_fouls.get(pid, 0) + 1

        # Credit exact signed possession delta (so offensive rebounds subtract 0.5 cleanly with 0% drift)
        d_poss = 0.5 * (is_fga + 0.44 * is_fta - int(bool(play["or"])) + int(bool(play["to"])))
        dt_stint = max(0.0, self.elapsed - self._stint_prev_elapsed)
        dh_stint = max(0, self.home_score - self._stint_prev_home)
        da_stint = max(0, self.away_score - self._stint_prev_away)
        if dt_stint > 0.0 or d_poss != 0.0 or dh_stint > 0 or da_stint > 0:
            for pid in self.on_court[self.home]:
                rec = self.player_stints.setdefault(pid, {"secs": 0.0, "poss": 0.0, "pts_for": 0.0, "pts_ag": 0.0})
                rec["secs"] += dt_stint
                rec["poss"] += d_poss
                rec["pts_for"] += dh_stint
                rec["pts_ag"] += da_stint
            for pid in self.on_court[self.away]:
                rec = self.player_stints.setdefault(pid, {"secs": 0.0, "poss": 0.0, "pts_for": 0.0, "pts_ag": 0.0})
                rec["secs"] += dt_stint
                rec["poss"] += d_poss
                rec["pts_for"] += da_stint
                rec["pts_ag"] += dh_stint
            self._stint_prev_elapsed = self.elapsed
            self._stint_prev_home = self.home_score
            self._stint_prev_away = self.away_score

        if play["sb"] and play.get("in") and play.get("out"):
            st = play.get("st") or team
            if st in self.on_court:
                self.on_court[st].discard(play["out"])
                self.on_court[st].add(play["in"])

        if pts > 0:
            self.last_score_elapsed = self.elapsed

        is_tpa = 1 if (is_fga and is_th) else 0
        is_tpm = 1 if (is_tpa and is_sc) else 0
        self.history.append((
            self.elapsed, pts, team, self.home_score, self.away_score,
            is_fga, is_fta, int(play["tm"]), int(play["to"]), int(play["or"]), int(play["fl"]), is_tpa, is_tpm,
        ))
        row, self._prev_play_elapsed = _encode_seq_row(play, self.home, self._prev_play_elapsed)
        self.seq_rows.append(row)

    def _window_stats(self, now: float) -> tuple[float, ...]:
        """Compute rolling 1m/3m/5m stats in a single reverse scan."""
        pts_1m = pts_3m = pts_5m = 0.0
        fga_5m = fta_5m = tm_3m = 0.0
        tov_5m = oreb_5m = fouls_3m = fouls_5m = tpa_5m = tpm_5m = 0.0
        margin_now = self.home_score - self.away_score
        margin_3m_ago = margin_now
        margin_5m_ago = margin_now
        seen_3m = False
        seen_5m = False
        lead_changes_5m = 0.0
        last_sign = 1 if margin_now > 0 else (-1 if margin_now < 0 else 0)

        # Max lopsided run over last 5m
        run_h = run_a = 0
        best_run = 0.0

        for el, pts, team, h, a, is_fga, is_fta, is_tm, is_to, is_or, is_fl, is_tpa, is_tpm in reversed(self.history):
            dt = now - el
            if dt > 300.0:
                if not seen_5m:
                    margin_5m_ago = h - a
                    seen_5m = True
                if not seen_3m:
                    margin_3m_ago = h - a
                    seen_3m = True
                break
            if dt <= 60.0:
                pts_1m += pts
            if dt <= 180.0:
                pts_3m += pts
                tm_3m += is_tm
                fouls_3m += is_fl
            elif not seen_3m:
                margin_3m_ago = h - a
                seen_3m = True
            pts_5m += pts
            fga_5m += is_fga
            fta_5m += is_fta
            tov_5m += is_to
            oreb_5m += is_or
            fouls_5m += is_fl
            tpa_5m += is_tpa
            tpm_5m += is_tpm

            m = h - a
            sgn = 1 if m > 0 else (-1 if m < 0 else 0)
            if sgn != 0 and last_sign != 0 and sgn != last_sign:
                lead_changes_5m += 1.0
            if sgn != 0:
                last_sign = sgn

            if pts > 0:
                if team == self.home:
                    run_h += pts
                elif team == self.away:
                    run_a += pts
                diff = abs(run_h - run_a)
                if diff > best_run:
                    best_run = float(diff)

        return (
            pts_1m,
            pts_3m,
            pts_5m,
            float(margin_now - margin_3m_ago),
            float(margin_now - margin_5m_ago),
            best_run,
            lead_changes_5m,
            fga_5m,
            fta_5m,
            tm_3m,
            tov_5m,
            oreb_5m,
            fouls_3m,
            fouls_5m,
            float(abs(margin_now) - abs(margin_3m_ago)),
            tpa_5m,
            tpm_5m,
        )

    def features(
        self,
        *,
        override_starters_on: Optional[tuple[int, int]] = None,
        override_fouls: Optional[tuple[int, int, int]] = None,
        override_foul_trouble: Optional[int] = None,
        override_on_court: Optional[tuple[list[str], list[str]]] = None,
        override_player_fouls: Optional[dict[str, int]] = None,
    ) -> np.ndarray:
        """Build the 90-dim Apollo v4 feature vector at the current game state."""
        p = min(max(self.period, 1), 4)
        c = max(self.clock_sec, 0.0) if self.period <= 4 else 0.0
        secs_left_game = float((4 - p) * QUARTER_SECONDS + c) if self.period <= 4 else 0.0
        elapsed = REG_SECONDS - secs_left_game
        elapsed_frac = elapsed / REG_SECONDS
        q_elapsed_frac = (QUARTER_SECONDS - c) / QUARTER_SECONDS

        total = float(self.home_score + self.away_score)
        signed_margin = float(self.home_score - self.away_score)
        abs_margin = abs(signed_margin)

        expected_by_now = self.pregame_total * _played_share(p, c)

        # Smooth pace shrinkage early in game
        eff_el = max(elapsed, 0.0)
        pace_per_48 = (total + self.pregame_total * (360.0 / REG_SECONDS)) / ((eff_el + 360.0) / REG_SECONDS)
        pace_vs_pregame = pace_per_48 - self.pregame_total

        q_home = self.home_score - self.q_start_home.get(p, 0)
        q_away = self.away_score - self.q_start_away.get(p, 0)
        q_points = float(max(0, q_home + q_away))
        q_margin = float(q_home - q_away)
        q_el = QUARTER_SECONDS - c
        q_prior = QUARTER_SHARE[p] * self.pregame_total
        q_pace_per_12 = (q_points + q_prior * (180.0 / QUARTER_SECONDS)) / ((q_el + 180.0) / QUARTER_SECONDS)
        q_pace_vs_game = q_pace_per_12 - (pace_per_48 / 4.0)
        prev_q_total = float(self.q_totals.get(p - 1, q_prior))

        (
            pts_1m,
            pts_3m,
            pts_5m,
            margin_delta_3m,
            margin_delta_5m,
            abs_run_5m,
            lead_changes_5m,
            fga_5m,
            fta_5m,
            tm_3m,
            tov_5m,
            oreb_5m,
            fouls_3m,
            fouls_5m,
            abs_margin_delta_3m,
            tpa_5m,
            tpm_5m,
        ) = self._window_stats(self.elapsed)

        mins_played = max(elapsed / 60.0, 1.0)
        win3_mins = min(max(elapsed / 60.0, 0.5), 3.0)
        pace_accel_3m = (pts_3m / win3_mins) - (total / mins_played if elapsed >= 60.0 else self.pregame_total / 48.0)
        drought_secs = min(max(0.0, self.elapsed - self.last_score_elapsed), 300.0)
        margin_vs_spread = signed_margin - (-self.pregame_spread * elapsed_frac)

        # Shooting & regression
        fga_rate_per_min = self.fga / mins_played
        win5_mins = min(max(elapsed / 60.0, 1.0), 5.0)
        fga_rate_last_5m = fga_5m / win5_mins
        three_rate = (self.tpa + 10.0 * LEAGUE_3PA_RATE) / (self.fga + 10.0)
        three_pct = (self.tpm + 12.0 * LEAGUE_3P_PCT) / (self.tpa + 12.0)
        three_luck = (self.tpm - self.tpa * LEAGUE_3P_PCT) * 3.0
        two_a = max(self.fga - self.tpa, 0)
        two_m = max(self.fgm - self.tpm, 0)
        two_pct = (two_m + 15.0 * LEAGUE_2P_PCT) / (two_a + 15.0)
        efg = (self.fgm + 0.5 * self.tpm + 20.0 * LEAGUE_EFG) / (self.fga + 20.0)
        efg_vs_league = efg - LEAGUE_EFG
        ft_rate = (self.fta + 10.0 * LEAGUE_FTA_RATE) / (self.fga + 10.0)
        tov_rate_per_min = self.tov / mins_played
        reb = self.oreb + self.dreb
        oreb_rate = (self.oreb + 5.0 * 0.25) / (reb + 5.0)

        # Fouls & bonus
        if override_fouls is not None:
            home_qf, away_qf, in_bonus = override_fouls
        else:
            pf = self.q_fouls.get(p, {})
            h_list = pf.get(self.home, [])
            a_list = pf.get(self.away, [])
            home_qf = len(h_list)
            away_qf = len(a_list)
            h_pen = home_qf >= 4 or (c <= 120.0 and any(fc <= 120.0 for fc in h_list))
            a_pen = away_qf >= 4 or (c <= 120.0 and any(fc <= 120.0 for fc in a_list))
            in_bonus = int(h_pen) + int(a_pen)

        bonus_secs_exposure = float(in_bonus) * c

        if override_foul_trouble is not None:
            foul_trouble = override_foul_trouble
        else:
            thresh = 5 if p >= 4 else (p + 1)
            foul_trouble = sum(1 for fl in self.player_fouls.values() if thresh <= fl < 6)

        if override_starters_on is not None:
            h_st_on, a_st_on = override_starters_on
        else:
            h_st_on = len(self.on_court[self.home] & self.starters[self.home]) if self.starters[self.home] else 3
            a_st_on = len(self.on_court[self.away] & self.starters[self.away]) if self.starters[self.away] else 3

        close_late_intensity = math.exp(-abs_margin / 5.0) * (1.0 if p == 4 and c <= 240.0 else 0.0)
        blowout_garbage_score = (
            max(0.0, abs_margin - 14.0)
            * (1.0 if p == 4 else 0.0)
            * max(0.0, 10.0 - float(h_st_on + a_st_on))
            / 10.0
        )

        t_pace, t_q4, t_3pa, t_fta = self.team_priors
        base_rem = _baseline_reg_rem(total, elapsed, secs_left_game, self.pregame_total)
        base_ot = p_overtime(abs_margin, secs_left_game)

        # G. Possession decomposition, whistle tempo & crunch-time z-scores
        poss_est = max(0.0, self.fga + 0.44 * self.fta - self.oreb + self.tov)
        poss_per_48 = (poss_est + 196.0 * (360.0 / REG_SECONDS)) / ((eff_el + 360.0) / REG_SECONDS)
        ppp_live = (total + 1.13 * 25.0) / (poss_est + 25.0)
        poss_rate_last_5m = max(0.0, fga_5m + 0.44 * fta_5m - oreb_5m + tov_5m) / win5_mins
        pts_per_shot_last_5m = (pts_5m + 1.13 * 6.0) / (fga_5m + 0.44 * fta_5m + 6.0)
        fouls_to_bonus_min = float(min(max(0, 4 - home_qf), max(0, 4 - away_qf)))
        margin_z = abs_margin / math.sqrt(max(secs_left_game, 10.0) / 60.0)
        q_margin_z = abs(q_margin) / math.sqrt(max(c, 10.0) / 60.0)
        starters_total_on = float(h_st_on + a_st_on)
        total_minus_expected = total - expected_by_now
        three_luck_last_5m = (tpm_5m - tpa_5m * LEAGUE_3P_PCT) * 3.0
        q_share_rem_anchor = QUARTER_SHARE[p] * (c / QUARTER_SECONDS) * self.pregame_total

        # H. Player Lineups, Team Strength & Rest/Fatigue (20) — Apollo v4
        mp = self.matchup_priors
        h_on_ids = override_on_court[0] if override_on_court is not None else self.on_court[self.home]
        a_on_ids = override_on_court[1] if override_on_court is not None else self.on_court[self.away]
        h_on_off, h_on_def, h_on_net, h_on_pace = self.player_priors.lineup_stats(h_on_ids)
        a_on_off, a_on_def, a_on_net, a_on_pace = self.player_priors.lineup_stats(a_on_ids)
        _, _, h_st_net, _ = self.player_priors.lineup_stats(self.starters[self.home])
        _, _, a_st_net, _ = self.player_priors.lineup_stats(self.starters[self.away])
        lineup_net_diff = h_on_net - a_on_net
        matchup_scoring_rtg = 0.5 * (h_on_off + a_on_def) + 0.5 * (a_on_off + h_on_def)
        on_court_pace_avg = 0.5 * (h_on_pace + a_on_pace)
        home_lineup_vs_starters = h_on_net - h_st_net
        away_lineup_vs_starters = a_on_net - a_st_net

        pf_map = override_player_fouls if override_player_fouls is not None else self.player_fouls
        ft_thresh = 5 if p >= 4 else (p + 1)
        star_foul_trouble_impact = 0.0
        for pid, fl_cnt in pf_map.items():
            if ft_thresh <= fl_cnt < 6:
                _, _, p_net, _ = self.player_priors.get(pid)
                star_foul_trouble_impact += max(0.5, 2.0 + p_net)

        return np.array(
            [
                float(p),
                secs_left_game,
                c,
                elapsed_frac,
                q_elapsed_frac,
                total,
                signed_margin,
                abs_margin,
                self.pregame_total,
                self.pregame_spread,
                1.0 if self.has_pregame_total else 0.0,
                expected_by_now,
                pace_per_48,
                pace_vs_pregame,
                q_points,
                q_margin,
                q_pace_per_12,
                q_pace_vs_game,
                prev_q_total,
                pts_1m,
                pts_3m,
                pts_5m,
                pace_accel_3m,
                margin_delta_3m,
                margin_delta_5m,
                abs_run_5m,
                drought_secs,
                lead_changes_5m,
                margin_vs_spread,
                fga_rate_per_min,
                fga_rate_last_5m,
                three_rate,
                three_pct,
                three_luck,
                two_pct,
                efg_vs_league,
                ft_rate,
                fta_5m,
                tov_rate_per_min,
                oreb_rate,
                float(home_qf),
                float(away_qf),
                float(in_bonus),
                bonus_secs_exposure,
                float(foul_trouble),
                float(h_st_on),
                float(a_st_on),
                tm_3m,
                close_late_intensity,
                blowout_garbage_score,
                t_pace,
                t_q4,
                t_3pa,
                t_fta,
                base_rem,
                base_ot,
                poss_per_48,
                ppp_live,
                poss_rate_last_5m,
                pts_per_shot_last_5m,
                fouls_3m,
                fouls_5m,
                fouls_to_bonus_min,
                margin_z,
                q_margin_z,
                abs_margin_delta_3m,
                starters_total_on,
                total_minus_expected,
                three_luck_last_5m,
                q_share_rem_anchor,
                mp["home_off_rtg"],
                mp["home_def_rtg"],
                mp["away_off_rtg"],
                mp["away_def_rtg"],
                mp["team_net_diff"],
                mp["team_expected_pace"],
                mp["home_rest_days"],
                mp["away_rest_days"],
                mp["rest_diff"],
                mp["b2b_count"],
                h_on_off,
                h_on_def,
                a_on_off,
                a_on_def,
                lineup_net_diff,
                matchup_scoring_rtg,
                on_court_pace_avg,
                home_lineup_vs_starters,
                away_lineup_vs_starters,
                star_foul_trouble_impact,
            ],
            dtype=np.float32,
        )

    def sequence(self) -> np.ndarray:
        """Return fixed-shape (SEQ_LEN, SEQ_DIM) float32 tensor of the latest plays (left-padded)."""
        out = np.zeros((SEQ_LEN, SEQ_DIM), dtype=np.float32)
        if not self.seq_rows:
            return out
        tail = self.seq_rows[-SEQ_LEN:]
        out[-len(tail) :] = np.stack(tail, axis=0)
        return out


def extract_live(
    game: Game,
    prior_state: Optional[TeamPriorState] = None,
    player_priors: Optional[PlayerPriorState] = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Extract (features[90], sequence[128, 17]) directly from a live `courtside.domain.Game`."""
    ctx = game.context or {}
    priors = (
        prior_state.pair_priors(game.home.abbr, game.away.abbr)
        if prior_state is not None
        else (LEAGUE_TOTAL, LEAGUE_Q4_SHARE, LEAGUE_3PA_RATE, LEAGUE_FTA_RATE)
    )
    gdate = slate_ymd(getattr(game, "start_time", None))
    matchup_p = prior_state.matchup_priors(game.home.abbr, game.away.abbr, gdate) if prior_state is not None else None
    spread = game.fanduel.spread if (game.fanduel and game.fanduel.spread is not None) else None
    starters: dict[str, list[str]] = {game.home.abbr: [], game.away.abbr: []}
    for pl in ctx.get("players") or []:
        if pl.get("starter") and pl.get("team") in starters:
            starters[pl["team"]].append(str(pl.get("id", "")))

    st = RunningGameState(
        home=game.home.abbr,
        away=game.away.abbr,
        pregame_total=game.pregame_total,
        pregame_spread=spread,
        starters=starters,
        team_priors=priors,
        matchup_priors=matchup_p,
        player_priors=player_priors,
    )
    for raw in game.plays:
        st.apply(_live_play_to_compact(raw))

    # Sync live scoreboard clock/score (scoreboard updates a few seconds ahead of PBP summary)
    if 1 <= game.period <= 4:
        st.period = game.period
        st.clock_sec = max(game.clock_seconds, 0.0)
        st.elapsed = _play_elapsed(st.period, st.clock_sec)
        st.home_score = max(st.home_score, game.home.score)
        st.away_score = max(st.away_score, game.away.score)
        # Ensure current quarter start matches linescores when available
        if len(game.home.quarters) >= st.period and len(game.away.quarters) >= st.period:
            st.q_start_home[st.period] = sum(game.home.quarters[: st.period - 1])
            st.q_start_away[st.period] = sum(game.away.quarters[: st.period - 1])
            for q in range(1, st.period):
                st.q_totals[q] = game.home.quarters[q - 1] + game.away.quarters[q - 1]

    # Use live boxscore/context for starters_on, on_court player IDs, team fouls, and foul trouble
    override_starters = None
    override_fouls = None
    override_ft = None
    override_on_court = None
    override_pf = None
    teams_ctx = {t["abbr"]: t for t in ctx.get("teams") or []}
    if game.home.abbr in teams_ctx and game.away.abbr in teams_ctx:
        ht, at = teams_ctx[game.home.abbr], teams_ctx[game.away.abbr]
        override_starters = (int(ht.get("starters_on", 3)), int(at.get("starters_on", 3)))
        override_fouls = (
            int(ht.get("fouls", 0)),
            int(at.get("fouls", 0)),
            int(bool(ht.get("penalty"))) + int(bool(at.get("penalty"))),
        )
        h_oc = [str(x) for x in (ht.get("on_court") or []) if x]
        a_oc = [str(x) for x in (at.get("on_court") or []) if x]
        if h_oc or a_oc:
            override_on_court = (h_oc, a_oc)
    if ctx.get("players"):
        p = min(max(st.period, 1), 4)
        thresh = 5 if p >= 4 else (p + 1)
        override_ft = sum(1 for pl in ctx["players"] if thresh <= int(pl.get("fouls", 0)) < 6)
        override_pf = {str(pl.get("id", "")): int(pl.get("fouls", 0)) for pl in ctx["players"] if pl.get("id")}

    feat = st.features(
        override_starters_on=override_starters,
        override_fouls=override_fouls,
        override_foul_trouble=override_ft,
        override_on_court=override_on_court,
        override_player_fouls=override_pf,
    )
    seq = st.sequence()
    return feat, seq


def replay_game_samples(
    row: dict[str, Any],
    prior_state: TeamPriorState,
    *,
    player_priors: Optional[PlayerPriorState] = None,
    q13_step_sec: float = 45.0,
    q4_step_sec: float = 15.0,
    include_seq: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay one historical game from `espn_games.sqlite` and sample labeled snapshots."""
    home_q = json.loads(row["home_quarters"]) if isinstance(row["home_quarters"], str) else row["home_quarters"]
    away_q = json.loads(row["away_quarters"]) if isinstance(row["away_quarters"], str) else row["away_quarters"]
    if len(home_q) < 4 or len(away_q) < 4:
        return [], {}

    reg_home = sum(home_q[:4])
    reg_away = sum(away_q[:4])
    reg_total = float(reg_home + reg_away)
    final_total = float(row["home_score"] + row["away_score"])
    final_margin = float(row["home_score"] - row["away_score"])
    went_ot = 1 if (row["periods"] > 4 or reg_home == reg_away) else 0

    starters = json.loads(row["starters_json"]) if isinstance(row["starters_json"], str) else row["starters_json"]
    plays = json.loads(zlib.decompress(row["plays_zlib"]).decode("utf-8"))

    priors = prior_state.pair_priors(row["home"], row["away"])
    gdate = slate_ymd(row.get("start_time"), str(row.get("game_date") or ""))
    matchup_p = prior_state.matchup_priors(row["home"], row["away"], gdate)
    st = RunningGameState(
        home=row["home"],
        away=row["away"],
        pregame_total=row["pregame_total"],
        pregame_spread=row["pregame_spread"],
        starters=starters,
        team_priors=priors,
        matchup_priors=matchup_p,
        player_priors=player_priors,
    )

    samples: list[dict[str, Any]] = []
    last_sample_elapsed = -999.0

    for play in plays:
        p = int(play["p"])
        if p > 4:
            break  # Regulation ended; OT is captured as target `went_ot` and `final_rem_pts`
        st.apply(play)
        el = st.elapsed
        step = q4_step_sec if p == 4 else q13_step_sec
        # Always sample around quarter midpoints (~6m left) and regularly across Q1-Q4
        if el - last_sample_elapsed < step:
            continue
        if st.clock_sec <= 3.0 and p == 4:
            continue
        last_sample_elapsed = el

        q_idx = p - 1
        q_final_h = home_q[q_idx]
        q_final_a = away_q[q_idx]
        q_cur_h = st.home_score - st.q_start_home.get(p, 0)
        q_cur_a = st.away_score - st.q_start_away.get(p, 0)
        cur_tot = float(st.home_score + st.away_score)
        cur_margin = float(st.home_score - st.away_score)

        reg_rem = reg_total - cur_tot
        final_rem = final_total - cur_tot
        q_rem_pts = float((q_final_h + q_final_a) - (q_cur_h + q_cur_a))
        q_rem_margin = float((q_final_h - q_final_a) - (q_cur_h - q_cur_a))
        if reg_rem < -2 or q_rem_pts < -2:
            continue  # guard against occasional out-of-order ESPN play correction

        feat = st.features()
        samples.append(
            {
                "game_id": row["game_id"],
                "season": int(row["season"]),
                "game_date": row["game_date"],
                "feat": feat,
                "seq": st.sequence() if include_seq else None,
                "reg_rem_pts": max(0.0, reg_rem),
                "final_rem_pts": max(0.0, final_rem),
                "went_ot": went_ot,
                "final_rem_margin": final_margin - cur_margin,
                "q_rem_pts": max(0.0, q_rem_pts),
                "q_rem_margin": q_rem_margin,
                "period": p,
                "secs_left_game": float(feat[FEATURE_INDEX["secs_left_game"]]),
                "secs_left_q": float(feat[FEATURE_INDEX["secs_left_q"]]),
                "current_total": cur_tot,
                "current_margin": cur_margin,
                "pregame_total": st.pregame_total,
                "pregame_spread": st.pregame_spread,
                "q_points": float(q_cur_h + q_cur_a),
                "q_margin": float(q_cur_h - q_cur_a),
            }
        )

    team_poss = max(70.0, 0.5 * (st.fga + 0.44 * st.fta - st.oreb + st.tov))
    summary = {
        "reg_total": reg_total,
        "home_reg_pts": float(reg_home),
        "away_reg_pts": float(reg_away),
        "team_poss": team_poss,
        "q4_total": float(home_q[3] + away_q[3]),
        "three_rate": st.tpa / max(st.fga, 1),
        "fta_rate": st.fta / max(st.fga, 1),
        "player_stints": st.player_stints,
        "game_date": gdate,
    }
    return samples, summary


def summarize_finished_live_game(game: Game) -> Optional[dict[str, Any]]:
    """Compute post-game team & player stint summary from a finished live `Game` so runtime priors stay fresh."""
    if game.simulated or game.state != "final":
        return None
    hq = list(game.home.quarters or [])
    aq = list(game.away.quarters or [])
    if len(hq) < 4 or len(aq) < 4:
        return None
    reg_home = float(sum(hq[:4]))
    reg_away = float(sum(aq[:4]))
    reg_total = reg_home + reg_away
    if reg_total <= 120.0 or reg_total >= 340.0:
        return None
    ctx = game.context or {}
    starters: dict[str, list[str]] = {game.home.abbr: [], game.away.abbr: []}
    for pl in ctx.get("players") or []:
        if pl.get("starter") and pl.get("team") in starters:
            starters[pl["team"]].append(str(pl.get("id", "")))
    st = RunningGameState(
        home=game.home.abbr,
        away=game.away.abbr,
        pregame_total=game.pregame_total,
        pregame_spread=None,
        starters=starters,
    )
    for raw in game.plays or []:
        comp = _live_play_to_compact(raw)
        if int(comp.get("p") or 0) > 4:
            break
        st.apply(comp)
    team_poss = max(70.0, 0.5 * (st.fga + 0.44 * st.fta - st.oreb + st.tov))
    return {
        "home": game.home.abbr,
        "away": game.away.abbr,
        "reg_total": reg_total,
        "home_reg_pts": reg_home,
        "away_reg_pts": reg_away,
        "team_poss": team_poss,
        "q4_total": float(hq[3] + aq[3]),
        "three_rate": st.tpa / max(st.fga, 1),
        "fta_rate": st.fta / max(st.fga, 1),
        "player_stints": st.player_stints,
        "game_date": slate_ymd(getattr(game, "start_time", None)),
    }
