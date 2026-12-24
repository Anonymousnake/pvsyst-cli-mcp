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

        summary = report["decision_summary"]
        for key in ("levels", "unresolved", "assumed_or_transcribed"):
            self.assertIn(key, summary)
        self.assertEqual(summary["top_question_field"], "ambiguous_capacity_kw")
        self.assertEqual(summary["conflict_impact_count"], 2)

    def test_ambiguous_capacity_reference_wp_grid_and_ground_scope(self):
        text = (
            "Installed capacity: 5 MW\n"
            "Grid export limit: 4500 kW\n"
            "Inverter model: INV250\n"
            "Inverter nominal AC power: 250 kW\n"
            "Inverter count: 18\n"
        )
        _, report = _resolve_and_brief(
            [{"id": "memo", "kind": "assumption", "text": text}],
            scope="ground_sheds",
        )
        ambig = next(i for i in report["conflict_impacts"] if i["rule"] == "ambiguous_capacity")
        by_interp = {s["interpretation"]: s for s in ambig["impact_scenarios"]}
        self.assertEqual(by_interp["dc_mwp"]["module_wp_basis"], "550-600 Wp reference")
        self.assertIsInstance(by_interp["dc_mwp"]["module_count_estimate"], list)
        self.assertEqual(by_interp["dc_mwp"]["site_class"], "ground")
        self.assertEqual(by_interp["dc_mwp"]["required_area_m2_range"], [round(5_000_000 / 150), round(5_000_000 / 70)])
        self.assertIn("grid_match_note", by_interp["dc_mwp"])
        self.assertIn("grid_match_note", by_interp["ac_mwac"])
        self.assertIn("grid_export_limit_kw", ambig["cross_checks"])
        self.assertIn("inverter.total_nominal_ac_kw", ambig["cross_checks"])

    def test_feasible_rooftop_capacity_has_zero_false_area_alarm(self):
        for dc_kwp, area_m2 in ((207.0, 2100.0), (290.4, 1800.0)):
            with self.subTest(dc_kwp=dc_kwp, area_m2=area_m2):
                text = f"DC capacity: {dc_kwp} kWp\nNet roof area: {area_m2} m2\n"
                spec, report = _resolve_and_brief([{"id": "roof", "kind": "datasheet", "text": text}])
                self.assertEqual(spec.get("target_dc_kw"), dc_kwp)
                self.assertFalse(any(i["field"] == "available_area_m2" for i in report["issues"]))
                self.assertFalse(any(c["rule"] == "capacity_vs_area" for c in report["conflict_impacts"]))

    def test_explicit_infeasible_dc_capacity_triggers_area_gate(self):
        text = "DC capacity: 10 MWp\nRoof area: 18000 m2\n"
        _, report = _resolve_and_brief([{"id": "plan", "kind": "datasheet", "text": text}])
        area_impacts = [c for c in report["conflict_impacts"] if c["rule"] == "capacity_vs_area"]
        self.assertEqual(len(area_impacts), 1)
        self.assertAlmostEqual(area_impacts[0]["metrics"]["shortfall_ratio"], 2.92, places=2)
        self.assertEqual(report["top_decision_question"]["field"], "available_area_m2")
        self.assertEqual(report["top_decision_question"]["impact_rank"], 1)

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

    def test_inverter_ac_within_grid_export_tolerance_passes(self):
        text = (
            "Inverter model: SG100CX\n"
            "Inverter nominal AC power: 101 kW\n"
            "Inverter count: 50\n"
            "Grid export limit: 5000 kW\n"
        )
        _, report = _resolve_and_brief([{"id": "grid", "kind": "single_line", "text": text}])
        self.assertFalse(any(i["field"] == "grid_export_limit_kw" for i in report["issues"]))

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

    def test_coincident_weather_and_meter_year_has_no_conflict(self):
        _, report = _resolve_and_brief([{"id": "ops", "kind": "datasheet", "text": "Weather year: 2024\nMeter year: 2024\n"}])
        self.assertFalse(any(i["field"] == "meter_year" for i in report["issues"]))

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

    def test_design_min_temp_resolved_without_mutating_spec(self):
        spec, report = _resolve_and_brief([{"id": "site", "kind": "datasheet", "text": "Design minimum temperature: -12 °C\n"}])
        self.assertIn("design_min_temp_c", report["resolved"])
        self.assertNotIn("design_min_temp_c", spec)
        fact = next(f for f in report["facts"] if f["id"] == report["resolved"]["design_min_temp_c"])
        self.assertEqual(fact["value"], -12.0)

    def test_question_prioritization_orders_rank1_before_missing_tilt_and_dc_wire(self):
        text = "Project capacity: 10 MW\nAvailable area: 18000 m2\n"
        _, report = _resolve_and_brief([{"id": "brief", "kind": "assumption", "text": text}])
        by_field = {q["field"]: q for q in report["questions"]}
        indices = {q["field"]: idx for idx, q in enumerate(report["questions"])}

        self.assertEqual(by_field["ambiguous_capacity_kw"]["impact_rank"], 1)
        self.assertEqual(by_field["available_area_m2"]["impact_rank"], 1)
        self.assertEqual(by_field["tilt"]["impact_rank"], 5)
        self.assertEqual(by_field["dc_wire_length_m"]["impact_rank"], 6)
        self.assertLess(indices["ambiguous_capacity_kw"], indices["tilt"])
        self.assertLess(indices["available_area_m2"], indices["tilt"])
        self.assertLess(indices["tilt"], indices["dc_wire_length_m"])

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

    def test_direct_analyze_conflict_impacts_api_contract(self):
        report = {"issues": [], "conflicts": [], "facts": []}
        values = {
            "ambiguous_capacity_kw": {"id": "f1", "field": "ambiguous_capacity_kw", "value": 10000.0},
            "available_area_m2": {"id": "f2", "field": "available_area_m2", "value": 18000.0, "source": {"label": "roof area"}},
            "module.pnom_wp": {"id": "f3", "field": "module.pnom_wp", "value": 580.0},
        }
        impacts = analyze_conflict_impacts({}, report, values)
        self.assertEqual(len(impacts), 2)
        self.assertEqual(len(report["conflict_impacts"]), 2)


if __name__ == "__main__":
    unittest.main()
