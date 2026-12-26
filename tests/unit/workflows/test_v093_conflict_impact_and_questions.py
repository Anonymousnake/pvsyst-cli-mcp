"""Unit tests for v0.93 cross-document conflict quantification and decision-first question ranking."""
from __future__ import annotations

from pathlib import Path
import unittest

from pvsyst_auto.workflows._conflict_impact import analyze_conflict_impacts, prioritize_questions
from pvsyst_auto.workflows._project_intake import decision_brief
from pvsyst_auto.workflows.design_facts import resolve_design_facts


def _resolve_and_brief(sources: list[dict], **spec_extra) -> tuple[dict, dict]:
    spec = {"design_sources": {"sources": sources}, **spec_extra}
    resolved, report = resolve_design_facts(Path("."), spec)
    decision_brief(resolved, report)
    return resolved, report


class ConflictImpactAndQuestionsTests(unittest.TestCase):
    def test_flagship_ambiguous_10mw_vs_18000m2_dual_interpretation_and_rank1(self):
        text = (
            "Project capacity: 10 MW\n"
            "Available area: 18000 m2\n"
            "Module model: JKM580N-72HL4\n"
            "Module STC power: 580 Wp\n"
        )
        spec, report = _resolve_and_brief([{"id": "brief", "kind": "assumption", "text": text}])
        self.assertNotIn("target_dc_kw", spec)
        self.assertNotIn("target_dc_kw", report["resolved"])
        ambig_issues = [i for i in report["issues"] if i["field"] == "ambiguous_capacity_kw"]
        self.assertEqual(len(ambig_issues), 1)
        self.assertIn(
            "module STC DC (MWp), inverter nameplate AC (MWac), or grid export limit",
            ambig_issues[0]["message"],
        )
        # Generic target_dc_kw question must not bury the richer ambiguous-capacity blocker.
        self.assertFalse(any(q["field"] == "target_dc_kw" for q in report["questions"]))

        impacts_by_rule = {item["rule"]: item for item in report["conflict_impacts"]}
        self.assertIn("ambiguous_capacity", impacts_by_rule)
        self.assertIn("capacity_vs_area", impacts_by_rule)

        ambig = impacts_by_rule["ambiguous_capacity"]
        by_interp = {s["interpretation"]: s for s in ambig["impact_scenarios"]}
        self.assertEqual(set(by_interp), {"dc_mwp", "ac_mwac"})

        dc = by_interp["dc_mwp"]
        self.assertEqual(dc["dc_kwp"], 10000.0)
        self.assertEqual(dc["implied_ac_kw_range"], [8000.0, 9090.9])
        self.assertEqual(dc["module_count_estimate"], round(10_000_000 / 580))
        self.assertFalse(dc["area_feasible"])
        self.assertGreater(dc["area_deficit_ratio"], 2.5)

        ac = by_interp["ac_mwac"]
        self.assertEqual(ac["ac_kw"], 10000.0)
        self.assertEqual(ac["implied_dc_kwp_range"], [11000.0, 12500.0])
        self.assertEqual(ac["module_count_estimate"], [round(11_000_000 / 580), round(12_500_000 / 580)])
        self.assertFalse(ac["area_feasible"])
        self.assertGreater(ac["area_deficit_ratio"], 2.5)
        self.assertTrue(ambig["missing_documents"])

        area_impact = impacts_by_rule["capacity_vs_area"]
        self.assertEqual(area_impact["field"], "available_area_m2")
        self.assertEqual(area_impact["metrics"]["max_feasible_dc_kw"], 3420.0)
        self.assertGreater(area_impact["metrics"]["shortfall_ratio"], 2.5)
        self.assertEqual(
            {s["scenario"] for s in area_impact["impact_scenarios"]},
            {"cap_to_available_area", "supply_additional_area"},
        )

        top = report["top_decision_question"]
        self.assertIsNotNone(top)
        self.assertEqual(top["impact_rank"], 1)
        self.assertEqual(top["field"], "ambiguous_capacity_kw")
        self.assertEqual(len(top["impact_scenarios"]), 2)
        self.assertTrue(top["missing_documents"])

        by_field = {question["field"]: question for question in report["questions"]}
        self.assertEqual(by_field["ambiguous_capacity_kw"]["impact_rank"], 1)
        self.assertEqual(by_field["available_area_m2"]["impact_rank"], 1)
        self.assertEqual(by_field["tilt"]["impact_rank"], 5)
        self.assertEqual(by_field["dc_wire_length_m"]["impact_rank"], 6)
        indices = {question["field"]: index for index, question in enumerate(report["questions"])}
        self.assertLess(indices["ambiguous_capacity_kw"], indices["tilt"])
        self.assertLess(indices["available_area_m2"], indices["tilt"])
        self.assertLess(indices["tilt"], indices["dc_wire_length_m"])

        summary = report["decision_summary"]
        for key in ("levels", "unresolved", "assumed_or_transcribed"):
            self.assertIn(key, summary)
        self.assertEqual(summary["top_question_field"], "ambiguous_capacity_kw")
        self.assertEqual(summary["conflict_impact_count"], 2)

    def test_inverter_ac_exceeds_grid_export_limit_triggers_blocking_conflict(self):
        text = (
            "Installed capacity: 5.5 MWac\n"
            "Inverter model: SG110CX\n"
            "Inverter nominal AC power: 110 kW\n"
            "Inverter count: 50\n"
            "Grid export limit: 5000 kW\n"
        )
        _, report = _resolve_and_brief([{"id": "grid", "kind": "single_line", "text": text}])
        grid_issues = [i for i in report["issues"] if i["field"] == "grid_export_limit_kw"]
        self.assertEqual(len(grid_issues), 1)
        self.assertIn("500 kW", grid_issues[0]["message"])
        impact = next(c for c in report["conflict_impacts"] if c["rule"] == "inverter_ac_vs_grid_limit")
        self.assertEqual(impact["metrics"]["excess_kw"], 500.0)
        self.assertEqual(impact["metrics"]["excess_pct"], 10.0)
        scenarios = {s["scenario"]: s for s in impact["impact_scenarios"]}
        self.assertEqual(set(scenarios), {"downsize_inverter_ac", "confirm_export_limiting"})
        self.assertEqual(scenarios["downsize_inverter_ac"]["max_inverter_count"], 45)
        self.assertEqual(scenarios["downsize_inverter_ac"]["ac_reduction_pct"], 9.09)
        self.assertEqual(report["top_decision_question"]["field"], "grid_export_limit_kw")
        self.assertEqual(report["top_decision_question"]["impact_rank"], 1)

    def test_weather_year_vs_meter_year_mismatch_blocks_with_checklist(self):
        text = "Weather year: 2022\nMeter year: 2024\n"
        _, report = _resolve_and_brief([{"id": "ops", "kind": "datasheet", "text": text}])
        meter_issues = [i for i in report["issues"] if i["field"] == "meter_year"]
        self.assertEqual(len(meter_issues), 1)
        self.assertIn("cannot certify field-prediction accuracy", meter_issues[0]["message"])
        impact = next(c for c in report["conflict_impacts"] if c["rule"] == "weather_vs_meter_year")
        self.assertEqual(impact["missing_documents"], ["coincident_weather_or_meter_data", "outage_and_curtailment_log"])
        self.assertEqual(report["top_decision_question"]["field"], "meter_year")
        self.assertEqual(report["top_decision_question"]["impact_rank"], 4)

    def test_non_divisible_410_over_18_preserves_module_count_and_enriches_impact(self):
        text = "Module count: 410\nModules per string: 18\n"
        _, report = _resolve_and_brief([{"id": "sld", "kind": "single_line", "text": text}])
        self.assertEqual(report["topology"]["module_count"], 410)
        self.assertEqual(report["topology"]["modules_per_string"], 18)
        impact = next(c for c in report["conflict_impacts"] if c["rule"] == "non_divisible_string_wiring")
        self.assertEqual(impact["field"], "string_count")
        self.assertEqual(impact["metrics"], {"module_count": 410, "modules_per_string": 18, "full_strings": 22, "remainder_modules": 14})
        self.assertEqual(report["top_decision_question"]["field"], "string_count")
        self.assertEqual(report["top_decision_question"]["impact_rank"], 3)

    def test_cross_source_conflict_enrichment_and_select_sources_resolution(self):
        sources = [
            {"id": "drawing_a", "kind": "single_line", "text": "Tilt: 15 deg\n"},
            {"id": "memo_b", "kind": "datasheet", "text": "Tilt: 20 deg\n"},
        ]
        _, report = _resolve_and_brief(sources)
        tilt_impacts = [c for c in report["conflict_impacts"] if c["field"] == "tilt"]
        self.assertEqual(len(tilt_impacts), 1)
        self.assertIn("select_sources['tilt']", tilt_impacts[0]["resolution"])
        self.assertEqual({s["value"] for s in tilt_impacts[0]["impact_scenarios"]}, {15.0, 20.0})

        resolved, report_locked = resolve_design_facts(
            Path("."),
            {"design_sources": {"sources": sources, "select_sources": {"tilt": "drawing_a"}}},
        )
        decision_brief(resolved, report_locked)
        self.assertEqual(resolved["tilt"], 15.0)
        self.assertFalse(any(c["field"] == "tilt" for c in report_locked["conflict_impacts"]))

    def test_prioritize_questions_full_ladder_and_empty_case(self):
        report = {
            "issues": [
                {"field": "grid_export_limit_kw", "message": "grid"},
                {"field": "inverter.max_dc_voltage_v", "message": "vdc"},
                {"field": "string_count", "message": "strings"},
                {"field": "meter_year", "message": "meter"},
            ],
            "conflict_impacts": [
                {"field": "grid_export_limit_kw", "impact_scenarios": [{"scenario": "downsize"}], "missing_documents": ["grid_approval"]},
            ],
        }
        raw_questions = [
            {"field": "dc_wire_length_m", "message": "wire", "priority": "review"},
            {"field": "tilt", "message": "tilt", "priority": "input"},
            {"field": "meter_year", "message": "meter", "priority": "blocker"},
            {"field": "string_count", "message": "strings", "priority": "blocker"},
            {"field": "inverter.max_dc_voltage_v", "message": "vdc", "priority": "blocker"},
            {"field": "grid_export_limit_kw", "message": "grid", "priority": "blocker"},
        ]
        ranked, top = prioritize_questions(report, raw_questions)
        self.assertEqual([q["field"] for q in ranked], [
            "grid_export_limit_kw", "inverter.max_dc_voltage_v", "string_count",
            "meter_year", "tilt", "dc_wire_length_m",
        ])
        self.assertEqual([q["impact_rank"] for q in ranked], [1, 2, 3, 4, 5, 6])
        self.assertEqual(top["field"], "grid_export_limit_kw")
        self.assertEqual(top["missing_documents"], ["grid_approval"])

        empty_ranked, empty_top = prioritize_questions({"issues": [], "conflict_impacts": []}, [])
        self.assertEqual(empty_ranked, [])
        self.assertIsNone(empty_top)

if __name__ == "__main__":
    unittest.main()
