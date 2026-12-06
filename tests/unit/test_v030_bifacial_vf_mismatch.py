"""Unit & dual-backend parity tests for v0.30.0:
1. Rust 3D segmented ground-shadow view-factor bifacial rear irradiance engine (fixed & tracker + cross-slope + obstacles).
2. Rust 3-bypass-diode (full-cell vs half-cut 2x3) string electrical mismatch & String Inv vs Shade-Aware MPPT vs MLPE comparison.
3. Integration into prescreen_pv_candidates_bvh & plan_shade_aware_mppt_grouping(mismatch_weighted=True).
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.workflows._bifacial_vf import compute_bifacial_view_factor_3d
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo, prescreen_pv_candidates_bvh
from pvsyst_auto.workflows._shade_mismatch import simulate_string_electrical_mismatch
from pvsyst_auto.workflows._shade_mppt import plan_shade_aware_mppt_grouping


class TestV030BifacialAndMismatch(unittest.TestCase):
    def test_bifacial_view_factor_3d_physics_and_rust_python_parity(self) -> None:
        ghi, dhi, _ = generate_clear_sky_meteo(32.0, n_hours=720)
        cands = [
            {"tilt_deg": 25.0, "pitch_m": 7.0, "azimuth_deg": 0.0, "collector_width_m": 2.3, "hub_height_m": 1.0, "albedo": 0.20, "bifaciality": 0.75},
            {"tilt_deg": 25.0, "pitch_m": 7.0, "azimuth_deg": 0.0, "collector_width_m": 2.3, "hub_height_m": 2.2, "albedo": 0.50, "bifaciality": 0.75},
            {"tilt_deg": 0.0, "pitch_m": 6.5, "azimuth_deg": 0.0, "collector_width_m": 2.3, "hub_height_m": 1.8, "albedo": 0.35, "bifaciality": 0.80, "is_tracker": True, "backtracking": True, "cross_slope_deg": 4.0},
            {"tilt_deg": 25.0, "pitch_m": 7.0, "azimuth_deg": 0.0, "collector_width_m": 2.3, "hub_height_m": 1.5, "albedo": 0.25, "bifaciality": 0.0},
        ]
        obs = [((10.0, -4.0, 0.0), (14.0, -4.0, 0.0), (12.0, -4.0, 12.0))]

        res_rs, b_rs = compute_bifacial_view_factor_3d(latitude_deg=32.0, candidates=cands, ghi_8760=ghi, dhi_8760=dhi, obstacle_tris=obs)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            res_py, b_py = compute_bifacial_view_factor_3d(latitude_deg=32.0, candidates=cands, ghi_8760=ghi, dhi_8760=dhi, obstacle_tris=obs)

        if get_rust_core() is not None:
            self.assertEqual(b_rs, "rust_bifacial_vf")
        self.assertEqual(b_py, "python_bifacial_vf")
        self.assertEqual(len(res_rs), len(res_py))
        for a, b in zip(res_rs, res_py):
            for k in ("front_poa_kwh_m2", "rear_eff_kwh_m2", "rear_ground_kwh_m2", "rear_sky_kwh_m2", "bifacial_gain_pct"):
                self.assertAlmostEqual(a[k], b[k], places=2)

        # Higher albedo (0.50 vs 0.20) + higher hub (2.2m vs 1.0m) strictly increases rear irradiance & bifacial gain
        self.assertGreater(res_rs[1]["rear_eff_kwh_m2"], res_rs[0]["rear_eff_kwh_m2"] * 1.8)
        self.assertGreater(res_rs[1]["bifacial_gain_pct"], res_rs[0]["bifacial_gain_pct"] * 1.8)
        # Monofacial candidate (bifaciality=0) yields exact 0% bifacial gain
        self.assertEqual(res_rs[3]["bifacial_gain_pct"], 0.0)
        # View factor energy conservation <= 1.0
        for r in res_rs:
            self.assertLessEqual(r["mean_rear_vf_unshaded"] + r["mean_rear_vf_shaded"], 1.0 + 1e-6)

        # Upfront validation identical across backends
        for disable_rs in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": disable_rs}):
                with self.assertRaises(ValueError):
                    compute_bifacial_view_factor_3d(latitude_deg=32.0, candidates=[{"albedo": 1.5}], ghi_8760=ghi, dhi_8760=dhi)
                with self.assertRaises(ValueError):
                    compute_bifacial_view_factor_3d(latitude_deg=32.0, candidates=[{"hub_height_m": -1.0}], ghi_8760=ghi, dhi_8760=dhi)

    def test_prescreen_pv_candidates_bvh_bifacial_integration(self) -> None:
        ghi, dhi, tamb = generate_clear_sky_meteo(30.0, n_hours=720)
        mono = [{"tilt_deg": 25.0, "pitch_m": 7.0, "albedo": 0.30, "dc_kw": 1000.0}]
        bifi = [{"tilt_deg": 25.0, "pitch_m": 7.0, "albedo": 0.30, "dc_kw": 1000.0, "bifaciality": 0.75, "hub_height_m": 1.8}]
        r_mono, _ = prescreen_pv_candidates_bvh(latitude_deg=30.0, candidates=mono, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb)
        r_bifi, _ = prescreen_pv_candidates_bvh(latitude_deg=30.0, candidates=bifi, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb)
        self.assertNotIn("BifacialGain_pred_pct", r_mono[0])
        self.assertGreater(r_bifi[0]["BifacialGain_pred_pct"], 2.0)
        self.assertGreater(r_bifi[0]["E_Grid_pred_kwh"], r_mono[0]["E_Grid_pred_kwh"])

    def test_bypass_diode_electrical_mismatch_halfcut_vs_fullcell_and_parity(self) -> None:
        ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=480)
        # 8 tables in a 2x4 grid, tall obstacle casting partial shade on tables 0..3
        tables = [
            {"origin_m": [float(c * 14.0), float(r * 9.0), 1.0], "long_shed_m": 11.0, "larg_shed_m": 4.2, "tilt_deg": 22.0, "azimuth_deg": 0.0}
            for r in range(2) for c in range(4)
        ]
        obstacles = [{"kind": "box", "x": 6.0, "y": 14.0, "z": 0.0, "width_m": 22.0, "depth_m": 4.0, "height_m": 14.0}]

        plan_hc = plan_shade_aware_mppt_grouping(
            tables=tables, obstacles=obstacles, latitude_deg=35.0, n_groups=2,
            ghi=ghi, dhi=dhi, mismatch_weighted=True, cell_layout="half_cut",
        )
        plan_fc = plan_shade_aware_mppt_grouping(
            tables=tables, obstacles=obstacles, latitude_deg=35.0, n_groups=2,
            ghi=ghi, dhi=dhi, mismatch_weighted=True, cell_layout="full_cell",
        )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            plan_hc_py = plan_shade_aware_mppt_grouping(
                tables=tables, obstacles=obstacles, latitude_deg=35.0, n_groups=2,
                ghi=ghi, dhi=dhi, mismatch_weighted=True, cell_layout="half_cut",
            )

        m_hc = plan_hc["electrical_mismatch"]
        m_fc = plan_fc["electrical_mismatch"]
        m_py = plan_hc_py["electrical_mismatch"]
        if get_rust_core() is not None:
            self.assertEqual(m_hc["backend"], "rust_diode_mismatch")
        self.assertEqual(m_py["backend"], "python_diode_mismatch")

        # Exact Rust vs Python parity
        self.assertAlmostEqual(m_hc["overall_linear_loss_pct"], m_py["overall_linear_loss_pct"], places=2)
        self.assertAlmostEqual(m_hc["overall_electrical_loss_pct"], m_py["overall_electrical_loss_pct"], places=2)
        self.assertEqual(m_hc["architecture_comparison"], m_py["architecture_comparison"])
        self.assertEqual(plan_hc["table_mppt_group"], plan_hc_py["table_mppt_group"])

        # Electrical shading loss >= linear geometric shading loss (mismatch amplification >= 1.0)
        self.assertGreaterEqual(m_hc["overall_electrical_loss_pct"], m_hc["overall_linear_loss_pct"])
        self.assertGreaterEqual(m_fc["overall_electrical_loss_pct"], m_hc["overall_electrical_loss_pct"])
        # Shade-Aware MPPT & MLPE should not perform worse than unclustered string baseline under shading
        comp = m_hc["architecture_comparison"]
        self.assertLessEqual(comp["shade_aware_mppt_loss_pct"], comp["string_inverter_loss_pct"] + 0.05)

    def test_codex_r1_regressions_flat_row_clipping_halfcut_tracker_and_validation(self) -> None:
        # 1. Flat 0-deg row (pitch=12m, hub=0.35m) must NEVER panic in Rust
        ghi, dhi, tamb = generate_clear_sky_meteo(35.0, n_hours=48)
        flat_c = [{"tilt_deg": 0.0, "pitch_m": 12.0, "collector_width_m": 2.3, "hub_height_m": 0.35, "albedo": 0.3, "bifaciality": 0.8}]
        r_rs, _ = compute_bifacial_view_factor_3d(latitude_deg=35.0, candidates=flat_c, ghi_8760=ghi, dhi_8760=dhi)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            r_py, _ = compute_bifacial_view_factor_3d(latitude_deg=35.0, candidates=flat_c, ghi_8760=ghi, dhi_8760=dhi)
        self.assertAlmostEqual(r_rs[0]["bifacial_gain_pct"], r_py[0]["bifacial_gain_pct"], places=2)

        # 2. Bifacial gain MUST obey strict hourly AC/grid cap (100 kW cap for 1 hour <= 100.0 kWh)
        cap_c = [{"tilt_deg": 20.0, "pitch_m": 7.0, "albedo": 0.5, "dc_kw": 1000.0, "dc_ac_ratio": 1.2, "grid_limit_kw": 100.0, "bifaciality": 0.85, "hub_height_m": 2.0}]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                r_cap, _ = prescreen_pv_candidates_bvh(
                    latitude_deg=25.0, candidates=cap_c,
                    ghi_8760=[950.0] * 24, dhi_8760=[100.0] * 24, tamb_8760=[25.0] * 24,
                )
                # At most 12 daylight hours x 100 kW = 1200 kWh (and 1-hour slice <= 100 kWh)
                r_1h, _ = prescreen_pv_candidates_bvh(
                    latitude_deg=25.0, candidates=cap_c,
                    ghi_8760=[0.0] * 12 + [950.0], dhi_8760=[0.0] * 12 + [100.0], tamb_8760=[25.0] * 13,
                )
                self.assertLessEqual(r_1h[0]["E_Grid_pred_kwh"], 100.0 + 1e-6)

        # 3. 1-module half-cut string with mlpe_eta=1.0 agrees identically with unity-efficiency optimizer
        q1 = [((0.0, 0.0, 1.0), (4.0, 0.0, 1.0), (4.0, 2.0, 1.5), (0.0, 2.0, 1.5), 0)]
        obs_asym = [
            ((0.0, 2.2, 0.0), (1.8, 2.2, 0.0), (1.8, 2.2, 8.0)),
            ((2.2, 3.0, 0.0), (4.0, 3.0, 0.0), (4.0, 3.0, 6.0)),
        ]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                m1 = simulate_string_electrical_mismatch(
                    latitude_deg=35.0, table_quads=q1, obstacle_tris=obs_asym,
                    mppt_groups=[0], ghi_8760=ghi, dhi_8760=dhi, cell_layout="half_cut", mlpe_eta=1.0,
                )
                ac = m1["architecture_comparison"]
                self.assertAlmostEqual(ac["string_inverter_loss_pct"], ac["mlpe_optimizer_loss_pct"], places=2)

        # 4. Dynamic tracker mismatch uses real hourly tracker pose (non-zero loss at phi_max=75, backtracking=False)
        ghi_5d, dhi_5d, _ = generate_clear_sky_meteo(35.0, n_hours=120)
        trks = [{"kind": "tracker", "origin_m": [i * 4.5, 0.0, 2.0], "long_shed_m": 10.0, "larg_shed_m": 4.0, "axis_azimuth_deg": 90.0, "phi_max_deg": 75.0, "backtracking": False} for i in range(3)]
        p_trk_rs = plan_shade_aware_mppt_grouping(tables=trks, latitude_deg=35.0, n_groups=2, ghi=ghi_5d, dhi=dhi_5d, mismatch_weighted=True)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            p_trk_py = plan_shade_aware_mppt_grouping(tables=trks, latitude_deg=35.0, n_groups=2, ghi=ghi_5d, dhi=dhi_5d, mismatch_weighted=True)
        self.assertGreater(p_trk_rs["electrical_mismatch"]["overall_electrical_loss_pct"], 5.0)
        self.assertAlmostEqual(
            p_trk_rs["electrical_mismatch"]["overall_electrical_loss_pct"],
            p_trk_py["electrical_mismatch"]["overall_electrical_loss_pct"], places=2,
        )

        # 5. Sloped ground beam-only hour with sun below sloped local horizon -> 0 rear ground irradiance
        # At sunrise (hour 6, sun in East), cross_slope=+25 deg rises eastward so ground normal points West -> dot(sun, gn) <= 0
        r_slp_away, _ = compute_bifacial_view_factor_3d(
            latitude_deg=0.0,
            candidates=[{"tilt_deg": 0.0, "pitch_m": 7.0, "hub_height_m": 1.5, "albedo": 0.5, "bifaciality": 0.8, "is_tracker": True, "cross_slope_deg": 25.0}],
            ghi_8760=[0.0] * 6 + [200.0] + [0.0] * 17,
            dhi_8760=[0.0] * 24,
        )
        r_slp_toward, _ = compute_bifacial_view_factor_3d(
            latitude_deg=0.0,
            candidates=[{"tilt_deg": 0.0, "pitch_m": 7.0, "hub_height_m": 1.5, "albedo": 0.5, "bifaciality": 0.8, "is_tracker": True, "cross_slope_deg": -25.0}],
            ghi_8760=[0.0] * 6 + [200.0] + [0.0] * 17,
            dhi_8760=[0.0] * 24,
        )
        self.assertEqual(r_slp_away[0]["rear_ground_kwh_m2"], 0.0)
        self.assertGreater(r_slp_toward[0]["rear_ground_kwh_m2"], 0.0)

        # 6. Validation parity across Rust & Python (short DHI, negative group ID)
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    simulate_string_electrical_mismatch(latitude_deg=35.0, table_quads=q1, ghi_8760=[100.0, 200.0], dhi_8760=[10.0])
                with self.assertRaises(ValueError):
                    simulate_string_electrical_mismatch(latitude_deg=35.0, table_quads=q1, mppt_groups=[-1], ghi_8760=ghi, dhi_8760=dhi)
                with self.assertRaises(ValueError):
                    simulate_string_electrical_mismatch(latitude_deg=35.0, table_quads=q1, ghi_8760=[100.0, 200.0], dhi_8760=[10.0, float("nan")])

        # 7. Codex R2 regressions: front-side obstacle shadow preserved in bifacial prescreen + phi_max=2 deg accepted
        wall_front = [((-50.0, -3.0, 0.0), (50.0, -3.0, 0.0), (50.0, -3.0, 40.0)), ((-50.0, -3.0, 0.0), (50.0, -3.0, 40.0), (-50.0, -3.0, 40.0))]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                r_blk, _ = prescreen_pv_candidates_bvh(
                    latitude_deg=35.0,
                    candidates=[{"tilt_deg": 20.0, "pitch_m": 8.0, "albedo": 0.0, "bifaciality": 0.8, "dc_kw": 1000.0, "hub_height_m": 1.5}],
                    ghi_8760=[0.0] * 12 + [900.0], dhi_8760=[0.0] * 13, tamb_8760=[25.0] * 13,
                    obstacle_tris=wall_front,
                )
                self.assertEqual(r_blk[0]["E_Grid_pred_kwh"], 0.0)
                r_low_phi, _ = compute_bifacial_view_factor_3d(
                    latitude_deg=35.0,
                    candidates=[{"tilt_deg": 0.0, "pitch_m": 7.0, "hub_height_m": 1.5, "albedo": 0.25, "bifaciality": 0.8, "is_tracker": True, "phi_max_deg": 2.0}],
                    ghi_8760=ghi[:24], dhi_8760=dhi[:24],
                )
                self.assertEqual(len(r_low_phi), 1)


if __name__ == "__main__":
    unittest.main()
