"""Unit tests validating benchmark coverage and offline tool-routing Top-1 accuracy >= 95%."""
from __future__ import annotations

import asyncio
import json
import subprocess
import unittest
from unittest.mock import patch

from pvsyst_auto.api.context import WORKFLOW_GUIDE_MD, create_mcp_server
from scripts import eval_tool_routing


class ToolRoutingEvalTests(unittest.TestCase):
    def test_benchmark_cases_cover_cn_and_en_and_reach_95pct_offline(self):
        cases = eval_tool_routing.load_cases()
        self.assertGreaterEqual(len(cases), 25)
        langs = {c.get("lang") for c in cases}
        self.assertEqual(langs, {"zh", "en"})

        report = eval_tool_routing.evaluate(mode="offline", min_accuracy=0.95)
        self.assertEqual(report["tool_count"], 24)
        self.assertGreaterEqual(report["top1_accuracy"], 0.95, report["misses"])
        self.assertTrue(report["passed"], report["misses"])

    def test_workflow_guide_routes_handover_by_original_workflow(self):
        sections = WORKFLOW_GUIDE_MD.split("\n## ")
        ground, roof, revision = sections[1:4]
        for section, tool in ((ground, "pvsyst_simulate_design"), (roof, "pvsyst_run_house_task")):
            with self.subTest(tool=tool):
                self.assertIn(tool, section.partition("\n")[0])
                for token in ("spec.delivery_zip", "fresh bare", "dry_run=True", "dry_run=False",
                              "delivery.status", "delivery.package_complete", "delivery.artifact"):
                    self.assertIn(token, section)
                self.assertNotIn("pvsyst_export_engineering_delivery", section)
                self.assertLess(section.index("spec.delivery_zip"), section.index(tool + "(spec=..., dry_run=False"))
        for token in ("purpose='as_built'", "installed `spec.subarrays`", "purpose='new_design'",
                      "design_digest", "spec.expected_design_digest", "prepare=True",
                      "spec.weather.weather_manifest_name"):
            self.assertIn(token, ground)
        self.assertIn("spec.roof_evidence", roof)
        self.assertIn("dry_run=False, confirm=True", roof)
        for token in ("completed `pvsyst_run_engineering_task` revision",
                      "pvsyst_export_engineering_delivery(manifest_name=", "replay.json", "python -m pvsyst_auto.replay"):
            self.assertIn(token, revision)
        checklist = next(s for s in sections if s.startswith("Handover & Recommendation Honesty"))
        for token in ("not a native handover", "pvsyst_generate_report", "tariff", "calendar.phases",
                      "meter_settlement", "recommendation.scope", "verification_gate.allow_investment_conclusion",
                      "screening-only", "red-gated", "procurement"):
            self.assertIn(token, checklist)

    def test_live_compact_tool_hints_and_default_wire_size(self):
        server = create_mcp_server()
        dumped = [tool.model_dump(by_alias=True) for tool in asyncio.run(server.list_tools())]
        wire_bytes = len(json.dumps(dumped, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(len(dumped), 24)
        self.assertLessEqual(wire_bytes, 55_000)
        self.assertLessEqual(wire_bytes, min(52_000, 50_014 + 1_000))
        schemas = {t["name"]: t["inputSchema"]["$defs"] for t in dumped if "$defs" in t["inputSchema"]}
        ground = schemas["pvsyst_simulate_design"]["SingleDesignRequest"]["properties"]
        roof = schemas["pvsyst_run_house_task"]["HouseTaskRequest"]["properties"]
        for prop, phrases in (
            (ground["purpose"], ("installed subarrays", "new_design")),
            (ground["expected_design_digest"], ("design_digest", "dry_run=True", "lock")),
            (ground["weather"], ("weather_manifest_name", "prepared Results", "not raw", "hash/timebase")),
            (ground["delivery_zip"], ("Fresh bare .zip", "inline greenfield", "delivery.package_complete")),
            (roof["delivery_zip"], ("Fresh bare .zip", "inline greenfield", "delivery.package_complete")),
            (roof["roof_evidence"], ("Source-backed", "obstacle survey", "not survey proof")),
        ):
            with self.subTest(description=prop.get("description")):
                hint = prop["description"].partition("Keys:")[0]
                for phrase in phrases:
                    self.assertIn(phrase, hint[:95])
        # WeatherRequest is intentionally deferred: follow the live stub to its full field hint.
        uri = "pvsyst://schemas/WeatherRequest"
        self.assertIn(uri, ground["weather"]["description"])
        resource, = asyncio.run(server.read_resource(uri))
        manifest = json.loads(resource.content)["definition"]["properties"]["weather_manifest_name"]
        self.assertIn("Prepared-weather Results manifest", manifest["description"])
        self.assertIn("not raw provider file", manifest["description"])

    def test_llm_pick_batch_codex_resolves_executable_and_reasoning_effort(self):
        captured = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["input"] = kwargs.get("input", "")
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"case_1": "pvsyst_simulate_design"}), stderr=""
            )

        with patch.object(eval_tool_routing.shutil, "which", return_value="C:/Tools/codex.cmd"), \
                patch.object(eval_tool_routing.subprocess, "run", side_effect=_fake_run):
            picked = eval_tool_routing._llm_pick_batch_codex(
                [{"id": "case_1", "prompt": "Design a fixed PV plant"}],
                [{"name": "pvsyst_simulate_design", "description": "Design plant", "inputSchema": {"type": "object"}}],
                model="gpt-6.2-sol",
                reasoning_effort="high",
            )

        self.assertEqual(picked, {"case_1": "pvsyst_simulate_design"})
        self.assertEqual(
            captured["cmd"],
            [
                "C:/Tools/codex.cmd",
                "exec",
                "-m",
                "gpt-6.2-sol",
                "-c",
                "model_reasoning_effort=high",
                "-s",
                "read-only",
                "--ephemeral",
                "-",
            ],
        )
        self.assertIn("inputSchema", captured["input"])

    def test_codex_arg_validation_and_reasoning_effort_scope(self):
        with self.assertRaises(ValueError):
            eval_tool_routing.evaluate(mode="offline", reasoning_effort="high")
        with self.assertRaises(ValueError):
            eval_tool_routing._llm_pick_batch_codex(
                [{"id": "c1", "prompt": "hi"}],
                [{"name": "pvsyst_list_projects", "description": "List", "inputSchema": {}}],
                model="gpt-6.2-sol & calc",
            )
        with self.assertRaises(ValueError):
            eval_tool_routing._llm_pick_batch_codex(
                [{"id": "c1", "prompt": "hi"}],
                [{"name": "pvsyst_list_projects", "description": "List", "inputSchema": {}}],
                reasoning_effort="high;rm",
            )


if __name__ == "__main__":
    unittest.main()
