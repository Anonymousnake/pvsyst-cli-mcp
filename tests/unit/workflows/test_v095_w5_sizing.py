"""Source-bound cold voltage, installed circuits and explicit zero roof dimensions."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pvsyst_auto.components.store import ComponentStore, electrical_inventory
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._fixed_design import fixed_capacity, normalize_fixed
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs, summarize_sources
from tests._fixtures import init_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_MONO_PAN, UTILITY_OND


def _sources(text, **options):
    return {"sources": [{"id": "survey", "kind": "design", "text": text}], **options}


class SourceSizingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        workspace = init_workspace(Path(directory.name))
        self.store = VariantStore(workspace, ComponentStore(workspace))
        ond = UTILITY_OND.replace("VAbsMax=1500", "VAbsMax=1000\n    IDCMax=100")
        self.devices = {}
        for kind, folder, text in (("PAN", "PVmodules", UTILITY_MONO_PAN), ("OND", "Inverters", ond)):
            name = "Lab." + kind
            (workspace / "ComposPV" / folder / name).write_text(text, encoding="utf-8")
            self.devices[kind] = {"name": name, "electrical": electrical_inventory(kind, text)}
        self.devices_spec = {"module": {"file_name": "Lab.PAN"}, "inverter": {"file_name": "Lab.OND"}}
        self.rows = [{"n_mod_serie": 18, "n_string_ch": 6, "n_inverter": 1, "n_inv_mppt": 2}]
        self.wiring = {"purpose": "as_built", "modules_per_string": 18, "string_count": 6, "inverter_count": 1,
                       "mppt_max_operating_current_a": 45, "mppt_max_short_circuit_current_a": 50,
                       "rating_reference": "Installed inverter schedule"}

    def resolve(self, minimum=-35, **inputs):
        spec = {**self.devices_spec, "design_sources": _sources(f"Design minimum temperature: {minimum} °C\n"),
                **inputs}
        original = deepcopy(spec)
        resolved, report = resolve_project_inputs(self.store, spec)
        self.assertEqual(spec, original)
        return resolved, report

    def test_temperature_drives_auto_sizing_and_retains_the_selected_fact(self):
        spec, report = self.resolve(sizing_mode="auto_from_components", auto_sizing={"min_operating_c": -5})
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(spec["auto_sizing"], {"min_operating_c": -5, "min_ambient_c": -35})
        summary = summarize_sources(report)
        self.assertEqual(summary["applied"]["auto_sizing.min_ambient_c"], -35)
        self.assertEqual(summary["decisions"]["design_min_temp_c"]["fact"], report["resolved"]["design_min_temp_c"])
        sized = suggest_sizing(self.store, pan_name="Lab.PAN", ond_name="Lab.OND", target_dc_kw=45,
                               **spec["auto_sizing"])
        self.assertEqual(sized["status"], "ready", sized["issues"])
        self.assertEqual(sized["capacity"]["design_min_temperature_c"], -35)
        self.assertLess(sized["recommended"]["feasible_series_range"][1], 18)

    def test_house_api_distinguishes_omission_from_an_explicit_default(self):
        from pvsyst_auto.api.simulation import HouseTaskRequest, _house_request, _run_house_task_sync

        for basis, expected in (({"voltage_standard": "UL"}, "inspected"), ({"min_ambient_temp_c": -10}, "blocked")):
            request = HouseTaskRequest(electrical_basis=basis, design_sources=_sources(
                "Design minimum temperature: -35 °C", inspect_only=True))
            self.assertEqual("min_ambient_temp_c" in _house_request(request)["electrical_basis"], expected == "blocked")
            result = _run_house_task_sync(None, self.store, request, dry_run=True, confirm=False,
                                          resume=False, retry_simulation=False, verbose=True)
            self.assertEqual(result["status"], expected, result.get("issues"))
            if expected == "inspected":
                self.assertEqual(result["design_facts"]["applied"]["electrical_basis.min_ambient_temp_c"], -35)

    def test_ground_api_keeps_source_minimum_after_resolving_auto_sizing(self):
        from pvsyst_auto.api import simulation

        request = simulation.SingleDesignRequest(auto_sizing={"min_operating_c": -5},
            design_sources=_sources("Design minimum temperature: -35 °C"))
        with patch.object(simulation, "variant_store", return_value=self.store), \
                patch.object(simulation, "cli", return_value=self.store), \
                patch.object(simulation, "simulate_design", create=True, return_value={}) as run:
            simulation.pvsyst_simulate_design(request, dry_run=True, verbose=True)
        self.assertEqual(run.call_args.kwargs["spec"]["auto_sizing"], {"min_ambient_c": -35, "min_operating_c": -5})

    def test_explicit_and_as_built_reject_cold_voc_without_restringing(self):
        for purpose in ("new_design", "as_built"):
            with self.subTest(purpose=purpose):
                warm, report = self.resolve(-10, purpose=purpose, subarrays=self.rows)
                plan = fixed_capacity(self.store, normalize_fixed(warm), self.devices, None, report)
                self.assertEqual(plan["module_count"], 108)
                cold, report = self.resolve(purpose=purpose, subarrays=self.rows)
                self.assertFalse(report["issues"], report["issues"])
                with self.assertRaisesRegex(ValueError, "cold Voc.*-35"):
                    fixed_capacity(self.store, normalize_fixed(cold), self.devices, None, report)
                self.assertEqual(cold["subarrays"], self.rows)

    def test_wiring_search_uses_the_same_temperature_before_selecting_a_plan(self):
        warm, report = self.resolve(-10, wiring=self.wiring, target_dc_kw=47.52)
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(warm["subarrays"], self.rows)
        plan = fixed_capacity(self.store, normalize_fixed(warm), self.devices, 47.52, report)
        self.assertEqual(plan["design"]["design_min_temperature_c"], -10)
        cold, report = self.resolve(wiring=self.wiring, target_dc_kw=47.52)
        self.assertTrue(report["issues"])
        self.assertIsNone(report["wiring_search"]["recommended"])
        self.assertGreater(report["wiring_search"]["equipment"]["cold_voc"] * 18, 1000)
        self.assertNotIn("subarrays", cold)
        self.assertEqual(report["wiring_constraints"], self.wiring)

    def test_explicit_temperatures_are_not_replaced_or_masked_by_defaults(self):
        for key, options in (("auto_sizing", {"min_ambient_c": -10}),
                             ("capacity", {"design_min_temperature_c": 0}),
                             ("electrical_design", {"temperatures": {"min_ambient_c": -20}})):
            with self.subTest(key=key), patch("pvsyst_auto.workflows._input_resolution.solve_wiring") as search:
                spec, report = self.resolve(**{key: options}, wiring=self.wiring)
                self.assertEqual(spec[key], options)
                self.assertIn("design_min_temp_c", report["issues"][0]["message"])
                self.assertNotIn("auto_sizing.min_ambient_c", report["applied"])
                search.assert_not_called()
        for key, options in (("capacity", {"design_min_temperature_c": 0}),
                             ("electrical_design", {"temperatures": {"min_ambient_c": 0}})):
            spec, report = self.resolve(0, **{key: options})
            self.assertFalse(report["issues"], report["issues"])
            self.assertNotIn("auto_sizing", spec)
        spec, report = self.resolve(0, auto_sizing={})
        self.assertEqual(spec["auto_sizing"]["min_ambient_c"], 0)

    def test_as_built_requires_equipment_and_circuits(self):
        for overrides in ({"module": {}}, {"inverter": {}}, {"subarrays": []}):
            inputs = {"purpose": "as_built", "subarrays": self.rows, **overrides}
            with self.subTest(overrides=overrides):
                spec, report = self.resolve(**inputs)
                self.assertTrue(report["issues"])
                with self.assertRaises(ValueError):
                    normalize_fixed(spec)

    def test_wiring_recommendation_cannot_replace_an_installed_string(self):
        changed = {"series_modules": 16, "string_count": 6, "inverter_count": 1, "mppt_per_inverter": 2,
                   "parallel_strings_per_mppt": 3, "installed_dc_kw": 42.24}
        with patch("pvsyst_auto.workflows._input_resolution.solve_wiring",
                   return_value={"issues": [], "recommended": changed}):
            spec, report = self.resolve(wiring=self.wiring, subarrays=self.rows)
        self.assertIn("locked modules_per_string", report["issues"][0]["message"])
        self.assertEqual(spec["subarrays"], self.rows)

    def test_omitted_parapet_is_filled_but_explicit_zero_is_a_lock(self):
        roof = {"eave_height_m": 4.0, "parapet_thickness_m": 0.25, "roof_tilt_deg": 0.0, "roof_azimuth_deg": 0.0}
        for supplied in ({}, {"parapet_height_m": 0.0}):
            request = {"auto_layout": {"roof": {**roof, **supplied}},
                       "design_sources": _sources("Parapet height: 1.2 m\n")}
            out, report = resolve_house_design_sources(self.store, request)
            self.assertEqual(out["auto_layout"]["roof"]["parapet_height_m"], 0 if supplied else 1.2)
            self.assertEqual(bool(report["issues"]), bool(supplied))
            self.assertEqual("auto_layout.roof.parapet_height_m" in report["applied"], not supplied)

    def test_house_temperature_and_as_built_no_default_or_automatic_rewiring(self):
        request = {"purpose": "as_built", "auto_layout": {"roof": {"length_m": 40, "width_m": 20}},
                   "pan_name": "Lab.PAN", "ond_name": "Lab.OND", "subarrays": self.rows,
                   "design_sources": _sources("Design minimum temperature: -10 °C\n")}
        out, report = resolve_house_design_sources(self.store, request)
        self.assertFalse(report["issues"], report["issues"])
        self.assertEqual(out["electrical_basis"]["min_ambient_temp_c"], -10)
        self.assertEqual(out["auto_layout"]["modules_per_string"], 18)
        self.assertEqual(out["subarrays"], self.rows)
        for overrides, field in (({"pan_name": None}, "pan_name"), ({"ond_name": None}, "ond_name"),
                                 ({"subarrays": None}, "subarrays"),
                                 ({"auto_layout": {"modules_per_string": 16}}, "auto_layout.modules_per_string"),
                                 ({"electrical_basis": {"min_ambient_temp_c": 0}}, "electrical_basis.min_ambient_temp_c")):
            with self.subTest(field=field):
                out, report = resolve_house_design_sources(self.store, {**request, **overrides})
                self.assertIn(field, {issue["field"] for issue in report["issues"]})
                self.assertEqual(out.get("subarrays"), overrides.get("subarrays", self.rows))
