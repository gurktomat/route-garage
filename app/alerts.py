"""
Alerts: watch the car's live feed; notify on this PC, by mobile push (ntfy.sh), and by email.

This file knows nothing about Rivian's API: `rivian.watch_vehicle()` hands it
plain fields like {"chargerState": "charging_complete"}. Delivery lives in
notify.py; thresholds and push settings persist in `alerts_config.json`.

Alerts fire once per event, then re-arm when the condition clears.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .notify import send_email, send_webhook_push, show_toast
from .rivian import watch_vehicle
from .token_store import APP_DIR, load_email_settings, load_session

logger = logging.getLogger(__name__)

LOGIN_CMD = "login.bat" if sys.platform == "win32" else "./login.sh"
EMAIL_CMD = "email_setup.bat" if sys.platform == "win32" else "./email_setup.sh"
ALERTS_CONFIG_FILE = APP_DIR / "alerts_config.json"

# --- Default settings (persisted & editable via UI or API) --------------------
LOW_BATTERY_PCT = 20
LEFT_UNLOCKED_MINUTES = 10
LEFT_OPEN_MINUTES = 10
CHECK_EVERY_SECONDS = 30

DEFAULT_ALERTS_CONFIG = {
    "low_battery_pct": LOW_BATTERY_PCT,
    "left_unlocked_minutes": LEFT_UNLOCKED_MINUTES,
    "left_open_minutes": LEFT_OPEN_MINUTES,
    "plug_reminder_enabled": False,
    "plug_reminder_hour": 21,  # 9:00 PM local time
    "plug_reminder_below_soc_pct": 50,
    "ntfy_topic": "",
}
# ------------------------------------------------------------------------------

LOCKS = {
    "doorFrontLeftLocked": "front left door",
    "doorFrontRightLocked": "front right door",
    "doorRearLeftLocked": "rear left door",
    "doorRearRightLocked": "rear right door",
    "closureLiftgateLocked": "liftgate",
    "closureFrunkLocked": "frunk",
}
OPENINGS = {
    "doorFrontLeftClosed": "front left door",
    "doorFrontRightClosed": "front right door",
    "doorRearLeftClosed": "rear left door",
    "doorRearRightClosed": "rear right door",
    "closureLiftgateClosed": "liftgate",
    "closureFrunkClosed": "frunk",
    "windowFrontLeftClosed": "front left window",
    "windowFrontRightClosed": "front right window",
    "windowRearLeftClosed": "rear left window",
    "windowRearRightClosed": "rear right window",
}
UNLOCKED = {"unlocked", "partially_unlocked"}
OPEN = {"open", "ajar"}
IN_USE = {"ready", "go"}  # someone is in or driving the car: don't nag


def _clamp_int(val, lo: int, hi: int, fallback: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return fallback


def load_alerts_config(path: Path = ALERTS_CONFIG_FILE) -> dict:
    cfg = dict(DEFAULT_ALERTS_CONFIG)
    if not path.exists():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if "low_battery_pct" in raw:
                cfg["low_battery_pct"] = _clamp_int(raw["low_battery_pct"], 5, 85, LOW_BATTERY_PCT)
            if "left_unlocked_minutes" in raw:
                cfg["left_unlocked_minutes"] = _clamp_int(
                    raw["left_unlocked_minutes"], 1, 180, LEFT_UNLOCKED_MINUTES
                )
            if "left_open_minutes" in raw:
                cfg["left_open_minutes"] = _clamp_int(
                    raw["left_open_minutes"], 1, 180, LEFT_OPEN_MINUTES
                )
            if isinstance(raw.get("plug_reminder_enabled"), bool):
                cfg["plug_reminder_enabled"] = raw["plug_reminder_enabled"]
            if "plug_reminder_hour" in raw:
                cfg["plug_reminder_hour"] = _clamp_int(raw["plug_reminder_hour"], 0, 23, 21)
            if "plug_reminder_below_soc_pct" in raw:
                cfg["plug_reminder_below_soc_pct"] = _clamp_int(
                    raw["plug_reminder_below_soc_pct"], 10, 95, 50
                )
            if isinstance(raw.get("ntfy_topic"), str):
                cfg["ntfy_topic"] = raw["ntfy_topic"].strip()
    except Exception:
        logger.warning("Could not read %s", path, exc_info=True)
    return cfg


def save_alerts_config(updates: dict, path: Path = ALERTS_CONFIG_FILE) -> dict:
    cfg = load_alerts_config(path)
    if "low_battery_pct" in updates and updates["low_battery_pct"] is not None:
        cfg["low_battery_pct"] = _clamp_int(updates["low_battery_pct"], 5, 85, cfg["low_battery_pct"])
    if "left_unlocked_minutes" in updates and updates["left_unlocked_minutes"] is not None:
        cfg["left_unlocked_minutes"] = _clamp_int(
            updates["left_unlocked_minutes"], 1, 180, cfg["left_unlocked_minutes"]
        )
    if "left_open_minutes" in updates and updates["left_open_minutes"] is not None:
        cfg["left_open_minutes"] = _clamp_int(
            updates["left_open_minutes"], 1, 180, cfg["left_open_minutes"]
        )
    if "plug_reminder_enabled" in updates and isinstance(updates["plug_reminder_enabled"], bool):
        cfg["plug_reminder_enabled"] = updates["plug_reminder_enabled"]
    if "plug_reminder_hour" in updates and updates["plug_reminder_hour"] is not None:
        cfg["plug_reminder_hour"] = _clamp_int(
            updates["plug_reminder_hour"], 0, 23, cfg["plug_reminder_hour"]
        )
    if "plug_reminder_below_soc_pct" in updates and updates["plug_reminder_below_soc_pct"] is not None:
        cfg["plug_reminder_below_soc_pct"] = _clamp_int(
            updates["plug_reminder_below_soc_pct"], 10, 95, cfg["plug_reminder_below_soc_pct"]
        )
    if "ntfy_topic" in updates and updates["ntfy_topic"] is not None:
        cfg["ntfy_topic"] = str(updates["ntfy_topic"]).strip()

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return cfg


def _email_settings() -> dict | None:
    try:
        return load_email_settings()
    except Exception:
        logger.warning("Could not read email settings", exc_info=True)
        return None


def _vehicle_name() -> str:
    try:
        return (load_session() or {}).get("vehicle_name") or "Your Rivian"
    except Exception:
        return "Your Rivian"


# --- The watcher ----------------------------------------------------------------
class AlertWatcher:
    def __init__(
        self,
        charge_note: Callable[[], str] | None = None,
        config_path: Path = ALERTS_CONFIG_FILE,
        on_alert_sent: Callable[[dict], None] | None = None,
    ) -> None:
        self.status = "starting"
        self.values: dict = {}
        self.since: dict[str, datetime] = {}  # when each field last changed
        self.fired: set[str] = set()  # alerts sent and not yet re-armed
        self.recent: deque[dict] = deque(maxlen=50)
        self._tasks: set[asyncio.Task] = set()
        self._charge_note = charge_note
        self._config_path = config_path
        self._on_alert_sent = on_alert_sent
        self._last_plug_reminder_date: str | None = None

    @property
    def config(self) -> dict:
        return load_alerts_config(self._config_path)

    def update_config(self, updates: dict) -> dict:
        return save_alerts_config(updates, self._config_path)

    # -- sending
    async def send(self, title: str, body: str) -> None:
        name = _vehicle_name()
        full_title = f"{name}: {title}"
        entry = {"at": datetime.now(timezone.utc).isoformat(), "title": full_title, "body": body}
        self.recent.appendleft(entry)
        if self._on_alert_sent is not None:
            try:
                self._on_alert_sent(entry)
            except Exception:
                pass
        logger.warning("ALERT %s - %s", full_title, body)
        try:
            await asyncio.to_thread(show_toast, full_title, body)
        except Exception:
            logger.warning("Could not show desktop notification", exc_info=True)

        cfg = self.config
        if ntfy := cfg.get("ntfy_topic"):
            try:
                await asyncio.to_thread(send_webhook_push, ntfy, full_title, body)
            except Exception as e:
                logger.warning("Could not send webhook push (%s)", type(e).__name__)

        # Settings are re-read every time, so email_setup or UI edits take effect immediately.
        if settings := _email_settings():
            try:
                await asyncio.to_thread(send_email, settings, full_title, body)
            except Exception as e:
                # Never log the exception's details: SMTP errors can echo
                # back parts of what was sent, including the login.
                logger.warning("Could not send alert email (%s)", type(e).__name__)

    def _send_soon(self, title: str, body: str) -> None:
        """Send without blocking the feed (callbacks run inside it)."""
        task = asyncio.get_running_loop().create_task(self.send(title, body))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _fire(self, key: str, title: str, body: str) -> None:
        """Alert for an ongoing condition: once, until `_rearm(key)`."""
        if key in self.fired:
            return
        self.fired.add(key)
        self._send_soon(title, body)

    def _rearm(self, key: str) -> None:
        self.fired.discard(key)

    def _battery(self) -> str:
        level = self.values.get("batteryLevel")
        return f" Battery at {level:.0f}%." if isinstance(level, (int, float)) else ""

    # -- feed callbacks
    def on_status(self, status: str) -> None:
        if status != self.status:
            logger.warning("Alert feed: %s", status)
        self.status = status
        if status == "session_expired":
            self._fire(
                "session_expired",
                "Rivian login expired",
                f"Alerts are paused. Sign in on the dashboard or run {LOGIN_CMD}.",
            )
        elif status == "connected":
            self._rearm("session_expired")

    def on_fields(self, fields: dict, at: datetime) -> None:
        for key, new in fields.items():
            old = self.values.get(key)
            if old == new:
                continue  # repeats are normal after reconnects
            self.values[key] = new
            self.since[key] = at
            self._on_change(key, old, new)
        self.check_durations()

    # -- rules that fire on a change
    def _on_change(self, key: str, old, new) -> None:
        cfg = self.config
        low_batt_pct = int(cfg["low_battery_pct"])

        if key == "chargerState" and old in ("charging_active", "smart_charging_active"):
            if new == "charging_complete":
                note = self._charge_note() if self._charge_note else ""
                batt = self._battery().strip()
                parts = [p for p in (batt, f"{note}." if note else "") if p]
                self._send_soon("Charging finished", " ".join(parts) or "Done.")
            elif new != "charging_stopped_by_user":
                self._send_soon(
                    "Charging stopped",
                    f"It stopped before finishing (now: {str(new).replace('_', ' ')}).{self._battery()}",
                )

        elif key == "chargingFaultChime":
            if new not in (None, "none"):
                self._fire(
                    "charge_fault",
                    "Charging problem",
                    f"The car reports: {str(new).replace('_', ' ')}.{self._battery()}",
                )
            else:
                self._rearm("charge_fault")

        elif key == "alarmSoundStatus":
            if new == "true":
                self._fire("alarm", "Alarm is going off", "Gear Guard alarm is sounding. Check on your car.")
            else:
                self._rearm("alarm")

        elif key == "batteryLevel" and isinstance(new, (int, float)):
            if new < low_batt_pct:
                self._fire("low_battery", "Low battery", f"Battery is at {new:.0f}% (< {low_batt_pct}%). Time to charge.")
            elif new >= low_batt_pct + 5:
                self._rearm("low_battery")

    # -- rules that need something to last a while
    def _lasting(self, fields: dict[str, str], bad: set[str], minutes: int) -> tuple[list, bool]:
        """(names bad for at least `minutes`, whether anything is bad at all)."""
        now = datetime.now(timezone.utc)
        bad_now = [f for f in fields if self.values.get(f) in bad]
        long_enough = [
            fields[f] for f in bad_now if now - self.since[f] >= timedelta(minutes=minutes)
        ]
        return long_enough, bool(bad_now)

    def check_durations(self) -> None:
        cfg = self.config
        unlock_min = int(cfg["left_unlocked_minutes"])
        open_min = int(cfg["left_open_minutes"])
        in_use = self.values.get("powerState") in IN_USE or self.values.get("gearStatus") not in (None, "park")

        names, any_unlocked = self._lasting(LOCKS, UNLOCKED, unlock_min)
        if not any_unlocked:
            self._rearm("unlocked")
        elif names and not in_use:
            self._fire(
                "unlocked",
                "Car left unlocked",
                f"Unlocked for {unlock_min}+ min: {', '.join(names)}.",
            )

        names, any_open = self._lasting(OPENINGS, OPEN, open_min)
        if not any_open:
            self._rearm("open")
        elif names and not in_use:
            self._fire(
                "open",
                "Something left open",
                f"Open for {open_min}+ min: {', '.join(names)}.",
            )

        # Optional evening "Forgot to plug in" reminder (once per calendar day)
        if cfg.get("plug_reminder_enabled"):
            now_local = datetime.now().astimezone()
            today_key = now_local.date().isoformat()
            if (
                now_local.hour == int(cfg["plug_reminder_hour"])
                and self._last_plug_reminder_date != today_key
                and not in_use
            ):
                plugged = self.values.get("connectionState") == "connected"
                soc = self.values.get("batteryLevel")
                below_soc = int(cfg["plug_reminder_below_soc_pct"])
                if not plugged and isinstance(soc, (int, float)) and soc < below_soc:
                    self._last_plug_reminder_date = today_key
                    self._send_soon(
                        "Forgot to plug in?",
                        f"Battery is at {soc:.0f}% (below {below_soc}%) and your car is unplugged.",
                    )

    # -- main loop
    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(CHECK_EVERY_SECONDS)
            self.check_durations()

    async def run(
        self,
        extra_on_fields: Callable[[dict, datetime], None] | None = None,
        extra_on_status: Callable[[str], None] | None = None,
        wakeup: asyncio.Event | None = None,
    ) -> None:
        def handle_fields(fields: dict, at: datetime) -> None:
            if extra_on_fields is not None:
                extra_on_fields(fields, at)
            self.on_fields(fields, at)

        def handle_status(status: str) -> None:
            if extra_on_status is not None:
                extra_on_status(status)
            self.on_status(status)

        await asyncio.gather(
            watch_vehicle(handle_fields, handle_status, wakeup=wakeup),
            self._tick(),
        )

    def on_comed_price(
        self,
        rate_cents: float | None,
        config: dict,
        actively_charging: bool,
    ) -> None:
        """Optional ComEd hourly price alerts (cheap/negative rate or price spike while charging)."""
        if rate_cents is None:
            return
        below = config.get("alert_below_cents")
        if isinstance(below, (int, float)):
            if rate_cents <= below:
                self._fire(
                    "comed_cheap",
                    "ComEd electricity is cheap",
                    f"Current hour average is {rate_cents:.1f}¢/kWh (threshold ≤ {below:.1f}¢/kWh).",
                )
            elif rate_cents > below + 0.5:
                self._rearm("comed_cheap")
        else:
            self._rearm("comed_cheap")

        spike = config.get("spike_alert_charging_cents")
        if isinstance(spike, (int, float)) and actively_charging:
            if rate_cents >= spike:
                self._fire(
                    "comed_spike",
                    "Charging during ComEd price spike",
                    f"Car is actively charging while ComEd is at {rate_cents:.1f}¢/kWh (threshold ≥ {spike:.1f}¢/kWh).",
                )
            elif rate_cents < spike - 0.5:
                self._rearm("comed_spike")
        else:
            self._rearm("comed_spike")

    def summary(self) -> dict:
        cfg = self.config
        em = _email_settings()
        return {
            "feed": self.status,
            "email": "on" if em else f"off (run {EMAIL_CMD})",
            "email_info": {
                "configured": em is not None,
                "from": em.get("from") if em else None,
                "to": em.get("to") if em else None,
                "host": em.get("host") if em else None,
                "port": em.get("port") if em else None,
            },
            "settings": cfg,
            "active": sorted(self.fired),
            "recent": list(self.recent),
        }
