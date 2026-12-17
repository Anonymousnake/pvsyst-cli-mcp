"""Public request, solved design, scene and native utility-compiler parity."""
from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import patch

from pvsyst_auto.api.schemas import GroundLayoutRequest, SingleDesignRequest
from pvsyst_auto.modeling._ground_design import extract_layout_pitch_gcr
from pvsyst_auto.modeling.intent import evaluate_ranged_intent, validate_intent_assumptions
from pvsyst_auto.project.template import synthesize_utility_project
from pvsyst_auto.workflows.design import simulate_design
from tests.unit.workflows.test_v056_field_fixes import _seed_workspace


class GroundDesignParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.store, cls.cli = _seed_workspace()

    def tracker_spec(self, **layout):
        request = SingleDesignRequest(
            scope="ground_tracker", new_project="Geometry.PRJ", year=2024,
            target_dc_kw=742.56, azimuth=17.0,
            module={"file_name": "LabPV_595W.PAN"}, inverter={"file_name": "LabInv_320kW.OND"},
            weather={"mode": "existing", "sit_name": "Ejea.SIT", "met_name": "Ejea.MET"},
            subarrays=[{"orientation_id": 1, "n_mod_serie": 26, "n_string_ch": 48,
                        "n_inverter": 2, "n_inv_mppt": 12}],
            ground_layout=GroundLayoutRequest(
                model_mode="3d", shed_count=12, module_columns=52, spacing_y_m=0.065,
                min_phi_deg=-46.0, max_phi_deg=53.0, **layout,
            ),
        )
        return request.model_dump(exclude_none=True)

    def solve(self, spec):
        result = simulate_design(self.cli, self.store, spec=spec, dry_run=True)
        self.assertEqual(result["status"], "ready", result.get("issues"))
        return result

    def test_flat_request_and_native_orientation_agree(self):
        variants = []

        def capture(*args, **kwargs):
            compiled = synthesize_utility_project(*args, **kwargs)
            variants.append(compiled["vc0_text"])
            return compiled

        with patch("pvsyst_auto.workflows.utility.synthesize_utility_project", side_effect=capture):
            result = self.solve(self.tracker_spec())
        scene = result["scene_summary"]
        self.assertEqual(scene["mount_kinds"], ["tracker_hsat"])
        self.assertEqual(scene["tracker"], {"axis_azimuth_deg": 17.0, "min_phi_deg": -46.0, "max_phi_deg": 53.0})
        solved = result["design_summary"]
        self.assertEqual(solved["orientations"][0]["azimuth_deg"], 17.0)
        for key, value in scene["tracker"].items():
            self.assertEqual(solved["resolved_layout"][key], value)
        self.assertTrue(variants)
        for field in ("AxisAzim=17.0", "MinPhi=-46.0", "MaxPhi=53.0"):
            self.assertIn(field, variants[-1])

    def test_nested_tracker_is_equivalent_and_preserves_explicit_zero(self):
        spec = self.tracker_spec(backtracking=False)
        spec["azimuth"] = 0.0
        flat = self.solve(spec)
        layout = spec["ground_layout"]
        layout["tracker"] = {"phi_min_deg": layout.pop("min_phi_deg"), "phi_max_deg": layout.pop("max_phi_deg"),
                             "backtracking": layout.pop("backtracking"), "axis_azimuth_deg": 0.0}
        nested = self.solve(spec)
        self.assertEqual(nested["scene_summary"], flat["scene_summary"])
        self.assertEqual(nested["design_digest"], flat["design_digest"])
        self.assertIs(nested["design_summary"]["resolved_layout"]["backtracking"], False)

    def test_wind_stow_speed_changes_digest(self):
        first, second = [self.solve(self.tracker_spec(wind_stow=True, wind_stow_speed_ms=speed))
                         for speed in (12.0, 18.0)]
        self.assertNotEqual(first["design_digest"], second["design_digest"])
        self.assertEqual(second["design_summary"]["resolved_layout"]["wind_stow_speed_ms"], 18.0)

    def test_default_tracker_rows_include_inter_module_gap(self):
        result = self.solve(self.tracker_spec())
        expected = {"module_rows": 2, "pitch_m": 12.0, "collector_width_m": 4.731, "gcr": round(4.731 / 12.0, 4)}
        for key, value in expected.items():
            self.assertEqual(result["design_summary"]["resolved_layout"][key], value)
            self.assertEqual(result["utility_summary"][key], value)

    def test_dome_default_and_landscape_pair_count_both_faces(self):
        for layout, width in [({}, 2.333), ({"module_rows": 2, "spacing_y_m": 0.04,
                                            "module_orientation": "landscape"}, 2.308)]:
            with self.subTest(layout=layout):
                spec = {"scope": "ground_dome", "ground_layout": layout}
                pitch, gcr = extract_layout_pitch_gcr(spec, width_m=1.134, height_m=2.333)
                options = dict(layout)
                if options.pop("module_orientation", None) == "landscape":
                    options["module_orient"] = "moLandscape"
                native = synthesize_utility_project(
                    self.store, field_type="Dome", tilt_deg=10.0, azimuth_deg=90.0,
                    pan_name="LabPV_595W.PAN", ond_name="LabInv_320kW.OND",
                    site_name="Ejea.SIT", met_name="Ejea.MET",
                    n_mod_serie=26, n_string_ch=48, n_inverter=2, n_inv_mppt=12,
                    shed_count=12, module_columns=52 // layout.get("module_rows", 1), **options,
                )["utility_summary"]
                self.assertEqual(native["module_rows"], layout.get("module_rows", 1))
                self.assertEqual(native["collector_width_m"], width)
                self.assertEqual((pitch, gcr), (6.0, round(2 * width / 6.0, 4)))
                self.assertEqual((native["pitch_m"], native["gcr"]), (pitch, gcr))

    def test_unlimited_width_override_and_internal_spacing_alias(self):
        for layout, width in [({"collector_width_m": 3.8}, 3.8), ({"row_spacing_m": 0.0}, 4.666)]:
            spec = {"scope": "ground_tracker", "ground_layout": layout}
            self.assertEqual(extract_layout_pitch_gcr(spec, width_m=1.134, height_m=2.333),
                             (12.0, round(width / 12.0, 4)))


class IntentHygieneTests(unittest.TestCase):
    def test_explicit_empty_impact_and_out_of_bounds_base_rejected(self):
        for bad in ({"impact": ""}, {"base": 1.0 + 1e-13}):
            items, diagnostics = validate_intent_assumptions([{"field": "tariff_rate", "low": 0, "high": 1, **bad}])
            self.assertFalse(items)
            self.assertTrue(diagnostics)

    def test_missing_inputs_do_not_become_zero_cost_or_zero_energy(self):
        assumptions, diagnostics = validate_intent_assumptions([
            {"field": "tariff_rate", "low": 0.08, "high": 0.09, "impact": "low"},
        ])
        self.assertFalse(diagnostics)
        spec = {"financial": {"project_life_years": 25, "discount_rate_pct": 6.0},
                "tariff": {"mode": "feed_in", "feed_in_tariff": 0.09}}
        row = {"label": "A", "npv": 1.0, "installed_dc_kw": 500.0, "capex_total": 375000.0,
               "annual_opex": 0.0, "year1_energy_kwh": 650000.0}
        result = evaluate_ranged_intent([row], assumptions, spec=spec, workspace=Path("."))
        self.assertIs(result["decision_flipping_questions"][0]["flips_winner"], False)
        for key in ("installed_dc_kw", "capex_total", "annual_opex", "year1_energy_kwh"):
            with self.subTest(missing=key):
                partial = dict(row)
                del partial[key]
                result = evaluate_ranged_intent([partial], assumptions, spec=spec, workspace=Path("."))
                self.assertIsNone(result["decision_flipping_questions"][0]["flips_winner"])
                self.assertFalse(result["intent_status"]["ready_for_formal_simulation"])
