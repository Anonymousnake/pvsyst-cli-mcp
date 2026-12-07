#!/usr/bin/env python3
"""Reproducible performance & memory benchmark suite for pvsyst-cli-mcp (Rust-required core).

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
    start = datetime(2024, 1, 1, 0, 0)
    rows_per_day = (24 * 60) // step_minutes
    total_rows = 365 * rows_per_day
    extra_names = [f"Var_{i:02d}" for i in range(n_extra_cols)]
    headers = ["date", "GlobInc", "EArray", "E_Grid", "IL_Pmax", "PR", "E_User", "EFrGrid", *extra_names]
    units = ["", "W/m2", "kW", "kW", "kW", "ratio", "kW", "kW", *(["kW"] * n_extra_cols)]
    lines = ["PVsyst Simulated Data;Benchmark\r\n", ";".join(headers) + "\r\n", ";".join(units) + "\r\n"]
    step = timedelta(minutes=step_minutes)
    ts = start
    extra_zero = ";0.0" * n_extra_cols
    extra_day = ";" + ";".join(f"{(i + 1) * 0.75:.2f}" for i in range(n_extra_cols))
    for i in range(total_rows):
        h = ts.hour + ts.minute / 60.0
        season = 0.75 + 0.25 * math.sin(2.0 * math.pi * ((i // rows_per_day) - 80) / 365.0)
        if 6.0 <= h <= 18.0:
            solar = math.sin(math.pi * (h - 6.0) / 12.0) * season
            glob, earray, egrid, ilp, pr, extra = 950.0 * solar, 420.0 * solar, 400.0 * solar, 4.0 * solar, 0.8421, extra_day
        else:
            glob = earray = egrid = ilp = pr = 0.0
            extra = extra_zero
        load = 120.0 + (230.0 if 8.0 <= h < 20.0 else 40.0) + 25.0 * math.sin(2.0 * math.pi * h / 24.0)
        lines.append(
            f"{ts:%d/%m/%y %H:%M};{glob:.2f};{earray:.2f};{max(0.0, egrid - load):.2f};"
            f"{ilp:.2f};{pr:.4f};{load:.2f};{max(0.0, load - egrid):.2f}{extra}\r\n"
        )
        ts += step
    path.write_bytes("".join(lines).encode("utf-8"))
    return total_rows


def _bench_cold_start(runs: int = 3) -> dict[str, Any]:
    probe = (
        "import asyncio, json, time\n"
        "t0 = time.perf_counter()\n"
        "import pvsyst_auto.api.context as ctx\n"
        "t1 = time.perf_counter()\n"
        "srv = ctx.load_active_tools()\n"
        "t2 = time.perf_counter()\n"
        "tools = asyncio.run(srv.list_tools())\n"
        "t3 = time.perf_counter()\n"
        "print(json.dumps({'import_ms': (t1-t0)*1e3, 'list_tools_ms': (t3-t2)*1e3, 'total_ms': (t3-t0)*1e3, 'tool_count': len(tools)}))\n"
    )
    env = dict(os.environ, PYTHONPATH=str(SRC_DIR), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PVSYST_TOOL_GROUPS", None)
    samples = [json.loads(subprocess.check_output([sys.executable, "-c", probe], env=env, text=True).strip()) for _ in range(runs)]
    med = lambda k: round(sorted(s[k] for s in samples)[len(samples) // 2], 2)
    return {
        "import_ms": med("import_ms"),
        "list_tools_ms": med("list_tools_ms"),
        "total_cold_ms": med("total_ms"),
        "tool_count": samples[0]["tool_count"],
    }


def _bench_sfi_csv(tmp_dir: Path) -> dict[str, Any]:
    from pvsyst_auto.native._csv_cache import clear_csv_cache, get_cached_result_table

    out: dict[str, Any] = {}
    for label, step in (("hourly_8760", 60), ("subhourly_5min_105k", 5)):
        csv_path = tmp_dir / f"bench_{label}.csv"
        _generate_sfi_csv(csv_path, step_minutes=step)
        clear_csv_cache()
        gc.collect()
        tracemalloc.start()
        t0 = time.perf_counter()
        table = get_cached_result_table(csv_path, strict=True)
        t_cold = (time.perf_counter() - t0) * 1000.0
        cur_b, peak_b = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        if table is None:
            raise RuntimeError(f"Failed to parse benchmark SFI CSV: {csv_path}")
        t1 = time.perf_counter()
        warm = get_cached_result_table(csv_path, strict=True)
        t_warm = (time.perf_counter() - t1) * 1000.0
        if warm is None:
            raise RuntimeError(f"Cache miss on warm benchmark read: {csv_path}")
        out[label] = {
            "rows": table.n_rows,
            "file_mb": round(csv_path.stat().st_size / (1024 * 1024), 2),
            "cold_parse_ms": round(t_cold, 2),
            "warm_cache_ms": round(t_warm, 3),
            "retained_mb": round(cur_b / (1024 * 1024), 2),
            "peak_mb": round(peak_b / (1024 * 1024), 2),
            "columns": len(table.headers),
        }
    return out


def _bench_rust_core(tmp_dir: Path) -> dict[str, Any]:
    from pvsyst_auto._accel import require_rust_core
    from pvsyst_auto.scene.pvc_clustering import cluster_fixed_pvc_orientations
    from pvsyst_auto.scene.terrain import build_terrain_mesh
    from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing

    rs = require_rust_core()
    metrics: dict[str, Any] = {"rust_core_version": getattr(rs, "__version__", "unknown")}

    # 1. BESS Stage-1 grid sweep (hourly 8760)
    ws = tmp_dir / "ws_bess"
    (ws / "Results").mkdir(parents=True, exist_ok=True)
    _generate_sfi_csv(ws / "Results" / "base_8760.csv", step_minutes=60, n_extra_cols=2)
    t0 = time.perf_counter()
    res_bess = optimize_bess_sizing(
        workspace=ws,
        baseline_csv="base_8760.csv",
        installed_dc_kw=500.0,
        bess_kwh_values=[0.0, 200.0, 400.0, 600.0, 800.0, 1000.0],
        pcs_kw_values=[100.0, 200.0, 300.0],
        tariff={
            "mode": "tou", "import_tariff": 0.8, "feed_in_tariff": 0.3,
            "tou_schedule": [
                {"label": "valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7], "import_rate": 0.35},
                {"label": "peak", "hours": [8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23], "import_rate": 1.15},
            ],
        },
        financial={"currency": "USD", "capex_per_kw": 700.0, "battery_capex_per_kwh": 220.0},
        strategies=["self_consumption", "tou_arbitrage"],
        load_profile={"mode": "constant", "power_kw": 180.0},
        dry_run=True,
    )
    metrics["bess_stage1_8760_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    metrics["bess_evaluated"] = res_bess["evaluated_count"]

    # 2. 3D Terrain TIN (500 points) + 1,000 barycentric samples
    rng = random.Random(42)
    pts = [[round(rng.uniform(0.0, 500.0), 3), round(rng.uniform(0.0, 500.0), 3), round(rng.uniform(0.0, 25.0), 3)] for _ in range(500)]
    t0 = time.perf_counter()
    mesh = build_terrain_mesh({"points": pts})
    metrics["terrain_tin_500pts_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    queries = [(rng.uniform(10.0, 490.0), rng.uniform(10.0, 490.0)) for _ in range(1000)]
    t0 = time.perf_counter()
    for x, y in queries:
        mesh.sample(x, y)
    metrics["terrain_sample_1000_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    # 3. Fixed .pvc clustering (1,000 tables across 4 orientations)
    tables = [
        {
            "tilt_deg": 20.0 + rng.uniform(-0.8, 0.8),
            "azimuth_deg": (-45.0, 45.0, 135.0, -135.0)[i % 4] + rng.uniform(-1.0, 1.0),
            "module_count": 28, "long_shed_m": 15.0, "larg_shed_m": 2.3,
            "origin_m": [float((i % 50) * 12), float((i // 50) * 8), 0.0],
        }
        for i in range(1000)
    ]
    t0 = time.perf_counter()
    _, clusters = cluster_fixed_pvc_orientations(tables, 3.0)
    metrics["pvc_cluster_1000_tables_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    metrics["pvc_cluster_count"] = len(clusters)

    return metrics


def _compare_reports(current: dict[str, Any], baseline: dict[str, Any]) -> None:
    print("\n=== Benchmark Comparison vs Baseline ===")
    matched = 0

    def _walk(cur: Any, base: Any, prefix: str = "") -> None:
        nonlocal matched
        if isinstance(cur, dict) and isinstance(base, dict):
            for k in cur:
                if k in base:
                    _walk(cur[k], base[k], f"{prefix}.{k}" if prefix else k)
        elif isinstance(cur, (int, float)) and isinstance(base, (int, float)) and prefix.endswith(("_ms", "_mb")):
            matched += 1
            ratio = (base / cur) if cur > 0 else float("inf")
            pct = ((cur - base) / base * 100.0) if base > 0 else 0.0
            print(f"  {prefix:45s} {base:9.2f} -> {cur:9.2f}  ({pct:+6.1f}%, {ratio:.2f}x)")

    _walk(current, baseline)
    if matched == 0:
        print("  (no matching _ms/_mb metrics found; baseline schema may differ)")


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark pvsyst-cli-mcp Rust-required core")
    ap.add_argument("--json", dest="json_out", help="Write JSON report to path")
    ap.add_argument("--compare", dest="compare_path", help="Compare against baseline JSON")
    ap.add_argument("--cold-runs", type=int, default=3)
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="pvsyst-bench-") as td:
        tmp = Path(td)
        report = {
            "python": sys.version.split()[0],
            "cold_start": _bench_cold_start(runs=max(1, args.cold_runs)),
            "sfi_csv": _bench_sfi_csv(tmp),
            "rust_core": _bench_rust_core(tmp),
        }
    baseline = (
        json.loads(Path(args.compare_path).read_text(encoding="utf-8"))
        if args.compare_path
        else None
    )
    print(json.dumps(report, indent=2))
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if baseline is not None:
        _compare_reports(report, baseline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
