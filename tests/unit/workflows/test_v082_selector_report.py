"""Selector reports preserve numeric order but highlight only evidence-eligible options."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.workflows import _selector_report as report
from tests.unit.workflows.test_design_selector import _base_spec, _design_selector_csv_body


class SelectorReportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve()
        self.results = self.workspace / "Results"
        self.spec = _base_spec(site={}, project_prefix="Cmp", report={
            "include_3d_layout": True, "output_name": "cmp.html", "excel_output_name": "cmp.xlsx",
            "language": "en", "plotlyjs": "cdn"})
        self.rows = [dict(label="Eligible", installed_dc_kw=50, capex_total=200000, annual_opex=5000,
                          architecture="ground_sheds", csv_name="normal.csv", rank=2,
                          layout_preview={"site_polygon": [[0, 0], [5, 0], [0, 6]]}),
                     dict(label="Risk<script>", installed_dc_kw=100, capex_total=10000, annual_opex=10,
                          architecture="ground_tracker", csv_name="red.csv", rank=1,
                          scene_preview={"site_polygon": [[0, 0], [50, 0], [0, 60]]})]
        self.gate = {"recommended_label": "Eligible", "candidates": [
            {"label": "Eligible", "eligible": True}, {"label": "Risk<script>", "eligible": False,
             "blockers": ["Unverified <script> " + str(self.workspace / "Results" / "evidence.csv")]}]}

    def build(self, dry=False):
        return report.build_selector_comparison_report(
            workspace=self.workspace, store=None, spec=self.spec, candidates=self.rows, gate_result=self.gate,
            economics={"scenarios": [{"label": r["label"], "financials": {"npv": 100 * i}}
                                     for i, r in enumerate(self.rows, 1)]}, dry_run=dry)

    def test_dry_plan_has_no_writes_or_renderer_dependencies(self):
        with patch.object(report, "generate_report", side_effect=AssertionError):
            plan = self.build(True)
        self.assertEqual((plan["status"], plan["output_name"], plan["excel_output_name"]),
                         ("planned", "cmp.html", "cmp.xlsx"))
        self.assertEqual([r["preview_html_name"] for r in plan["candidate_previews"]],
                         ["Cmp_02_preview.html", "Cmp_01_preview.html"])
        self.assertFalse(self.results.exists())
        self.spec.pop("report")
        self.assertIsNone(self.build())

    def test_unsafe_unreserved_and_overlapping_names_fail_before_writing(self):
        for name in ("../escape.html", "Other_01_preview.html", "cmp.html"):
            self.rows[0]["preview_html_name"] = name
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.build(True)
        self.rows[0].pop("preview_html_name")
        self.spec["report"].update(interactive_3d_name="cmp.html")
        with self.assertRaises(ValueError):
            self.build(True)
        self.assertFalse(self.results.exists())

    def test_completed_house_manifest_is_bound_before_creating_previews(self):
        self.results.mkdir()
        csv = self.results / "house.csv"
        csv.write_text("fixture", encoding="utf-8")
        path = self.results / "Cmp_house_task.json"
        record = {"request_summary": {"new_project": "Cmp.PRJ"}, "variant": "VC0",
                  "artifacts": {"csv": str(csv)}, "status": "prepared",
                  "layout_preview": {"site_polygon": [[0, 0], [4, 0], [0, 5]]}}
        self.rows = [dict(label="Eligible", csv_name="house.csv", project="Cmp.PRJ", variant="VC0",
                          installed_dc_kw=50, architecture="roof", house_run_manifest=str(path))]
        self.spec["report"].pop("excel_output_name")
        path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "completed house run"):
            self.build()
        record["status"] = "completed"
        path.write_text(json.dumps(record), encoding="utf-8")

        def render(**opts):
            out = self.results / opts["output_name"]
            self.assertEqual(opts["scenarios"][0]["house_run_manifest"], path.name)
            out.write_text("<html><body></body></html>", encoding="utf-8")
            return {"status": "generated", "report_path": str(out)}

        with patch.object(report, "generate_report", side_effect=render), patch.object(
            report, "render_report_preview_html_staged", return_value=("preview fixture", {})
        ) as preview:
            res = self.build()
        self.assertEqual(preview.call_args.kwargs["layout_preview"]["site_polygon"], record["layout_preview"]["site_polygon"])
        self.assertEqual(res["candidate_previews"][0]["preview_html_name"], "Cmp_01_preview.html")
        self.assertEqual((self.results / "Cmp_01_preview.html").read_text(encoding="utf-8"), "preview fixture")

    def test_compare_routes_live_results_through_evidence_and_preview_writer(self):
        from pvsyst_auto.workflows.design_selector import compare_design_options

        self.results.mkdir()
        self.spec["report"].pop("excel_output_name")
        base = dict(project="P.PRJ", binding_constraint="area", gcr=0.4, pitch_m=6.0, installed_ac_kw=40,
                    installed_dc_kw=50, dc_ac_ratio=1.25, capex_total=100, annual_opex=2, simulate_spec={})
        candidates = [{**base, "architecture": r["architecture"], "label": r["label"]} for r in self.rows]
        sim = []
        for i, r in enumerate(self.rows):
            csv = self.results / r["csv_name"]
            csv.write_text("fixture", encoding="utf-8")
            sim.append((dict(status="completed", metrics={"grid_energy_kwh": 100}, native_consumption_verified=i == 0,
                             scene_preview=r.get("layout_preview") or r.get("scene_preview"),
                             artifacts={"simulate": {"csv": str(csv), "variant": "VC0"}}), False))
        fin = dict(lcoe=1, simple_payback_years=2, irr_pct=3, discounted_payback_years=4, year1_net_benefit=5)
        econ = {"scenarios": [{"label": r["label"], "financials": {**fin, "npv": n}}
                              for r, n in zip(self.rows, (100, 1000))]}

        def render(**kwargs):
            out = self.results / kwargs["output_name"]
            out.write_text("<html><body></body></html>", encoding="utf-8")
            return {"status": "generated", "report_path": str(out)}

        root = "pvsyst_auto.workflows."
        with ExitStack() as stack:
            for target, kw in [
                ("_design_plan.plan_design_options", dict(return_value=dict(status="ready", prefix="Cmp",
                    year=2024, surviving=candidates, rejected=[], result={"warnings": [], "issues": []}))),
                ("design_selector._prepare_shared_weather", dict(return_value=({}, [], {}))),
                ("progress.run_or_resume_design_candidate", dict(side_effect=sim)),
                ("_selector_gate._csv_diagnostics", dict(side_effect=ValueError("mock CSV"))),
                ("design_selector.evaluate_economics", dict(return_value=econ)),
                ("_selector_report.generate_report", dict(side_effect=render)),
                ("_selector_report.render_report_preview_html_staged", dict(return_value=("scene", {}))),
            ]:
                stack.enter_context(patch(root + target, **kw))
            result = compare_design_options(None, SimpleNamespace(workspace=self.workspace),
                                            spec=self.spec, dry_run=False, confirm=True)
        self.assertEqual(result["numeric_top_design"]["label"], "Risk<script>")
        self.assertEqual(result["recommended_design"]["label"], "Eligible")
        self.assertEqual(result["report"]["recommended_label"], "Eligible")
        self.assertEqual(result["recommended_design"]["preview_html_name"], "Cmp_01_preview.html")
        self.assertIn("native_consumption_verified=False", (self.results / "cmp.html").read_text(encoding="utf-8"))

    def test_two_candidate_report_artifacts(self):
        from openpyxl import load_workbook

        self.results.mkdir()
        for row in self.rows:
            text = ("PVsyst export\n\n"
                    "date;E_Grid;EArray;GlobInc;GlobShd;IL_Pmax;PR\n"
                    ";kW;kW;W/m2;kW;kW;ratio\n"
                    + _design_selector_csv_body(row["installed_dc_kw"], 0.82, 1, False))
            (self.results / row["csv_name"]).write_text(text, encoding="utf-8")
        with patch.object(report, "generate_report", wraps=report.generate_report) as render:
            res = self.build()
        self.assertEqual([x["label"] for x in render.call_args.kwargs["scenarios"]], ["Risk<script>", "Eligible"])
        self.assertEqual((res["status"], res["recommended_label"], res["diagnostic_only_labels"]),
                         ("generated", "Eligible", ["Risk<script>"]))
        doc = (self.results / "cmp.html").read_text(encoding="utf-8")
        index = doc.split('id="selector-comparison"', 1)[1].split("</section>", 1)[0]
        for phrase in ("Eligible", "Recommended", "Risk&lt;script&gt;", "Diagnostic Only", "PASS", "BLOCKED",
                       "Unverified &lt;script&gt;"):
            self.assertIn(phrase, index)
        self.assertNotIn(str(self.workspace), doc)
        self.assertNotIn("Risk<script>", doc)
        for item in res["candidate_previews"]:
            name = item["preview_html_name"]
            self.assertEqual(name, Path(name).name)
            self.assertIn(f'href="{name}"', index)
            self.assertTrue((self.results / name).is_file())
        wb = load_workbook(self.results / "cmp.xlsx", read_only=True)
        try:
            evidence = list(wb["Selector Evidence"].values)
            self.assertEqual(evidence[1][:5], ("Risk<script>", "ground_tracker", 100, "BLOCKED", "Diagnostic Only"))
            self.assertEqual(evidence[1][7:11], ("BLOCKED",) * 4)
            self.assertEqual((evidence[2][4], evidence[2][7]), ("Recommended", 100))
            # Check the base report's ranking, not just the additional evidence sheet.
            self.assertTrue(any(row[0] == "BLOCKED" and row[1] == "Risk<script>" and
                                all(str(cell).startswith("BLOCKED") for cell in row[3:8])
                                for sheet in wb if sheet.title != "Selector Evidence"
                                for row in sheet.values if len(row) >= 8))
        finally:
            wb.close()
        with self.assertRaises(FileExistsError):
            self.build()


if __name__ == "__main__":
    unittest.main()
