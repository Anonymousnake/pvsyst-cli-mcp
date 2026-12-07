"""Unit tests validating benchmark coverage and offline tool-routing Top-1 accuracy >= 95%."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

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
