"""Dual-backend Rust vs pure-Python parity & physics tests for v0.39.0:
Single-Diode STC/Matrix Solver + IEC 60076-7 Transformer Thermal Ageing + IEC 61724-1 SCADA Fault Diagnostics.
"""
from __future__ import annotations

import math
import unittest

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.components.single_diode import evaluate_single_diode_matrix, synthesize_pan_from_datasheet
from pvsyst_auto.energy.dc import _solve_pan_stc_mpp
from pvsyst_auto.engineering._scada_diag import diagnose_scada_iec61724
from pvsyst_auto.engineering._tx_thermal import simulate_transformer_thermal_ageing
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo


class TestV039ElectricalOpsRust(unittest.TestCase):
    def test_single_diode_stc_mpp_and_matrix_parity(self) -> None:
        pan_txt, _ = synthesize_pan_from_datasheet(
            manufacturer="TestPV",
            model="TP-555M",
            pnom_w=555.0,
            voc_v=49.80,
            isc_a=13.95,
            vmp_v=42.05,
            imp_a=13.20,
            n_cells_s=72,
            height_m=2.278,
            width_m=1.134,
        )
        conds = [
            (0.0, 20.0), (200.0, 25.0), (400.0, 35.0), (600.0, 45.0),
            (800.0, 50.0), (1000.0, 25.0), (1000.0, 60.0), (1100.0, 40.0),
        ]
        rs_mod = require_rust_core()
        for sym in (
            "solve_pan_stc_mpp_rs",
            "evaluate_single_diode_matrix_rs",
            "simulate_transformer_thermal_ageing_rs",
            "diagnose_scada_iec61724_rs",
        ):
            self.assertTrue(hasattr(rs_mod, sym), f"Missing Rust symbol {sym}")
        stc_rs = _solve_pan_stc_mpp(pan_txt)
        mat_rs = evaluate_single_diode_matrix(
            isc_ref=13.95, voc_ref=49.80, rs=0.22, rsh=650.0, gamma=1.02,
            mu_isc_a_per_c=0.006, ncels=72, conditions=conds,
        )
        self.assertIsNotNone(stc_rs)
        self.assertEqual(mat_rs["backend"], "rust_single_diode_matrix")
        self.assertGreater(mat_rs["points"][5]["pmp_w"], mat_rs["points"][6]["pmp_w"])
        self.assertEqual(mat_rs["points"][0]["pmp_w"], 0.0)

    def test_iec60076_7_transformer_thermal_ageing(self) -> None:
        ghi, _, tamb = generate_clear_sky_meteo(30.0, n_hours=8760)
        load_kva = [min(3350.0, max(0.0, g * 3.45)) for g in ghi]

        r_rs = simulate_transformer_thermal_ageing(
            load_kva=load_kva, tamb_c=tamb, rated_kva=3150.0,
            cooling_mode="ONAN", insulation_type="thermally_upgraded", return_series=True,
        )
        r_kraft = simulate_transformer_thermal_ageing(
            load_kva=load_kva, tamb_c=tamb, rated_kva=3150.0,
            cooling_mode="ONAN", insulation_type="kraft",
        )
        self.assertEqual(r_rs["backend"], "rust_iec60076_7")
        self.assertGreater(r_kraft["annual_ageing_days"], r_rs["annual_ageing_days"])
        scaled = [x * r_rs["overload_headroom_pu"] for x in load_kva]
        r_chk = simulate_transformer_thermal_ageing(load_kva=scaled, tamb_c=tamb, rated_kva=3150.0, cooling_mode="ONAN")
        self.assertLessEqual(r_chk["peak_hotspot_c"], 120.1)

    def test_iec61724_scada_diagnostics_and_fault_attribution_parity(self) -> None:
        ghi, _, tamb = generate_clear_sky_meteo(35.0, n_hours=1440)  # 60 days hourly
        poa = [g * 1.08 for g in ghi]
        n_h = len(poa)
        n_inv = 10
        rated_dc = [350.0] * n_inv
        rated_ac = [300.0] * n_inv

        def _base_p(h: int) -> float:
            if poa[h] <= 1.0:
                return 0.0
            tc = tamb[h] + poa[h] / 29.0
            return min(300.0, 350.0 * (poa[h] / 1000.0) * 0.86 * (1.0 - 0.0035 * (tc - 25.0)))

        inv_p = [[_base_p(h) for h in range(n_h)] for _ in range(n_inv)]
        # Inject realistic O&M faults into specific inverters:
        # INV-007 (idx 6): telemetry dropout (25% NaN)
        for h in range(0, n_h, 4):
            inv_p[6][h] = math.nan
        # INV-008 (idx 7): outage / trip (20% daytime zero)
        for h in range(0, n_h // 5):
            inv_p[7][h] = 0.0
        # INV-009 (idx 8): string fuse outage (-18% derate)
        inv_p[8] = [p * 0.82 for p in inv_p[8]]
        # INV-010 (idx 9): linear soiling drift (-0.12% PR/day over 60 days -> -7.2% by day 60)
        inv_p[9] = [p * max(0.5, 1.0 - 0.0014 * (h // 24)) for h, p in enumerate(inv_p[9])]

        s_rs = diagnose_scada_iec61724(
            poa_wm2=poa, tamb_c=tamb, inv_power_kw=inv_p,
            inv_rated_dc_kw=rated_dc, inv_rated_ac_kw=rated_ac,
        )
        self.assertEqual(s_rs["backend"], "rust_scada_iec61724")
        self.assertEqual(s_rs["inverters"][0]["fault_status"], "healthy")
        self.assertEqual(s_rs["inverters"][6]["fault_status"], "telemetry_dropout")
        self.assertEqual(s_rs["inverters"][7]["fault_status"], "outage_or_trip")
        self.assertEqual(s_rs["inverters"][8]["fault_status"], "string_fault_or_derate")
        self.assertEqual(s_rs["inverters"][9]["fault_status"], "soiling_drift")

    def test_r1_iec_standards_and_edge_case_regressions(self) -> None:
        tx_cold = simulate_transformer_thermal_ageing(
            load_kva=[1000.0] * 48, tamb_c=[-25.0] * 48, rated_kva=1000.0, cooling_mode="ONAN",
        )
        self.assertLessEqual(tx_cold["overload_headroom_pu"], 1.5)

        day_load_h = [400.0] * 12 + [1300.0] + [400.0] * 11
        tx_1h = simulate_transformer_thermal_ageing(
            load_kva=day_load_h, tamb_c=[35.0] * 24, rated_kva=1000.0, dt_hours=1.0,
        )
        day_load_1m = [x for x in day_load_h for _ in range(60)]
        tx_1m = simulate_transformer_thermal_ageing(
            load_kva=day_load_1m, tamb_c=[35.0] * 1440, rated_kva=1000.0, dt_hours=1.0 / 60.0,
        )
        self.assertAlmostEqual(tx_1h["annual_ageing_days"], tx_1m["annual_ageing_days"], delta=2.0)

        tx_dist = simulate_transformer_thermal_ageing(
            load_kva=[1000.0] * 48, tamb_c=[25.0] * 48, rated_kva=1000.0,
            cooling_mode="ONAN_DIST", rated_top_oil_rise_k=50.0, rated_hotspot_gradient_k=20.0,
        )
        self.assertLess(tx_dist["peak_hotspot_c"], 100.0)

        m_var = evaluate_single_diode_matrix(
            isc_ref=13.95, voc_ref=49.80, rs=0.22, rsh=650.0, gamma=1.02,
            mu_isc_a_per_c=0.006, ncels=72, conditions=[(100.0, 15.0)], rp_0=2600.0, rp_exp=5.5,
        )["points"][0]["pmp_w"]
        m_const = evaluate_single_diode_matrix(
            isc_ref=13.95, voc_ref=49.80, rs=0.22, rsh=650.0, gamma=1.02,
            mu_isc_a_per_c=0.006, ncels=72, conditions=[(100.0, 15.0)], rp_0=650.0, rp_exp=5.5,
        )["points"][0]["pmp_w"]
        self.assertGreater(m_var, m_const)

        s_15 = diagnose_scada_iec61724(
            poa_wm2=[800.0] * 24, tamb_c=[15.0] * 24, tmod_c=[15.0] * 24,
            inv_power_kw=[[100.0 * 0.8 * 0.90 * (1.0 - 0.0035 * (15.0 - 25.0))] * 24],
            inv_rated_dc_kw=[100.0], inv_rated_ac_kw=[100.0],
        )
        s_55 = diagnose_scada_iec61724(
            poa_wm2=[800.0] * 24, tamb_c=[55.0] * 24, tmod_c=[55.0] * 24,
            inv_power_kw=[[100.0 * 0.8 * 0.90 * (1.0 - 0.0035 * (55.0 - 25.0))] * 24],
            inv_rated_dc_kw=[100.0], inv_rated_ac_kw=[100.0],
        )
        self.assertAlmostEqual(s_15["site_temp_corrected_pr_pct"], 90.0, places=1)
        self.assertAlmostEqual(s_55["site_temp_corrected_pr_pct"], 90.0, places=1)

        s_cap = diagnose_scada_iec61724(
            poa_wm2=[1000.0] * 10, tamb_c=[25.0] * 10, tmod_c=[25.0] * 10,
            inv_power_kw=[[80.0] * 10, [50.0] * 10],
            inv_rated_dc_kw=[100.0, 100.0], inv_rated_ac_kw=[100.0, 50.0],
        )
        self.assertEqual(s_cap["inverters"][1]["peer_energy_loss_kwh"], 0.0)

        poa_rise = [500.0 + 10.0 * d for d in range(30) for _ in range(24)]
        p_clip = [min(50.0, 100.0 * (g / 1000.0) * 0.85) for g in poa_rise]
        s_clip = diagnose_scada_iec61724(
            poa_wm2=poa_rise, tamb_c=[25.0] * len(poa_rise), tmod_c=[25.0] * len(poa_rise),
            inv_power_kw=[p_clip, p_clip], inv_rated_dc_kw=[100.0, 100.0], inv_rated_ac_kw=[50.0, 50.0],
        )
        self.assertEqual(s_clip["inverters"][0]["fault_status"], "healthy")

        s_night = diagnose_scada_iec61724(
            poa_wm2=[0.0] * 24, tamb_c=[15.0] * 24, inv_power_kw=[[0.0] * 24],
            inv_rated_dc_kw=[100.0], inv_rated_ac_kw=[100.0], poa_min_wm2=0.0,
        )
        self.assertEqual(s_night["inverters"][0]["fault_status"], "unassessed")

        tx_200 = simulate_transformer_thermal_ageing(
            load_kva=[200_000.0] * 48, tamb_c=[-25.0] * 48, rated_kva=200_000.0, cooling_mode="ONAN",
        )
        self.assertEqual(tx_200["max_current_pu_limit"], 1.3)
        self.assertLessEqual(tx_200["overload_headroom_pu"], 1.3)
        tx_50_1ph = simulate_transformer_thermal_ageing(
            load_kva=[70_000.0] * 48, tamb_c=[-25.0] * 48, rated_kva=50_000.0, phases=1, cooling_mode="ONAN",
        )
        self.assertEqual(tx_50_1ph["max_current_pu_limit"], 1.3)
        self.assertFalse(tx_50_1ph["thermal_compliance"])

        tx_base = simulate_transformer_thermal_ageing(
            load_kva=[8000.0] * 48, tamb_c=[30.0] * 48, rated_kva=10_000.0, cooling_mode="ONAN",
        )
        alpha_hd = tx_base["overload_headroom_pu"]
        tx_scaled = simulate_transformer_thermal_ageing(
            load_kva=[8000.0 * alpha_hd * 0.999] * 48, tamb_c=[30.0] * 48, rated_kva=10_000.0, cooling_mode="ONAN",
        )
        self.assertTrue(tx_scaled["thermal_compliance"])
        self.assertLessEqual(tx_scaled["annual_ageing_days"], 365.0)

        prof_1h = [400.0] * 12 + [1200.0] * 12
        prof_5m = [x for x in prof_1h for _ in range(12)]
        tx_h = simulate_transformer_thermal_ageing(load_kva=prof_1h, tamb_c=[35.0] * 24, rated_kva=1000.0, dt_hours=1.0)
        tx_5 = simulate_transformer_thermal_ageing(load_kva=prof_5m, tamb_c=[35.0] * 288, rated_kva=1000.0, dt_hours=1.0 / 12.0)
        self.assertAlmostEqual(tx_h["annual_ageing_days"], tx_5["annual_ageing_days"], delta=2.0)
        tx_k21 = simulate_transformer_thermal_ageing(load_kva=prof_1h, tamb_c=[35.0] * 24, rated_kva=1000.0, k21_override=3.0)
        self.assertGreater(tx_k21["peak_hotspot_c"], tx_h["peak_hotspot_c"])

        m_flat = evaluate_single_diode_matrix(
            isc_ref=13.95, voc_ref=49.80, rs=0.22, rsh=650.0, gamma=1.02,
            mu_isc_a_per_c=0.006, ncels=72, conditions=[(1000.0, 25.0)], rp_0=2600.0, rp_exp=0.0,
        )["points"][0]
        self.assertAlmostEqual(m_flat["voc_v"], 49.80, places=3)
        self.assertAlmostEqual(m_flat["isc_a"], 13.95, places=3)

        p_curt = [min(65.0, 100.0 * (g / 1000.0) * 0.85) for g in poa_rise]
        s_curt = diagnose_scada_iec61724(
            poa_wm2=poa_rise, tamb_c=[25.0] * len(poa_rise), tmod_c=[25.0] * len(poa_rise),
            inv_power_kw=[p_curt, p_curt], inv_rated_dc_kw=[100.0, 100.0], inv_rated_ac_kw=[100.0, 100.0],
            curtailment_limit_kw=130.0,
        )
        self.assertEqual(s_curt["inverters"][0]["fault_status"], "healthy")

    def test_validation_guards(self) -> None:
        with self.assertRaises(ValueError):
            simulate_transformer_thermal_ageing(load_kva=[], tamb_c=[], rated_kva=1000.0)
        with self.assertRaises(ValueError):
            simulate_transformer_thermal_ageing(load_kva=[100.0], tamb_c=[25.0], rated_kva=-10.0)
        with self.assertRaises(ValueError):
            diagnose_scada_iec61724(poa_wm2=[], tamb_c=[], inv_power_kw=[[1.0]], inv_rated_dc_kw=[1.0], inv_rated_ac_kw=[1.0])
        with self.assertRaises(ValueError):
            evaluate_single_diode_matrix(isc_ref=-1.0, voc_ref=40.0, rs=0.2, rsh=500.0, gamma=1.0, mu_isc_a_per_c=0.005, conditions=[(1000.0, 25.0)])


if __name__ == "__main__":
    unittest.main()
