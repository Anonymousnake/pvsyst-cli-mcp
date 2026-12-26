"""Offline contract tests for v0.55.0 low-information ranged DesignIntent and formal simulation gate."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from pvsyst_auto.api.schemas_design import DesignOptionsRequest
from pvsyst_auto.modeling.intent import evaluate_ranged_intent, validate_intent_assumptions
from pvsyst_auto.workflows.design_selector import compare_design_options
from tests.unit.workflows.test_v054_sharding_and_aggregation import _seed_workspace


def _base_compare_spec(intent_assumptions: list[dict]) -> dict:
    return {
        "project_prefix": "V055Intent",
        "year": 2024,
        "site": {"site_area_m2": 8000.0, "latitude_deg": 46.2},
        "module": {"file_name": "LabPV_550W.PAN"},
        "inverter": {"file_name": "LabInv_100kW.OND"},
        "weather": {"mode": "existing", "sit_name": "Geneva.SIT", "met_name": "Geneva.MET"},
        "architectures": ["ground_sheds", "ground_tracker"],
        "include_density_variants": False,
        "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
        "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09},
        "rank_by": "npv",
        "intent_assumptions": intent_assumptions,
    }


class RangedIntentUnitTests(unittest.TestCase):
    def test_validation_rejects_bad_fields_and_preserves_explicit_zero_base(self):
        items, diags = validate_intent_assumptions([
            {"field": "yield_uncertainty_pct", "low": -10.0, "base": 0.0, "high": 10.0, "confirmed": False},
            {"field": "architecture_capex.ground_tracker", "low": 750.0, "high": 1150.0, "confirmed": False},
        ])
        self.assertEqual(diags, [])
        self.assertEqual(items[0].base, 0.0)
        self.assertEqual(items[0].effective_impact, "high")
        self.assertEqual(items[1].arch_target, "ground_tracker")

        invalid = [
            {"field": "unknown_knob", "low": 1.0, "high": 2.0},
            {"field": "architecture_capex.bogus_arch", "low": 500.0, "high": 700.0},
            {"field": "tariff_rate", "low": 0.15, "high": 0.05},
            {"field": "discount_rate", "low": 5.0, "high": 7.0, "confirmed": "false"},
            {"field": "yield_uncertainty_pct", "low": -120.0, "high": 5.0},
        ]
        for assumptions in (
            invalid,
            [{"field": "tariff_rate", "low": 0, "high": 1, "impact": ""}],
            [{"field": "tariff_rate", "low": 0, "high": 1, "base": 1.0 + 1e-13}],
        ):
            with self.subTest(assumptions=assumptions):
                items, diagnostics = validate_intent_assumptions(assumptions)
                self.assertFalse(items)
                self.assertEqual(len(diagnostics), len(assumptions))

    def test_sensitivity_detects_winner_flip_and_sorts_questions_first(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        ws = Path(folder.name)
        base_rows = [
            {
                "label": "Sheds", "architecture": "ground_sheds", "metric_source": "estimated_proxy",
                "installed_dc_kw": 500.0, "year1_energy_kwh": 650000.0, "capex_total": 375000.0,
                "annual_opex": 6000.0, "npv": 340000.0, "lcoe": 0.045, "irr_pct": 14.0, "simple_payback_years": 7.0,
            },
            {
                "label": "Tracker", "architecture": "ground_tracker", "metric_source": "estimated_proxy",
                "installed_dc_kw": 480.0, "year1_energy_kwh": 750000.0, "capex_total": 430000.0,
                "annual_opex": 7500.0, "npv": 370000.0, "lcoe": 0.043, "irr_pct": 14.5, "simple_payback_years": 7.1,
            },
        ]
        spec = {
            "rank_by": "npv",
            "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09},
        }
        assumptions, diags = validate_intent_assumptions([
            {"field": "opex_per_kw_year", "low": 10.0, "high": 12.0, "impact": "low", "confirmed": False},
            {"field": "architecture_capex.ground_tracker", "low": 700.0, "high": 1250.0, "confirmed": False},
        ])
        self.assertEqual(diags, [])
        ev = evaluate_ranged_intent(base_rows, assumptions, spec=spec, workspace=ws)
        qs = ev["decision_flipping_questions"]
        self.assertEqual(qs[0]["field"], "architecture_capex.ground_tracker")
        self.assertTrue(qs[0]["flips_winner"])
        self.assertNotEqual(qs[0]["winner_at_low"], qs[0]["winner_at_high"])
        self.assertFalse(ev["intent_status"]["ready_for_formal_simulation"])
        self.assertEqual(ev["intent_status"]["unconfirmed_blocking_fields"], ["architecture_capex.ground_tracker"])
        by_lbl = {r["label"]: r for r in ev["ranged_options"]}
        self.assertTrue(by_lbl["Sheds"]["can_win"])
        self.assertTrue(by_lbl["Tracker"]["can_win"])

    def test_compare_design_options_dry_run_and_formal_gate_blocks_before_cli(self):
        _, store, cli = _seed_workspace(self)
        spec_unconfirmed = _base_compare_spec([
            {"field": "tariff_rate", "low": 0.05, "high": 0.14, "unit": "USD/kWh", "confirmed": False},
            {"field": "architecture_capex.ground_tracker", "low": 700.0, "high": 1350.0, "unit": "USD/kWp", "confirmed": False},
        ])
        # Schema validation passes cleanly
        req = DesignOptionsRequest.model_validate(spec_unconfirmed)
        self.assertEqual(len(req.intent_assumptions), 2)

        # 1. dry_run=True computes ranged options & decision_flipping_questions without blocking
        dry = compare_design_options(cli, store, spec=spec_unconfirmed, dry_run=True)
        self.assertEqual(dry["status"], "ready", dry)
        self.assertIn("ranged_options", dry)
        self.assertIn("decision_flipping_questions", dry)
        self.assertFalse(dry["intent_status"]["ready_for_formal_simulation"])

        with patch("pvsyst_auto.workflows.design_selector.simulate_design") as simulate:
            blocked = compare_design_options(cli, store, spec=spec_unconfirmed, dry_run=False, confirm=True)
        self.assertEqual((blocked["status"], blocked["stage"]), ("blocked", "intent_gate"))
        self.assertTrue(blocked["unconfirmed_assumptions"])
        self.assertTrue(all(call.kwargs.get("dry_run", True) for call in simulate.call_args_list))

    def test_schema_rejects_inverted_intent_bounds(self):
        with self.assertRaises(ValidationError):
            DesignOptionsRequest.model_validate(_base_compare_spec([
                {"field": "tariff_rate", "low": 0.20, "high": 0.05},
            ]))

    def test_intent_gate_rejects_conflicting_base_and_invalid_confirmation(self):
        _, store, cli = _seed_workspace(self)
        confirmed = {"field": "tariff_rate", "low": 0.08, "base": 0.09, "high": 0.10, "confirmed": True}
        conflict = {"field": "discount_rate", "low": 5.0, "base": 8.0, "high": 10.0, "confirmed": True}
        for assumption, dry_run, confirm in ((conflict, True, False), (confirmed, "false", True),
                                             (confirmed, False, False)):
            with self.subTest(dry_run=dry_run, confirm=confirm):
                result = compare_design_options(cli, store, spec=_base_compare_spec([assumption]),
                                                dry_run=dry_run, confirm=confirm)
                self.assertEqual((result["status"], result["stage"]), ("blocked", "intent_gate"))
                if assumption is conflict:
                    self.assertIn("conflicts with financial.discount_rate_pct", result["issues"][0]["message"])

    def test_budget_crossing_prevents_winner_determination(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        ws = Path(folder.name)
        # CAPEX sweep breaching max_budget marks flips_winner=None and blocks unconfirmed run
        base_rows = [
            {
                "label": "Sheds", "architecture": "ground_sheds", "metric_source": "estimated_proxy",
                "installed_dc_kw": 500.0, "year1_energy_kwh": 650000.0, "capex_total": 350000.0,
                "annual_opex": 6000.0, "npv": 340000.0, "lcoe": 0.045, "irr_pct": 14.0, "simple_payback_years": 7.0,
            },
            {
                "label": "Dome", "architecture": "ground_dome", "metric_source": "estimated_proxy",
                "installed_dc_kw": 480.0, "year1_energy_kwh": 580000.0, "capex_total": 340000.0,
                "annual_opex": 6000.0, "npv": 250000.0, "lcoe": 0.050, "irr_pct": 12.0, "simple_payback_years": 8.0,
            },
        ]
        spec = {
            "rank_by": "npv",
            "max_budget": 400000.0,
            "financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
            "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09},
        }
        assumptions, diags = validate_intent_assumptions([
            {"field": "capex_per_kw_dc", "low": 700.0, "high": 900.0, "impact": "low", "confirmed": False},
        ], spec=spec)
        self.assertEqual(diags, [])
        ev = evaluate_ranged_intent(base_rows, assumptions, spec=spec, workspace=ws)
        self.assertIsNone(ev["decision_flipping_questions"][0]["flips_winner"])
        self.assertFalse(ev["intent_status"]["ready_for_formal_simulation"])

    def test_joint_corner_flip_blocks_even_when_individual_oat_sweeps_do_not_flip(self):
        _, store, cli = _seed_workspace(self)
        # Identical output and O&M. A starts $25k cheaper; either adverse
        # endpoint closes only $15k, but together they put B ahead by $5k.
        common = {"installed_dc_kw": 500.0, "year1_energy_kwh": 650000.0, "annual_opex": 6000.0}
        rows = [
            {**common, "label": "A", "architecture": "ground_sheds", "capex_total": 375000.0, "npv": 345000.0},
            {**common, "label": "B", "architecture": "ground_tracker", "capex_total": 400000.0, "npv": 320000.0},
        ]
        spec = _base_compare_spec([
            {"field": "architecture_capex.ground_sheds", "low": 750, "base": 750, "high": 780, "impact": "low"},
            {"field": "architecture_capex.ground_tracker", "low": 770, "base": 800, "high": 800, "impact": "low"},
        ])
        planned = {"status": "ready", "result": {"proxy_comparison_table": rows, "issues": []}}
        with patch("pvsyst_auto.workflows._design_plan.plan_design_options", return_value=planned), \
                patch("pvsyst_auto.workflows.design_selector.simulate_design") as simulate:
            result = compare_design_options(cli, store, spec=spec, dry_run=False, confirm=True)
        simulate.assert_not_called()
        self.assertEqual((result["status"], result["stage"]), ("blocked", "intent_gate"))
        questions = result["decision_flipping_questions"]
        self.assertEqual(len(questions), 2)
        for question in questions:
            self.assertIs(question["flips_winner"], False)
            self.assertEqual((question["winner_at_low"], question["winner_at_high"]), ("A", "A"))
        self.assertIs(result["intent_status"]["joint_flip_detected"], True)
        self.assertIs(result["intent_status"]["ready_for_formal_simulation"], False)
        self.assertCountEqual(result["intent_status"]["unconfirmed_blocking_fields"], [q["field"] for q in questions])


if __name__ == "__main__":
    unittest.main()
