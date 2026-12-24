"""Signed paired coverage, explicit quality screening and independent evidence gates."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.api.results import MeterComparisonRequest
from pvsyst_auto.api.runtime import ServerConfig
from pvsyst_auto.engineering._meter_field_validation import field_validation
from pvsyst_auto.engineering.meter_comparison import compare_meter
from pvsyst_auto.workflows._report_meter import _report_rows, build_meter_report_bundle


SCOPE = dict(kind="project", id="site")
EVIDENCE = dict(meter_boundary="grid_ac", weather_year=2023, weather_source="measured",
                outages="excluded", curtailment="included")


class MeterCoverage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.simulation = self.workspace / "Results" / "sim.csv"
        self.meter = self.workspace / "UserData" / "signed.csv"
        self.simulation.parent.mkdir()
        self.meter.parent.mkdir()
        self.stamps = [datetime(2023, 1, 1) + timedelta(hours=index) for index in range(8760)]
        rows = ["date;E_Grid", ";kW"]
        rows.extend(f"{stamp:%d/%m/%y %H:%M};{11 if stamp.hour >= 12 else -1}" for stamp in self.stamps)
        self.simulation.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def readings(self, changes, duplicate=False):
        rows = ["timestamp,energy,state", "2022-12-31T23:00Z,,0"]
        for index, stamp in enumerate(self.stamps):
            cells = changes.get(index, "10,1" if stamp.hour >= 12 else "-1,1")
            if cells is not None:
                rows.append(f"{stamp.isoformat()}Z,{cells}")
                if index == 0 and duplicate:
                    rows.append(rows[-1])
        self.meter.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def request(self, **changes):
        args = dict(csv_name=self.meter.name, folder="UserData", boundary="grid_ac", timestamp_column="timestamp",
                    value_column="energy", unit="kWh", step_minutes=60, timestamp_label="start", timezone="UTC",
                    simulation_timezone="UTC", simulation_scope=SCOPE, meter_scope=SCOPE, quality_column="state",
                    invalid_quality_values=[0], field_evidence=EVIDENCE)
        return MeterComparisonRequest(**{**args, **changes})

    def compare(self, **changes):
        return compare_meter(self.simulation, self.meter, "Results", self.request(**changes))

    def report(self, result):
        bundle = build_meter_report_bundle(meter_comparison=result)
        panel = bundle.comparison
        validation = result["field_validation"]
        self.assertEqual(panel.status, validation["status"])
        self.assertEqual(panel.field_validation["reasons"], validation["reasons"])
        self.assertEqual(panel.field_validation["annual_signed_bias_pct"], validation["annual_signed_bias_pct"])
        self.assertEqual(panel.matched_intervals, result["paired_intervals"])
        self.assertEqual(panel.excluded_intervals, result["excluded_intervals"])
        self.assertAlmostEqual(panel.coverage_pct, validation["valid_coverage_pct"])
        self.assertTrue(set(result["warnings"]).issubset(panel.warnings))
        rows = list(_report_rows(bundle, "en"))
        self.assertIn(["Excluded intervals", result["excluded_intervals"]], rows)
        self.assertTrue(any(result["warnings"][0] in row for row in rows))

    def test_screened_blanks_match_public_json_and_report(self):
        stub = self.workspace / "PVsystCLI.exe"
        stub.touch()
        server = create_mcp_server(config=ServerConfig(cli_path=stub, workspace=self.workspace))
        for count in (163, 48):
            with self.subTest(count=count):
                self.readings(dict.fromkeys(range(count), ",0"), duplicate=True)
                response = asyncio.run(server.call_tool("pvsyst_read_results", dict(
                    csv_name=self.simulation.name, meter_comparison=self.request().model_dump(exclude_none=True))))
                blocks = response[0] if isinstance(response, tuple) else getattr(response, "content", response)
                result = json.loads("".join(block.text for block in blocks))["meter_comparison"]
                self.assertEqual(result["field_validation"], self.compare()["field_validation"])
                self.assertEqual(result["meter"]["excluded_samples_by_reason"], {"invalid_quality_value": count})
                self.assertEqual(result["meter"]["missing_samples"], 0)
                self.assertEqual(result["paired_intervals"], 8760 - count)
                self.assertEqual(result["excluded_intervals"], count)
                self.assertTrue(result["field_validation_eligible"])
                daylight = sum(stamp.hour >= 12 for stamp in self.stamps[count:])
                measured = 10 * daylight - (8760 - count - daylight)
                self.assertEqual(result["metrics"]["meter_kwh"], measured)
                self.assertAlmostEqual(result["field_validation"]["annual_signed_bias_pct"], 100 * daylight / measured)
                self.report(result)

    def test_range_priority_zero_is_not_implicitly_bad_and_malformed_is_not_screened(self):
        self.readings({0: ",0", 1: ",3", 2: "0,1", 3: "bad,0", 4: ",1", 5: "10,err"})
        result = self.compare(invalid_quality_values=[], quality_min=1, quality_max=2)
        self.assertEqual(result["meter"]["excluded_samples_by_reason"], dict(quality_below_min=1, quality_above_max=1,
                         non_numeric_value=1, missing_value=1, non_numeric_quality=1))
        self.assertEqual(result["paired_intervals"], 8755)
        self.assertIsNone(result["field_validation"]["annual_signed_bias_pct"])
        self.readings({0: "0,0", 1: ",0"})
        result = self.compare(invalid_quality_values=[9])
        self.assertEqual(result["meter"]["excluded_samples_by_reason"], {"missing_value": 1})
        self.assertIn("actual in-window", " ".join(result["field_validation"]["reasons"]))

    def test_missing_and_mixed_gaps_are_not_explained_by_quality(self):
        for changes in ({0: None}, {0: None, 1: ",0"}, {0: ",0", 1: ",1"}):
            with self.subTest(changes=changes):
                self.readings(changes)
                result = self.compare()
                self.assertEqual(result["meter"]["missing_samples"], int(changes[0] is None))
                self.assertEqual(result["excluded_intervals"], len(changes))
                self.assertFalse(result["field_validation_eligible"])
                self.assertIn("gaps beyond", " ".join(result["field_validation"]["reasons"]))
                self.assertIsNone(result["field_validation"]["annual_signed_bias_pct"])
                self.report(result)

    def test_explanation_is_independent_of_event_weather_and_scope_evidence(self):
        self.readings({0: ",0", 1: "1,0"})
        for evidence, reason in ((None, "Disclose"), (dict(EVIDENCE, outages="none"), "quality-screened"),
                                 (dict(EVIDENCE, curtailment="unknown"), "curtailment"),
                                 (dict(EVIDENCE, weather_source="typical"), "measured"),
                                 (dict(EVIDENCE, weather_year=2022), "weather year"),
                                 (dict(EVIDENCE, meter_boundary="building"), "boundary")):
            with self.subTest(reason=reason):
                result = self.compare(field_evidence=evidence)
                validation = result["field_validation"]
                self.assertEqual(validation["status"], "descriptive_only")
                self.assertIn(reason, " ".join(validation["reasons"]))
                self.assertNotIn("gaps beyond", " ".join(validation["reasons"]))
                self.assertIsNotNone(validation["annual_signed_bias_pct"])
                self.report(result)
        result = self.compare(simulation_scope=None, meter_scope=None)
        self.assertFalse(result["field_validation_eligible"])
        self.assertIn("physical meter scope", " ".join(result["field_validation"]["reasons"]))
        self.report(result)

    def test_quality_note_preserves_existing_warnings_without_approving_events(self):
        self.readings({0: ",0"})
        result = self.compare(field_evidence=None)
        self.assertFalse(result["field_validation_eligible"])
        note, = result["warnings"]
        result["warnings"] = ["Independent warning"]
        for _ in range(2):
            validation = field_validation(result, None, 2023, result["field_validation"]["monthly"])
            self.assertEqual(validation["status"], "descriptive_only")
            self.assertIn("Disclose the treatment of outages", validation["reasons"])
            self.assertIn("Disclose the treatment of curtailment", validation["reasons"])
            self.assertEqual(result["warnings"], ["Independent warning", note])
