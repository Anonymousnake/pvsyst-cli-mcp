"""House API regressions: declared electrical basis, installed capacity and evidence corrections."""
from __future__ import annotations

import json
import unittest
from copy import deepcopy
from types import SimpleNamespace

from pvsyst_auto._response_compact import compact_house_response
from pvsyst_auto.api.schemas_scene import HouseElectricalBasis, RoofEvidence
from pvsyst_auto.engineering._sizing_basis import ElectricalBasis, resolve_electrical_basis
from pvsyst_auto.workflows.house_evidence import roof_plan_evidence


class HouseBasisTests(unittest.TestCase):
    def test_ul_schema_and_native_limits(self):
        values = HouseElectricalBasis(voltage_standard="UL", min_ambient_temp_c=0,
                                     winter_oper_temp_c=10, summer_oper_temp_c=65, max_dc_ac_ratio=1.35)
        limits = {"DesignTempMin": 0, "TempOperMin": 10, "TempOperMax": 65}
        basis = resolve_electrical_basis(values.model_dump(), limits=limits)
        self.assertEqual((basis.rating_key, basis.max_dc_ac_ratio, basis.limits), ("VMaxUL", 1.35, limits))
        self.assertEqual(resolve_electrical_basis({"max_dc_ac_ratio": 2.5}).max_dc_ac_ratio, 2.5)
        self.assertIsNone(resolve_electrical_basis(None, limits=limits).max_dc_ac_ratio)
        with self.assertRaisesRegex(ValueError, "PRJ limits disagree"):
            resolve_electrical_basis(values.model_dump(), limits={**limits, "TempOperMin": 11})

    def test_bad_ratios_are_identified(self):
        for value in (True, False, "1.35", 0, .5, 2.50001, float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError) as error:
                ElectricalBasis(max_dc_ac_ratio=value)
            self.assertEqual(str(error.exception), "electrical_basis.max_dc_ac_ratio must be a finite number in (0.5, 2.5]")

    def test_validation_names_fields_and_preserves_native_temperature_errors(self):
        for value in ([], 0, False, "IEC", HouseElectricalBasis()):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "dict or None"):
                resolve_electrical_basis(value)
        with self.assertRaises(ValueError) as error:
            resolve_electrical_basis({"typo": 1, "extra": 3})
        self.assertEqual(str(error.exception), "Invalid electrical_basis: unexpected field(s): extra, typo")
        for key, value, message in (("winter_oper_temp_c", 4.25, "whole degrees"),
                                    ("voltage_standard", "invalid", "IEC or UL")):
            with self.assertRaisesRegex(ValueError, message):
                resolve_electrical_basis({key: value})


class HouseCompactTests(unittest.TestCase):
    def example(self):
        return {
            "status": "ready", "design_digest": "abc", "issues": [], "warnings": [],
            "scene_summary": {"total_modules": 196, "table_count": 14, "obstacle_count": 0},
            "auto_layout_summary": {"installed_dc_kw": 107.8, "total_strings": 14, "modules_per_string": 14,
                                    "target_dc_kw": 125, "inverter_count": 2, "unplaced_reason": "roof edge"},
            "scene_preflight": {"orientation_count": 2, "installed_ac_kw": 100, "triangles": list(range(5000))},
            "plan": {"exclusion_zone_count": 1, "tables": list(range(5000))},
            "roof_evidence": {"geometry_basis": "equivalent", "zones": list(range(5000))},
        }

    def verify_compact(self, raw):
        before = deepcopy(raw)
        out = compact_house_response(raw)
        facts = dict(module_count=196, string_count=14, table_count=14, installed_dc_kw=107.8,
                     installed_ac_kw=100, dc_ac_ratio=1.078)
        for k, v in {**facts, "orientation_count": 2, "obstacle_count": 0, "exclusion_zone_count": 1,
                     "geometry_basis": "equivalent"}.items():
            self.assertEqual(out["scene_summary"][k], v)
        for k, v in {**facts, "target_dc_kw": 125, "modules_per_string": 14, "unplaced_reason": "roof edge",
                     "inverter_count": 2}.items():
            self.assertEqual(out["capacity_summary"][k], v)
        self.assertLessEqual(len(json.dumps(out).encode("utf-8")), 7000)
        for k, detail in (("plan", "tables"), ("roof_evidence", "zones"), ("scene_preflight", "triangles")):
            self.assertNotIn(detail, out.get(k, {}))
        self.assertEqual(raw, before)
        self.assertEqual(compact_house_response(raw, verbose=True), raw)
        return out

    def test_completed_without_audit(self):
        raw = {**self.example(), "phase": "completed", "status": "completed", "metrics": {"energy": 75}}
        self.assertEqual(self.verify_compact(raw)["metrics"], raw["metrics"])

    def test_large_trimmed_dry_run(self):
        raw = {**self.example(), "dry_run": True, "geometry_audit": {"pv_tables": [
            {"name": str(i), "edges": list(range(300))} for i in range(14)]},
               "input_handoff": {"duplicated": "X" * 20_000}, "artifacts": {"manifest": "case.json"}}
        out = self.verify_compact(raw)
        self.assertTrue(out["details_omitted"])
        self.assertEqual(out["artifacts"], raw["artifacts"])
        self.assertEqual(out["design_digest"], "abc")
        self.assertEqual(out["geometry_audit"]["counts"]["pv_tables"], 14)

    def test_partial_inventory_uses_known_values_only(self):
        out = compact_house_response({"plan": {"pv_tables": 8, "source": {"module_total": 196}, "nominal_dc_kw": 107.8},
                                      "wiring_summary": {"string_count": 14}, "geometry_audit": {}})
        self.assertEqual(out["scene_summary"], {"table_count": 8, "module_count": 196, "installed_dc_kw": 107.8,
                                                "string_count": 14})
        self.assertNotIn("target_dc_kw", out["capacity_summary"])


class RoofEvidenceTests(unittest.TestCase):
    def evidence(self, declaration, **request):
        surface = SimpleNamespace(surface_id=1, name="roof")
        table = SimpleNamespace(name="row1", parent_surface_id=1, module_count=1,
                                corner_points_enu=lambda: [(0, 0, 0), (1, 1, 0)])
        scene = SimpleNamespace(obstacles=[], surfaces=[surface], validation_errors=[], tables=[table],
                                anchor_azimuth_deg=0, altitude_m=0)
        return roof_plan_evidence(scene, [{"name": "row1"}], {"nom_power": 550}, {"roof_evidence": RoofEvidence(**declaration).model_dump(),
                                                   **request}, None, [], None)

    def test_equivalent_levels_match_actual_gate(self):
        for level in ("plane_only", "unknown", "equivalent_rows"):
            self.assertEqual(self.evidence(dict(geometry_basis="equivalent", geometry_level=level))[
                "input_geometry_level"], level)
        for level in ("finite_3d", "module_coordinates_and_strings"):
            with self.subTest(level=level), self.assertRaises(ValueError) as error:
                self.evidence(dict(geometry_basis="equivalent", geometry_level=level))
            for text in ("Equivalent roof geometry cannot claim a finite 3D site survey or site module coordinates",
                         "unknown", "plane_only", "equivalent_rows"):
                self.assertIn(text, str(error.exception))

    def test_invalid_source_combinations_explain_fix(self):
        src = dict(subject="roof_geometry", basis="design", reference="plan A")
        for declaration, message in (
            (dict(geometry_basis="surveyed", sources=[src]), "subject=roof_geometry, basis=surveyed"),
            (dict(geometry_basis="design", geometry_level="finite_3d"), "provide a roof_geometry source"),
            (dict(geometry_basis="design", geometry_level="module_coordinates_and_strings", sources=[src]),
             "supply string_layout"),
            (dict(obstacle_inventory="complete"), "set obstacle_inventory to partial or unknown"),
            (dict(sources=[dict(subject="obstacles", basis="design", feature="Vent A", reference="plan")]),
             "Vent A"),
        ):
            with self.subTest(declaration=declaration), self.assertRaisesRegex(ValueError, message):
                self.evidence(declaration)
