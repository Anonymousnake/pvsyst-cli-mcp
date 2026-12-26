"""Field validation uses the native simulation calendar and only complete interval pairs."""
from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from pvsyst_auto.api.results import MeterComparisonRequest
from pvsyst_auto.engineering._meter_field_validation import field_validation
from pvsyst_auto.engineering.meter_comparison import compare_meter


PROJECT = {"kind": "project", "id": "plant"}
EVIDENCE = {"meter_boundary": "grid_ac", "weather_source": "measured", "weather_year": 2025,
            "outages": "none", "curtailment": "none"}
QUALITY = {"quality_column": "state", "invalid_quality_values": ["bad"]}


class MeterFieldValidationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sim = Path(temp.name) / "native.csv"
        self.meter = Path(temp.name) / "readings.csv"

    def write_year(self, year=2025, *, simulated=11, measured=10, meter_step=60, meter_shift=0):
        first = datetime(year, 1, 1)
        minutes = (datetime(year + 1, 1, 1) - first).days * 1440
        with self.sim.open("w", encoding="utf-8") as native:
            native.write("Simulation:;Hourly values\ndate;E_Grid;EOutInv\n;kW;kW\n")
            for minute in range(0, minutes, 60):
                stamp = first + timedelta(minutes=minute)
                native.write(f"{stamp:%d/%m/%y %H:%M};{simulated};{simulated}\n")
        with self.meter.open("w", encoding="utf-8") as readings:
            readings.write("time,value,state\n")
            for minute in range(0, minutes, meter_step):
                stamp = first + timedelta(minutes=minute + meter_shift)
                readings.write(f"{stamp.isoformat(timespec='minutes')}Z,{measured},good\n")

    def request(self, **settings):
        defaults = dict(csv_name=self.meter.name, boundary="grid_ac", timestamp_column="time", value_column="value",
                        unit="kWh", step_minutes=60, timestamp_label="start", timezone="UTC", simulation_timezone="UTC",
                        simulation_scope=PROJECT, meter_scope=PROJECT, field_evidence=EVIDENCE)
        return MeterComparisonRequest(**{**defaults, **settings})

    def compare(self, *, checked_coverage=None, **settings):
        request = self.request(**settings)
        result = compare_meter(self.sim, self.meter, "Results", request, checked_coverage=checked_coverage)
        validation = result["field_validation"]
        self.assertIs(result["field_validation_eligible"], validation["status"] == "assessed")
        for key in ("paired_intervals", "expected_intervals"):
            self.assertEqual(sum(row[key] for row in validation["monthly"]), result[key])
        self.assertAlmostEqual(validation["valid_coverage_pct"], result["coverage_fraction"] * 100)
        return result

    def test_leap_year_half_hour_offset_end_labels_and_power_integration(self):
        self.write_year(2024, meter_step=30, meter_shift=30 - 330)
        result = self.compare(simulation_timezone="UTC+05:30", step_minutes=30, timestamp_label="end", unit="kW",
                              field_evidence={**EVIDENCE, "weather_year": 2024})
        self.assertEqual(result["evidence_tier"], "declared_scope_comparison")
        self.assertTrue(result["simulation"]["annual_complete"])
        self.assertEqual(result["first_paired_start_utc"], "2023-12-31T18:30+00:00")
        self.assertEqual(result["metrics"]["meter_kwh"], 87840)
        validation = result["field_validation"]
        self.assertEqual((validation["status"], validation["reasons"]), ("assessed", []))
        self.assertEqual(validation["valid_coverage_pct"], 100)
        self.assertAlmostEqual(validation["annual_signed_bias_pct"], 10)
        self.assertEqual([row["month"] for row in validation["monthly"]], [f"2024-{month:02}" for month in range(1, 13)])
        self.assertEqual(validation["monthly"][1], {"month": "2024-02", "paired_intervals": 696,
                                                   "expected_intervals": 696, "signed_bias_pct": 10, "nrmse_pct": 10})

    def test_whole_export_negative_bias_and_branch_guard(self):
        self.write_year(simulated=8)
        branch = {"kind": "ac_meter", "id": "M1"}
        checked = {"status": "verified_export_coverage", "boundary": "inverter_ac", **branch}
        options = dict(boundary="inverter_ac", field_evidence={**EVIDENCE, "meter_boundary": "inverter_ac"})
        result = self.compare(**options, checked_coverage=checked, simulation_scope=None, meter_scope=None)
        self.assertEqual(result["physical_coverage"], checked)
        self.assertTrue(result["field_validation_eligible"])
        self.assertAlmostEqual(result["field_validation"]["annual_signed_bias_pct"], -20)
        self.assertAlmostEqual(result["field_validation"]["monthly"][0]["nrmse_pct"], 20)
        for native in (PROJECT, branch, None):
            with self.subTest(native=native), self.assertRaisesRegex(ValueError, "verified export"):
                self.compare(**options, simulation_scope=native, meter_scope=branch)
        with self.assertRaisesRegex(ValueError, "boundary"):
            self.compare(checked_coverage=checked, simulation_scope=branch, meter_scope=branch)
        with self.assertRaisesRegex(ValueError, "scope"):
            self.compare(**options, checked_coverage={**checked, "id": "M2"}, simulation_scope=branch, meter_scope=branch)

    def test_full_year_missing_or_conflicting_evidence_is_descriptive(self):
        self.write_year()
        raw = self.compare(simulation_scope=None, meter_scope=None)
        self.assertEqual(raw["evidence_tier"], "statistical_only_unverified_scope")
        self.assertIn("Statistical comparison only: physical meter scope not declared; field accuracy not assessed",
                      raw["field_validation"]["reasons"])
        for settings in ({"meter_scope": {**PROJECT, "id": "other"}}, {"simulation_scope": None}):
            with self.subTest(settings=settings):
                result = self.compare(**settings)
                self.assertEqual(result["field_validation"]["status"], "descriptive_only")
                self.assertIn("mismatch", " ".join(result["field_validation"]["reasons"]))
                self.assertAlmostEqual(result["metrics"]["bias_kwh"], 1)
        result = self.compare(field_evidence=None)
        validation = result["field_validation"]
        self.assertEqual(validation["status"], "descriptive_only")
        self.assertIn("boundary", " ".join(validation["reasons"]))
        self.assertAlmostEqual(result["metrics"]["bias_kwh"], 1)
        for key, value, reason in (("meter_boundary", "building", "boundary"), ("meter_boundary", "inverter_ac", "boundary"),
                                   ("weather_source", "typical", "measured"), ("weather_source", "reanalysis", "measured"),
                                   ("weather_year", 2024, "weather year"), ("outages", "unknown", "outages"),
                                   ("curtailment", "unknown", "curtailment"), ("outages", "excluded", "quality")):
            with self.subTest(field=key, value=value):
                evidence = self.request(field_evidence={**EVIDENCE, key: value}).field_evidence
                decision = field_validation(result, evidence, 2025, validation["monthly"])
                self.assertEqual(decision["status"], "descriptive_only")
                self.assertIn(reason, " ".join(decision["reasons"]))

    def test_exclusions_require_observed_quality_flags_not_unexplained_gaps(self):
        self.write_year()
        options = dict(**QUALITY, field_evidence={**EVIDENCE, "outages": "excluded", "curtailment": "included"})
        text = self.meter.read_text(encoding="utf-8")
        self.assertFalse(self.compare(**options)["field_validation_eligible"])
        screened = text.replace(",good", ",bad", 1)
        self.meter.write_text(screened, encoding="utf-8")
        result = self.compare(**options)
        self.assertTrue(result["field_validation_eligible"])
        self.assertEqual(result["meter"]["excluded_samples_by_reason"], {"invalid_quality_value": 1})
        self.assertAlmostEqual(result["field_validation"]["valid_coverage_pct"], 8759 / 8760 * 100)
        self.assertEqual(result["field_validation"]["monthly"][0]["paired_intervals"], 743)
        self.assertFalse(self.compare(**QUALITY)["field_validation_eligible"])
        self.meter.write_text(text.replace(",good", ",bad", 31 * 24), encoding="utf-8")
        self.assertFalse(self.compare(**options)["field_validation_eligible"])
        for replacement in ("", "2025-01-01T01:00Z,,good\n", "2025-01-01T01:00Z,10,\n"):
            with self.subTest(replacement=replacement):
                self.meter.write_text(screened.replace("2025-01-01T01:00Z,10,good\n", replacement), encoding="utf-8")
                validation = self.compare(**options)["field_validation"]
                self.assertEqual(validation["status"], "descriptive_only")
                self.assertIsNone(validation["annual_signed_bias_pct"])
                self.assertIn("gaps", " ".join(validation["reasons"]))

    def test_zero_reference_and_incomplete_simulation_are_not_annual_evidence(self):
        self.write_year(measured=0)
        validation = self.compare()["field_validation"]
        self.assertEqual(validation["status"], "descriptive_only")
        self.assertIsNone(validation["annual_signed_bias_pct"])
        self.assertIsNone(validation["monthly"][0]["nrmse_pct"])
        self.assertIsNone(validation["monthly"][0]["signed_bias_pct"])
        self.write_year()
        native = self.sim.read_text(encoding="utf-8").replace("02/02/25 01:00;11;11\n", "")
        self.sim.write_text(native, encoding="utf-8")
        result = self.compare()
        self.assertFalse(result["simulation"]["annual_complete"])
        self.assertFalse(result["field_validation_eligible"])
        self.assertIsNone(result["field_validation"]["annual_signed_bias_pct"])
        self.assertEqual(result["field_validation"]["monthly"][1]["paired_intervals"], 671)

    def test_partial_window_bias_rmse_and_empty_month_follow_local_calendar(self):
        self.sim.write_text("date;E_Grid\n;kW\n31/01/24 22:00;13\n31/01/24 23:00;9\n01/03/24 00:00;8\n", encoding="utf-8")
        self.meter.write_text("time,value\n2024-02-01T01:30Z,10\n2024-02-01T02:30Z,10\n2024-03-01T03:30Z,10\n",
                              encoding="utf-8")
        result = self.compare(simulation_timezone="UTC-03:30", field_evidence={**EVIDENCE, "weather_year": 2024})
        validation = result["field_validation"]
        self.assertEqual(validation["status"], "descriptive_only")
        self.assertIsNone(validation["annual_signed_bias_pct"])
        january, february, march = validation["monthly"]
        self.assertEqual((january["month"], january["signed_bias_pct"]), ("2024-01", 10))
        self.assertAlmostEqual(january["nrmse_pct"], math.sqrt(5) * 10)
        self.assertEqual(february, {"month": "2024-02", "paired_intervals": 0, "expected_intervals": 696,
                                    "signed_bias_pct": None, "nrmse_pct": None})
        self.assertAlmostEqual(march["signed_bias_pct"], -20)

    def test_complete_subhourly_file_is_not_a_complete_calendar_year(self):
        self.sim.write_text("date;E_Grid\n;kW\n01/01/25 00:00;8\n01/01/25 00:30;12\n", encoding="utf-8")
        self.meter.write_text("time,value\n2025-01-01T00:15Z,2\n2025-01-01T00:30Z,2\n"
                              "2025-01-01T00:45Z,3\n2025-01-01T01:00Z,2\n", encoding="utf-8")
        result = self.compare(simulation_step_minutes=30, interval_minutes=30, step_minutes=15, timestamp_label="end")
        self.assertTrue(result["simulation"]["file_complete"])
        self.assertEqual(result["field_validation"]["status"], "descriptive_only")
        self.assertIsNone(result["field_validation"]["annual_signed_bias_pct"])
        january, = result["field_validation"]["monthly"]
        self.assertEqual(january["expected_intervals"], 2)
        self.assertAlmostEqual(january["signed_bias_pct"], 100 / 9)
        self.assertAlmostEqual(january["nrmse_pct"], math.sqrt(0.5) / 4.5 * 100)

    def test_no_pairs_or_wrong_year_and_invalid_grids(self):
        self.sim.write_text("date;E_Grid\n;kW\n01/01/25 00:00;1\n", encoding="utf-8")
        for row in ("", "2024-01-01T00:00Z,1", "2025-01-01T00:00Z,NaN"):
            with self.subTest(row=row):
                self.meter.write_text(f"time,value\n{row}\n", encoding="utf-8")
                result = self.compare()
                self.assertEqual(result["status"], "no_complete_pairs")
                self.assertEqual(result["field_validation"]["status"], "not_assessed")
                self.assertEqual(result["field_validation"]["valid_coverage_pct"], 0)
                self.assertIsNone(result["metrics"]["bias_kwh"])
        for stamp, reason in (("2025-01-01T00:30Z", "grid"), ("2025-01-01T00:00+01:00", "offset")):
            with self.subTest(stamp=stamp), self.assertRaisesRegex(ValueError, reason):
                self.meter.write_text(f"time,value\n{stamp},1\n", encoding="utf-8")
                self.compare()
