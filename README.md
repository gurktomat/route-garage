# Route Garage

Private companion backend for a Rivian R2 with **ComEd Hourly Pricing** tracking.
Runs locally on your Mac or PC, talks to Rivian's account API and ComEd's public
pricing feed, and exposes an API you control on `127.0.0.1:8000`.

## Use it (macOS / Linux)

1. `./login.sh` — one-time Rivian login (email, password, verification code).
   Your password is never saved; session tokens are stored outside the repo at
   `~/.local/share/route-garage/session.bin` (`0600`).
2. `./start.sh daemon` — installs and starts the persistent macOS `launchd`
   background service at `http://127.0.0.1:8000` (runs automatically at login so
   charging sessions and ComEd 5-minute prices are always recorded).
   - `./start.sh` runs in the foreground with auto-reload
   - `./start.sh status` checks the service + `/health`
   - `./start.sh logs` tails `logs/service.log`
   - `./start.sh stop` stops the background service
3. Optional: `./email_setup.sh` sets up email alerts via a Gmail App Password
   (`./email_setup.sh off` turns them off). macOS Notification Center alerts work
   out of the box.

*(On Windows, use `login.bat`, `start.bat`, and `email_setup.bat`; credentials
are DPAPI-encrypted under `%LOCALAPPDATA%\route-garage\`.)*

## Endpoints

| URL | What |
|---|---|
| `/health` | server up + Rivian login + alert feed + live ComEd ¢/kWh |
| `/car` | live vehicle state, cleaned up (cached 60 s) |
| `/car/raw` | raw `vehicleState` payload from Rivian |
| `/charging` | charging history (Rivian + local log) with **ComEd hourly costs** & live charge state |
| `/comed` | live ComEd current-hour average, 24h stats, hour-by-hour table & 5-min feed |
| `PUT /comed/config` | set optional delivery adder (`¢/kWh`), home-only filter, and price alerts |
| `/alerts` | alert feed status, settings, recent alerts |
| `POST /alerts/test` | send a test desktop (+ email) notification |
| `/docs` | interactive Swagger UI |

## Charging & ComEd Hourly Pricing

- **ComEd tracker (`app/comed.py`):** Polls ComEd's `5minutefeed` and
  `currenthouraverage` every 5 minutes into `comed_prices.json`, and backfills
  historical 5-minute prices (`America/Chicago`) for past home charging sessions.
- **Hour-by-hour session cost (`app/charging.py`):** While `start.sh` is running,
  the local recorder tracks kWh added inside each clock hour (`hourly_kwh`),
  surviving R2 pre-unplug `0.0 kWh` resets and multi-stage charges, and weights
  each hour's kWh by that hour's ComEd hourly rate. Public / DC fast-charging
  sessions keep Rivian's billed `cost`.
- **Optional delivery adder & alerts (`PUT /comed/config`):**
  - `delivery_adder_cents_kwh`: add your per-kWh delivery/taxes rate (default `0.0`)
    to see both pure ComEd supply cost and all-in bill cost.
  - `alert_below_cents`: notify when ComEd drops at or below a target (e.g. `0.0`
    for negative/free electricity).
  - `spike_alert_charging_cents`: warn if the car is actively charging during a
    ComEd price spike.
