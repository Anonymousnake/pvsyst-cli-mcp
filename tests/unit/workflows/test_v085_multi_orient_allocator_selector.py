from __future__ import annotations

import math
import unittest

from pvsyst_auto.workflows.design_selector_roof import normalize_multiplane_selector_site
from pvsyst_auto.workflows.house_auto import (
    _bounded_trim_candidates,
    allocate_roof_subarrays,
    verify_roof_circuit,
)


class MultiOrientAllocatorSelectorTests(unittest.TestCase):
    def _subs(self, count=3, strings=4):
        return [
            {
                "subarray_id": i + 1,
                "orientation_id": i + 1,
                "n_mod_serie": 10,
                "n_string_ch": strings,
            }
            for i in range(count)
        ]

    def test_three_orientation_shared_group(self):
        built = allocate_roof_subarrays(
            self._subs(3, 4), pan_name="P", ond_name="I", mod_wp=500.0,
            ond_ac_kw=50.0, nb_mppt=6, max_parallel=2,
            min_dc_ac_ratio=0.5, max_dc_ac_ratio=2.2,
        )
        self.assertEqual(len(built), 3)
        self.assertEqual({s["power_sharing_inverter_id"] for s in built}, {0})
        self.assertEqual(verify_roof_circuit(
            built, ond_ac_kw=50.0, nb_mppt=6, max_parallel=2,
        ), (1, 50.0))

    def test_trim_candidates_are_bounded_and_nonnegative(self):
        out = list(_bounded_trim_candidates([20] * 8))
        self.assertLessEqual(len(out), 200)
        self.assertTrue(out)
        self.assertEqual(sum(20 - x for x in out[0]), 1)
        self.assertTrue(all(17 <= x <= 20 for row in out for x in row))

    def test_selector_uses_orientation_projection(self):
        site = {
            "planes": [
                {"name": "East", "length_m": 10, "width_m": 5,
                 "origin_xy_m": [0, 0], "roof_tilt_deg": 20,
                 "roof_azimuth_deg": 90, "eave_height_m": 6},
                {"name": "West", "length_m": 10, "width_m": 5,
                 "origin_xy_m": [12, 0], "roof_tilt_deg": 15,
                 "roof_azimuth_deg": -90, "eave_height_m": 6},
            ],
            "setback_m": 0.5,
        }
        normalized = normalize_multiplane_selector_site(
            site, exclusions=[], obstacles=[], terrain=None,
        )
        self.assertEqual(len(normalized["planes"]), 2)
        self.assertTrue(math.isfinite(normalized["site_area_m2"]))


if __name__ == "__main__":
    unittest.main()
