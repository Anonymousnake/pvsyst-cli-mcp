"""A numerical leader is not an investment or equipment recommendation."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from pvsyst_auto.workflows import _selector_report, closed_loop_verify, optimize
from pvsyst_auto.workflows._handover_documents import _primary_econ_financials
from tests.unit.core.test_verification_gate import _clean_diag, _finding_diag, _write_clean_csv
from tests.unit.workflows.test_v084_handover_audit import _documents


class RecommendationScopeTests(unittest.TestCase):
    def _report(self, workspace, label, scope, *, yellow=0, status="completed"):
        results = workspace / "Results"
        results.mkdir(exist_ok=True)
        (results / "base.csv").write_text("fixture", encoding="utf-8")

        def generate(**kwargs):
            (results / "Report.html").write_text("<header></header>", encoding="utf-8")
            wb = Workbook()
            wb.save(results / "Report.xlsx")
            wb.close()
            return {}

        candidate = dict(label="Solar", csv_name="base.csv", sim_status=status, year1_energy_kwh=345.5)
        gate = dict(recommended_label=label, candidates=[dict(label="Solar", eligible=True, yellow_count=yellow)])
        with patch.object(_selector_report, "generate_report", side_effect=generate):
            _selector_report.build_selector_comparison_report(
                workspace=workspace, store=None, dry_run=False, comparison_scope=scope,
                spec=dict(project_prefix="Test", report=dict(output_name="Report.html",
                          excel_output_name="Report.xlsx", overwrite=True)),
                candidates=[candidate], gate_result=gate,
                economics=dict(scenarios=[dict(label="Solar", financials=dict(npv=123))]))
        wb = load_workbook(results / "Report.xlsx")
        try:
            rows = list(wb["Selector Evidence"].values)
        finally:
            wb.close()
        return (results / "Report.html").read_text(encoding="utf-8"), rows

    def test_scoped_html_and_workbook_mark_yellow_and_unsimulated(self):
        with TemporaryDirectory() as td:
            for yellow, status in ((1, "completed"), (0, "needs_review")):
                doc, rows = self._report(Path(td), "Solar", dict(unsimulated_labels=["West<one>"],
                    planned_count=2, simulated_count=1), yellow=yellow, status=status)
                self.assertEqual(rows[1][3:5], ("REVIEW", "Scoped Subset Leader (Unsimulated Contenders)"))
                self.assertIn("West&lt;one&gt;", doc)
                self.assertIn(rows[1][4], doc)
                self.assertIn("Unsimulated contenders: West<one>", [r[0] for r in rows])
                self.assertNotIn("Recommended", doc)

    def test_withheld_keeps_diagnostic_evidence(self):
        with TemporaryDirectory() as td:
            doc, rows = self._report(Path(td), None, {})
            self.assertIn("Recommendation Withheld", doc)
            self.assertIn("Recommendation Withheld", [r[0] for r in rows])
            self.assertEqual((rows[1][7], rows[1][11]), (123, 345.5))

    def test_ab_operational_and_investment_choices_are_distinct(self):
        diag = _finding_diag("INVERTER_CURRENT_LIMIT", "high", 2.5, 1)
        for executor in (None, lambda _: dict(diagnostics=diag)):
            result = closed_loop_verify.run_closed_loop_verification(baseline_diagnostics=diag, retry_executor=executor)
            for choice in ([result, result["ab_comparison"]] if executor else [result]):
                self.assertEqual(choice["active_variant"], "A")
                self.assertTrue(choice["recommendation_withheld"])
                self.assertEqual(choice["active_variant"], choice["recommended_variant"])
                self.assertIsNone(choice["investment_recommended_variant"])
            self.assertIn("No Eligible Variant (Diagnostic Only)", closed_loop_verify.render_ab_retry_html(result, language="en"))
        allowed = closed_loop_verify.run_closed_loop_verification(baseline_diagnostics=_clean_diag())
        self.assertEqual(allowed["recommended_variant"], "A")
        self.assertEqual(allowed["investment_recommended_variant"], "A")
        self.assertFalse(allowed["recommendation_withheld"])

    def test_partial_gate_and_baseline_dispatch_have_conservative_labels(self):
        banner = closed_loop_verify.render_confidence_gate_html({"verdict_en": "Partial"}, language="en")
        self.assertIn("YELLOW", banner)
        self.assertNotIn("engineering_grade", banner)
        acct = {"pvsyst_native_pv_only": {"year1_energy_kwh": 12}}
        label = "Modelled PV-Only Dispatch (Baseline CSV — Not Stage-2 Native BESS)"
        self.assertIn(label, closed_loop_verify.render_dual_accounting_html(acct, language="en"))
        self.assertIn(label, closed_loop_verify.render_dual_accounting_html(
            dict(acct, stage2_verified_count=1, recommendation_scope="screening"), language="en"))
        self.assertNotIn(label, closed_loop_verify.render_dual_accounting_html(
            dict(acct, stage2_verified_count=1, recommendation_scope="verified_subset"), language="en"))

    def test_handover_scenario_is_selected_by_label_not_position(self):
        rows = [dict(label="A", financials={"npv": 1}), dict(label="B", financials={"npv": 2})]
        self.assertEqual(_primary_econ_financials(dict(economics=dict(scenarios=rows))), {})
        self.assertEqual(_primary_econ_financials(dict(economics=dict(scenarios=rows[:1]))), {"npv": 1})
        self.assertEqual(_primary_econ_financials(dict(economics=dict(best_scenario="B", scenarios=rows))), {"npv": 2})
        self.assertEqual(_primary_econ_financials(dict(selected_scenario="A",
            economics=dict(best_scenario="B", scenarios=rows))), {"npv": 1})

    def test_handover_red_flags_withhold_financial_projections(self):
        for gate in (dict(traffic_light="red"), dict(allow_investment_conclusion=False),
                     dict(suppress_financial_headlines=True), dict(confidence_tier="blocked_diagnostic_only"),
                     dict(gate_status="red"), dict(eligible_for_headline=False)):
            for payload in (gate, dict(verification_gate=gate)):
                with self.subTest(payload=payload):
                    settlement = dict(cycles=1, baseline_bill_total=80, solar_bill_total=75, storage_bill_total=70,
                                      monthly_rows=[dict(month="2025-01", baseline_bill=80, solar_bill=75,
                                                         storage_bill=70, total_savings=10)])
                    _, docs = _documents(dict(payload, financing_summary={"npv": 22}, tax_summary={"tax": 2},
                                              meter_settlement=settlement, demand_charge_summary={"savings": 2},
                                              load_profile_summary={"kwh": 20}))
                    meter = docs["engineering/meter_validation.json"]["meter_validation"]["settlement"]
                    self.assertFalse({"annual_savings", "baseline_bill_total", "solar_bill_total", "storage_bill_total"}
                                     & meter.keys())
                    row = meter["monthly_rows"][0]
                    self.assertEqual(row["month"], "2025-01")
                    self.assertFalse({"total_savings", "baseline_bill", "solar_bill", "storage_bill"} & row.keys())
                    summary = docs["engineering/summary.json"]["engineering_summary"]
                    self.assertEqual(summary["meter_validation"]["settlement"], meter)
                    self.assertFalse({"financing_summary", "tax_summary", "demand_charge_summary"} & summary.keys())
                    self.assertEqual(summary["load_profile_summary"]["kwh"], 20)

    def test_screening_withheld_zero_and_verified_storage_headlines(self):
        winner = dict(label="200", strategy="self_consumption", bess_kwh=200, pcs_kw=50, npv=1500, irr_pct=3)
        for scope in ("screening", "withheld", "full", "verified_subset"):
            summary = {}
            decision = dict(scope=scope, selected=None if scope == "withheld" else winner)
            optimize._storage_headline(summary, dict(recommendation=decision, best=winner), False)
            if scope == "screening":
                self.assertIsNone(summary["recommended_bess"])
                self.assertEqual(summary["bess_screening_leader"], winner)
                self.assertTrue(summary["bess_recommendation_note"].startswith("Stage-1 screening only"))
            elif scope == "withheld":
                self.assertNotIn("recommended_bess", summary)
                self.assertNotIn("bess_screening_leader", summary)
                self.assertEqual(summary["bess_recommendation_scope"], "withheld")
            else:
                self.assertEqual(summary["recommended_bess"], winner)
        for blocked, kwh in ((False, 0), (True, 200)):
            summary = {}
            optimize._storage_headline(summary, dict(recommendation=dict(scope="full", selected=dict(winner, bess_kwh=kwh))), blocked)
            if blocked:
                self.assertNotIn("recommended_bess", summary)
                self.assertEqual(summary["bess_recommendation_scope"], "withheld")
            else:
                self.assertIsNone(summary["recommended_bess"])

    def test_conflicting_meter_withholds_customer_side_conclusion(self):
        with TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            _write_clean_csv(ws / "Results" / "base.csv")
            spec = dict(study_name="Meter", installed_dc_kw=100, existing_csv="base.csv",
                        financial=dict(capex_per_kw=1000), tariff=dict(mode="self_consumption_flat", import_tariff=1),
                        meter_comparison=dict(status="blocked", meter_boundary="ac_meter", reason="Boundary conflict"))
            res = optimize.run_feasibility_study(SimpleNamespace(workspace=ws), SimpleNamespace(components=None),
                                                 spec=spec, dry_run=False, confirm=True)
            self.assertTrue(res["executive_summary"]["meter_boundary_conflict"])
            self.assertTrue(res["executive_summary"]["investment_conclusion_blocked"])
            self.assertNotIn("npv", res["executive_summary"])
            self.assertTrue(any("Meter boundary" in w for w in res["warnings"]))
            self.assertTrue(optimize._meter_conflict({"comparison_status": "blocked"}))
            self.assertFalse(optimize._meter_dependent({"tariff": {"mode": "feed_in"}}))
