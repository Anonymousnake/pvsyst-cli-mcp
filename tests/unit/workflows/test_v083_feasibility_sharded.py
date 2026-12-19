"""Offline tests for multi-zone sharded feasibility studies and background target locking."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows import _study_jobs as study_jobs
from pvsyst_auto.workflows import optimize
from tests._fixtures import FakeCliBase, init_workspace


def _write_merged_csv(path: Path, *, dc_kw: float = 220.0, year: int = 2024) -> Path:
    start = datetime(year, 1, 1, 0, 0)
    lines = [
        "Project;TwoZone.PRJ",
        "Geographical Site;Geneva.SIT",
        "Weather data;Geneva.MET",
        "Simulation variant;TwoZone.VC0",
        "date;GlobInc;EArray;E_Grid;PR",
        ";W/m2;kW;kW;ratio",
    ]
    for h in range(8760):
        dt = start + timedelta(hours=h)
        gi = 600.0 if 8 <= dt.hour < 17 else 0.0
        ea = dc_kw * (gi / 1000.0) * 0.85 if gi > 0 else 0.0
        eg = ea * 0.97 if ea > 0 else 0.0
        lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{gi:.2f};{ea:.3f};{eg:.3f};{0.82 if gi > 0 else ''}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _sharded_design_spec() -> dict:
    return {
        "scope": "ground_sheds",
        "new_project": "TwoZone.PRJ",
        "year": 2024,
        "sizing_mode": "auto_from_components",
        "variant_policy": "independent",
        "module": {"file_name": "Mod.PAN"},
        "inverter": {"file_name": "Inv.OND"},
        "weather": {"mode": "existing", "sit_name": "Geneva.SIT", "met_name": "Geneva.MET"},
        "zones": [
            {"name": "SouthZone", "scope": "ground_sheds", "target_dc_kw": 110.0, "tilt": 25.0, "azimuth": 0.0},
            {"name": "EastZone", "scope": "ground_sheds", "target_dc_kw": 110.0, "tilt": 18.0, "azimuth": -45.0},
        ],
    }


class ShardedFeasibilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = init_workspace(Path(tmp.name).resolve() / "PVsyst8.1_Data")
        self.store = VariantStore(self.ws, components=ComponentStore(self.ws))
        self.cli = FakeCliBase(self.ws, version="8.1.7")
        self.merged_csv = _write_merged_csv(self.ws / "Results" / "TwoZone_sharded_2024.csv", dc_kw=220.0, year=2024)

    def _fake_sim_result(self, *, dry_run: bool) -> dict:
        sharding_summary = {
            "variant_policy": "independent",
            "coupling_check": "independent_verified",
            "shard_count": 2,
            "total_dc_kw": 220.0,
            "total_modules": 400,
            "shards": [
                {
                    "zone": "SouthZone",
                    "project": "TwoZone_Z01_SouthZone.PRJ",
                    "variant": "VC0",
                    "scope": "ground_sheds",
                    "module_count": 200,
                    "installed_dc_kw": 110.0,
                    "annual_e_grid_kwh": 165000.0,
                    "status": "completed",
                },
                {
                    "zone": "EastZone",
                    "project": "TwoZone_Z02_EastZone.PRJ",
                    "variant": "VC0",
                    "scope": "ground_sheds",
                    "module_count": 200,
                    "installed_dc_kw": 110.0,
                    "annual_e_grid_kwh": 155000.0,
                    "status": "completed",
                },
            ],
        }
        return {
            "status": "ready" if dry_run else "completed",
            "stage": "preflight" if dry_run else "completed",
            "dry_run": dry_run,
            "native_consumption_verified": not dry_run,
            "working_project": "TwoZone.PRJ",
            "sharding_summary": sharding_summary,
            "artifacts": {} if dry_run else {"merged_csv": str(self.merged_csv)},
            "metrics": {"nominal_dc_power_kw": 220.0},
        }

    def test_sharded_feasibility_sync_and_zone_breakdown_report(self):
        spec = {
            "study_name": "TwoZoneStudy",
            "design": _sharded_design_spec(),
            "financial": {"currency": "USD", "capex_per_kw": 900.0, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.12},
            "bess_sizing": {"bess_kwh_values": [0.0, 50.0], "pcs_kw_values": [25.0], "strategies": ["self_consumption"], "verify_top_k": 0},
            "report": {"output_name": "sharded_study.html", "excel_output_name": "sharded_study.xlsx", "language": "en"},
        }
        with patch.object(optimize, "simulate_design", side_effect=lambda cli, store, spec, dry_run, verbose=False: self._fake_sim_result(dry_run=dry_run)):
            dry = optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=True, confirm=False)
            self.assertEqual(dry["executive_summary"]["shard_count"], 2)
            self.assertEqual(dry["executive_summary"]["installed_dc_kw"], 220.0)
            self.assertFalse((self.ws / "Results" / "sharded_study.html").exists())

            live = optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=False, confirm=True)
            self.assertIn(live["status"], ("completed", "needs_review"), live)
            self.assertEqual(live["sharding_summary"]["shard_count"], 2)
            self.assertEqual(live["executive_summary"]["shard_count"], 2)
            self.assertIsNotNone(live["bess_optimization"])
            html_path = Path(live["report"]["report_path"])
            xlsx_path = Path(live["report"]["excel_report_path"])
            self.assertTrue(html_path.is_file())
            self.assertTrue(xlsx_path.is_file())
            html_doc = html_path.read_text(encoding="utf-8")
            self.assertIn("SouthZone", html_doc)
            self.assertIn("EastZone", html_doc)
            wb = load_workbook(xlsx_path, data_only=False)
            try:
                self.assertIn("Zone_Breakdown", wb.sheetnames)
            finally:
                wb.close()

    def test_sharded_stage2_bess_verify_rejected_at_preflight(self):
        spec = {
            "study_name": "BlockedStage2",
            "design": _sharded_design_spec(),
            "financial": {"currency": "USD", "capex_per_kw": 900.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.12},
            "bess_sizing": {"bess_kwh_values": [50.0], "pcs_kw_values": [25.0], "verify_top_k": 1},
        }
        with patch.object(optimize, "simulate_design") as sim_mock:
            with self.assertRaisesRegex(ValueError, "Stage-2 native BESS verification"):
                optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=True, confirm=False)
            with self.assertRaisesRegex(ValueError, "Stage-2 native BESS verification"):
                study_jobs.feasibility_job_targets(self.ws, spec)
            sim_mock.assert_not_called()

    def test_sharded_background_job_targets_and_execution(self):
        spec = {
            "study_name": "BgSharded",
            "design": _sharded_design_spec(),
            "financial": {"currency": "USD", "capex_per_kw": 900.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.12},
            "report": {"output_name": "bg_sharded.html", "excel_output_name": "bg_sharded.xlsx", "language": "en"},
        }
        plan = study_jobs.feasibility_job_targets(self.ws, spec)
        lowered = {t.lower() for t in plan.targets}
        self.assertIn("results/twozone_sharded_2024.csv", lowered)
        self.assertIn("results/bg_sharded.html", lowered)
        self.assertIn("results/bg_sharded.xlsx", lowered)

        with patch.object(optimize, "simulate_design", side_effect=lambda cli, store, spec, dry_run, verbose=False: self._fake_sim_result(dry_run=dry_run)):
            job = study_jobs.submit_feasibility_job(
                workspace=self.ws,
                spec_dict=spec,
                verbose=False,
                force_rerun=False,
                runtime=None,
                runner=lambda: optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=False, confirm=True),
            )
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                polled = study_jobs.poll_feasibility_job(self.ws, job_id=job["job_id"])
                if polled["job_status"] not in ("queued", "running"):
                    self.assertEqual(polled["job_status"], "completed", polled)
                    self.assertEqual(polled["result"]["sharding_summary"]["shard_count"], 2)
                    self.assertTrue((self.ws / "Results" / "bg_sharded.html").is_file())
                    break
                time.sleep(0.05)
            else:
                self.fail("Background sharded feasibility study timed out")


if __name__ == "__main__":
    unittest.main()
