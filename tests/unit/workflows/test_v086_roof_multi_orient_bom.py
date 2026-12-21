from __future__ import annotations

import math
import unittest

from pvsyst_auto.engineering._roof_electrical_bom import compute_roof_electrical_bom


class RoofElectricalBomTests(unittest.TestCase):
    def _result(self):
        return compute_roof_electrical_bom(
            orientations=[
                {"id": "east", "origin_m": [0.0, 0.0, 6.0], "inverter_position": [0.0, -2.0, 5.5]},
                {"id": "west", "origin_m": [20.0, 0.0, 6.0], "inverter_position": [20.0, -2.0, 5.5]},
            ],
            subarrays=[
                {"subarray_id": "E1", "orientation_id": "east", "n_string_ch": 2, "n_mod_serie": 10},
                {"subarray_id": "W1", "orientation_id": "west", "n_string_ch": 2, "n_mod_serie": 10},
            ],
            tables=[
                {"id": "ET", "subarray_id": "E1", "orientation_id": "east",
                 "origin_m": [8.0, 4.0, 8.0], "module_rows": 1, "module_columns": 20},
                {"id": "WT", "subarray_id": "W1", "orientation_id": "west",
                 "origin_m": [28.0, 4.0, 8.0], "module_rows": 1, "module_columns": 20},
            ],
            electrical={"module_power_w": 500.0, "vmp_stc": 40.0, "imp_stc": 12.5},
            options={"dc_operating_temp_c": 70.0, "dc_section_mm2": 4.0},
        )

    def test_geometry_basis_routes_and_plant_totals(self):
        result = self._result()
        self.assertEqual(result["basis"], "geometry_3d_manhattan")
        self.assertEqual({row["orientation_id"] for row in result["orientations"]}, {"east", "west"})
        self.assertEqual(len(result["routes"]), 2)
        self.assertGreater(result["plant_totals"]["total_dc_cable_m"], 0.0)
        self.assertGreater(result["plant_totals"]["weighted_dc_ohmic_loss_pct"], 0.0)
        self.assertEqual(result["bom_items"][0]["unit"], "m")

    def test_iec_temperature_resistivity(self):
        result = self._result()
        expected = 0.017241 * (1.0 + 0.00393 * 50.0)
        self.assertAlmostEqual(result["rho_ohm_mm2_m"], expected, places=12)
        self.assertTrue(all(math.isfinite(route["loss_w"]) for route in result["routes"]))

    def test_nonfinite_geometry_is_rejected(self):
        with self.assertRaises(ValueError):
            compute_roof_electrical_bom(
                orientations=[{"id": "bad", "origin_m": [float("nan"), 0.0, 0.0]}],
                subarrays=[{"subarray_id": "S", "orientation_id": "bad", "n_string_ch": 1}],
            )

    def test_two_conductor_bom_quantity(self):
        result = self._result()
        total = sum(route["length_1way_m"] * route["string_count"] * 2 for route in result["routes"])
        self.assertAlmostEqual(result["total_dc_cable_m"], total, places=8)


if __name__ == "__main__":
    unittest.main()
