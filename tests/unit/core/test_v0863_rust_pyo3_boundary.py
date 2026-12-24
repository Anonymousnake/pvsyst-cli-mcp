"""Python-side PyO3 boundary regression tests."""
from __future__ import annotations

from array import array
import unittest

from pvsyst_auto._accel import require_rust_core


class RustPyO3BoundaryTests(unittest.TestCase):
    def test_invalid_grading_geometry_raises_value_error_instead_of_panicking(self) -> None:
        rs = require_rust_core()
        with self.assertRaises(ValueError):
            rs.optimize_terrain_grading_and_piles_rs(
                [(0., 0., 1., 2., 1.)], [(0., 0., float("nan"))], [],
            )

    def test_rbf_rejects_singular_fit_but_allows_distinct_unregularized_anchors(self) -> None:
        rs = require_rust_core()
        features = [[0.], [0.], [1.]]
        with self.assertRaises(ValueError):
            rs.fit_rbf_and_rank_rs(features, [0, 1], [10., 20.], ridge=0.)
        ranking = rs.fit_rbf_and_rank_rs(features, [0, 2], [10., 20.], ridge=0.)
        self.assertEqual({i: val for i, val, _ in ranking}, {0: 10., 1: 10., 2: 20.})

    def test_negative_rp_exp_rejected_with_value_error(self) -> None:
        rs = require_rust_core()
        with self.assertRaisesRegex(ValueError, "rp_exp"):
            rs.simulate_single_diode_pmp_rs(
                200.0, 25.0, 45.0, 10.0, 60, 1.0, 0.0, 0.3, 500.0, 1000.0, -1.0, 1e-10, 0.0, 1.12,
            )

    def test_spot_dp_dc_coupled_empty_clipped_matches_zero_clipped(self) -> None:
        rs = require_rust_core()
        months = array("B", [1, 1, 1, 1])
        pv = array("d", [0.0, 2.0, 1.0, 0.0])
        load = array("d", [1.0, 1.0, 1.0, 1.0])
        imp = array("d", [0.1, 0.2, 0.4, 0.5])
        exp = array("d", [0.05, 0.05, 0.05, 0.05])
        empty_clip = array("d")
        zero_clip = array("d", [0.0, 0.0, 0.0, 0.0])
        for cap, rolling in ((0.0, False), (4.0, False), (4.0, True)):
            a = rs.dispatch_spot_dp_rs(
                1.0, months, pv, empty_clip, load, imp, exp, exp,
                cap, 2.0, 0.0, 1.0, 0.5, 0.9, True, 0.95, 0.96, 3.0,
                True, True, 0.0, False, 0.0, 5.0, 0.0, 0, 0.0, 0.0,
                rolling, 9, 3, 1, True,
            )
            b = rs.dispatch_spot_dp_rs(
                1.0, months, pv, zero_clip, load, imp, exp, exp,
                cap, 2.0, 0.0, 1.0, 0.5, 0.9, True, 0.95, 0.96, 3.0,
                True, True, 0.0, False, 0.0, 5.0, 0.0, 0, 0.0, 0.0,
                rolling, 9, 3, 1, True,
            )
            self.assertEqual(a, b)

    def test_weather_qa_multi_day_and_90min_steps(self) -> None:
        rs = require_rust_core()
        res_2880 = rs.inspect_weather_csv_rows_rs(
            "1,1,0,0\n1,1,1,0\n1,1,1,0\n", 0, ",", 4, 100, 2880, 2023, None,
            None, 0, 1, 2, 3, [], None, None, 0, 0,
        )
        self.assertIsNotNone(res_2880)
        self.assertEqual(res_2880[0][1], 1)

        res_90 = rs.inspect_weather_csv_rows_rs(
            "1,1,0,0\n1,1,1,30\n1,1,2,0\n1,1,3,0\n1,1,3,0\n", 0, ",", 4, 100, 90, 2023, None,
            None, 0, 1, 2, 3, [], None, None, 0, 0,
        )
        self.assertIsNotNone(res_90)
        self.assertEqual(res_90[0][1], 1)
        self.assertEqual(res_90[0][3], 1)


if __name__ == "__main__":
    unittest.main()
