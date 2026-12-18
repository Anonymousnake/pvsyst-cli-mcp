"""Offline monthly GHI calibration at shared and single-project workflow boundaries."""
import csv
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto.contracts.weather import MonthlyGhiTarget
from pvsyst_auto.weather.preparation import prepare_weather
from pvsyst_auto.weather.shared import prepare_shared_weather
from pvsyst_auto.workflows import design
from tests.unit.weather.test_weather import _configure_cli, native_weather_commands, weather_text
from tests.unit.workflows import test_design_flow as fixtures


TARGET = {"source": "Independent station normals", "kwh_m2": [80.0 + i for i in range(12)]}
SUMMARY = {"source": TARGET["source"], "warnings": ["Month 1: GHI scale factor outside range"]}
WARNING = SUMMARY["warnings"][0]


def weather_request(mode, **extra):
    data = {"mode": mode, "monthly_ghi_target": TARGET}
    if mode == "csv":
        data.update(csv_name="raw.csv", country_code="CN", time_basis=design.TIME_BASIS)
    elif mode in ("existing", "synthetic_from_site"):
        data["sit_name"] = "Plant.SIT"
        if mode == "existing":
            data["met_name"] = "Plant.MET"
    else:
        data["location_id"] = 1
    return {**data, **extra}


def shared(cli, weather, **kwargs):
    return prepare_shared_weather(cli, weather=weather, project_prefix="Plant", year=2023, **kwargs)


class SharedWeatherBiasTests(unittest.TestCase):
    def test_all_eligible_modes_forward_only_to_preparation(self):
        for mode in ("csv", "open_meteo", "pvgis_tmy", "nasa_power"):
            with self.subTest(mode=mode):
                req = weather_request(mode, monthly_ghi_target=MonthlyGhiTarget(**TARGET))
                acquire = Mock(return_value={"status": "prepared", "warnings": ["download warning"],
                                            "created_files": {"csv": {"name": "downloaded.csv"}}})
                prepare = Mock(return_value={"status": "needs_review", "warnings": [WARNING],
                                            "artifacts": {"manifest": "Plant_weather.json"},
                                            "monthly_ghi_calibration": SUMMARY})
                ref, warnings, artifacts = shared(Mock(), req, acquire=acquire, prepare=prepare)
                self.assertEqual(ref["mode"], "existing")
                self.assertNotIn("monthly_ghi_target", ref)
                self.assertEqual(ref["weather_manifest_name"], "Plant_weather.json")
                self.assertEqual(artifacts["monthly_ghi_calibration"], SUMMARY)
                self.assertIn(WARNING, warnings)
                self.assertEqual(prepare.call_args.kwargs["monthly_ghi_target"], TARGET)
                if mode == "csv":
                    acquire.assert_not_called()
                    self.assertEqual(prepare.call_args.kwargs["csv_name"], "raw.csv")
                else:
                    self.assertNotIn("monthly_ghi_target", acquire.call_args.kwargs)
                    self.assertEqual(prepare.call_args.kwargs["csv_name"], "downloaded.csv")
                    self.assertIn("download warning", warnings)

    def test_absent_target_keeps_old_prepare_signature(self):
        prepare = Mock(return_value={"status": "prepared"})
        _, _, artifacts = shared(Mock(), weather_request("csv", monthly_ghi_target=None), prepare=prepare)
        self.assertNotIn("monthly_ghi_target", prepare.call_args.kwargs)
        self.assertNotIn("monthly_ghi_calibration", artifacts)

    def test_reject_before_reusing_or_acquiring(self):
        prepare, acquire = Mock(), Mock()
        for mode in ("existing", "synthetic_from_site"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, r"\.MET or synthetic"):
                shared(Mock(), weather_request(mode), acquire=acquire, prepare=prepare)
        for months in ([1.0] * 11, [1.0] * 11 + [0.0]):
            with self.subTest(months=months), self.assertRaisesRegex(ValueError, "weather.monthly_ghi_target"):
                shared(Mock(), weather_request("open_meteo", monthly_ghi_target={**TARGET, "kwh_m2": months}),
                       acquire=acquire, prepare=prepare)
        acquire.assert_not_called()
        prepare.assert_not_called()

    def test_prepared_hourly_rows_match_targets_without_rewriting_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "Meteo" / "raw.csv"
            source.parent.mkdir()
            source.write_text(weather_text().replace("#Country;Test", "#Country;China"), encoding="utf8")
            original = source.read_bytes()
            cli = _configure_cli(root)
            with patch.object(cli, "_run", side_effect=native_weather_commands()):
                ref, warnings, artifacts = shared(cli, weather_request("csv"))
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(ref["mode"], "existing")
            summary = artifacts["monthly_ghi_calibration"]
            self.assertTrue(summary["warnings"])
            self.assertTrue(set(summary["warnings"]) <= set(warnings))
            normalized = Path(artifacts["prepare"]["normalized_csv"])
            self.assertNotEqual(normalized, source)
            totals = [0.] * 12
            with normalized.open(newline="", encoding="utf8") as stream:
                for row in csv.DictReader(stream):
                    month = datetime.fromisoformat(row["Date"]).month
                    totals[month - 1] += float(row["GHI"]) / 1000
            for got, target in zip(totals, TARGET["kwh_m2"], strict=True):
                self.assertAlmostEqual(got, target)


class DesignWeatherBiasTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name) / design.EXPECTED_WORKSPACE_BASENAME
        self.workspace.mkdir()
        self.store = fixtures.FakeStore(self.workspace)
        self.cli = fixtures.FakeCLI(self.workspace)

    def test_csv_dry_and_live_forward_target_and_preserve_evidence(self):
        snapshot = lambda: sorted(self.workspace.rglob("*"))
        for dry in (True, False):
            with self.subTest(dry=dry):
                prep = {"status": "ready" if dry else "prepared", "monthly_ghi_calibration": SUMMARY,
                        "warnings": [WARNING], "issues": [], "artifacts": {}}
                before = snapshot()
                with patch.object(design, "prepare_weather", return_value=prep) as prepare, \
                        patch.object(design, "discover_design_inputs", side_effect=fixtures.discovery_ready), \
                        patch.object(design, "simulate_template", return_value=fixtures.simulation()) as simulate:
                    result = design.simulate_design(self.cli, self.store, dry_run=dry,
                                                    spec=fixtures.spec(weather=weather_request("csv")))
                self.assertEqual(result["status"], "ready_for_weather" if dry else "completed", result["issues"])
                self.assertEqual(prepare.call_args.kwargs["dry_run"], dry)
                self.assertEqual(prepare.call_args.kwargs["monthly_ghi_target"], TARGET)
                self.assertEqual(result["preview"]["prepare"]["monthly_ghi_calibration"], SUMMARY)
                self.assertEqual(result["design_evidence"]["monthly_ghi_calibration"], SUMMARY)
                self.assertIn(WARNING, result["warnings"])
                if dry:
                    simulate.assert_not_called()
                    self.assertEqual(snapshot(), before)
                else:
                    self.assertEqual(simulate.call_args.kwargs["design_evidence"]["monthly_ghi_calibration"], SUMMARY)

    def test_remote_execution_calibrates_only_the_downloaded_csv(self):
        for mode in ("open_meteo", "pvgis_tmy", "nasa_power"):
            with self.subTest(mode=mode):
                acquired = {"status": "prepared", "location": {"country_code": "CN"},
                            "created_files": {"csv": {"name": "local_copy.csv"}}}
                prepared = {"status": "prepared", "artifacts": {}, "monthly_ghi_calibration": SUMMARY}
                with patch.object(design, "download_weather", side_effect=[{"status": "ready"}, acquired]) as dl, \
                        patch.object(design, "prepare_weather", return_value=prepared) as prep, \
                        patch.object(design, "discover_design_inputs", side_effect=fixtures.discovery_ready), \
                        patch.object(design, "simulate_template", return_value=fixtures.simulation()):
                    result = design.simulate_design(self.cli, self.store, dry_run=False,
                                                    spec=fixtures.spec(weather=weather_request(mode)))
                self.assertEqual(result["status"], "completed", result["issues"])
                self.assertEqual([c.kwargs["dry_run"] for c in dl.call_args_list], [True, False])
                self.assertTrue(all("monthly_ghi_target" not in c.kwargs for c in dl.call_args_list))
                self.assertEqual(prep.call_args.kwargs["monthly_ghi_target"], TARGET)
                self.assertEqual(prep.call_args.kwargs["csv_name"], "local_copy.csv")
                self.assertEqual(result["design_evidence"]["monthly_ghi_calibration"], SUMMARY)

    def test_real_csv_preview_computes_summary_without_writing(self):
        source = self.workspace / "Meteo" / "raw.csv"
        source.parent.mkdir()
        source.write_text(weather_text().replace("#Country;Test", "#Country;China"), encoding="utf8")
        original = source.read_bytes()
        before = set(self.workspace.rglob("*"))
        weather_cli = _configure_cli(self.workspace)
        with patch.object(design, "discover_design_inputs", side_effect=fixtures.discovery_ready), \
                patch.object(design, "prepare_weather", side_effect=lambda cli, **kw: prepare_weather(weather_cli, **kw)):
            result = design.simulate_design(self.cli, self.store, dry_run=True,
                                            spec=fixtures.spec(year=2023, weather=weather_request("csv")))
        self.assertEqual(result["status"], "ready_for_weather", result["issues"])
        summary = result["preview"]["prepare"]["monthly_ghi_calibration"]
        self.assertEqual([m["target_kwh_m2"] for m in summary["months"]], TARGET["kwh_m2"])
        self.assertEqual(result["design_evidence"]["monthly_ghi_calibration"], summary)
        self.assertEqual(set(self.workspace.rglob("*")), before)
        self.assertEqual(source.read_bytes(), original)

    def test_invalid_shapes_and_incompatible_modes_block_before_native_calls(self):
        cases = [weather_request(mode) for mode in ("existing", "synthetic_from_site")]
        cases += [weather_request(mode, monthly_ghi_target={**TARGET, "kwh_m2": months})
                  for mode in ("csv", "open_meteo", "pvgis_tmy", "nasa_power")
                  for months in ([2.0] * 11, [2.0] * 11 + [0])]
        with patch.object(design, "prepare_weather") as prepare, patch.object(design, "download_weather") as download:
            for weather in cases:
                with self.subTest(weather=weather):
                    result = design.simulate_design(self.cli, self.store, spec=fixtures.spec(weather=weather))
                    self.assertEqual((result["status"], result["stage"]), ("blocked", "spec"))
                    self.assertIn("weather.monthly_ghi_target", [issue["field"] for issue in result["issues"]])
        prepare.assert_not_called()
        download.assert_not_called()
