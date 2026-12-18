"""Offline selector wrapper, registry reservations, and durable candidate progress."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto.api.context import ServerConfig, create_mcp_server
from pvsyst_auto.contracts.jobs import BackgroundJobUnsupportedError
from pvsyst_auto.workflows._selector_jobs import selector_job_targets

TOOL = "pvsyst_compare_design_options"
SPEC = {
    "project_prefix": "Roof", "year": 2025, "architectures": ["ground_sheds"],
    "site": {"site_area_m2": 3200}, "module": {"file_name": "Module.PAN"},
    "inverter": {"file_name": "Inverter.OND"}, "weather": {"mode": "csv", "csv_name": "Roof.csv"},
    "financial": {"currency": "USD", "capex_per_kw": 950, "discount_rate_pct": 6},
    "tariff": {"mode": "self_consumption_flat", "import_tariff": 0.22, "feed_in_tariff": 0.08},
}


class SelectorJobs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "Projects").mkdir()
        self.server = create_mcp_server("expert", config=ServerConfig(sys.executable, self.root))
        from pvsyst_auto.workflows.design_selector import compare_design_options
        self.original_runner = compare_design_options
        runner = patch("pvsyst_auto.workflows.design_selector.compare_design_options")
        self.runner = runner.start()
        self.addCleanup(runner.stop)

    async def call(self, **args):
        response = await self.server.call_tool(TOOL, args)
        return json.loads(response.content[0].text)

    async def submit(self, spec=SPEC, **kw):
        return await self.call(spec=spec, dry_run=False, confirm=True, background=True, **kw)

    async def terminal(self, job_id):
        for _ in range(200):
            result = await self.call(job_id=job_id)
            if result["job_status"] not in ("queued", "running"):
                return result
            await asyncio.sleep(0.02)
        self.fail("Selector did not reach a terminal state")

    async def test_progress_parity_and_active_only_dedup(self):
        entered, release = threading.Event(), threading.Event()
        result = {"status": "needs_review", "candidates": [{}, {}, {}],
                  "comparison_table": [{"label": "a"}, {"label": "b"}], "resumed_candidates": 1,
                  "rejected_candidates": [{"code": "SIMULATION_FAILED"}, {"code": "PREFLIGHT_BLOCKED"}]}

        def run(cli, store, **kw):
            self.assertEqual(cli.workspace, self.root)
            self.assertEqual(store.workspace, self.root)
            self.assertEqual((kw["dry_run"], kw["confirm"], kw["force_rerun"]), (False, True, False))
            kw["progress"].report(1, 4, "[2/3] Simulating second")
            entered.set()
            self.assertTrue(release.wait(10))
            kw["progress"].report(4, 4, "Completed comparison (2 simulated, 1 resumed)")
            return result

        self.runner.side_effect = run
        first = await self.submit()
        jid = first["job_id"]
        try:
            self.assertFalse(first["deduplicated"])
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            other = await self.submit()
            self.assertTrue(other["deduplicated"])
            self.assertEqual(other["job_id"], jid)
            active = await self.call(job_id=jid)
            self.assertEqual("running", active["job_status"])
            progress = active["progress"]
            self.assertEqual((progress["total_candidates"], progress["completed_candidates"],
                              progress["remaining_candidates"]), (3, 1, 2))
            saved = self.root / ".pvsyst_mcp_jobs" / jid / "progress.json"
            self.assertEqual(json.loads(saved.read_text()), progress)
            self.assertEqual(self.runner.call_count, 1)
        finally:
            release.set()
            done = await self.terminal(jid)
        sync = await self.call(spec=SPEC, dry_run=False, confirm=True)
        self.assertEqual(done["result"], sync)
        self.assertEqual(done["job_status"], "completed")
        self.assertEqual(done["business_status"], "needs_review")
        self.assertEqual(done["progress"], {"completed_candidates": 2, "resumed_candidates": 1,
                         "failed_candidates": 1, "remaining_candidates": 0, "total_candidates": 3,
                         "current_message": "Completed comparison (2 simulated, 1 resumed)"})
        self.assertEqual(json.loads(saved.read_text()), done["progress"])
        saved.unlink()  # Poll reconstructs terminal counts from job.json alone.
        recovered = (await self.call(job_id=jid))["progress"]
        for key in done["progress"].keys() - {"current_message"}:
            self.assertEqual(recovered[key], done["progress"][key], key)
        next_job = await self.submit()
        await self.terminal(next_job["job_id"])
        self.assertNotEqual(next_job["job_id"], jid)

    async def test_real_selector_through_wrapper_with_fake_native(self):
        # Exercise the actual planner, execution loop, final gating and progress format.
        from tests._fixtures import init_workspace
        from tests.unit.workflows.test_design_selector import (
            _DesignSelectorCli, _base_spec, _write_pan_and_ond, _write_site_and_met,
        )
        import os

        with tempfile.TemporaryDirectory() as temp:
            ws = init_workspace(Path(temp).resolve() / "PVsyst8.1_Data")
            _write_pan_and_ond(ws)
            _write_site_and_met(ws)
            fake = _DesignSelectorCli(ws)
            spec = _base_spec(site={"site_polygon": [[0, 0], [160, 0], [160, 90], [0, 90]],
                                    "setback_m": 2.0, "latitude_deg": 32.0},
                              architectures=["ground_sheds"], include_density_variants=False,
                              financial=SPEC["financial"])
            self.server = create_mcp_server("expert", config=ServerConfig(sys.executable, ws))
            self.runner.side_effect = self.original_runner
            with patch("pvsyst_auto.api.engineering.cli", return_value=fake), patch.dict(
                    os.environ, {"PVSYST_STATE_DIR": str(Path(temp) / "state")}):
                first = await self.submit(spec)
                done = await self.terminal(first["job_id"])
            self.assertEqual(done["job_status"], "completed", done)
            self.assertIn(done["business_status"], ("completed", "needs_review"), done["result"])
            self.assertGreater(len(fake.simulated), 0)
            self.assertEqual(done["progress"]["completed_candidates"], len(done["result"]["comparison_table"]))
            self.assertEqual(done["progress"]["remaining_candidates"], 0)
            self.assertIn("recommended_design", done["result"])

    async def test_conflicts_are_not_dedup(self):
        entered, release = threading.Event(), threading.Event()

        def run(*args, **kw):
            entered.set()
            self.assertTrue(release.wait(10))
            return {"status": "completed"}

        self.runner.side_effect = run
        spec = {**SPEC, "report": {"output_name": "Common.html"},
                "weather": {"mode": "csv", "met_name": "Common.MET", "csv_name": "A.csv"}}
        first = await self.submit(spec)
        other = {**SPEC, "project_prefix": "Other", "weather": {"mode": "csv", "csv_name": "B.csv"}}
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            for conflicting in ({**other, "project_prefix": "Roof"}, {**other, "report": spec["report"]},
                                {**other, "weather": {**other["weather"], "met_name": "Common.MET"}}):
                with self.subTest(conflicting=conflicting), self.assertRaisesRegex(ToolError, "conflicts with active"):
                    await self.submit(conflicting)
            self.assertEqual(self.runner.call_count, 1)
        finally:
            release.set()
            await self.terminal(first["job_id"])

    async def test_validations_precede_submission(self):
        for args in ({"background": True}, {"background": True, "dry_run": False},
                     {"background": True, "confirm": True}):
            with self.subTest(args=args), self.assertRaisesRegex(ToolError, "requires dry_run=false"):
                await self.call(spec=SPEC, **args)
        for args in ({"spec": SPEC}, {"background": True}, {"dry_run": False}, {"confirm": True},
                     {"force_rerun": True}):
            with self.subTest(args=args), self.assertRaisesRegex(ToolError, "only job_id"):
                await self.call(job_id="abc", **args)
        with self.assertRaisesRegex(ToolError, "auto_dem"):
            await self.submit({**SPEC, "site": {"gis_name": "parcel.geojson", "auto_dem": True}})
        for overrides in ({"project_prefix": None}, {"project_prefix": "  "}, {"architectures": []},
                          {"site": {"terrain": {"auto_dem": True}}}, {"weather": {"fetch_horizon": True}}):
            with self.subTest(overrides=overrides), self.assertRaises(BackgroundJobUnsupportedError):
                selector_job_targets(self.root, {**SPEC, **overrides})
        self.assertFalse((self.root / ".pvsyst_mcp_jobs").exists())
        self.runner.assert_not_called()

    def test_exact_families_weather_and_reports(self):
        plan = selector_job_targets(self.root, {**SPEC, "weather": {"mode": "open_meteo"},
                                    "report": {"excel_output_name": "Book.xlsx", "interactive_3d_name": "Scene.html"}})
        self.assertEqual({p.lower() for p in plan.family_prefixes},
                         {"projects/roof_", "results/roof_", "models/roof_", "userdata/roof_"})
        self.assertTrue({"sites/roof_shared.sit", "meteo/roof_shared.met", "meteo/roof_openmeteo.csv",
                         "results/roof_design_comparison.html", "results/book.xlsx", "results/scene.html",
                         "meteo/roof_shared_import.csv", "results/roof_shared_weather.json"}
                        <= {p.lower() for p in plan.targets})

    async def test_failed_candidates_are_not_a_worker_exception(self):
        def all_failed(*args, progress, **kw):
            progress.report(0, 3, "[1/2] Simulating first")
            progress.report(1, 3, "[2/2] Simulating second")
            return {"status": "failed", "candidates": [{"label": "first"}, {"label": "second"}],
                    "comparison_table": [], "issues": ["All surviving candidates failed simulation"]}

        self.runner.side_effect = all_failed
        done = await self.terminal((await self.submit())["job_id"])
        self.assertEqual((done["job_status"], done["business_status"]), ("completed", "failed"))
        counts = done["progress"]
        self.assertEqual((counts["failed_candidates"], counts["completed_candidates"],
                          counts["remaining_candidates"]), (2, 0, 0))

    async def test_failed_worker_redacts_error_and_progress(self):
        def fail(*args, progress, **kw):
            progress.report(0, 2, "[1/1] password: private-value")
            raise RuntimeError("license key: private-value")

        self.runner.side_effect = fail
        first = await self.submit()
        done = await self.terminal(first["job_id"])
        self.assertEqual(done["job_status"], "failed")
        self.assertIn("[redacted]", done["error"])
        self.assertEqual(done["progress"]["current_message"], "[redacted]")
        self.assertNotIn("private-value", json.dumps(done))
        folder = self.root / ".pvsyst_mcp_jobs" / first["job_id"]
        for path in folder.glob("*.json"):
            self.assertNotIn("private-value", path.read_text(encoding="utf-8"))
