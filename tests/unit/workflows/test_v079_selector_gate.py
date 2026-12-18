"""Evidence eligibility is independent of the numerical ordering."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.workflows._selector_gate import evaluate_selector_candidate_gate, select_gated_winner
from pvsyst_auto.workflows.design_selector import compare_design_options


class SelectorGateTests(unittest.TestCase):
    def test_lights(self):
        cases = [
            ({}, "green"),
            ({"status": "needs_review", "sizing_mode": "auto_from_components"}, "yellow"),
            ({"verification_gate": {"red_count": 1}}, "red"),
            ({"verification_gate": {"allow_investment_conclusion": False}}, "red"),
            ({"native_consumption_verified": False}, "red"),
        ]
        for key in ("diagnostics", "physical_diagnostics"):
            for severity in ("critical", "high"):
                cases.append(({key: {"findings": [{"code": "CUSTOM", "severity": severity}]}}, "red"))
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
        with patch(target, return_value=red) as diagnose:
            gate = evaluate_selector_candidate_gate({"diagnostics": {"findings": []}}, csv_path=Path("run.csv"))
        diagnose.assert_called_once()
        self.assertFalse(gate.eligible)
        self.assertIn("LOAD_NOT_ENABLED", " ".join(gate.blockers))
        with patch(target, side_effect=ValueError("not a simulation csv")):
            gate = evaluate_selector_candidate_gate({"status": "completed"}, csv_path=Path("stub.csv"))
        self.assertTrue(gate.eligible)
        self.assertEqual(gate.confidence_tier, "yellow")

    def test_red_leader_and_all_red(self):
        for all_red in (False, True):
            with self.subTest(all_red=all_red):
                rows = [{"label": "A", "npv": 9, "rank": 1}, {"label": "B", "npv": 7, "rank": 2}]
                gates = {r["label"]: evaluate_selector_candidate_gate({
                    "label": r["label"], "native_consumption_verified": r["label"] == "B" and not all_red,
                }) for r in rows}
                winner, decision = select_gated_winner(rows, gates, rank_by="npv", any_defined=True)
                self.assertEqual([r["rank"] for r in rows], [1, 2])
                self.assertEqual(decision.numeric_top_label, "A")
                self.assertTrue(decision.top_blocked_by_gate)
                self.assertIn("native_consumption_verified", " ".join(rows[0]["gate_blockers"]))
                self.assertEqual(rows[0]["recommendation_role"], "diagnostic_only")
                self.assertEqual(decision.diagnostic_only, all_red)
                self.assertEqual(winner, None if all_red else rows[1])
                self.assertEqual(rows[1]["recommendation_role"], "diagnostic_only" if all_red else "recommended")

    def test_compare_reports_blocked_numeric_leader(self):
        def stub(name, **kw):
            patcher = patch(name, **kw)
            obj = patcher.start()
            self.addCleanup(patcher.stop)
            return obj

        root = "pvsyst_auto.workflows."
        base = dict(architecture="ground_sheds", project="P", binding_constraint="area", gcr=0.4,
                    pitch_m=6.0, installed_dc_kw=12, installed_ac_kw=10, dc_ac_ratio=1.2,
                    capex_total=100, annual_opex=2, simulate_spec={})
        plan = dict(status="ready", prefix="P", year=2024, surviving=[dict(base, label=k) for k in "AB"],
                    rejected=[], result={"warnings": [], "issues": []})
        stub(root + "_design_plan.plan_design_options", return_value=plan)
        stub(root + "design_selector._prepare_shared_weather", return_value=({}, [], {}))
        simulate = stub(root + "progress.run_or_resume_design_candidate", side_effect=[
            (dict(status="completed", metrics={"grid_energy_kwh": n},
                  native_consumption_verified=(n == 20)), False) for n in (30, 20)])
        fin = dict(lcoe=1, irr_pct=2, simple_payback_years=3, discounted_payback_years=4, year1_net_benefit=5)
        stub(root + "design_selector.evaluate_economics", return_value={"scenarios": [
            dict(label=k, financials=dict(fin, npv=n)) for k, n in (("A", 9), ("B", 7))]})
        result = compare_design_options(None, SimpleNamespace(workspace=Path(".")), spec={
            "weather": {}, "financial": {}, "tariff": {}, "rank_by": "npv",
        }, dry_run=False, confirm=True)
        self.assertEqual(result["numeric_top_design"]["label"], "A")
        self.assertEqual(result["recommended_design"]["label"], "B")
        self.assertEqual(result["evidence_gate"]["recommended_label"], "B")
        self.assertFalse(result["diagnostic_only"])
        self.assertTrue(any("native_consumption_verified" in w and "B" in w for w in result["warnings"]))
        self.assertEqual([r["rank"] for r in result["comparison_table"]], [1, 2])

        simulate.side_effect = [(dict(status="completed", metrics={"grid_energy_kwh": n},
                                      verification_gate={"red_count": 1}), False) for n in (30, 20)]
        result = compare_design_options(None, SimpleNamespace(workspace=Path(".")), spec={
            "weather": {}, "financial": {}, "tariff": {}, "rank_by": "npv",
        }, dry_run=False, confirm=True)
        self.assertIsNone(result["recommended_design"])
        self.assertTrue(result["diagnostic_only"])
        self.assertEqual(result["numeric_top_design"]["label"], "A")
        self.assertEqual([r["rank"] for r in result["comparison_table"]], [1, 2])
