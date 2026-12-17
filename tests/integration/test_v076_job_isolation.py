"""Exercise both registered tools across independent MCP runtime contexts."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto.api.context import ServerConfig, cli, create_mcp_server, variant_store
from pvsyst_auto.api.runtime import current_runtime
from pvsyst_auto.native.cli import PVsystCLI
from pvsyst_auto.workflows import execution, house


SIM = "pvsyst_run_simulation"
HOUSE = "pvsyst_run_house_task"
SPEC = {"source_project": "Template.PRJ", "source_variant": "VC0",
        "new_project": "Shared.PRJ", "variant_name": "Roof", "year": 2025,
        "auto_layout": {"mode": "roof_flush"}}


async def call(server, tool, **args):
    reply = await server.call_tool(tool, args)
    return json.loads(reply.content[0].text)


class IsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.servers = {}
        for name in ("east", "west"):
            workspace = Path(folder.name) / name
            (workspace / "Projects").mkdir(parents=True)
            self.servers[name] = create_mcp_server("simulation", config=ServerConfig(sys.executable, workspace))
        launch = patch.object(PVsystCLI, "_launch", side_effect=AssertionError("No native launch in offline tests"))
        self.launch = launch.start()
        self.addCleanup(launch.stop)

    async def exercise(self, tool, arguments):
        entered = {label: threading.Event() for label in self.servers}
        release = threading.Event()
        marker = ContextVar("transport_marker", default=None)
        token = marker.set("not-for-worker")
        before = current_runtime.get()

        def observe(client, store=None):
            label = client.workspace.name
            runtime = current_runtime.get()
            self.assertIs(runtime, self.servers[label].runtime)
            self.assertIs(cli(), client)
            self.assertEqual(variant_store().workspace, client.workspace)
            if store is not None:
                self.assertEqual(store.workspace, client.workspace)
            self.assertIsNone(marker.get())
            entered[label].set()
            self.assertTrue(release.wait(10), "Poll waited for the execution lock")
            self.assertIs(current_runtime.get(), runtime)
            return {"status": "needs_review", "owner": label}

        def simulate(client, project, variant, **options):
            self.assertEqual(options["out_csv"], client.workspace / "Results" / "shared.csv")
            return observe(client)

        def build(store, components, client, **options):
            self.assertFalse(options["dry_run"])
            self.assertTrue(options["confirm"])
            self.assertIs(components, store.components)
            return observe(client, store)

        async def terminal(server, job_id):
            for _ in range(100):
                value = await call(server, tool, job_id=job_id)
                if value["job_status"] not in ("queued", "running"):
                    return value
                await asyncio.sleep(0.02)
            self.fail(f"Job {job_id} did not finish")

        a, b = self.servers.values()
        with (patch.object(PVsystCLI, "preflight_run_simulation"),
              patch.object(execution, "check_run_weather"),
              patch.object(PVsystCLI, "license_info", return_value={"status": "OK"}),
              patch.object(PVsystCLI, "run_simulation", autospec=True, side_effect=simulate) as simulation,
              patch.object(house, "run_house_task", side_effect=build) as house_run):
            try:
                x, y = await asyncio.gather(call(a, tool, **arguments), call(b, tool, **arguments))
                self.assertNotEqual(x["job_id"], y["job_id"])
                self.assertFalse(x["deduplicated"] or y["deduplicated"])
                self.assertTrue(all(await asyncio.gather(
                    *(asyncio.to_thread(event.wait, 4) for event in entered.values()))))
                # The simulation runner is currently inside the real client._lock.
                polls = await asyncio.wait_for(asyncio.gather(
                    call(a, tool, job_id=x["job_id"]), call(b, tool, job_id=y["job_id"])), 2)
                self.assertEqual([r["job_status"] for r in polls], ["running", "running"])
                with self.assertRaisesRegex(ToolError, "Unknown job_id"):
                    await call(a, tool, job_id=y["job_id"])
                with self.assertRaisesRegex(ToolError, "different tool"):
                    await call(b, HOUSE if tool == SIM else SIM, job_id=y["job_id"])
                self.assertIs(current_runtime.get(), before)
                self.assertEqual(marker.get(), "not-for-worker")
            finally:
                release.set()
                marker.reset(token)
            results = await asyncio.gather(terminal(a, x["job_id"]), terminal(b, y["job_id"]))
            self.assertEqual([r["job_status"] for r in results], ["completed", "completed"], results)
            self.assertEqual([r["result"]["owner"] for r in results], ["east", "west"])
            self.assertEqual([r["result"]["status"] for r in results], ["needs_review"] * 2)
            self.assertEqual((simulation.call_count, house_run.call_count), (2, 0) if tool == SIM else (0, 2))
            self.assertIs(current_runtime.get(), before)
            self.launch.assert_not_called()

    async def test_simulation_worker_isolation(self):
        await self.exercise(SIM, {"project": "Prepared.PRJ", "variant": "VC0",
                                  "csv_name": "shared", "background": True})

    async def test_house_worker_isolation(self):
        await self.exercise(HOUSE, {"spec": SPEC, "dry_run": False, "confirm": True, "background": True})

    async def test_house_requires_confirmation_and_poll_is_exclusive(self):
        server = self.servers["east"]
        for flags in ({"dry_run": True, "confirm": True}, {"dry_run": False, "confirm": False}):
            with self.subTest(flags=flags), self.assertRaisesRegex(ToolError, "dry_run=false and confirm=true"):
                await call(server, HOUSE, spec=SPEC, background=True, **flags)
        with self.assertRaisesRegex(ToolError, "only job_id"):
            await call(server, HOUSE, spec=SPEC, job_id="abc")
        with self.assertRaisesRegex(ToolError, "only job_id"):
            await call(server, SIM, project="Prepared.PRJ", job_id="abc")
        self.assertFalse((server.runtime.config.workspace / ".pvsyst_mcp_jobs").exists())
        self.launch.assert_not_called()
