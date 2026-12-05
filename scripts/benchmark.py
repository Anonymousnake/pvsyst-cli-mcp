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
        }

    _print_report(results, baseline)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report to: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
