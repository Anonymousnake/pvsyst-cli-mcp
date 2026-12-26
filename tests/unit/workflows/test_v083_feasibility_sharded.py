"""Offline tests for multi-zone sharded feasibility studies and background target locking."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows import _study_jobs as study_jobs
from pvsyst_auto.workflows import optimize
from tests._fixtures import FakeCliBase, init_workspace
from tests.unit.workflows.test_v079_feasibility_house import completed_study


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
        shards = [
            dict(zone=zone, project=f"TwoZone_{suffix}_{zone}.PRJ", variant="VC0", scope="ground_sheds",
                 module_count=200, installed_dc_kw=110, annual_e_grid_kwh=energy, status="completed")
            for zone, suffix, energy in (("SouthZone", "Z01", 165000), ("EastZone", "Z02", 155000))
        ]
        sharding_summary = dict(variant_policy="independent", coupling_check="independent_verified",
                                shard_count=2, total_dc_kw=220, total_modules=400, shards=shards)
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

    def _study(self, name, *, report=None, verify=None):
        spec = dict(study_name=name, design=_sharded_design_spec(),
                    financial=dict(currency="USD", capex_per_kw=900, discount_rate_pct=6),
                    tariff=dict(mode="feed_in", feed_in_tariff=0.12))
        if report:
            spec["report"] = dict(output_name=f"{report}.html", excel_output_name=f"{report}.xlsx", language="en")
        if verify is not None:
            spec["bess_sizing"] = dict(bess_kwh_values=[0, 50], pcs_kw_values=[25],
                                       strategies=["self_consumption"], verify_top_k=verify)
        return spec

    def test_sharded_feasibility_sync_and_zone_breakdown_report(self):
        spec = self._study("TwoZoneStudy", report="sharded_study", verify=0)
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
        spec = self._study("BlockedStage2", verify=1)
        with patch.object(optimize, "simulate_design") as sim_mock:
            with self.assertRaisesRegex(ValueError, "Stage-2 native BESS verification"):
                optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=True, confirm=False)
            with self.assertRaisesRegex(ValueError, "Stage-2 native BESS verification"):
                study_jobs.feasibility_job_targets(self.ws, spec)
            sim_mock.assert_not_called()

    def test_sharded_background_job_targets_and_execution(self):
        spec = self._study("BgSharded", report="bg_sharded")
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
            result = completed_study(self.ws, job)
            self.assertEqual(result["sharding_summary"]["shard_count"], 2)
            self.assertTrue((self.ws / "Results" / "bg_sharded.html").is_file())


if __name__ == "__main__":
    unittest.main()
