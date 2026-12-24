from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto.api import engineering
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

    def test_workflow_never_ignores_attachments_or_coerces_flags(self):
        for invalid in ("true", "false", 1, 0, None):
            with self.subTest(value=invalid):
                result = export_engineering_delivery(self.store, **self.request, native_handover=invalid)
                self.assertEqual(result["status"], "blocked")
                self.assertIn("native_handover", result["issues"][0])
        extras = {"comparison_name": "options.json", "excel_name": "cost.xlsx", "preview_html_name": "layout.html",
                  "dxf_name": "roof.dxf", "sld_name": "scheme.svg", "engineering_audits": {}}
        for dry_run in (True, False):
            for field, value in extras.items():
                with self.subTest(dry_run=dry_run, field=field):
                    result = export_engineering_delivery(self.store, **self.request, dry_run=dry_run,
                                                         native_handover=True, **{field: value})
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(result["package_kind"], "native_revision_handover")
                    self.assertIs(result["replay_cli_supported"], False)
                    self.assertIs(result["package_complete"], False)
                    self.assertIsNone(result["artifact"])
                    self.assertIn("without comparisons", result["issues"][0])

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
