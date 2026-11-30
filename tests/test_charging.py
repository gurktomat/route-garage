import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import main
from app.charging import ChargingTracker, merge_sessions
from app.rivian import SessionExpired, parse_charging_summary, parse_state


def dt(hour: int, minute: int = 0, day: int = 12) -> datetime:
    return datetime(2026, 11, day, hour, minute, 0, tzinfo=timezone.utc)


class ChargingTests(unittest.TestCase):
    def test_scheduled_overnight_ignores_stale_breakdown_and_survives_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "charging_history.json"
            finished_calls = 0

            def on_done() -> None:
                nonlocal finished_calls
                finished_calls += 1

            tracker = ChargingTracker(store_path=store, on_session_finished=on_done)

            # Plug in at 00:10 UTC (6:10 PM CST) on a schedule
            tracker.on_fields(
                {
                    "batteryLevel": 58.0,
                    "batteryCapacity": 75.4,
                    "batteryLimit": 85,
                    "connectionState": "connected",
                    "chargerState": "charging_scheduled",
                },
                dt(0, 10),
            )
            # Stale breakdown from previous morning arrives with an older timestamp
            tracker.on_fields(
                {
                    "totalChargedEnergy": 25.7,
                    "rangeAddedThisSession": 150.0,
                    "activeChargingTime": 140,
                    "packEnergy": 24.0,
                    "thermalEnergy": 1.0,
                    "outletsEnergy": 0.0,
                    "systemEnergy": 0.7,
                },
                dt(12, 42, day=11),
            )
            self.assertEqual(tracker.live_status()["active_session"]["energy_kwh"], 0.0)

            # Real overnight charging begins at 05:00 UTC
            tracker.on_fields(
                {"chargerState": "charging_active", "power": 11.2},
                dt(5, 0),
            )
            tracker.on_fields(
                {
                    "batteryLevel": 85.0,
                    "batteryCapacity": 102.2,
                    "totalChargedEnergy": 26.8,
                    "rangeAddedThisSession": 148.0,
                    "activeChargingTime": 152,
                    "packEnergy": 25.1,
                    "thermalEnergy": 0.8,
                    "outletsEnergy": 0.0,
                    "systemEnergy": 0.9,
                    "chargerState": "charging_complete",
                },
                dt(7, 32),
            )
            self.assertEqual(tracker.completion_note(), "+26.8 kWh (from 58%)")

            # R2 6:53 AM quirk: waking resets breakdown to 0.0 kWh 26s before unplug
            tracker.on_fields(
                {
                    "totalChargedEnergy": 0.0,
                    "rangeAddedThisSession": 0.0,
                    "activeChargingTime": 0,
                    "packEnergy": 0.0,
                    "thermalEnergy": 0.0,
                    "outletsEnergy": 0.0,
                    "systemEnergy": 0.0,
                },
                dt(12, 53, day=13),
            )
            # Unplug
            tracker.on_fields(
                {"connectionState": "disconnected", "chargerState": "charging_ready"},
                dt(12, 54, day=13),
            )

            self.assertEqual(finished_calls, 1)
            self.assertIsNone(tracker.active)
            self.assertEqual(len(tracker.sessions), 1)
            s = tracker.sessions[0]
            self.assertEqual(s["energy_kwh"], 26.8)
            self.assertFalse(s["energy_estimated"])
            self.assertEqual(s["start_soc_pct"], 58.0)
            self.assertEqual(s["end_soc_pct"], 85.0)
            self.assertEqual(s["target_soc_pct"], 85)
            self.assertEqual(s["active_charging_minutes"], 152)
            self.assertEqual(s["range_added_km"], 148.0)
            self.assertEqual(s["max_power_kw"], 11.2)
            self.assertEqual(
                s["breakdown"],
                {"pack_kwh": 25.1, "thermal_kwh": 0.8, "outlets_kwh": 0.0, "system_kwh": 0.9},
            )

    def test_multistage_charge_without_unplugging_sums_energy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker = ChargingTracker(store_path=Path(tmp) / "charging_history.json")
            tracker.on_fields(
                {"connectionState": "connected", "chargerState": "charging_active", "batteryLevel": 60.0},
                dt(1, 0),
            )
            tracker.on_fields({"totalChargedEnergy": 20.0, "activeChargingTime": 110}, dt(3, 0))
            # User raises limit to 100% and a new breakdown counter starts from 0
            tracker.on_fields({"totalChargedEnergy": 0.0, "activeChargingTime": 0}, dt(4, 0))
            tracker.on_fields(
                {"totalChargedEnergy": 15.5, "activeChargingTime": 90, "batteryLevel": 100.0},
                dt(5, 30),
            )
            tracker.on_fields({"connectionState": "disconnected"}, dt(6, 0))

            self.assertEqual(len(tracker.sessions), 1)
            self.assertEqual(tracker.sessions[0]["energy_kwh"], 35.5)
            self.assertEqual(tracker.sessions[0]["active_charging_minutes"], 200)
            self.assertEqual(tracker.sessions[0]["end_soc_pct"], 100.0)

    def test_restart_persistence_and_orphan_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "charging_history.json"
            t1 = ChargingTracker(store_path=store)
            t1.on_fields(
                {"connectionState": "connected", "chargerState": "charging_active", "batteryLevel": 50.0},
                dt(1, 0),
            )
            t1.on_fields({"totalChargedEnergy": 18.4, "batteryLevel": 72.0}, dt(3, 0))
            t1._save()

            # Simulate server restart mid-session
            t2 = ChargingTracker(store_path=store)
            self.assertIsNotNone(t2.active)
            t2.on_fields({"connectionState": "disconnected", "batteryLevel": 72.0}, dt(3, 30))
            self.assertEqual(len(t2.sessions), 1)
            self.assertEqual(t2.sessions[0]["start_soc_pct"], 50.0)
            self.assertEqual(t2.sessions[0]["energy_kwh"], 18.4)

            # Start another session, persist, then reconnect much later with much lower SOC -> orphaned
            t2.on_fields(
                {"connectionState": "connected", "chargerState": "charging_active", "batteryLevel": 80.0},
                dt(4, 0),
            )
            t2.on_fields({"totalChargedEnergy": 10.0, "batteryLevel": 90.0}, dt(5, 0))
            t2._save()

            t3 = ChargingTracker(store_path=store)
            t3.on_fields(
                {"connectionState": "connected", "chargerState": "charging_active", "batteryLevel": 42.0},
                dt(20, 0),
            )
            self.assertEqual(len(t3.sessions), 2)
            self.assertEqual(t3.sessions[0]["energy_kwh"], 10.0)
            self.assertIsNotNone(t3.active)
            self.assertEqual(t3.active["start_soc_pct"], 42.0)

    def test_filtering_brief_vs_overnight_zero_kwh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker = ChargingTracker(store_path=Path(tmp) / "charging_history.json")

            # Brief 10-minute 0 kWh plug-in -> discarded
            tracker.on_fields({"connectionState": "connected", "batteryLevel": 70.0}, dt(1, 0))
            tracker.on_fields({"connectionState": "disconnected", "batteryLevel": 70.0}, dt(1, 10))
            self.assertEqual(len(tracker.sessions), 0)

            # 2-hour 0 kWh plug-in -> kept so failed overnight session is visible
            tracker.on_fields({"connectionState": "connected", "batteryLevel": 70.0}, dt(2, 0))
            tracker.on_fields({"connectionState": "disconnected", "batteryLevel": 70.0}, dt(4, 0))
            self.assertEqual(len(tracker.sessions), 1)
            self.assertEqual(tracker.sessions[0]["plugged_minutes"], 120)
            self.assertEqual(tracker.sessions[0]["energy_kwh"], 0.0)

    def test_merge_and_parse_helpers(self) -> None:
        riv = [
            parse_charging_summary(
                {
                    "transactionId": "txn-1",
                    "startInstant": "2026-11-12T00:41:26.441Z",
                    "endInstant": "2026-11-12T12:42:52.739Z",
                    "totalEnergyKwh": 25.7,
                    "rangeAddedKm": 0,
                    "chargerType": None,
                    "vendor": None,
                    "city": None,
                    "currencyCode": None,
                    "paidTotal": None,
                    "isHomeCharger": None,
                    "isPublic": None,
                    "isRoamingNetwork": None,
                    "meta": {"dataSources": ["VTXN:txn-1"]},
                }
            )
        ]
        loc = [
            {
                "start_at": "2026-11-12T00:42:00+00:00",
                "end_at": "2026-11-12T12:43:00+00:00",
                "plugged_minutes": 721,
                "active_charging_minutes": 150,
                "charge_started_at": "2026-11-12T05:00:00+00:00",
                "charge_ended_at": "2026-11-12T07:30:00+00:00",
                "energy_kwh": 25.5,
                "energy_estimated": False,
                "range_added_km": 140.0,
                "start_soc_pct": 60.0,
                "end_soc_pct": 85.0,
                "target_soc_pct": 85,
                "max_power_kw": 11.4,
                "breakdown": {"pack_kwh": 24.0, "thermal_kwh": 0.5, "outlets_kwh": 0.0, "system_kwh": 1.0},
                "cost": None,
                "currency": None,
                "fault": None,
            },
            {
                "start_at": "2026-11-13T00:10:00+00:00",
                "end_at": "2026-11-13T12:53:00+00:00",
                "plugged_minutes": 763,
                "active_charging_minutes": 145,
                "charge_started_at": "2026-11-13T05:00:00+00:00",
                "charge_ended_at": "2026-11-13T07:25:00+00:00",
                "energy_kwh": 24.2,
                "energy_estimated": False,
                "range_added_km": 130.0,
                "start_soc_pct": 62.0,
                "end_soc_pct": 85.0,
                "target_soc_pct": 85,
                "max_power_kw": 11.3,
                "breakdown": None,
                "cost": None,
                "currency": None,
                "fault": None,
            },
        ]
        merged = merge_sessions(riv, loc)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["source"], "local")
        self.assertEqual(merged[0]["energy_kwh"], 24.2)
        self.assertEqual(merged[1]["source"], "both")
        self.assertEqual(merged[1]["transaction_id"], "txn-1")
        self.assertEqual(merged[1]["energy_kwh"], 25.7)
        self.assertEqual(merged[1]["start_soc_pct"], 60.0)
        self.assertEqual(merged[1]["end_soc_pct"], 85.0)
        self.assertEqual(merged[1]["range_added_mi"], round(140.0 * 0.621371, 1))

        car = parse_state({}, {"vehicle_name": "R2"}, {"connectionState": "connected", "chargerState": "charging_ready"})
        self.assertTrue(car["charging"]["plugged_in"])
        self.assertEqual(car["charging"]["state"], "charging_ready")

    def test_charging_endpoint_merged_and_offline_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracker = ChargingTracker(store_path=Path(tmp) / "charging_history.json")
            tracker.sessions = [
                {
                    "start_at": "2026-11-13T00:10:00+00:00",
                    "end_at": "2026-11-13T12:53:00+00:00",
                    "plugged_minutes": 763,
                    "active_charging_minutes": 145,
                    "charge_started_at": "2026-11-13T05:00:00+00:00",
                    "charge_ended_at": "2026-11-13T07:25:00+00:00",
                    "energy_kwh": 24.2,
                    "energy_estimated": False,
                    "range_added_km": None,
                    "start_soc_pct": 62.0,
                    "end_soc_pct": 85.0,
                    "target_soc_pct": 85,
                    "max_power_kw": 11.3,
                    "breakdown": None,
                    "cost": None,
                    "currency": None,
                    "fault": None,
                }
            ]

            mock_cloud = {
                "fetched_at": "2026-11-13T15:00:00+00:00",
                "vehicle": {"name": "R2", "model": "R2", "vin_last6": "016103"},
                "sessions": [
                    {
                        "transaction_id": "txn-1",
                        "start_at": "2026-11-12T00:41:26+00:00",
                        "end_at": "2026-11-12T12:42:52+00:00",
                        "energy_kwh": 25.7,
                        "range_added_km": None,
                        "range_added_mi": None,
                        "cost": None,
                        "currency": None,
                        "vendor": None,
                        "charger_type": None,
                        "city": None,
                        "is_home_charger": None,
                        "is_public": None,
                        "is_roaming_network": None,
                        "data_sources": ["VTXN:txn-1"],
                    }
                ],
                "cached": False,
                "cache_age_s": 0,
            }

            with (
                patch.object(main, "charging", tracker),
                patch.object(main.rivian, "get_charging_sessions", AsyncMock(return_value=mock_cloud)),
            ):
                res = asyncio.run(main.charging_history())
                self.assertTrue(res["rivian_sync"]["ok"])
                self.assertEqual(res["summary"]["session_count"], 2)
                self.assertEqual(res["summary"]["local_only_count"], 1)
                self.assertEqual(res["summary"]["total_energy_kwh"], 49.9)

            with (
                patch.object(main, "charging", tracker),
                patch.object(
                    main.rivian,
                    "get_charging_sessions",
                    AsyncMock(side_effect=SessionExpired("expired")),
                ),
            ):
                res_offline = asyncio.run(main.charging_history())
                self.assertFalse(res_offline["rivian_sync"]["ok"])
                self.assertEqual(res_offline["summary"]["session_count"], 1)
                self.assertEqual(res_offline["sessions"][0]["source"], "local")


if __name__ == "__main__":
    unittest.main()
