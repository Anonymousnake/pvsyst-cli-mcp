"""Selector calendar economics and publication, with a simulated PVsyst CLI."""
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from pvsyst_auto.workflows import design_selector as selector
from tests.unit.workflows.test_design_selector import _base_spec, _selector_workspace


class SelectorCalendarTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, self.cli, self.store = _selector_workspace(tmp.name)
        self.spec = _base_spec(
            site={"site_dimensions_m": {"length_m": 160, "width_m": 90}},
            architectures=["ground_sheds", "ground_tracker"], include_density_variants=False,
            calendar={"commissioning_month": "2024-01", "load_profile_csv": "load.csv", "phases": [
                {"label": "Early", "mode": "feed_in", "through": "2024-03", "feed_in_tariff": .15},
                {"label": "Later", "mode": "tou", "import_tariff": .22, "feed_in_tariff": .09,
                 "tou_periods": [{"name": "Peak", "hours": [12], "import_rate": .40}]}]},
            report={"output_name": "cmp_cal.html", "excel_output_name": "cmp_cal.xlsx"})
        self.spec["financial"]["project_life_years"] = 3

    def run_selector(self, dry=True):
        return selector.compare_design_options(self.cli, self.store, spec=self.spec, dry_run=dry, confirm=not dry)

    def test_invalid_calendar_fails_before_planning(self):
        self.spec["tariff"]["mode"] = "tou"
        with patch("pvsyst_auto.workflows._design_plan.plan_design_options", side_effect=AssertionError):
            for dry in (True, False):
                with self.assertRaisesRegex(ValueError, "calendar"):
                    self.run_selector(dry)

    def _write_load(self):
        start = datetime(2024, 1, 1)
        (self.ws / "UserData/load.csv").write_text("timestamp,load_kw\n" + "".join(
            f"{(start + timedelta(hours=i)).isoformat()},100\n" for i in range(8784)), encoding="utf-8")

    def test_calendar_ranking_reports(self):
        self._write_load()
        before = {p: p.stat().st_mtime_ns for p in self.ws.rglob("*") if p.is_file()}
        plan = self.run_selector()
        self.assertEqual(plan["status"], "ready", plan.get("issues"))
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.ws.rglob("*") if p.is_file()})
        self.assertFalse(self.cli.simulated)
        evaluate = selector.evaluate_economics
        with patch.object(selector, "evaluate_economics", wraps=evaluate) as economics:
            result = self.run_selector(False)
        self.assertEqual(result["report"]["status"], "generated", result.get("warnings"))
        args = dict(economics.call_args.kwargs)
        self.assertEqual(args.pop("calendar"), self.spec["calendar"])
        direct = {r["label"]: r["financials"] for r in evaluate(**args, calendar=self.spec["calendar"])["scenarios"]}
        rows = result["comparison_table"]
        self.assertEqual(len(rows), 2)
        self.assertGreaterEqual(rows[0]["npv"], rows[1]["npv"])
        for candidate in rows:
            for key in ("npv", "irr_pct", "lcoe", "calendar_summary"):
                self.assertEqual(candidate[key], direct[candidate["label"]][key])
        row = rows[0]
        self.assertEqual(row["npv"], result["recommended_design"]["npv"])
        html = (self.ws / "Results/cmp_cal.html").read_text(encoding="utf8")
        for term in ("selector-comparison", "Peak", "Early", "Later"):
            self.assertIn(term, html)
        path = self.ws / "Results/cmp_cal.xlsx"
        wb = load_workbook(path, read_only=True)
        try:
            self.assertTrue({"Selector Evidence", "Monthly_Schedule", "Phase_Subtotals", "TOU_Periods"} <= set(wb.sheetnames))
            self.assertAlmostEqual(wb["Selector Evidence"]["H2"].value, row["npv"], places=5)
        finally:
            wb.close()

    def test_all_red_calendar_withholds_recommendation_and_tou(self):
        self._write_load()
        simulate = selector.simulate_design

        def block(*args, **kwargs):
            sim = simulate(*args, **kwargs)
            if kwargs["spec"]["scope"] == "ground_tracker":
                return dict(sim, verification_gate={"red_count": 1})
            return dict(sim, native_consumption_verified=False)

        with patch.object(selector, "simulate_design", side_effect=block):
            blocked = self.run_selector(False)
        leader, other = blocked["comparison_table"]
        self.assertEqual((leader["rank"], other["rank"]), (1, 2))
        self.assertGreaterEqual(leader["npv"], other["npv"])
        self.assertEqual(blocked["numeric_top_design"]["label"], leader["label"])
        self.assertIsNone(blocked["recommended_design"])
        self.assertTrue(blocked["diagnostic_only"])
        decision = blocked["evidence_gate"]
        self.assertEqual(decision["numeric_top_label"], leader["label"])
        self.assertTrue(decision["top_blocked_by_gate"])
        self.assertTrue(decision["diagnostic_only"])
        self.assertIsNone(decision["recommended_label"])
        for item in blocked["comparison_table"]:
            self.assertEqual(item["recommendation_role"], "diagnostic_only")
            reason = "verification_gate.red_count=1" if item["architecture"] == "ground_tracker" else "native_consumption_verified=False"
            self.assertIn(reason, item["gate_blockers"])
        self.assertEqual(blocked["report"]["status"], "generated", blocked["warnings"])
        wb = load_workbook(self.ws / "Results/cmp_cal.xlsx", read_only=True)
        try:
            self.assertEqual(wb["Selector Evidence"]["H2"].value, "BLOCKED")
            self.assertNotIn("TOU_Periods", wb.sheetnames)
        finally:
            wb.close()
