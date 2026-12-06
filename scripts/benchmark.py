#!/usr/bin/env python3
"""Reproducible performance & memory benchmark suite for pvsyst-cli-mcp.

Covers:
1. Cold-start import time, MCP tool listing, and process RSS (fresh subprocess).
2. SFI CSV parsing & cache memory footprint (8,760h hourly & 105,120-row 5-min).
3. Stage-1 BESS dispatch sweep (8,760h & 35,040-row 15-min) + economics settlement.
4. 3D terrain Delaunay TIN + sampling and .pvc fixed-table orientation clustering.

Usage:
    python scripts/benchmark.py --json baseline.json
    python scripts/benchmark.py --compare baseline.json
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _generate_sfi_csv(path: Path, *, step_minutes: int = 60, n_extra_cols: int = 18) -> int:
    """Generate a realistic full-year (365-day) PVsyst SFI CSV with power/load/BESS/extra columns."""
    start = datetime(2024, 1, 1, 0, 0)
    rows_per_day = (24 * 60) // step_minutes
    total_rows = 365 * rows_per_day
    extra_names = [f"Var_{i:02d}" for i in range(n_extra_cols)]
    headers = ["date", "GlobInc", "EArray", "E_Grid", "IL_Pmax", "PR", "E_User", "EFrGrid", *extra_names]
    units = ["", "W/m2", "kW", "kW", "kW", "ratio", "kW", "kW", *(["kW"] * n_extra_cols)]

    lines = [
        "PVsyst Simulated Data;Synthetic Benchmark\r\n",
        ";".join(headers) + "\r\n",
        ";".join(units) + "\r\n",
    ]
    step = timedelta(minutes=step_minutes)
    ts = start
    extra_zero = ";0.0" * n_extra_cols
    extra_day = ";" + ";".join(f"{(i + 1) * 0.75:.2f}" for i in range(n_extra_cols))
    for i in range(total_rows):
        h = ts.hour + ts.minute / 60.0
        day_of_year = i // rows_per_day
        season = 0.75 + 0.25 * math.sin(2.0 * math.pi * (day_of_year - 80) / 365.0)
        if 6.0 <= h <= 18.0:
            solar = math.sin(math.pi * (h - 6.0) / 12.0) * season
            glob = 950.0 * solar
            earray = 420.0 * solar
            egrid = 400.0 * solar
            il_pmax = 4.0 * solar
            pr = 0.8421
            extra = extra_day
        else:
            glob = 0.0
            earray = 0.0
            egrid = 0.0
            il_pmax = 0.0
            pr = 0.0
            extra = extra_zero
        load = 120.0 + (230.0 if 8.0 <= h < 20.0 else 40.0) + 25.0 * math.sin(2.0 * math.pi * h / 24.0)
        e_from_grid = max(0.0, load - egrid)
        e_to_grid = max(0.0, egrid - load)
        lines.append(
            f"{ts.day:02d}/{ts.month:02d}/{ts.year % 100:02d} {ts.hour:02d}:{ts.minute:02d};"
            f"{glob:.2f};{earray:.2f};{e_to_grid:.2f};{il_pmax:.2f};{pr:.4f};{load:.2f};{e_from_grid:.2f}{extra}\r\n"
        )
        ts += step
    path.write_bytes("".join(lines).encode("utf-8"))
    return total_rows


def _bench_cold_start(runs: int = 3) -> dict[str, Any]:
    """Measure fresh-process import time, MCP list_tools latency, and process RSS."""
    probe = r"""
import asyncio, ctypes, json, os, sys, time
t0 = time.perf_counter()
import pvsyst_auto.api.context as ctx
t1 = time.perf_counter()
server = ctx.load_active_tools()
t2 = time.perf_counter()
tools = asyncio.run(server.list_tools())
t3 = time.perf_counter()
rss_mb = 0.0
if sys.platform == "win32":
    class PMC(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    ctypes.windll.kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    ctypes.windll.psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    h = ctypes.windll.kernel32.GetCurrentProcess()
    if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
        rss_mb = pmc.WorkingSetSize / (1024 * 1024)
else:
    import resource
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
print(json.dumps({
    "import_context_ms": round((t1 - t0) * 1000, 2),
    "load_active_tools_ms": round((t2 - t1) * 1000, 2),
    "list_tools_ms": round((t3 - t2) * 1000, 2),
    "total_cold_start_ms": round((t3 - t0) * 1000, 2),
    "tool_count": len(tools),
    "rss_mb": round(rss_mb, 2),
}))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    samples = []
    for _ in range(runs):
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        samples.append(json.loads(proc.stdout.strip().splitlines()[-1]))
    # Pick median by total_cold_start_ms
    samples.sort(key=lambda s: s["total_cold_start_ms"])
    return samples[len(samples) // 2]


def _process_rss_mb() -> float:
    """Return current process RSS (WorkingSetSize on Windows, ru_maxrss on Unix) in MB."""
    if sys.platform == "win32":
        import ctypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        ctypes.windll.kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        ctypes.windll.psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        h = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024 * 1024)
        return 0.0
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _bench_csv(csv_path: Path, label: str) -> dict[str, Any]:
    from pvsyst_auto.native import _csv_cache
    from pvsyst_auto.native.cli import iter_result_csv

    _csv_cache.clear_csv_cache()
    gc.collect()
    rss0 = _process_rss_mb()
    tracemalloc.start()
    cur0, _ = tracemalloc.get_traced_memory()
    tracemalloc.reset_peak()

    t0 = time.perf_counter()
    n_rows = 0
    for _, _row in iter_result_csv(csv_path, strict=True):
        n_rows += 1
    t1 = time.perf_counter()
    cur1, peak1 = tracemalloc.get_traced_memory()
    rss1 = _process_rss_mb()
    cached_entries = len(_csv_cache._CACHE)

    tracemalloc.reset_peak()
    t2 = time.perf_counter()
    n_rows_warm = 0
    for _, _row in iter_result_csv(csv_path, strict=True):
        n_rows_warm += 1
    t3 = time.perf_counter()
    _, peak2 = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert n_rows == n_rows_warm
    return {
        "label": label,
        "rows": n_rows,
        "file_mb": round(csv_path.stat().st_size / (1024 * 1024), 2),
        "cold_parse_ms": round((t1 - t0) * 1000, 2),
        "warm_parse_ms": round((t3 - t2) * 1000, 2),
        "cache_hit": cached_entries > 0,
        "cache_retained_mb": round(max(0, cur1 - cur0) / (1024 * 1024), 2),
        "rss_delta_mb": round(max(0.0, rss1 - rss0), 2),
        "cold_peak_mb": round(peak1 / (1024 * 1024), 2),
        "warm_peak_mb": round(peak2 / (1024 * 1024), 2),
    }


def _ci_tariff() -> dict[str, Any]:
    return {
        "mode": "tou",
        "import_tariff": 0.72,
        "feed_in_tariff": 0.35,
        "tou_schedule": [
            {"name": "valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7], "import_rate": 0.32, "export_rate": 0.35},
            {"name": "peak_am", "hours": [9, 10, 11], "import_rate": 1.15, "export_rate": 0.35},
            {"name": "flat_mid", "hours": [12, 13, 14, 15], "import_rate": 0.48, "export_rate": 0.35},
            {"name": "peak_pm", "hours": [18, 19, 20, 21], "import_rate": 1.25, "export_rate": 0.35},
        ],
        "demand_charge": {
            "billing_mode": "demand",
            "demand_rate_per_kw_month": 42.0,
        },
    }


def _ci_financial() -> dict[str, Any]:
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


def _bench_economics_and_bess(hourly_csv: Path, qtr_csv: Path) -> dict[str, Any]:
    from pvsyst_auto.engineering.economics import evaluate_economics
    from pvsyst_auto.native import _csv_cache
    from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing

    tariff = _ci_tariff()
    financial = _ci_financial()

    _csv_cache.clear_csv_cache()
    t0 = time.perf_counter()
    res_econ_cold = evaluate_economics(
        scenarios=[{"label": "base", "csv_path": str(hourly_csv), "installed_dc_kw": 500.0}],
        tariff=tariff,
        financial=financial,
    )
    t1 = time.perf_counter()
    res_econ_warm = evaluate_economics(
        scenarios=[{"label": "base", "csv_path": str(hourly_csv), "installed_dc_kw": 500.0}],
        tariff=tariff,
        financial=financial,
    )
    t2 = time.perf_counter()
    assert res_econ_cold["scenarios"][0]["financials"]["npv"] == res_econ_warm["scenarios"][0]["financials"]["npv"]

    _csv_cache.clear_csv_cache()
    evaluate_economics(
        scenarios=[{"label": "qtr_warm", "csv_path": str(qtr_csv), "installed_dc_kw": 500.0}],
        tariff=tariff,
        financial=financial,
    )
    t_q0 = time.perf_counter()
    evaluate_economics(
        scenarios=[{"label": "qtr_warm", "csv_path": str(qtr_csv), "installed_dc_kw": 500.0}],
        tariff=tariff,
        financial=financial,
    )
    t_q1 = time.perf_counter()

    bankable_fin = {
        **financial,
        "vat": {"rate_pct": 13.0, "tariff_includes_vat": True, "deductible_capex_share": 0.85, "surtax_pct": 12.0},
        "cit": {"rate_pct": 25.0, "exempt_years": 3, "half_rate_years": 3, "depreciation_years": 20},
        "financing": {"equity_ratio_pct": 30.0, "loan_tenor_years": 12, "loan_interest_rate_pct": 4.5, "repayment_method": "equal_payment"},
    }
    t_mc0 = time.perf_counter()
    res_mc = evaluate_economics(
        scenarios=[{"label": "mc_5000", "annual_yield_kwh": 750_000.0, "installed_dc_kw": 500.0}],
        tariff={"mode": "feed_in", "feed_in_tariff": 0.45},
        financial=bankable_fin,
        monte_carlo={"trials": 5000, "seed": 42, "hurdle_irr_pct": 8.0},
    )
    t_mc1 = time.perf_counter()
    mc_block = res_mc["scenarios"][0]["monte_carlo"]

    bess_grid = [0.0, 200.0, 400.0, 600.0, 800.0, 1000.0]
    pcs_grid = [100.0, 200.0, 400.0]
    strats = ["tou_arbitrage", "tou_peak_shaving"]

    t3 = time.perf_counter()
    res_8760 = optimize_bess_sizing(
        baseline_csv=hourly_csv,
        installed_dc_kw=500.0,
        bess_kwh_values=bess_grid,
        pcs_kw_values=pcs_grid,
        tariff=tariff,
        financial=financial,
        strategies=strats,
        bess_params={"allow_grid_charging": True, "max_daily_cycles": 2.0},
    )
    t4 = time.perf_counter()

    t5 = time.perf_counter()
    res_35040 = optimize_bess_sizing(
        baseline_csv=qtr_csv,
        installed_dc_kw=500.0,
        bess_kwh_values=bess_grid,
        pcs_kw_values=pcs_grid,
        tariff=tariff,
        financial=financial,
        strategies=strats,
        bess_params={"allow_grid_charging": True, "max_daily_cycles": 2.0},
    )
    t6 = time.perf_counter()

    return {
        "economics_8760_cold_ms": round((t1 - t0) * 1000, 2),
        "economics_8760_warm_ms": round((t2 - t1) * 1000, 2),
        "economics_35040_warm_ms": round((t_q1 - t_q0) * 1000, 2),
        "monte_carlo_5000_ms": round((t_mc1 - t_mc0) * 1000, 2),
        "monte_carlo_backend": mc_block["backend"],
        "monte_carlo_npv_p50": mc_block["metrics"]["npv"]["p50"],
        "bess_sweep_8760_ms": round((t4 - t3) * 1000, 2),
        "bess_sweep_8760_candidates": res_8760["evaluated_count"],
        "bess_sweep_8760_best_npv": res_8760["best"]["npv"],
        "bess_sweep_35040_ms": round((t6 - t5) * 1000, 2),
        "bess_sweep_35040_candidates": res_35040["evaluated_count"],
        "bess_sweep_35040_best_npv": res_35040["best"]["npv"],
    }


def _bench_3d_scene() -> dict[str, Any]:
    from pvsyst_auto.scene.pvc_clustering import cluster_fixed_pvc_orientations
    from pvsyst_auto.scene.terrain import TerrainMesh, triangulate_2d

    rng = random.Random(42)
    pts = [
        (rng.uniform(0.0, 500.0), rng.uniform(0.0, 500.0), 10.0 * math.sin(i * 0.05) + rng.uniform(-1.0, 1.0))
        for i in range(500)
    ]
    t0 = time.perf_counter()
    tris = triangulate_2d(pts)
    t1 = time.perf_counter()
    mesh = TerrainMesh(pts, tris)
    t2 = time.perf_counter()
    q_pts = [(rng.uniform(25.0, 475.0), rng.uniform(25.0, 475.0)) for _ in range(1000)]
    z_sum = 0.0
    for qx, qy in q_pts:
        z, _ = mesh.sample(qx, qy)
        z_sum += z
    t3 = time.perf_counter()

    tables = [
        {
            "tilt_deg": 18.0 + rng.uniform(-1.5, 1.5),
            "azimuth_deg": rng.choice([-15.0, 0.0, 15.0, 30.0]) + rng.uniform(-1.5, 1.5),
            "module_count": 28,
            "base_slope_deg": rng.uniform(-1.0, 1.0),
            "long_shed_m": 16.0,
            "larg_shed_m": 4.5,
            "origin_m": [float(i % 60) * 18.0, float(i // 60) * 9.0, 0.0],
        }
        for i in range(3000)
    ]
    t4 = time.perf_counter()
    _tagged, orients = cluster_fixed_pvc_orientations(tables, tolerance_deg=4.0, max_orientations=8)
    t5 = time.perf_counter()

    # Utility-scale 3D polygon tracker layout + 3-segment articulated DEM draping + 3D cable routing (v0.23.0)
    from pvsyst_auto.engineering.electrical_bom import compute_electrical_bom_and_routing
    from pvsyst_auto.scene.tracker_layout import drape_tracker_tables_on_terrain, plan_tracker_polygon_layout
    site_u = [[0.0, 0.0], [1000.0, 0.0], [1000.0, 500.0], [650.0, 500.0], [650.0, 800.0], [0.0, 800.0]]
    excl_u = [[[120.0 + 90.0 * k, 120.0 + 45.0 * (k % 3)], [155.0 + 90.0 * k, 120.0 + 45.0 * (k % 3)],
               [155.0 + 90.0 * k, 155.0 + 45.0 * (k % 3)], [120.0 + 90.0 * k, 155.0 + 45.0 * (k % 3)]] for k in range(8)]
    t6 = time.perf_counter()
    lay_u = plan_tracker_polygon_layout(
        site_u, axis_azimuth_deg=5.0, pitch_ew_m=6.5, module_width_m=1.134, module_length_m=2.278,
        module_rows=1, setback_m=3.0, max_table_columns=56, n_mod_serie=28, exclusion_zones=excl_u,
    )
    t7 = time.perf_counter()
    draped_u = drape_tracker_tables_on_terrain(
        lay_u["tables"], mesh, ground_clearance_m=1.5, follow_slope=True,
        max_axis_tilt_deg=15.0, articulated_segments=3, max_joint_angle_deg=2.5,
    )
    t8 = time.perf_counter()
    bom_u = compute_electrical_bom_and_routing(
        electrical={"n_inverters": 40, "n_strings_total": lay_u["total_strings"], "modules_per_string": 28, "vmp_stc": 44.12, "imp_stc": 13.6, "inverter_ac_kw": 250.0},
        tables=lay_u["tables"], terrain=mesh, options={"use_combiners": True, "strings_per_combiner": 16},
    )
    t9 = time.perf_counter()

    return {
        "terrain_triangulate_500_ms": round((t1 - t0) * 1000, 2),
        "terrain_triangles": len(tris),
        "terrain_mesh_init_ms": round((t2 - t1) * 1000, 2),
        "terrain_sample_1000_ms": round((t3 - t2) * 1000, 2),
        "terrain_z_checksum": round(z_sum, 3),
        "pvc_cluster_3000_ms": round((t5 - t4) * 1000, 2),
        "pvc_orientations": len(orients),
        "utility_tracker_layout_ms": round((t7 - t6) * 1000, 2),
        "utility_tracker_count": lay_u["tracker_count"],
        "utility_drape_3seg_ms": round((t8 - t7) * 1000, 2),
        "utility_drape_segments": len(draped_u),
        "utility_3d_routing_ms": round((t9 - t8) * 1000, 2),
        "utility_dc_routes": len(bom_u["routes"]["dc_routes"]),
    }


def _bench_parser_and_lm(tmp_dir: Path) -> dict[str, Any]:
    from pvsyst_auto.components._physics_calib import fit_single_diode_iec61853_lm, simulate_single_diode_pmp
    from pvsyst_auto.components.single_diode import _VT_25C, synthesize_pan_from_datasheet
    from pvsyst_auto.components.store import ComponentStore
    from pvsyst_auto.pvobject import objects
    from pvsyst_auto.scene.dxf_import import parse_ascii_dxf

    # 1. 10,000-object .VC0 parse
    vc_lines = ["PVObject_=pvVCalcul", "  Version=8.1.7", "  PVObject_Ombrage=pvShading"]
    for i in range(10_000):
        vc_lines.extend([f"    PVObject_O{i}=pvShdObj", f"      PosX={i * 2.5:.2f}", f"      PosY={(i % 50) * 6.0:.2f}", "      Tilt=25.0", "    End of PVObject pvShdObj"])
    vc_lines.extend(["  End of PVObject pvShading", "End of PVObject pvVCalcul"])
    vc_text = "\r\n".join(vc_lines) + "\r\n"
    t0 = time.perf_counter()
    blks = objects(vc_text)
    t1 = time.perf_counter()

    # 2. 10,000-entity ASCII DXF parse
    dxf_ws = tmp_dir / "dxf_bench_ws"
    (dxf_ws / "UserData").mkdir(parents=True, exist_ok=True)
    dxf_parts = [
        "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "6", "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES",
        "0", "LWPOLYLINE", "8", "SITE_BOUNDARY", "70", "1", "38", "0",
        "10", "0", "20", "0", "10", "1000", "20", "0", "10", "1000", "20", "1000", "10", "0", "20", "1000",
    ]
    for i in range(10_000):
        dxf_parts.extend(["0", "POINT", "8", "TERRAIN", "10", f"{(i % 100) * 10.0:.2f}", "20", f"{(i // 100) * 10.0:.2f}", "30", f"{10.0 + 0.01 * i:.3f}"])
    dxf_parts.extend(["0", "ENDSEC", "0", "EOF"])
    (dxf_ws / "UserData" / "large_10k.dxf").write_text("\n".join(dxf_parts) + "\n", encoding="utf-8")
    t2 = time.perf_counter()
    dxf_res = parse_ascii_dxf(dxf_ws, "large_10k.dxf")
    t3 = time.perf_counter()

    # 3. 500-component ComposPV parallel cold scan
    comp_ws = tmp_dir / "comp_bench_ws"
    pan_dir = comp_ws / "ComposPV" / "PVmodules"
    pan_dir.mkdir(parents=True, exist_ok=True)
    pan_txt, _ = synthesize_pan_from_datasheet(
        manufacturer="BenchSolar", model="Bench-580W", pnom_w=580.0, isc_a=14.2, voc_v=51.5,
        imp_a=13.5, vmp_v=43.0, width_m=1.134, height_m=2.278, n_cells_s=72, bifaciality_factor=0.80,
    )
    for i in range(500):
        (pan_dir / f"bench_pan_{i:04d}.PAN").write_text(pan_txt, encoding="utf-8")
    store = ComponentStore(comp_ws)
    t4 = time.perf_counter()
    listed = store.list("PAN", limit=200)
    t5 = time.perf_counter()

    # 4. IEC 61853 19-point Levenberg-Marquardt single-diode fit
    voc, isc, n_cs = 51.8, 14.25, 72
    t_rs, t_rsh, t_g, t_mg = 0.215, 620.0, 1.015, -0.00065
    i0 = (isc - voc / t_rsh) / (math.exp(voc / (t_g * n_cs * _VT_25C)) - 1.0)
    _, vmp_stc, imp_stc = simulate_single_diode_pmp(
        g_wm2=1000.0, temp_c=25.0, voc_stc=voc, isc_stc=isc, n_cells_s=n_cs,
        gamma_ref=t_g, mu_gamma=t_mg, rs=t_rs, r_sh_stc=t_rsh, rp_0=t_rsh * 4.0, rp_exp=5.5,
        i_0_ref=i0, mu_isc_a_per_c=0.0064,
    )
    matrix = []
    for g in (200.0, 400.0, 600.0, 800.0, 1000.0):
        for tc in (15.0, 25.0, 50.0, 75.0):
            if g == 200.0 and tc > 50.0:
                continue
            pm, vm, im = simulate_single_diode_pmp(
                g_wm2=g, temp_c=tc, voc_stc=voc, isc_stc=isc, n_cells_s=n_cs,
                gamma_ref=t_g, mu_gamma=t_mg, rs=t_rs, r_sh_stc=t_rsh, rp_0=t_rsh * 4.0, rp_exp=5.5,
                i_0_ref=i0, mu_isc_a_per_c=0.0064,
            )
            matrix.append((g, tc, pm, vm, im))
    t6 = time.perf_counter()
    lm = fit_single_diode_iec61853_lm(
        voc_stc=voc, isc_stc=isc, vmp_stc=vmp_stc, imp_stc=imp_stc, n_cells_s=n_cs,
        mu_isc_a_per_c=0.0064, iec61853_matrix=matrix, mu_pmp_pct_per_c=-0.29,
        r_sh_init=450.0, gamma_init=1.06, rs_init=0.28, mu_gamma_init=-0.0002,
    )
    t7 = time.perf_counter()

    return {
        "vc0_parse_10k_ms": round((t1 - t0) * 1000, 2),
        "vc0_blocks": len(blks),
        "dxf_parse_10k_ms": round((t3 - t2) * 1000, 2),
        "dxf_terrain_pts": len(dxf_res["terrain_points"]),
        "compos_scan_500_ms": round((t5 - t4) * 1000, 2),
        "compos_total": listed["total"],
        "iec61853_lm_fit_ms": round((t7 - t6) * 1000, 2),
        "iec61853_lm_rmse_pct": lm["rmse_pct"],
        "iec61853_lm_backend": lm["backend"],
    }


def _bench_bvh_and_multi_bess(hourly_csv: Path) -> dict[str, Any]:
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo, prescreen_pv_candidates_bvh
    from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing

    # 1. 36-candidate 3D SAH-BVH 8760h physical pre-screening sweep
    ghi, dhi, tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
    cands = [
        {"tilt_deg": t, "pitch_m": p, "azimuth_deg": az, "collector_width_m": 2.3, "dc_kw": 1000.0}
        for t in (15.0, 25.0, 35.0, 45.0)
        for p in (4.5, 6.0, 8.0)
        for az in (-15.0, 0.0, 15.0)
    ]
    t0 = time.perf_counter()
    preds, bvh_bk = prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=cands, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb)
    t1 = time.perf_counter()

    # 2. Multi-constraint coupled 8760h BESS sweep (6 candidates x spot + demand + transformer cap + reserve)
    tariff = _ci_tariff()
    financial = {
        **_ci_financial(),
        "revenue_stacking": {
            "ancillary_reserve_kw": 20.0,
            "ancillary_soc_reserve_pct": 5.0,
            "ancillary_revenue_per_kw_year": 120.0,
        },
    }
    t2 = time.perf_counter()
    res_mc = optimize_bess_sizing(
        baseline_csv=hourly_csv,
        installed_dc_kw=500.0,
        bess_kwh_values=[200.0, 400.0, 600.0],
        pcs_kw_values=[100.0, 200.0],
        tariff=tariff,
        financial=financial,
        strategies=["multi_constraint"],
        bess_params={"allow_grid_charging": True, "dp_soc_steps": 31, "transformer_limit_kw": 350.0},
    )
    t3 = time.perf_counter()
    return {
        "bvh_prescreen_36_ms": round((t1 - t0) * 1000, 2),
        "bvh_per_candidate_ms": round((t1 - t0) * 1000 / max(len(preds), 1), 2),
        "bvh_backend": bvh_bk,
        "multi_bess_6_ms": round((t3 - t2) * 1000, 2),
        "multi_bess_best_npv": res_mc["best"]["npv"],
        "multi_bess_backend": res_mc["best"].get("backend"),
    }


def _print_report(results: dict[str, Any], baseline: dict[str, Any] | None = None) -> None:
    def _fmt(section: str, key: str, unit: str = "") -> str:
        val = results[section][key]
        if baseline and section in baseline and key in baseline[section]:
            old = baseline[section][key]
            if isinstance(val, (int, float)) and isinstance(old, (int, float)) and old != 0 and not isinstance(val, bool):
                ratio = old / val if val > 0 else float("inf")
                delta_pct = (val - old) / abs(old) * 100.0
                return f"{val}{unit}  (was {old}{unit}, {delta_pct:+.1f}%, {ratio:.2f}x)"
        return f"{val}{unit}"

    print("\n=== pvsyst-cli-mcp Benchmark Report ===")
    print("[1] Cold Start & MCP Server")
    for k, u in [
        ("import_context_ms", " ms"),
        ("load_active_tools_ms", " ms"),
        ("list_tools_ms", " ms"),
        ("total_cold_start_ms", " ms"),
        ("rss_mb", " MB"),
        ("tool_count", ""),
    ]:
        print(f"  {k:28s}: {_fmt('cold_start', k, u)}")

    for sec in ("csv_8760", "csv_105120"):
        print(f"[2] SFI CSV ({results[sec]['label']}, {results[sec]['rows']} rows, {results[sec]['file_mb']} MB)")
        for k, u in [
            ("cold_parse_ms", " ms"),
            ("warm_parse_ms", " ms"),
            ("cache_hit", ""),
            ("cache_retained_mb", " MB"),
            ("cold_peak_mb", " MB"),
            ("warm_peak_mb", " MB"),
        ]:
            print(f"  {k:28s}: {_fmt(sec, k, u)}")

    print("[3] Economics, Monte-Carlo & Stage-1 BESS Sweep")
    for k, u in [
        ("economics_8760_cold_ms", " ms"),
        ("economics_8760_warm_ms", " ms"),
        ("economics_35040_warm_ms", " ms"),
        ("monte_carlo_5000_ms", " ms"),
        ("monte_carlo_backend", ""),
        ("bess_sweep_8760_ms", " ms"),
        ("bess_sweep_35040_ms", " ms"),
        ("bess_sweep_8760_best_npv", ""),
        ("bess_sweep_35040_best_npv", ""),
    ]:
        print(f"  {k:28s}: {_fmt('bess_economics', k, u)}")

    print("[4] 3D Terrain TIN & PVC Clustering")
    for k, u in [
        ("terrain_triangulate_500_ms", " ms"),
        ("terrain_mesh_init_ms", " ms"),
        ("terrain_sample_1000_ms", " ms"),
        ("pvc_cluster_3000_ms", " ms"),
        ("utility_tracker_layout_ms", " ms"),
        ("utility_drape_3seg_ms", " ms"),
        ("utility_3d_routing_ms", " ms"),
    ]:
        print(f"  {k:28s}: {_fmt('scene_3d', k, u)}")

    print("[5] Zero-Copy Parsers & IEC 61853 LM Physics Fit (v0.24.0)")
    for k, u in [
        ("vc0_parse_10k_ms", " ms"),
        ("dxf_parse_10k_ms", " ms"),
        ("compos_scan_500_ms", " ms"),
        ("iec61853_lm_fit_ms", " ms"),
        ("iec61853_lm_rmse_pct", " %"),
        ("iec61853_lm_backend", ""),
    ]:
        print(f"  {k:28s}: {_fmt('parser_lm', k, u)}")

    print("[6] 3D SAH-BVH Physics Pre-Screening & Multi-Constraint BESS (v0.25.0)")
    for k, u in [
        ("bvh_prescreen_36_ms", " ms"),
        ("bvh_per_candidate_ms", " ms"),
        ("bvh_backend", ""),
        ("multi_bess_6_ms", " ms"),
        ("multi_bess_best_npv", ""),
        ("multi_bess_backend", ""),
    ]:
        print(f"  {k:28s}: {_fmt('bvh_multi_bess', k, u)}")

    print("[7] Real-Scene 3D BVH Annual Shading & Shade-Aware MPPT (v0.26.0)")
    for k, u in [
        ("scene_bvh_500_tables_ms", " ms"),
        ("scene_bvh_per_table_ms", " ms"),
        ("scene_bvh_var_red_pct", " %"),
        ("scene_bvh_backend", ""),
    ]:
        print(f"  {k:28s}: {_fmt('scene_bvh_mppt', k, u)}")

    print("[8] Complex Roof Packing, Azimuth Opt & Streaming DXF/SHD (v0.27.0)")
    for k, u in [
        ("roof_opt_complex_ms", " ms"),
        ("roof_opt_candidates", ""),
        ("roof_opt_modules", ""),
        ("dxf_export_2000_tables_ms", " ms"),
        ("shd_export_2000_tables_ms", " ms"),
        ("roof_pack_backend", ""),
    ]:
        print(f"  {k:28s}: {_fmt('roof_pack_dxf', k, u)}")

    print("[9] Offline DEM Horizon, Erbs 15m, Catalog Sizing & OpenXML Excel (v0.28.0)")
    for k, u in [
        ("dem_horizon_50k_pts_ms", " ms"),
        ("erbs_35040_15min_ms", " ms"),
        ("catalog_sizing_500_ond_ms", " ms"),
        ("xlsx_xml_35040x8_ms", " ms"),
        ("v028_backend", ""),
    ]:
        print(f"  {k:28s}: {_fmt('horizon_sizing_excel', k, u)}")


def _bench_v026_scene_bvh_mppt() -> dict[str, Any]:
    from pvsyst_auto.workflows._shade_mppt import plan_shade_aware_mppt_grouping

    tables = [
        {"x": c * 8.0, "y": r * 7.0, "z": 1.0, "width_m": 6.0, "depth_m": 2.3, "tilt_deg": 25.0, "azimuth_deg": 0.0}
        for r in range(25) for c in range(20)
    ]
    obstacles = [
        {"kind": "building", "x": 165.0, "y": 85.0, "z": 0.0, "w": 12.0, "d": 180.0, "h": 24.0},
        {"kind": "building", "x": 80.0, "y": -14.0, "z": 0.0, "w": 160.0, "d": 8.0, "h": 14.0},
    ]
    t0 = time.perf_counter()
    plan = plan_shade_aware_mppt_grouping(
        tables=tables, obstacles=obstacles, latitude_deg=35.0, n_groups=4, samples_per_table=5,
    )
    dt_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "scene_bvh_500_tables_ms": round(dt_ms, 2),
        "scene_bvh_per_table_ms": round(dt_ms / len(tables), 3),
        "scene_bvh_var_red_pct": plan["variance_reduction_pct"],
        "scene_bvh_backend": plan["backend"],
    }


def _bench_v027_roof_pack_dxf_shd(tmp_dir: Path) -> dict[str, Any]:
    from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
    from pvsyst_auto.scene.reader import build_ground_3d_shading
    from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout

    base = [(0.0, 0.0), (140.0, 0.0), (140.0, 55.0), (70.0, 55.0), (70.0, 110.0), (0.0, 110.0)]
    r_rad = math.radians(27.0)
    ca, sa = math.cos(r_rad), math.sin(r_rad)
    rot_poly = [[x * ca - y * sa, x * sa + y * ca] for x, y in base]
    excls = [
        [[(15.0 + 14.0 * k) * ca - 15.0 * sa, (15.0 + 14.0 * k) * sa + 15.0 * ca],
         [(21.0 + 14.0 * k) * ca - 15.0 * sa, (21.0 + 14.0 * k) * sa + 15.0 * ca],
         [(21.0 + 14.0 * k) * ca - 21.0 * sa, (21.0 + 14.0 * k) * sa + 21.0 * ca],
         [(15.0 + 14.0 * k) * ca - 21.0 * sa, (15.0 + 14.0 * k) * sa + 21.0 * ca]]
        for k in range(6)
    ]
    t0 = time.perf_counter()
    res = plan_roof_auto_layout(
        workspace=tmp_dir,
        auto_layout={
            "mode": "roof_flat_tilted", "orientation": "portrait", "tilt_deg": 15.0, "pitch_m": 3.5,
            "auto_optimize_azimuth": True, "offset_search_steps": 3,
            "roof": {"roof_polygon": rot_poly, "exclusion_zones": excls, "eave_height_m": 9.0, "setback_m": 1.0},
        },
        module_geometry={"width_m": 1.134, "length_m": 2.278, "nom_power": 580.0},
        modules_per_string=16,
    )
    t1 = time.perf_counter()

    tables_2k = [
        {
            "name": f"T_{i:04d}", "origin_m": [float((i % 50) * 14.0), float((i // 50) * 8.0), 0.8],
            "long_shed_m": 12.0, "larg_shed_m": 4.6, "tilt_deg": 20.0, "azimuth_deg": 0.0,
            "module_rows": 2, "module_columns": 10,
        }
        for i in range(2000)
    ]
    (tmp_dir / "Results").mkdir(exist_ok=True)
    t2 = time.perf_counter()
    export_pv_layout_dxf(workspace=tmp_dir, output_name="bench_2k.dxf", tables=tables_2k, overwrite=True)
    t3 = time.perf_counter()
    build_ground_3d_shading(tables_2k, module_name="Generic_580W.PAN", module_width_m=1.134, module_length_m=2.278)
    t4 = time.perf_counter()
    az_opt = res["summary"].get("azimuth_optimization") or {}
    return {
        "roof_opt_complex_ms": round((t1 - t0) * 1000.0, 2),
        "roof_opt_candidates": int(az_opt.get("evaluated_candidates", 0)),
        "roof_opt_modules": int(res["summary"]["total_modules"]),
        "dxf_export_2000_tables_ms": round((t3 - t2) * 1000.0, 2),
        "shd_export_2000_tables_ms": round((t4 - t3) * 1000.0, 2),
        "roof_pack_backend": str(az_opt.get("backend", "unknown")),
    }


def _bench_v028_horizon_sizing_excel() -> dict[str, Any]:
    from pvsyst_auto.engineering._sizing_rust import search_catalog_inverter_sizing_batch
    from pvsyst_auto.weather._horizon_dem import erbs_decompose_weather, extract_dem_horizon_360
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
    from pvsyst_auto.workflows._excel_fast import build_xlsx_sheet_xml

    rng = random.Random(42)
    dem_pts = [(rng.uniform(-4000.0, 4000.0), rng.uniform(-4000.0, 4000.0), 100.0 + 350.0 * rng.random()) for _ in range(50_000)]
    t0 = time.perf_counter()
    hz = extract_dem_horizon_360(dem_pts, origin=(0.0, 0.0, 100.0), n_sectors=72)
    t1 = time.perf_counter()

    ghi_h, _, _ = generate_clear_sky_meteo(35.0, n_hours=8760)
    ghi_35k = [g for g in ghi_h for _ in range(4)]
    t2 = time.perf_counter()
    erbs_decompose_weather(ghi_35k, latitude_deg=35.0, step_minutes=15)
    t3 = time.perf_counter()

    cands = [
        (rng.choice([50.0, 100.0, 125.0, 250.0, 320.0]), 500.0, 1300.0, 1500.0, 1080.0,
         rng.choice([6, 8, 12]), rng.choice([12, 16, 24]), 40.0, 55.0, None)
        for _ in range(500)
    ]
    t4 = time.perf_counter()
    search_catalog_inverter_sizing_batch(
        candidates=cands, pnom_w=580.0, voc_cold=56.5, vmp_cold=48.0, vmp_hot=39.0,
        vmp_stc=43.8, vmax_std=1500.0, imp_eff=14.2, isc_eff=15.5, target_dc_kw=5000.0,
    )
    t5 = time.perf_counter()

    rows_35k = [[f"2025-01-01 {i}", float(i % 96), 450.2, 82.1, 21.5, 0.84, 380.4, f"=C{i + 1}*0.85"] for i in range(35_040)]
    t6 = time.perf_counter()
    build_xlsx_sheet_xml(rows_35k, freeze_row=1)
    t7 = time.perf_counter()

    return {
        "dem_horizon_50k_pts_ms": round((t1 - t0) * 1000.0, 2),
        "erbs_35040_15min_ms": round((t3 - t2) * 1000.0, 2),
        "catalog_sizing_500_ond_ms": round((t5 - t4) * 1000.0, 2),
        "xlsx_xml_35040x8_ms": round((t7 - t6) * 1000.0, 2),
        "v028_backend": str(hz.get("backend", "unknown")),
    }


def _bench_v029_mv_grading() -> dict[str, Any]:
    from pvsyst_auto.engineering._mv_collection import plan_mv_collection_network
    from pvsyst_auto.scene._grading_piles import optimize_terrain_grading_and_piles
    from pvsyst_auto.scene.terrain import TerrainMesh, triangulate_2d

    invs = [{"id": f"INV-{i + 1:03d}", "x": float((i % 20) * 65.0), "y": float((i // 20) * 55.0), "z": 100.0} for i in range(400)]
    excl = [[[320.0, 220.0], [520.0, 220.0], [520.0, 460.0], [320.0, 460.0]]]
    t0 = time.perf_counter()
    mv = plan_mv_collection_network(
        inverters=invs, inv_ac_kw=250.0, substation=(650.0, -40.0, 100.0),
        exclusions=excl, mv_voltage_kv=35.0, target_tx_ac_kw=3125.0, topology_mode="daisy_chain",
    )
    t1 = time.perf_counter()

    pts = [(ix * 50.0, iy * 50.0, 100.0 + 4.0 * math.sin(ix * 0.5) + 3.0 * math.cos(iy * 0.4)) for iy in range(21) for ix in range(21)]
    mesh = TerrainMesh(pts, triangulate_2d(pts))
    tbls = [
        {"origin_m": [20.0 + (i % 20) * 48.0, 20.0 + (i // 20) * 24.0, 101.0],
         "long_shed_m": 44.0, "larg_shed_m": 4.4, "tilt_deg": 20.0, "azimuth_deg": 0.0}
        for i in range(800)
    ]
    t2 = time.perf_counter()
    gr = optimize_terrain_grading_and_piles(tables=tbls, terrain=mesh, max_reveal_m=2.0, max_slope_deg=8.0)
    t3 = time.perf_counter()
    return {
        "mv_100mw_400inv_32tx_ms": round((t1 - t0) * 1000.0, 2),
        "mv_subfields": mv["subfield_count"],
        "grading_800rows_tin_ms": round((t3 - t2) * 1000.0, 2),
        "grading_piles_total": gr["total_piles"],
        "v029_backend": str(mv.get("backend", "unknown")),
    }


def _bench_v030_bifacial_mismatch() -> dict[str, Any]:
    from pvsyst_auto.workflows._bifacial_vf import compute_bifacial_view_factor_3d
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
    from pvsyst_auto.workflows._shade_mppt import plan_shade_aware_mppt_grouping

    ghi, dhi, _ = generate_clear_sky_meteo(32.0, n_hours=8760)
    cands = [
        {"tilt_deg": 15.0 + (i % 6) * 4.0, "pitch_m": 6.0 + (i // 6) * 0.8, "hub_height_m": 1.2 + (i % 3) * 0.4, "albedo": 0.25, "bifaciality": 0.78}
        for i in range(24)
    ]
    t0 = time.perf_counter()
    b_res, b_be = compute_bifacial_view_factor_3d(latitude_deg=32.0, candidates=cands, ghi_8760=ghi, dhi_8760=dhi)
    t1 = time.perf_counter()

    tables = [
        {"origin_m": [float((i % 10) * 14.0), float((i // 10) * 9.0), 1.0], "long_shed_m": 11.0, "larg_shed_m": 4.2, "tilt_deg": 22.0, "azimuth_deg": 0.0}
        for i in range(60)
    ]
    obs = [{"kind": "box", "x": 45.0, "y": 50.0, "z": 0.0, "width_m": 30.0, "depth_m": 6.0, "height_m": 15.0}]
    t2 = time.perf_counter()
    m_res = plan_shade_aware_mppt_grouping(
        tables=tables, obstacles=obs, latitude_deg=32.0, n_groups=4,
        ghi=ghi, dhi=dhi, mismatch_weighted=True, cell_layout="half_cut",
    )
    t3 = time.perf_counter()
    return {
        "bifacial_vf_24cand_8760h_ms": round((t1 - t0) * 1000.0, 2),
        "bifacial_vf_backend": b_be,
        "bifacial_gain_sample_pct": b_res[0]["bifacial_gain_pct"],
        "diode_mismatch_60t_8760h_ms": round((t3 - t2) * 1000.0, 2),
        "diode_mismatch_backend": m_res["electrical_mismatch"]["backend"],
    }


def _bench_v031_weather_excel_scene(tmp_dir: Path) -> dict[str, Any]:
    import datetime as dt
    import openpyxl
    from pvsyst_auto.scene._scene_prep_rust import pack_webgl_instances
    from pvsyst_auto.scene.dxf_geometry import _stitch_open_loops
    from pvsyst_auto.weather.preparation import inspect_weather_csv
    from pvsyst_auto.workflows._excel_fast import save_workbook_with_fast_sheets

    # 1. 105,120-row (5-min) weather CSV QA
    w_csv = tmp_dir / "bench_weather_5min.csv"
    lines = [
        "#Weather data sub-hourly data", "#Site;Bench", "#Country;CN", "#Data Source;Synth",
        "#Time step;5 min", "#Latitude;35.0", "#Longitude;120.0", "#Altitude;50", "#Time Zone;8",
        "Year;Month;Day;Hour;Minute;GHI;DHI;Tamb;WindVel", ";;;;;W/m2;W/m2;deg.C;m/s",
    ]
    start = dt.datetime(2023, 1, 1)
    for i in range(105_120):
        ts = start + dt.timedelta(minutes=5 * i)
        g = 0.0 if (ts.hour < 6 or ts.hour > 18) else 500.0 + (i % 100)
        lines.append(f"{ts.year};{ts.month};{ts.day};{ts.hour};{ts.minute};{g:.1f};{g * 0.25:.1f};22.5;3.0")
    w_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    t0 = time.perf_counter()
    w_res = inspect_weather_csv(w_csv)
    t1 = time.perf_counter()

    # 2. Multi-sheet Bankable Excel + 35,040-row telemetry OpenXML injection
    wb = openpyxl.Workbook()
    ws0 = wb.active
    assert ws0 is not None
    ws0.title = "Summary"
    ws0["A1"] = "=SUM(Telemetry!C2:C35041)"
    wb.create_sheet("Telemetry")
    t_rows = [["Step", "GHI", "E_Grid", "Tamb", "SOC"]] + [[i, 450.0, 120.5, 24.0, 50.0] for i in range(1, 35_041)]
    x_out = tmp_dir / "bench_bankable_35k.xlsx"
    t2 = time.perf_counter()
    x_meta = save_workbook_with_fast_sheets(wb, x_out, {"Telemetry": {"rows": t_rows, "freeze_row": 1}})
    t3 = time.perf_counter()

    # 3. 2,000-loop DXF stitching + 10,000-table WebGL2 GPU instance pre-packing
    chains = []
    for k in range(2000):
        x0, y0 = float((k % 50) * 12.0), float((k // 50) * 10.0)
        chains.append(([(x0, y0, 0.0), (x0 + 6.0, y0, 0.0)], (0.0, 0.0, 1.0)))
        chains.append(([(x0 + 6.0, y0, 0.0), (x0 + 6.0, y0 + 4.0, 0.0)], (0.0, 0.0, 0.0)))
        chains.append(([(x0 + 6.0, y0 + 4.0, 0.0), (x0, y0 + 4.0, 0.0)], (0.0, 0.0, 0.0)))
        chains.append(([(x0, y0 + 4.0, 0.0), (x0, y0, 0.0)], (0.0, 0.0, 0.0)))
    t4 = time.perf_counter()
    loops = _stitch_open_loops(chains, tol=1e-3, match_3d=False)
    t5 = time.perf_counter()

    t_verts = [[float(ix * 50), float(iy * 50), 2.0 + 0.02 * ix] for iy in range(11) for ix in range(11)]
    t_tris = []
    for iy in range(10):
        for ix in range(10):
            a = iy * 11 + ix
            t_tris.append([a, a + 1, a + 12])
            t_tris.append([a, a + 12, a + 11])
    tables_10k = [
        {"corners": [[(i % 100) * 5.0, (i // 100) * 5.0, 4.0], [(i % 100) * 5.0 + 3.0, (i // 100) * 5.0, 4.0],
                     [(i % 100) * 5.0 + 3.0, (i // 100) * 5.0 + 2.0, 4.7], [(i % 100) * 5.0, (i // 100) * 5.0 + 2.0, 4.7]],
         "shade": float(i % 20), "group": i % 12}
        for i in range(10_000)
    ]
    t6 = time.perf_counter()
    pk = pack_webgl_instances(tables_10k, t_verts, t_tris)
    t7 = time.perf_counter()

    return {
        "weather_qa_105k_ms": round((t1 - t0) * 1000.0, 2),
        "weather_qa_valid": w_res["valid"],
        "bankable_excel_35k_ms": round((t3 - t2) * 1000.0, 2),
        "bankable_excel_backend": x_meta["backend"],
        "dxf_stitch_2000_ms": round((t5 - t4) * 1000.0, 2),
        "dxf_loops_found": len(loops),
        "webgl_pack_10k_ms": round((t7 - t6) * 1000.0, 2),
        "webgl_pack_backend": pk["backend"],
    }


def _bench_v032_tco_civil() -> dict[str, Any]:
    from pvsyst_auto.engineering._cable_tco import optimize_cable_tco_8760
    from pvsyst_auto.scene._civil_roads import plan_site_roads_and_fence
    from pvsyst_auto.scene.terrain import build_terrain_mesh

    # 1. 400-feeder 8,760h IEC 60287 thermal power-flow & 25-year TCO sizing
    feeders = [
        {"id": f"F-{i}", "length_1way_m": 60.0 + (i % 20) * 15.0, "i_rated_a": 14.0 if i % 4 else 180.0,
         "v_nom_v": 1100.0 if i % 4 else 800.0, "is_three_phase": (i % 4 == 0), "metal": "Copper" if i % 4 else "Aluminium",
         "burial_mode": "air" if i % 4 else "direct_buried"}
        for i in range(400)
    ]
    t0 = time.perf_counter()
    tco = optimize_cable_tco_8760(feeders=feeders, electricity_price_usd_kwh=0.09)
    t1 = time.perf_counter()

    # 2. DEM slope-constrained site road network (16 MV pads + 4 exclusions)
    site = [[0.0, 0.0], [800.0, 0.0], [800.0, 600.0], [0.0, 600.0]]
    excls = [[[200.0, 150.0], [280.0, 150.0], [280.0, 230.0], [200.0, 230.0]],
             [[500.0, 320.0], [590.0, 320.0], [590.0, 410.0], [500.0, 410.0]]]
    dem_pts = [[float(x), float(y), 10.0 + 4.5 * math.sin(x / 120.0) + 3.0 * math.cos(y / 100.0)] for x in range(-20, 821, 40) for y in range(-20, 621, 40)]
    mesh = build_terrain_mesh({"points": dem_pts})
    pads = [[120.0 + (i % 4) * 180.0, 90.0 + (i // 4) * 140.0] for i in range(16)]
    t2 = time.perf_counter()
    civ = plan_site_roads_and_fence(site_polygon=site, exclusion_zones=excls, terrain=mesh, substation_pt=[20.0, 20.0], pad_points=pads)
    t3 = time.perf_counter()

    return {
        "cable_tco_400f_8760h_ms": round((t1 - t0) * 1000.0, 2),
        "cable_tco_backend": tco["backend"],
        "cable_tco_savings_usd": tco["total_tco_savings_usd"],
        "civil_roads_16pads_ms": round((t3 - t2) * 1000.0, 2),
        "civil_roads_backend": civ["backend"],
        "civil_roads_total_m": civ["total_road_length_m"],
    }


def _bench_v033_shading_table() -> dict[str, Any]:
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
    from pvsyst_auto.workflows._shading_table import compute_shading_factor_table, evaluate_8760_from_shading_table

    quads = [
        (((i % 10) * 12.0, (i // 10) * 8.0, 1.0), ((i % 10) * 12.0 + 10.0, (i // 10) * 8.0, 1.0),
         ((i % 10) * 12.0 + 10.0, (i // 10) * 8.0 + 3.5, 2.2), ((i % 10) * 12.0, (i // 10) * 8.0 + 3.5, 2.2), i)
        for i in range(100)
    ]
    obs = [((20.0, 50.0, 0.0), (80.0, 50.0, 0.0), (80.0, 50.0, 16.0)), ((20.0, 50.0, 0.0), (80.0, 50.0, 16.0), (20.0, 50.0, 16.0))]
    ghi, dhi, _ = generate_clear_sky_meteo(35.0, n_hours=8760)
    t0 = time.perf_counter()
    tbl = compute_shading_factor_table(table_quads=quads, obstacle_tris=obs, cell_layout="half_cut", pvsyst_frame=True)
    t1 = time.perf_counter()
    ev = evaluate_8760_from_shading_table(shading_table=tbl, latitude_deg=35.0, tilt_deg=20.0, azimuth_deg=0.0, ghi_8760=ghi, dhi_8760=dhi)
    t2 = time.perf_counter()
    return {
        "shading_table_100t_11x19_ms": round((t1 - t0) * 1000.0, 2),
        "shading_table_backend": tbl["backend"],
        "shading_table_eval_8760h_ms": round((t2 - t1) * 1000.0, 2),
        "shading_table_eval_backend": ev["backend"],
        "total_elec_loss_pct": ev["total_electrical_loss_pct"],
    }


def _bench_v034_tmy_stow() -> dict[str, Any]:
    import calendar
    from pvsyst_auto.weather._tmy_stow import simulate_wind_stow_and_snow, synthesize_bankable_tmy
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo

    base_ghi, base_dhi, base_tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
    years, months, days, hours, ghi, dhi, tamb, wind = [], [], [], [], [], [], [], []
    mdays_std = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    for yi in range(15):
        y = 2009 + yi
        scale = 0.90 + 0.015 * yi
        h_idx = 0
        for m in range(1, 13):
            d_max = 29 if (m == 2 and calendar.isleap(y)) else mdays_std[m - 1]
            for d in range(1, d_max + 1):
                for h in range(24):
                    si = min(8759, h_idx)
                    g = base_ghi[si] * scale
                    years.append(y); months.append(m); days.append(d); hours.append(h)
                    ghi.append(g); dhi.append(min(g, base_dhi[si] * scale)); tamb.append(base_tamb[si])
                    wind.append(18.0 if (m == 11 and d == 10 and h == 12) else 4.5 + (h % 6) * 0.5)
                    if not (m == 2 and d == 29):
                        h_idx += 1
    t0 = time.perf_counter()
    tmy = synthesize_bankable_tmy(years=years, months=months, days=days, hours=hours, ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=wind)
    t1 = time.perf_counter()
    snow_mm = [3.5 if (h in (120, 121, 300, 301, 500, 501)) else 0.0 for h in range(8760)]
    w_arr = [17.0 if (h % 300 == 12) else 4.0 for h in range(8760)]
    st = simulate_wind_stow_and_snow(
        latitude_deg=42.0, ghi=base_ghi, dhi=base_dhi,
        tamb=[t - 10.0 if h < 1400 else t for h, t in enumerate(base_tamb)],
        wind_vel=w_arr, is_tracker=True, snow_precip_mm=snow_mm,
    )
    t2 = time.perf_counter()
    return {
        "tmy_15y_131k_ms": round((t1 - t0) * 1000.0, 2),
        "tmy_backend": tmy["backend"],
        "tmy_iav_pct": tmy["bankable_resource"]["measured_iav_pct"],
        "wind_stow_snow_8760h_ms": round((t2 - t1) * 1000.0, 2),
        "wind_stow_backend": st["backend"],
        "total_weather_derate_loss_pct": st["total_weather_derate_loss_pct"],
    }


def _bench_v035_geom_clash() -> dict[str, Any]:
    from pvsyst_auto.scene._geom_clash import audit_site_layout_clashes, clip_polygon_2d, offset_polygon_2d

    site = [[0.0, 0.0], [1000.0, 0.0], [1000.0, 600.0], [600.0, 600.0], [600.0, 900.0], [0.0, 900.0]]
    excls = [[[120.0 + k * 90.0, 140.0 + (k % 3) * 160.0], [160.0 + k * 90.0, 140.0 + (k % 3) * 160.0],
              [160.0 + k * 90.0, 180.0 + (k % 3) * 160.0], [120.0 + k * 90.0, 180.0 + (k % 3) * 160.0]] for k in range(8)]
    roads = [((0.0, 300.0), (1000.0, 300.0), 3.0), ((300.0, 0.0), (300.0, 900.0), 3.0)]
    pads = [((150.0 + (i % 4) * 200.0, 100.0 + (i // 4) * 200.0), 3.5, 2.5) for i in range(12)]
    quads = [
        (((i % 60) * 15.0 + 10.0, (i // 60) * 12.0 + 10.0), ((i % 60) * 15.0 + 22.0, (i // 60) * 12.0 + 10.0),
         ((i % 60) * 15.0 + 22.0, (i // 60) * 12.0 + 14.2), ((i % 60) * 15.0 + 10.0, (i // 60) * 12.0 + 14.2), i)
        for i in range(3000)
    ]
    t0 = time.perf_counter()
    for _ in range(50):
        offset_polygon_2d(site, -5.0)
        clip_polygon_2d(site, excls[0], mode="difference")
    t1 = time.perf_counter()
    aud = audit_site_layout_clashes(
        table_quads=quads, site_polygon=site, boundary_setback_m=5.0,
        exclusion_polygons=excls, exclusion_clearance_m=1.0,
        road_segments=roads, road_clearance_m=1.0, pad_boxes=pads, pad_clearance_m=1.5, min_table_gap_m=0.3,
    )
    t2 = time.perf_counter()
    return {
        "geom_offset_clip_50x_ms": round((t1 - t0) * 1000.0, 2),
        "ga_clash_audit_3000t_ms": round((t2 - t1) * 1000.0, 2),
        "ga_clash_backend": aud["backend"],
        "ga_total_clashes": aud["total_clashes"],
    }


def _bench_v036_grid_hydro() -> dict[str, Any]:
    from pvsyst_auto.engineering._mv_powerflow import simulate_mv_loadflow_and_short_circuit
    from pvsyst_auto.scene._hydrology import analyze_dem_hydrology

    # 32 MV transformers across 8 radial 35 kV feeders (100.8 MW) x 8,760h
    edges = []
    for f in range(8):
        prev = 0
        for s in range(4):
            bus = f * 4 + s + 1
            edges.append((prev, bus, 0.22, 0.17, 70.0, 350.0 - s * 40.0))
            prev = bus
    bus_kw = [0.0] + [3150.0] * 32
    hourly_p = [max(0.0, math.sin((h % 24 - 6) / 12.0 * math.pi)) if 6 <= (h % 24) <= 18 else 0.0 for h in range(8760)]
    t0 = time.perf_counter()
    lf = simulate_mv_loadflow_and_short_circuit(edges=edges, bus_rated_kw=bus_kw, hourly_pu_p=hourly_p, v_nom_kv=35.0, tx_s_mva=120.0)
    t1 = time.perf_counter()

    nx, ny = 120, 120
    z_grid = [20.0 + 0.12 * y + 0.18 * abs(x - 60) + 1.2 * math.sin(x * 0.15) * math.cos(y * 0.15) for y in range(ny) for x in range(nx)]
    assets = [((100.0 + (i % 8) * 120.0, 100.0 + (i // 8) * 200.0), i) for i in range(32)]
    t2 = time.perf_counter()
    hy = analyze_dem_hydrology(z_grid=z_grid, nx=nx, ny=ny, cell_size_m=10.0, asset_points=assets)
    t3 = time.perf_counter()
    return {
        "mv_loadflow_32tx_8760h_ms": round((t1 - t0) * 1000.0, 2),
        "mv_loadflow_backend": lf["backend"],
        "mv_svg_mvar": lf["reactive_svg_sizing"]["recommended_svg_rating_mvar"],
        "dem_hydrology_120x120_ms": round((t3 - t2) * 1000.0, 2),
        "dem_hydrology_backend": hy["backend"],
        "dem_drainage_m": hy["total_drainage_length_m"],
    }


def _bench_v037_pareto() -> dict[str, Any]:
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
    from pvsyst_auto.workflows._pareto_opt import optimize_predesign_pareto

    ghi, dhi, tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
    tariff = [0.18 if 17 <= (h % 24) <= 21 else (0.04 if 10 <= (h % 24) <= 14 else 0.09) for h in range(8760)]
    wind = [17.0 if (h % 400 == 12) else 3.5 for h in range(8760)]
    cands = []
    for arch, cpx, opx in (("fixed_sheds", 500.0, 9.0), ("single_axis_tracker", 560.0, 12.0), ("east_west_dome", 470.0, 8.5)):
        for tilt in (10.0, 18.0, 25.0, 32.0):
            for gcr in (0.30, 0.38, 0.46, 0.55):
                for dc_ac in (1.10, 1.25, 1.40):
                    for bh, bpr in ((0.0, 0.0), (2.0, 0.25), (4.0, 0.35)):
                        cands.append({"architecture": arch, "tilt_deg": tilt, "gcr": min(0.85, gcr + (0.25 if arch == "east_west_dome" else 0.0)), "dc_ac_ratio": dc_ac, "bess_hours": bh, "bess_power_ratio": bpr, "capex_per_kw_dc": cpx, "opex_per_kw_yr": opx})
    t0 = time.perf_counter()
    res = optimize_predesign_pareto(
        candidates=cands, latitude_deg=35.0, usable_site_area_m2=100000.0,
        ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=wind, tariff_hourly=tariff, grid_export_limit_kw=8000.0,
    )
    t1 = time.perf_counter()
    return {
        "pareto_432_cands_8760h_ms": round((t1 - t0) * 1000.0, 2),
        "pareto_backend": res["backend"],
        "pareto_front_count": res["pareto_front_count"],
        "pareto_best_lcoe": res["champions"]["min_lcoe"]["lcoe"],
    }


def _bench_v038_scene_geom() -> dict[str, Any]:
    from pvsyst_auto.scene._scene_geom_rust import (
        batch_rect_overlaps_polygons,
        batch_table_corners_3d,
        extract_pvc_top_quads_batch,
    )

    excls = [
        [(10.0 + i * 18.0, 10.0 + (i % 5) * 25.0), (22.0 + i * 18.0, 10.0 + (i % 5) * 25.0),
         (20.0 + i * 18.0, 22.0 + (i % 5) * 25.0), (11.0 + i * 18.0, 19.0 + (i % 5) * 25.0)]
        for i in range(40)
    ]
    rects = [(i * 1.5, i * 1.5 + 4.0, (i % 80) * 2.0, (i % 80) * 2.0 + 2.0) for i in range(5000)]
    specs = [(i % 4, float(i % 100) * 8.0, float(i // 100) * 6.0, 2.0, 12.0, 4.0, 22.0, 10.0, 2.0, 2, 0.2, bool(i % 2)) for i in range(5000)]
    box_pts = [(-5.0, -2.0, 0.0), (5.0, -2.0, 0.0), (5.0, 2.0, 1.4), (-5.0, 2.0, 1.4),
               (-5.0, -2.0, -0.1), (5.0, -2.0, -0.1), (5.0, 2.0, 1.3), (-5.0, 2.0, 1.3)]
    box_tris = [(0, 1, 2), (0, 2, 3), (4, 6, 5), (4, 7, 6)]
    mat = [0.95, -0.31, 0.0, 120.0, 0.31, 0.95, 0.0, 250.0, 0.0, 0.0, 1.0, 15.0, 0.0, 0.0, 0.0, 1.0]
    meshes = [(box_pts, box_tris, mat) for _ in range(2000)]
    t0 = time.perf_counter()
    ov = batch_rect_overlaps_polygons(rects, excls)
    t1 = time.perf_counter()
    _ = batch_table_corners_3d(specs)
    t2 = time.perf_counter()
    _ = extract_pvc_top_quads_batch(meshes)
    t3 = time.perf_counter()
    return {
        "rect_overlap_5000x40_ms": round((t1 - t0) * 1000.0, 2),
        "table_corners_5000_ms": round((t2 - t1) * 1000.0, 2),
        "pvc_top_quads_2000_ms": round((t3 - t2) * 1000.0, 2),
        "rect_overlap_hits": sum(1 for x in ov if x),
    }


def _bench_v039_electrical_ops() -> dict[str, Any]:
    from pvsyst_auto.components.single_diode import evaluate_single_diode_matrix
    from pvsyst_auto.engineering._scada_diag import diagnose_scada_iec61724
    from pvsyst_auto.engineering._tx_thermal import simulate_transformer_thermal_ageing
    from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo

    ghi, _, tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
    conds = [(g, t + g / 29.0) for g, t in zip(ghi, tamb)]
    load_kva = [min(3350.0, max(0.0, g * 3.45)) for g in ghi]
    poa = [g * 1.08 for g in ghi]
    base_p = [min(300.0, 350.0 * (p / 1000.0) * 0.86) if p > 1.0 else 0.0 for p in poa]
    inv_p = [base_p for _ in range(64)]

    t0 = time.perf_counter()
    sd = evaluate_single_diode_matrix(
        isc_ref=13.95, voc_ref=49.80, rs=0.22, rsh=650.0, gamma=1.02,
        mu_isc_a_per_c=0.006, ncels=72, conditions=conds,
    )
    t1 = time.perf_counter()
    tx = simulate_transformer_thermal_ageing(load_kva=load_kva, tamb_c=tamb, rated_kva=3150.0)
    t2 = time.perf_counter()
    sc = diagnose_scada_iec61724(
        poa_wm2=poa, tamb_c=tamb, inv_power_kw=inv_p,
        inv_rated_dc_kw=[350.0] * 64, inv_rated_ac_kw=[300.0] * 64,
    )
    t3 = time.perf_counter()
    return {
        "single_diode_8760_ms": round((t1 - t0) * 1000.0, 2),
        "tx_thermal_8760_ms": round((t2 - t1) * 1000.0, 2),
        "scada_64inv_8760_ms": round((t3 - t2) * 1000.0, 2),
        "sd_backend": sd["backend"],
        "tx_peak_hotspot_c": tx["peak_hotspot_c"],
        "scada_site_pr_pct": sc["site_temp_corrected_pr_pct"],
    }


def _bench_v040_geotech_wind() -> dict[str, Any]:
    from pvsyst_auto.scene._geotech_wind import audit_wind_foundation_geotech

    tables = [
        {"x": float(r * 14.0), "y": float(c * 8.0), "width_m": 12.0, "length_m": 4.2, "tilt_deg": 25.0, "hub_height_m": 1.8, "n_piles": 4}
        for r in range(50)
        for c in range(60)
    ]
    t0 = time.perf_counter()
    res = audit_wind_foundation_geotech(
        tables=tables, v_design_ms=45.0, ground_snow_kn_m2=0.8, soil_class="medium_sand", include_per_table=False,
    )
    t1 = time.perf_counter()
    return {
        "geotech_3000_tables_ms": round((t1 - t0) * 1000.0, 2),
        "geotech_backend": res["backend"],
        "max_embed_m": res["max_embed_depth_m"],
        "total_steel_tonnes": res["total_foundation_steel_tonnes"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run pvsyst-cli-mcp performance benchmarks.")
    parser.add_argument("--json", type=Path, default=None, help="Save benchmark metrics to JSON file.")
    parser.add_argument("--compare", type=Path, default=None, help="Compare against a saved baseline JSON file.")
    parser.add_argument("--cold-runs", type=int, default=3, help="Number of cold-start subprocess samples (median taken).")
    args = parser.parse_args()

    baseline = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None

    with tempfile.TemporaryDirectory(prefix="pvsyst_bench_") as tmp:
        tmp_dir = Path(tmp)
        csv_8760 = tmp_dir / "bench_8760.csv"
        csv_35040 = tmp_dir / "bench_35040.csv"
        csv_105120 = tmp_dir / "bench_105120.csv"
        _generate_sfi_csv(csv_8760, step_minutes=60)
        _generate_sfi_csv(csv_35040, step_minutes=15)
        _generate_sfi_csv(csv_105120, step_minutes=5)

        results = {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "cold_start": _bench_cold_start(runs=max(1, args.cold_runs)),
            "csv_8760": _bench_csv(csv_8760, "hourly_8760x25"),
            "csv_105120": _bench_csv(csv_105120, "5min_105120x25"),
            "bess_economics": _bench_economics_and_bess(csv_8760, csv_35040),
            "scene_3d": _bench_3d_scene(),
            "parser_lm": _bench_parser_and_lm(tmp_dir),
            "bvh_multi_bess": _bench_bvh_and_multi_bess(csv_8760),
            "scene_bvh_mppt": _bench_v026_scene_bvh_mppt(),
            "roof_pack_dxf": _bench_v027_roof_pack_dxf_shd(tmp_dir),
            "horizon_sizing_excel": _bench_v028_horizon_sizing_excel(),
            "mv_grading_piles": _bench_v029_mv_grading(),
            "bifacial_mismatch": _bench_v030_bifacial_mismatch(),
            "weather_excel_scene": _bench_v031_weather_excel_scene(tmp_dir),
            "cable_tco_civil": _bench_v032_tco_civil(),
            "shading_factor_table": _bench_v033_shading_table(),
            "tmy_wind_stow_snow": _bench_v034_tmy_stow(),
            "geom_clash_audit": _bench_v035_geom_clash(),
            "mv_loadflow_hydrology": _bench_v036_grid_hydro(),
            "pareto_predesign_opt": _bench_v037_pareto(),
            "scene_geom_cad": _bench_v038_scene_geom(),
            "electrical_ops_scada": _bench_v039_electrical_ops(),
            "geotech_wind_audit": _bench_v040_geotech_wind(),
        }

    _print_report(results, baseline)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report to: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
