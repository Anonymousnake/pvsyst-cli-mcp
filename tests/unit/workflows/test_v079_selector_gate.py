"""Evidence eligibility is independent of the numerical ordering."""
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.workflows._selector_gate import evaluate_selector_candidate_gate


class SelectorGateTests(unittest.TestCase):
    def test_lights(self):
        cases = [
            ({}, "green"),
            ({"status": "needs_review", "sizing_mode": "auto_from_components"}, "yellow"),
            ({"verification_gate": {"red_count": 1}}, "red"),
            ({"verification_gate": {"allow_investment_conclusion": False}}, "red"),
            ({"native_consumption_verified": False}, "red"),
            ({"diagnostics": {"findings": [{"code": "CUSTOM", "severity": "high"}]}}, "red"),
            ({"physical_diagnostics": {"findings": [{"code": "CUSTOM", "severity": "critical"}]}}, "red"),
        ]
        for sim, light in cases:
            with self.subTest(sim=sim):
                gate = evaluate_selector_candidate_gate({"label": "candidate", **sim})
                self.assertEqual(gate.confidence_tier, light)
                self.assertEqual(gate.eligible, light != "red")
                self.assertEqual(bool(gate.blockers), light == "red")

    def test_compact_summary_and_csv_are_independent_evidence(self):
        gate = evaluate_selector_candidate_gate({"physical_diagnostics": {
            "max_severity": "critical", "top_findings": [{"code": "ARC", "severity": "critical"}],
        }})
        self.assertIn("ARC", " ".join(gate.blockers))
        # A clean embedded summary must not override an actual CSV fault.
        red = {"findings": [{"code": "LOAD_NOT_ENABLED", "severity": "medium"}]}
        target = "pvsyst_auto.workflows._selector_gate.diagnose_simulation_csv"
        with patch(target, return_value=red):
            gate = evaluate_selector_candidate_gate({"diagnostics": {"findings": []}}, csv_path=Path("run.csv"))
        self.assertFalse(gate.eligible)
        self.assertIn("LOAD_NOT_ENABLED", " ".join(gate.blockers))
        with patch(target, side_effect=ValueError("not a simulation csv")):
            gate = evaluate_selector_candidate_gate({"status": "completed"}, csv_path=Path("stub.csv"))
        self.assertTrue(gate.eligible)
        self.assertEqual(gate.confidence_tier, "yellow")
