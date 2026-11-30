"""
Local charging session recorder and history merger.

Records live charging telemetry delivered by `watch_vehicle()` into
`%LOCALAPPDATA%\\route-garage\\charging_history.json` so sessions are never lost
to Rivian cloud delays or pre-unplug `0.0 kWh` resets, and captures metrics
Rivian's completed-session summary omits (start/end SOC %, active charging
minutes, peak kW, and pack/thermal/system/outlets kWh breakdown).

Knows nothing about Rivian's API — operates purely on plain field dicts.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .token_store import APP_DIR

CHICAGO_TZ = ZoneInfo("America/Chicago")

logger = logging.getLogger(__name__)

CHARGING_HISTORY_FILE = APP_DIR / "charging_history.json"
MAX_LOCAL_SESSIONS = 500
KM_TO_MI = 0.621371
CHECKPOINT_INTERVAL_S = 30.0

ACTIVE_CHARGING_STATES = frozenset({"charging_active", "smart_charging_active"})
PLUGGED_IN_CHARGER_STATES = frozenset(
    {
        "charging_connecting",
        "charging_active",
        "smart_charging_active",
        "charging_scheduled",
        "smart_charging_paused",
    }
)
BREAKDOWN_KEYS = (
    "energy_kwh",
    "range_added_km",
    "active_minutes",
    "pack_kwh",
    "thermal_kwh",
    "outlets_kwh",
    "system_kwh",
)


def _zero_bucket() -> dict[str, float]:
    return {k: 0.0 for k in BREAKDOWN_KEYS}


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


def _format_local(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    local_dt = dt.astimezone()
    tz = local_dt.tzname() or ""
    if " " in tz:
        short_tz = "".join(w[0] for w in tz.split() if w and w[0].isupper())
    else:
        short_tz = tz
    return f"{local_dt:%Y-%m-%d %H:%M} {short_tz}".strip()


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _round_opt(value: float | None, digits: int = 1) -> float | None:
    return round(value, digits) if isinstance(value, (int, float)) else None


def _sum_buckets(active: dict) -> dict[str, float]:
    banked = active.get("banked") or {}
    current = active.get("current") or {}
    return {
        k: float(banked.get(k, 0.0)) + float(current.get(k, 0.0))
        for k in BREAKDOWN_KEYS
    }


def _build_breakdown(totals: dict[str, float]) -> dict[str, float] | None:
    parts = {
        "pack_kwh": round(totals["pack_kwh"], 2),
        "thermal_kwh": round(totals["thermal_kwh"], 2),
        "outlets_kwh": round(totals["outlets_kwh"], 2),
        "system_kwh": round(totals["system_kwh"], 2),
    }
    return parts if any(v > 0 for v in parts.values()) else None


def _split_hours(start_dt: datetime, end_dt: datetime) -> dict[str, float]:
    """Return `{utc_hour_iso: fraction}` across `[start_dt, end_dt]`."""
    s_utc = start_dt.astimezone(timezone.utc)
    e_utc = end_dt.astimezone(timezone.utc)
    if e_utc <= s_utc:
        h = s_utc.replace(minute=0, second=0, microsecond=0).isoformat()
        return {h: 1.0}
    total_s = (e_utc - s_utc).total_seconds()
    cur = s_utc.replace(minute=0, second=0, microsecond=0)
    out: dict[str, float] = {}
    while cur < e_utc:
        nxt = cur + timedelta(hours=1)
        overlap = (min(e_utc, nxt) - max(s_utc, cur)).total_seconds()
        if overlap > 0:
            out[cur.isoformat()] = overlap / total_s
        cur = nxt
    return out


def _format_session_entry(
    *,
    start_dt: datetime | None,
    end_dt: datetime | None,
    plugged_minutes: int | None,
    active_charging_minutes: int | None,
    charge_started_at: str | None,
    charge_ended_at: str | None,
    energy_kwh: float,
    energy_estimated: bool,
    range_added_km: float | None,
    range_added_mi: float | None,
    start_soc_pct: float | None,
    end_soc_pct: float | None,
    target_soc_pct: int | None,
    max_power_kw: float | None,
    breakdown: dict[str, float] | None,
    hourly_kwh: dict[str, float] | None,
    cost: float | None,
    currency: str | None,
    vendor: str | None,
    charger_type: str | None,
    city: str | None,
    is_home_charger: bool | None,
    is_public: bool | None,
    fault: str | None,
    source: str,
    transaction_id: str | None,
) -> dict:
    return {
        "start_at": start_dt.isoformat() if start_dt else None,
        "end_at": end_dt.isoformat() if end_dt else None,
        "start_local": _format_local(start_dt),
        "end_local": _format_local(end_dt),
        "plugged_minutes": plugged_minutes,
        "active_charging_minutes": active_charging_minutes,
        "charge_started_at": charge_started_at,
        "charge_ended_at": charge_ended_at,
        "energy_kwh": energy_kwh,
        "energy_estimated": energy_estimated,
        "range_added_mi": range_added_mi,
        "range_added_km": range_added_km,
        "start_soc_pct": start_soc_pct,
        "end_soc_pct": end_soc_pct,
        "target_soc_pct": target_soc_pct,
        "max_power_kw": max_power_kw,
        "breakdown": breakdown,
        "hourly_kwh": hourly_kwh,
        "cost": cost,
        "currency": currency,
        "vendor": vendor,
        "charger_type": charger_type,
        "city": city,
        "is_home_charger": is_home_charger,
        "is_public": is_public,
        "fault": fault,
        "source": source,
        "transaction_id": transaction_id,
    }


def _format_local_record(loc: dict, source: str = "local") -> dict:
    start_dt = _parse_dt(loc.get("start_at"))
    end_dt = _parse_dt(loc.get("end_at"))
    rk = _num(loc.get("range_added_km"))
    range_km = round(rk, 1) if rk is not None and rk > 0 else None
    range_mi = round(range_km * KM_TO_MI, 1) if range_km is not None else None
    raw_hk = loc.get("hourly_kwh")
    hourly_kwh = (
        {str(k): round(float(v), 3) for k, v in raw_hk.items() if isinstance(v, (int, float)) and v > 0}
        if isinstance(raw_hk, dict) and raw_hk
        else None
    )
    return _format_session_entry(
        start_dt=start_dt,
        end_dt=end_dt,
        plugged_minutes=loc.get("plugged_minutes"),
        active_charging_minutes=loc.get("active_charging_minutes"),
        charge_started_at=loc.get("charge_started_at"),
        charge_ended_at=loc.get("charge_ended_at"),
        energy_kwh=round(float(loc.get("energy_kwh") or 0.0), 2),
        energy_estimated=bool(loc.get("energy_estimated")),
        range_added_km=range_km,
        range_added_mi=range_mi,
        start_soc_pct=_round_opt(_num(loc.get("start_soc_pct")), 1),
        end_soc_pct=_round_opt(_num(loc.get("end_soc_pct")), 1),
        target_soc_pct=loc.get("target_soc_pct"),
        max_power_kw=_round_opt(_num(loc.get("max_power_kw")), 2),
        breakdown=loc.get("breakdown"),
        hourly_kwh=hourly_kwh,
        cost=loc.get("cost"),
        currency=loc.get("currency"),
        vendor=loc.get("vendor"),
        charger_type=loc.get("charger_type"),
        city=loc.get("city"),
        is_home_charger=loc.get("is_home_charger"),
        is_public=loc.get("is_public"),
        fault=loc.get("fault"),
        source=source,
        transaction_id=loc.get("transaction_id"),
    )


def _format_rivian_record(riv: dict) -> dict:
    start_dt = _parse_dt(riv.get("start_at"))
    end_dt = _parse_dt(riv.get("end_at"))
    plugged_minutes = (
        max(0, round((end_dt - start_dt).total_seconds() / 60))
        if start_dt and end_dt
        else None
    )
    return _format_session_entry(
        start_dt=start_dt,
        end_dt=end_dt,
        plugged_minutes=plugged_minutes,
        active_charging_minutes=None,
        charge_started_at=None,
        charge_ended_at=None,
        energy_kwh=round(float(riv.get("energy_kwh") or 0.0), 2),
        energy_estimated=False,
        range_added_km=riv.get("range_added_km"),
        range_added_mi=riv.get("range_added_mi"),
        start_soc_pct=None,
        end_soc_pct=None,
        target_soc_pct=None,
        max_power_kw=None,
        breakdown=None,
        hourly_kwh=None,
        cost=riv.get("cost"),
        currency=riv.get("currency"),
        vendor=riv.get("vendor"),
        charger_type=riv.get("charger_type"),
        city=riv.get("city"),
        is_home_charger=riv.get("is_home_charger"),
        is_public=riv.get("is_public"),
        fault=None,
        source="rivian",
        transaction_id=riv.get("transaction_id"),
    )


def _sessions_match(r_start: datetime, r_end: datetime, l_start: datetime, l_end: datetime) -> bool:
    overlap = min(r_end, l_end) - max(r_start, l_start)
    if overlap >= timedelta(minutes=1):
        return True
    if abs((r_end - l_end).total_seconds()) <= 900:
        return True
    if abs((r_start - l_start).total_seconds()) <= 900:
        return True
    return False


def merge_sessions(rivian_sessions: list[dict], local_sessions: list[dict]) -> list[dict]:
    """Merge cloud `getCompletedSessionSummaries` with locally recorded sessions."""
    unmatched_local: list[tuple[int, dict, datetime, datetime]] = []
    out: list[dict] = []

    for idx, loc in enumerate(local_sessions):
        ls = _parse_dt(loc.get("start_at"))
        le = _parse_dt(loc.get("end_at"))
        if ls and le:
            unmatched_local.append((idx, loc, ls, le))
        else:
            out.append(_format_local_record(loc, source="local"))

    used_local: set[int] = set()
    for riv in rivian_sessions:
        rs = _parse_dt(riv.get("start_at"))
        re = _parse_dt(riv.get("end_at"))
        best: tuple[float, int, dict] | None = None
        if rs and re:
            for idx, loc, ls, le in unmatched_local:
                if idx in used_local:
                    continue
                if _sessions_match(rs, re, ls, le):
                    diff = abs((re - le).total_seconds())
                    if best is None or diff < best[0]:
                        best = (diff, idx, loc)

        if best is None:
            out.append(_format_rivian_record(riv))
            continue

        _, matched_idx, loc = best
        used_local.add(matched_idx)

        riv_fmt = _format_rivian_record(riv)
        loc_fmt = _format_local_record(loc, source="both")

        riv_energy = riv_fmt["energy_kwh"]
        loc_energy = loc_fmt["energy_kwh"]
        use_rivian_energy = riv_energy > 0
        energy_kwh = riv_energy if use_rivian_energy else loc_energy
        energy_estimated = False if use_rivian_energy else loc_fmt["energy_estimated"]

        range_added_km = (
            riv_fmt["range_added_km"]
            if riv_fmt["range_added_km"] is not None
            else loc_fmt["range_added_km"]
        )
        range_added_mi = (
            riv_fmt["range_added_mi"]
            if riv_fmt["range_added_mi"] is not None
            else loc_fmt["range_added_mi"]
        )

        out.append(
            {
                **loc_fmt,
                "start_at": riv_fmt["start_at"] or loc_fmt["start_at"],
                "end_at": riv_fmt["end_at"] or loc_fmt["end_at"],
                "start_local": riv_fmt["start_local"] or loc_fmt["start_local"],
                "end_local": riv_fmt["end_local"] or loc_fmt["end_local"],
                "plugged_minutes": (
                    riv_fmt["plugged_minutes"]
                    if riv_fmt["plugged_minutes"] is not None
                    else loc_fmt["plugged_minutes"]
                ),
                "energy_kwh": energy_kwh,
                "energy_estimated": energy_estimated,
                "range_added_km": range_added_km,
                "range_added_mi": range_added_mi,
                "cost": riv_fmt["cost"] if riv_fmt["cost"] is not None else loc_fmt["cost"],
                "currency": riv_fmt["currency"] or loc_fmt["currency"],
                "vendor": riv_fmt["vendor"] or loc_fmt["vendor"],
                "charger_type": riv_fmt["charger_type"] or loc_fmt["charger_type"],
                "city": riv_fmt["city"] or loc_fmt["city"],
                "is_home_charger": riv_fmt["is_home_charger"],
                "is_public": riv_fmt["is_public"],
                "source": "both",
                "transaction_id": riv_fmt["transaction_id"],
            }
        )

    for idx, loc, _, _ in unmatched_local:
        if idx not in used_local:
            out.append(_format_local_record(loc, source="local"))

    out.sort(key=lambda s: s.get("start_at") or "", reverse=True)
    return out


class ChargingTracker:
    """Track plug-in/charging sessions from live Parallax updates and persist locally."""

    def __init__(
        self,
        store_path: Path = CHARGING_HISTORY_FILE,
        on_session_finished: Callable[[], None] | None = None,
        price_estimator: Callable[[dict], dict | None] | None = None,
    ) -> None:
        self._store_path = store_path
        self._on_session_finished = on_session_finished
        self._price_estimator = price_estimator
        self.feed_status = "starting"
        self.connection_state: str | None = None
        self.charger_state: str | None = None
        self.latest_soc_pct: float | None = None
        self.latest_pack_kwh: float | None = None
        self.latest_limit_pct: int | None = None
        self.time_to_end_min: int | None = None
        self.live_power_kw: float | None = None

        self.active: dict | None = None
        self.sessions: list[dict] = []
        self._last_save_mono = 0.0
        self._load()

    def _load(self) -> None:
        if not self._store_path.exists():
            return
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("Could not read %s", self._store_path, exc_info=True)
            return
        if isinstance(data, dict):
            active = data.get("active")
            sessions = data.get("sessions")
            self.active = active if isinstance(active, dict) else None
            self.sessions = sessions if isinstance(sessions, list) else []

    def _save(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"active": self.active, "sessions": self.sessions[:MAX_LOCAL_SESSIONS]},
                indent=2,
            )
            tmp = self._store_path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self._store_path)
            self._last_save_mono = time.monotonic()
        except Exception:
            logger.warning("Could not save %s", self._store_path, exc_info=True)

    def on_status(self, status: str) -> None:
        self.feed_status = status

    def _open_session(self, at: datetime) -> None:
        self.active = {
            "plugged_in_at": at.isoformat(),
            "last_updated_at": at.isoformat(),
            "charge_started_at": (
                at.isoformat() if self.charger_state in ACTIVE_CHARGING_STATES else None
            ),
            "charge_ended_at": None,
            "start_soc_pct": self.latest_soc_pct,
            "end_soc_pct": self.latest_soc_pct,
            "peak_soc_pct": self.latest_soc_pct,
            "start_pack_kwh": self.latest_pack_kwh,
            "end_pack_kwh": self.latest_pack_kwh,
            "peak_pack_kwh": self.latest_pack_kwh,
            "target_soc_pct": self.latest_limit_pct,
            "max_power_kw": 0.0,
            "banked": _zero_bucket(),
            "current": _zero_bucket(),
            "hourly_kwh": {},
            "last_energy_at": (
                at.isoformat() if self.charger_state in ACTIVE_CHARGING_STATES else None
            ),
            "cost": None,
            "currency": None,
            "fault": None,
        }

    def _is_orphaned(self, at: datetime) -> bool:
        if not self.active:
            return False
        last_dt = _parse_dt(self.active.get("last_updated_at")) or _parse_dt(
            self.active.get("plugged_in_at")
        )
        if last_dt and at - last_dt > timedelta(hours=24):
            return True
        end_soc = _num(self.active.get("end_soc_pct"))
        if (
            self.latest_soc_pct is not None
            and end_soc is not None
            and self.latest_soc_pct < end_soc - 4.0
        ):
            return True
        return False

    def _finish_session(self, end_at: datetime) -> None:
        active = self.active
        if not active:
            return
        start_dt = _parse_dt(active.get("plugged_in_at")) or end_at
        last_dt = _parse_dt(active.get("last_updated_at")) or start_dt
        if end_at < start_dt:
            end_at = max(start_dt, last_dt)

        plugged_minutes = max(0, round((end_at - start_dt).total_seconds() / 60))
        totals = _sum_buckets(active)
        energy_kwh = round(totals["energy_kwh"], 2)
        energy_estimated = False

        start_pack = _num(active.get("start_pack_kwh"))
        peak_pack = _num(active.get("peak_pack_kwh"))
        if (
            energy_kwh < 0.1
            and start_pack is not None
            and peak_pack is not None
            and (peak_pack - start_pack) >= 0.5
        ):
            energy_kwh = round(peak_pack - start_pack, 2)
            energy_estimated = True

        start_soc = _round_opt(_num(active.get("start_soc_pct")), 1)
        end_soc_val = _num(active.get("end_soc_pct"))
        peak_soc_val = _num(active.get("peak_soc_pct"))
        if end_soc_val is not None and peak_soc_val is not None:
            end_soc = round(max(end_soc_val, peak_soc_val), 1)
        else:
            end_soc = _round_opt(end_soc_val if end_soc_val is not None else peak_soc_val, 1)

        soc_gain = (
            (end_soc - start_soc)
            if (start_soc is not None and end_soc is not None)
            else 0.0
        )
        fault = active.get("fault")

        keep = (
            energy_kwh >= 0.1
            or soc_gain >= 1.0
            or fault is not None
            or plugged_minutes >= 30
        )

        self.active = None
        if keep:
            rk = round(totals["range_added_km"], 1) if totals["range_added_km"] > 0 else None
            active_min = (
                round(totals["active_minutes"]) if totals["active_minutes"] > 0 else None
            )
            max_kw = _num(active.get("max_power_kw"))
            raw_hk = active.get("hourly_kwh")
            clean_hk = (
                {
                    str(k): round(float(v), 3)
                    for k, v in raw_hk.items()
                    if isinstance(v, (int, float)) and v > 0
                }
                if isinstance(raw_hk, dict) and raw_hk
                else None
            )
            record = {
                "start_at": start_dt.isoformat(),
                "end_at": end_at.isoformat(),
                "plugged_minutes": plugged_minutes,
                "active_charging_minutes": active_min,
                "charge_started_at": active.get("charge_started_at"),
                "charge_ended_at": active.get("charge_ended_at"),
                "energy_kwh": energy_kwh,
                "energy_estimated": energy_estimated,
                "range_added_km": rk,
                "start_soc_pct": start_soc,
                "end_soc_pct": end_soc,
                "target_soc_pct": active.get("target_soc_pct"),
                "max_power_kw": round(max_kw, 2) if max_kw and max_kw > 0 else None,
                "breakdown": _build_breakdown(totals),
                "hourly_kwh": clean_hk,
                "cost": active.get("cost"),
                "currency": active.get("currency"),
                "fault": fault,
            }
            self.sessions.insert(0, record)
            self.sessions = self.sessions[:MAX_LOCAL_SESSIONS]
            self._save()
            if self._on_session_finished is not None:
                self._on_session_finished()
        else:
            self._save()

    def on_fields(self, fields: dict, at: datetime) -> None:
        at = _parse_dt(at) or datetime.now(timezone.utc)
        dirty = False
        save_now = False

        if (v := _num(fields.get("batteryLevel"))) is not None:
            if v != self.latest_soc_pct:
                dirty = True
            self.latest_soc_pct = v
        if (v := _num(fields.get("batteryCapacity"))) is not None:
            self.latest_pack_kwh = v
        if isinstance(lim := fields.get("batteryLimit"), int):
            if lim != self.latest_limit_pct:
                save_now = True
            self.latest_limit_pct = lim
        if isinstance(tte := fields.get("timeToEndOfCharge"), int):
            self.time_to_end_min = tte
        if (p := _num(fields.get("power"))) is not None:
            self.live_power_kw = p

        prev_state = self.charger_state
        if isinstance(conn := fields.get("connectionState"), str):
            if conn != self.connection_state:
                save_now = True
            self.connection_state = conn
        if isinstance(cs := fields.get("chargerState"), str):
            if cs != self.charger_state:
                save_now = True
            self.charger_state = cs

        if self.charger_state is not None and self.charger_state not in ACTIVE_CHARGING_STATES:
            self.live_power_kw = 0.0

        if self.active is not None:
            if self.connection_state == "disconnected":
                self._finish_session(at)
                return
            if self.connection_state == "connected" and self._is_orphaned(at):
                orphan_end = _parse_dt(self.active.get("last_updated_at")) or at
                self._finish_session(orphan_end)

        if self.active is None and (
            self.connection_state == "connected"
            or (
                self.connection_state is None
                and self.charger_state in PLUGGED_IN_CHARGER_STATES
            )
        ):
            self._open_session(at)
            save_now = True

        if self.active is None:
            return

        active = self.active
        plugged_dt = _parse_dt(active["plugged_in_at"]) or at
        last_dt = _parse_dt(active.get("last_updated_at")) or plugged_dt
        if at > last_dt:
            active["last_updated_at"] = at.isoformat()

        if self.latest_soc_pct is not None:
            if active.get("start_soc_pct") is None:
                active["start_soc_pct"] = self.latest_soc_pct
                save_now = True
            active["end_soc_pct"] = self.latest_soc_pct
            peak_soc = _num(active.get("peak_soc_pct"))
            if peak_soc is None or self.latest_soc_pct > peak_soc:
                active["peak_soc_pct"] = self.latest_soc_pct

        if self.latest_pack_kwh is not None:
            if active.get("start_pack_kwh") is None:
                active["start_pack_kwh"] = self.latest_pack_kwh
            active["end_pack_kwh"] = self.latest_pack_kwh
            peak_pack = _num(active.get("peak_pack_kwh"))
            if peak_pack is None or self.latest_pack_kwh > peak_pack:
                active["peak_pack_kwh"] = self.latest_pack_kwh

        if self.latest_limit_pct is not None:
            active["target_soc_pct"] = self.latest_limit_pct

        if self.charger_state in ACTIVE_CHARGING_STATES:
            if active.get("charge_started_at") is None:
                active["charge_started_at"] = at.isoformat()
                save_now = True
            if prev_state not in ACTIVE_CHARGING_STATES or active.get("last_energy_at") is None:
                active["last_energy_at"] = at.isoformat()
            active["charge_ended_at"] = None
        elif prev_state in ACTIVE_CHARGING_STATES and self.charger_state is not None:
            active["charge_ended_at"] = at.isoformat()
            save_now = True

        is_fresh = at >= plugged_dt - timedelta(minutes=2)
        if is_fresh:
            for p_key in ("power", "chargeSessionPower"):
                if (pk := _num(fields.get(p_key))) is not None and pk > 0:
                    if pk > float(active.get("max_power_kw") or 0.0):
                        active["max_power_kw"] = pk
                        dirty = True
                    if pk >= 0.5 and active.get("charge_started_at") is None:
                        active["charge_started_at"] = at.isoformat()
                        save_now = True

            chime = fields.get("chargingFaultChime")
            if chime not in (None, "none"):
                active["fault"] = str(chime)
                save_now = True
            elif isinstance(self.charger_state, str) and "error" in self.charger_state:
                active["fault"] = self.charger_state
                save_now = True

            st = _parse_dt(fields.get("startTime"))
            if st is not None and st < plugged_dt and (plugged_dt - st) <= timedelta(hours=24):
                prev_end = _parse_dt(self.sessions[0].get("end_at")) if self.sessions else None
                if prev_end is None or st > prev_end:
                    active["plugged_in_at"] = st.isoformat()
                    plugged_dt = st
                    cs_at = _parse_dt(active.get("charge_started_at"))
                    if cs_at is None or st < cs_at:
                        active["charge_started_at"] = st.isoformat()
                    save_now = True

            if "totalChargedEnergy" in fields:
                new_vals = {
                    "energy_kwh": max(0.0, float(_num(fields.get("totalChargedEnergy")) or 0.0)),
                    "range_added_km": max(0.0, float(_num(fields.get("rangeAddedThisSession")) or 0.0)),
                    "active_minutes": max(0.0, float(_num(fields.get("activeChargingTime")) or 0.0)),
                    "pack_kwh": max(0.0, float(_num(fields.get("packEnergy")) or 0.0)),
                    "thermal_kwh": max(0.0, float(_num(fields.get("thermalEnergy")) or 0.0)),
                    "outlets_kwh": max(0.0, float(_num(fields.get("outletsEnergy")) or 0.0)),
                    "system_kwh": max(0.0, float(_num(fields.get("systemEnergy")) or 0.0)),
                }
                cur = active["current"]
                banked = active["banked"]
                prev_total_kwh = float(banked.get("energy_kwh", 0.0)) + float(
                    cur.get("energy_kwh", 0.0)
                )
                if new_vals["energy_kwh"] < float(cur.get("energy_kwh", 0.0)) - 0.1:
                    for k in BREAKDOWN_KEYS:
                        banked[k] = float(banked.get(k, 0.0)) + float(cur.get(k, 0.0))
                        cur[k] = new_vals[k]
                    save_now = True
                else:
                    for k in BREAKDOWN_KEYS:
                        if new_vals[k] > float(cur.get(k, 0.0)):
                            dirty = True
                        cur[k] = max(float(cur.get(k, 0.0)), new_vals[k])

                new_total_kwh = float(banked.get("energy_kwh", 0.0)) + float(
                    cur.get("energy_kwh", 0.0)
                )
                delta_kwh = new_total_kwh - prev_total_kwh
                if delta_kwh > 0.0001:
                    e_start = (
                        _parse_dt(active.get("last_energy_at"))
                        or _parse_dt(active.get("charge_started_at"))
                        or plugged_dt
                    )
                    if e_start > at:
                        e_start = at
                    hk = active.setdefault("hourly_kwh", {})
                    for h_iso, frac in _split_hours(e_start, at).items():
                        hk[h_iso] = round(float(hk.get(h_iso, 0.0)) + delta_kwh * frac, 4)
                    active["last_energy_at"] = at.isoformat()

                if fields.get("currentPrice") is not None:
                    active["cost"] = _num(fields.get("currentPrice"))
                    active["currency"] = fields.get("currentCurrency")

        if save_now or (dirty and (time.monotonic() - self._last_save_mono >= CHECKPOINT_INTERVAL_S)):
            self._save()

    def _estimate_active_comed(self, totals: dict[str, float]) -> dict | None:
        if self._price_estimator is None or not self.active:
            return None
        max_kw = _num(self.active.get("max_power_kw"))
        probe = {
            "plugged_in_at": self.active.get("plugged_in_at"),
            "last_updated_at": self.active.get("last_updated_at"),
            "charge_started_at": self.active.get("charge_started_at"),
            "charge_ended_at": self.active.get("charge_ended_at"),
            "energy_kwh": round(totals["energy_kwh"], 2),
            "max_power_kw": round(max_kw, 2) if max_kw and max_kw > 0 else None,
            "hourly_kwh": self.active.get("hourly_kwh") or None,
        }
        try:
            return self._price_estimator(probe)
        except Exception:
            return None

    def completion_note(self) -> str:
        """Short summary appended to 'Charging finished' alerts when energy was recorded."""
        if not self.active:
            return ""
        totals = _sum_buckets(self.active)
        kwh = round(totals["energy_kwh"], 1)
        if kwh < 0.1:
            return ""
        start_soc = _round_opt(_num(self.active.get("start_soc_pct")), 0)
        base = f"+{kwh:.1f} kWh (from {start_soc:.0f}%)" if start_soc is not None else f"+{kwh:.1f} kWh"
        comed = self._estimate_active_comed(totals)
        if comed is not None:
            return (
                f"{base}, ~${comed['total_cost_usd']:.2f} ComEd "
                f"({comed['avg_total_cents_kwh']:.1f}¢/kWh)"
            )
        return base

    def live_status(self) -> dict:
        active_out = None
        if self.active:
            totals = _sum_buckets(self.active)
            start_dt = _parse_dt(self.active.get("plugged_in_at"))
            last_dt = _parse_dt(self.active.get("last_updated_at")) or start_dt
            rk = round(totals["range_added_km"], 1) if totals["range_added_km"] > 0 else None
            raw_hk = self.active.get("hourly_kwh")
            clean_hk = (
                {
                    str(k): round(float(v), 3)
                    for k, v in raw_hk.items()
                    if isinstance(v, (int, float)) and v > 0
                }
                if isinstance(raw_hk, dict) and raw_hk
                else None
            )
            comed = self._estimate_active_comed(totals)
            active_out = {
                "plugged_in_at": start_dt.isoformat() if start_dt else None,
                "plugged_in_local": _format_local(start_dt),
                "last_updated_at": last_dt.isoformat() if last_dt else None,
                "charge_started_at": self.active.get("charge_started_at"),
                "energy_kwh": round(totals["energy_kwh"], 2),
                "range_added_km": rk,
                "range_added_mi": round(rk * KM_TO_MI, 1) if rk is not None else None,
                "active_charging_minutes": (
                    round(totals["active_minutes"]) if totals["active_minutes"] > 0 else None
                ),
                "start_soc_pct": _round_opt(_num(self.active.get("start_soc_pct")), 1),
                "current_soc_pct": _round_opt(_num(self.active.get("end_soc_pct")), 1),
                "target_soc_pct": self.active.get("target_soc_pct"),
                "max_power_kw": _round_opt(_num(self.active.get("max_power_kw")), 2),
                "breakdown": _build_breakdown(totals),
                "hourly_kwh": clean_hk,
                "comed": comed,
                "fault": self.active.get("fault"),
            }

        return {
            "feed": self.feed_status,
            "plugged_in": (
                self.connection_state == "connected"
                if self.connection_state is not None
                else None
            ),
            "charger_state": self.charger_state,
            "power_kw": self.live_power_kw,
            "time_to_end_min": self.time_to_end_min,
            "active_session": active_out,
        }


def build_monthly_ledger(
    sessions: list[dict],
    *,
    gas_price_per_gal: float = 3.65,
    ice_mpg: float = 24.0,
    default_mi_per_kwh: float = 3.2,
) -> dict:
    """
    Aggregate enriched sessions by Chicago billing month (`YYYY-MM`) and compute
    EV vs. equivalent gas SUV cost savings.
    """
    buckets: dict[str, dict] = {}
    total_kwh = 0.0
    total_miles = 0.0
    total_supply_usd = 0.0
    total_all_in_usd = 0.0

    for s in sessions:
        kwh = float(s.get("energy_kwh") or 0.0)
        if kwh <= 0.05:
            continue
        dt = _parse_dt(s.get("start_at")) or _parse_dt(s.get("end_at"))
        if dt is not None:
            ct = dt.astimezone(CHICAGO_TZ)
            month_key = ct.strftime("%Y-%m")
            label = ct.strftime("%b %Y")
        else:
            raw_loc = str(s.get("start_local") or "")
            month_key = raw_loc[:7] if len(raw_loc) >= 7 else "Unknown"
            label = month_key

        b = buckets.setdefault(
            month_key,
            {
                "month_key": month_key,
                "label": label,
                "session_count": 0,
                "energy_kwh": 0.0,
                "comed_kwh": 0.0,
                "supply_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "est_miles_added": 0.0,
            },
        )
        b["session_count"] += 1
        b["energy_kwh"] += kwh

        mi = s.get("range_added_mi")
        miles_est = float(mi) if isinstance(mi, (int, float)) and mi > 0 else kwh * default_mi_per_kwh
        b["est_miles_added"] += miles_est

        comed = s.get("comed")
        if isinstance(comed, dict):
            sup = float(comed.get("supply_cost_usd") or 0.0)
            tot = float(comed.get("total_cost_usd") or 0.0)
            b["comed_kwh"] += kwh
            b["supply_cost_usd"] += sup
            b["total_cost_usd"] += tot
            total_supply_usd += sup
            total_all_in_usd += tot
        elif isinstance(s.get("cost"), (int, float)):
            c = float(s["cost"])
            b["supply_cost_usd"] += c
            b["total_cost_usd"] += c
            total_supply_usd += c
            total_all_in_usd += c

        total_kwh += kwh
        total_miles += miles_est

    months_out: list[dict] = []
    for key in sorted(buckets.keys(), reverse=True):
        b = buckets[key]
        ek = b["energy_kwh"]
        ck = b["comed_kwh"]
        gas_usd = (b["est_miles_added"] / ice_mpg) * gas_price_per_gal
        months_out.append(
            {
                "month_key": b["month_key"],
                "label": b["label"],
                "session_count": b["session_count"],
                "energy_kwh": round(ek, 2),
                "supply_cost_usd": round(b["supply_cost_usd"], 2),
                "total_cost_usd": round(b["total_cost_usd"], 2),
                "avg_supply_cents_kwh": (
                    round((b["supply_cost_usd"] * 100.0) / ck, 2) if ck > 0 else None
                ),
                "avg_total_cents_kwh": (
                    round((b["total_cost_usd"] * 100.0) / ck, 2) if ck > 0 else None
                ),
                "est_miles_added": round(b["est_miles_added"]),
                "equiv_gas_usd": round(gas_usd, 2),
                "gas_savings_supply_usd": round(gas_usd - b["supply_cost_usd"], 2),
                "gas_savings_total_usd": round(gas_usd - b["total_cost_usd"], 2),
            }
        )

    lifetime_gas_usd = (total_miles / ice_mpg) * gas_price_per_gal
    return {
        "months": months_out,
        "ev_vs_gas": {
            "total_energy_kwh": round(total_kwh, 2),
            "est_miles_added": round(total_miles),
            "ev_supply_cost_usd": round(total_supply_usd, 2),
            "ev_total_cost_usd": round(total_all_in_usd, 2),
            "equiv_gas_usd": round(lifetime_gas_usd, 2),
            "gas_savings_supply_usd": round(lifetime_gas_usd - total_supply_usd, 2),
            "gas_savings_total_usd": round(lifetime_gas_usd - total_all_in_usd, 2),
            "gas_price_per_gal": gas_price_per_gal,
            "ice_mpg": ice_mpg,
        },
    }


def sessions_to_csv(sessions: list[dict]) -> str:
    """Serialize enriched charging sessions into a clean spreadsheet CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Start (Local)",
            "End (Local)",
            "Start (UTC)",
            "End (UTC)",
            "Charger",
            "Vendor",
            "Energy (kWh)",
            "Range Added (mi)",
            "Plugged (min)",
            "Active Charging (min)",
            "ComEd Supply ($)",
            "Delivery Adder ($)",
            "Total Cost ($)",
            "Avg Supply (c/kWh)",
            "Avg All-In (c/kWh)",
            "Pricing Source",
            "Data Source",
        ]
    )
    for s in sessions:
        comed = s.get("comed") or {}
        writer.writerow(
            [
                s.get("start_local") or "",
                s.get("end_local") or "",
                s.get("start_at") or "",
                s.get("end_at") or "",
                s.get("charger_type") or ("Public" if s.get("is_public") else "Home"),
                s.get("vendor") or "",
                s.get("energy_kwh") if s.get("energy_kwh") is not None else "",
                s.get("range_added_mi") if s.get("range_added_mi") is not None else "",
                s.get("plugged_minutes") if s.get("plugged_minutes") is not None else "",
                (
                    s.get("active_charging_minutes")
                    if s.get("active_charging_minutes") is not None
                    else ""
                ),
                comed.get("supply_cost_usd", ""),
                comed.get("delivery_cost_usd", ""),
                s.get("cost") if s.get("cost") is not None else "",
                comed.get("avg_supply_cents_kwh", ""),
                comed.get("avg_total_cents_kwh", ""),
                s.get("cost_source") or "",
                s.get("source") or "",
            ]
        )
    return buf.getvalue()
