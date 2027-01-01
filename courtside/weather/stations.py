"""Verified US Kalshi Daily High Temperature (`KXHIGH*`) stations & exact bucket math."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional


@dataclass(frozen=True)
class WeatherStation:
    series_ticker: str
    city: str
    cli_station: str    # 4-letter NWS CLI ICAO code (e.g. KNYC)
    asos_station: str   # 3-letter IEM ASOS station ID (e.g. NYC)
    lat: float
    lon: float
    tz: str             # IANA timezone
    city_idx: int


# Top 10 highest-liquidity US Kalshi daily high-temperature series (verified Jan 2027)
WEATHER_STATIONS: tuple[WeatherStation, ...] = (
    WeatherStation("KXHIGHNY", "New York", "KNYC", "NYC", 40.7789, -73.9692, "America/New_York", 0),
    WeatherStation("KXHIGHLAX", "Los Angeles", "KLAX", "LAX", 33.9382, -118.3888, "America/Los_Angeles", 1),
    WeatherStation("KXHIGHMIA", "Miami", "KMIA", "MIA", 25.7959, -80.2870, "America/New_York", 2),
    WeatherStation("KXHIGHCHI", "Chicago", "KMDW", "MDW", 41.7868, -87.7522, "America/Chicago", 3),
    WeatherStation("KXHIGHAUS", "Austin", "KAUS", "AUS", 30.1945, -97.6699, "America/Chicago", 4),
    WeatherStation("KXHIGHDEN", "Denver", "KDEN", "DEN", 39.8561, -104.6737, "America/Denver", 5),
    WeatherStation("KXHIGHPHIL", "Philadelphia", "KPHL", "PHL", 39.8721, -75.2411, "America/New_York", 6),
    WeatherStation("KXHIGHTATL", "Atlanta", "KATL", "ATL", 33.6407, -84.4277, "America/New_York", 7),
    WeatherStation("KXHIGHTHOU", "Houston", "KHOU", "HOU", 29.6454, -95.2789, "America/Chicago", 8),
    WeatherStation("KXHIGHTPHX", "Phoenix", "KPHX", "PHX", 33.4373, -112.0078, "America/Phoenix", 9),
)

STATION_BY_SERIES: dict[str, WeatherStation] = {s.series_ticker: s for s in WEATHER_STATIONS}

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_EVENT_DATE_RE = re.compile(r"^[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})$")


def parse_event_date(event_ticker: str) -> Optional[str]:
    """Parse target YYYY-MM-DD from Kalshi weather event ticker, e.g. `KXHIGHNY-26DEC31` -> `2026-12-31`."""
    m = _EVENT_DATE_RE.match((event_ticker or "").strip().upper())
    if not m:
        return None
    yy, mon, dd = int(m.group(1)), _MONTHS.get(m.group(2)), int(m.group(3))
    if not mon:
        return None
    return f"{2000 + yy:04d}-{mon:02d}-{dd:02d}"


def _iso_to_ts(iso: Optional[str]) -> Optional[int]:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def parse_weather_market(raw: dict[str, Any], series_ticker: str, tier: str) -> Optional[dict[str, Any]]:
    """Normalize a settled Kalshi KXHIGH* market into exact integer/continuous temperature bounds."""
    res = (raw.get("result") or "").lower().strip()
    if res not in ("yes", "no"):
        return None
    ticker = raw.get("ticker") or ""
    event_ticker = raw.get("event_ticker") or ""
    target_date = parse_event_date(event_ticker)
    if not target_date:
        return None

    stype = (raw.get("strike_type") or "").lower().strip()
    fl = raw.get("floor_strike")
    cp = raw.get("cap_strike")
    floor_v = float(fl) if fl is not None else None
    cap_v = float(cp) if cp is not None else None

    # Exact integer NWS CLI boundaries verified against Kalshi rules:
    # - less    (cap=42)          -> T <= 41   -> continuous (-inf, 41.5]
    # - between (floor=42,cap=43) -> 42<=T<=43 -> continuous [41.5, 43.5]
    # - greater (floor=49)        -> T >= 50   -> continuous [49.5, +inf)
    if stype == "less" and cap_v is not None:
        lo_int, hi_int = None, int(round(cap_v)) - 1
    elif stype == "between" and floor_v is not None and cap_v is not None:
        lo_int, hi_int = int(round(floor_v)), int(round(cap_v))
    elif stype == "greater" and floor_v is not None:
        lo_int, hi_int = int(round(floor_v)) + 1, None
    else:
        return None

    vol = float(raw.get("volume_fp") or raw.get("volume") or 0.0)
    return {
        "ticker": ticker,
        "event_ticker": event_ticker,
        "series_ticker": series_ticker,
        "target_date": target_date,
        "tier": tier,
        "strike_type": stype,
        "floor_strike": floor_v,
        "cap_strike": cap_v,
        "lo_int": lo_int,
        "hi_int": hi_int,
        "result": res,
        "open_ts": _iso_to_ts(raw.get("open_time")),
        "close_ts": _iso_to_ts(raw.get("close_time")),
        "volume": vol,
    }


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bucket_prob_yes(
    mu: float,
    sigma: float,
    lo_int: Optional[int],
    hi_int: Optional[int],
    *,
    obs_max_so_far: Optional[float] = None,
) -> float:
    """Exact continuity-corrected probability P(T in [lo_int, hi_int]) conditioned on T >= floor(obs_max_so_far)."""
    sd = max(float(sigma), 0.35)
    # Continuous bounds for integer daily maximum T
    lo_c = (lo_int - 0.5) if lo_int is not None else -1e9
    hi_c = (hi_int + 0.5) if hi_int is not None else 1e9

    # Condition on observed station max so far (conservative: integer CLI max >= floor(obs_max - 0.5) -> cont >= floor(obs_max) - 0.5)
    # Note: ASOS 5-min/hourly temps have ~0.5F rounding/sensor tolerance vs NWS CLI; use obs_floor = floor(obs_max - 0.5).
    if obs_max_so_far is not None:
        obs_floor_c = math.floor(obs_max_so_far - 0.5) - 0.5
        if hi_c <= obs_floor_c:
            return 0.0005
        p_surv = max(1.0 - _phi((obs_floor_c - mu) / sd), 1e-4)
        eff_lo = max(lo_c, obs_floor_c)
        cdf_hi = 1.0 if hi_int is None else _phi((hi_c - mu) / sd)
        cdf_lo = _phi((eff_lo - mu) / sd)
        p = max(0.0, cdf_hi - cdf_lo) / p_surv
        return min(max(p, 0.0005), 0.9995)

    cdf_hi = 1.0 if hi_int is None else _phi((hi_c - mu) / sd)
    cdf_lo = 0.0 if lo_int is None else _phi((lo_c - mu) / sd)
    return min(max(cdf_hi - cdf_lo, 0.0005), 0.9995)
