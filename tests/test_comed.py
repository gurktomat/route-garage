import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import main
from app.charging import ChargingTracker
from app.comed import ComedTracker, _hour_epoch_for_interval_end


def utc_ms(year: int, month: int, day: int, hour: int, minute: int) -> str:
    dt = datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc)
    return str(int(dt.timestamp() * 1000))


class ComedPricingTests(unittest.TestCase):
    def test_interval_ending_mapping_and_negative_prices(self) -> None:
        # 22:05..23:00 UTC belong to the 22:00 UTC (16:00 CST) clock hour,
        # while 22:00 UTC belongs to the 21:00 UTC (15:00 CST) clock hour.
        h_22 = int(datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc).timestamp())
        h_21 = int(datetime(2026, 11, 27, 21, 0, tzinfo=timezone.utc).timestamp())

        ts_2200 = int(datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc).timestamp())
        ts_2205 = int(datetime(2026, 11, 27, 22, 5, tzinfo=timezone.utc).timestamp())
        ts_2300 = int(datetime(2026, 11, 27, 23, 0, tzinfo=timezone.utc).timestamp())

        self.assertEqual(_hour_epoch_for_interval_end(ts_2200), h_21)
        self.assertEqual(_hour_epoch_for_interval_end(ts_2205), h_22)
        self.assertEqual(_hour_epoch_for_interval_end(ts_2300), h_22)

        with tempfile.TemporaryDirectory() as tmp:
            comed = ComedTracker(
                store_path=Path(tmp) / "comed_prices.json",
                config_path=Path(tmp) / "comed_config.json",
            )
            comed.ingest_points(
                [
                    {"millisUTC": utc_ms(2026, 11, 27, 22, 0), "price": "-2.0"},
                    {"millisUTC": utc_ms(2026, 11, 27, 22, 5), "price": "2.0"},
                    {"millisUTC": utc_ms(2026, 11, 27, 22, 10), "price": "4.0"},
                ],
                [{"millisUTC": utc_ms(2026, 11, 27, 22, 10), "price": "3.0"}],
                fetched_at=datetime(2026, 11, 27, 22, 12, tzinfo=timezone.utc),
            )
            self.assertEqual(comed._hourly[h_21], -2.0)
            self.assertEqual(comed._hourly[h_22], 3.0)

    def test_live_charging_hourly_buckets_and_comed_cost_with_adder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_dir = Path(tmp)
            comed = ComedTracker(
                store_path=p_dir / "comed_prices.json",
                config_path=p_dir / "comed_config.json",
            )
            # Hour 05:00 UTC = 2.0 ¢/kWh; Hour 06:00 UTC = -1.0 ¢/kWh (negative overnight wind!)
            comed.ingest_points(
                [
                    {"millisUTC": utc_ms(2026, 11, 12, 5, 30), "price": "2.0"},
                    {"millisUTC": utc_ms(2026, 11, 12, 6, 0), "price": "2.0"},
                    {"millisUTC": utc_ms(2026, 11, 12, 6, 30), "price": "-1.0"},
                    {"millisUTC": utc_ms(2026, 11, 12, 7, 0), "price": "-1.0"},
                ]
            )

            tracker = ChargingTracker(
                store_path=p_dir / "charging_history.json",
                price_estimator=comed.price_session,
            )

            t = lambda h, m: datetime(2026, 11, 12, h, m, tzinfo=timezone.utc)
            tracker.on_fields(
                {"connectionState": "connected", "chargerState": "charging_active", "batteryLevel": 50.0},
                t(5, 0),
            )
            # 10 kWh delivered across 05:00..06:00 UTC (at 2.0 ¢/kWh = +20¢)
            tracker.on_fields({"totalChargedEnergy": 10.0, "batteryLevel": 58.0}, t(6, 0))
            # 20 kWh delivered across 06:00..07:00 UTC (at -1.0 ¢/kWh = -20¢) -> net supply = $0.00!
            tracker.on_fields(
                {
                    "totalChargedEnergy": 30.0,
                    "batteryLevel": 74.0,
                    "chargerState": "charging_complete",
                },
                t(7, 0),
            )
            self.assertIn("~$0.00 ComEd (0.0¢/kWh)", tracker.completion_note())

            # Add 6.5 ¢/kWh delivery adder -> 30 kWh * 6.5¢ = $1.95 all-in, $0.00 supply
            comed.update_config({"delivery_adder_cents_kwh": 6.5})
            tracker.on_fields({"connectionState": "disconnected"}, t(7, 5))

            self.assertEqual(len(tracker.sessions), 1)
            enriched = comed.enrich_session(tracker.sessions[0])
            self.assertEqual(enriched["cost_source"], "comed")
            self.assertEqual(enriched["cost"], 1.95)
            self.assertEqual(enriched["currency"], "USD")
            self.assertEqual(enriched["comed"]["pricing_basis"], "hourly_buckets")
            self.assertEqual(enriched["comed"]["supply_cost_usd"], 0.0)
            self.assertEqual(enriched["comed"]["delivery_cost_usd"], 1.95)
            self.assertEqual(enriched["comed"]["total_cost_usd"], 1.95)

    def test_public_dc_fast_charger_skips_comed_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_dir = Path(tmp)
            comed = ComedTracker(
                store_path=p_dir / "comed_prices.json",
                config_path=p_dir / "comed_config.json",
            )
            comed.ingest_points([{"millisUTC": utc_ms(2026, 11, 12, 18, 30), "price": "4.0"}])
            public_session = {
                "start_at": "2026-11-12T18:05:00+00:00",
                "end_at": "2026-11-12T18:40:00+00:00",
                "energy_kwh": 65.0,
                "cost": 23.40,
                "currency": "USD",
                "is_public": True,
                "charger_type": "DCFC",
            }
            enriched = comed.enrich_session(public_session)
            self.assertIsNone(enriched["comed"])
            self.assertEqual(enriched["cost"], 23.40)
            self.assertEqual(enriched["cost_source"], "rivian")

    def test_charging_endpoint_includes_comed_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_dir = Path(tmp)
            comed = ComedTracker(
                store_path=p_dir / "comed_prices.json",
                config_path=p_dir / "comed_config.json",
            )
            comed.ingest_points(
                [
                    {"millisUTC": utc_ms(2026, 11, 13, 5, 30), "price": "3.0"},
                    {"millisUTC": utc_ms(2026, 11, 13, 6, 30), "price": "3.0"},
                    {"millisUTC": utc_ms(2026, 11, 13, 7, 30), "price": "3.0"},
                ]
            )
            comed._last_fetch_mono = 1e12  # mark fresh so refresh() uses cache

            tracker = ChargingTracker(store_path=p_dir / "charging_history.json")
            tracker.sessions = [
                {
                    "start_at": "2026-11-13T00:10:00+00:00",
                    "end_at": "2026-11-13T12:53:00+00:00",
                    "plugged_minutes": 763,
                    "active_charging_minutes": 120,
                    "charge_started_at": "2026-11-13T05:00:00+00:00",
                    "charge_ended_at": "2026-11-13T07:00:00+00:00",
                    "energy_kwh": 20.0,
                    "energy_estimated": False,
                    "range_added_km": 110.0,
                    "start_soc_pct": 60.0,
                    "end_soc_pct": 80.0,
                    "target_soc_pct": 80,
                    "max_power_kw": 11.2,
                    "breakdown": None,
                    "hourly_kwh": None,
                    "cost": None,
                    "currency": None,
                    "fault": None,
                }
            ]

            mock_cloud = {
                "fetched_at": "2026-11-13T15:00:00+00:00",
                "vehicle": {"name": "R2", "model": "R2", "vin_last6": "016103"},
                "sessions": [],
                "cached": False,
                "cache_age_s": 0,
            }

            with (
                patch.object(main, "charging", tracker),
                patch.object(main, "comed", comed),
                patch.object(main.rivian, "get_charging_sessions", AsyncMock(return_value=mock_cloud)),
            ):
                res = asyncio.run(main.charging_history())
                self.assertEqual(res["summary"]["comed_priced_sessions"], 1)
                self.assertEqual(res["summary"]["comed_total_cost_usd"], 0.60)
                self.assertEqual(res["summary"]["total_cost_usd"], 0.60)
                self.assertEqual(res["sessions"][0]["cost_source"], "comed")
                self.assertEqual(res["sessions"][0]["cost"], 0.60)


if __name__ == "__main__":
    unittest.main()
