"""Exercise design background jobs without launching native PVsyst."""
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

from pvsyst_auto.api import simulation
from pvsyst_auto.api.context import ServerConfig, create_mcp_server
from pvsyst_auto.contracts.jobs import BackgroundJobUnsupportedError
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.workflows import execution
from pvsyst_auto.workflows._design_outputs import design_job_targets
from pvsyst_auto.workflows._job_targets import _overlap


DESIGN = "pvsyst_simulate_design"
SIM = "pvsyst_run_simulation"
SPEC = {"new_project": "Plant.PRJ", "year": 2025}


class DesignBackgroundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "Projects").mkdir()
        self.server = create_mcp_server("simulation", config=ServerConfig(sys.executable, self.root))
        launch_patch = patch.object(PVsystCLI, "_launch",
            side_effect=AssertionError("No native launch in offline tests"))
        self.launch = launch_patch.start()
        self.addCleanup(launch_patch.stop)

    async def call(self, tool=DESIGN, **args):
        reply = await self.server.call_tool(tool, args)
        return json.loads(reply.content[0].text)

    async def submit(self, **kwargs):
        return await self.call(dry_run=False, background=True, **({"spec": SPEC} | kwargs))

    async def terminal(self, job_id):
        for _ in range(200):
            status = await self.call(job_id=job_id)
            if status["job_status"] not in ("queued", "running"):
                return status
            await asyncio.sleep(0.02)
        self.fail(f"Job {job_id} did not finish")

    async def test_submit_deduplicate_poll_and_match_sync(self):
        entered, release = threading.Event(), threading.Event()
        result = {"status": "needs_review", "metrics": {"energy": 42}}

        def run(*args, **kwargs):
            self.assertFalse(kwargs["dry_run"])
            entered.set()
            self.assertTrue(release.wait(8), "The worker was never released")
            return result

        with patch.object(simulation, "_simulate_design_sync", side_effect=run) as mock:
            first = await self.submit()
            job_id = first["job_id"]
            try:
                self.assertFalse(first["deduplicated"])
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                duplicate = await self.submit()
                self.assertEqual(duplicate["job_id"], job_id)
                self.assertTrue(duplicate["deduplicated"])
                active = await asyncio.wait_for(self.call(job_id=job_id), 2)
                self.assertEqual(active["job_status"], "running")
                self.assertEqual(mock.call_count, 1)
            finally:
                release.set()
                done = await self.terminal(job_id)
            sync = await self.call(spec=SPEC, dry_run=False)
        self.assertEqual(done["job_status"], "completed")
        self.assertEqual(done["business_status"], sync["status"])
        self.assertEqual(done["result"], sync)
        self.launch.assert_not_called()

    async def test_design_and_simulation_targets_conflict(self):
        entered, release = threading.Event(), threading.Event()

        def run(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(8))
            return {"status": "completed"}

        with (patch.object(simulation, "_simulate_design_sync", side_effect=run) as mock,
              patch.object(PVsystCLI, "preflight_run_simulation"),
              patch.object(execution, "check_run_weather")):
            first = await self.submit(spec={**SPEC, "delivery_zip": "Shared.zip"},
                                      preview_html_name="Shared.html", apply_cabling_feedback=True)
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                other = {**SPEC, "new_project": "Other.PRJ"}
                for kwargs in (
                    {"spec": SPEC},
                    {"spec": other, "preview_html_name": "Shared.html"},
                    {"spec": {**other, "delivery_zip": "Shared.zip"}},
                ):
                    with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ToolError, "conflicts with active job"):
                        await self.submit(**kwargs)
                for csv_name in ("Plant_annual_2025", "Plant_VC7_cabling_fb"):
                    with self.subTest(csv_name=csv_name), self.assertRaisesRegex(ToolError, "conflicts with active job"):
                        await self.call(SIM, project="Prepared.PRJ", variant="VC0",
                                        csv_name=csv_name, background=True)
                self.assertEqual(mock.call_count, 1)
            finally:
                release.set()
                await self.terminal(first["job_id"])

    async def test_validation_before_start(self):
        with patch.object(simulation, "_simulate_design_sync") as mock:
            with self.assertRaisesRegex(ToolError, "requires dry_run=false"):
                await self.call(spec=SPEC, background=True)
            with self.assertRaisesRegex(ToolError, "only job_id"):
                await self.call(spec=SPEC, job_id="abc")
            with self.assertRaisesRegex(ToolError, "only job_id"):
                await self.call(job_id="abc", preview_html_name="another.html")
            with self.assertRaisesRegex(ToolError, "does not support zones"):
                await self.submit(spec={**SPEC, "zones": [{"name": "Block"}]})
            self.assertFalse((self.root / ".pvsyst_mcp_jobs").exists())
            mock.assert_not_called()

    async def test_worker_failure_redacts_credentials(self):
        failure = RuntimeError("Simulation failed\nlicense key: test-credential-value")
        with patch.object(simulation, "_simulate_design_sync", side_effect=failure):
            first = await self.submit()
            done = await self.terminal(first["job_id"])
        self.assertEqual(done["job_status"], "failed")
        self.assertIn("Simulation failed", done["error"])
        self.assertIn("[redacted]", done["error"])
        record = self.root / ".pvsyst_mcp_jobs" / first["job_id"] / "job.json"
        self.assertNotIn("test-credential-value", json.dumps(done) + record.read_text(encoding="utf-8"))

    def test_unsupported_target_shapes(self):
        for spec, message in (
            ({**SPEC, "iteration": {}}, "iteration"),
            ({**SPEC, "zones": [{}]}, "zones"),
            ({**SPEC, "variant_policy": "independent",
              "ground_layout": {"sub_orientations": [{}] * 9}}, "sharding"),
            ({**SPEC, "design_sources": {"inspect_only": True}}, "inspect_only"),
            ({"design_sources": {"sources": []}}, "new_project"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(BackgroundJobUnsupportedError, message):
                design_job_targets(self.root, spec, {}).ensure_supported()

    def test_output_inventory(self):
        for mode in ("csv", "open_meteo", "pvgis_tmy", "nasa_power"):
            with self.subTest(mode=mode):
                target_set = design_job_targets(self.root, {
                    **SPEC, "weather": {"mode": mode, "sit_name": "Shared.SIT",
                                         "met_name": "Shared.MET", "csv_name": "Source.csv"},
                    "delivery_zip": "Pack.zip",
                }, {"preview_html_name": "View.html", "dxf_output_name": "Layout.dxf",
                    "sld_output_name": "Circuit.svg", "apply_cabling_feedback": True})
                self.assertLessEqual({
                    "projects/plant.prj", "projects/plant.vc0", "projects/plant.vc1", "projects/plant.vc2",
                    "models/plant_annual_2025.sfi", "results/plant_annual_2025.csv",
                    "results/plant_annual_2025.pdf", "results/plant_annual_2025.json",
                    "sites/shared.sit", "meteo/shared.met", "meteo/source.csv",
                    "results/view.html", "results/layout.dxf", "results/circuit.svg", "results/pack.zip",
                }, {path.casefold() for path in target_set.targets})
                self.assertTrue(target_set.family_prefixes)

    def test_additional_derived_targets(self):
        standalone = design_job_targets(self.root, {
            **SPEC, "scope": "stand_alone", "standalone": {"genset_spec": {"file_name": "Backup.GEN"}},
        }, {})
        self.assertLessEqual({"models/plant_standalone.sfi", "results/plant_vc0_standalone.csv",
                              "compospv/gensets/backup.gen"}, {p.casefold() for p in standalone.targets})
        sensitivity = design_job_targets(self.root, {**SPEC, "sensitivity": {"trials": [{}]}}, {})
        self.assertLessEqual({"projects/plant_s01.prj", "results/plant_s01_annual_2025.csv"},
                             {p.casefold() for p in sensitivity.targets})
        source_backed = design_job_targets(self.root, {
            "new_project": "Plant.PRJ", "design_sources": {"sources": [{}]},
        }, {})
        self.assertLessEqual({"models/plant_annual_", "results/plant_annual_", "sites/", "meteo/", "results/"},
                             {p.casefold() for p in source_backed.family_prefixes})

    def test_family_prefixes_are_symmetric(self):
        target = "Results/Plant_VC7_cabling_fb.csv"
        prefix = "Results/Plant_VC"
        previous = {"output_targets": [], "family_prefixes": [prefix], "tool_name": DESIGN}
        reverse = {"output_targets": [target], "tool_name": SIM}
        self.assertEqual(_overlap(previous, SIM, [target]), target)
        self.assertEqual(_overlap(reverse, DESIGN, [], [prefix]), target)
        self.assertEqual(_overlap(previous, DESIGN, [], [prefix + "7"]), prefix + "7")
        self.assertIsNone(_overlap(previous, SIM, ["Results/Other.csv"]))
