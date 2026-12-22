from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.engineering._roof_electrical_bom import compute_roof_electrical_bom
from pvsyst_auto.engineering.electrical_bom import (
    _finite_temp,
    _rho_at_temp,
    _temp_ampacity_factor,
    compute_electrical_bom_and_routing,
)
from pvsyst_auto.scene._roof_multi_orient import plan_arbitrary_roof_flush


class RoofBomBudgetTests(unittest.TestCase):
    def _bom(self, tables, strings=2, series=20, options=None):
        return compute_roof_electrical_bom(
            orientations=[{"id": "o", "origin_m": [0.0, 0.0, 0.0], "inverter_position": [0.0, -2.0, 0.0]}],
            subarrays=[{"subarray_id": "s", "orientation_id": "o", "n_string_ch": strings, "n_mod_serie": series}],
            tables=[dict(t, subarray_id="s", orientation_id="o") for t in tables],
            electrical={"module_power_w": 500.0, "vmp_stc": 40.0, "imp_stc": 12.5},
            options=options or {"dc_operating_temp_c": 70.0},
        )

    def test_non_integer_table_dimensions_rejected(self):
        with self.assertRaises(ValueError):
            self._bom([{"origin_m": [0, 0, 0], "module_rows": 1.9, "module_columns": 20}])
        with self.assertRaises(ValueError):
            self._bom([{"origin_m": [0, 0, 0], "module_rows": 1, "module_columns": 20.8}])

    def test_substring_tables_carry_strings_without_overcounting(self):
        result = self._bom([
            {"origin_m": [0, 0, 0], "module_rows": 1, "module_columns": 10},
            {"origin_m": [1, 0, 0], "module_rows": 1, "module_columns": 10},
            {"origin_m": [2, 0, 0], "module_rows": 1, "module_columns": 10},
            {"origin_m": [3, 0, 0], "module_rows": 1, "module_columns": 10},
        ], strings=2, series=20)
        self.assertEqual(sum(route["string_count"] for route in result["routes"]), 2)
        self.assertTrue(all(route["string_count"] >= 1 for route in result["routes"]))

        result_three = self._bom([
            {"origin_m": [0, 0, 0], "module_rows": 1, "module_columns": 30},
            {"origin_m": [10, 0, 0], "module_rows": 1, "module_columns": 30},
        ], strings=3, series=20)
        self.assertEqual(sum(route["string_count"] for route in result_three["routes"]), 3)

    def test_temperature_guards_helpers_and_bom_entrypoints(self):
        for value in (-300.0, 250.0, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                _finite_temp(value, "temperature")
            with self.assertRaises(ValueError):
                _temp_ampacity_factor(value)
            with self.assertRaises(ValueError):
                self._bom(
                    [{"origin_m": [0, 0, 0], "module_rows": 1, "module_columns": 20}],
                    strings=1, series=20, options={"dc_operating_temp_c": value},
                )
        self.assertAlmostEqual(_rho_at_temp("Copper", 70.0), 0.017241 * (1 + 0.00393 * 50), places=12)

        electrical = {"n_strings": 2, "n_mod_serie": 20, "n_inverters": 1, "vmp_stc": 41.0, "imp_stc": 13.0}
        tables = [{"x": 0.0, "y": 0.0, "z": 0.0, "n_strings": 2}]
        for bad_opts in (
            {"ambient_temp_c": float("nan")},
            {"ambient_temp_c": -300.0},
            {"ambient_temp_c": True},
            {"dc_operating_temp_c": -300.0},
            {"ac_operating_temp_c": float("nan")},
        ):
            with self.assertRaises(ValueError):
                compute_electrical_bom_and_routing(tables=tables, electrical=electrical, options=bad_opts)

    def test_co_oriented_multi_plane_exact_budget_deducts_across_planes(self):
        mod_geom = {"width_m": 1.134, "length_m": 2.278, "nom_power": 550.0}
        planes = [
            {
                "name": "SouthWingA",
                "poly": [(0.0, 0.0), (14.0, 0.0), (14.0, 12.0), (0.0, 12.0)],
                "roof": {
                    "roof_polygon": [(0.0, 0.0), (14.0, 0.0), (14.0, 12.0), (0.0, 12.0)],
                    "roof_tilt_deg": 15.0,
                    "roof_azimuth_deg": 0.0,
                    "eave_height_m": 5.0,
                    "setback_m": 0.5,
                },
            },
            {
                "name": "SouthWingB",
                "poly": [(16.0, 0.0), (30.0, 0.0), (30.0, 12.0), (16.0, 12.0)],
                "roof": {
                    "roof_polygon": [(16.0, 0.0), (30.0, 0.0), (30.0, 12.0), (16.0, 12.0)],
                    "roof_tilt_deg": 15.0,
                    "roof_azimuth_deg": 0.0,
                    "eave_height_m": 6.0,
                    "setback_m": 0.5,
                },
            },
        ]
        pivot = (15.0, 6.0)
        auto_layout = {"mode": "roof_flush", "orientation": "landscape", "max_tables": 32}
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            unconstrained = plan_arbitrary_roof_flush(
                workspace=ws, planes=planes, pivot=pivot, auto_layout=auto_layout,
                module_geometry=mod_geom, modules_per_string=10,
            )
            self.assertEqual(len(unconstrained["orientations"]), 1)
            per_plane = [row["module_count"] for row in unconstrained["summary"]["planes"]]
            self.assertTrue(all(c >= 20 for c in per_plane))

            # Exact budget fitting in plane 1 must NOT be duplicated onto plane 2
            budget_one = 20
            res_one = plan_arbitrary_roof_flush(
                workspace=ws, planes=planes, pivot=pivot, auto_layout=auto_layout,
                module_geometry=mod_geom, modules_per_string=10,
                exact_modules_by_orient={1: budget_one},
            )
            self.assertEqual(res_one["summary"]["total_modules"], budget_one)
            self.assertEqual(res_one["summary"]["planes"][0]["module_count"], budget_one)
            self.assertEqual(res_one["summary"]["planes"][1]["module_count"], 0)
            mesh_names = {m["name"] for m in res_one["house"]["meshes"]}
            self.assertTrue(any("SouthWingB" in name for name in mesh_names))

            # Budget spanning across both co-oriented planes
            budget_span = per_plane[0] + 10
            res_span = plan_arbitrary_roof_flush(
                workspace=ws, planes=planes, pivot=pivot, auto_layout=auto_layout,
                module_geometry=mod_geom, modules_per_string=10,
                exact_modules_by_orient={1: budget_span},
            )
            self.assertEqual(res_span["summary"]["total_modules"], budget_span)
            self.assertEqual(res_span["summary"]["planes"][0]["module_count"], per_plane[0])
            self.assertEqual(res_span["summary"]["planes"][1]["module_count"], 10)

            # Budget exceeding combined cluster capacity must fail closed
            with self.assertRaises(ValueError):
                plan_arbitrary_roof_flush(
                    workspace=ws, planes=planes, pivot=pivot, auto_layout=auto_layout,
                    module_geometry=mod_geom, modules_per_string=10,
                    exact_modules_by_orient={1: sum(per_plane) + 10},
                )


if __name__ == "__main__":
    unittest.main()
