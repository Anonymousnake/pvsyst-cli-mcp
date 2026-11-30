"""Unit tests validating benchmark coverage and offline tool-routing Top-1 accuracy >= 95%."""
from __future__ import annotations

import unittest

from scripts import eval_tool_routing


class ToolRoutingEvalTests(unittest.TestCase):
    def test_benchmark_cases_cover_cn_and_en_and_reach_95pct_offline(self):
        cases = eval_tool_routing.load_cases()
        self.assertGreaterEqual(len(cases), 25)
        langs = {c.get("lang") for c in cases}
        self.assertEqual(langs, {"zh", "en"})

        report = eval_tool_routing.evaluate(mode="offline", min_accuracy=0.95)
        self.assertEqual(report["tool_count"], 39)
        self.assertGreaterEqual(report["top1_accuracy"], 0.95, report["misses"])
        self.assertTrue(report["passed"], report["misses"])


if __name__ == "__main__":
    unittest.main()
