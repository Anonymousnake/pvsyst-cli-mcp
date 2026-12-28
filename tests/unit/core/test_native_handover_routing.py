from __future__ import annotations

import asyncio
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto.api import engineering, simulation
from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.workflows._package_result import finish_delivery
from pvsyst_auto.workflows.revision import export_engineering_delivery


class NativeHandoverRoutingTests(unittest.TestCase):
    def setUp(self):
        self.store = SimpleNamespace(lock=nullcontext())
        self.request = {"manifest_name": "approved.json", "output_name": "receiver.zip"}

    def test_mcp_validates_explicit_opt_in_before_dispatch(self):
        server = create_mcp_server()
        name = "pvsyst_export_engineering_delivery"
        tool = next(tool for tool in asyncio.run(server.list_tools()) if tool.name == name)
        option = tool.model_dump(by_alias=True)["inputSchema"]["properties"]["native_handover"]
        self.assertIs(option["default"], False)
        self.assertEqual(option["type"], "boolean")
        with patch.object(engineering, "variant_store", return_value=self.store), patch(
            "pvsyst_auto.workflows.revision.export_engineering_delivery", return_value={"status": "ready"}
        ) as export:
            for value in ("true", "false", 1, 0, None):
                with self.subTest(value=value), self.assertRaisesRegex(ToolError, "native_handover"):
                    asyncio.run(server.call_tool(name, {**self.request, "native_handover": value}))
            export.assert_not_called()
            for options in ({}, {"native_handover": False}, {"native_handover": True, "dry_run": False}):
                asyncio.run(server.call_tool(name, {**self.request, **options}))
                self.assertIs(export.call_args.kwargs["native_handover"], options.get("native_handover", False))
                self.assertIs(export.call_args.kwargs["dry_run"], options.get("dry_run", True))

    def test_compact_inline_receipt_keeps_scope_separate_from_completeness(self):
        scope = {"owner_acceptance": "not_assessed", "missing": ["monthly_ac"], "monthly_ac": "missing",
                 "document": "engineering/handover_scope.json"}
        receipt = {"status": "created", "package_complete": True, "artifact": "Results/receiver.zip",
                   "handover_scope": scope, "files": [], "coverage": []}
        run = {"status": "needs_review", "native_consumption_verified": True}
        with patch("pvsyst_auto.workflows._package_result.build_delivery", return_value=receipt):
            result = finish_delivery(self.store, run, {}, self.request["output_name"], dry_run=False, verbose=False)
        self.assertEqual(result["status"], "needs_review")
        self.assertIs(result["delivery"]["package_complete"], True)
        self.assertEqual(result["delivery"]["handover_scope"], scope)
        self.assertNotIn("files", result["delivery"])

    def test_replay_preview_and_execution_are_distinct_from_job_poll_and_overrides(self):
        package, output = Path("Results/receiver.zip"), Path("Results/replayed.csv")
        with patch.object(simulation, "workspace_path", return_value=package), patch.object(
            simulation, "simulation_csv_path", return_value=output
        ), patch.object(simulation, "cli", return_value=SimpleNamespace(cli="offline")), patch(
            "pvsyst_auto.replay.check_archive", return_value={"status": "intact"}
        ) as check, patch("pvsyst_auto.replay.replay_package", return_value={"status": "matched"}) as replay:
            for conflict in ({"job_id": "pending"}, {"sfi_name": "other.SFI"}, {"time_step": "1h"},
                             {"project": "template.PRJ"}, {"background": True}):
                with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                    simulation.pvsyst_run_simulation(replay_zip=package.name, **conflict)
            check.assert_not_called()
            preview = simulation.pvsyst_run_simulation(replay_zip=package.name)
            self.assertEqual(preview["status"], "intact")
            check.assert_called_once_with(package)
            replay.assert_not_called()
            result = simulation.pvsyst_run_simulation(replay_zip=package.name, csv_name=output.name)
            self.assertEqual(result["status"], "matched")
            replay.assert_called_once_with(package, cli_path="offline", output_csv=output)
