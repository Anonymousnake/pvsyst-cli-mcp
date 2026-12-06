"""Dual-backend Rust vs pure-Python parity & physics tests for v0.33.0:
PVsyst-grade 2D (altitude x azimuth) Linear & 3-Bypass-Diode Electrical Shading Factor Table
and fast 8,760h bilinear interpolation shading evaluator.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
from pvsyst_auto.workflows._shade_mppt import plan_shade_aware_mppt_grouping
from pvsyst_auto.workflows._shading_table import (
    compute_orientation_shading_tables,
    compute_shading_factor_table,
    evaluate_8760_from_shading_table,
)


class TestV033ShadingFactorTable(unittest.TestCase):
    def test_2d_shading_factor_table_physics_and_rust_python_parity(self) -> None:
        # 2x3 array of south-facing tables (in ENU frame: pvsyst_frame=False, South is -Y)
        quads = [
            ((x * 6.0, y * 7.0, 1.0), (x * 6.0 + 4.5, y * 7.0, 1.0),
             (x * 6.0 + 4.5, y * 7.0 + 2.2, 1.8), (x * 6.0, y * 7.0 + 2.2, 1.8), y * 3 + x)
            for y in range(2) for x in range(3)
        ]
        # Tall obstacle wall due South (-Y = -4.0) blocking low-altitude South sun (az=0)
        wall = [((-5.0, -4.0, 0.0), (25.0, -4.0, 0.0), (25.0, -4.0, 9.0)), ((-5.0, -4.0, 0.0), (25.0, -4.0, 9.0), (-5.0, -4.0, 9.0))]
        alts = [5.0, 15.0, 30.0, 50.0, 75.0]
        azs = [-120.0, -60.0, 0.0, 60.0, 120.0]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            t_hc_rs = compute_shading_factor_table(table_quads=quads, obstacle_tris=wall, altitudes_deg=alts, azimuths_deg=azs, cell_layout="half_cut", pvsyst_frame=False)
            t_fc_rs = compute_shading_factor_table(table_quads=quads, obstacle_tris=wall, altitudes_deg=alts, azimuths_deg=azs, cell_layout="full_cell", pvsyst_frame=False)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            t_hc_py = compute_shading_factor_table(table_quads=quads, obstacle_tris=wall, altitudes_deg=alts, azimuths_deg=azs, cell_layout="half_cut", pvsyst_frame=False)
            t_fc_py = compute_shading_factor_table(table_quads=quads, obstacle_tris=wall, altitudes_deg=alts, azimuths_deg=azs, cell_layout="full_cell", pvsyst_frame=False)

        if has_rs:
            self.assertEqual(t_hc_rs["backend"], "rust_shading_table")
        self.assertEqual(t_hc_py["backend"], "python_shading_table")
        self.assertEqual(t_hc_rs["linear_table"], t_hc_py["linear_table"])
        self.assertEqual(t_hc_rs["electrical_table"], t_hc_py["electrical_table"])
        self.assertEqual(t_hc_rs["diffuse_shading_factor"], t_hc_py["diffuse_shading_factor"])
        self.assertEqual(t_hc_rs["albedo_shading_factor"], t_hc_py["albedo_shading_factor"])
        self.assertEqual(t_fc_rs["electrical_table"], t_fc_py["electrical_table"])

        # Physics: due South (az=0, idx 2) at low alt (5 deg, idx 0) is heavily shaded, high alt (75 deg, idx 4) is unshaded
        self.assertGreater(t_hc_rs["linear_table"][0][2], 0.5)
        self.assertEqual(t_hc_rs["linear_table"][4][2], 0.0)
        # Half-cut electrical shading loss <= full-cell electrical shading loss across every cell
        for r in range(len(alts)):
            for c in range(len(azs)):
                self.assertLessEqual(t_hc_rs["electrical_table"][r][c], t_fc_rs["electrical_table"][r][c] + 1e-5)

        # Fast 8,760h bilinear interpolation evaluation Rust vs Python exact parity
        ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=8760)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            e_rs = evaluate_8760_from_shading_table(shading_table=t_hc_rs, latitude_deg=35.0, tilt_deg=20.0, azimuth_deg=0.0, ghi_8760=ghi, dhi_8760=dhi)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            e_py = evaluate_8760_from_shading_table(shading_table=t_hc_py, latitude_deg=35.0, tilt_deg=20.0, azimuth_deg=0.0, ghi_8760=ghi, dhi_8760=dhi)
        if has_rs:
            self.assertEqual(e_rs["backend"], "rust_shading_table_eval")
        self.assertEqual(e_py["backend"], "python_shading_table_eval")
        self.assertEqual(e_rs["total_linear_loss_pct"], e_py["total_linear_loss_pct"])
        self.assertEqual(e_rs["total_electrical_loss_pct"], e_py["total_electrical_loss_pct"])
        self.assertEqual(e_rs["glob_inc_kwh_m2"], e_py["glob_inc_kwh_m2"])
        self.assertGreaterEqual(e_rs["total_electrical_loss_pct"], e_rs["total_linear_loss_pct"])
        self.assertGreater(e_rs["total_linear_loss_pct"], 1.0)

    def test_r1_physics_regressions(self) -> None:
        # 1. Unobstructed steep plane has ZERO phantom shading (behind-plane cells masked during interpolation)
        steep = [((0.0, 0.0, 2.0), (4.0, 0.0, 2.0), (4.0, 1.0, 3.732), (0.0, 1.0, 3.732), 0)]
        ghi10, dhi10, _ = generate_clear_sky_meteo(10.0, n_hours=8760)
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                t_clear = compute_shading_factor_table(table_quads=steep, pvsyst_frame=False)
                ev_clear = evaluate_8760_from_shading_table(shading_table=t_clear, latitude_deg=10.0, tilt_deg=60.0, azimuth_deg=0.0, ghi_8760=ghi10, dhi_8760=dhi10)
                self.assertEqual(ev_clear["total_linear_loss_pct"], 0.0)
                self.assertEqual(ev_clear["total_electrical_loss_pct"], 0.0)

        # 2. Split-invariance of physical electrical partitions (10m shed == two 5m sheds)
        shade = [((-1.0, -1.0, 2.0), (5.0, -1.0, 2.0), (5.0, 3.0, 2.0)), ((-1.0, -1.0, 2.0), (5.0, 3.0, 2.0), (-1.0, 3.0, 2.0))]
        q_one = [((0.0, 0.0, 1.0), (10.0, 0.0, 1.0), (10.0, 2.0, 1.0), (0.0, 2.0, 1.0), 0)]
        q_two = [((0.0, 0.0, 1.0), (5.0, 0.0, 1.0), (5.0, 2.0, 1.0), (0.0, 2.0, 1.0), 0), ((5.0, 0.0, 1.0), (10.0, 0.0, 1.0), (10.0, 2.0, 1.0), (5.0, 2.0, 1.0), 1)]
        t1 = compute_shading_factor_table(table_quads=q_one, obstacle_tris=shade, altitudes_deg=[60.0, 90.0], azimuths_deg=[0.0, 90.0], cell_layout="full_cell", pvsyst_frame=False)
        t2 = compute_shading_factor_table(table_quads=q_two, obstacle_tris=shade, altitudes_deg=[60.0, 90.0], azimuths_deg=[0.0, 90.0], cell_layout="full_cell", pvsyst_frame=False)
        self.assertEqual(t1["linear_table"][1][0], 0.5)
        self.assertEqual(t1["electrical_table"][1][0], t2["electrical_table"][1][0])

        # 3. Albedo uses below-horizon ground rays (raised sky roof -> 0% albedo loss; low front wall -> >0% albedo loss)
        tilted = [((0.0, 0.0, 2.0), (4.0, 0.0, 2.0), (4.0, 1.5, 3.5), (0.0, 1.5, 3.5), 0)]
        high_obs = [((-10.0, -10.0, 8.0), (14.0, -10.0, 8.0), (14.0, 10.0, 8.0)), ((-10.0, -10.0, 8.0), (14.0, 10.0, 8.0), (-10.0, 10.0, 8.0))]
        low_wall = [((-10.0, -2.0, 0.0), (14.0, -2.0, 0.0), (14.0, -2.0, 2.0)), ((-10.0, -2.0, 0.0), (14.0, -2.0, 2.0), (-10.0, -2.0, 2.0))]
        t_high = compute_shading_factor_table(table_quads=tilted, obstacle_tris=high_obs, altitudes_deg=[10.0, 60.0], azimuths_deg=[-90.0, 0.0, 90.0], pvsyst_frame=False)
        t_low = compute_shading_factor_table(table_quads=tilted, obstacle_tris=low_wall, altitudes_deg=[10.0, 60.0], azimuths_deg=[-90.0, 0.0, 90.0], pvsyst_frame=False)
        self.assertEqual(t_high["albedo_shading_factor"], 0.0)
        self.assertGreater(t_low["albedo_shading_factor"], 0.1)

        # 4. Multi-orientation per-orientation table & combined energy evaluation
        east_q = ((0.0, 0.0, 1.0), (0.0, 4.0, 1.0), (-2.0, 4.0, 2.0), (-2.0, 0.0, 2.0), 0)
        west_q = ((2.0, 0.0, 1.0), (2.0, 4.0, 1.0), (4.0, 4.0, 2.0), (4.0, 0.0, 2.0), 1)
        mt = compute_orientation_shading_tables(table_quads=[east_q, west_q], altitudes_deg=[10.0, 45.0, 80.0], azimuths_deg=[-180.0, -90.0, 0.0, 90.0, 180.0], pvsyst_frame=False)
        self.assertTrue(mt.get("multi_orientation"))
        self.assertEqual(mt["orientation_count"], 2)
        ev_m = evaluate_8760_from_shading_table(shading_table=mt, latitude_deg=35.0, ghi_8760=ghi10[:240], dhi_8760=dhi10[:240])
        self.assertTrue(ev_m.get("multi_orientation"))
        self.assertEqual(len(ev_m["orientation_evaluations"]), 2)

        # 5. Tracker scene explicitly disables static 2D shading table in plan_shade_aware_mppt_grouping
        trk_tbls = [{"origin_m": [float(i * 6.5), 0.0, 1.5], "long_shed_m": 20.0, "larg_shed_m": 2.2, "kind": "tracker", "axis_azimuth_deg": 0.0, "phi_max_deg": 55.0} for i in range(4)]
        mp_trk = plan_shade_aware_mppt_grouping(tables=trk_tbls, latitude_deg=35.0, n_groups=2, ghi=ghi10[:120], dhi=dhi10[:120], include_shading_table=True)
        self.assertFalse(mp_trk["shading_factor_table"]["enabled"])

        # 6. Fixed scene integration & shared validation parity (including 1-row malformed table)
        fix_tbls = [{"origin_m": [float(i * 6.0), 0.0, 1.0], "long_shed_m": 4.5, "larg_shed_m": 2.2, "tilt_deg": 20.0, "azimuth_deg": 0.0} for i in range(4)]
        mp_fix = plan_shade_aware_mppt_grouping(tables=fix_tbls, latitude_deg=35.0, n_groups=2, ghi=ghi10[:120], dhi=dhi10[:120], include_shading_table=True)
        self.assertTrue(mp_fix["shading_factor_table"]["enabled"])
        self.assertEqual(len(mp_fix["shading_factor_table"]["linear_table"]), 11)

        bad_one_row = {"altitudes_deg": [20.0], "azimuths_deg": [-90.0, 90.0], "linear_table": [[0.1, 0.2]], "electrical_table": [[0.1, 0.2]]}
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    compute_shading_factor_table(table_quads=steep, altitudes_deg=[30.0, 10.0])
                with self.assertRaises(ValueError):
                    evaluate_8760_from_shading_table(shading_table=bad_one_row, latitude_deg=35.0, ghi_8760=[500.0], dhi_8760=[100.0])
                with self.assertRaises(ValueError):
                    evaluate_8760_from_shading_table(shading_table=t_high, latitude_deg=35.0, ghi_8760=[float("nan")], dhi_8760=[10.0])


if __name__ == "__main__":
    unittest.main()
