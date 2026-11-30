import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.alerts import load_alerts_config, save_alerts_config
from app.charging import build_monthly_ledger, sessions_to_csv
from app.comed import CHICAGO_TZ, compute_optimal_window, parse_day_ahead_payload
from app.rivian import parse_state, parse_wallbox


class UpgradesTest(unittest.TestCase):
    def test_parse_day_ahead_payload(self) -> None:
        raw = (
            "[[Date.UTC(2026,10,30,0,0,0), 1.8], "
            "[Date.UTC(2026,10,30,17,0,0), 8.0], "
            "[Date.UTC(2026,10,30,2,0,0), -0.4]]"
        )
        parsed = parse_day_ahead_payload(raw)
        self.assertEqual(len(parsed), 3)

        midnight_ct = datetime(2026, 11, 30, 0, 0, tzinfo=CHICAGO_TZ)
        peak_ct = datetime(2026, 11, 30, 17, 0, tzinfo=CHICAGO_TZ)
        neg_ct = datetime(2026, 11, 30, 2, 0, tzinfo=CHICAGO_TZ)

        self.assertEqual(parsed[int(midnight_ct.astimezone(timezone.utc).timestamp())], 1.8)
        self.assertEqual(parsed[int(peak_ct.astimezone(timezone.utc).timestamp())], 8.0)
        self.assertEqual(parsed[int(neg_ct.astimezone(timezone.utc).timestamp())], -0.4)
        self.assertEqual(parse_day_ahead_payload("[]"), {})

    def test_compute_optimal_window(self) -> None:
        upcoming = [
            {"hour_utc": "2026-11-30T22:00:00+00:00", "hour_local": "2026-11-30 16:00 CST", "supply_cents_kwh": 6.0, "all_in_cents_kwh": 13.0},
            {"hour_utc": "2026-11-30T23:00:00+00:00", "hour_local": "2026-11-30 17:00 CST", "supply_cents_kwh": 8.0, "all_in_cents_kwh": 15.0},
            {"hour_utc": "2026-12-01T06:00:00+00:00", "hour_local": "2026-12-01 00:00 CST", "supply_cents_kwh": 1.8, "all_in_cents_kwh": 8.8},
            {"hour_utc": "2026-12-01T07:00:00+00:00", "hour_local": "2026-12-01 01:00 CST", "supply_cents_kwh": 1.6, "all_in_cents_kwh": 8.6},
            {"hour_utc": "2026-12-01T08:00:00+00:00", "hour_local": "2026-12-01 02:00 CST", "supply_cents_kwh": 1.7, "all_in_cents_kwh": 8.7},
            {"hour_utc": "2026-12-01T09:00:00+00:00", "hour_local": "2026-12-01 03:00 CST", "supply_cents_kwh": 1.9, "all_in_cents_kwh": 8.9},
        ]
        win = compute_optimal_window(upcoming, window_hours=4)
        self.assertIsNotNone(win)
        assert win is not None
        self.assertEqual(win["start_local"], "2026-12-01 00:00 CST")
        self.assertAlmostEqual(win["avg_supply_cents_kwh"], 1.75, places=2)

    def test_monthly_ledger_and_csv(self) -> None:
        sessions = [
            {
                "start_at": "2026-11-28T23:09:13+00:00",
                "start_local": "2026-11-28 17:09 CST",
                "end_local": "2026-11-29 13:34 CST",
                "energy_kwh": 30.0,
                "range_added_mi": 96.0,
                "plugged_minutes": 600,
                "cost": 0.9,
                "cost_source": "comed",
                "source": "rivian",
                "charger_type": "WALLBOX",
                "vendor": "Home",
                "comed": {
                    "supply_cost_usd": 0.9,
                    "delivery_cost_usd": 0.0,
                    "total_cost_usd": 0.9,
                    "avg_supply_cents_kwh": 3.0,
                    "avg_total_cents_kwh": 3.0,
                },
            },
            {
                "start_at": "2026-11-29T01:00:00+00:00",
                "energy_kwh": 0.0,  # Brief 0 kWh plug-in ignored in ledger
            },
        ]
        ledger = build_monthly_ledger(sessions, gas_price_per_gal=3.60, ice_mpg=24.0)
        self.assertEqual(len(ledger["months"]), 1)
        m = ledger["months"][0]
        self.assertEqual(m["month_key"], "2026-11")
        self.assertEqual(m["session_count"], 1)
        self.assertEqual(m["energy_kwh"], 30.0)
        self.assertEqual(m["est_miles_added"], 96)
        # 96 mi / 24 mpg = 4 gal * $3.60 = $14.40 gas vs $0.90 EV = $13.50 saved
        self.assertAlmostEqual(m["equiv_gas_usd"], 14.4, places=2)
        self.assertAlmostEqual(m["gas_savings_supply_usd"], 13.5, places=2)

        csv_text = sessions_to_csv(sessions)
        self.assertIn("Start (Local),End (Local)", csv_text)
        self.assertIn("2026-11-28 17:09 CST", csv_text)

    def test_rivian_tpms_ota_wallbox_parsing(self) -> None:
        raw_state = {
            "batteryLevel": {"value": 55.0},
            "batteryLimit": {"value": 70},
            "distanceToEmpty": {"value": 280},
            "otaCurrentVersion": {"value": "2026.42.0"},
        }
        parallax = {
            "tirePressureFrontLeft": 2.9,  # ~42.1 psi
            "tirePressureStatusFrontLeft": "ok",
            "tirePressureRearRight": 2.1,  # ~30.5 psi
            "tirePressureStatusRearRight": "warning_soft",
            "chargingScheduleEnabled": True,
            "chargingScheduleStartTime": 1320,  # 22:00
            "chargingScheduleEndTime": 360,  # 06:00
            "chargingScheduleAmps": 48,
            "batteryUsableCapacity": 94.5,
            "batteryChemistry": "nmc",
            "twelveVoltBatteryHealth": "normal",
        }
        wb = parse_wallbox(
            {
                "name": "Garage Wallbox",
                "model": "RWB-1",
                "maxAmps": 48,
                "maxPower": 11500,
                "serialNumber": "SECRET123",
                "latitude": 41.88,
            }
        )
        self.assertIsNotNone(wb)
        assert wb is not None
        self.assertNotIn("serialNumber", wb)
        self.assertEqual(wb["max_power_kw"], 11.5)

        parsed = parse_state(
            raw_state,
            {"vehicle_name": "R2", "vehicle_model": "R2", "vin": "1234567890ABCDEF"},
            parallax,
            wb,
        )
        self.assertAlmostEqual(parsed["tires"]["front_left"]["psi"], 42.1, places=1)
        self.assertTrue(parsed["tires"]["any_warning"])
        self.assertEqual(parsed["software"]["installed_version"], "2026.42.0")
        self.assertFalse(parsed["software"]["update_available"])
        self.assertEqual(parsed["charging"]["schedule"]["start_time"], "22:00")
        self.assertEqual(parsed["battery"]["usable_capacity_kwh"], 94.5)

    def test_alerts_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "alerts_config.json"
            cfg = load_alerts_config(p)
            self.assertEqual(cfg["low_battery_pct"], 20)
            updated = save_alerts_config(
                {
                    "low_battery_pct": 25,
                    "plug_reminder_enabled": True,
                    "plug_reminder_hour": 22,
                    "ntfy_topic": "r2-garage-demo",
                },
                p,
            )
            self.assertEqual(updated["low_battery_pct"], 25)
            self.assertTrue(updated["plug_reminder_enabled"])
            self.assertEqual(updated["ntfy_topic"], "r2-garage-demo")


if __name__ == "__main__":
    unittest.main()
