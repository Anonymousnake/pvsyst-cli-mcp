"""Dual-backend Rust vs pure-Python parity & physics tests for v0.36.0:
1. 8,760h Radial MV Collector Backward-Forward Sweep Load-Flow, POI SVG Sizing & IEC 60909-0 Short-Circuit Audit.
2. DEM Priority-Flood Depression Filling, D8 Flow Accumulation, SCS-CN Runoff & Flood/Scour Risk Audit.
"""
from __future__ import annotations

import math
import os
import unittest
from unittest import mock

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.engineering._mv_powerflow import simulate_mv_loadflow_and_short_circuit
from pvsyst_auto.scene._hydrology import analyze_dem_hydrology


class TestV036MvLoadFlowAndHydrology(unittest.TestCase):
    def test_mv_loadflow_svg_and_iec60909_parity_and_physics(self) -> None:
        # 1 substation (bus 0) feeding 2 radial 35 kV daisy-chain feeders of 4 MV transformers each (8 PV buses, 3.15 MW each = 25.2 MW)
        edges = [
            # Feeder A: 0 -> 1 -> 2 -> 3 -> 4
            (0, 1, 0.25, 0.20, 80.0, 350.0),
            (1, 2, 0.20, 0.16, 65.0, 300.0),
            (2, 3, 0.20, 0.16, 65.0, 240.0),
            (3, 4, 0.20, 0.16, 65.0, 185.0),
            # Feeder B: 0 -> 5 -> 6 -> 7 -> 8
            (0, 5, 0.30, 0.22, 95.0, 350.0),
            (5, 6, 0.22, 0.18, 70.0, 300.0),
            (6, 7, 0.22, 0.18, 70.0, 240.0),
            (7, 8, 0.22, 0.18, 70.0, 185.0),
        ]
        bus_kw = [0.0] + [3150.0] * 8
        hourly_p = [max(0.0, math.sin((h % 24 - 6) / 12.0 * math.pi)) * (0.7 + 0.3 * math.sin(h / 8760.0 * math.pi)) if 6 <= (h % 24) <= 18 else 0.0 for h in range(8760)]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            r_rs = simulate_mv_loadflow_and_short_circuit(
                edges=edges, bus_rated_kw=bus_kw, hourly_pu_p=hourly_p,
                v_nom_kv=35.0, target_pf_poi=0.95, inverter_pf=1.0,
                s_sc_grid_mva=500.0, tx_s_mva=40.0, tx_uk_pct=10.5,
            )
            # Inductive inverter operation (-0.97 PF absorbing Q) MUST reduce peak bus voltage rise vs unity PF
            r_abs_q = simulate_mv_loadflow_and_short_circuit(
                edges=edges, bus_rated_kw=bus_kw, hourly_pu_p=hourly_p,
                v_nom_kv=35.0, target_pf_poi=0.95, inverter_pf=-0.97,
                s_sc_grid_mva=500.0, tx_s_mva=40.0, tx_uk_pct=10.5,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            r_py = simulate_mv_loadflow_and_short_circuit(
                edges=edges, bus_rated_kw=bus_kw, hourly_pu_p=hourly_p,
                v_nom_kv=35.0, target_pf_poi=0.95, inverter_pf=1.0,
                s_sc_grid_mva=500.0, tx_s_mva=40.0, tx_uk_pct=10.5,
            )

        if has_rs:
            self.assertEqual(r_rs["backend"], "rust_mv_loadflow_sc")
        self.assertEqual(r_py["backend"], "python_mv_loadflow_sc")
        self.assertEqual(r_rs["energy"], r_py["energy"])
        self.assertEqual(r_rs["voltage_thermal"], r_py["voltage_thermal"])
        self.assertEqual(r_rs["reactive_svg_sizing"], r_py["reactive_svg_sizing"])
        self.assertEqual(r_rs["iec60909_short_circuit"], r_py["iec60909_short_circuit"])

        # Load-flow physics: PV export causes voltage rise > 1.0 pu at remote tail bus 8; absorbing Q lowers Vmax!
        self.assertGreater(r_rs["voltage_thermal"]["max_bus_v_pu"], 1.0)
        self.assertEqual(r_rs["voltage_thermal"]["worst_overvoltage_bus"], 8)
        self.assertLess(r_abs_q["voltage_thermal"]["max_bus_v_pu"], r_rs["voltage_thermal"]["max_bus_v_pu"])
        self.assertGreater(r_rs["energy"]["annual_mv_loss_pct"], 0.05)
        self.assertGreater(r_rs["reactive_svg_sizing"]["recommended_svg_rating_mvar"], 5.0)
        # IEC 60909 physics: fault current highest at substation bus 0, monotonically decreasing down feeder 0 -> 1 -> 4
        ik = r_rs["iec60909_short_circuit"]["bus_ik3_ka"]
        self.assertEqual(r_rs["iec60909_short_circuit"]["max_fault_bus"], 0)
        self.assertGreater(ik[0], ik[1])
        self.assertGreater(ik[1], ik[4])
        self.assertGreaterEqual(r_rs["iec60909_short_circuit"]["recommended_switchgear_icu_ka"], ik[0] * 1.15)

        # Validation parity (cyclic/disconnected graph rejected identically)
        bad_edges = [(0, 1, 0.2, 0.1, 10.0, 200.0), (1, 1, 0.2, 0.1, 10.0, 200.0)]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    simulate_mv_loadflow_and_short_circuit(edges=bad_edges, bus_rated_kw=[0.0, 1000.0, 1000.0], hourly_pu_p=[0.5])

    def test_dem_hydrology_priority_flood_d8_and_parity(self) -> None:
        # 30x30 DEM (300m x 300m, 10m cell): V-shaped valley draining south (y=0) with a 1.2m closed sinkhole at (15, 20)
        nx, ny, cell = 30, 30, 10.0
        z_grid = []
        for y in range(ny):
            for x in range(nx):
                z = 20.0 + 0.15 * y + 0.25 * abs(x - 15)
                if math.hypot(x - 15, y - 20) <= 2.2:
                    z -= 1.2  # closed depression ponding basin
                z_grid.append(z)
        assets = [
            ((155.0, 205.0), 101),  # inside sinkhole -> high risk (ponding >= 0.25 m)
            ((155.0, 25.0), 102),   # inside valley outlet gully -> high risk (channel flow)
            ((35.0, 255.0), 103),   # high ridge -> low risk
        ]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            h_rs = analyze_dem_hydrology(
                z_grid=z_grid, nx=nx, ny=ny, origin_x=0.0, origin_y=0.0, cell_size_m=cell,
                design_rainfall_mm=120.0, curve_number=78.0, channel_threshold_m2=2500.0, asset_points=assets,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            h_py = analyze_dem_hydrology(
                z_grid=z_grid, nx=nx, ny=ny, origin_x=0.0, origin_y=0.0, cell_size_m=cell,
                design_rainfall_mm=120.0, curve_number=78.0, channel_threshold_m2=2500.0, asset_points=assets,
            )

        if has_rs:
            self.assertEqual(h_rs["backend"], "rust_dem_hydrology")
        self.assertEqual(h_py["backend"], "python_dem_hydrology")
        for k in ("scs_cn_runoff_mm", "total_storm_runoff_m3", "max_contributing_area_m2", "max_depression_depth_m", "channel_cell_count", "total_drainage_length_m", "asset_risks"):
            self.assertEqual(h_rs[k], h_py[k], msg=f"Hydrology mismatch on {k}")

        self.assertGreater(h_rs["max_depression_depth_m"], 0.8)
        self.assertGreater(h_rs["total_drainage_length_m"], 100.0)
        self.assertGreater(h_rs["scs_cn_runoff_mm"], 50.0)
        risk_map = {r["asset_id"]: r["risk_level"] for r in h_rs["asset_risks"]}
        self.assertEqual(risk_map[101], "high")
        self.assertEqual(risk_map[102], "high")
        self.assertEqual(risk_map[103], "low")

        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    analyze_dem_hydrology(z_grid=[1.0] * 9, nx=3, ny=3, curve_number=105.0)

    def test_r1_powerflow_sc_and_hydrology_regressions(self) -> None:
        # 1. Terminal shunt-current overload detection, bus-0 generation accounting, v_min_pu=0.5 parity,
        #    and IEC 60909 §7.2.1 transfer-weighted converter contribution on 2-feeder tree
        edges_2f = [(0, 1, 0.5, 0.4, 500.0, 200.0), (0, 2, 1.5, 1.2, 500.0, 200.0)]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                # Bus 0 direct generation must appear in export & SVG sizing
                r0 = simulate_mv_loadflow_and_short_circuit(
                    edges=[(0, 1, 0.1, 0.1, 0.0, 300.0)], bus_rated_kw=[5000.0, 0.0],
                    hourly_pu_p=[1.0], v_nom_kv=35.0, v_min_pu=0.5,
                )
                self.assertEqual(r0["energy"]["total_generation_mwh"], 5.0)
                self.assertEqual(r0["energy"]["total_poi_export_mwh"], 5.0)

                # Unconverged extreme voltage-collapse case (50 MW over Z=10+j20 Ohm @ 33 kV exceeds nose-curve limit)
                r_col = simulate_mv_loadflow_and_short_circuit(
                    edges=[(0, 1, 10.0, 20.0, 0.0, 5000.0)], bus_rated_kw=[0.0, 50000.0],
                    hourly_pu_p=[1.0], v_nom_kv=33.0, inverter_pf=-0.95,
                )
                self.assertFalse(r_col["loadflow_converged"])
                self.assertFalse(r_col["voltage_thermal"]["voltage_compliant"])
                self.assertFalse(r_col["voltage_thermal"]["thermal_compliant"])

                # 2-feeder IEC 60909 §7.2.1: inverter on bus 1 contributes less than full rated current to fault on bus 2
                r_sc = simulate_mv_loadflow_and_short_circuit(
                    edges=edges_2f, bus_rated_kw=[0.0, 20000.0, 0.0], hourly_pu_p=[0.5],
                    v_nom_kv=35.0, s_sc_grid_mva=500.0, tx_s_mva=50.0, tx_uk_pct=6.0,
                )
                r_no_inv = simulate_mv_loadflow_and_short_circuit(
                    edges=edges_2f, bus_rated_kw=[0.0, 0.0, 0.0], hourly_pu_p=[0.5],
                    v_nom_kv=35.0, s_sc_grid_mva=500.0, tx_s_mva=50.0, tx_uk_pct=6.0,
                )
                delta_bus0 = r_sc["iec60909_short_circuit"]["bus_ik3_ka"][0] - r_no_inv["iec60909_short_circuit"]["bus_ik3_ka"][0]
                delta_bus2 = r_sc["iec60909_short_circuit"]["bus_ik3_ka"][2] - r_no_inv["iec60909_short_circuit"]["bus_ik3_ka"][2]
                self.assertLess(delta_bus2, delta_bus0 * 0.9)

                # Hydrology: outside-DEM asset & 64-bit asset_id + uninflated physical spill depth
                flat_dep = [10.0] * (11 * 11)
                flat_dep[5 * 11 + 5] = 9.954  # exact 0.046 m spill depth (< 0.05 m medium threshold!)
                h_r = analyze_dem_hydrology(
                    z_grid=flat_dep, nx=11, ny=11, origin_x=0.0, origin_y=0.0, cell_size_m=1.0,
                    asset_points=[((5.5, 5.5), 3_000_000_001), ((15.0, 5.5), 3_000_000_002)],
                )
                amap = {a["asset_id"]: a for a in h_r["asset_risks"]}
                self.assertAlmostEqual(amap[3_000_000_001]["depression_depth_m"], 0.046, places=3)
                self.assertEqual(amap[3_000_001 if False else 3_000_000_001]["risk_level"], "low")
                self.assertFalse(amap[3_000_000_002]["in_bounds"])
                self.assertEqual(amap[3_000_000_002]["risk_level"], "outside_dem")
                self.assertIsNone(amap[3_000_000_002]["depression_depth_m"])


if __name__ == "__main__":
    unittest.main()
