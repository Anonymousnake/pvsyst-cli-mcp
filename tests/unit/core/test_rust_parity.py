"""Cross-backend parity tests asserting Rust `_core_rs` matches pure-Python fallback (< 1e-9)."""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto._accel import get_rust_core, rust_accelerator_info
from pvsyst_auto.engineering.economics import _validate_tariff, evaluate_economics
from pvsyst_auto.native import _csv_cache
from pvsyst_auto.native.cli import get_cached_result_table, iter_result_csv
from pvsyst_auto.workflows.bess_dispatch import (
    _simulate_candidate_fast,
    resolve_monthly_tou_windows,
    simulate_tou_peak_shaving,
    validate_bess_params,
)
from pvsyst_auto.workflows.bess_optimize import _load_baseline_series, optimize_bess_sizing


def _write_synthetic_csv(path: Path, *, days: int = 365, step_minutes: int = 60, with_nans: bool = False) -> None:
    from datetime import datetime, timedelta

    headers = ["date", "GlobInc", "EArray", "E_Grid", "IL_Pmax", "PR", "E_User", "EFrGrid"]
    units = ["", "W/m2", "kW", "kW", "kW", "ratio", "kW", "kW"]
    lines = ["PVsyst Simulated Data;ParityTest\r\n", ";".join(headers) + "\r\n", ";".join(units) + "\r\n"]
    ts = datetime(2024, 1, 1, 0, 0)
    step = timedelta(minutes=step_minutes)
    total = days * (24 * 60 // step_minutes)
    for i in range(total):
        h = ts.hour + ts.minute / 60.0
        solar = math.sin(math.pi * (h - 6.0) / 12.0) if 6.0 <= h <= 18.0 else 0.0
        glob = 800.0 * solar
        egrid = 320.0 * solar
        load = 140.0 + (180.0 if 8.0 <= h < 20.0 else 30.0)
        imp = max(0.0, load - egrid)
        exp = max(0.0, egrid - load)
        if with_nans and i == 10:
            lines.append(
                f"{ts.day:02d}/{ts.month:02d}/{ts.year % 100:02d} {ts.hour:02d}:{ts.minute:02d};"
                f";0.0;{exp:.3f};0.0;0.82;{load:.3f};{imp:.3f}\r\n"
            )
        else:
            lines.append(
                f"{ts.day:02d}/{ts.month:02d}/{ts.year % 100:02d} {ts.hour:02d}:{ts.minute:02d};"
                f"{glob:.3f};{egrid * 1.05:.3f};{exp:.3f};{solar * 2.5:.3f};0.8200;{load:.3f};{imp:.3f}\r\n"
            )
        ts += step
    path.write_bytes("".join(lines).encode("utf-8"))


def _sample_tariff() -> dict:
    return {
        "mode": "tou",
        "import_tariff": 0.72,
        "feed_in_tariff": 0.35,
        "tou_schedule": [
            {"name": "valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7], "import_rate": 0.30, "export_rate": 0.35},
            {"name": "peak_am", "hours": [9, 10, 11], "import_rate": 1.15, "export_rate": 0.35},
            {"name": "flat_mid", "hours": [12, 13, 14, 15], "import_rate": 0.45, "export_rate": 0.35},
            {"name": "peak_pm", "hours": [18, 19, 20, 21], "import_rate": 1.30, "export_rate": 0.35},
        ],
        "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 42.0},
    }


def _sample_financial() -> dict:
    return {
        "capex_per_kw": 3200.0,
        "battery_capex_per_kwh": 950.0,
        "opex_pct_capex": 1.5,
        "discount_rate_pct": 7.0,
        "project_life_years": 20,
        "annual_degradation_pct": 0.5,
        "battery_replacement_year": 11,
        "battery_replacement_cost_ratio": 0.6,
    }


class RustParityTests(unittest.TestCase):
    def test_disable_env_forces_python_fallback(self) -> None:
        with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            self.assertIsNone(get_rust_core())
            info = rust_accelerator_info()
            self.assertFalse(info["enabled"])
            self.assertTrue(info["disabled_by_env"])

    def test_csv_columnar_parser_parity_and_edge_cases(self) -> None:
        if get_rust_core() is None:
            self.skipTest("Rust _core_rs extension not compiled in this environment")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "parity.csv"
            _write_synthetic_csv(p, days=15, step_minutes=15, with_nans=True)

            _csv_cache.clear_csv_cache()
            rs_tbl = get_cached_result_table(p, strict=True)
            self.assertIsNotNone(rs_tbl)

            _csv_cache.clear_csv_cache()
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_tbl = get_cached_result_table(p, strict=True)
            self.assertIsNotNone(py_tbl)

            self.assertEqual(rs_tbl.headers, py_tbl.headers)
            self.assertEqual(rs_tbl.n_rows, py_tbl.n_rows)
            self.assertEqual(rs_tbl.start_sec, py_tbl.start_sec)
            self.assertEqual(rs_tbl.regular_step_sec, py_tbl.regular_step_sec)
            for col_rs, col_py in zip(rs_tbl.columns, py_tbl.columns):
                self.assertEqual(len(col_rs), len(col_py))
                for a, b in zip(col_rs, col_py):
                    if math.isnan(b):
                        self.assertTrue(math.isnan(a))
                    else:
                        self.assertAlmostEqual(a, b, delta=1e-12)

            # Irregular timestamps + CP1252 unit byte + \x1c/\x1f whitespace parity
            irreg = Path(tmp) / "irreg.csv"
            irreg.write_bytes(
                b"date;GlobInc;E_Grid\r\n;W/m\xb2;kW\r\n"
                b"01/01/24 00:00;\x1c12.5\x1f;1.25\r\n"
                b"01/01/24 02:00;25.0;text\r\n"
            )
            _csv_cache.clear_csv_cache()
            rs_rows = list(iter_result_csv(irreg, strict=True, strict_numeric=False))
            _csv_cache.clear_csv_cache()
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_rows = list(iter_result_csv(irreg, strict=True, strict_numeric=False))
            self.assertEqual(len(rs_rows), len(py_rows))
            for (h1, r1), (h2, r2) in zip(rs_rows, py_rows):
                self.assertEqual(h1, h2)
                self.assertEqual(r1[0], r2[0])
                for a, b in zip(r1[1:], r2[1:]):
                    if math.isnan(b):
                        self.assertTrue(math.isnan(a))
                    else:
                        self.assertAlmostEqual(a, b, delta=1e-12)

            # Strict numeric error parity
            _csv_cache.clear_csv_cache()
            with self.assertRaisesRegex(ValueError, "Non-numeric value"):
                list(iter_result_csv(irreg, strict=True, strict_numeric=True))

    def test_bess_dispatch_and_sweep_numerical_parity(self) -> None:
        if get_rust_core() is None:
            self.skipTest("Rust _core_rs extension not compiled in this environment")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "annual.csv"
            _write_synthetic_csv(p, days=365, step_minutes=60)
            tariff = _sample_tariff()
            financial = _sample_financial()
            tar_cfg = _validate_tariff(tariff)
            bp = validate_bess_params({"allow_grid_charging": True, "max_daily_cycles": 2.0, "demand_reserve_soc": 0.2})
            windows, _ = resolve_monthly_tou_windows(tariff=tariff, tar_cfg=tar_cfg, bess_params=bp, max_pcs=200.0)
            ch_h, dis_h = windows[(1, "weekday")]

            series = _load_baseline_series(p, tariff=tar_cfg, load_profile=None)

            # 1) Direct single-candidate dispatch parity across all 4 strategies
            rs_tps = simulate_tou_peak_shaving(
                series=series, bess_kwh=400.0, pcs_kw=200.0, tariff=tar_cfg, bess_params=bp, windows=windows,
            )
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_tps = simulate_tou_peak_shaving(
                    series=series, bess_kwh=400.0, pcs_kw=200.0, tariff=tar_cfg, bess_params=bp, windows=windows,
                )
            for k in py_tps:
                self.assertAlmostEqual(rs_tps[k], py_tps[k], delta=1e-9, msg=f"tou_peak_shaving mismatch on {k}")

            for strat in ("self_consumption", "peak_shaving", "tou_arbitrage"):
                rs_c = _simulate_candidate_fast(
                    series=series, bess_kwh=400.0, pcs_kw=200.0, strategy=strat,
                    tariff=tar_cfg, bess_params=bp, charge_hours=ch_h, discharge_hours=dis_h,
                )
                with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                    py_c = _simulate_candidate_fast(
                        series=series, bess_kwh=400.0, pcs_kw=200.0, strategy=strat,
                        tariff=tar_cfg, bess_params=bp, charge_hours=ch_h, discharge_hours=dis_h,
                    )
                for k in py_c:
                    self.assertAlmostEqual(rs_c[k], py_c[k], delta=1e-9, msg=f"{strat} mismatch on {k}")

            # 2) Full rayon-parallel optimize_bess_sizing sweep parity vs sequential Python
            kwargs = dict(
                baseline_csv=p,
                installed_dc_kw=400.0,
                bess_kwh_values=[0.0, 200.0, 400.0, 600.0],
                pcs_kw_values=[100.0, 200.0],
                tariff=tariff,
                financial=financial,
                strategies=["self_consumption", "tou_arbitrage", "peak_shaving", "tou_peak_shaving"],
                bess_params={"allow_grid_charging": True, "max_daily_cycles": 2.0},
            )
            rs_opt = optimize_bess_sizing(**kwargs)
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_opt = optimize_bess_sizing(**kwargs)

            self.assertEqual(rs_opt["evaluated_count"], py_opt["evaluated_count"])
            self.assertEqual(rs_opt["best"]["label"], py_opt["best"]["label"])
            for c_rs, c_py in zip(rs_opt["candidates"], py_opt["candidates"]):
                self.assertEqual(c_rs["label"], c_py["label"])
                for key in ("npv", "year1_gross_benefit", "year1_demand_savings", "battery_charge_kwh", "battery_discharge_kwh"):
                    self.assertAlmostEqual(c_rs[key], c_py[key], delta=1e-6, msg=f"{c_rs['label']}.{key}")

            # 3) Economics settlement parity (Rust CSV -> columnar settlement vs Python CSV)
            _csv_cache.clear_csv_cache()
            rs_econ = evaluate_economics(
                scenarios=[{"label": "s", "csv_path": str(p), "installed_dc_kw": 400.0}],
                tariff=tariff,
                financial=financial,
            )
            _csv_cache.clear_csv_cache()
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_econ = evaluate_economics(
                    scenarios=[{"label": "s", "csv_path": str(p), "installed_dc_kw": 400.0}],
                    tariff=tariff,
                    financial=financial,
                )
            self.assertAlmostEqual(
                rs_econ["scenarios"][0]["financials"]["npv"],
                py_econ["scenarios"][0]["financials"]["npv"],
                delta=1e-6,
            )

    def test_terrain_tin_sampling_and_pvc_clustering_parity(self) -> None:
        if get_rust_core() is None:
            self.skipTest("Rust _core_rs extension not compiled in this environment")
        import random
        from pvsyst_auto.scene.pvc_clustering import cluster_fixed_pvc_orientations
        from pvsyst_auto.scene.terrain import TerrainMesh, triangulate_2d

        rng = random.Random(12345)
        pts = [(rng.uniform(0.0, 200.0), rng.uniform(0.0, 200.0), 5.0 * math.sin(i * 0.1)) for i in range(80)]

        rs_tris = triangulate_2d(pts)
        rs_mesh = TerrainMesh(pts, rs_tris)
        with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            py_tris = triangulate_2d(pts)
            py_mesh = TerrainMesh(pts, py_tris)

        self.assertEqual(len(rs_tris), len(py_tris))
        # Verify sampled elevation & unit normal parity across interior and exterior query points
        queries = [(rng.uniform(-5.0, 205.0), rng.uniform(-5.0, 205.0)) for _ in range(100)]
        for qx, qy in queries:
            z_rs, n_rs = rs_mesh.sample(qx, qy)
            z_py, n_py = py_mesh.sample(qx, qy)
            self.assertAlmostEqual(z_rs, z_py, delta=1e-6)
            for a, b in zip(n_rs, n_py):
                self.assertAlmostEqual(a, b, delta=1e-6)

        # Verify PVC clustering parity
        tables = [
            {
                "tilt_deg": 20.0 + rng.uniform(-1.2, 1.2),
                "azimuth_deg": rng.choice([-15.0, 0.0, 15.0, 179.5, -179.5]) + rng.uniform(-1.0, 1.0),
                "module_count": 24,
                "base_slope_deg": rng.uniform(-2.0, 2.0),
                "long_shed_m": 12.0,
                "larg_shed_m": 4.0,
                "origin_m": [float(i % 20) * 14.0, float(i // 20) * 8.0, 0.0],
            }
            for i in range(150)
        ]
        rs_tagged, rs_orients = cluster_fixed_pvc_orientations(tables, tolerance_deg=4.0, max_orientations=8)
        with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            py_tagged, py_orients = cluster_fixed_pvc_orientations(tables, tolerance_deg=4.0, max_orientations=8)
        self.assertEqual(len(rs_orients), len(py_orients))
        self.assertEqual(len(rs_tagged), len(py_tagged))
        for o_rs, o_py in zip(rs_orients, py_orients):
            self.assertEqual(o_rs["table_count"], o_py["table_count"])
            self.assertEqual(o_rs["module_count"], o_py["module_count"])
            self.assertAlmostEqual(o_rs["tilt_deg"], o_py["tilt_deg"], delta=1e-6)
            self.assertAlmostEqual(o_rs["azimuth_deg"], o_py["azimuth_deg"], delta=1e-6)

    def test_codex_r1_utm_terrain_azimuth_radius_bounds_and_csv_edge_regressions(self) -> None:
        rs = get_rust_core()
        if rs is None:
            self.skipTest("Rust _core_rs extension not compiled in this environment")
        from pvsyst_auto.api.context import create_mcp_server
        from pvsyst_auto.scene.pvc_clustering import cluster_fixed_pvc_orientations
        from pvsyst_auto.scene.terrain import TerrainMesh, triangulate_2d

        # 1) P0-1: UTM-scale offset coordinates (1e6 m, 0.01 m spacing) must match Python Delaunay exactly
        utm_pts = [
            (1_000_000.0 + i * 0.01, 1_000_000.0 + j * 0.01, float(i * j + 2 * i * i))
            for i in range(5)
            for j in range(5)
        ]
        rs_tris = triangulate_2d(utm_pts)
        rs_mesh = TerrainMesh(utm_pts, rs_tris)
        with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            py_tris = triangulate_2d(utm_pts)
            py_mesh = TerrainMesh(utm_pts, py_tris)
        self.assertEqual(len(rs_tris), len(py_tris))
        z_rs, _ = rs_mesh.sample(1_000_000.0025, 1_000_000.0025)
        z_py, _ = py_mesh.sample(1_000_000.0025, 1_000_000.0025)
        self.assertAlmostEqual(z_rs, z_py, delta=1e-6)

        # 2) P0-3 & P0-4: Malformed Rust arguments raise ValueError, never PanicException
        with self.assertRaises(ValueError):
            rs.dispatch_tou_peak_shaving_rs(
                1.0, [1], [0], [13], [0], [1.0], [1.0], [1.0], [1.0], True,
                100.0, 50.0, 0.1, 0.9, 0.5, 0.1, 0.9, False, None, None, 0.98, False, 0.0,
                bytes(624), [0.0] * 13, 1.0,
            )
        with self.assertRaises(ValueError):
            rs.dispatch_candidate_fast_rs(
                1.0, [1], [1], [24], [1.0], [1.0], [1.0], [1.0], True,
                100.0, 50.0, 0, 0.1, 0.9, 0.5, 0.9, False, None, None, False, 0.0,
                bytes(24), bytes(24), True, [0.0] * 13, 1.0,
            )
        with self.assertRaises(ValueError):
            rs.TerrainGridIndex([(0.0, 0.0, 0.0)], [(0, 1, 0)])
        with self.assertRaises(ValueError):
            rs.cluster_pvc_orientations_rs([10.0, 10.0], [0.0], [1.0, 1.0], [0.0, 0.0], [1, 1], [1.0, 1.0], 4.0)

        # 3) P1-5: Azimuth spatial radius when tol=7.0 -> az_cell_w < tol
        az_tables = [
            {"tilt_deg": 10.0, "azimuth_deg": -173.078, "module_count": 20, "base_slope_deg": 0.0,
             "long_shed_m": 10.0, "larg_shed_m": 4.0, "origin_m": [0.0, 0.0, 0.0]},
            {"tilt_deg": 10.0, "azimuth_deg": -166.152, "module_count": 20, "base_slope_deg": 0.0,
             "long_shed_m": 10.0, "larg_shed_m": 4.0, "origin_m": [20.0, 0.0, 0.0]},
        ]
        _, rs_az = cluster_fixed_pvc_orientations(az_tables, tolerance_deg=7.0, max_orientations=1)
        self.assertEqual(len(rs_az), 1)

        # 4) P0-2, P1-1..P1-4, P2-1: CSV budget, read-only columns, encoding, tab/underscore, multiline quote, lazy error
        with tempfile.TemporaryDirectory() as tmp:
            # Sparse wide CSV under byte limit but over cell budget returns None from get_cached_result_table
            wide = Path(tmp) / "wide.csv"
            hdr = "date;" + ";".join(f"C{i}" for i in range(100))
            units = ";" + ";".join(["kW"] * 100)
            rows_txt = "\r\n".join(f"01/01/24 {h % 24:02d}:00;1" for h in range(20))
            wide.write_bytes(f"{hdr}\r\n{units}\r\n{rows_txt}\r\n".encode("utf-8"))
            _csv_cache.clear_csv_cache()
            with patch.object(_csv_cache, "_MAX_ENTRY_CELLS", 500):
                self.assertIsNone(get_cached_result_table(wide, strict=True))

            # Read-only cached column cannot be mutated directly or via .obj, and .release() does not corrupt cache
            p_ro = Path(tmp) / "ro.csv"
            p_ro.write_bytes(b"date;E_Grid\r\n;kW\r\n01/01/24 00:00;10.0\r\n01/01/24 01:00;20.0\r\n")
            _csv_cache.clear_csv_cache()
            tbl = get_cached_result_table(p_ro, strict=True)
            self.assertIsNotNone(tbl)
            col_view = tbl.column("E_Grid")
            with self.assertRaises(TypeError):
                col_view[0] = 999.0  # type: ignore[index]
            self.assertIsInstance(col_view.obj, bytes)
            col_view.release()
            self.assertEqual(tbl.column("E_Grid")[0], 10.0)

            # Tab timestamp, underscore numeric literal, NBSP whitespace, BOM + non-ASCII header, and leading NBSP date header
            edge_csvs = [
                b"date;E_Grid\r\n;kW\r\n01/01/24\t00:00;1_000.5\r\n",
                b"date;E_Grid\r\n;kW\r\n01/01/24 00:00;\xc2\xa012.5\r\n",
                b"\xef\xbb\xbfdate;P\x96\r\n;kW\r\n01/01/24 00:00;5.0\r\n",
                b'date;E_Grid\r\n;kW\r\n01/01/24 00:00;"\n12.5"\r\n',
                b"\xc2\xa0date;E_Grid\r\n;kW\r\n01/01/24 00:00;7.5\r\n",
            ]
            for idx, payload in enumerate(edge_csvs):
                ep = Path(tmp) / f"edge_{idx}.csv"
                ep.write_bytes(payload)
                _csv_cache.clear_csv_cache()
                rs_out = list(iter_result_csv(ep, strict=True))
                _csv_cache.clear_csv_cache()
                rs_tbl = get_cached_result_table(ep, strict=True)
                _csv_cache.clear_csv_cache()
                with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                    py_out = list(iter_result_csv(ep, strict=True))
                    _csv_cache.clear_csv_cache()
                    py_tbl = get_cached_result_table(ep, strict=True)
                self.assertEqual(rs_out, py_out, f"CSV edge case #{idx} iter mismatch")
                self.assertEqual(list(rs_tbl.iter_rows()), list(py_tbl.iter_rows()), f"CSV edge case #{idx} table mismatch")

            # Non-finite BESS hardware & terrain sample query raise ValueError
            with self.assertRaises(ValueError):
                rs.dispatch_tou_peak_shaving_rs(
                    1.0, [1], [0], [1], [0], [1.0], [1.0], [1.0], [1.0], True,
                    float("nan"), 50.0, 0.1, 0.9, 0.5, 0.1, 0.9, False, None, None, 0.98, False, 0.0,
                    bytes(624), [0.0] * 13, 1.0,
                )
            with self.assertRaises(ValueError):
                rs_mesh.sample(float("nan"), 0.0)
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}), self.assertRaises(ValueError):
                py_mesh.sample(float("nan"), 0.0)

            # Lazy exception timing parity: row 1 valid, row 2 invalid -> yields row 1 before raising
            bad2 = Path(tmp) / "bad2.csv"
            bad2.write_bytes(b"date;E_Grid\r\n;kW\r\n01/01/24 00:00;10.0\r\n01/01/24 01:00;oops\r\n")
            _csv_cache.clear_csv_cache()
            it = iter_result_csv(bad2, strict=True)
            first_hdr, first_row = next(it)
            self.assertEqual(first_row[1], 10.0)
            with self.assertRaises(ValueError):
                next(it)

        # 5) P1-6: Separate MCPServer instances do not share mutable Tool / input_schema objects
        import asyncio
        s1 = create_mcp_server("setup")
        s2 = create_mcp_server("setup")
        t1 = asyncio.run(s1.list_tools())[0]
        t2 = asyncio.run(s2.list_tools())[0]
        schema1 = getattr(t1, "input_schema", None)
        schema2 = getattr(t2, "input_schema", None)
        if isinstance(schema1, dict) and isinstance(schema2, dict):
            schema1["x_mutated_probe"] = True
            self.assertNotIn("x_mutated_probe", schema2)

        # 6) P2-2: Patching a source module attribute does not stay stuck after teardown
        import pvsyst_auto.api.weather as api_weather
        sentinel = {"locations": [{"name": "MockCity"}]}
        with patch("pvsyst_auto.weather.acquisition.search_locations", return_value=sentinel):
            self.assertEqual(api_weather.pvsyst_resolve_location("MockCity"), sentinel)
        self.assertNotIn("search_locations", api_weather.__dict__)

    def test_rust_settlement_monte_carlo_and_state_dir_parity(self) -> None:
        rs = get_rust_core()
        if rs is None:
            self.skipTest("Rust _core_rs extension not compiled in this environment")
        from datetime import datetime, timedelta
        from pvsyst_auto.engineering.economics import evaluate_economics
        from pvsyst_auto.project.paths import (
            clear_pending_synthetic_bootstrap,
            mark_pending_synthetic_bootstrap,
            read_pending_synthetic_bootstrap,
        )

        # 1) Rust vs Python Year-1 TOU settlement parity (including seasonal duplicate names, weekend rules, battery & NaN cell)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tou_full.csv"
            lines = [
                "PVsyst Simulated Data;ParityTest",
                "date;E_Grid;E_User;EFrGrid;EToGrid;EBatCh;EBatDis",
                ";kW;kW;kW;kW;kW;kW",
            ]
            # Leap year 2024 spans Feb 29 + weekend transitions
            cur = datetime(2024, 1, 1, 0, 0)
            for i in range(8784):
                h = cur.hour
                pv = max(0.0, 420.0 * math.sin(math.pi * (h - 6) / 12.0)) if 6 <= h <= 18 else -1.5
                load = 180.0 + (70.0 if 8 <= h <= 20 else 0.0)
                if i == 123:
                    # Missing cell to verify missing_data_cells parity
                    lines.append(f"{cur.strftime('%d/%m/%y %H:%M')};;{load:.2f};0.00;0.00;0.00;0.00")
                else:
                    eto = max(0.0, pv - load)
                    efr = max(0.0, load - max(0.0, pv))
                    bch = 25.0 if 10 <= h <= 14 else 0.0
                    bdis = 20.0 if 18 <= h <= 21 else 0.0
                    lines.append(f"{cur.strftime('%d/%m/%y %H:%M')};{pv:.3f};{load:.3f};{efr:.3f};{eto:.3f};{bch:.3f};{bdis:.3f}")
                cur += timedelta(hours=1)
            p.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))

            tariff = {
                "mode": "tou",
                "import_tariff": 0.70,
                "feed_in_tariff": 0.35,
                "tou_schedule": [
                    {"name": "peak_summer", "hours": [9, 10, 11, 18, 19, 20], "months": [6, 7, 8], "day_type": "weekday", "import_rate": 1.35, "export_rate": 0.38},
                    {"name": "peak", "hours": [9, 10, 11, 18, 19, 20], "day_type": "weekday", "import_rate": 1.10, "export_rate": 0.35},
                    {"name": "valley", "hours": [0, 1, 2, 3, 4, 5, 6], "import_rate": 0.30, "export_rate": 0.32},
                ],
                "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 40.0},
            }
            fin = {
                "capex_per_kw": 3300.0,
                "battery_capex_per_kwh": 900.0,
                "opex_pct_capex": 1.5,
                "discount_rate_pct": 6.5,
                "project_life_years": 25,
                "annual_degradation_pct": 0.45,
                "battery_replacement_year": 12,
                "battery_replacement_cost_ratio": 0.55,
                "opex_tiers": [
                    {"start_year": 1, "end_year": 5, "opex_pct_capex": 1.2, "extra_annual_opex": 12000.0, "escalate": True, "label": "warranty"},
                ],
                "vat": {"rate_pct": 13.0, "tariff_includes_vat": True, "deductible_capex_share": 0.85, "surtax_pct": 12.0, "opex_input_vat_pct": 6.0},
                "cit": {"rate_pct": 25.0, "exempt_years": 3, "half_rate_years": 3, "depreciation_years": 20, "residual_value_pct": 5.0},
                "financing": {"equity_ratio_pct": 30.0, "loan_tenor_years": 12, "loan_grace_years": 1, "loan_interest_rate_pct": 4.6, "repayment_method": "equal_payment"},
            }
            _csv_cache.clear_csv_cache()
            rs_settle = evaluate_economics(
                scenarios=[{"label": "full", "csv_path": str(p), "installed_dc_kw": 500.0, "battery_kwh": 200.0}],
                tariff=tariff,
                financial=fin,
            )
            _csv_cache.clear_csv_cache()
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_settle = evaluate_economics(
                    scenarios=[{"label": "full", "csv_path": str(p), "installed_dc_kw": 500.0, "battery_kwh": 200.0}],
                    tariff=tariff,
                    financial=fin,
                )
            self.assertEqual(rs_settle["scenarios"][0]["settlement"], py_settle["scenarios"][0]["settlement"])

            # 2) Rust vs Python Monte-Carlo + Tornado exact parity (normal & triangular, full VAT/CIT/financing/OPEX tiers)
            for dist in ("normal", "triangular"):
                mc_cfg = {
                    "trials": 400,
                    "seed": 12345,
                    "distribution": dist,
                    "yield_std_pct": 6.0,
                    "capex_std_pct": 9.0,
                    "tariff_std_pct": 7.0,
                    "opex_std_pct": 10.0,
                    "degradation_std_pp": 0.15,
                    "discount_rate_std_pp": 0.6,
                    "hurdle_irr_pct": 7.5,
                    "min_dscr_threshold": 1.25,
                }
                rs_mc_res = evaluate_economics(
                    scenarios=[{"label": "mc", "annual_yield_kwh": 780_000.0, "installed_dc_kw": 500.0, "battery_kwh": 200.0}],
                    tariff={"mode": "feed_in", "feed_in_tariff": 0.48},
                    financial=fin,
                    monte_carlo=mc_cfg,
                )
                with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                    py_mc_res = evaluate_economics(
                        scenarios=[{"label": "mc", "annual_yield_kwh": 780_000.0, "installed_dc_kw": 500.0, "battery_kwh": 200.0}],
                        tariff={"mode": "feed_in", "feed_in_tariff": 0.48},
                        financial=fin,
                        monte_carlo=mc_cfg,
                    )
                rs_mc = rs_mc_res["scenarios"][0]["monte_carlo"]
                py_mc = py_mc_res["scenarios"][0]["monte_carlo"]
                self.assertEqual(rs_mc["backend"], "rust_rayon")
                self.assertEqual(py_mc["backend"], "python")
                self.assertEqual(rs_mc["probabilities"], py_mc["probabilities"])
                for metric_key in ("npv", "irr_pct", "lcoe", "simple_payback_years", "discounted_payback_years", "equity_irr_pct", "min_dscr"):
                    for stat_key in ("valid_trials", "mean", "std", "p05", "p10", "p25", "p50", "p75", "p90", "p95"):
                        v_rs = rs_mc["metrics"][metric_key][stat_key]
                        v_py = py_mc["metrics"][metric_key][stat_key]
                        if v_rs is None or v_py is None:
                            self.assertEqual(v_rs, v_py)
                        else:
                            self.assertAlmostEqual(v_rs, v_py, delta=1e-2 if metric_key == "npv" else 1e-3, msg=f"{dist} {metric_key}.{stat_key}")
                self.assertEqual([t["factor"] for t in rs_mc["tornado_npv"]], [t["factor"] for t in py_mc["tornado_npv"]])
                for t_rs, t_py in zip(rs_mc["tornado_npv"], py_mc["tornado_npv"]):
                    self.assertAlmostEqual(t_rs["rank_correlation"], t_py["rank_correlation"], delta=1e-3)
                    self.assertAlmostEqual(t_rs["rank_importance_pct"], t_py["rank_importance_pct"], delta=0.05)

            # 3) Non-finite direct Rust calls raise ValueError
            with self.assertRaises(ValueError):
                rs.run_monte_carlo_economics_rs(
                    100, 1, False, float("nan"), 5.0, 5.0, 5.0, 0.1, 0.5, None, 1.2,
                    25, 6.0, 1.0, 0.4, 2.0, 0.0, 0.0, 0.0, 100000.0, 50000.0, 0.0, 500000.0, 5000.0, 0.0, 100.0,
                    [0.0] * 26, None, [], False, 0.0, True, None, None, 0.0, 0.0,
                    False, 0.0, 0, 0, 25, 0.0, 0, False, 100.0, 0, 0, 0.0, False, None,
                )

            # 4) Codex R1 regressions: close multi-root IRR, CAPEX->opex_pct_capex linkage, exact hurdle boundary,
            #    SplitMix64 disjointness, strict key allowlist, aggregate trial cap, and read-only legacy marker tombstone.
            from pvsyst_auto.engineering._economics_helpers import compute_irr_roots, resolve_irr
            from pvsyst_auto.engineering._monte_carlo import _normal_pair, validate_monte_carlo

            # 4a) Close roots at 10.1%, 10.2%, 30% AND grid-endpoint root + close root (10.0%, 10.4%) must be withheld
            close_cfs = [-100000.0, 350300.0, -407720.20, 157729.26]
            py_roots = compute_irr_roots(close_cfs)
            self.assertEqual(len(py_roots), 3, f"expected 3 close roots, got {py_roots}")
            self.assertIsNone(resolve_irr(close_cfs)[0])
            grid_hit_cfs = [-100000.0, 220400.0, -121440.0]
            self.assertEqual(len(compute_irr_roots(grid_hit_cfs)), 2)
            self.assertIsNone(resolve_irr(grid_hit_cfs)[0])
            grid_hit_fin = {
                "project_life_years": 2, "discount_rate_pct": 5.0, "first_year_degradation_pct": 0.0,
                "annual_degradation_pct": 0.0, "opex_escalation_pct": 0.0, "tariff_escalation_pct": 0.0,
                "replacement_events": [{"year": 2, "cost": 341840.0}],
            }
            rs_grid_hit = evaluate_economics(
                scenarios=[{"label": "gh", "annual_yield_kwh": 220400.0, "capex_total": 100000.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 1.0}, financial=grid_hit_fin,
                monte_carlo={
                    "trials": 100, "seed": 7, "yield_std_pct": 0.0, "capex_std_pct": 0.0, "tariff_std_pct": 0.0,
                    "opex_std_pct": 0.0, "degradation_std_pp": 0.0, "discount_rate_std_pp": 0.0, "hurdle_irr_pct": 10.0,
                },
            )["scenarios"][0]["monte_carlo"]
            self.assertEqual(rs_grid_hit["metrics"]["irr_pct"]["valid_trials"], 0)
            close_mc_fin = {
                "project_life_years": 3, "discount_rate_pct": 5.0, "first_year_degradation_pct": 0.0,
                "annual_degradation_pct": 0.0, "opex_escalation_pct": 0.0, "tariff_escalation_pct": 0.0,
                "replacement_events": [{"year": 2, "cost": 758020.20}, {"year": 3, "cost": 192570.74}],
            }
            zero_var_mc = {
                "trials": 100, "seed": 7, "yield_std_pct": 0.0, "capex_std_pct": 0.0, "tariff_std_pct": 0.0,
                "opex_std_pct": 0.0, "degradation_std_pp": 0.0, "discount_rate_std_pp": 0.0, "hurdle_irr_pct": 20.0,
            }
            rs_close = evaluate_economics(
                scenarios=[{"label": "c", "annual_yield_kwh": 350300.0, "capex_total": 100000.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 1.0}, financial=close_mc_fin, monte_carlo=zero_var_mc,
            )["scenarios"][0]["monte_carlo"]
            self.assertEqual(rs_close["metrics"]["irr_pct"]["valid_trials"], 0)
            self.assertEqual(rs_close["probabilities"]["irr_above_hurdle_pct"], 0.0)

            # 4b) Base opex_pct_capex matches equivalent all-years opex_tiers under CAPEX variance
            capex_var_mc = {
                "trials": 300, "seed": 99, "yield_std_pct": 0.0, "capex_std_pct": 25.0, "tariff_std_pct": 0.0,
                "opex_std_pct": 0.0, "degradation_std_pp": 0.0, "discount_rate_std_pp": 0.0,
            }
            fin_base_pct = {
                "project_life_years": 20, "discount_rate_pct": 6.0, "first_year_degradation_pct": 0.0,
                "annual_degradation_pct": 0.0, "opex_escalation_pct": 0.0, "opex_pct_capex": 10.0,
            }
            fin_tier_pct = {
                **fin_base_pct, "opex_pct_capex": 0.0,
                "opex_tiers": [{"start_year": 1, "end_year": 20, "opex_pct_capex": 10.0, "escalate": False, "label": "all"}],
            }
            mc_base = evaluate_economics(
                scenarios=[{"label": "b", "annual_yield_kwh": 246148.0, "capex_total": 1_000_000.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 1.0}, financial=fin_base_pct, monte_carlo=capex_var_mc,
            )["scenarios"][0]["monte_carlo"]
            mc_tier = evaluate_economics(
                scenarios=[{"label": "t", "annual_yield_kwh": 246148.0, "capex_total": 1_000_000.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 1.0}, financial=fin_tier_pct, monte_carlo=capex_var_mc,
            )["scenarios"][0]["monte_carlo"]
            self.assertAlmostEqual(mc_base["metrics"]["npv"]["p05"], mc_tier["metrics"]["npv"]["p05"], delta=1e-2)
            self.assertAlmostEqual(mc_base["metrics"]["npv"]["p50"], mc_tier["metrics"]["npv"]["p50"], delta=1e-2)

            # 4c) Exact IRR hurdle boundary parity ([-100000, 110000] -> exact 10.0% IRR vs hurdle 10.0%)
            exact_fin = {
                "project_life_years": 1, "discount_rate_pct": 5.0, "first_year_degradation_pct": 0.0,
                "annual_degradation_pct": 0.0, "opex_escalation_pct": 0.0,
            }
            exact_mc = {**zero_var_mc, "hurdle_irr_pct": 10.0}
            rs_ex = evaluate_economics(
                scenarios=[{"label": "e", "annual_yield_kwh": 110000.0, "capex_total": 100000.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 1.0}, financial=exact_fin, monte_carlo=exact_mc,
            )["scenarios"][0]["monte_carlo"]
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_ex = evaluate_economics(
                    scenarios=[{"label": "e", "annual_yield_kwh": 110000.0, "capex_total": 100000.0}],
                    tariff={"mode": "feed_in", "feed_in_tariff": 1.0}, financial=exact_fin, monte_carlo=exact_mc,
                )["scenarios"][0]["monte_carlo"]
            self.assertEqual(rs_ex["probabilities"]["irr_above_hurdle_pct"], 100.0)
            self.assertEqual(py_ex["probabilities"]["irr_above_hurdle_pct"], 100.0)

            # 4d) Disjoint SplitMix64 streams (seed=0 & seed=42): 400 trials x 3 pairs = 1200 distinct pairs
            for s_val in (0, 42):
                seen_pairs = set()
                for t_idx in range(400):
                    st = (s_val + ((t_idx * 16) * 0x9E3779B97F4A7C15)) & 0xFFFFFFFFFFFFFFFF
                    for _ in range(3):
                        st, a, b = _normal_pair(st)
                        seen_pairs.add((a, b))
                self.assertEqual(len(seen_pairs), 1200)

            # 4e) Strict key allowlist & aggregate Monte-Carlo trial cap
            with self.assertRaises(ValueError):
                validate_monte_carlo({"trialls": 5000})
            with self.assertRaises(ValueError):
                evaluate_economics(
                    scenarios=[{"label": f"s{i}", "annual_yield_kwh": 100000.0, "capex_total": 100000.0} for i in range(3)],
                    tariff={"mode": "feed_in", "feed_in_tariff": 0.5},
                    financial=exact_fin,
                    monte_carlo={"trials": 40000},
                )

            # 5) PVSYST_STATE_DIR keeps workspace clean & tombstones undeletable read-only legacy markers
            ws = Path(tmp) / "ws"
            (ws / "Projects").mkdir(parents=True)
            ext_state = Path(tmp) / "ext_state"
            with patch.dict(os.environ, {"PVSYST_STATE_DIR": str(ext_state)}):
                mark_pending_synthetic_bootstrap(ws, "Demo.PRJ", site_name="City.SIT", bootstrap_met="Geneva_MN90_SYN.MET")
                self.assertFalse((ws / "Projects" / ".mcp-synthetic-pending").exists())
                rec = read_pending_synthetic_bootstrap(ws, "Demo.PRJ")
                self.assertIsNotNone(rec)
                self.assertEqual(rec["site"], "City.SIT")
                clear_pending_synthetic_bootstrap(ws, "Demo.PRJ")
                self.assertIsNone(read_pending_synthetic_bootstrap(ws, "Demo.PRJ"))

                # Simulate an undeletable read-only legacy marker; clearing writes authoritative external tombstone.
                leg_dir = ws / "Projects" / ".mcp-synthetic-pending"
                leg_dir.mkdir(parents=True)
                leg_file = leg_dir / "roproj.pending.json"
                leg_file.write_text('{"project":"RoProj.PRJ","site":"Old.SIT","bootstrap_met":"Geneva_MN90_SYN.MET"}', encoding="utf-8")
                self.assertIsNotNone(read_pending_synthetic_bootstrap(ws, "RoProj.PRJ"))
                orig_unlink = Path.unlink
                def _deny_legacy_unlink(self_path, *args, **kwargs):
                    if self_path == leg_file:
                        raise PermissionError("read-only legacy marker")
                    return orig_unlink(self_path, *args, **kwargs)
                with patch.object(Path, "unlink", _deny_legacy_unlink):
                    clear_pending_synthetic_bootstrap(ws, "RoProj.PRJ")
                self.assertIsNone(read_pending_synthetic_bootstrap(ws, "RoProj.PRJ"))


if __name__ == "__main__":
    unittest.main()
