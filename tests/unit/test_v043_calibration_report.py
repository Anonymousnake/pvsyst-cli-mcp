"""Offline release-contract unit tests for v0.43.0 calibration benchmark manifest & report."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import tempfile
import unittest

from pvsyst_auto.workflows._preview_analytics import package_app_version

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "pvsyst_calibration_benchmark.py"
MD_PATH = REPO_ROOT / "docs" / "calibration-benchmark.md"
JSON_PATH = REPO_ROOT / "docs" / "calibration-benchmark.json"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_script_module():
    spec = importlib.util.spec_from_file_location("pvsyst_calibration_benchmark", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _independent_pct(a: float, b: float) -> float:
    return round((a - b) / b * 100.0, 2)


class TestV043CalibrationBenchmarkScript(unittest.TestCase):
    def test_checked_in_manifest_and_markdown_recompute_identically(self) -> None:
        mod = _load_script_module()
        self.assertTrue(JSON_PATH.is_file(), f"Missing calibration JSON manifest: {JSON_PATH}")
        self.assertTrue(MD_PATH.is_file(), f"Missing calibration Markdown report: {MD_PATH}")

        expected_ver = package_app_version()
        manifest = json.loads(JSON_PATH.read_text(encoding="utf-8"))
        self.assertEqual(manifest["package_version"], expected_ver)
        self.assertTrue(manifest["rust_accelerator"]["enabled"])
        self.assertEqual(manifest["rust_accelerator"]["version"], expected_ver)
        self.assertRegex(manifest["pvsyst_cli_version"], r"8\.1\.7")
        base_m = manifest.get("baseline_meteo") or {}
        self.assertEqual(base_m.get("rows"), 8760)
        self.assertRegex(str(base_m.get("csv_sha256") or ""), _SHA256_RE)
        self.assertEqual(len(manifest["archetypes"]), 4)

        for arch in manifest["archetypes"]:
            pv = arch["pvsyst"]
            rs = arch["rust"]
            d = arch["delta"]
            self.assertEqual(pv["rows"], 8760)
            self.assertRegex(str(pv["csv_sha256"]), _SHA256_RE)
            self.assertTrue(rs.get("backends"), arch["id"])
            for bk in rs["backends"]:
                self.assertTrue(str(bk).startswith("rust"), (arch["id"], bk))
            expected_ratio = round(pv["workflow_latency_ms"] / max(0.05, rs["kernel_latency_ms"]), 1)
            self.assertAlmostEqual(d["workflow_to_kernel_ratio_x"], expected_ratio, delta=max(0.5, expected_ratio * 0.005))
            if arch["id"] == "archetype_1_roof_3d_ml":
                self.assertEqual(d["glob_inc_pct"], _independent_pct(rs["shading_glob_inc_kwh_m2"], pv["glob_inc_kwh_m2"]))
                self.assertEqual(d["yield_pct"], _independent_pct(rs["pareto_e_grid_kwh"], pv["e_grid_kwh"]))
                self.assertIn("shading_incremental_elec_mismatch_pct", rs)
            elif arch["id"] == "archetype_2_ground_fixed_bifacial":
                self.assertEqual(d["bifacial_vf_yield_pct"], _independent_pct(rs["bifacial_vf_e_grid_kwh"], pv["e_grid_kwh"]))
                self.assertEqual(d["pareto_yield_pct"], _independent_pct(rs["pareto_e_grid_kwh"], pv["e_grid_kwh"]))
                self.assertEqual(d["glob_inc_pct"], _independent_pct(rs["bifacial_vf_front_poa_kwh_m2"], pv["glob_inc_kwh_m2"]))
                self.assertEqual(d["glob_bak_pre_mismatch_pct"], _independent_pct(rs["bifacial_vf_rear_pre_mismatch_kwh_m2"], pv["glob_bak_kwh_m2"]))
                self.assertAlmostEqual(rs["bifacial_vf_rear_pre_mismatch_kwh_m2"], rs["bifacial_vf_rear_effective_kwh_m2"] / 0.90, delta=0.05)
                self.assertAlmostEqual(d["bifacial_vf_pr_pp"], round(rs["bifacial_vf_pr_pct"] - pv["pr_pct"], 2), delta=0.02)
            elif arch["id"] == "archetype_3_ground_tracker_bifacial_geotech":
                self.assertEqual(d["yield_pct"], _independent_pct(rs["pareto_e_grid_kwh"], pv["e_grid_kwh"]))
            else:
                self.assertIsNone(d["yield_pct"])
                self.assertEqual(pv["bess_nominal_kwh"], 18.432)
                self.assertEqual(rs["bess_nominal_kwh"], 18.432)
                self.assertIn("e_unused_curtailed_kwh", pv)

        rendered = mod.render_calibration_markdown(manifest).strip()
        checked_in = MD_PATH.read_text(encoding="utf-8").strip()
        self.assertEqual(checked_in, rendered)

    def test_profile_ini_paths_and_strict_csv_calendar_guard(self) -> None:
        from datetime import datetime, timedelta

        mod = _load_script_module()
        ini_paths = mod._profile_ini_paths()
        names = [p.name for p in ini_paths]
        self.assertIn("PVsyst.ini", names)
        self.assertIn("PVsystCLI.ini", names)
        for p in ini_paths:
            self.assertNotIn("PVsystCLI\\PVsystCLI", str(p))

        with tempfile.TemporaryDirectory(prefix="pvsyst_csv_strict_") as td:
            p = Path(td) / "results.csv"
            # Reject 8,761 rows
            start_ok = datetime(1990, 1, 1)
            p.write_text(
                "date;E_Grid;EArray;GlobInc\n;kW;kW;W/m2\n"
                + "".join(f"{start_ok + timedelta(hours=i):%d/%m/%y %H:%M};1;2;100\n" for i in range(8761)),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                mod._read_csv_totals_strict(p)
            # Reject shifted 8,760-row calendar starting Jan 2
            start_bad = datetime(1990, 1, 2)
            p.write_text(
                "date;E_Grid;EArray;GlobInc\n;kW;kW;W/m2\n"
                + "".join(f"{start_bad + timedelta(hours=i):%d/%m/%y %H:%M};1;2;100\n" for i in range(8760)),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                mod._read_csv_totals_strict(p)

    def test_atomic_restore_skips_unchanged_and_restores_modified(self) -> None:
        mod = _load_script_module()
        with tempfile.TemporaryDirectory(prefix="pvsyst_ini_restore_") as td:
            p = Path(td) / "PVsyst.ini"
            p.write_bytes(b"original=1\n")
            mod._atomic_restore_bytes(p, b"original=1\n")
            self.assertEqual(p.read_bytes(), b"original=1\n")
            p.write_bytes(b"mutated=2\n")
            mod._atomic_restore_bytes(p, b"original=1\n")
            self.assertEqual(p.read_bytes(), b"original=1\n")
            mod._atomic_restore_bytes(p, None)
            self.assertFalse(p.exists())


if __name__ == "__main__":
    unittest.main()
