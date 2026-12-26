"""Selector reports preserve numeric order but highlight only evidence-eligible options."""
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
        self.assertIn("<td>PASS</td>", (self.results / "cmp.html").read_text(encoding="utf-8"))
        self.assertEqual(preview.call_args.kwargs["layout_preview"]["site_polygon"], record["layout_preview"]["site_polygon"])
        self.assertEqual(res["candidate_previews"][0]["preview_html_name"], "Cmp_01_preview.html")
        self.assertEqual((self.results / "Cmp_01_preview.html").read_text(encoding="utf-8"), "preview fixture")

    def test_compare_routes_live_results_through_evidence_and_preview_writer(self):
        from openpyxl import load_workbook
        from pvsyst_auto.workflows.design_selector import compare_design_options
        from pvsyst_auto.workflows.report import generate_report

        self.results.mkdir()
        candidates, simulations = [], []
        for row in self.rows:
            csv = self.results / row["csv_name"]
            csv.write_text("PVsyst export\n\ndate;E_Grid;EArray;GlobInc;GlobShd;IL_Pmax;PR\n"
                           ";kW;kW;W/m2;kW;kW;ratio\n"
                           + _design_selector_csv_body(row["installed_dc_kw"], 0.82, 1, False), encoding="utf-8")
            candidate = {key: row[key] for key in ("architecture", "label", "installed_dc_kw", "capex_total", "annual_opex")}
            candidates.append(dict(candidate, project="Cmp.PRJ", binding_constraint="area", gcr=0.4,
                                   pitch_m=6.0, installed_ac_kw=row["installed_dc_kw"] / 1.25, dc_ac_ratio=1.25,
                                   simulate_spec={}))
            sim = dict(status="completed", metrics={"grid_energy_kwh": row["installed_dc_kw"] * 0.52 * 0.82 * 9 * 366},
                       scene_preview=row.get("layout_preview") or row.get("scene_preview"),
                       artifacts={"simulate": {"csv": str(csv), "variant": "VC0"}})
            if row["label"] == "Risk<script>":
                sim["native_consumption_verified"] = False
                sim["physical_diagnostics"] = {"findings": [{"severity": "high", "code": self.gate["candidates"][1]["blockers"][0]}]}
            simulations.append((sim, False))
        plan = dict(status="ready", prefix="Cmp", year=2024, surviving=candidates, rejected=[],
                    result={"warnings": [], "issues": [], "candidates": candidates})

        def render_csv_evidence(*, scenarios, **options):
            self.assertEqual([item["label"] for item in scenarios], ["Risk<script>", "Eligible"])
            for item in scenarios:
                self.assertEqual((item.pop("project"), item.pop("variant")), ("Cmp.PRJ", "VC0"))
            return generate_report(scenarios=scenarios, **options)

        with (
            patch("pvsyst_auto.workflows._design_plan.plan_design_options", return_value=plan),
            patch("pvsyst_auto.workflows.design_selector._prepare_shared_weather", return_value=({}, [], {})),
            patch("pvsyst_auto.workflows.progress.run_or_resume_design_candidate", side_effect=simulations),
            patch.object(report, "generate_report", new=render_csv_evidence),
        ):
            store = SimpleNamespace(workspace=self.workspace)
            result = compare_design_options(None, store, spec=self.spec, dry_run=False, confirm=True)
        self.assertEqual(result["status"], "needs_review", result.get("issues"))
        leader, winner = result["comparison_table"]
        self.assertEqual((leader["rank"], winner["rank"]), (1, 2))
        self.assertEqual(result["numeric_top_design"]["label"], leader["label"])
        self.assertEqual(result["recommended_design"]["label"], winner["label"])
        self.assertEqual(result["recommended_design"]["rank"], 2)
        self.assertEqual((leader["label"], winner["label"]), ("Risk<script>", "Eligible"))
        self.assertEqual((leader["recommendation_role"], winner["recommendation_role"]), ("diagnostic_only", "recommended"))
        self.assertIn("native_consumption_verified=False", leader["gate_blockers"])
        decision = result["evidence_gate"]
        self.assertTrue(decision["top_blocked_by_gate"])
        self.assertEqual(decision["numeric_top_label"], leader["label"])
        self.assertEqual(decision["recommended_label"], winner["label"])
        self.assertFalse(result["diagnostic_only"])
        self.assertFalse(decision["diagnostic_only"])
        self.assertTrue(any("native_consumption_verified" in warning and "Eligible" in warning for warning in result["warnings"]))
        res = result["report"]
        self.assertEqual(res["status"], "generated", res.get("issues"))
        self.assertEqual(result["recommended_design"]["preview_html_name"], "Cmp_01_preview.html")
        self.assertEqual((res["recommended_label"], res["diagnostic_only_labels"]), ("Eligible", ["Risk<script>"]))
        doc = (self.results / "cmp.html").read_text(encoding="utf-8")
        self.assertIn("native_consumption_verified=False", doc)
        index = doc.split('id="selector-comparison"', 1)[1].split("</section>", 1)[0]
        for phrase in ("Eligible", "Recommended", "Risk&lt;script&gt;", "Diagnostic Only", "REVIEW", "BLOCKED",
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
            self.assertEqual(evidence[2][4], "Recommended")
            self.assertAlmostEqual(evidence[2][7], winner["npv"], places=5)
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
