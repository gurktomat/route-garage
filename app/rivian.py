"""
Rivian client — the ONLY file that knows how to talk to Rivian.

Built on `rivian-python-client` (the library behind the Home Assistant Rivian
integration). It talks to Rivian's unofficial GraphQL gateway — the same one
the mobile app uses. Unofficial means Rivian can change it at any time.

Being a polite client is a hard rule here: state is cached for CACHE_SECONDS,
so hammering /car never hammers Rivian.

Two sources are combined:
- The older `vehicleState` query: battery, range, charging, odometer, location.
- Rivian's newer "Parallax" channel: on the R2 the older query returns null
  for locks, doors, windows, power state, gear and cabin temperature, so
  those come from here. Subscribing makes Rivian send the last known value of
  each topic straight away (without waking the car); we collect those and
  disconnect.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone

import aiohttp
from rivian import Rivian
from rivian.exceptions import (
    RivianApiException,
    RivianExpiredTokenError,
    RivianInvalidCredentials,
    RivianInvalidOTP,
    RivianTemporarilyLockedError,
    RivianUnauthenticated,
)
from rivian.parallax import CHARGING_RVMS, decode_parallax_subscription_message
from rivian.rivian import BASE_HEADERS, GRAPHQL_CHARGING

from .token_store import clear_session, load_session, save_session

logger = logging.getLogger(__name__)

CACHE_SECONDS = 60
CHARGING_CACHE_SECONDS = 300
WALLBOX_CACHE_SECONDS = 300

# Parallax topics we read, and how long to wait for their last known values.
CORE_PARALLAX_TOPICS = frozenset(
    {
        "body.locks.states",
        "body.closures.states",
        "vehicle.power.state",
        "dynamics.vehicle.gear",
        "dynamics.vehicle.drive_mode",
        "comfort.cabin.cabin_temperatures",
        "charging.session.status",
    }
)
EXTRA_PARALLAX_TOPICS = frozenset(
    {
        "dynamics.tires.state",
        "ota.deployment.state",
        "charging.schedule.time_window",
        "energy.high_voltage.battery_characteristics",
        "energy.low_voltage.battery_state",
    }
)
PARALLAX_TOPICS = CORE_PARALLAX_TOPICS | EXTRA_PARALLAX_TOPICS
PARALLAX_WAIT_SECONDS = 6
PARALLAX_EXTRA_SETTLE_SECONDS = 0.75

# The alert watcher's live feed listens to these.
WATCH_TOPICS = PARALLAX_TOPICS | set(CHARGING_RVMS) | {"security.alarm.state"}

COMPLETED_SESSIONS_QUERY = """
query getCompletedSessionSummaries {
  getCompletedSessionSummaries {
    transactionId
    vehicleId
    vehicleName
    startInstant
    endInstant
    totalEnergyKwh
    rangeAddedKm
    chargerType
    vendor
    city
    currencyCode
    paidTotal
    isHomeCharger
    isPublic
    isRoamingNetwork
    meta {
      dataSources
      transactionIdGroupingKey
    }
  }
}
"""
# A healthy feed gets data at least every ~60 s (the library re-subscribes
# when idle), so this long without any means the connection is dead.
WATCH_STALE_SECONDS = 300
WATCH_RETRY_SECONDS = 60

KM_TO_MI = 0.621371
M_TO_MI = 0.000621371
BAR_TO_PSI = 14.5037738

# What we ask Rivian for. Field names are Rivian's.
STATE_PROPERTIES = {
    "batteryLevel",
    "batteryLimit",
    "batteryCapacity",
    "distanceToEmpty",
    "chargerState",
    "timeToEndOfCharge",
    "powerState",
    "gearStatus",
    "vehicleMileage",
    "cabinClimateInteriorTemperature",
    "gnssLocation",
    "doorFrontLeftLocked",
    "doorFrontRightLocked",
    "doorRearLeftLocked",
    "doorRearRightLocked",
    "closureLiftgateLocked",
    "tirePressureStatusFrontLeft",
    "tirePressureStatusFrontRight",
    "tirePressureStatusRearLeft",
    "tirePressureStatusRearRight",
    "otaCurrentVersion",
    "otaAvailableVersion",
    "otaStatus",
    "otaDownloadProgress",
    "otaInstallProgress",
    "twelveVoltBatteryHealth",
}
TIRE_SUFFIXES = {
    "front_left": "FrontLeft",
    "front_right": "FrontRight",
    "rear_left": "RearLeft",
    "rear_right": "RearRight",
}
LOCK_FIELDS = {
    "front_left": "doorFrontLeftLocked",
    "front_right": "doorFrontRightLocked",
    "rear_left": "doorRearLeftLocked",
    "rear_right": "doorRearRightLocked",
    "liftgate": "closureLiftgateLocked",
    "frunk": "closureFrunkLocked",
}
WINDOW_FIELDS = {
    "front_left": "windowFrontLeftClosed",
    "front_right": "windowFrontRightClosed",
    "rear_left": "windowRearLeftClosed",
    "rear_right": "windowRearRightClosed",
}


class NotLoggedIn(Exception):
    """No saved session — run login.bat."""


class SessionExpired(Exception):
    """Rivian rejected the saved session — run login.bat again."""


def tokens_from(api: Rivian) -> dict:
    """
    Pull session tokens out of the library after login.
    The library has no public getter, so this reads its private attributes.
    That's why requirements.txt pins rivian-python-client to 2.x — if a major
    version renames these, this one function is what breaks.
    """
    return {
        "access_token": api._access_token,
        "refresh_token": api._refresh_token,
        "csrf_token": api._csrf_token,
        "app_session_token": api._app_session_token,
        "user_session_token": api._user_session_token,
    }


def _api_from(session: dict, http: aiohttp.ClientSession | None = None) -> Rivian:
    # The library only creates its HTTP session on the first normal request;
    # Parallax (a web socket) needs one passed in up front.
    return Rivian(
        session=http,
        access_token=session["access_token"],
        refresh_token=session["refresh_token"],
        csrf_token=session["csrf_token"],
        app_session_token=session["app_session_token"],
        user_session_token=session["user_session_token"],
    )


def _val(state: dict, name: str):
    node = state.get(name)
    return node.get("value") if isinstance(node, dict) else None


def _round(x, factor):
    return round(x * factor, 1) if isinstance(x, (int, float)) else None


def _minutes_to_hhmm(mins) -> str | None:
    if not isinstance(mins, (int, float)) or mins < 0:
        return None
    total = int(mins) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def parse_wallbox(raw: dict | None) -> dict | None:
    """Extract privacy-safe Home Wallbox telemetry (omits serials, Wi-Fi SSID, and coords)."""
    if not isinstance(raw, dict):
        return None
    pwr = raw.get("power")
    max_pwr = raw.get("maxPower")
    # Rivian reports wallbox power in watts on some firmware versions and kW on others
    def _norm_kw(val):
        if not isinstance(val, (int, float)):
            return None
        return round(val / 1000.0, 2) if val > 100 else round(float(val), 2)

    return {
        "name": raw.get("name") or "Rivian Wallbox",
        "model": raw.get("model"),
        "software_version": raw.get("softwareVersion"),
        "charging_status": (
            str(raw.get("chargingStatus")).lower() if raw.get("chargingStatus") else None
        ),
        "linked": raw.get("linked"),
        "power_kw": _norm_kw(pwr),
        "max_power_kw": _norm_kw(max_pwr),
        "current_amps": raw.get("currentAmps"),
        "max_amps": raw.get("maxAmps"),
        "voltage": raw.get("currentVoltage") or raw.get("maxVoltage"),
    }


def parse_state(
    state: dict,
    session: dict,
    parallax: dict | None = None,
    wallbox: dict | None = None,
) -> dict:
    parallax = parallax or {}

    def pick(name: str):
        # Older query first; fall back to Parallax (where the R2 reports it).
        value = _val(state, name)
        return value if value is not None else parallax.get(name)

    range_km = _val(state, "distanceToEmpty")
    odo_m = _val(state, "vehicleMileage")
    locks = {k: pick(f) for k, f in LOCK_FIELDS.items()}
    reported_locks = [v for v in locks.values() if v is not None]
    windows = {k: pick(f) for k, f in WINDOW_FIELDS.items()}
    reported_windows = [v for v in windows.values() if v is not None]
    loc = state.get("gnssLocation") or {}
    conn = parallax.get("connectionState")

    # Tire pressures & TPMS status (Parallax reports pressure in bar)
    tire_corners: dict[str, dict] = {}
    for key, suffix in TIRE_SUFFIXES.items():
        bar_val = parallax.get(f"tirePressure{suffix}")
        psi_val = _round(bar_val, BAR_TO_PSI) if isinstance(bar_val, (int, float)) else None
        raw_status = pick(f"tirePressureStatus{suffix}")
        norm_status = str(raw_status).lower() if raw_status is not None else None
        if norm_status == "valid":
            norm_status = "ok"
        tire_corners[key] = {
            "psi": psi_val,
            "bar": round(float(bar_val), 2) if isinstance(bar_val, (int, float)) else None,
            "status": norm_status,
        }
    any_tire_warning = any(
        c["status"] not in (None, "ok", "unknown") for c in tire_corners.values()
    )

    # Software / OTA update details
    ota_installed = pick("otaCurrentVersion")
    ota_avail = pick("otaAvailableVersion")
    if ota_avail in ("0.0.0", "", ota_installed):
        ota_avail = None
    ota_status_raw = pick("otaStatus")
    ota_status = str(ota_status_raw).lower() if ota_status_raw else None
    active_ota_phases = {
        "ready_to_download",
        "downloading",
        "preparing",
        "ready_to_install",
        "scheduled_to_install",
        "install_countdown",
        "awaiting_install",
        "installing",
    }
    ota_update_available = bool(ota_avail) or (ota_status in active_ota_phases)

    # Scheduled charging window from Parallax
    sched_enabled = parallax.get("chargingScheduleEnabled")
    sched_start_m = parallax.get("chargingScheduleStartTime")
    sched_end_m = parallax.get("chargingScheduleEndTime")
    charging_schedule = (
        {
            "enabled": bool(sched_enabled),
            "start_time": _minutes_to_hhmm(sched_start_m),
            "end_time": _minutes_to_hhmm(sched_end_m),
            "start_day": parallax.get("chargingScheduleStartDay"),
            "end_day": parallax.get("chargingScheduleEndDay"),
            "amps": parallax.get("chargingScheduleAmps"),
        }
        if sched_enabled is not None or sched_start_m is not None
        else None
    )

    usable_kwh = (
        parallax.get("batteryUsableCapacity")
        or parallax.get("batteryMaxCapacity")
        or _val(state, "batteryCapacity")
    )
    lv_health = pick("twelveVoltBatteryHealth")

    return {
        "vehicle": {
            "name": session.get("vehicle_name"),
            "model": session.get("vehicle_model"),
            "vin_last6": (session.get("vin") or "")[-6:] or None,
        },
        "battery": {
            "soc_pct": _val(state, "batteryLevel"),
            "limit_pct": _val(state, "batteryLimit"),
            "range_km": range_km,
            "range_mi": _round(range_km, KM_TO_MI),
            "usable_capacity_kwh": (
                round(float(usable_kwh), 1) if isinstance(usable_kwh, (int, float)) else None
            ),
            "pack_capacity_label": parallax.get("batteryPackCapacity"),
            "chemistry": parallax.get("batteryChemistry"),
            "lv_12v_health": str(lv_health).lower() if lv_health else None,
        },
        "charging": {
            "state": pick("chargerState"),
            "plugged_in": (conn == "connected") if conn is not None else None,
            "time_to_end_of_charge": pick("timeToEndOfCharge"),
            "schedule": charging_schedule,
        },
        "tires": {
            **tire_corners,
            "any_warning": any_tire_warning,
        },
        "software": {
            "installed_version": ota_installed,
            "available_version": ota_avail,
            "status": ota_status,
            "download_progress": pick("otaDownloadProgress"),
            "install_progress": pick("otaInstallProgress"),
            "update_available": ota_update_available,
        },
        "wallbox": wallbox,
        "power_state": pick("powerState"),
        "gear": pick("gearStatus"),
        "drive_mode": pick("driveMode"),
        "odometer_mi": _round(odo_m, M_TO_MI),
        "cabin_temp_c": pick("cabinClimateInteriorTemperature"),
        "locks": {
            **locks,
            # None = unknown (nothing reported), not "unlocked".
            "all_locked": (
                all(v == "locked" for v in reported_locks) if reported_locks else None
            ),
        },
        "windows": {
            **windows,
            "all_closed": (
                all(v == "closed" for v in reported_windows)
                if reported_windows
                else None
            ),
        },
        "location": {
            "lat": loc.get("latitude"),
            "lon": loc.get("longitude"),
            "timestamp": loc.get("timeStamp"),
        },
    }


def _utc_iso(value: str | None) -> str | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_charging_summary(row: dict) -> dict:
    """Normalize one `getCompletedSessionSummaries` entry into Route Garage's format."""
    e = row.get("totalEnergyKwh")
    energy_kwh = round(float(e), 2) if isinstance(e, (int, float)) else 0.0
    rk = row.get("rangeAddedKm")
    range_added_km = (
        round(float(rk), 1) if isinstance(rk, (int, float)) and rk > 0 else None
    )
    range_added_mi = _round(rk, KM_TO_MI) if range_added_km is not None else None
    meta = row.get("meta") or {}
    return {
        "transaction_id": row.get("transactionId"),
        "start_at": _utc_iso(row.get("startInstant")),
        "end_at": _utc_iso(row.get("endInstant")),
        "energy_kwh": energy_kwh,
        "range_added_km": range_added_km,
        "range_added_mi": range_added_mi,
        "cost": row.get("paidTotal"),
        "currency": row.get("currencyCode"),
        "vendor": row.get("vendor"),
        "charger_type": row.get("chargerType"),
        "city": row.get("city"),
        "is_home_charger": row.get("isHomeCharger"),
        "is_public": row.get("isPublic"),
        "is_roaming_network": row.get("isRoamingNetwork"),
        "data_sources": list(meta.get("dataSources") or []),
    }


class RivianClient:
    def __init__(self) -> None:
        self._cache: dict | None = None
        self._cache_at = 0.0
        self._lock = asyncio.Lock()
        self._charging_cache: dict | None = None
        self._charging_cache_at = 0.0
        self._charging_lock = asyncio.Lock()
        self._wallbox_cache: dict | None = None
        self._wallbox_cache_at = 0.0

    def invalidate_charging_cache(self) -> None:
        self._charging_cache_at = 0.0
        self._wallbox_cache_at = 0.0

    @property
    def session(self) -> dict | None:
        # Re-read each time so a fresh login.bat run is picked up
        # without restarting the server.
        try:
            return load_session()
        except Exception:
            return None

    @property
    def is_authenticated(self) -> bool:
        return self.session is not None

    async def get_raw_state(self) -> tuple[dict, dict]:
        session = self.session
        if session is None:
            raise NotLoggedIn
        try:
            async with _api_from(session) as api:
                resp = await api.get_vehicle_state(
                    session["vehicle_id"], properties=set(STATE_PROPERTIES)
                )
                body = await resp.json()
        except (RivianUnauthenticated, RivianExpiredTokenError) as e:
            raise SessionExpired from e
        return body["data"]["vehicleState"] or {}, session

    async def get_parallax_state(self, session: dict) -> dict:
        """
        Last known value of each Parallax field, e.g. {"powerState": "sleep"}.

        Best effort: if Rivian doesn't answer in time or the connection
        fails, the affected fields just stay null in /car.
        """
        values: dict = {}
        seen: set[str] = set()
        core_seen = asyncio.Event()
        all_seen = asyncio.Event()

        def on_message(message: dict) -> None:
            px = ((message.get("payload") or {}).get("data") or {}).get(
                "parallaxMessages"
            ) or {}
            try:
                decoded = decode_parallax_subscription_message(message)
            except Exception:
                logger.warning("Could not decode Parallax %s", px.get("rvm"))
                return
            if not decoded or px.get("rvm") not in PARALLAX_TOPICS:
                return
            seen.add(px["rvm"])
            values.update(
                {k: v for k, v in decoded.items() if k != "timestamp" and v is not None}
            )
            if seen >= CORE_PARALLAX_TOPICS:
                core_seen.set()
            if seen >= PARALLAX_TOPICS:
                all_seen.set()

        try:
            async with aiohttp.ClientSession() as http, _api_from(session, http) as api:
                unsubscribe = await api.subscribe_for_parallax_messages(
                    session["vehicle_id"], on_message, rvms=sorted(PARALLAX_TOPICS)
                )
                if unsubscribe is None:  # the library logs why
                    return values
                try:
                    await asyncio.wait_for(core_seen.wait(), PARALLAX_WAIT_SECONDS)
                    if not all_seen.is_set():
                        try:
                            await asyncio.wait_for(
                                all_seen.wait(), PARALLAX_EXTRA_SETTLE_SECONDS
                            )
                        except TimeoutError:
                            pass
                except TimeoutError:
                    missing = sorted(CORE_PARALLAX_TOPICS - seen)
                    logger.warning("No Parallax data yet for: %s", ", ".join(missing))
                finally:
                    await unsubscribe()
        except Exception:
            logger.warning("Parallax unavailable", exc_info=True)
        return values

    async def get_wallbox_state(self, session: dict) -> dict | None:
        """Fetch registered Rivian Home Wallbox info (cached 5 min, best-effort)."""
        age = time.monotonic() - self._wallbox_cache_at
        if self._wallbox_cache_at > 0 and age < WALLBOX_CACHE_SECONDS:
            return self._wallbox_cache
        try:
            async with _api_from(session) as api:
                resp = await api.get_registered_wallboxes()
                body = await resp.json()
            rows = (body.get("data") or {}).get("getRegisteredWallboxes") or []
            self._wallbox_cache = parse_wallbox(rows[0]) if rows else None
            self._wallbox_cache_at = time.monotonic()
        except Exception:
            logger.debug("Wallbox lookup unavailable", exc_info=True)
            self._wallbox_cache_at = time.monotonic()
        return self._wallbox_cache

    async def get_vehicle_state(self) -> dict:
        async with self._lock:
            age = time.monotonic() - self._cache_at
            if self._cache is not None and age < CACHE_SECONDS:
                return {**self._cache, "cached": True, "cache_age_s": round(age)}

            state, session = await self.get_raw_state()
            parallax, wallbox = await asyncio.gather(
                self.get_parallax_state(session),
                self.get_wallbox_state(session),
            )
            result = {
                "source": "rivian",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                **parse_state(state, session, parallax, wallbox),
            }
            self._cache, self._cache_at = result, time.monotonic()
            return {**result, "cached": False, "cache_age_s": 0}

    async def get_charging_sessions(self) -> dict:
        async with self._charging_lock:
            age = time.monotonic() - self._charging_cache_at
            if self._charging_cache is not None and age < CHARGING_CACHE_SECONDS:
                return {**self._charging_cache, "cached": True, "cache_age_s": round(age)}

            session = self.session
            if session is None:
                raise NotLoggedIn

            headers = BASE_HEADERS | {
                "Csrf-Token": session["csrf_token"],
                "A-Sess": session["app_session_token"],
                "U-Sess": session["user_session_token"],
            }
            payload = {
                "operationName": "getCompletedSessionSummaries",
                "variables": {},
                "query": COMPLETED_SESSIONS_QUERY,
            }
            try:
                async with _api_from(session) as api:
                    resp = await api._Rivian__graphql_query(
                        headers, GRAPHQL_CHARGING, payload
                    )
                    body = await resp.json()
            except (RivianUnauthenticated, RivianExpiredTokenError) as e:
                raise SessionExpired from e

            raw_rows = (body.get("data") or {}).get("getCompletedSessionSummaries") or []
            allowed_ids = {None, session.get("vehicle_id"), session.get("vin")}
            parsed_sessions = [
                parse_charging_summary(row)
                for row in raw_rows
                if row.get("vehicleId") in allowed_ids
            ]

            result = {
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "vehicle": {
                    "name": session.get("vehicle_name"),
                    "model": session.get("vehicle_model"),
                    "vin_last6": (session.get("vin") or "")[-6:] or None,
                },
                "sessions": parsed_sessions,
            }
            self._charging_cache, self._charging_cache_at = result, time.monotonic()
            return {**result, "cached": False, "cache_age_s": 0}


def _parallax_fields(message: dict) -> tuple[dict, datetime] | None:
    """Decode one subscription message into ({field: value}, when) or None."""
    px = ((message.get("payload") or {}).get("data") or {}).get("parallaxMessages")
    if not px or px.get("rvm") not in WATCH_TOPICS:
        return None
    try:
        decoded = decode_parallax_subscription_message(message)
    except Exception:
        logger.warning("Could not decode Parallax %s", px.get("rvm"))
        return None
    if not decoded:
        return None
    at = decoded.pop("timestamp", None) or datetime.now(timezone.utc)
    fields = {
        k: v for k, v in decoded.items() if v is not None and not k.startswith("_")
    }
    return fields, at


class AuthError(Exception):
    """User-facing error during interactive Rivian login."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class RivianAuthFlow:
    """
    Stateful in-memory helper for multi-step Rivian login from localhost UI.
    Never stores the user's password; saves only session tokens via `save_session`.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._api: Rivian | None = None
        self._email: str | None = None
        self._vehicles: list[dict] = []
        self._started_mono = 0.0

    async def _reset(self) -> None:
        if self._api is not None:
            with asyncio.Runner() if False else _null_cm():
                pass
            try:
                await self._api.__aexit__(None, None, None)
            except Exception:
                pass
        self._api = None
        self._email = None
        self._vehicles = []
        self._started_mono = 0.0

    async def _finalize_vehicles(self) -> dict:
        assert self._api is not None
        resp = await self._api.get_user_information()
        user = ((await resp.json()).get("data") or {}).get("currentUser") or {}
        vehicles = user.get("vehicles") or []
        if not vehicles:
            await self._reset()
            raise AuthError("Logged in, but no vehicles were found on this Rivian account.", 404)

        if len(vehicles) == 1:
            return await self._save_choice(vehicles[0])

        self._vehicles = vehicles
        choices = []
        for idx, v in enumerate(vehicles):
            info = v.get("vehicle") or {}
            choices.append(
                {
                    "index": idx,
                    "id": v.get("id"),
                    "name": v.get("name") or "Rivian",
                    "model_year": info.get("modelYear"),
                    "model": info.get("model"),
                    "vin_last6": (v.get("vin") or "")[-6:] or None,
                }
            )
        return {"status": "select_vehicle", "vehicles": choices}

    async def _save_choice(self, v: dict) -> dict:
        assert self._api is not None
        info = v.get("vehicle") or {}
        session_data = {
            **tokens_from(self._api),
            "vehicle_id": v["id"],
            "vin": v.get("vin"),
            "vehicle_name": v.get("name"),
            "vehicle_model": info.get("model"),
        }
        save_session(session_data)
        await self._reset()
        return {
            "status": "authenticated",
            "vehicle": {
                "name": session_data.get("vehicle_name") or "Rivian",
                "model": session_data.get("vehicle_model"),
                "vin_last6": (session_data.get("vin") or "")[-6:] or None,
            },
        }

    async def start_login(self, email: str, password: str) -> dict:
        async with self._lock:
            await self._reset()
            api = await Rivian().__aenter__()
            self._api = api
            self._email = email.strip()
            self._started_mono = time.monotonic()
            try:
                await api.create_csrf_token()
                await api.authenticate(self._email, password)
            except RivianInvalidCredentials as e:
                await self._reset()
                raise AuthError("Rivian rejected that email or password.", 401) from e
            except RivianTemporarilyLockedError as e:
                await self._reset()
                raise AuthError("Rivian temporarily locked login. Wait a few minutes, then retry.", 429) from e
            except RivianApiException as e:
                await self._reset()
                raise AuthError(f"Rivian API error: {e}", 502) from e
            finally:
                del password

            if api._otp_needed:
                return {"status": "otp_required"}

            return await self._finalize_vehicles()

    async def verify_otp(self, code: str) -> dict:
        async with self._lock:
            if self._api is None or not self._email or (time.monotonic() - self._started_mono > 600):
                await self._reset()
                raise AuthError("Login session timed out. Start sign-in again.", 400)
            try:
                await self._api.validate_otp(self._email, code.strip())
            except RivianInvalidOTP as e:
                raise AuthError("Verification code rejected. Check your authenticator app, SMS, or email.", 401) from e
            except RivianApiException as e:
                await self._reset()
                raise AuthError(f"Rivian API error: {e}", 502) from e

            return await self._finalize_vehicles()

    async def select_vehicle(self, index: int) -> dict:
        async with self._lock:
            if self._api is None or not self._vehicles:
                await self._reset()
                raise AuthError("No pending vehicle selection. Start sign-in again.", 400)
            if index < 0 or index >= len(self._vehicles):
                raise AuthError("Invalid vehicle choice.", 400)
            return await self._save_choice(self._vehicles[index])

    async def logout(self) -> dict:
        async with self._lock:
            await self._reset()
            clear_session()
            return {"status": "logged_out"}


class _null_cm:
    def __enter__(self):
        return None

    def __exit__(self, *args):
        return False


async def _wait_or_wake(seconds: float, wakeup: asyncio.Event | None) -> None:
    if wakeup is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(wakeup.wait(), timeout=seconds)
        wakeup.clear()
    except TimeoutError:
        pass


async def watch_vehicle(
    on_fields: Callable[[dict, datetime], None],
    on_status: Callable[[str], None],
    wakeup: asyncio.Event | None = None,
) -> None:
    """
    Keep one live Parallax subscription open forever, reconnecting as needed.

    on_fields(fields, at) gets each update, e.g. ({"powerState": "sleep"}, at).
    Right after (re)connecting Rivian resends the last known value of every
    topic, so callers must treat repeats as "no change".

    on_status(status) gets one of: "not_logged_in", "connected",
    "reconnecting", "session_expired".
    """
    expired_token: str | None = None
    while True:
        try:
            session = load_session()
        except Exception:
            session = None
        if session is None:
            on_status("not_logged_in")
            await _wait_or_wake(WATCH_RETRY_SECONDS, wakeup)
            continue
        if session.get("user_session_token") == expired_token:
            # Same expired session; wait for login to write a new one.
            await _wait_or_wake(WATCH_RETRY_SECONDS, wakeup)
            continue

        last_message = time.monotonic()

        def on_message(message: dict) -> None:
            nonlocal last_message
            last_message = time.monotonic()
            if parsed := _parallax_fields(message):
                on_fields(*parsed)

        try:
            async with aiohttp.ClientSession() as http, _api_from(session, http) as api:
                unsubscribe = await api.subscribe_for_parallax_messages(
                    session["vehicle_id"], on_message, rvms=sorted(WATCH_TOPICS)
                )
                if unsubscribe is not None:
                    on_status("connected")
                    while not api.ws_unauthenticated and (
                        time.monotonic() - last_message < WATCH_STALE_SECONDS
                    ):
                        await asyncio.sleep(15)
                    await unsubscribe()
                if api.ws_unauthenticated:
                    expired_token = session.get("user_session_token")
                    on_status("session_expired")
                    continue
                wait = max(api.ws_backoff_remaining, WATCH_RETRY_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Live feed failed", exc_info=True)
            wait = WATCH_RETRY_SECONDS
        on_status("reconnecting")
        await asyncio.sleep(wait)
