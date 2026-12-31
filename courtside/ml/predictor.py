"""Production CPU inference engine for the trained NBA pattern ensemble and Watch policy.

Loads compact LightGBM boosters + ONNX Runtime sequence network once at startup (<100MB RAM,
<5ms per live game on CPU). Gracefully reports `available = False` if artifacts are absent.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import numpy as np

from ..domain import Game
from .features import (
    FEATURE_INDEX,
    FEATURE_LABELS,
    FEATURE_NAMES,
    PlayerPriorState,
    TeamPriorState,
    extract_live,
    summarize_finished_live_game,
)

ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"
MODEL_NAME = "Apollo v2"

log = logging.getLogger(__name__)


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _logit(p: float) -> float:
    pc = min(max(p, 1e-6), 1.0 - 1e-6)
    return math.log(pc / (1.0 - pc))


@dataclass
class NBAGamePred:
    """All ML predictions for one live NBA game at the current tick."""

    # Full-game totals (regulation remaining + OT branch)
    reg_rem_mean: float
    reg_rem_sd: float
    p_ot: float
    ot_mean: float
    ot_sd: float
    # Sequence net short-term scoring-burst danger probability (next ~3 min)
    burst_prob: float
    # Full-game final home-minus-away margin
    game_margin_mean: float
    game_margin_sd: float
    # Current live quarter final total & home-minus-away margin
    q_period: int
    q_total_mean: float
    q_total_sd: float
    q_margin_mean: float
    q_margin_sd: float
    # Top SHAP pattern drivers pushing remaining points up/down vs typical game
    drivers: list[dict[str, Any]] = field(default_factory=list)
    # Cached raw feature vector for Watch scoring
    feat: Optional[np.ndarray] = None


# Features that represent pure structural game clock/score anchors (exclude from "pattern driver" explanations)
_STRUCTURAL_FEATURES = {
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
    "q_points",
    "q_margin",
    "prev_q_total",
    "baseline_reg_rem_mean",
    "baseline_p_ot",
    "pace_per_48",
    "q_pace_per_12",
    "q_share_rem_anchor",
}


class NBAPredictor:
    """Thread-safe lightweight CPU predictor for Courtside's live engine."""

    def __init__(self, artifacts_dir: Path = ARTIFACTS_DIR):
        self.dir = Path(artifacts_dir)
        self.available = False
        self.gbdt_meta: dict[str, Any] = {}
        self.watch_meta: dict[str, Any] = {}
        self.calibration: dict[str, Any] = {}
        self.model_name: str = MODEL_NAME
        self.priors = TeamPriorState()
        self.player_priors = PlayerPriorState()
        self._priors_lock = threading.RLock()
        self._applied_game_ids: set[str] = set()
        self._model_feature_names: list[str] = list(FEATURE_NAMES)
        self._boosters: dict[str, Any] = {}
        self._ort_sess: Any = None
        self._seq_mean: Optional[np.ndarray] = None
        self._seq_std: Optional[np.ndarray] = None
        self._watch_booster: Any = None
        self._pred_cache: dict[str, tuple[tuple[Any, ...], NBAGamePred]] = {}
        self._load()

    def _load(self) -> None:
        meta_path = self.dir / "gbdt_meta.json"
        if not meta_path.exists():
            return
        try:
            import lightgbm as lgb

            self.gbdt_meta = json.loads(meta_path.read_text())
            self._model_feature_names = list(self.gbdt_meta.get("feature_names") or FEATURE_NAMES)
            priors_path = self.dir / "team_priors.json"
            if priors_path.exists():
                self.priors = TeamPriorState.from_dict(json.loads(priors_path.read_text()))
            pp_path = self.dir / "player_priors.json"
            if pp_path.exists():
                self.player_priors = PlayerPriorState.from_dict(json.loads(pp_path.read_text()))

            names = [
                "reg_total_mean", "reg_total_sd", "p_ot",
                "game_margin_mean", "game_margin_sd",
                "q_total_mean", "q_total_sd",
                "q_margin_mean", "q_margin_sd",
            ]
            for name in names:
                p = self.dir / f"{name}.lgb"
                if not p.exists():
                    log.warning("NBA ML artifact missing: %s", p)
                    return
                self._boosters[name] = lgb.Booster(model_file=str(p))

            onnx_path = self.dir / "seq_net.onnx"
            norm_path = self.dir / "seq_norm.npz"
            if onnx_path.exists() and norm_path.exists():
                import onnxruntime as ort

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.inter_op_num_threads = 1
                self._ort_sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
                nz = np.load(norm_path)
                self._seq_mean = nz["mean"].astype(np.float32)
                self._seq_std = nz["std"].astype(np.float32)

            watch_path = self.dir / "watch_loss.lgb"
            wmeta_path = self.dir / "watch_meta.json"
            if watch_path.exists() and wmeta_path.exists():
                self._watch_booster = lgb.Booster(model_file=str(watch_path))
                self.watch_meta = json.loads(wmeta_path.read_text())

            cal_path = self.dir / "calibration.json"
            if cal_path.exists():
                cal_raw = json.loads(cal_path.read_text())
                self.calibration = cal_raw.get("families") or {}
                if self.calibration:
                    if len(self._model_feature_names) >= 90 or cal_raw.get("version") == "apollo_v4":
                        self.model_name = "Apollo v4"
                    else:
                        self.model_name = "Apollo v3"

            self.available = True
            log.info(
                "Loaded %s NBA pattern ensemble from %s (seq_net=%s, watch=%s, calibrated=%s)",
                self.model_name, self.dir, self._ort_sess is not None, self._watch_booster is not None, bool(self.calibration),
            )
        except Exception as exc:
            log.warning("NBA ML artifacts could not be loaded (%s); falling back to formula model", exc)
            self.available = False

    def calibrate_prob(self, family: str, raw_p: float) -> float:
        """Apply out-of-fold Apollo v3 probability calibration for `family` (identity if unavailable)."""
        if raw_p <= 0.0:
            return 0.0
        if raw_p >= 1.0:
            return 1.0
        params = self.calibration.get(family)
        if not params:
            return raw_p
        pc = min(max(raw_p, 1e-4), 1.0 - 1e-4)
        p_platt = _sigmoid(float(params["a"]) * _logit(pc) + float(params["b"]))
        w_iso = float(params.get("w_iso", 0.0))
        if w_iso > 0.0 and params.get("iso_x") and params.get("iso_y"):
            p_iso = float(np.interp(pc, params["iso_x"], params["iso_y"]))
            out = (1.0 - w_iso) * p_platt + w_iso * p_iso
        else:
            out = p_platt
        return min(max(out, 1e-4), 1.0 - 1e-4)

    def predict_game(self, game: Game) -> Optional[NBAGamePred]:
        """Run the full ensemble on one live regulation NBA game (<5ms on CPU).

        Caches the prediction by live game state so repeated 2-second ticks during timeouts/dead balls
        skip re-parsing 400+ plays and LightGBM/ONNX inference (~75% lower CPU on Render Starter).
        """
        if not self.available or game.simulated or game.state != "live" or not (1 <= game.period <= 4):
            return None
        if game.seconds_remaining <= 2.0 or len(game.plays) < 5:
            return None

        sp = game.fanduel.spread if (game.fanduel and game.fanduel.spread is not None) else None
        last_play_txt = (game.plays[-1].get("text") or game.plays[-1].get("k") or "") if game.plays else ""
        cache_key = (
            game.period,
            round(game.clock_seconds, 1),
            game.home.score,
            game.away.score,
            len(game.plays),
            last_play_txt[:24],
            round(game.pregame_total, 1) if game.pregame_total is not None else None,
            round(sp, 1) if sp is not None else None,
        )
        cached = self._pred_cache.get(game.id)
        if cached is not None and cached[0] == cache_key:
            return cached[1]

        with self._priors_lock:
            feat, seq = extract_live(game, self.priors, self.player_priors)
        n_gbdt = len(self._model_feature_names)
        feat_gbdt = feat[:n_gbdt] if n_gbdt <= len(feat) else feat
        X = feat_gbdt.reshape(1, -1)

        scales = self.gbdt_meta["scales"]
        ot_mean = float(self.gbdt_meta["ot_mean"])
        ot_sd = float(self.gbdt_meta["ot_sd"])
        ot_a = float(self.gbdt_meta["ot_platt_a"])
        ot_b = float(self.gbdt_meta["ot_platt_b"])

        # 1. Full-game regulation remaining points + SHAP contributions
        base_reg = float(feat[FEATURE_INDEX["baseline_reg_rem_mean"]])
        contrib = self._boosters["reg_total_mean"].predict(X, pred_contrib=True)[0]
        res_reg = float(np.sum(contrib))
        reg_mu = max(0.0, base_reg + res_reg)
        reg_sd = float(np.clip(math.exp(float(self._boosters["reg_total_sd"].predict(X)[0])) * scales["reg_total"], 0.35, 60.0))

        # 2. Calibrated Overtime probability (anchored to analytical baseline_p_ot)
        base_ot = min(max(float(feat[FEATURE_INDEX["baseline_p_ot"]]), 1e-4), 0.90)
        ot_raw_logit = _logit(base_ot) + float(self._boosters["p_ot"].predict(X, raw_score=True)[0])
        p_ot_logit = ot_a * ot_raw_logit + ot_b
        p_ot = _sigmoid(p_ot_logit)

        # 3. Sequence Net residual refinement + 3-minute burst danger score (+ multi-task quarter/spread heads)
        burst_prob = 0.0
        seq_out: Optional[np.ndarray] = None
        if self._ort_sess is not None and self._seq_mean is not None and self._seq_std is not None:
            n_seq_tab = len(self._seq_mean)
            feat_seq = feat[:n_seq_tab] if n_seq_tab <= len(feat) else feat
            x_norm = np.clip((feat_seq - self._seq_mean) / self._seq_std, -8.0, 8.0).astype(np.float32).reshape(1, -1)
            seq_out = self._ort_sess.run(["out"], {"seq": seq[None, :, :], "tab": x_norm})[0][0]
            d_mu = 6.0 * math.tanh(float(seq_out[0]) / 6.0)
            d_lsd = 0.25 * math.tanh(float(seq_out[1]))
            d_ot = 0.35 * math.tanh(float(seq_out[2])) if len(seq_out) >= 10 else 0.6 * math.tanh(float(seq_out[2]))
            reg_mu = max(0.0, reg_mu + d_mu)
            reg_sd = float(np.clip(reg_sd * math.exp(d_lsd), 0.35, 60.0))
            p_ot = _sigmoid(p_ot_logit + d_ot)
            burst_prob = _sigmoid(float(seq_out[3]))

        p_ot = min(max(p_ot, 0.0), 0.90)

        # 4. Full-game final margin
        secs_g = float(feat[FEATURE_INDEX["secs_left_game"]])
        secs_q = float(feat[FEATURE_INDEX["secs_left_q"]])
        pre_tot = float(feat[FEATURE_INDEX["pregame_total"]])
        pre_sp = float(feat[FEATURE_INDEX["pregame_spread"]])
        cur_margin = float(game.home.score - game.away.score)

        gm_anchor = (-pre_sp / 2880.0) * secs_g
        gm_rem = gm_anchor + float(self._boosters["game_margin_mean"].predict(X)[0])
        gm_sd = float(np.clip(math.exp(float(self._boosters["game_margin_sd"].predict(X)[0])) * scales["game_margin"], 0.35, 45.0))

        # 5. Current quarter total & margin
        q_home, q_away = game.quarter_points(game.period)
        q_cur_tot = float(q_home + q_away)
        q_cur_m = float(q_home - q_away)

        qt_anchor = secs_q * pre_tot / 2880.0
        qt_rem = max(0.0, qt_anchor + float(self._boosters["q_total_mean"].predict(X)[0]))
        qt_sd = float(np.clip(math.exp(float(self._boosters["q_total_sd"].predict(X)[0])) * scales["q_total"], 0.35, 35.0))

        qm_anchor = (-pre_sp / 2880.0) * secs_q
        qm_rem = qm_anchor + float(self._boosters["q_margin_mean"].predict(X)[0])
        qm_sd = float(np.clip(math.exp(float(self._boosters["q_margin_sd"].predict(X)[0])) * scales["q_margin"], 0.35, 25.0))

        # Apply multi-task sequence residual heads for quarter totals, game spreads & quarter spreads
        if seq_out is not None and len(seq_out) >= 10:
            qt_rem = max(0.0, qt_rem + 4.0 * math.tanh(float(seq_out[4]) / 4.0))
            qt_sd = float(np.clip(qt_sd * math.exp(0.25 * math.tanh(float(seq_out[5]))), 0.35, 35.0))
            gm_rem = gm_rem + 4.5 * math.tanh(float(seq_out[6]) / 4.5)
            gm_sd = float(np.clip(gm_sd * math.exp(0.25 * math.tanh(float(seq_out[7]))), 0.35, 45.0))
            qm_rem = qm_rem + 3.5 * math.tanh(float(seq_out[8]) / 3.5)
            qm_sd = float(np.clip(qm_sd * math.exp(0.25 * math.tanh(float(seq_out[9]))), 0.35, 25.0))

        # 6. Top human-readable pattern drivers (from TreeSHAP on `reg_total_mean`)
        drivers = _extract_drivers(contrib[:-1], feat_gbdt, feature_names=self._model_feature_names)

        pred = NBAGamePred(
            reg_rem_mean=reg_mu,
            reg_rem_sd=reg_sd,
            p_ot=p_ot,
            ot_mean=ot_mean,
            ot_sd=ot_sd,
            burst_prob=burst_prob,
            game_margin_mean=round(cur_margin + gm_rem, 2),
            game_margin_sd=round(gm_sd, 2),
            q_period=game.period,
            q_total_mean=round(q_cur_tot + qt_rem, 1),
            q_total_sd=round(qt_sd, 2),
            q_margin_mean=round(q_cur_m + qm_rem, 2),
            q_margin_sd=round(qm_sd, 2),
            drivers=drivers,
            feat=feat,
        )
        if len(self._pred_cache) >= 64:
            self._pred_cache.clear()
        self._pred_cache[game.id] = (cache_key, pred)
        return pred

    def _latest_prior_date(self, state: TeamPriorState) -> str:
        dates = [str(v.get("last_date") or "") for v in state.stats.values() if v.get("last_date")]
        return max(dates) if dates else ""

    def load_runtime_priors(self, db: Any) -> bool:
        """Restore persisted live team/player priors from DB if newer than baked-in artifacts."""
        if db is None:
            return False
        try:
            saved = db.get("apollo_live_priors")
        except Exception:
            return False
        if not isinstance(saved, dict):
            return False
        saved_team_dict = saved.get("team_priors")
        if not isinstance(saved_team_dict, dict):
            return False
        saved_team = TeamPriorState.from_dict(saved_team_dict)
        with self._priors_lock:
            art_latest = self._latest_prior_date(self.priors)
            saved_latest = self._latest_prior_date(saved_team)
            if saved_latest and saved_latest >= art_latest:
                self.priors = saved_team
                saved_player_dict = saved.get("player_priors")
                if isinstance(saved_player_dict, dict) and saved_player_dict:
                    self.player_priors = PlayerPriorState.from_dict(saved_player_dict)
                self._applied_game_ids = set(str(x) for x in (saved.get("applied_game_ids") or [])[-2000:])
                self._pred_cache.clear()
                return True
        return False

    def _persist_runtime_priors(self, db: Any) -> None:
        if db is None:
            return
        try:
            db.set("apollo_live_priors", {
                "team_priors": self.priors.to_dict(),
                "player_priors": self.player_priors.to_dict(),
                "applied_game_ids": sorted(self._applied_game_ids)[-2000:],
            })
        except Exception as exc:
            log.warning("Could not persist runtime Apollo priors (%s)", type(exc).__name__)

    def update_from_finished_game(self, game: Game, db: Any = None) -> bool:
        """Update live team & player priors once a real NBA game finishes (keeps rest/B2B & ratings fresh)."""
        if not game or game.simulated or game.state != "final":
            return False
        with self._priors_lock:
            if game.id in self._applied_game_ids:
                return False
            summary = summarize_finished_live_game(game)
            if not summary:
                return False
            self.priors.update_after_game(
                summary["home"],
                summary["away"],
                summary["reg_total"],
                summary["q4_total"],
                summary["three_rate"],
                summary["fta_rate"],
                home_reg_pts=summary["home_reg_pts"],
                away_reg_pts=summary["away_reg_pts"],
                team_poss=summary["team_poss"],
                game_date=summary["game_date"],
            )
            if summary.get("player_stints"):
                self.player_priors.update_after_game(summary["player_stints"])
            self._applied_game_ids.add(game.id)
            self._pred_cache.clear()
            self._persist_runtime_priors(db)
            return True

    def sync_recent_games(self, recent_games: list[dict[str, Any]], db: Any = None) -> int:
        """Catch up team priors & exact last_game_date/B2B flags from recent finished ESPN scoreboards."""
        applied = 0
        with self._priors_lock:
            ordered = sorted(recent_games, key=lambda r: (str(r.get("start_time") or ""), str(r.get("game_date") or ""), str(r.get("game_id") or "")))
            for r in ordered:
                gid = str(r.get("game_id") or "")
                gdate = str(r.get("game_date") or "")
                home = str(r.get("home") or "")
                away = str(r.get("away") or "")
                if not gid or not home or not away or gid in self._applied_game_ids:
                    continue
                # Skip games strictly older than BOTH teams' already-recorded latest dates
                h_last = str(self.priors.get(home).get("last_date") or "")
                a_last = str(self.priors.get(away).get("last_date") or "")
                if gdate and h_last and a_last and gdate <= h_last and gdate <= a_last:
                    self._applied_game_ids.add(gid)
                    continue
                reg_h = r.get("home_reg_pts")
                reg_a = r.get("away_reg_pts")
                reg_tot = float(r.get("reg_total") or ((float(reg_h) + float(reg_a)) if (reg_h is not None and reg_a is not None) else 0.0))
                if reg_tot <= 120.0 or reg_tot >= 340.0:
                    continue
                q4_tot = float(r.get("q4_total") or reg_tot * 0.236)
                self.priors.update_after_game(
                    home,
                    away,
                    reg_tot,
                    q4_tot,
                    0.40,
                    0.25,
                    home_reg_pts=float(reg_h) if reg_h is not None else None,
                    away_reg_pts=float(reg_a) if reg_a is not None else None,
                    game_date=gdate,
                )
                self._applied_game_ids.add(gid)
                applied += 1
            if applied > 0:
                self._pred_cache.clear()
                self._persist_runtime_priors(db)
        return applied

    def score_watch(
        self,
        *,
        pred: NBAGamePred,
        p_now: float,
        p_entry: float,
        p_prev: float,
        p_3step: float,
        p_min: float,
        bid_cents: int,
        segment: str,
        kind: str,
        side: str,
    ) -> Optional[dict[str, Any]]:
        """Score a watched position for Hold vs. Sell using the trained counterfactual Watch model."""
        if self._watch_booster is None or pred.feat is None:
            return None
        feat = pred.feat
        is_q = 1.0 if segment != "game" else 0.0
        is_tot = 1.0 if kind == "total" else 0.0
        is_under = 1.0 if side == "under" else 0.0
        secs_seg = float(feat[FEATURE_INDEX["secs_left_q"]] if is_q else feat[FEATURE_INDEX["secs_left_game"]])
        seg_len = 720.0 if is_q else 2880.0

        fee_c = 7.0 * (bid_cents / 100.0) * (1.0 - bid_cents / 100.0)
        bid_edge_raw = (bid_cents - fee_c) / 100.0 - p_now
        base_feats = [
            p_now,
            p_entry,
            p_now - p_entry,
            p_prev - p_now,
            p_3step - p_now,
            p_min,
            bid_cents / 100.0,
            bid_cents / 100.0 - p_now,
            bid_cents / 100.0 - p_entry,
            secs_seg,
            secs_seg / seg_len,
            float(feat[FEATURE_INDEX["abs_margin"]]),
            float(feat[FEATURE_INDEX["in_bonus_count"]]),
            float(feat[FEATURE_INDEX["bonus_secs_exposure"]]),
            float(feat[FEATURE_INDEX["pace_accel_3m"]]),
            float(feat[FEATURE_INDEX["pts_last_3m"]]),
            float(feat[FEATURE_INDEX["abs_run_5m"]]),
            float(feat[FEATURE_INDEX["three_luck"]]),
            float(feat[FEATURE_INDEX["close_late_intensity"]]),
            pred.p_ot,
            pred.burst_prob,
            is_tot,
            is_q,
            is_under,
        ]
        n_expected = len(self.watch_meta.get("feature_names") or base_feats)
        if n_expected >= 40:
            base_feats.extend([
                p_now - p_min,
                (p_entry - p_now) / max(1.0 - p_now, 0.02),
                bid_edge_raw,
                math.log(max(secs_seg, 15.0)),
                float(feat[FEATURE_INDEX["pts_last_1m"]]),
                float(feat[FEATURE_INDEX["pts_last_5m"]]),
                float(feat[FEATURE_INDEX["fta_last_5m"]]),
                float(feat[FEATURE_INDEX["fouls_last_3m"]]),
                float(feat[FEATURE_INDEX["drought_secs"]]),
                float(feat[FEATURE_INDEX["margin_z"]]),
                float(feat[FEATURE_INDEX["abs_margin_delta_3m"]]),
                float(feat[FEATURE_INDEX["starters_total_on"]]),
                float(feat[FEATURE_INDEX["blowout_garbage_score"]]),
                float(feat[FEATURE_INDEX["poss_rate_last_5m"]]),
                float(feat[FEATURE_INDEX["pts_per_shot_last_5m"]]),
                float(feat[FEATURE_INDEX["three_luck_last_5m"]]),
            ])
        if n_expected >= 41:
            base_feats.append(float(pred.q_period))
        if n_expected >= 44:
            if len(feat) >= 90:
                base_feats.extend([
                    float(feat[FEATURE_INDEX["lineup_net_diff"]]),
                    float(feat[FEATURE_INDEX["home_lineup_vs_starters"]]),
                    float(feat[FEATURE_INDEX["away_lineup_vs_starters"]]),
                ])
            else:
                base_feats.extend([0.0, 0.0, 0.0])
        vec = np.array([base_feats], dtype=np.float32)
        in_trained_band = p_entry >= 0.55
        if in_trained_band:
            if self.watch_meta.get("anchored_to_p_now"):
                base_loss_logit = _logit(min(max(1.0 - p_now, 1e-4), 1.0 - 1e-4))
                raw_delta = float(self._watch_booster.predict(vec, raw_score=True)[0])
                p_loss = _sigmoid(base_loss_logit + raw_delta)
            else:
                p_loss = float(self._watch_booster.predict(vec)[0])
        else:
            # watch_loss.lgb was trained on 55-95% entries; stay anchored to calibrated p_now below 55%.
            p_loss = min(max(1.0 - p_now, 1e-4), 1.0 - 1e-4)
        p_win = 1.0 - p_loss
        p_drop = p_entry - p_win
        sell_ev_cents = bid_cents - fee_c
        hold_ev_cents = p_win * 100.0
        bid_edge_cents = sell_ev_cents - hold_ev_cents

        pol = self.watch_meta.get("direct_policy", {})
        min_lp = float(pol.get("min_loss_prob", 0.65))
        min_edge = float(pol.get("edge_cents", 2.5))
        wake_lp = float(self.watch_meta.get("wake_claude_loss_prob", 0.30))

        # Pure Apollo Watch flagging: watch_loss.lgb already ingests all 41 live features
        # (win-chance trajectory, bid edge, burst_prob, drought_secs, pace, fouls, starters,
        # blowout score, time left).
        # Require at least a 35c recoverable bid on both Quarter and Full-Game bets so Watch never
        # panic-dumps crashed positions for 20-34c pennies (44% of <35c exits still came back to win).
        min_exit_bid = 35
        recommend_sell = (
            bid_cents >= min_exit_bid
            and bid_edge_cents >= min_edge
            and (p_loss >= min_lp if in_trained_band else p_drop >= 0.15)
        )
        apollo_danger = recommend_sell or (
            in_trained_band and p_loss >= min_lp and bid_cents >= min_exit_bid
        )
        if apollo_danger:
            zone = "DANGER"
        elif (in_trained_band and p_loss >= wake_lp) or (not in_trained_band and p_drop >= 0.10):
            zone = "CAUTION"
        else:
            zone = "SAFE"

        wake_claude = apollo_danger

        return {
            "zone": zone,
            "p_loss": round(p_loss, 4),
            "p_win": round(p_win, 4),
            "hold_ev_cents": round(hold_ev_cents, 2),
            "sell_ev_cents": round(sell_ev_cents, 2),
            "sell_advantage_cents": round(bid_edge_cents, 2),
            "bid_edge_cents": round(bid_edge_cents, 2),
            "burst_prob": round(pred.burst_prob, 3),
            "wake_claude": wake_claude,
            "recommend_sell": recommend_sell,
            "confirm_steps": int(pol.get("confirm_steps", 2)),
            "drivers": pred.drivers[:3],
        }


def _extract_drivers(
    shap_vals: np.ndarray,
    feat: np.ndarray,
    top_k: int = 4,
    feature_names: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Convert LightGBM TreeSHAP values into concise, human-readable game pattern drivers."""
    names = feature_names or FEATURE_NAMES[: len(shap_vals)]
    candidates: list[tuple[float, str, float]] = []
    for i, name in enumerate(names[: len(shap_vals)]):
        if name in _STRUCTURAL_FEATURES:
            continue
        val = float(shap_vals[i])
        if abs(val) >= 0.08:
            candidates.append((abs(val), name, val))
    candidates.sort(key=lambda x: -x[0])
    out: list[dict[str, Any]] = []
    for _, name, impact in candidates[:top_k]:
        label = FEATURE_LABELS.get(name, name.replace("_", " "))
        direction = "up" if impact > 0 else "down"
        out.append({
            "feature": name,
            "label": label,
            "pts_impact": round(impact, 2),
            "direction": direction,
            "text": f"{label.capitalize()} ({impact:+.1f} pts)",
        })
    return out


_SINGLETON: Optional[NBAPredictor] = None


def get_predictor() -> NBAPredictor:
    global _SINGLETON
    if _SINGLETON is None:
        _SINGLETON = NBAPredictor()
    return _SINGLETON


def reload_predictor(artifacts_dir: Path = ARTIFACTS_DIR) -> NBAPredictor:
    global _SINGLETON
    _SINGLETON = NBAPredictor(artifacts_dir)
    return _SINGLETON
