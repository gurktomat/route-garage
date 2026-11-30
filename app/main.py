"""
Route Garage — a private companion backend for your Rivian R2.

Runs OUTSIDE the car. Talks to Rivian's account backend and ComEd's Hourly
Pricing feed, and exposes an API you control. Binds to 127.0.0.1 only: /car
returns live location, so don't expose this beyond your computer until we add
authentication.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from rivian.exceptions import RivianApiException, RivianApiRateLimitError

from .alerts import AlertWatcher
from .charging import (
    ACTIVE_CHARGING_STATES,
    ChargingTracker,
    build_monthly_ledger,
    merge_sessions,
    sessions_to_csv,
)
from .comed import ComedTracker
from .rivian import AuthError, NotLoggedIn, RivianAuthFlow, RivianClient, SessionExpired
from .token_store import clear_email_settings, save_email_settings

LOGIN_CMD = "login.bat" if sys.platform == "win32" else "./login.sh"
STATIC_DIR = Path(__file__).resolve().parent / "static"


class EventBroadcaster:
    """Lightweight in-memory SSE fan-out for live Parallax & ComEd updates."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, dict]]] = set()

    def publish(self, event: str, data: dict) -> None:
        if not self._subscribers:
            return
        for q in list(self._subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait((event, data))

    @contextlib.asynccontextmanager
    async def subscribe(self):
        q: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=32)
        self._subscribers.add(q)
        try:
            yield q
        finally:
            self._subscribers.discard(q)


events = EventBroadcaster()
rivian = RivianClient()
auth_flow = RivianAuthFlow()
feed_wakeup = asyncio.Event()
comed = ComedTracker()
charging = ChargingTracker(
    on_session_finished=rivian.invalidate_charging_cache,
    price_estimator=comed.price_session,
)
alerts = AlertWatcher(
    charge_note=charging.completion_note,
    on_alert_sent=lambda entry: events.publish("alert", entry),
)


def _json_safe_fields(fields: dict) -> dict:
    out: dict = {}
    for k, v in fields.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
    return out


def _handle_vehicle_fields(fields: dict, at: datetime) -> None:
    charging.on_fields(fields, at)
    events.publish(
        "vehicle_delta",
        {
            "at": at.isoformat(),
            "fields": _json_safe_fields(fields),
            "live_recorder": charging.live_status(),
            "alerts_feed": alerts.status,
            "alerts_active": sorted(alerts.fired),
        },
    )


def _handle_vehicle_status(status: str) -> None:
    charging.on_status(status)
    events.publish("feed_status", {"status": status})


def _handle_comed_price(rate_cents: float | None, snap: dict) -> None:
    is_charging = charging.charger_state in ACTIVE_CHARGING_STATES
    alerts.on_comed_price(rate_cents, snap.get("config") or {}, is_charging)
    events.publish("comed_tick", {"current": snap.get("current"), "stats_24h": snap.get("stats_24h")})


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    # One live Rivian feed shared by alerts + charging + SSE, plus a 5-min ComEd poller.
    vehicle_task = asyncio.create_task(
        alerts.run(
            extra_on_fields=_handle_vehicle_fields,
            extra_on_status=_handle_vehicle_status,
            wakeup=feed_wakeup,
        )
    )
    comed_task = asyncio.create_task(comed.run(on_price=_handle_comed_price))
    yield
    for t in (vehicle_task, comed_task):
        t.cancel()
    for t in (vehicle_task, comed_task):
        with contextlib.suppress(asyncio.CancelledError):
            await t


app = FastAPI(
    title="Route Garage",
    description="Private companion backend for a Rivian R2 with ComEd Hourly Pricing",
    version="0.4.0",
    lifespan=lifespan,
)


class ComedConfigUpdate(BaseModel):
    delivery_adder_cents_kwh: float | None = None
    home_only: bool | None = None
    alert_below_cents: float | None = None
    spike_alert_charging_cents: float | None = None


class AlertsConfigUpdate(BaseModel):
    low_battery_pct: int | None = None
    left_unlocked_minutes: int | None = None
    left_open_minutes: int | None = None
    plug_reminder_enabled: bool | None = None
    plug_reminder_hour: int | None = None
    plug_reminder_below_soc_pct: int | None = None
    ntfy_topic: str | None = None


class EmailSettingsUpdate(BaseModel):
    sender: str
    recipient: str
    password: str
    host: str = "smtp.gmail.com"
    port: int = 465


class LoginRequest(BaseModel):
    email: str
    password: str


class OtpRequest(BaseModel):
    code: str


class VehicleSelectRequest(BaseModel):
    index: int


@app.exception_handler(AuthError)
async def _auth_error(_, exc: AuthError):
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.exception_handler(NotLoggedIn)
async def _not_logged_in(_, __):
    return JSONResponse(
        status_code=401,
        content={"detail": f"Not logged in to Rivian. Run {LOGIN_CMD}."},
    )


@app.exception_handler(SessionExpired)
async def _expired(_, __):
    return JSONResponse(
        status_code=401,
        content={"detail": f"Rivian session expired. Run {LOGIN_CMD} again."},
    )


@app.exception_handler(RivianApiRateLimitError)
async def _rate_limited(_, __):
    return JSONResponse(
        status_code=429,
        content={"detail": "Rivian rate-limited us. Wait a few minutes."},
    )


@app.exception_handler(RivianApiException)
async def _rivian_error(_, exc):
    return JSONResponse(
        status_code=502,
        content={"detail": f"Rivian API error: {exc}"},
    )


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.api_route("/", methods=["GET", "HEAD"])
def root(request: Request):
    accept = request.headers.get("accept", "")
    index_file = STATIC_DIR / "index.html"
    if index_file.exists() and not (
        "application/json" in accept and "text/html" not in accept
    ):
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})
    return {"service": "route-garage", "status": "ok", "message": "hello, garage"}


@app.get("/dashboard", include_in_schema=False)
def dashboard():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/info")
def api_info():
    return {"service": "route-garage", "status": "ok", "version": app.version}


@app.get("/events")
async def sse_events(request: Request):
    """Real-time Server-Sent Events stream for instant UI updates."""

    async def stream():
        async with events.subscribe() as queue:
            hello = json.dumps({"feed": alerts.status, "subscribers": len(events._subscribers)})
            yield f"event: connected\ndata: {hello}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev_name, payload = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"event: {ev_name}\ndata: {json.dumps(payload)}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/auth/login")
async def auth_login(body: LoginRequest):
    """Step 1 of Rivian sign-in (password is never saved)."""
    res = await auth_flow.start_login(body.email, body.password)
    if res.get("status") == "authenticated":
        rivian.invalidate_charging_cache()
        feed_wakeup.set()
    return res


@app.post("/auth/otp")
async def auth_otp(body: OtpRequest):
    """Step 2 of Rivian sign-in (authenticator / SMS / email verification code)."""
    res = await auth_flow.verify_otp(body.code)
    if res.get("status") == "authenticated":
        rivian.invalidate_charging_cache()
        feed_wakeup.set()
    return res


@app.post("/auth/select-vehicle")
async def auth_select_vehicle(body: VehicleSelectRequest):
    """Step 3 of Rivian sign-in when multiple vehicles exist on the account."""
    res = await auth_flow.select_vehicle(body.index)
    if res.get("status") == "authenticated":
        rivian.invalidate_charging_cache()
        feed_wakeup.set()
    return res


@app.post("/auth/logout")
async def auth_logout():
    """Clear the locally stored Rivian session."""
    return await auth_flow.logout()


@app.get("/health")
def health():
    session = rivian.session
    return {
        "server": "ok",
        "version": app.version,
        "rivian_logged_in": session is not None,
        "vehicle": session.get("vehicle_name") if session else None,
        "alerts_feed": alerts.status,
        "plugged_in": charging.live_status()["plugged_in"],
        "comed_feed": comed.status,
        "comed_cents_kwh": comed.current_rate_cents(),
    }


@app.get("/alerts")
def alerts_status():
    """Alert feed status, settings, ongoing alerts and the last 50 sent."""
    return alerts.summary()


@app.put("/alerts/config")
def alerts_update_config(body: AlertsConfigUpdate):
    """Update watchdog thresholds, bedtime plug-in reminder, and ntfy push topic."""
    updates = body.model_dump(exclude_unset=True)
    cfg = alerts.update_config(updates)
    return {"ok": True, "settings": cfg, "summary": alerts.summary()}


@app.put("/alerts/email")
def alerts_save_email(body: EmailSettingsUpdate):
    """Save SMTP alert email settings (stored locally in email.bin; password never returned)."""
    save_email_settings(
        {
            "from": body.sender.strip(),
            "to": body.recipient.strip(),
            "password": body.password,
            "host": body.host.strip() or "smtp.gmail.com",
            "port": int(body.port or 465),
        }
    )
    return {"ok": True, "summary": alerts.summary()}


@app.delete("/alerts/email")
def alerts_delete_email():
    """Clear stored SMTP alert email settings."""
    clear_email_settings()
    return {"ok": True, "summary": alerts.summary()}


@app.post("/alerts/test")
async def alerts_test():
    """Show a test notification on this computer (and ntfy/email if configured)."""
    await alerts.send("Test alert", "Route Garage alerts will look like this.")
    return {"sent": True}


@app.get("/comed")
async def comed_pricing(refresh: bool = False):
    """Live ComEd Hourly Pricing, Day-Ahead forecast, 24h stats, and recent 5m feed."""
    return await comed.refresh(force=refresh)


@app.put("/comed/config")
async def comed_update_config(body: ComedConfigUpdate):
    """Update ComEd pricing settings (delivery adder ¢/kWh, home-only filter, price alerts)."""
    updates = body.model_dump(exclude_unset=True)
    cfg = comed.update_config(updates)
    return {"ok": True, "config": cfg, "current": (await comed.refresh())["current"]}


@app.get("/car")
async def car_state():
    """Live vehicle state, cleaned up. Cached 60 s to stay polite to Rivian."""
    return await rivian.get_vehicle_state()


@app.get("/car/raw")
async def car_state_raw():
    """Exactly what Rivian returned — for checking units and field values."""
    state, _ = await rivian.get_raw_state()
    return state


async def _load_enriched_sessions() -> tuple[list[dict], dict | None, dict]:
    cloud: dict | None = None
    try:
        cloud = await rivian.get_charging_sessions()
        rivian_sync = {
            "ok": True,
            "fetched_at": cloud["fetched_at"],
            "cached": cloud["cached"],
            "cache_age_s": cloud["cache_age_s"],
        }
    except NotLoggedIn as exc:
        if not charging.sessions and charging.active is None:
            raise
        rivian_sync = {"ok": False, "error": str(exc) or type(exc).__name__}
    except (SessionExpired, RivianApiRateLimitError, RivianApiException) as exc:
        rivian_sync = {"ok": False, "error": str(exc) or type(exc).__name__}

    await comed.refresh()
    rivian_sessions = cloud["sessions"] if cloud else []
    merged_raw = merge_sessions(rivian_sessions, charging.sessions)
    await comed.backfill_for_sessions(merged_raw)
    merged = [comed.enrich_session(s) for s in merged_raw]
    return merged, cloud, rivian_sync


@app.get("/charging")
async def charging_history():
    """Charging history combining Rivian's cloud log, local live recordings, ComEd costs, and monthly ledger."""
    merged, cloud, rivian_sync = await _load_enriched_sessions()
    comed_snap = comed.snapshot(cached=True)

    session = rivian.session
    vehicle = (
        cloud["vehicle"]
        if cloud
        else (
            {
                "name": session.get("vehicle_name"),
                "model": session.get("vehicle_model"),
                "vin_last6": (session.get("vin") or "")[-6:] or None,
            }
            if session
            else None
        )
    )

    comed_sessions = [s for s in merged if s.get("comed") is not None]
    comed_kwh = sum(s["energy_kwh"] for s in comed_sessions)
    comed_supply_usd = round(
        sum(s["comed"]["supply_cost_usd"] for s in comed_sessions), 2
    )
    comed_total_usd = round(
        sum(s["comed"]["total_cost_usd"] for s in comed_sessions), 2
    )
    total_cost_usd = round(
        sum(float(s["cost"]) for s in merged if isinstance(s.get("cost"), (int, float))),
        2,
    )
    rivian_count = len(cloud["sessions"]) if cloud else 0
    ledger = build_monthly_ledger(merged)

    return {
        "vehicle": vehicle,
        "comed_current": comed_snap["current"],
        "live_recorder": charging.live_status(),
        "rivian_sync": rivian_sync,
        "summary": {
            "session_count": len(merged),
            "total_energy_kwh": round(sum(s["energy_kwh"] for s in merged), 2),
            "total_cost_usd": total_cost_usd,
            "comed_priced_sessions": len(comed_sessions),
            "comed_supply_cost_usd": comed_supply_usd,
            "comed_total_cost_usd": comed_total_usd,
            "comed_avg_cents_kwh": (
                round((comed_total_usd * 100.0) / comed_kwh, 2) if comed_kwh > 0 else None
            ),
            "rivian_count": rivian_count,
            "local_recorded_count": sum(
                1 for s in merged if s["source"] in ("local", "both")
            ),
            "local_only_count": sum(1 for s in merged if s["source"] == "local"),
        },
        "monthly_ledger": ledger,
        "sessions": merged,
    }


@app.get("/charging/export.csv")
async def charging_export_csv():
    """Download all merged and ComEd-priced charging sessions as a UTF-8 CSV."""
    merged, _, _ = await _load_enriched_sessions()
    csv_body = sessions_to_csv(merged)
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="route-garage-charging.csv"',
            "Cache-Control": "no-cache",
        },
    )
