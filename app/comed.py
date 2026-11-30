"""
ComEd Hourly Pricing client, local history recorder, and charging cost calculator.

Talks to ComEd's public Hourly Pricing API (`https://hourlypricing.comed.com/api` —
no account or API key required) and persists 5-minute + hourly average prices in
`APP_DIR / "comed_prices.json"` so Route Garage can:

1. Track live and 24-hour ComEd electricity rates (`¢/kWh`, Central Time).
2. Price every home Rivian charging session hour-by-hour (using live hourly kWh
   buckets when recorded locally, or backfilling historical 5-minute ComEd data
   for older cloud sessions).
3. Optionally add a configurable per-kWh delivery/taxes rate (`comed_config.json`)
   so you can see both pure ComEd Hourly Pricing supply cost and all-in bill cost.

Timestamp note: ComEd's 5-minute feed uses interval-ending `millisUTC` timestamps
(e.g. `16:05`, `16:10`, ..., `17:00` belong to the `16:00–17:00` clock hour), and
its `datestart`/`dateend` query parameters are in `America/Chicago` local time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp

from .token_store import APP_DIR

logger = logging.getLogger(__name__)

COMED_API_URL = "https://hourlypricing.comed.com/api"
CHICAGO_TZ = ZoneInfo("America/Chicago")

COMED_PRICES_FILE = APP_DIR / "comed_prices.json"
COMED_CONFIG_FILE = APP_DIR / "comed_config.json"

CACHE_SECONDS = 240  # ComEd updates every 5 minutes
DAY_AHEAD_CACHE_SECONDS = 1800  # Day-ahead curve updates once daily (~4:30 PM CT)
POLL_INTERVAL_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 20

_DAY_AHEAD_RE = re.compile(
    r"Date\.UTC\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)\s*,\s*(-?\d+(?:\.\d+)?)"
)

MAX_FIVE_MIN_POINTS = 26_000  # ~90 days of 5-minute intervals
MAX_HOURLY_ENTRIES = 17_600  # ~2 years of hourly averages
MAX_BACKFILL_CALLS_PER_SYNC = 5
MAX_BACKFILL_AGE_DAYS = 180
MAX_RANGE_QUERY_DAYS = 14

DEFAULT_CONFIG = {
    "delivery_adder_cents_kwh": 0.0,
    "home_only": True,
    "alert_below_cents": None,
    "spike_alert_charging_cents": None,
}


def _parse_dt(val: str | datetime | None) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, str):
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _hour_epoch_for_interval_end(ts_sec: int) -> int:
    """Map an interval-ending epoch timestamp (e.g. 16:05..17:00) to its clock hour start."""
    return ((ts_sec - 1) // 3600) * 3600


def _hour_epoch_for_instant(dt: datetime) -> int:
    """Map an instant in time to the start of its UTC clock hour."""
    utc_dt = dt.astimezone(timezone.utc)
    return int(utc_dt.timestamp()) // 3600 * 3600


def _format_chicago(epoch_sec: int, include_minutes: bool = True) -> str:
    dt = datetime.fromtimestamp(epoch_sec, tz=timezone.utc).astimezone(CHICAGO_TZ)
    tz = dt.tzname() or "CT"
    if include_minutes:
        return f"{dt:%Y-%m-%d %H:%M} {tz}"
    return f"{dt:%Y-%m-%d %H:00} {tz}"


def load_comed_config(path: Path = COMED_CONFIG_FILE) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if not path.exists():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if isinstance(raw.get("delivery_adder_cents_kwh"), (int, float)):
                cfg["delivery_adder_cents_kwh"] = round(float(raw["delivery_adder_cents_kwh"]), 4)
            if isinstance(raw.get("home_only"), bool):
                cfg["home_only"] = raw["home_only"]
            if raw.get("alert_below_cents") is None or isinstance(
                raw.get("alert_below_cents"), (int, float)
            ):
                val = raw.get("alert_below_cents")
                cfg["alert_below_cents"] = round(float(val), 2) if val is not None else None
            if raw.get("spike_alert_charging_cents") is None or isinstance(
                raw.get("spike_alert_charging_cents"), (int, float)
            ):
                val = raw.get("spike_alert_charging_cents")
                cfg["spike_alert_charging_cents"] = (
                    round(float(val), 2) if val is not None else None
                )
    except Exception:
        logger.warning("Could not read %s", path, exc_info=True)
    return cfg


def save_comed_config(updates: dict, path: Path = COMED_CONFIG_FILE) -> dict:
    cfg = load_comed_config(path)
    if "delivery_adder_cents_kwh" in updates and updates["delivery_adder_cents_kwh"] is not None:
        cfg["delivery_adder_cents_kwh"] = round(float(updates["delivery_adder_cents_kwh"]), 4)
    if "home_only" in updates and isinstance(updates["home_only"], bool):
        cfg["home_only"] = updates["home_only"]
    if "alert_below_cents" in updates:
        v = updates["alert_below_cents"]
        cfg["alert_below_cents"] = round(float(v), 2) if v is not None else None
    if "spike_alert_charging_cents" in updates:
        v = updates["spike_alert_charging_cents"]
        cfg["spike_alert_charging_cents"] = round(float(v), 2) if v is not None else None

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return cfg


def parse_day_ahead_payload(raw_text: str) -> dict[int, float]:
    """
    Parse ComEd's `type=daynexttoday` JavaScript response:
      `[[Date.UTC(2026,10,30,0,0,0), 1.8], ...]`
    Note: JavaScript `Date.UTC` uses 0-indexed months (`10` = November), and ComEd's
    Highcharts feed encodes `America/Chicago` wall-clock hours (`0..23`) inside it.
    Returns `{utc_hour_epoch_sec: supply_cents_kwh}`.
    """
    if not raw_text or "Date.UTC" not in raw_text:
        return {}
    out: dict[int, float] = {}
    for m in _DAY_AHEAD_RE.finditer(raw_text):
        try:
            year = int(m.group(1))
            month = int(m.group(2)) + 1
            day = int(m.group(3))
            hour = int(m.group(4))
            minute = int(m.group(5))
            price = round(float(m.group(7)), 3)
            local_dt = datetime(year, month, day, hour, minute, tzinfo=CHICAGO_TZ)
            h_epoch = int(local_dt.astimezone(timezone.utc).timestamp()) // 3600 * 3600
            out[h_epoch] = price
        except ValueError:
            continue
    return out


def compute_optimal_window(upcoming: list[dict], window_hours: int = 4) -> dict | None:
    """Find the lowest-cost contiguous `window_hours` block in `upcoming` forecast hours."""
    if not upcoming:
        return None
    k = min(window_hours, len(upcoming))
    best: dict | None = None
    for i in range(len(upcoming) - k + 1):
        chunk = upcoming[i : i + k]
        # Verify contiguous 1-hour steps when possible
        avg_sup = sum(x["supply_cents_kwh"] for x in chunk) / k
        avg_all = sum(x["all_in_cents_kwh"] for x in chunk) / k
        if best is None or avg_sup < best["avg_supply_cents_kwh"]:
            end_dt = _parse_dt(chunk[-1]["hour_utc"])
            end_epoch = int((end_dt + timedelta(hours=1)).timestamp()) if end_dt else 0
            best = {
                "hours": k,
                "start_utc": chunk[0]["hour_utc"],
                "start_local": chunk[0]["hour_local"],
                "end_local": _format_chicago(end_epoch, include_minutes=False) if end_epoch else chunk[-1]["hour_local"],
                "avg_supply_cents_kwh": round(avg_sup, 2),
                "avg_all_in_cents_kwh": round(avg_all, 2),
            }
    return best


def parse_comed_rows(rows: list[dict]) -> list[tuple[int, float]]:
    """Parse ComEd JSON rows `[{'millisUTC': '...', 'price': '...'}]` into `(epoch_s, cents)`."""
    parsed: list[tuple[int, float]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ms = int(row["millisUTC"])
            price = float(row["price"])
        except (KeyError, TypeError, ValueError):
            continue
        parsed.append((ms // 1000, round(price, 3)))
    parsed.sort(key=lambda item: item[0])
    return parsed


def _split_window_into_hours(start_dt: datetime, end_dt: datetime) -> dict[int, float]:
    """Return `{hour_epoch: weight_fraction}` across `[start_dt, end_dt]`."""
    start_utc = start_dt.astimezone(timezone.utc)
    end_utc = end_dt.astimezone(timezone.utc)
    if end_utc <= start_utc:
        return {_hour_epoch_for_instant(start_utc): 1.0}

    total_s = (end_utc - start_utc).total_seconds()
    weights: dict[int, float] = {}
    cur_hour = _hour_epoch_for_instant(start_utc)
    end_ts = end_utc.timestamp()
    start_ts = start_utc.timestamp()

    while cur_hour < end_ts:
        next_hour = cur_hour + 3600
        overlap = min(end_ts, float(next_hour)) - max(start_ts, float(cur_hour))
        if overlap > 0:
            weights[cur_hour] = overlap / total_s
        cur_hour = next_hour

    return weights or {_hour_epoch_for_instant(start_utc): 1.0}


class ComedTracker:
    """Polls ComEd Hourly Pricing, persists 5-min & hourly history, and prices sessions."""

    def __init__(
        self,
        store_path: Path = COMED_PRICES_FILE,
        config_path: Path = COMED_CONFIG_FILE,
    ) -> None:
        self._store_path = store_path
        self._config_path = config_path
        self._lock = asyncio.Lock()

        self.status = "starting"
        self.last_error: str | None = None
        self.last_fetched_at: str | None = None
        self._last_fetch_mono = 0.0

        # {interval_end_epoch_sec: price_cents}
        self._points: dict[int, float] = {}
        # {hour_start_epoch_sec: avg_price_cents}
        self._hourly: dict[int, float] = {}
        # {hour_start_epoch_sec: day_ahead_price_cents}
        self._day_ahead: dict[int, float] = {}
        self._last_day_ahead_mono = 0.0
        self.current_hour_avg: dict | None = None
        # Hours already queried via historical backfill so missing ComEd intervals aren't re-hit
        self._backfilled_hours: set[int] = set()

        self._load()

    @property
    def config(self) -> dict:
        return load_comed_config(self._config_path)

    def update_config(self, updates: dict) -> dict:
        return save_comed_config(updates, self._config_path)

    def _load(self) -> None:
        if not self._store_path.exists():
            return
        try:
            raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("Could not read %s", self._store_path, exc_info=True)
            return
        if not isinstance(raw, dict):
            return

        for item in raw.get("points") or []:
            if isinstance(item, list) and len(item) == 2:
                try:
                    self._points[int(item[0])] = float(item[1])
                except (TypeError, ValueError):
                    continue
        for k, v in (raw.get("hourly") or {}).items():
            try:
                self._hourly[int(k)] = float(v)
            except (TypeError, ValueError):
                continue
        for k, v in (raw.get("day_ahead") or {}).items():
            try:
                self._day_ahead[int(k)] = float(v)
            except (TypeError, ValueError):
                continue
        if isinstance(raw.get("current_hour_avg"), dict):
            self.current_hour_avg = raw["current_hour_avg"]
        if isinstance(raw.get("last_fetched_at"), str):
            self.last_fetched_at = raw["last_fetched_at"]
        for h in raw.get("backfilled_hours") or []:
            if isinstance(h, int):
                self._backfilled_hours.add(h)
        self._recompute_hourly_from_points()

    def _recompute_hourly_from_points(self, touched_hours: set[int] | None = None) -> None:
        buckets: dict[int, list[float]] = {}
        for ts_sec, price in self._points.items():
            h = _hour_epoch_for_interval_end(ts_sec)
            if touched_hours is not None and h not in touched_hours:
                continue
            buckets.setdefault(h, []).append(price)
        for h, vals in buckets.items():
            if vals:
                self._hourly[h] = round(sum(vals) / len(vals), 3)

    def _save(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            sorted_pts = sorted(self._points.items(), key=lambda x: x[0])
            if len(sorted_pts) > MAX_FIVE_MIN_POINTS:
                sorted_pts = sorted_pts[-MAX_FIVE_MIN_POINTS:]
                self._points = dict(sorted_pts)

            sorted_hourly = sorted(self._hourly.items(), key=lambda x: x[0])
            if len(sorted_hourly) > MAX_HOURLY_ENTRIES:
                sorted_hourly = sorted_hourly[-MAX_HOURLY_ENTRIES:]
                self._hourly = dict(sorted_hourly)

            cutoff_da = int(time.time()) - 7 * 86400
            sorted_da = sorted(
                ((k, v) for k, v in self._day_ahead.items() if k >= cutoff_da),
                key=lambda x: x[0],
            )
            self._day_ahead = dict(sorted_da)

            payload = {
                "last_fetched_at": self.last_fetched_at,
                "current_hour_avg": self.current_hour_avg,
                "hourly": {str(k): v for k, v in sorted_hourly},
                "day_ahead": {str(k): v for k, v in sorted_da},
                "points": [[k, v] for k, v in sorted_pts],
                "backfilled_hours": sorted(self._backfilled_hours)[-MAX_HOURLY_ENTRIES:],
            }
            tmp = self._store_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self._store_path)
        except Exception:
            logger.warning("Could not save %s", self._store_path, exc_info=True)

    def ingest_points(
        self,
        five_min_rows: list[dict],
        current_hour_rows: list[dict] | None = None,
        fetched_at: datetime | None = None,
    ) -> None:
        """Ingest parsed ComEd API payloads into memory and persist."""
        now_utc = (fetched_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        touched: set[int] = set()
        for ts_sec, price in parse_comed_rows(five_min_rows):
            self._points[ts_sec] = price
            touched.add(_hour_epoch_for_interval_end(ts_sec))

        if touched:
            self._recompute_hourly_from_points(touched)

        if current_hour_rows:
            parsed_cur = parse_comed_rows(current_hour_rows)
            if parsed_cur:
                ts_sec, price = parsed_cur[-1]
                cur_hour = _hour_epoch_for_instant(now_utc)
                self.current_hour_avg = {
                    "epoch_s": ts_sec,
                    "hour_epoch_s": cur_hour,
                    "at": datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat(),
                    "at_local": _format_chicago(ts_sec),
                    "cents_kwh": round(price, 2),
                }

        self.last_fetched_at = now_utc.isoformat()
        self.status = "ok"
        self.last_error = None
        self._save()

    def ingest_day_ahead(self, raw_text: str) -> int:
        """Ingest one `daynexttoday` response text and return count of hours parsed."""
        parsed = parse_day_ahead_payload(raw_text)
        if parsed:
            self._day_ahead.update(parsed)
            self._save()
        return len(parsed)

    async def _fetch_text(self, session: aiohttp.ClientSession, params: dict) -> str:
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        async with session.get(COMED_API_URL, params=params, timeout=timeout) as resp:
            resp.raise_for_status()
            return await resp.text()

    async def _fetch_json(self, session: aiohttp.ClientSession, params: dict) -> list[dict]:
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        async with session.get(COMED_API_URL, params=params, timeout=timeout) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
            return data if isinstance(data, list) else []

    async def refresh(self, force: bool = False) -> dict:
        """Refresh the 24h 5-minute feed, current-hour average, and day-ahead forecast."""
        async with self._lock:
            age = time.monotonic() - self._last_fetch_mono
            if not force and self._last_fetch_mono > 0 and age < CACHE_SECONDS:
                return self.snapshot(cached=True, cache_age_s=round(age))

            need_da = (
                force
                or not self._day_ahead
                or (time.monotonic() - self._last_day_ahead_mono > DAY_AHEAD_CACHE_SECONDS)
            )

            try:
                async with aiohttp.ClientSession() as http:
                    five_min, cur_avg = await asyncio.gather(
                        self._fetch_json(http, {"type": "5minutefeed", "format": "json"}),
                        self._fetch_json(http, {"type": "currenthouraverage", "format": "json"}),
                    )
                    if need_da:
                        now_ct = datetime.now(CHICAGO_TZ)
                        tom_ct = now_ct + timedelta(days=1)
                        try:
                            da_today, da_tom = await asyncio.gather(
                                self._fetch_text(
                                    http, {"type": "daynexttoday", "date": now_ct.strftime("%Y%m%d")}
                                ),
                                self._fetch_text(
                                    http, {"type": "daynexttoday", "date": tom_ct.strftime("%Y%m%d")}
                                ),
                            )
                            self._day_ahead.update(parse_day_ahead_payload(da_today))
                            self._day_ahead.update(parse_day_ahead_payload(da_tom))
                            self._last_day_ahead_mono = time.monotonic()
                        except Exception as da_exc:
                            logger.debug("ComEd day-ahead fetch skipped (%s)", da_exc)
                self.ingest_points(five_min, cur_avg)
                self._last_fetch_mono = time.monotonic()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.status = "degraded" if self._points else "error"
                logger.warning("ComEd fetch failed (%s)", self.last_error)

            return self.snapshot(cached=False, cache_age_s=0)

    async def ensure_range(self, start_dt: datetime, end_dt: datetime) -> bool:
        """Backfill historical 5-minute prices for `[start_dt, end_dt]` if missing."""
        start_utc = start_dt.astimezone(timezone.utc)
        end_utc = end_dt.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        if end_utc < now_utc - timedelta(days=MAX_BACKFILL_AGE_DAYS):
            return False

        first_hour = _hour_epoch_for_instant(start_utc)
        last_hour = _hour_epoch_for_instant(min(end_utc, now_utc))
        needed_hours = [
            h
            for h in range(first_hour, last_hour + 3600, 3600)
            if h not in self._hourly and h not in self._backfilled_hours
        ]
        if not needed_hours:
            return False

        q_start = datetime.fromtimestamp(min(needed_hours), tz=timezone.utc)
        q_end = datetime.fromtimestamp(max(needed_hours) + 3600, tz=timezone.utc)
        if q_end - q_start > timedelta(days=MAX_RANGE_QUERY_DAYS):
            q_start = q_end - timedelta(days=MAX_RANGE_QUERY_DAYS)

        ds = q_start.astimezone(CHICAGO_TZ).strftime("%Y%m%d%H%M")
        de = q_end.astimezone(CHICAGO_TZ).strftime("%Y%m%d%H%M")

        async with self._lock:
            try:
                async with aiohttp.ClientSession() as http:
                    rows = await self._fetch_json(
                        http,
                        {
                            "type": "5minutefeed",
                            "datestart": ds,
                            "dateend": de,
                            "format": "json",
                        },
                    )
                for h in needed_hours:
                    if q_start.timestamp() <= h < q_end.timestamp():
                        self._backfilled_hours.add(h)
                if rows:
                    self.ingest_points(rows)
                else:
                    self._save()
                return True
            except Exception as exc:
                logger.warning("ComEd historical backfill failed (%s..%s): %s", ds, de, exc)
                return False

    async def backfill_for_sessions(self, sessions: list[dict]) -> None:
        """Ensure historical ComEd prices are loaded for home charging sessions."""
        calls = 0
        for s in sessions:
            if calls >= MAX_BACKFILL_CALLS_PER_SYNC:
                break
            if not self._is_eligible_session(s):
                continue
            start_dt = _parse_dt(s.get("charge_started_at")) or _parse_dt(s.get("start_at"))
            end_dt = _parse_dt(s.get("charge_ended_at")) or _parse_dt(s.get("end_at"))
            if not start_dt or not end_dt:
                continue
            did_fetch = await self.ensure_range(start_dt, end_dt)
            if did_fetch:
                calls += 1

    def _hour_supply_rate(self, hour_epoch: int, now_utc: datetime | None = None) -> float | None:
        if hour_epoch in self._hourly:
            return self._hourly[hour_epoch]
        now_s = int((now_utc or datetime.now(timezone.utc)).timestamp())
        cur_hour = (now_s // 3600) * 3600
        if hour_epoch == cur_hour:
            if self.current_hour_avg and isinstance(
                self.current_hour_avg.get("cents_kwh"), (int, float)
            ):
                return float(self.current_hour_avg["cents_kwh"])
            if self._points:
                latest_ts = max(self._points)
                if now_s - latest_ts <= 1800:
                    return self._points[latest_ts]
        return None

    def current_rate_cents(self) -> float | None:
        """Best current ComEd hourly supply rate (`¢/kWh`)."""
        now_utc = datetime.now(timezone.utc)
        cur_hour = _hour_epoch_for_instant(now_utc)
        if self.current_hour_avg:
            ch_epoch = self.current_hour_avg.get("hour_epoch_s")
            if ch_epoch == cur_hour and isinstance(
                self.current_hour_avg.get("cents_kwh"), (int, float)
            ):
                return round(float(self.current_hour_avg["cents_kwh"]), 2)
        if cur_hour in self._hourly:
            return round(self._hourly[cur_hour], 2)
        if self._points:
            latest_ts = max(self._points)
            if int(now_utc.timestamp()) - latest_ts <= 3600:
                return round(self._points[latest_ts], 2)
        return None

    def _is_eligible_session(self, session: dict) -> bool:
        cfg = self.config
        if cfg["home_only"]:
            if session.get("is_public") is True or session.get("is_roaming_network") is True:
                return False
            if session.get("is_home_charger") is False:
                return False
            ctype = str(session.get("charger_type") or "").upper()
            if "DC" in ctype:
                return False
            max_kw = session.get("max_power_kw")
            if isinstance(max_kw, (int, float)) and max_kw > 25.0:
                return False
        return True

    def price_session(self, session: dict, now_utc: datetime | None = None) -> dict | None:
        """
        Calculate ComEd hourly cost for a completed or active charging session.

        Uses `hourly_kwh` buckets recorded live when present (scaled to `energy_kwh`),
        otherwise weights `energy_kwh` across the charging window's clock hours.
        """
        if not self._is_eligible_session(session):
            return None

        energy_kwh = float(session.get("energy_kwh") or 0.0)
        if energy_kwh <= 0.0:
            return None

        now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cfg = self.config
        adder = float(cfg["delivery_adder_cents_kwh"] or 0.0)

        raw_buckets = session.get("hourly_kwh")
        hour_kwh: dict[int, float] = {}
        basis = "session_window"

        if isinstance(raw_buckets, dict) and raw_buckets:
            parsed_buckets: dict[int, float] = {}
            for k, v in raw_buckets.items():
                if not isinstance(v, (int, float)) or v <= 0:
                    continue
                try:
                    h_epoch = int(k) if str(k).isdigit() else _hour_epoch_for_instant(_parse_dt(k))  # type: ignore[arg-type]
                except Exception:
                    continue
                parsed_buckets[h_epoch] = parsed_buckets.get(h_epoch, 0.0) + float(v)
            bucket_sum = sum(parsed_buckets.values())
            if bucket_sum > 0:
                scale = energy_kwh / bucket_sum
                hour_kwh = {h: kwh * scale for h, kwh in sorted(parsed_buckets.items())}
                basis = "hourly_buckets"

        if not hour_kwh:
            w_start = (
                _parse_dt(session.get("charge_started_at"))
                or _parse_dt(session.get("start_at"))
                or _parse_dt(session.get("plugged_in_at"))
            )
            w_end = (
                _parse_dt(session.get("charge_ended_at"))
                or _parse_dt(session.get("end_at"))
                or _parse_dt(session.get("last_updated_at"))
                or now_dt
            )
            if not w_start:
                return None
            if w_end < w_start:
                w_end = w_start
            weights = _split_window_into_hours(w_start, w_end)
            hour_kwh = {h: energy_kwh * w for h, w in sorted(weights.items())}

        priced_kwh = 0.0
        supply_cents = 0.0
        rates_seen: list[float] = []
        hourly_breakdown: list[dict] = []

        for h_epoch, kwh in hour_kwh.items():
            rate = self._hour_supply_rate(h_epoch, now_dt)
            if rate is None:
                continue
            priced_kwh += kwh
            supply_cents += kwh * rate
            rates_seen.append(rate)
            hourly_breakdown.append(
                {
                    "hour_utc": datetime.fromtimestamp(h_epoch, tz=timezone.utc).isoformat(),
                    "hour_local": _format_chicago(h_epoch, include_minutes=False),
                    "kwh": round(kwh, 3),
                    "supply_cents_kwh": round(rate, 2),
                    "all_in_cents_kwh": round(rate + adder, 2),
                    "supply_cost_usd": round((kwh * rate) / 100.0, 3),
                    "total_cost_usd": round((kwh * (rate + adder)) / 100.0, 3),
                }
            )

        if priced_kwh <= 0:
            return None

        avg_supply_cents = supply_cents / priced_kwh
        coverage_pct = round(min(100.0, (priced_kwh / energy_kwh) * 100.0), 1)
        # Extrapolate any unpriced sliver at the session's weighted average supply rate
        est_supply_cents = avg_supply_cents * energy_kwh
        est_delivery_cents = adder * energy_kwh
        est_total_cents = est_supply_cents + est_delivery_cents

        return {
            "supply_cost_usd": round(est_supply_cents / 100.0, 2),
            "delivery_cost_usd": round(est_delivery_cents / 100.0, 2),
            "total_cost_usd": round(est_total_cents / 100.0, 2),
            "avg_supply_cents_kwh": round(avg_supply_cents, 2),
            "delivery_adder_cents_kwh": round(adder, 2),
            "avg_total_cents_kwh": round(avg_supply_cents + adder, 2),
            "min_supply_cents_kwh": round(min(rates_seen), 2),
            "max_supply_cents_kwh": round(max(rates_seen), 2),
            "coverage_pct": coverage_pct,
            "pricing_basis": basis,
            "hourly": hourly_breakdown,
        }

    def enrich_session(self, session: dict) -> dict:
        """Attach `comed` cost breakdown and fill `cost`/`currency` when unpaid."""
        comed_info = self.price_session(session)
        enriched = dict(session)
        enriched["comed"] = comed_info

        existing_cost = enriched.get("cost")
        has_paid_public_cost = isinstance(existing_cost, (int, float)) and (
            existing_cost > 0 or enriched.get("is_public") is True
        )
        if has_paid_public_cost:
            enriched["cost_source"] = "rivian"
        elif comed_info is not None:
            enriched["cost"] = comed_info["total_cost_usd"]
            enriched["currency"] = "USD"
            enriched["cost_source"] = "comed"
        else:
            enriched["cost_source"] = "rivian" if existing_cost is not None else None

        return enriched

    def snapshot(self, *, cached: bool = False, cache_age_s: int = 0) -> dict:
        """Return live ComEd pricing status, 24h stats, hourly table, and recent 5m feed."""
        now_utc = datetime.now(timezone.utc)
        now_s = int(now_utc.timestamp())
        cutoff_24h = now_s - 86400
        cfg = self.config
        adder = float(cfg["delivery_adder_cents_kwh"] or 0.0)

        pts_24h = [(ts, p) for ts, p in sorted(self._points.items()) if ts >= cutoff_24h]
        latest_5m = None
        if self._points:
            lts = max(self._points)
            lp = self._points[lts]
            latest_5m = {
                "at": datetime.fromtimestamp(lts, tz=timezone.utc).isoformat(),
                "at_local": _format_chicago(lts),
                "supply_cents_kwh": round(lp, 2),
                "all_in_cents_kwh": round(lp + adder, 2),
            }

        cur_supply = self.current_rate_cents()
        cur_all_in = round(cur_supply + adder, 2) if cur_supply is not None else None

        cur_hour_epoch = _hour_epoch_for_instant(now_utc)
        hourly_24h: list[dict] = []
        for h in range(cur_hour_epoch - 23 * 3600, cur_hour_epoch + 3600, 3600):
            rate = self._hour_supply_rate(h, now_utc)
            if rate is None:
                continue
            da_rate = self._day_ahead.get(h)
            hourly_24h.append(
                {
                    "hour_utc": datetime.fromtimestamp(h, tz=timezone.utc).isoformat(),
                    "hour_local": _format_chicago(h, include_minutes=False),
                    "supply_cents_kwh": round(rate, 2),
                    "all_in_cents_kwh": round(rate + adder, 2),
                    "day_ahead_supply_cents_kwh": (
                        round(da_rate, 2) if da_rate is not None else None
                    ),
                    "day_ahead_all_in_cents_kwh": (
                        round(da_rate + adder, 2) if da_rate is not None else None
                    ),
                    "is_current_hour": h == cur_hour_epoch,
                }
            )
        hourly_24h.reverse()

        # Upcoming Day-Ahead forecast hours (from current hour through end of tomorrow)
        now_ct_date = now_utc.astimezone(CHICAGO_TZ).date()
        upcoming_da: list[dict] = []
        for h, da_val in sorted(self._day_ahead.items()):
            if h < cur_hour_epoch or h > cur_hour_epoch + 38 * 3600:
                continue
            h_ct = datetime.fromtimestamp(h, tz=timezone.utc).astimezone(CHICAGO_TZ)
            upcoming_da.append(
                {
                    "hour_utc": datetime.fromtimestamp(h, tz=timezone.utc).isoformat(),
                    "hour_local": _format_chicago(h, include_minutes=False),
                    "supply_cents_kwh": round(da_val, 2),
                    "all_in_cents_kwh": round(da_val + adder, 2),
                    "is_current_hour": h == cur_hour_epoch,
                    "is_tomorrow": h_ct.date() > now_ct_date,
                }
            )

        day_ahead_summary = {
            "available": len(upcoming_da) > 0,
            "tomorrow_published": any(x["is_tomorrow"] for x in upcoming_da),
            "upcoming_count": len(upcoming_da),
            "cheapest_upcoming": (
                min(upcoming_da, key=lambda x: x["supply_cents_kwh"]) if upcoming_da else None
            ),
            "priciest_upcoming": (
                max(upcoming_da, key=lambda x: x["supply_cents_kwh"]) if upcoming_da else None
            ),
            "optimal_window_4h": compute_optimal_window(upcoming_da, window_hours=4),
            "upcoming": upcoming_da,
        }

        stats_24h = None
        if pts_24h:
            vals = [p for _, p in pts_24h]
            cheapest_hour = (
                min(hourly_24h, key=lambda x: x["supply_cents_kwh"]) if hourly_24h else None
            )
            priciest_hour = (
                max(hourly_24h, key=lambda x: x["supply_cents_kwh"]) if hourly_24h else None
            )
            stats_24h = {
                "avg_supply_cents_kwh": round(sum(vals) / len(vals), 2),
                "min_5min_cents_kwh": round(min(vals), 2),
                "max_5min_cents_kwh": round(max(vals), 2),
                "negative_intervals_24h": sum(1 for v in vals if v < 0),
                "intervals_count_24h": len(vals),
                "cheapest_hour": cheapest_hour,
                "priciest_hour": priciest_hour,
            }

        recent_5m = [
            {
                "at": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
                "at_local": _format_chicago(ts),
                "supply_cents_kwh": round(p, 2),
                "all_in_cents_kwh": round(p + adder, 2),
            }
            for ts, p in reversed(pts_24h[-36:])  # last 3 hours of 5-minute points
        ]

        return {
            "provider": "ComEd Hourly Pricing",
            "timezone": "America/Chicago",
            "status": self.status,
            "last_error": self.last_error,
            "fetched_at": self.last_fetched_at,
            "cached": cached,
            "cache_age_s": cache_age_s,
            "current": {
                "hour_avg_supply_cents_kwh": cur_supply,
                "delivery_adder_cents_kwh": round(adder, 2),
                "effective_cents_kwh": cur_all_in,
                "latest_5min": latest_5m,
            },
            "stats_24h": stats_24h,
            "day_ahead": day_ahead_summary,
            "config": cfg,
            "stored_points_count": len(self._points),
            "stored_hours_count": len(self._hourly),
            "hourly_24h": hourly_24h,
            "recent_5min": recent_5m,
        }

    async def run(
        self,
        on_price: Callable[[float | None, dict], None] | None = None,
    ) -> None:
        """Background loop polling ComEd every 5 minutes."""
        while True:
            snap = await self.refresh(force=True)
            if on_price is not None:
                try:
                    on_price(self.current_rate_cents(), snap)
                except Exception:
                    logger.warning("ComEd price callback failed", exc_info=True)
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
