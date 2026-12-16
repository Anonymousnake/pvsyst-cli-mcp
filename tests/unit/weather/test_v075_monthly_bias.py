"""Explicit GHI targets through the public weather preparation and readback boundary."""
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.api import context, weather
from pvsyst_auto.contracts.weather import MonthlyGhiTarget
from pvsyst_auto.weather import _readback, preparation
from tests.unit.weather.test_weather import (
    _configure_cli, _subhourly_weather_text, native_weather_commands, weather_text,
)


class MonthlyBiasTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "Meteo" / "raw.csv"
        self.path.parent.mkdir()
        self.path.write_text(weather_text().replace("#Country;Test", "#Country;China"), encoding="utf8")
        self.cli = _configure_cli(self.root)
        self.params = dict(csv_name=self.path.name, year=2023, sit_name="New.SIT", met_name="New.MET",
                           country_code="CN", time_basis="local_standard_interval_start")
        self.spec = dict(kwh_m2=[40.0 + i / 10 for i in range(12)], source="Station normals")

    def prepare(self, **kwargs):
        return preparation.prepare_weather(self.cli, **{**self.params, **kwargs})

    def test_preview_thresholds_and_none(self):
        before = self.path.read_bytes()
        plain = self.prepare()
        self.assertEqual(plain, self.prepare(monthly_ghi_target=None))
        self.assertNotIn("monthly_ghi_calibration", plain)
        self.spec["kwh_m2"][:2] = [80, 10]
        preview = self.prepare(monthly_ghi_target=self.spec)
        self.assertEqual(preview["status"], "ready", preview["issues"])
        summary = preview["monthly_ghi_calibration"]
        self.assertEqual(summary["max_factor_warning"], 1.35)
        self.assertEqual([m["month"] for m in summary["months"] if m["flagged"]], [1, 2])
        self.assertEqual(len(summary["warnings"]), 2)
        self.assertAlmostEqual(summary["annual_factor"], sum(self.spec["kwh_m2"]) / (365 * 1.2))
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(any(Path(p).exists() for p in preview["artifacts"].values()))

    def test_reject_invalid(self):
        for bad in ([], [1] * 11, [1] * 13, [float("nan")] * 12, [0] * 12, [-1] * 12, [451] * 12):
            with self.subTest(bad=bad):
                self.assertEqual(self.prepare(monthly_ghi_target=dict(self.spec, kwh_m2=bad))["status"], "blocked")
        for source in ("", "   "):
            self.assertEqual(self.prepare(monthly_ghi_target=dict(self.spec, source=source))["status"], "blocked")
        self.path.write_text(self.path.read_text().replace("100.0;20;50.0", "0;20;0"))
        result = self.prepare(monthly_ghi_target=self.spec)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("observed GHI", str(result["issues"]))

    def test_leap_and_subhourly_interval_energy(self):
        for step, unit in ((60, "MJ/m2"), (30, "W/m2"), (15, "MJ/m2")):
            with self.subTest(step=step):
                self.path.write_text(_subhourly_weather_text(2024, step, unit))
                preview = self.prepare(year=2024, country_code="CH", step_minutes=step, monthly_ghi_target=self.spec)
                self.assertEqual(preview["status"], "ready", preview["issues"])
                self.assertEqual(preview["inspection"]["rows"], 8784 * 60 // step)
                feb = preview["monthly_ghi_calibration"]["months"][1]
                self.assertAlmostEqual(feb["observed_kwh_m2"], 29 * 8 * .4)
                self.assertAlmostEqual(feb["calibrated_kwh_m2"], 40.1)

    def test_real_flow_and_readback(self):
        before = self.path.read_bytes()
        with patch.object(context, "_cli", self.cli), patch.object(self.cli, "_run", side_effect=native_weather_commands()):
            result = weather.pvsyst_prepare_weather(**self.params, dry_run=False,
                                                    monthly_ghi_target=MonthlyGhiTarget(**self.spec))
        self.assertIn(result["status"], ("prepared", "needs_review"), result)
        self.assertTrue(result["source_preserved"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(result["source"]["sha256"], hashlib.sha256(before).hexdigest())
        artifacts = {k: Path(v) for k, v in result["artifacts"].items()}
        manifest = artifacts["manifest"]
        data = json.loads(manifest.read_text(encoding="utf8"))
        summary = data["monthly_ghi_calibration"]
        self.assertEqual(summary, result["monthly_ghi_calibration"])
        self.assertEqual(summary["source"], self.spec["source"])
        self.assertNotEqual(artifacts["normalized_csv"], self.path)
        with artifacts["normalized_csv"].open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 8760)
        totals = [0.] * 12
        native = []
        header = ["Date", "GlobHor", "DiffHor", "T_Amb"]
        for row, raw in zip(rows, preparation.normalized_rows(self.path, result["inspection"]), strict=True):
            stamp = datetime.fromisoformat(row["Date"])
            ghi, dhi, temp = (float(row[k]) for k in ("GHI", "DHI", "Tamb"))
            self.assertEqual((stamp, temp), (raw[0], raw[3]))
            factor = summary["months"][stamp.month - 1]["scale_factor"]
            self.assertAlmostEqual(ghi, raw[1] * factor)
            self.assertAlmostEqual(dhi, raw[2] * factor)
            totals[stamp.month - 1] += ghi / 1000
            native.append((header, [stamp, ghi, dhi, temp]))
        with artifacts["monthly_csv"].open() as stream:
            monthly = list(csv.reader(stream, delimiter=";"))[2:]
        for total, target, record in zip(totals, self.spec["kwh_m2"], monthly, strict=True):
            self.assertAlmostEqual(total, target)
            self.assertAlmostEqual(float(record[0]), target)
            self.assertAlmostEqual(float(record[2]), target / 2)
        args = (self.root, manifest.name, 2023, "New.SIT", "New.MET")
        _, report, _ = preparation.load_weather_manifest(*args)
        units = dict(GlobHor="W/m2", DiffHor="W/m2", T_Amb="degC")
        with patch.object(_readback, "iter_result_csv", return_value=native), \
                patch.object(_readback, "result_units", return_value=units):
            check = preparation.compare_native_weather(None, self.path, report)
            self.assertEqual(check["simulation_readback_status"], "matched")
            del report["monthly_ghi_calibration"]
            with self.assertRaisesRegex(ValueError, "differs from source normalization"):
                preparation.compare_native_weather(None, self.path, report)
        summary["months"][1]["scale_factor"] = 999
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "calibration"):
            preparation.load_weather_manifest(*args)
        del data["monthly_ghi_calibration"]
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "monthly GlobalH"):
            preparation.load_weather_manifest(*args)
