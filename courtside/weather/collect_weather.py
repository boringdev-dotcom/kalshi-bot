"""Resumable collector for Kalshi Daily Weather (`KXHIGH*`), archived multi-model forecasts & ASOS obs.

Zero-leakage data stored in `data/ml/kalshi_weather.sqlite`:
  1. `weather_markets`: Settled Kalshi `KXHIGH*` markets across both live (`/markets`) and archive
     (`/historical/markets`) tiers + 60-minute two-sided bid/ask candlesticks across the full ~40h window.
  2. `openmeteo_runs`: Archived multi-model PREVIOUS RUNS (`previous-runs-api.open-meteo.com`) for 5
     independent weather models (`ncep_hrrr_conus`, `gfs_seamless`, `ecmwf_ifs025`, `icon_seamless`,
     `gem_seamless`) covering Day-0, Day-1, and Day-2 runs + cloud/wind/dewpoint/precip.
  3. `station_obs`: Actual hourly airport ASOS observations from IEM (`mesonet.agron.iastate.edu`) with
     exact UTC timestamps for strictly causal intraday temperature & heating-curve features.
  4. `cli_actuals`: Official NWS CLI daily maximum temperatures from IEM (`json/cli.py`), with fallback
     to the exact settled Kalshi winning bucket midpoint when CLI is unavailable.

Usage:
    uv run python -m courtside.weather.collect_weather --since 2025-07-01
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sqlite3
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

from .stations import STATION_BY_SERIES, WEATHER_STATIONS, WeatherStation, parse_weather_market

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
OPENMETEO_PREV = "https://previous-runs-api.open-meteo.com/v1/forecast"
IEM_ASOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
IEM_CLI_URL = "https://mesonet.agron.iastate.edu/json/cli.py"
IEM_MOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/mos.py"

DEFAULT_WEATHER_DB = Path("data/ml/kalshi_weather.sqlite")

# Split into two clean model groups so Open-Meteo URL stays compact & fast
OM_MODEL_GROUPS: tuple[tuple[str, ...], ...] = (
    ("gfs_seamless", "ecmwf_ifs025", "icon_seamless"),
    ("ncep_hrrr_conus", "gem_seamless"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS weather_markets (
    ticker TEXT PRIMARY KEY,
    event_ticker TEXT NOT NULL,
    series_ticker TEXT NOT NULL,
    target_date TEXT NOT NULL,
    tier TEXT NOT NULL,
    strike_type TEXT NOT NULL,
    floor_strike REAL,
    cap_strike REAL,
    lo_int INTEGER,
    hi_int INTEGER,
    result TEXT NOT NULL,
    open_ts INTEGER,
    close_ts INTEGER,
    volume REAL,
    candles_fetched INTEGER DEFAULT 0,
    candles_zlib BLOB
);
CREATE INDEX IF NOT EXISTS idx_wm_series_date ON weather_markets(series_ticker, target_date);
CREATE INDEX IF NOT EXISTS idx_wm_pending ON weather_markets(candles_fetched, tier);

CREATE TABLE IF NOT EXISTS openmeteo_runs (
    series_ticker TEXT NOT NULL,
    target_date TEXT NOT NULL,
    hourly_zlib BLOB NOT NULL,
    PRIMARY KEY (series_ticker, target_date)
);

CREATE TABLE IF NOT EXISTS station_obs (
    series_ticker TEXT NOT NULL,
    obs_date TEXT NOT NULL,
    obs_zlib BLOB NOT NULL,
    PRIMARY KEY (series_ticker, obs_date)
);

CREATE TABLE IF NOT EXISTS cli_actuals (
    series_ticker TEXT NOT NULL,
    target_date TEXT NOT NULL,
    high_f REAL NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (series_ticker, target_date)
);

CREATE TABLE IF NOT EXISTS mos_runs (
    series_ticker TEXT NOT NULL,
    target_date TEXT NOT NULL,
    mos_zlib BLOB NOT NULL,
    PRIMARY KEY (series_ticker, target_date)
);
"""


def _to_cents(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        return max(0, min(100, int(round(float(val) * 100.0))))
    except Exception:
        return None


def parse_weather_candles(raw_candles: list[dict[str, Any]]) -> list[list[Any]]:
    """Normalize both live (`close_dollars`/`volume_fp`) and historical (`close`/`volume`) candlesticks."""
    out: list[list[Any]] = []
    for c in raw_candles or []:
        ts = c.get("end_period_ts")
        if ts is None:
            continue
        yb_obj = c.get("yes_bid") or {}
        ya_obj = c.get("yes_ask") or {}
        yb = _to_cents(yb_obj.get("close_dollars") if "close_dollars" in yb_obj else yb_obj.get("close"))
        ya = _to_cents(ya_obj.get("close_dollars") if "close_dollars" in ya_obj else ya_obj.get("close"))
        if yb is None or ya is None:
            continue
        vol = float(c.get("volume_fp") if "volume_fp" in c else (c.get("volume") or 0.0))
        out.append([int(ts), int(yb), int(ya), round(vol, 2)])
    out.sort(key=lambda r: r[0])
    return out


async def _get_json_retry(
    client: httpx.AsyncClient,
    url: str,
    params: Optional[dict[str, Any]] = None,
    *,
    sem: Optional[asyncio.Semaphore] = None,
    retries: int = 6,
    base_delay: float = 0.6,
) -> Optional[dict[str, Any]]:
    for attempt in range(retries):
        try:
            if sem is not None:
                async with sem:
                    r = await client.get(url, params=params)
            else:
                r = await client.get(url, params=params)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                await asyncio.sleep(base_delay * (2.0 ** min(attempt, 4)))
                continue
            return None
        except Exception:
            await asyncio.sleep(base_delay * (2.0 ** min(attempt, 3)))
    return None


async def _discover_kalshi_weather_markets(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    stations: list[WeatherStation],
    since_ymd: str,
    include_historical: bool,
    sem: asyncio.Semaphore,
) -> int:
    """Paginate settled markets for every station across both live & historical Kalshi tiers."""
    existing = {r[0] for r in conn.execute("SELECT ticker FROM weather_markets").fetchall()}
    added = 0
    for st in stations:
        tiers = [("live", f"{KALSHI_BASE}/markets", {"series_ticker": st.series_ticker, "status": "settled", "limit": 200})]
        if include_historical:
            tiers.append(("historical", f"{KALSHI_BASE}/historical/markets", {"series_ticker": st.series_ticker, "limit": 200}))
        for tier, url, base_params in tiers:
            cursor = None
            pages = 0
            while pages < 60:
                params = dict(base_params)
                if cursor:
                    params["cursor"] = cursor
                await asyncio.sleep(0.08)
                d = await _get_json_retry(client, url, params, sem=sem)
                if not d:
                    break
                mkts = d.get("markets") or []
                if not mkts:
                    break
                rows_to_insert = []
                min_date_page = "9999-99-99"
                for m in mkts:
                    parsed = parse_weather_market(m, st.series_ticker, tier)
                    if not parsed:
                        continue
                    if parsed["target_date"] < min_date_page:
                        min_date_page = parsed["target_date"]
                    if parsed["target_date"] < since_ymd:
                        continue
                    if parsed["ticker"] in existing:
                        continue
                    existing.add(parsed["ticker"])
                    rows_to_insert.append((
                        parsed["ticker"], parsed["event_ticker"], parsed["series_ticker"],
                        parsed["target_date"], parsed["tier"], parsed["strike_type"],
                        parsed["floor_strike"], parsed["cap_strike"], parsed["lo_int"], parsed["hi_int"],
                        parsed["result"], parsed["open_ts"], parsed["close_ts"], parsed["volume"],
                    ))
                if rows_to_insert:
                    conn.executemany(
                        """INSERT OR IGNORE INTO weather_markets
                           (ticker, event_ticker, series_ticker, target_date, tier, strike_type,
                            floor_strike, cap_strike, lo_int, hi_int, result, open_ts, close_ts, volume)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        rows_to_insert,
                    )
                    conn.commit()
                    added += len(rows_to_insert)
                cursor = d.get("cursor")
                pages += 1
                if not cursor or min_date_page < since_ymd:
                    break
        cnt = conn.execute("SELECT COUNT(*) FROM weather_markets WHERE series_ticker=?", (st.series_ticker,)).fetchone()[0]
        print(f"  [kalshi] {st.series_ticker:12s} ({st.city:12s}): {cnt:,} settled markets in DB", flush=True)
    return added


async def _fetch_live_candle_batch(
    client: httpx.AsyncClient,
    batch: list[tuple[str, int, int]],
    sem: asyncio.Semaphore,
    period_interval: int = 60,
) -> dict[str, list[list[Any]]]:
    t0 = min(x[1] for x in batch) - 3600
    t1 = max(x[2] for x in batch) + 3600
    tickers = ",".join(x[0] for x in batch)
    d = await _get_json_retry(
        client,
        f"{KALSHI_BASE}/markets/candlesticks",
        {"market_tickers": tickers, "start_ts": t0, "end_ts": t1, "period_interval": period_interval},
        sem=sem,
    )
    out = {x[0]: [] for x in batch}
    if not d:
        return out
    for m in d.get("markets") or []:
        tk = m.get("market_ticker")
        if tk in out:
            out[tk] = parse_weather_candles(m.get("candlesticks") or [])
    return out


async def _fetch_hist_candle_single(
    client: httpx.AsyncClient,
    ticker: str,
    open_ts: int,
    close_ts: int,
    sem: asyncio.Semaphore,
    period_interval: int = 60,
) -> tuple[str, list[list[Any]]]:
    d = await _get_json_retry(
        client,
        f"{KALSHI_BASE}/historical/markets/{ticker}/candlesticks",
        {"start_ts": open_ts - 3600, "end_ts": close_ts + 3600, "period_interval": period_interval},
        sem=sem,
    )
    if not d:
        return ticker, []
    return ticker, parse_weather_candles(d.get("candlesticks") or [])


async def _collect_openmeteo_runs(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    stations: list[WeatherStation],
    since_ymd: str,
    end_ymd: str,
) -> int:
    """Fetch archived Day-0, Day-1, Day-2 hourly multi-model forecasts from Open-Meteo Previous Runs."""
    added = 0
    # Chunk by 90-day windows so Open-Meteo stays snappy & reliable
    d_start = date.fromisoformat(since_ymd)
    d_end = date.fromisoformat(end_ymd)
    windows: list[tuple[str, str]] = []
    cur = d_start
    while cur <= d_end:
        nxt = min(d_end, cur + timedelta(days=89))
        windows.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt + timedelta(days=1)

    for st in stations:
        existing_dates = {
            r[0] for r in conn.execute("SELECT target_date FROM openmeteo_runs WHERE series_ticker=?", (st.series_ticker,)).fetchall()
        }
        st_added = 0
        for w0, w1 in windows:
            # Skip window if all dates already fetched
            w_days = (date.fromisoformat(w1) - date.fromisoformat(w0)).days + 1
            if sum(1 for k in range(w_days) if (date.fromisoformat(w0) + timedelta(days=k)).isoformat() in existing_dates) >= w_days:
                continue

            merged_by_day: dict[str, dict[str, list[Any]]] = {}
            for grp_idx, models in enumerate(OM_MODEL_GROUPS):
                hourly_vars = [
                    "temperature_2m",
                    "temperature_2m_previous_day1",
                    "temperature_2m_previous_day2",
                ]
                if grp_idx == 0:
                    hourly_vars.extend([
                        "dew_point_2m",
                        "dew_point_2m_previous_day1",
                        "cloud_cover",
                        "cloud_cover_previous_day1",
                        "wind_speed_10m",
                        "wind_speed_10m_previous_day1",
                        "wind_direction_10m",
                        "wind_direction_10m_previous_day1",
                        "precipitation",
                        "precipitation_previous_day1",
                    ])
                params = {
                    "latitude": st.lat,
                    "longitude": st.lon,
                    "hourly": ",".join(hourly_vars),
                    "models": ",".join(models),
                    "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph",
                    "timezone": st.tz,
                    "start_date": w0,
                    "end_date": w1,
                }
                await asyncio.sleep(0.25)
                d = await _get_json_retry(client, OPENMETEO_PREV, params)
                if not d or "hourly" not in d:
                    continue
                h = d["hourly"]
                times = h.get("time") or []
                for idx, tstr in enumerate(times):
                    ymd = tstr[:10]
                    day_rec = merged_by_day.setdefault(ymd, {"hour": []})
                    if grp_idx == 0:
                        day_rec["hour"].append(int(tstr[11:13]))
                    for k, vals in h.items():
                        if k == "time":
                            continue
                        day_rec.setdefault(k, []).append(vals[idx])

            rows = []
            for ymd, rec in merged_by_day.items():
                if ymd in existing_dates or len(rec.get("hour", [])) < 20:
                    continue
                blob = zlib.compress(json.dumps(rec, separators=(",", ":")).encode("utf-8"), level=6)
                rows.append((st.series_ticker, ymd, blob))
                existing_dates.add(ymd)
            if rows:
                conn.executemany("INSERT OR REPLACE INTO openmeteo_runs (series_ticker, target_date, hourly_zlib) VALUES (?,?,?)", rows)
                conn.commit()
                st_added += len(rows)
                added += len(rows)
        print(f"  [openmeteo] {st.series_ticker:12s}: +{st_added} days saved (total {len(existing_dates)})", flush=True)
    return added


async def _collect_iem_obs_and_cli(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    stations: list[WeatherStation],
    since_ymd: str,
    end_ymd: str,
) -> tuple[int, int]:
    """Politely fetch bulk airport ASOS hourly observations and NWS CLI daily highs from IEM."""
    d0 = date.fromisoformat(since_ymd)
    d1 = date.fromisoformat(end_ymd) + timedelta(days=1)
    years = sorted({y for y in range(d0.year, d1.year + 1)})
    obs_added = 0
    cli_added = 0

    for st in stations:
        # 1. NWS CLI official daily max temperatures
        existing_cli = {
            r[0] for r in conn.execute("SELECT target_date FROM cli_actuals WHERE series_ticker=?", (st.series_ticker,)).fetchall()
        }
        for yr in years:
            await asyncio.sleep(1.0)
            d = await _get_json_retry(client, IEM_CLI_URL, {"station": st.cli_station, "year": yr}, retries=2, base_delay=1.5)
            if not d:
                continue
            rows = []
            for item in d.get("results") or []:
                valid = str(item.get("valid") or "")[:10]
                hi = item.get("high")
                if not valid or hi is None or valid in existing_cli:
                    continue
                try:
                    hi_f = float(hi)
                except Exception:
                    continue
                rows.append((st.series_ticker, valid, hi_f, "iem_cli"))
                existing_cli.add(valid)
            if rows:
                conn.executemany("INSERT OR REPLACE INTO cli_actuals (series_ticker, target_date, high_f, source) VALUES (?,?,?,?)", rows)
                conn.commit()
                cli_added += len(rows)

        # 2. Bulk ASOS station observations (1 single request per station!)
        existing_obs = {
            r[0] for r in conn.execute("SELECT obs_date FROM station_obs WHERE series_ticker=?", (st.series_ticker,)).fetchall()
        }
        expected_days = (date.fromisoformat(end_ymd) - d0).days + 1
        if len(existing_obs) >= expected_days - 5:
            print(f"  [iem] {st.series_ticker:12s}: CLI={len(existing_cli)}d, ASOS={len(existing_obs)}d (cached)", flush=True)
            continue

        await asyncio.sleep(2.0)
        params = {
            "station": st.asos_station,
            "data": "tmpf,dwpf,sknt,drct,skyc1",
            "year1": d0.year, "month1": d0.month, "day1": d0.day,
            "year2": d1.year, "month2": d1.month, "day2": d1.day,
            "tz": "Etc/UTC",
            "format": "onlycomma",
            "latlon": "no", "elev": "no",
            "missing": "M", "trace": "T", "direct": "no",
        }
        text = None
        for attempt in range(4):
            try:
                r = await client.get(IEM_ASOS_URL, params=params, timeout=60.0)
                if r.status_code == 200 and len(r.text) > 100:
                    text = r.text
                    break
                await asyncio.sleep(3.0 * (2 ** attempt))
            except Exception:
                await asyncio.sleep(3.0 * (2 ** attempt))
        if not text:
            print(f"  [iem] {st.series_ticker:12s}: ASOS fetch failed (will fallback if needed)", flush=True)
            continue

        by_utc_date: dict[str, list[list[Any]]] = {}
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            vstr = (row.get("valid") or "").strip()
            tmp_s = (row.get("tmpf") or "").strip()
            if not vstr or tmp_s in ("", "M"):
                continue
            try:
                dt = datetime.strptime(vstr, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                ts = int(dt.timestamp())
                tmpf = float(tmp_s)
            except Exception:
                continue
            dwp_s = (row.get("dwpf") or "").strip()
            sknt_s = (row.get("sknt") or "").strip()
            drct_s = (row.get("drct") or "").strip()
            sky_s = (row.get("skyc1") or "").strip()
            dwpf = float(dwp_s) if dwp_s not in ("", "M") else None
            sknt = float(sknt_s) if sknt_s not in ("", "M") else None
            drct = float(drct_s) if drct_s not in ("", "M") else None
            # Map METAR sky code to approximate cloud fraction 0..100
            sky_map = {"CLR": 0, "SKC": 0, "FEW": 20, "SCT": 45, "BKN": 75, "OVC": 100, "VV": 100}
            sky_v = sky_map.get(sky_s, None)
            by_utc_date.setdefault(vstr[:10], []).append([ts, round(tmpf, 2), dwpf, sknt, drct, sky_v])

        obs_rows = []
        for udate, items in by_utc_date.items():
            items.sort(key=lambda x: x[0])
            blob = zlib.compress(json.dumps(items, separators=(",", ":")).encode("utf-8"), level=6)
            obs_rows.append((st.series_ticker, udate, blob))
        if obs_rows:
            conn.executemany("INSERT OR REPLACE INTO station_obs (series_ticker, obs_date, obs_zlib) VALUES (?,?,?)", obs_rows)
            conn.commit()
            obs_added += len(obs_rows)
        print(f"  [iem] {st.series_ticker:12s}: CLI={len(existing_cli)}d, ASOS=+{len(obs_rows)} UTC days saved", flush=True)
    return obs_added, cli_added


def parse_iem_nbs_csv(csv_text: str, tz_name: str) -> dict[str, list[dict[str, Any]]]:
    """Parse IEM NOAA NBS MOS CSV into strictly `runtime`-timestamped per-target-date forecast runs."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    # Group by (target_date, runtime_ts)
    grouped: dict[tuple[str, int], dict[str, Any]] = {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        rt_s = (row.get("runtime") or "").strip()
        ft_s = (row.get("ftime") or "").strip()
        if not rt_s or not ft_s:
            continue
        try:
            rt_dt = datetime.strptime(rt_s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            ft_dt = datetime.strptime(ft_s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            rt_ts = int(rt_dt.timestamp())
        except Exception:
            continue
        # Only keep runs within 54 hours ahead of valid time
        lead_h = (ft_dt - rt_dt).total_seconds() / 3600.0
        if lead_h < 0 or lead_h > 60:
            continue

        # 1. NOAA NBM Daytime Maximum Temp (`txn`) is ALWAYS valid at `ftime == (target_date + 1) 00:00Z`!
        txn_s = (row.get("txn") or "").strip()
        xnd_s = (row.get("xnd") or "").strip()
        if ft_dt.hour == 0 and txn_s:
            target_d = (ft_dt.date() - timedelta(days=1)).isoformat()
            rec = grouped.setdefault((target_d, rt_ts), {"rt": rt_ts, "txn": None, "xnd": None, "hr": {}, "aft_sky": [], "aft_wsp": [], "aft_sol": []})
            try:
                rec["txn"] = round(float(txn_s), 2)
            except Exception:
                pass
            if xnd_s:
                try:
                    rec["xnd"] = round(float(xnd_s), 2)
                except Exception:
                    pass

        # 2. Local-time 3-hourly temp / sky / wind / solar curve on `local_date`
        ft_loc = ft_dt.astimezone(tz)
        loc_d = ft_loc.date().isoformat()
        loc_hr = ft_loc.hour
        rec_l = grouped.setdefault((loc_d, rt_ts), {"rt": rt_ts, "txn": None, "xnd": None, "hr": {}, "aft_sky": [], "aft_wsp": [], "aft_sol": []})
        tmp_s = (row.get("tmp") or "").strip()
        if tmp_s:
            try:
                rec_l["hr"][str(loc_hr)] = round(float(tmp_s), 2)
            except Exception:
                pass
        if 12 <= loc_hr <= 18:
            for col, dst in (("sky", "aft_sky"), ("wsp", "aft_wsp"), ("sol", "aft_sol")):
                v_s = (row.get(col) or "").strip()
                if v_s:
                    try:
                        rec_l[dst].append(float(v_s))
                    except Exception:
                        pass

    by_target: dict[str, list[dict[str, Any]]] = {}
    for (t_date, _), rec in grouped.items():
        hr_vals = list(rec["hr"].values())
        if rec["txn"] is None and not hr_vals:
            continue
        compact = {
            "rt": rec["rt"],
            "txn": rec["txn"],
            "xnd": rec["xnd"],
            "max_tmp": round(max(hr_vals), 2) if hr_vals else None,
            "aft_sky": round(sum(rec["aft_sky"]) / len(rec["aft_sky"]), 1) if rec["aft_sky"] else None,
            "aft_wsp": round(sum(rec["aft_wsp"]) / len(rec["aft_wsp"]), 1) if rec["aft_wsp"] else None,
            "aft_sol": round(sum(rec["aft_sol"]) / len(rec["aft_sol"]), 1) if rec["aft_sol"] else None,
            "hr": rec["hr"],
        }
        by_target.setdefault(t_date, []).append(compact)

    for runs in by_target.values():
        runs.sort(key=lambda r: r["rt"])
    return by_target


async def _collect_iem_nbs_mos(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    stations: list[WeatherStation],
    since_ymd: str,
    end_ymd: str,
) -> int:
    """Politely fetch strictly `runtime`-timestamped NOAA NBS MOS runs in 60-day chunks (resumable)."""
    d_start = date.fromisoformat(since_ymd)
    d_end = date.fromisoformat(end_ymd)
    windows: list[tuple[date, date]] = []
    cur = d_start
    while cur <= d_end:
        nxt = min(d_end, cur + timedelta(days=59))
        windows.append((cur, nxt))
        cur = nxt + timedelta(days=1)

    total_added = 0
    for st in stations:
        existing_dates = {
            r[0] for r in conn.execute("SELECT target_date FROM mos_runs WHERE series_ticker=?", (st.series_ticker,)).fetchall()
        }
        st_added = 0
        for w0, w1 in windows:
            w_days = (w1 - w0).days + 1
            if sum(1 for k in range(w_days) if (w0 + timedelta(days=k)).isoformat() in existing_dates) >= w_days - 1:
                continue
            sts = f"{(w0 - timedelta(days=2)).isoformat()}T00:00Z"
            ets = f"{w1.isoformat()}T23:59Z"
            text = None
            for attempt in range(5):
                await asyncio.sleep(2.4 if attempt == 0 else min(30.0, 4.0 * (2 ** attempt)))
                try:
                    r = await client.get(
                        IEM_MOS_URL,
                        params={"station": st.cli_station, "model": "NBS", "sts": sts, "ets": ets, "format": "csv"},
                        timeout=45.0,
                    )
                    if r.status_code == 200 and len(r.text) > 100 and "runtime," in r.text[:200]:
                        text = r.text
                        break
                except Exception:
                    pass
            if not text:
                print(f"  [mos] {st.series_ticker:12s} {w0}..{w1}: fetch failed after retries", flush=True)
                continue
            parsed = parse_iem_nbs_csv(text, st.tz)
            rows = []
            for t_date, runs in parsed.items():
                if t_date < since_ymd or t_date > end_ymd:
                    continue
                blob = zlib.compress(json.dumps(runs, separators=(",", ":")).encode("utf-8"), level=6)
                rows.append((st.series_ticker, t_date, blob))
                existing_dates.add(t_date)
            if rows:
                conn.executemany("INSERT OR REPLACE INTO mos_runs (series_ticker, target_date, mos_zlib) VALUES (?,?,?)", rows)
                conn.commit()
                st_added += len(rows)
                total_added += len(rows)
        print(f"  [mos] {st.series_ticker:12s}: +{st_added} NBS city-days saved (total {len(existing_dates)})", flush=True)
    return total_added


async def collect_weather_all(
    *,
    since: str = "2025-07-01",
    out_db: Path = DEFAULT_WEATHER_DB,
    series_filter: Optional[list[str]] = None,
    include_historical: bool = True,
    concurrency: int = 5,
    skip_iem: bool = False,
    mos_only: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    out_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(out_db))
    conn.executescript(SCHEMA_SQL)
    conn.commit()

    stations = [STATION_BY_SERIES[s] for s in series_filter] if series_filter else list(WEATHER_STATIONS)
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

    sem_k = asyncio.Semaphore(concurrency)
    headers = {"User-Agent": "courtside-weather-ml/1.0"}
    discovered = om_added = obs_added = cli_added = mos_added = 0
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
        if not mos_only:
            # 1. Discover Kalshi settled weather markets
            print(f"[weather] Step 1/5: Discovering Kalshi KXHIGH* markets since {since} across {len(stations)} cities...", flush=True)
            discovered = await _discover_kalshi_weather_markets(client, conn, stations, since, include_historical, sem_k)

            # 2. Fetch 60-minute candlesticks for all pending markets
            pending_live = conn.execute(
                "SELECT ticker, event_ticker, open_ts, close_ts FROM weather_markets WHERE candles_fetched=0 AND tier='live' AND open_ts IS NOT NULL AND close_ts IS NOT NULL ORDER BY event_ticker"
            ).fetchall()
            pending_hist = conn.execute(
                "SELECT ticker, open_ts, close_ts FROM weather_markets WHERE candles_fetched=0 AND tier='historical' AND open_ts IS NOT NULL AND close_ts IS NOT NULL ORDER BY target_date DESC"
            ).fetchall()
            print(f"[weather] Step 2/5: Fetching 60m candles -> live={len(pending_live):,}, hist={len(pending_hist):,}", flush=True)

            # Batch live markets up to 25 per request (60m candles over ~40h = ~40 candles/market -> 25*40 = 1,000 << 10,000 cap!)
            batches: list[list[tuple[str, int, int]]] = []
            by_ev: dict[str, list[tuple[str, int, int]]] = {}
            for tk, ev, ots, cts in pending_live:
                by_ev.setdefault(ev, []).append((tk, int(ots), int(cts)))
            cur_b: list[tuple[str, int, int]] = []
            cur_t0, cur_t1 = 10**12, 0
            for ev_items in by_ev.values():
                nt0 = min(cur_t0, *(x[1] for x in ev_items))
                nt1 = max(cur_t1, *(x[2] for x in ev_items))
                span_hrs = max(1, (nt1 - nt0) // 3600 + 2)
                if cur_b and (len(cur_b) + len(ev_items) > 24 or (len(cur_b) + len(ev_items)) * span_hrs > 6000):
                    batches.append(cur_b)
                    cur_b = list(ev_items)
                    cur_t0 = min(x[1] for x in ev_items)
                    cur_t1 = max(x[2] for x in ev_items)
                else:
                    cur_b.extend(ev_items)
                    cur_t0, cur_t1 = nt0, nt1
            if cur_b:
                batches.append(cur_b)

            fetched_live = 0
            for i in range(0, len(batches), 8):
                sub = batches[i : i + 8]
                results = await asyncio.gather(*(_fetch_live_candle_batch(client, b, sem_k) for b in sub))
                upd = []
                for d in results:
                    for tk, candles in d.items():
                        blob = zlib.compress(json.dumps(candles, separators=(",", ":")).encode("utf-8"), level=6)
                        upd.append((1, blob, tk))
                if upd:
                    conn.executemany("UPDATE weather_markets SET candles_fetched=?, candles_zlib=? WHERE ticker=?", upd)
                    conn.commit()
                    fetched_live += len(upd)
                if (i // 8) % 10 == 0 or i + 8 >= len(batches):
                    print(f"  [live candles] {fetched_live:,}/{len(pending_live):,} ({time.monotonic() - t0:.0f}s)", flush=True)

            fetched_hist = 0
            for i in range(0, len(pending_hist), 20):
                chunk = pending_hist[i : i + 20]
                results = await asyncio.gather(*(_fetch_hist_candle_single(client, tk, int(ots), int(cts), sem_k) for tk, ots, cts in chunk))
                upd = []
                for tk, candles in results:
                    blob = zlib.compress(json.dumps(candles, separators=(",", ":")).encode("utf-8"), level=6)
                    upd.append((1, blob, tk))
                if upd:
                    conn.executemany("UPDATE weather_markets SET candles_fetched=?, candles_zlib=? WHERE ticker=?", upd)
                    conn.commit()
                    fetched_hist += len(upd)
                if (i // 20) % 25 == 0 or i + 20 >= len(pending_hist):
                    print(f"  [hist candles] {fetched_hist:,}/{len(pending_hist):,} ({time.monotonic() - t0:.0f}s)", flush=True)

            # 3. Fetch archived multi-model Open-Meteo Previous Runs
            print(f"[weather] Step 3/5: Fetching archived Open-Meteo 5-model Previous Runs ({since}..{yesterday})...", flush=True)
            om_added = await _collect_openmeteo_runs(client, conn, stations, since, yesterday)

            # 4. Fetch IEM airport ASOS observations & official NWS CLI daily highs
            if not skip_iem:
                print(f"[weather] Step 4/5: Fetching IEM airport ASOS observations & NWS CLI daily highs...", flush=True)
                obs_added, cli_added = await _collect_iem_obs_and_cli(client, conn, stations, since, yesterday)

        # 5. Fetch strictly runtime-timestamped NOAA NBS MOS runs
        if not skip_iem:
            print(f"[weather] Step 5/5: Fetching strictly timestamped NOAA NBS MOS runs ({since}..{yesterday})...", flush=True)
            mos_added = await _collect_iem_nbs_mos(client, conn, stations, since, yesterday)

    summary = {
        "db": str(out_db),
        "markets_discovered": discovered,
        "total_markets": conn.execute("SELECT COUNT(*) FROM weather_markets").fetchone()[0],
        "markets_with_candles": conn.execute("SELECT COUNT(*) FROM weather_markets WHERE candles_fetched=1").fetchone()[0],
        "openmeteo_city_days": conn.execute("SELECT COUNT(*) FROM openmeteo_runs").fetchone()[0],
        "openmeteo_added": om_added,
        "asos_station_days": conn.execute("SELECT COUNT(*) FROM station_obs").fetchone()[0],
        "asos_added": obs_added,
        "cli_actuals": conn.execute("SELECT COUNT(*) FROM cli_actuals").fetchone()[0],
        "cli_added": cli_added,
        "mos_nbs_city_days": conn.execute("SELECT COUNT(*) FROM mos_runs").fetchone()[0],
        "mos_nbs_added": mos_added,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    conn.close()
    print("[weather] Done:", json.dumps(summary, indent=2), flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect historical Kalshi KXHIGH* markets, Open-Meteo previous runs, NOAA NBS MOS & ASOS obs")
    parser.add_argument("--since", default="2025-07-01", help="Earliest target date YYYY-MM-DD (default: 2025-07-01)")
    parser.add_argument("--out", type=Path, default=DEFAULT_WEATHER_DB)
    parser.add_argument("--series", nargs="*", default=None, help="Optional subset of series tickers")
    parser.add_argument("--live-only", action="store_true", help="Skip /historical/markets tier")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--skip-iem", action="store_true")
    parser.add_argument("--mos-only", action="store_true", help="Only fetch/update strictly timestamped NOAA NBS MOS runs")
    args = parser.parse_args()
    asyncio.run(
        collect_weather_all(
            since=args.since,
            out_db=args.out,
            series_filter=args.series,
            include_historical=not args.live_only,
            concurrency=args.concurrency,
            skip_iem=args.skip_iem,
            mos_only=args.mos_only,
        )
    )


if __name__ == "__main__":
    main()
