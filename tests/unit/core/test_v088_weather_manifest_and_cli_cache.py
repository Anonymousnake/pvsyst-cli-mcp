"""Offline weather handoff, native query caching, and verified output contracts."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.api import weather
from pvsyst_auto.native.cli import PVsystCLI, PVsystError


def output(text, rc=0):
    return subprocess.CompletedProcess([], rc, text, "")


class QueryCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.binary = self.root / "stub.exe"
        self.binary.write_bytes(b"fixture")
        self.cli = PVsystCLI(self.binary, self.root, max_transient_retries=0)

    def test_version_hit_mtime_size_missing_refresh_and_failure(self):
        replies = [output(str(i)) for i in range(5)] + [output("", 1), output("retry")]
        with patch.object(self.cli, "_run", side_effect=replies) as run:
            self.assertEqual(self.cli.version(), "0")
            self.assertEqual(self.cli.version(), "0")
            st = self.binary.stat()
            os.utime(self.binary, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            self.assertEqual(self.cli.version(), "1")
            st = self.binary.stat()
            self.binary.write_bytes(b"different size")
            os.utime(self.binary, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(self.cli.version(), "2")
            self.binary.unlink()
            self.assertEqual(self.cli.version(), "3")
            self.assertEqual(self.cli.version(), "3")
            self.assertEqual(self.cli.version(refresh=True), "4")
            with self.assertRaises(PVsystError):
                self.cli.version(refresh=True)
            self.assertEqual(self.cli.version(), "retry")
            self.assertEqual(run.call_count, 7)

    def test_license_ttl_copies_refresh_and_no_failure_cache(self):
        clock = [100.]
        queries = [output("Status: FIRST"), output("Status: SECOND"), output("Status: THIRD"),
                   output("unrecognized"), output("Status: FOURTH")]
        with patch("pvsyst_auto.native.cli.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.cli, "_run", side_effect=queries) as run:
            self.cli.license_info()["status"] = "mutated"
            clock[0] += 299
            self.assertEqual(self.cli.license_info()["status"], "FIRST")
            clock[0] += 1
            self.assertEqual(self.cli.license_info()["status"], "SECOND")
            self.assertEqual(self.cli.license_info(refresh=True)["status"], "THIRD")
            with self.assertRaises(PVsystError):
                self.cli.license_info(refresh=True)
            self.assertEqual(self.cli.license_info()["status"], "FOURTH")
            self.assertEqual(run.call_count, 5)

    def test_change_refreshes_and_failed_change_drops_old_state(self):
        with patch.object(self.cli, "_run", side_effect=[
                output("Status: BEFORE"), output("ok"), output("Status: AFTER"),
                output("failed", 1), output("Status: RETRIED")]) as run:
            self.assertEqual(self.cli.license_info()["status"], "BEFORE")
            changed = self.cli.license_sync(confirm=True)
            self.assertEqual(changed["license"], {"status": "AFTER"})
            self.assertEqual(self.cli.license_info()["status"], "AFTER")
            with self.assertRaises(PVsystError):
                self.cli.license_sync(confirm=True)
            self.assertEqual(self.cli.license_info()["status"], "RETRIED")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             ["lic-info", "lic-sync", "lic-info", "lic-sync", "lic-info"])


class ReceiptTests(unittest.TestCase):
    def test_planned_and_written_weather_manifest_names_match(self):
        from tests.unit.weather.test_weather import _configure_cli, native_weather_commands, weather_text

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for folder in ("Meteo", "Sites", "Results"):
                (root / folder).mkdir()
            cli = _configure_cli(root)
            (root / "Meteo" / "raw.csv").write_text(
                weather_text(year=2020).replace("#Country;Test", "#Country;China"), encoding="utf-8-sig")

            def acquire(*args, dry_run, **kwargs):
                return {"status": "ready" if dry_run else "prepared", "year": 2020,
                        "artifacts": {"manifest": str(root / "Results" / "raw_acquisition.json")}}

            params = dict(csv_name="raw.csv", year=2020, country_code="CN", prepare=True,
                          sit_name="Other.SIT", met_name="Station.v2.MET")
            with patch.object(weather, "cli", return_value=cli), \
                    patch.object(weather, "download_weather", side_effect=acquire), \
                    patch.object(cli, "_run", side_effect=native_weather_commands()):
                plan = weather.pvsyst_acquire_weather(**params, dry_run=True)
                self.assertFalse(list((root / "Results").iterdir()))
                result = weather.pvsyst_acquire_weather(**params, dry_run=False)
            expected = "Station.v2_weather.json"
            self.assertEqual(plan["preparation_plan"]["weather_manifest_name"], expected)
            self.assertEqual(plan["weather_manifest_name"], expected)
            self.assertIn(result["status"], {"prepared", "needs_review"}, result.get("preparation"))
            self.assertTrue((root / "Results" / expected).is_file())
            self.assertEqual(Path(result["preparation"]["artifacts"]["manifest"]).name, expected)
            self.assertEqual(result["weather_manifest_name"], expected)
            self.assertEqual(result["artifacts"]["weather_manifest"], expected)
            self.assertEqual(Path(result["artifacts"]["manifest"]).name, "raw_acquisition.json")

    def test_fixed_verified_header(self):
        from tests.unit.workflows import test_simulation as fx
        from pvsyst_auto.workflows.simulation import simulate_template

        _, _, cli, store = fx._setup_workspace(self)
        args = dict(template_project="Template.PRJ", variant="VC0", new_project="Work.PRJ",
                    pan_name="module.PAN", ond_name="inverter.OND", site_name="place.SIT",
                    met_name="weather.MET", tilt=35, year=1990)
        def native(project, variant, *, out_csv, report_pdf, **kwargs):
            header = (f"Project;{project}\nGeographical Site;place.SIT\nWeather data;weather.MET\n"
                      "Simulation variant;Work.VC0\ndate;E_Grid;EArray;IL_Pmax;GlobInc;PR\n;kW;kW;kW;W/m2;ratio\n")
            Path(out_csv).write_text(header + fx._annual_csv_rows(1990, 8760, "", 31.68), encoding="utf8")
            Path(report_pdf).write_bytes(b"%PDF-1.4\nfixture")
            return {"warnings": []}
        with patch.object(cli, "run_simulation", side_effect=native):
            result = simulate_template(cli, store, **args, dry_run=False)
        self.assertEqual(result["stage"], "completed", result.get("error") or result.get("issues"))
        self.assertEqual(result["exported_columns"], ["E_Grid", "EArray", "IL_Pmax", "GlobInc", "PR"])
        self.assertEqual(result["exported_columns"], result["metrics"]["exported_columns"])

    def test_utility_verified_header(self):
        from tests.unit.core import test_bifacial_utility as fx
        from pvsyst_auto.workflows.design import simulate_design

        case = fx.BifacialAndUtilityTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        cli = fx._FakeUtilityCLI(case.root, year=2024)
        spec = dict(scope="ground_sheds", new_project="Header.PRJ", year=2024, target_dc_kw=100.,
                    tilt=22., azimuth=0., module={"file_name": "Lab440.PAN"}, inverter={"file_name": "Lab50.OND"},
                    weather={"mode": "existing", "sit_name": cli.site, "met_name": cli.met}, capacity=fx._capacity_spec(),
                    ground_layout={"model_mode": "3d", "pitch_m": 11., "shed_count": 6, "module_rows": 2,
                                   "module_columns": 19})
        with patch("pvsyst_auto.workflows.utility.inspect_met_calendar",
                   return_value={"issues": [], "warnings": [], "year": 2024, "rows": 8784}):
            run = simulate_design(cli, case.store, spec=spec, dry_run=False, verbose=True)
        self.assertEqual(run["stage"], "completed", run.get("issues") or run.get("error"))
        columns = ["GlobInc", "GlobEff", "EArray", "E_Grid", "PR", "IL_Pmax", "GlobShd"]
        self.assertEqual(run["metrics"]["exported_columns"], columns)
        self.assertEqual(run["preview"]["simulation"]["exported_columns"], columns)

    def test_large_export_receipt_is_bounded(self):
        from pvsyst_auto.workflows.simulation import _record_exported_columns
        result = {"metrics": {}}
        _record_exported_columns(result, (f"Var{i}" for i in range(200)))
        self.assertEqual(len(result["exported_columns"]), 128)
        self.assertEqual(result["exported_column_count"], 200)
