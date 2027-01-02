"""Zero-leakage Daily Weather (`KXHIGH*`) ML trainer & Kalshi out-of-sample backtester.

Pipeline:
  Stage 1 (`Weather Core`: `weather_temp_mu.lgb` + `weather_temp_sd.lgb`):
    Predicts exact NWS CLI daily high temperature `mu` and dynamic uncertainty `sigma` from:
      - 5 independent archived weather models (`HRRR`, `GFS`, `ECMWF`, `ICON`, `GEM`) Previous Runs
        (strictly causal: `D-1` checkpoints ONLY see Day-1/Day-2 runs; `D` checkpoints >=08:00 local see Day-0)
      - Chronological per-station rolling model bias (updated strictly AFTER each date settles)
      - Local meteorology (cloud cover, dew point depression, wind speed & sin/cos direction, precip)
      - Causal intraday airport ASOS observations (`valid_ts <= checkpoint_ts - 600s` at 08:00, 11:00, 14:00)
    Converts `(mu, sigma, obs_max_so_far)` -> exact continuity-corrected bucket win probability `p_core`.

  Stage 2 (`Weather Market`: `weather_market.lgb`):
    Trained using 3-fold date-grouped Out-of-Fold Stage 1 predictions on Train (zero overfit leakage!),
    anchored directly to `logit(kalshi_mid)` so LightGBM learns ONLY genuine residual edge over Kalshi.

  Out-of-Sample Evaluation (untouched final 20% chronological dates, date-clustered 95% CIs):
    - Temperature RMSE vs raw 5-model ensemble
    - Brier & LogLoss vs Kalshi Midpoint (overall, by checkpoint, by price band, by city)
    - Executable 1-contract Taker portfolios (+1c slippage stress)
    - Conservative Passive Maker portfolios (3h TTL, strict & swept fills, adverse-selection preserved)
      compared directly against a Naive Midpoint Maker control!

Usage:
    uv run python -m courtside.weather.train_weather
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import zlib
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import lightgbm as lgb
import numpy as np
from scipy.special import expit, logit

from .collect_weather import DEFAULT_WEATHER_DB
from .stations import STATION_BY_SERIES, WeatherStation, bucket_prob_yes

WEATHER_ARTIFACTS_DIR = Path("courtside/weather/artifacts")

# Checkpoints: (code, day_offset_from_target, local_hour)
# (-1, 18) = 6 PM the day before (strictly Day-1/Day-2 forecast runs ONLY, zero Day-0, zero same-day obs)
# ( 0,  8) = 8 AM target day (Day-0 00Z/06Z runs + morning ASOS obs up to 07:50 local)
# ( 0, 11) = 11 AM target day (Day-0 runs + ASOS obs up to 10:50 local)
# ( 0, 14) = 2 PM target day (Day-0 runs + ASOS obs up to 13:50 local)
CHECKPOINTS: tuple[tuple[str, int, int], ...] = (
    ("d_minus_1_18h", -1, 18),
    ("d0_08h", 0, 8),
    ("d0_11h", 0, 11),
    ("d0_14h", 0, 14),
)

MODEL_KEYS: tuple[str, ...] = (
    "ncep_hrrr_conus",
    "gfs_seamless",
    "ecmwf_ifs025",
    "icon_seamless",
    "gem_seamless",
)

TEMP_FEATURE_NAMES: list[str] = [
    "city_idx",
    "cp_hour",
    "has_nbs",
    "has_obs",
    "sin_doy",
    "cos_doy",
    "base_pred_f",
    "om_d1_ens_mean_f",
    "om_d1_ens_std_f",
    "om_d1_ens_min_f",
    "om_d1_ens_max_f",
    "om_d1_ens_range_f",
    "m_hrrr_d1_diff",
    "m_gfs_d1_diff",
    "m_ecmwf_d1_diff",
    "m_icon_d1_diff",
    "m_gem_d1_diff",
    "om_shift_d1_d2",
    "nbs_txn_minus_om_d1",
    "nbs_max_tmp_minus_txn",
    "nbs_xnd_f",
    "nbs_rev_f",
    "nbs_age_hrs",
    "nbs_aft_sky",
    "nbs_aft_wsp",
    "nbs_aft_sol",
    "bias_14d_base",
    "bias_60d_base",
    "bias_60d_hrrr",
    "bias_60d_ecmwf",
    "peak_hour_pred",
    "diurnal_range_pred",
    "aft_cloud_pct",
    "aft_dew_dep_f",
    "aft_wind_mph",
    "aft_wind_sin",
    "aft_wind_cos",
    "day_precip_mm",
    "obs_max_minus_base",
    "obs_now_minus_base",
    "obs_now_minus_nbs_hr",
    "obs_now_minus_hrrr_d1_hr",
    "obs_now_minus_ecmwf_d1_hr",
    "obs_now_minus_ens_d1_hr",
    "obs_heat_rate_2h",
    "obs_wind_kt",
    "obs_cloud_pct",
]

TEMP_FEAT_IDX: dict[str, int] = {name: i for i, name in enumerate(TEMP_FEATURE_NAMES)}

MARKET_WEATHER_FEATURES: list[str] = [
    "p_core",
    "p_core_norm",
    "kalshi_mid",
    "kalshi_ask",
    "kalshi_bid",
    "spread_c",
    "p_core_minus_mid",
    "p_core_norm_minus_mid",
    "p_core_minus_ask",
    "bucket_sum_mid",
    "mid_delta_2h",
    "log_vol_2h",
    "log_cum_vol",
    "is_yes",
    "is_between",
    "is_greater",
    "is_less",
    "dist_mu_to_center_z",
    "mu_sigma",
    "cp_hour",
    "has_nbs",
    "has_obs",
    "obs_max_minus_hi",
    "obs_now_minus_hr_pred",
    "om_d1_ens_std_f",
    "nbs_xnd_f",
    "nbs_rev_f",
    "nbs_txn_minus_om_d1",
    "city_idx",
    "sin_doy",
    "cos_doy",
]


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
    """Date-clustered 95% bootstrap CI (accounts for cross-city same-day weather correlation!)."""
    uniq = np.unique(date_ids)
    if len(uniq) < 2:
        v = float(np.sum(vals) if metric == "sum" else np.mean(vals))
        return round(v, 4), round(v, 4)
    d_sums = np.array([vals[date_ids == d].sum() for d in uniq], dtype=np.float64)
    d_cnts = np.array([np.sum(date_ids == d) for d in uniq], dtype=np.float64)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(uniq), size=(n_boot, len(uniq)))
    if metric == "sum":
        boot = d_sums[idx].sum(axis=1)
    else:
        boot = d_sums[idx].sum(axis=1) / np.maximum(d_cnts[idx].sum(axis=1), 1.0)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    return round(float(lo), 4), round(float(hi), 4)


class StationBiasState:
    """Strictly chronological rolling bias tracker (`actual_cli_high - model_pred_max`)."""

    def __init__(self) -> None:
        self._hist: dict[tuple[str, str], deque[float]] = defaultdict(lambda: deque(maxlen=60))

    def get_bias(self, series: str, key: str, window: int = 60) -> float:
        q = self._hist.get((series, key))
        if not q or len(q) < 3:
            return 0.0
        vals = list(q)[-window:]
        # Shrink toward 0 when sample count is small
        w = len(vals) / (len(vals) + 6.0)
        return float(w * (sum(vals) / len(vals)))

    def update(self, series: str, actual_f: float, preds: dict[str, Optional[float]], ens_mean: float) -> None:
        self._hist[(series, "ens")].append(actual_f - ens_mean)
        for k, v in preds.items():
            if v is not None:
                self._hist[(series, k)].append(actual_f - v)


def _safe_max(vals: Optional[list[Any]]) -> tuple[Optional[float], int]:
    if not vals:
        return None, 14
    best_v: Optional[float] = None
    best_i = 14
    for i, v in enumerate(vals):
        if v is None:
            continue
        fv = float(v)
        if best_v is None or fv > best_v:
            best_v = fv
            best_i = i
    return best_v, best_i


def _safe_mean(vals: list[float], default: float = 0.0) -> float:
    return float(sum(vals) / len(vals)) if vals else default


def _extract_model_hourly(om: dict[str, Any], var_base: str, model: str, run_suffix: str) -> Optional[list[Any]]:
    key = f"{var_base}{run_suffix}_{model}"
    return om.get(key)


def _interp_nbs_hour_temp(hr_map: dict[str, Any], target_hour: int) -> Optional[float]:
    """Linearly interpolate NOAA NBS 3-hourly local temperature to `target_hour`."""
    if not hr_map:
        return None
    pts = sorted((int(h), float(v)) for h, v in hr_map.items() if v is not None)
    if not pts:
        return None
    for h, v in pts:
        if h == target_hour:
            return v
    below = [(h, v) for h, v in pts if h < target_hour]
    above = [(h, v) for h, v in pts if h > target_hour]
    if below and above:
        h0, v0 = below[-1]
        h1, v1 = above[0]
        w = (target_hour - h0) / max(h1 - h0, 1)
        return v0 + w * (v1 - v0)
    return below[-1][1] if below else above[0][1]


def _extract_temp_features(
    st: WeatherStation,
    target_date: str,
    cp_day_offset: int,
    cp_local_hour: int,
    cp_ts: int,
    om: dict[str, Any],
    obs_list: list[list[Any]],
    bias_state: StationBiasState,
    mos_runs: Optional[list[dict[str, Any]]] = None,
    mos_publish_lag_s: int = 5400,
) -> Optional[tuple[list[float], float, Optional[float], float]]:
    """Build strictly ZERO-LEAKAGE temperature feature vector at one checkpoint.

    CRITICAL ANTI-LEAKAGE GUARANTEES:
      1. Open-Meteo Day-0 (`""` suffix) is COMPLETELY BANNED at every checkpoint because Open-Meteo
         stitches 0-hour afternoon analyses into Day-0. Only `_previous_day1` & `_previous_day2` are read.
      2. NOAA NBS MOS runs are filtered strictly to `rt <= cp_ts - mos_publish_lag_s` (90-min buffer).
      3. Airport ASOS observations are used ONLY on target day (`cp_day_offset >= 0`) and filtered
         strictly to `valid_ts <= cp_ts - 600` (10-min buffer).

    Returns `(feat_vec, base_pred_f, obs_max_so_far, obs_now_minus_hr_pred)`.
    """
    is_target_day = cp_day_offset >= 0

    # 1. Strictly pre-day Open-Meteo Previous Runs (`_previous_day1` & `_previous_day2` ONLY!)
    d1_max_by_m: dict[str, Optional[float]] = {}
    d2_max_by_m: dict[str, Optional[float]] = {}
    hr_d1_by_m: dict[str, Optional[list[Any]]] = {}
    peak_hours: list[int] = []
    min_vals: list[float] = []

    for m in MODEL_KEYS:
        arr_d1 = _extract_model_hourly(om, "temperature_2m", m, "_previous_day1")
        mx_d1, pk_i = _safe_max(arr_d1)
        d1_max_by_m[m] = mx_d1
        hr_d1_by_m[m] = arr_d1
        if mx_d1 is not None:
            peak_hours.append(pk_i)
            nums = [float(v) for v in (arr_d1 or []) if v is not None]
            if nums:
                min_vals.append(min(nums))
        mx_d2, _ = _safe_max(_extract_model_hourly(om, "temperature_2m", m, "_previous_day2"))
        d2_max_by_m[m] = mx_d2

    valid_d1 = [v for v in d1_max_by_m.values() if v is not None]
    if len(valid_d1) < 2:
        return None
    om_d1_mean = float(np.mean(valid_d1))
    om_d1_std = float(np.std(valid_d1))
    om_d1_min = float(min(valid_d1))
    om_d1_max = float(max(valid_d1))
    om_d1_range = om_d1_max - om_d1_min
    shifts_12 = [d1_max_by_m[m] - d2_max_by_m[m] for m in MODEL_KEYS if d1_max_by_m[m] is not None and d2_max_by_m[m] is not None]
    om_shift_d1_d2 = _safe_mean(shifts_12, 0.0)

    # Afternoon meteorology strictly from `_previous_day1` (never Day-0!)
    aft_clouds, aft_dew_deps, aft_winds, aft_wsin, aft_wcos, precips = [], [], [], [], [], []
    for m in ("gfs_seamless", "ecmwf_ifs025", "icon_seamless"):
        cl = _extract_model_hourly(om, "cloud_cover", m, "_previous_day1") or []
        dp = _extract_model_hourly(om, "dew_point_2m", m, "_previous_day1") or []
        tp = hr_d1_by_m.get(m) or []
        ws = _extract_model_hourly(om, "wind_speed_10m", m, "_previous_day1") or []
        wd = _extract_model_hourly(om, "wind_direction_10m", m, "_previous_day1") or []
        pr = _extract_model_hourly(om, "precipitation", m, "_previous_day1") or []
        for h_i in range(12, min(18, len(cl))):
            if cl[h_i] is not None:
                aft_clouds.append(float(cl[h_i]))
            if h_i < len(dp) and h_i < len(tp) and dp[h_i] is not None and tp[h_i] is not None:
                aft_dew_deps.append(float(tp[h_i]) - float(dp[h_i]))
            if h_i < len(ws) and ws[h_i] is not None:
                aft_winds.append(float(ws[h_i]))
            if h_i < len(wd) and wd[h_i] is not None:
                rad = math.radians(float(wd[h_i]))
                aft_wsin.append(math.sin(rad))
                aft_wcos.append(math.cos(rad))
        precips.extend(float(v) for v in pr if v is not None)

    aft_cloud = _safe_mean(aft_clouds, 50.0)
    aft_dew_dep = _safe_mean(aft_dew_deps, 15.0)
    aft_wind = _safe_mean(aft_winds, 8.0)
    aft_wind_sin = _safe_mean(aft_wsin, 0.0)
    aft_wind_cos = _safe_mean(aft_wcos, 0.0)
    day_precip = float(sum(precips) / 3.0) if precips else 0.0

    # 2. Strictly causal NOAA NBS MOS forecast (`rt <= cp_ts - 5400`)
    has_nbs = 0.0
    nbs_txn: Optional[float] = None
    nbs_max_tmp: Optional[float] = None
    nbs_xnd = 2.5
    nbs_rev = 0.0
    nbs_age_hrs = 24.0
    nbs_aft_sky = aft_cloud
    nbs_aft_wsp = aft_wind * 0.87
    nbs_aft_sol = 0.0
    nbs_hr_map: dict[str, Any] = {}

    if mos_runs:
        rt_cutoff = cp_ts - mos_publish_lag_s
        avail = [r for r in mos_runs if int(r.get("rt") or 0) <= rt_cutoff]
        avail_txn = [r for r in avail if r.get("txn") is not None]
        if avail_txn:
            latest = avail_txn[-1]
            has_nbs = 1.0
            nbs_txn = float(latest["txn"])
            nbs_max_tmp = float(latest["max_tmp"]) if latest.get("max_tmp") is not None else nbs_txn
            if latest.get("xnd") is not None:
                nbs_xnd = float(latest["xnd"])
            nbs_age_hrs = max(0.0, (cp_ts - int(latest["rt"])) / 3600.0)
            if latest.get("aft_sky") is not None:
                nbs_aft_sky = float(latest["aft_sky"])
            if latest.get("aft_wsp") is not None:
                nbs_aft_wsp = float(latest["aft_wsp"])
            if latest.get("aft_sol") is not None:
                nbs_aft_sol = float(latest["aft_sol"])
            nbs_hr_map = latest.get("hr") or {}
            # Revision vs the most recent run issued at least 6 hours earlier
            earlier_nbs = [r for r in avail_txn if int(r["rt"]) <= int(latest["rt"]) - 6 * 3600]
            if earlier_nbs:
                nbs_rev = nbs_txn - float(earlier_nbs[-1]["txn"])

    # Anchor base temperature forecast to strictly causal NOAA NBS `txn` when available, else OM Day-1 ensemble
    base_pred = nbs_txn if nbs_txn is not None else om_d1_mean

    # 3. Strictly causal intraday ASOS observations (ONLY on target day, valid_ts <= cp_ts - 600s)
    has_obs = 0.0
    obs_max: Optional[float] = None
    obs_now: Optional[float] = None
    obs_now_minus_nbs_hr = 0.0
    obs_now_minus_hrrr_hr = 0.0
    obs_now_minus_ecmwf_hr = 0.0
    obs_now_minus_ens_hr = 0.0
    obs_heat_rate_2h = 0.0
    obs_wind_kt = 0.0
    obs_cloud_pct = nbs_aft_sky

    if is_target_day and obs_list:
        tz = ZoneInfo(st.tz)
        d_obj = date.fromisoformat(target_date)
        day_start_ts = int(datetime(d_obj.year, d_obj.month, d_obj.day, 0, 0, tzinfo=tz).timestamp())
        cutoff_ts = cp_ts - 600  # 10-minute conservative publication delay
        today_obs = [o for o in obs_list if day_start_ts <= o[0] <= cutoff_ts]
        if today_obs:
            has_obs = 1.0
            obs_max = max(float(o[1]) for o in today_obs)
            last = today_obs[-1]
            obs_now = float(last[1])
            obs_wind_kt = float(last[3]) if last[3] is not None else nbs_aft_wsp
            if last[5] is not None:
                obs_cloud_pct = float(last[5])
            earlier = [o for o in today_obs if last[0] - 9000 <= o[0] <= last[0] - 5400]
            if earlier:
                dt_h = max((last[0] - earlier[-1][0]) / 3600.0, 0.5)
                obs_heat_rate_2h = (obs_now - float(earlier[-1][1])) / dt_h

            hr_idx = max(0, min(23, cp_local_hour))
            nbs_hr_p = _interp_nbs_hour_temp(nbs_hr_map, hr_idx)
            if nbs_hr_p is not None:
                obs_now_minus_nbs_hr = obs_now - nbs_hr_p
            hrrr_arr = hr_d1_by_m.get("ncep_hrrr_conus") or []
            ecmwf_arr = hr_d1_by_m.get("ecmwf_ifs025") or []
            hr_preds = [
                float(hr_d1_by_m[m][hr_idx])
                for m in MODEL_KEYS
                if hr_d1_by_m.get(m) and hr_idx < len(hr_d1_by_m[m]) and hr_d1_by_m[m][hr_idx] is not None
            ]
            if hr_preds:
                obs_now_minus_ens_hr = obs_now - float(np.mean(hr_preds))
            if hr_idx < len(hrrr_arr) and hrrr_arr[hr_idx] is not None:
                obs_now_minus_hrrr_hr = obs_now - float(hrrr_arr[hr_idx])
            if hr_idx < len(ecmwf_arr) and ecmwf_arr[hr_idx] is not None:
                obs_now_minus_ecmwf_hr = obs_now - float(ecmwf_arr[hr_idx])

    doy = date.fromisoformat(target_date).timetuple().tm_yday
    ang = 2.0 * math.pi * doy / 365.25
    cp_hour_feat = float(cp_local_hour - 24) if cp_day_offset < 0 else float(cp_local_hour)

    feat = [
        float(st.city_idx),
        cp_hour_feat,
        has_nbs,
        has_obs,
        math.sin(ang),
        math.cos(ang),
        base_pred,
        om_d1_mean,
        om_d1_std,
        om_d1_min,
        om_d1_max,
        om_d1_range,
        (d1_max_by_m["ncep_hrrr_conus"] - om_d1_mean) if d1_max_by_m["ncep_hrrr_conus"] is not None else 0.0,
        (d1_max_by_m["gfs_seamless"] - om_d1_mean) if d1_max_by_m["gfs_seamless"] is not None else 0.0,
        (d1_max_by_m["ecmwf_ifs025"] - om_d1_mean) if d1_max_by_m["ecmwf_ifs025"] is not None else 0.0,
        (d1_max_by_m["icon_seamless"] - om_d1_mean) if d1_max_by_m["icon_seamless"] is not None else 0.0,
        (d1_max_by_m["gem_seamless"] - om_d1_mean) if d1_max_by_m["gem_seamless"] is not None else 0.0,
        om_shift_d1_d2,
        (nbs_txn - om_d1_mean) if nbs_txn is not None else 0.0,
        (nbs_max_tmp - nbs_txn) if (nbs_max_tmp is not None and nbs_txn is not None) else 0.0,
        nbs_xnd,
        nbs_rev,
        nbs_age_hrs,
        nbs_aft_sky,
        nbs_aft_wsp,
        nbs_aft_sol,
        bias_state.get_bias(st.series_ticker, "ens", window=14),
        bias_state.get_bias(st.series_ticker, "ens", window=60),
        bias_state.get_bias(st.series_ticker, "ncep_hrrr_conus", window=60),
        bias_state.get_bias(st.series_ticker, "ecmwf_ifs025", window=60),
        _safe_mean([float(h) for h in peak_hours], 14.0),
        om_d1_mean - _safe_mean(min_vals, om_d1_mean - 15.0),
        aft_cloud,
        aft_dew_dep,
        aft_wind,
        aft_wind_sin,
        aft_wind_cos,
        day_precip,
        (obs_max - base_pred) if obs_max is not None else 0.0,
        (obs_now - base_pred) if obs_now is not None else 0.0,
        obs_now_minus_nbs_hr,
        obs_now_minus_hrrr_hr,
        obs_now_minus_ecmwf_hr,
        obs_now_minus_ens_hr,
        obs_heat_rate_2h,
        obs_wind_kt,
        obs_cloud_pct,
    ]
    obs_hr_res = obs_now_minus_nbs_hr if has_nbs else obs_now_minus_ens_hr
    return feat, base_pred, obs_max, obs_hr_res


def _infer_high_from_markets(mkts: list[dict[str, Any]]) -> Optional[float]:
    for m in mkts:
        if m["result"] != "yes":
            continue
        lo, hi = m["lo_int"], m["hi_int"]
        if lo is not None and hi is not None:
            return 0.5 * (lo + hi)
        if lo is not None:
            return float(lo) + 1.0
        if hi is not None:
            return float(hi) - 1.0
    return None


def _candle_at_or_before(candles: list[list[Any]], ts: int, max_age_s: int = 7200) -> Optional[list[Any]]:
    best = None
    for c in candles:
        if c[0] <= ts:
            best = c
        else:
            break
    if best is None or ts - best[0] > max_age_s:
        return None
    return best


def build_weather_dataset(db_path: Path = DEFAULT_WEATHER_DB) -> dict[str, Any]:
    """Chronologically assemble Stage-1 temperature rows & Stage-2 real-quote Kalshi weather rows."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    # Load Open-Meteo runs, CLI actuals, and ASOS obs indexed by (series, date)
    om_map: dict[tuple[str, str], dict[str, Any]] = {}
    for r in conn.execute("SELECT series_ticker, target_date, hourly_zlib FROM openmeteo_runs").fetchall():
        om_map[(r["series_ticker"], r["target_date"])] = json.loads(zlib.decompress(r["hourly_zlib"]).decode("utf-8"))

    cli_map: dict[tuple[str, str], float] = {
        (r["series_ticker"], r["target_date"]): float(r["high_f"])
        for r in conn.execute("SELECT series_ticker, target_date, high_f FROM cli_actuals").fetchall()
    }

    obs_by_station_udate: dict[tuple[str, str], list[list[Any]]] = {}
    for r in conn.execute("SELECT series_ticker, obs_date, obs_zlib FROM station_obs").fetchall():
        obs_by_station_udate[(r["series_ticker"], r["obs_date"])] = json.loads(zlib.decompress(r["obs_zlib"]).decode("utf-8"))

    mos_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
    has_mos_tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='mos_runs'").fetchone()
    if has_mos_tbl:
        for r in conn.execute("SELECT series_ticker, target_date, mos_zlib FROM mos_runs").fetchall():
            mos_map[(r["series_ticker"], r["target_date"])] = json.loads(zlib.decompress(r["mos_zlib"]).decode("utf-8"))
    print(f"[weather] Loaded {len(mos_map):,} strictly timestamped NOAA NBS MOS city-days", flush=True)

    # Group settled markets by (target_date, series_ticker) strictly chronologically!
    m_rows = conn.execute(
        "SELECT * FROM weather_markets WHERE candles_fetched=1 ORDER BY target_date ASC, series_ticker ASC, ticker ASC"
    ).fetchall()
    conn.close()

    by_date_series: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for mr in m_rows:
        d = dict(mr)
        d["candles"] = json.loads(zlib.decompress(d["candles_zlib"]).decode("utf-8")) if d["candles_zlib"] else []
        by_date_series[d["target_date"]][d["series_ticker"]].append(d)

    all_dates = sorted(by_date_series.keys())
    bias_state = StationBiasState()

    # Stage 1 temperature rows (one per city x target_date x checkpoint)
    temp_X: list[list[float]] = []
    temp_y: list[float] = []        # actual_high_f - ens_mean_f
    temp_actual: list[float] = []
    temp_ens: list[float] = []
    temp_date: list[str] = []
    temp_cp: list[str] = []
    temp_city: list[str] = []
    temp_obs_max: list[Optional[float]] = []
    temp_obs_res: list[float] = []

    # Link each market quote row to its Stage-1 temp_row_idx!
    mkt_records: list[dict[str, Any]] = []
    ticker_vocab: dict[str, int] = {}

    for t_date in all_dates:
        # Process ALL cities for `t_date` BEFORE updating bias_state (zero same-day leakage!)
        day_updates: list[tuple[str, float, dict[str, Optional[float]], float]] = []
        d_obj = date.fromisoformat(t_date)
        next_udate = (d_obj + timedelta(days=1)).isoformat()

        for series, mkts in by_date_series[t_date].items():
            st = STATION_BY_SERIES.get(series)
            if st is None:
                continue
            om = om_map.get((series, t_date))
            if om is None:
                continue
            actual_high = cli_map.get((series, t_date))
            if actual_high is None:
                actual_high = _infer_high_from_markets(mkts)
            if actual_high is None:
                continue

            # Combine UTC date and next UTC date ASOS obs (since local afternoon in US crosses 00Z UTC!)
            obs_comb = list(obs_by_station_udate.get((series, t_date), [])) + list(obs_by_station_udate.get((series, next_udate), []))
            obs_comb.sort(key=lambda x: x[0])

            tz = ZoneInfo(st.tz)
            mos_runs = mos_map.get((series, t_date)) or []
            # Record strictly pre-day (`_previous_day1`) predictions for end-of-day bias update (never Day-0!)
            d1_preds = {m: _safe_max(_extract_model_hourly(om, "temperature_2m", m, "_previous_day1"))[0] for m in MODEL_KEYS}
            v_d1 = [v for v in d1_preds.values() if v is not None]
            if v_d1:
                day_updates.append((series, actual_high, d1_preds, float(np.mean(v_d1))))

            for cp_name, day_off, loc_hr in CHECKPOINTS:
                cp_d = d_obj + timedelta(days=day_off)
                cp_dt = datetime(cp_d.year, cp_d.month, cp_d.day, loc_hr, 0, tzinfo=tz)
                cp_ts = int(cp_dt.timestamp())

                res = _extract_temp_features(st, t_date, day_off, loc_hr, cp_ts, om, obs_comb, bias_state, mos_runs=mos_runs)
                if res is None:
                    continue
                t_feat, base_pred, obs_max, obs_res_hr = res
                temp_idx = len(temp_X)
                temp_X.append(t_feat)
                temp_y.append(actual_high - base_pred)
                temp_actual.append(actual_high)
                temp_ens.append(base_pred)
                temp_date.append(t_date)
                temp_cp.append(cp_name)
                temp_city.append(series)
                temp_obs_max.append(obs_max)
                temp_obs_res.append(obs_res_hr)

                # Snapshot ALL buckets of this city-day at `cp_ts` (compute bucket_sum_mid!)
                snaps: list[tuple[dict[str, Any], list[Any], Optional[list[Any]], float]] = []
                sum_yes_mid = 0.0
                for m in mkts:
                    c_now = _candle_at_or_before(m["candles"], cp_ts, max_age_s=7200)
                    if c_now is None:
                        continue
                    _, yb, ya, _ = c_now
                    if 0 <= yb <= ya <= 100 and (yb > 0 or ya < 100):
                        sum_yes_mid += 0.5 * (yb + ya) / 100.0
                    c_2h = _candle_at_or_before(m["candles"], cp_ts - 7200, max_age_s=7200)
                    cum_v = sum(float(c[3]) for c in m["candles"] if c[0] <= cp_ts)
                    snaps.append((m, c_now, c_2h, cum_v))

                if not snaps:
                    continue

                for m, c_now, c_2h, cum_v in snaps:
                    _, yb, ya, vol_now = c_now
                    vol_2h = sum(float(c[3]) for c in m["candles"] if cp_ts - 7200 < c[0] <= cp_ts)
                    tk_id = ticker_vocab.setdefault(m["ticker"], len(ticker_vocab))

                    # Forward 1..3h candle lows for Maker limit-order fill verification ONLY (NEVER a feature!)
                    fut_candles = [c for c in m["candles"] if cp_ts < c[0] <= cp_ts + 3 * 3600]

                    for is_yes, bid, ask, b_2h, a_2h, won in (
                        (
                            1, yb, ya,
                            c_2h[1] if c_2h else None, c_2h[2] if c_2h else None,
                            1 if m["result"] == "yes" else 0,
                        ),
                        (
                            0, 100 - ya, 100 - yb,
                            (100 - c_2h[2]) if c_2h else None, (100 - c_2h[1]) if c_2h else None,
                            1 if m["result"] == "no" else 0,
                        ),
                    ):
                        if bid <= 0 or ask >= 100 or ask < bid:
                            continue
                        spread = ask - bid
                        # Liquid range: 10-95c ask, spread <= 8c
                        if not (10 <= ask <= 95) or spread > 8:
                            continue

                        fut_min_ask = 100
                        fut_min_bid_vol = 100
                        for fc in fut_candles:
                            fb = fc[1] if is_yes else (100 - fc[2])
                            fa = fc[2] if is_yes else (100 - fc[1])
                            fv = float(fc[3])
                            if 0 < fb <= fa < 100:
                                if fa < fut_min_ask:
                                    fut_min_ask = fa
                                if fv > 0 and fb < fut_min_bid_vol:
                                    fut_min_bid_vol = fb

                        mid_p = 0.5 * (bid + ask) / 100.0
                        mid_d2 = (mid_p - 0.5 * (b_2h + a_2h) / 100.0) if (b_2h is not None and a_2h is not None) else 0.0
                        mkt_records.append({
                            "temp_idx": temp_idx,
                            "target_date": t_date,
                            "series": series,
                            "city_idx": st.city_idx,
                            "cp": cp_name,
                            "cp_ts": cp_ts,
                            "tk_id": tk_id,
                            "strike_type": m["strike_type"],
                            "lo_int": m["lo_int"],
                            "hi_int": m["hi_int"],
                            "is_yes": is_yes,
                            "bid": bid,
                            "ask": ask,
                            "spread": spread,
                            "mid_p": mid_p,
                            "bucket_sum_mid": sum_yes_mid,
                            "mid_d2": mid_d2,
                            "vol_2h": vol_2h,
                            "cum_v": cum_v,
                            "fut_min_ask": fut_min_ask,
                            "fut_min_bid_vol": fut_min_bid_vol,
                            "won": won,
                        })

        for series, actual_f, preds, ens_m in day_updates:
            bias_state.update(series, actual_f, preds, ens_m)

    return {
        "dates": all_dates,
        "temp_X": np.asarray(temp_X, dtype=np.float32),
        "temp_y": np.asarray(temp_y, dtype=np.float32),
        "temp_actual": np.asarray(temp_actual, dtype=np.float32),
        "temp_ens": np.asarray(temp_ens, dtype=np.float32),
        "temp_date": np.asarray(temp_date),
        "temp_cp": np.asarray(temp_cp),
        "temp_city": np.asarray(temp_city),
        "temp_obs_max": temp_obs_max,
        "temp_obs_res": np.asarray(temp_obs_res, dtype=np.float32),
        "mkt_records": mkt_records,
    }


def _fit_temp_models(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_va: np.ndarray,
    y_va: np.ndarray,
) -> tuple[lgb.Booster, lgb.Booster, float]:
    """Fit Stage-1 temperature mean residual + dynamic uncertainty models."""
    dtr = lgb.Dataset(X_tr, label=y_tr, feature_name=TEMP_FEATURE_NAMES)
    dva = lgb.Dataset(X_va, label=y_va, feature_name=TEMP_FEATURE_NAMES, reference=dtr)
    mu_model = lgb.train(
        {
            "objective": "regression",
            "metric": "rmse",
            "learning_rate": 0.02,
            "num_leaves": 31,
            "min_child_samples": 40,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.7,
            "reg_alpha": 2.0,
            "reg_lambda": 20.0,
            "n_jobs": -1,
            "verbose": -1,
            "seed": 42,
        },
        dtr,
        num_boost_round=1200,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )

    # Fit log-abs-residual uncertainty model strictly on residuals
    res_tr = np.log(np.maximum(np.abs(y_tr - mu_model.predict(X_tr)), 0.25))
    res_va = np.log(np.maximum(np.abs(y_va - mu_model.predict(X_va)), 0.25))
    sd_tr = lgb.Dataset(X_tr, label=res_tr, feature_name=TEMP_FEATURE_NAMES)
    sd_va = lgb.Dataset(X_va, label=res_va, feature_name=TEMP_FEATURE_NAMES, reference=sd_tr)
    sd_model = lgb.train(
        {
            "objective": "regression",
            "metric": "rmse",
            "learning_rate": 0.02,
            "num_leaves": 15,
            "min_child_samples": 60,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.7,
            "reg_alpha": 4.0,
            "reg_lambda": 40.0,
            "n_jobs": -1,
            "verbose": -1,
            "seed": 43,
        },
        sd_tr,
        num_boost_round=800,
        valid_sets=[sd_va],
        callbacks=[lgb.early_stopping(40, verbose=False)],
    )

    # Calibrate Gaussian scale factor ONLY on Val so `mean(((y - mu)/sigma)^2) == 1.0`
    raw_sd_va = np.clip(np.exp(sd_model.predict(X_va)), 0.35, 12.0)
    err_va = y_va - mu_model.predict(X_va)
    scale = float(np.sqrt(np.mean((err_va / raw_sd_va) ** 2)))
    scale = float(np.clip(scale, 0.5, 3.0))
    return mu_model, sd_model, scale


def eval_weather_taker_portfolio(
    probs: np.ndarray,
    asks: np.ndarray,
    y: np.ndarray,
    date_ids: np.ndarray,
    city_ids: np.ndarray,
    ts: np.ndarray,
    *,
    min_ev_cents: float = 0.5,
    extra_slip_cents: float = 0.0,
) -> dict[str, Any]:
    """Chronological 1-contract Taker sim: max 1 entry per (city, target_date) to avoid correlated stacking."""
    order = np.argsort(ts, kind="mergesort")
    taken: set[tuple[int, int]] = set()
    pnls: list[float] = []
    dids: list[int] = []
    costs: list[float] = []
    wins = 0
    for i in order:
        ask = float(asks[i])
        ev = float(probs[i]) * 100.0 - ask - _taker_fee_cents(ask)
        if ev < min_ev_cents:
            continue
        bkey = (int(date_ids[i]), int(city_ids[i]))
        if bkey in taken:
            continue
        taken.add(bkey)
        fill_ask = min(99.0, ask + extra_slip_cents)
        cost = (fill_ask + _taker_fee_cents(fill_ask)) / 100.0
        payout = 1.0 if int(y[i]) == 1 else 0.0
        pnls.append(payout - cost)
        costs.append(cost)
        dids.append(int(date_ids[i]))
        wins += int(y[i])
    if not pnls:
        return {"entries": 0, "days": 0, "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0]}
    arr = np.asarray(pnls, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    tot_cost = float(np.sum(costs))
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
    return {
        "entries": len(pnls),
        "days": int(len(np.unique(darr))),
        "win_rate": round(wins / len(pnls), 4),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(tot_cost, 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
    }


def eval_weather_maker_portfolio(
    probs: np.ndarray,
    mids: np.ndarray,
    bids: np.ndarray,
    asks: np.ndarray,
    fut_min_ask: np.ndarray,
    fut_min_bid_vol: np.ndarray,
    y: np.ndarray,
    date_ids: np.ndarray,
    city_ids: np.ndarray,
    ts: np.ndarray,
    *,
    mode: str = "improve_1c",
    fill_rule: str = "swept",
    min_ev_cents: float = 1.0,
    min_mid_edge_cents: float = 0.5,
) -> dict[str, Any]:
    """Conservative passive Maker limit-order sim (3h TTL, adverse-selection preserved!)."""
    order = np.argsort(ts, kind="mergesort")
    filled_city_day: set[tuple[int, int]] = set()
    busy_until: dict[tuple[int, int], int] = {}
    posted = 0
    pnls: list[float] = []
    dids: list[int] = []
    costs: list[float] = []
    wins = 0
    for i in order:
        ask = int(asks[i])
        bid = int(bids[i])
        if bid <= 0 or ask <= bid or ask >= 100:
            continue
        spread = ask - bid
        limit_c = (bid + 1) if (mode == "improve_1c" and spread >= 2) else bid
        if limit_c >= ask:
            continue
        mid_edge_c = (float(probs[i]) - float(mids[i])) * 100.0
        if mid_edge_c < min_mid_edge_cents:
            continue
        ev = float(probs[i]) * 100.0 - float(limit_c) - _maker_fee_cents(float(limit_c))
        if ev < min_ev_cents:
            continue
        bkey = (int(date_ids[i]), int(city_ids[i]))
        t_now = int(ts[i])
        if bkey in filled_city_day or t_now < busy_until.get(bkey, 0):
            continue
        posted += 1
        busy_until[bkey] = t_now + 3 * 3600

        f_ask = int(fut_min_ask[i])
        f_bid_v = int(fut_min_bid_vol[i])
        is_filled = (f_ask <= limit_c) if fill_rule == "strict" else ((f_ask <= limit_c) or (f_bid_v < limit_c))
        if not is_filled:
            continue

        filled_city_day.add(bkey)
        cost = (float(limit_c) + _maker_fee_cents(float(limit_c))) / 100.0
        payout = 1.0 if int(y[i]) == 1 else 0.0
        pnls.append(payout - cost)
        costs.append(cost)
        dids.append(int(date_ids[i]))
        wins += int(y[i])

    if not pnls:
        return {
            "posted": posted, "filled": 0, "fill_rate": 0.0, "days": 0,
            "win_rate": 0.0, "pnl_usd": 0.0, "roi_pct": 0.0, "ci95_usd": [0.0, 0.0],
        }
    arr = np.asarray(pnls, dtype=np.float64)
    darr = np.asarray(dids, dtype=np.int32)
    tot_cost = float(np.sum(costs))
    ci = _date_bootstrap_ci(arr, darr, metric="sum")
    return {
        "posted": posted,
        "filled": len(pnls),
        "fill_rate": round(len(pnls) / max(posted, 1), 4),
        "days": int(len(np.unique(darr))),
        "win_rate": round(wins / len(pnls), 4),
        "pnl_usd": round(float(arr.sum()), 2),
        "roi_pct": round(float(arr.sum()) / max(tot_cost, 1e-6) * 100.0, 2),
        "ci95_usd": [round(ci[0], 2), round(ci[1], 2)],
    }


def train_weather_models(
    *,
    db_path: Path = DEFAULT_WEATHER_DB,
    out_dir: Path = WEATHER_ARTIFACTS_DIR,
) -> dict[str, Any]:
    t0 = time.monotonic()
    data = build_weather_dataset(db_path)
    dates = data["dates"]
    if len(dates) < 30:
        raise RuntimeError(f"Need at least 30 settled dates; found {len(dates)}")

    # Strictly chronological date-grouped 60% Train / 20% Val / 20% Untouched Test
    n_d = len(dates)
    tr_end = int(n_d * 0.60)
    va_end = int(n_d * 0.80)
    tr_dates = set(dates[:tr_end])
    va_dates = set(dates[tr_end:va_end])
    te_dates = set(dates[va_end:])
    date_to_id = {d: i for i, d in enumerate(dates)}

    tX = data["temp_X"]
    ty = data["temp_y"]
    t_dates = data["temp_date"]
    t_tr = np.isin(t_dates, list(tr_dates))
    t_va = np.isin(t_dates, list(va_dates))
    t_te = np.isin(t_dates, list(te_dates))

    print(
        f"[weather] Chronological date split: Train={len(tr_dates)}d ({dates[0]}..{dates[tr_end-1]}), "
        f"Val={len(va_dates)}d ({dates[tr_end]}..{dates[va_end-1]}), "
        f"Test={len(te_dates)}d ({dates[va_end]}..{dates[-1]})",
        flush=True,
    )

    # 1. Stage-1 3-fold date-grouped OOF predictions on Train (prevents Stage-2 overfitting!)
    mu_pred_all = np.zeros(len(tX), dtype=np.float64)
    sd_pred_all = np.ones(len(tX), dtype=np.float64) * 2.5

    tr_date_list = sorted(tr_dates)
    folds = np.array_split(tr_date_list, 3)
    for fi in range(3):
        val_f = set(folds[fi].tolist())
        trn_f = tr_dates - val_f
        m_f_tr = np.isin(t_dates, list(trn_f))
        m_f_va = np.isin(t_dates, list(val_f))
        if int(m_f_tr.sum()) < 50 or int(m_f_va.sum()) < 20:
            continue
        mm, sm, sc = _fit_temp_models(tX[m_f_tr], ty[m_f_tr], tX[m_f_va], ty[m_f_va])
        mu_pred_all[m_f_va] = data["temp_ens"][m_f_va] + mm.predict(tX[m_f_va])
        sd_pred_all[m_f_va] = np.clip(np.exp(sm.predict(tX[m_f_va])) * sc, 0.4, 15.0)

    # Final Stage-1 fit on all Train (early-stopped & calibrated on Val) -> predict Val & Test
    mu_model, sd_model, sd_scale = _fit_temp_models(tX[t_tr], ty[t_tr], tX[t_va], ty[t_va])
    for mask in (t_va, t_te):
        mu_pred_all[mask] = data["temp_ens"][mask] + mu_model.predict(tX[mask])
        sd_pred_all[mask] = np.clip(np.exp(sd_model.predict(tX[mask])) * sd_scale, 0.4, 15.0)

    out_dir.mkdir(parents=True, exist_ok=True)
    mu_model.save_model(str(out_dir / "weather_temp_mu.lgb"))
    sd_model.save_model(str(out_dir / "weather_temp_sd.lgb"))

    # Temperature RMSE report on untouched Test dates by checkpoint
    temp_test_report: dict[str, Any] = {}
    for cp_name, _, _ in CHECKPOINTS:
        cm = t_te & (data["temp_cp"] == cp_name)
        if int(cm.sum()) == 0:
            continue
        ens_rmse = float(np.sqrt(np.mean((data["temp_actual"][cm] - data["temp_ens"][cm]) ** 2)))
        core_rmse = float(np.sqrt(np.mean((data["temp_actual"][cm] - mu_pred_all[cm]) ** 2)))
        temp_test_report[cp_name] = {
            "n": int(cm.sum()),
            "raw_ens_rmse_f": round(ens_rmse, 3),
            "weather_core_rmse_f": round(core_rmse, 3),
            "mean_sigma_f": round(float(np.mean(sd_pred_all[cm])), 3),
        }

    # 2. Build Stage-2 Market feature matrix from OOF/Val/Test Stage-1 `(mu, sigma)`
    mkts = data["mkt_records"]
    # First compute per-(temp_idx) sum of p_core_yes across all buckets for coherent normalization
    yes_sum_by_tidx: dict[int, float] = defaultdict(float)
    p_core_yes_cache: dict[tuple[int, int], float] = {}
    for rec in mkts:
        tidx = rec["temp_idx"]
        key = (tidx, rec["tk_id"])
        if key not in p_core_yes_cache:
            py = bucket_prob_yes(
                mu_pred_all[tidx],
                sd_pred_all[tidx],
                rec["lo_int"],
                rec["hi_int"],
                obs_max_so_far=data["temp_obs_max"][tidx],
            )
            p_core_yes_cache[key] = py
            yes_sum_by_tidx[tidx] += py

    X_m: list[list[float]] = []
    y_m: list[int] = []
    m_date_id: list[int] = []
    m_city_id: list[int] = []
    m_cp: list[str] = []
    m_ask: list[int] = []
    m_bid: list[int] = []
    m_fask: list[int] = []
    m_fbidv: list[int] = []
    m_ts: list[int] = []
    m_split: list[int] = []

    for rec in mkts:
        tidx = rec["temp_idx"]
        td = rec["target_date"]
        sp = 0 if td in tr_dates else (1 if td in va_dates else (2 if td in te_dates else -1))
        if sp < 0:
            continue
        py = p_core_yes_cache[(tidx, rec["tk_id"])]
        py_norm = py / max(yes_sum_by_tidx[tidx], 0.5)
        p_core = py if rec["is_yes"] else (1.0 - py)
        p_core_norm = py_norm if rec["is_yes"] else (1.0 - py_norm)
        p_core = min(max(p_core, 0.0005), 0.9995)
        p_core_norm = min(max(p_core_norm, 0.0005), 0.9995)

        mu = mu_pred_all[tidx]
        sd = sd_pred_all[tidx]
        lo, hi = rec["lo_int"], rec["hi_int"]
        if lo is not None and hi is not None:
            center = 0.5 * (lo + hi)
        elif lo is not None:
            center = float(lo) + 1.0
        else:
            center = float(hi) - 1.0
        dist_z = (mu - center) / max(sd, 0.35)

        obs_mx = data["temp_obs_max"][tidx]
        obs_max_minus_hi = (obs_mx - float(hi)) if (obs_mx is not None and hi is not None) else -10.0

        tf = tX[tidx]
        X_m.append([
            p_core,
            p_core_norm,
            rec["mid_p"],
            rec["ask"] / 100.0,
            rec["bid"] / 100.0,
            float(rec["spread"]),
            p_core - rec["mid_p"],
            p_core_norm - rec["mid_p"],
            p_core - rec["ask"] / 100.0,
            rec["bucket_sum_mid"],
            rec["mid_d2"],
            math.log1p(max(rec["vol_2h"], 0.0)),
            math.log1p(max(rec["cum_v"], 0.0)),
            float(rec["is_yes"]),
            1.0 if rec["strike_type"] == "between" else 0.0,
            1.0 if rec["strike_type"] == "greater" else 0.0,
            1.0 if rec["strike_type"] == "less" else 0.0,
            dist_z,
            sd,
            float(tf[TEMP_FEAT_IDX["cp_hour"]]),
            float(tf[TEMP_FEAT_IDX["has_nbs"]]),
            float(tf[TEMP_FEAT_IDX["has_obs"]]),
            obs_max_minus_hi,
            float(data["temp_obs_res"][tidx]),
            float(tf[TEMP_FEAT_IDX["om_d1_ens_std_f"]]),
            float(tf[TEMP_FEAT_IDX["nbs_xnd_f"]]),
            float(tf[TEMP_FEAT_IDX["nbs_rev_f"]]),
            float(tf[TEMP_FEAT_IDX["nbs_txn_minus_om_d1"]]),
            float(rec["city_idx"]),
            float(tf[TEMP_FEAT_IDX["sin_doy"]]),
            float(tf[TEMP_FEAT_IDX["cos_doy"]]),
        ])
        y_m.append(rec["won"])
        m_date_id.append(date_to_id[td])
        m_city_id.append(rec["city_idx"])
        m_cp.append(rec["cp"])
        m_ask.append(rec["ask"])
        m_bid.append(rec["bid"])
        m_fask.append(rec["fut_min_ask"])
        m_fbidv.append(rec["fut_min_bid_vol"])
        m_ts.append(rec["cp_ts"])
        m_split.append(sp)

    Xm = np.asarray(X_m, dtype=np.float32)
    ym = np.asarray(y_m, dtype=np.int8)
    sp_arr = np.asarray(m_split, dtype=np.int8)
    tr_m, va_m, te_m = sp_arr == 0, sp_arr == 1, sp_arr == 2
    print(f"[weather] Market quotes: Train={int(tr_m.sum()):,}, Val={int(va_m.sum()):,}, Test={int(te_m.sum()):,}", flush=True)

    # Anchor strictly to Kalshi live midpoint `logit(kalshi_mid)`!
    init_all = logit(np.clip(Xm[:, 2], 1e-4, 1.0 - 1e-4)).astype(np.float32)
    dtr = lgb.Dataset(Xm[tr_m], label=ym[tr_m], init_score=init_all[tr_m], feature_name=MARKET_WEATHER_FEATURES)
    dva = lgb.Dataset(Xm[va_m], label=ym[va_m], init_score=init_all[va_m], feature_name=MARKET_WEATHER_FEATURES, reference=dtr)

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
    mkt_model.save_model(str(out_dir / "weather_market.lgb"))

    # Evaluate on untouched Test dates
    p_mid_te = Xm[te_m, 2].astype(np.float64)
    p_core_te = Xm[te_m, 0].astype(np.float64)
    p_blend_te = 0.5 * p_mid_te + 0.5 * p_core_te
    p_mkt_te = expit(init_all[te_m] + mkt_model.predict(Xm[te_m], raw_score=True))
    y_te = ym[te_m].astype(np.float64)
    y_te_i = ym[te_m]
    d_te = np.asarray(m_date_id, dtype=np.int32)[te_m]
    c_te = np.asarray(m_city_id, dtype=np.int32)[te_m]
    cp_te = np.asarray(m_cp)[te_m]
    ask_te = np.asarray(m_ask, dtype=np.int16)[te_m]
    bid_te = np.asarray(m_bid, dtype=np.int16)[te_m]
    fask_te = np.asarray(m_fask, dtype=np.int16)[te_m]
    fbidv_te = np.asarray(m_fbidv, dtype=np.int16)[te_m]
    ts_te = np.asarray(m_ts, dtype=np.int64)[te_m]

    brier_ci = _date_bootstrap_ci((p_mkt_te - y_te) ** 2 - (p_mid_te - y_te) ** 2, d_te, metric="mean")

    by_checkpoint: dict[str, Any] = {}
    for cp_name, _, _ in CHECKPOINTS:
        cm = cp_te == cp_name
        if int(cm.sum()) == 0:
            continue
        ci_c = _date_bootstrap_ci((p_mkt_te[cm] - y_te[cm]) ** 2 - (p_mid_te[cm] - y_te[cm]) ** 2, d_te[cm], metric="mean")
        by_checkpoint[cp_name] = {
            "n": int(cm.sum()),
            "mid_brier": round(_brier(p_mid_te[cm], y_te[cm]), 5),
            "core_brier": round(_brier(p_core_te[cm], y_te[cm]), 5),
            "market_brier": round(_brier(p_mkt_te[cm], y_te[cm]), 5),
            "market_minus_mid_ci95": [round(ci_c[0], 5), round(ci_c[1], 5)],
            "mid_ll": round(_logloss(p_mid_te[cm], y_te[cm]), 5),
            "market_ll": round(_logloss(p_mkt_te[cm], y_te[cm]), 5),
            "taker_market_ev10": eval_weather_taker_portfolio(p_mkt_te[cm], ask_te[cm], y_te_i[cm], d_te[cm], c_te[cm], ts_te[cm], min_ev_cents=1.0),
            "maker_imp1_edge10_swept": eval_weather_maker_portfolio(p_mkt_te[cm], p_mid_te[cm], bid_te[cm], ask_te[cm], fask_te[cm], fbidv_te[cm], y_te_i[cm], d_te[cm], c_te[cm], ts_te[cm], mode="improve_1c", fill_rule="swept", min_ev_cents=1.5, min_mid_edge_cents=1.0),
        }

    by_price_band: dict[str, Any] = {}
    for bname, lo_c, hi_c in (("10_34c", 10, 34), ("35_64c", 35, 64), ("65_95c", 65, 95)):
        bm = (ask_te >= lo_c) & (ask_te <= hi_c)
        if int(bm.sum()) == 0:
            continue
        by_price_band[bname] = {
            "n": int(bm.sum()),
            "mid_brier": round(_brier(p_mid_te[bm], y_te[bm]), 5),
            "core_brier": round(_brier(p_core_te[bm], y_te[bm]), 5),
            "market_brier": round(_brier(p_mkt_te[bm], y_te[bm]), 5),
            "mid_ll": round(_logloss(p_mid_te[bm], y_te[bm]), 5),
            "market_ll": round(_logloss(p_mkt_te[bm], y_te[bm]), 5),
        }

    taker_portfolios = {
        "core_ev10": eval_weather_taker_portfolio(p_core_te, ask_te, y_te_i, d_te, c_te, ts_te, min_ev_cents=1.0),
        "core_ev20": eval_weather_taker_portfolio(p_core_te, ask_te, y_te_i, d_te, c_te, ts_te, min_ev_cents=2.0),
        "market_ev05": eval_weather_taker_portfolio(p_mkt_te, ask_te, y_te_i, d_te, c_te, ts_te, min_ev_cents=0.5),
        "market_ev10": eval_weather_taker_portfolio(p_mkt_te, ask_te, y_te_i, d_te, c_te, ts_te, min_ev_cents=1.0),
        "market_ev20": eval_weather_taker_portfolio(p_mkt_te, ask_te, y_te_i, d_te, c_te, ts_te, min_ev_cents=2.0),
        "market_ev10_slip1c": eval_weather_taker_portfolio(p_mkt_te, ask_te, y_te_i, d_te, c_te, ts_te, min_ev_cents=1.0, extra_slip_cents=1.0),
    }

    maker_portfolios = {
        "naive_mid_imp1_swept": eval_weather_maker_portfolio(p_mid_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=0.5, min_mid_edge_cents=0.0),
        "naive_mid_imp1_strict": eval_weather_maker_portfolio(p_mid_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=0.5, min_mid_edge_cents=0.0),
        "weather_imp1_edge05_swept": eval_weather_maker_portfolio(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=1.0, min_mid_edge_cents=0.5),
        "weather_imp1_edge05_strict": eval_weather_maker_portfolio(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=1.0, min_mid_edge_cents=0.5),
        "weather_imp1_edge15_swept": eval_weather_maker_portfolio(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="improve_1c", fill_rule="swept", min_ev_cents=2.0, min_mid_edge_cents=1.5),
        "weather_imp1_edge15_strict": eval_weather_maker_portfolio(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="improve_1c", fill_rule="strict", min_ev_cents=2.0, min_mid_edge_cents=1.5),
        "weather_bid_edge10_swept": eval_weather_maker_portfolio(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="join_bid", fill_rule="swept", min_ev_cents=1.5, min_mid_edge_cents=1.0),
        "weather_bid_edge10_strict": eval_weather_maker_portfolio(p_mkt_te, p_mid_te, bid_te, ask_te, fask_te, fbidv_te, y_te_i, d_te, c_te, ts_te, mode="join_bid", fill_rule="strict", min_ev_cents=1.5, min_mid_edge_cents=1.0),
    }

    # Feature gains for interpretability
    gains = mkt_model.feature_importance("gain")
    gtot = float(sum(gains)) or 1.0
    top_features = [
        {"feature": fn, "gain_pct": round(float(g) / gtot * 100.0, 2)}
        for fn, g in sorted(zip(MARKET_WEATHER_FEATURES, gains), key=lambda x: -x[1])[:10]
    ]

    meta = {
        "version": "weather_v1_strict_causal_mos",
        "openmeteo_day0_banned": True,
        "mos_publish_lag_s": 5400,
        "sd_scale": round(sd_scale, 4),
        "dates": {
            "total": len(dates),
            "train": [dates[0], dates[tr_end - 1], len(tr_dates)],
            "val": [dates[tr_end], dates[va_end - 1], len(va_dates)],
            "test": [dates[va_end], dates[-1], len(te_dates)],
        },
        "samples": {"train": int(tr_m.sum()), "val": int(va_m.sum()), "test": int(te_m.sum())},
        "temp_test_rmse": temp_test_report,
        "test_calibration": {
            "kalshi_mid_brier": round(_brier(p_mid_te, y_te), 5),
            "weather_core_brier": round(_brier(p_core_te, y_te), 5),
            "blend_50_50_brier": round(_brier(p_blend_te, y_te), 5),
            "weather_market_brier": round(_brier(p_mkt_te, y_te), 5),
            "market_minus_mid_ci95": [round(brier_ci[0], 5), round(brier_ci[1], 5)],
            "kalshi_mid_logloss": round(_logloss(p_mid_te, y_te), 5),
            "weather_core_logloss": round(_logloss(p_core_te, y_te), 5),
            "weather_market_logloss": round(_logloss(p_mkt_te, y_te), 5),
        },
        "test_by_checkpoint": by_checkpoint,
        "test_by_price_band": by_price_band,
        "test_taker_portfolios": taker_portfolios,
        "test_maker_portfolios": maker_portfolios,
        "top_market_features": top_features,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (out_dir / "weather_meta.json").write_text(json.dumps(meta, indent=2))
    print("\n=== WEATHER v1 TEMPERATURE TEST RMSE ===", json.dumps(temp_test_report, indent=2))
    print("=== WEATHER v1 MARKET CALIBRATION ===", json.dumps(meta["test_calibration"], indent=2))
    print("=== BY CHECKPOINT ===", json.dumps(by_checkpoint, indent=2))
    print("=== BY PRICE BAND ===", json.dumps(by_price_band, indent=2))
    print("=== TEST TAKER PORTFOLIOS ===", json.dumps(taker_portfolios, indent=2))
    print("=== TEST MAKER PORTFOLIOS ===", json.dumps(maker_portfolios, indent=2))
    print("=== TOP FEATURES ===", json.dumps(top_features, indent=2), flush=True)
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Train zero-leakage Kalshi Daily Weather ML & out-of-sample backtest")
    parser.add_argument("--db", type=Path, default=DEFAULT_WEATHER_DB)
    parser.add_argument("--out", type=Path, default=WEATHER_ARTIFACTS_DIR)
    args = parser.parse_args()
    train_weather_models(db_path=args.db, out_dir=args.out)


if __name__ == "__main__":
    main()
