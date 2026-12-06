"""DEM Priority-Flood Depression Filling, D8 Flow Accumulation, SCS-CN Stormwater Runoff,
Drainage Gully Polyline Extraction & Asset Flood/Scour Risk Audit (v0.36.0).

Uses Rust ``analyze_dem_hydrology_rs`` with exact 1:1 pure-Python fallback under
``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

from collections import deque
import heapq
import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_SQRT2 = math.sqrt(2.0)
_RISK_LABELS: tuple[str, ...] = ("low", "medium", "high", "outside_dem")


def _analyze_dem_hydrology_py(
    z_grid: list[float], nx: int, ny: int, origin_x: float, origin_y: float, cell_size_m: float,
    design_rainfall_mm: float, curve_number: float, channel_threshold_m2: float, asset_points: list[Any],
):
    if nx < 3 or ny < 3 or len(z_grid) != nx * ny:
        raise ValueError("z_grid must have nx >= 3, ny >= 3 and length == nx * ny")
    z_raw = [float(z) for z in z_grid]
    if any(not math.isfinite(z) for z in z_raw):
        raise ValueError("Non-finite elevation in z_grid")
    assets = [((float(pt[0]), float(pt[1])), int(aid)) for pt, aid in asset_points]
    for pt, _ in assets:
        if not (math.isfinite(pt[0]) and math.isfinite(pt[1])):
            raise ValueError("Non-finite asset point coordinate")

    n = nx * ny
    dx = (1, 1, 0, -1, -1, -1, 0, 1)
    dy = (0, 1, 1, 1, 0, -1, -1, -1)
    dist = (1.0, _SQRT2, 1.0, _SQRT2, 1.0, _SQRT2, 1.0, _SQRT2)
    eps_grad = 1e-4

    z_fill = list(z_raw)
    z_spill = list(z_raw)
    visited = [False] * n
    heap: list[tuple[float, int]] = []
    for y in range(ny):
        for x in range(nx):
            if x == 0 or y == 0 or x == nx - 1 or y == ny - 1:
                idx = y * nx + x
                visited[idx] = True
                heapq.heappush(heap, (z_fill[idx], idx))

    max_dep = 0.0
    dep_depth = [0.0] * n
    while heap:
        cz, idx = heapq.heappop(heap)
        cx, cy = idx % nx, idx // nx
        parent_spill = z_spill[idx]
        for k in range(8):
            nx_i, ny_i = cx + dx[k], cy + dy[k]
            if 0 <= nx_i < nx and 0 <= ny_i < ny:
                nidx = ny_i * nx + nx_i
                if visited[nidx]:
                    continue
                visited[nidx] = True
                if z_spill[nidx] < parent_spill:
                    z_spill[nidx] = parent_spill
                    d = max(0.0, parent_spill - z_raw[nidx])
                    dep_depth[nidx] = d
                    if d > max_dep:
                        max_dep = d
                min_route = cz + eps_grad
                if z_fill[nidx] < min_route:
                    z_fill[nidx] = min_route
                heapq.heappush(heap, (z_fill[nidx], nidx))

    downstream: list[int | None] = [None] * n
    in_deg = [0] * n
    for y in range(1, ny - 1):
        for x in range(1, nx - 1):
            idx = y * nx + x
            zc = z_fill[idx]
            best_s = 0.0
            best_n: int | None = None
            for k in range(8):
                nidx = (y + dy[k]) * nx + (x + dx[k])
                slp = (zc - z_fill[nidx]) / dist[k]
                if slp > best_s:
                    best_s = slp
                    best_n = nidx
            if best_n is not None:
                downstream[idx] = best_n
                in_deg[best_n] += 1

    acc = [1] * n
    q = deque(i for i, deg in enumerate(in_deg) if deg == 0)
    max_acc = 1
    while q:
        u = q.popleft()
        if acc[u] > max_acc:
            max_acc = acc[u]
        v = downstream[u]
        if v is not None:
            acc[v] += acc[u]
            in_deg[v] -= 1
            if in_deg[v] == 0:
                q.append(v)

    cell_area = cell_size_m * cell_size_m
    max_flow_area = max_acc * cell_area
    thresh_cells = max(2, int(math.ceil(channel_threshold_m2 / cell_area)))

    s_mm = 25.4 * (1000.0 / curve_number - 10.0)
    ia_mm = 0.2 * s_mm
    runoff_mm = ((design_rainfall_mm - ia_mm) ** 2 / (design_rainfall_mm - ia_mm + s_mm)) if design_rainfall_mm > ia_mm else 0.0
    total_runoff_m3 = (runoff_mm * 0.001) * (n * cell_area)

    is_chan = [c >= thresh_cells for c in acc]
    chan_cnt = sum(1 for b in is_chan if b)
    chan_in = [0] * n
    for i in range(n):
        v = downstream[i]
        if is_chan[i] and v is not None and is_chan[v]:
            chan_in[v] += 1

    def _xy(i: int) -> list[float]:
        return [origin_x + ((i % nx) + 0.5) * cell_size_m, origin_y + ((i // nx) + 0.5) * cell_size_m]

    traced = [False] * n
    polylines: list[list[list[float]]] = []
    tot_len = 0.0
    for start in range(n):
        if not is_chan[start] or chan_in[start] != 0 or traced[start]:
            continue
        line: list[list[float]] = []
        cur = start
        while True:
            line.append(_xy(cur))
            if traced[cur]:
                break
            traced[cur] = True
            nxt = downstream[cur]
            if nxt is not None and is_chan[nxt]:
                a, b = _xy(cur), _xy(nxt)
                tot_len += math.hypot(b[0] - a[0], b[1] - a[1])
                cur = nxt
            else:
                break
        if len(line) >= 2:
            polylines.append(line)

    asset_risks: list[tuple[int, float, float, int]] = []
    max_x = origin_x + nx * cell_size_m
    max_y = origin_y + ny * cell_size_m
    for pt, aid in assets:
        if pt[0] < origin_x or pt[0] > max_x or pt[1] < origin_y or pt[1] > max_y:
            asset_risks.append((aid, math.nan, math.nan, 3))
            continue
        ix = max(0, min(nx - 1, int(math.floor((pt[0] - origin_x) / cell_size_m))))
        iy = max(0, min(ny - 1, int(math.floor((pt[1] - origin_y) / cell_size_m))))
        idx = iy * nx + ix
        dep = dep_depth[idx]
        area_m2 = acc[idx] * cell_area
        risk = 2 if (dep >= 0.25 or area_m2 >= channel_threshold_m2) else (1 if (dep >= 0.05 or area_m2 >= 0.35 * channel_threshold_m2) else 0)
        asset_risks.append((aid, dep, area_m2, risk))

    return (runoff_mm, total_runoff_m3, max_flow_area, max_dep, chan_cnt, tot_len), polylines, asset_risks


def analyze_dem_hydrology(
    *,
    z_grid: list[float],
    nx: int,
    ny: int,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    cell_size_m: float = 10.0,
    design_rainfall_mm: float = 120.0,
    curve_number: float = 78.0,
    channel_threshold_m2: float = 2500.0,
    asset_points: list[tuple[tuple[float, float], int]] | None = None,
) -> dict[str, Any]:
    """Run DEM Priority-Flood depression filling, D8 flow accumulation, SCS-CN runoff & flood risk audit."""
    if isinstance(nx, bool) or isinstance(ny, bool) or not isinstance(nx, int) or not isinstance(ny, int) or nx < 3 or ny < 3:
        raise ValueError("nx and ny must be integers >= 3")
    for name, val, lo, hi in (
        ("origin_x", origin_x, -1e12, 1e12), ("origin_y", origin_y, -1e12, 1e12),
        ("cell_size_m", cell_size_m, 1e-6, 1e6), ("design_rainfall_mm", design_rainfall_mm, 0.0, 1e5),
        ("curve_number", curve_number, 30.0, 98.0), ("channel_threshold_m2", channel_threshold_m2, 1e-6, 1e12),
    ):
        if isinstance(val, bool) or not math.isfinite(float(val)) or not (lo <= float(val) <= hi):
            raise ValueError(f"Invalid {name}")
    assets = list(asset_points or [])

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "analyze_dem_hydrology_rs"):
        summary, polylines, risks = rs.analyze_dem_hydrology_rs(
            z_grid, nx, ny, float(origin_x), float(origin_y), float(cell_size_m),
            float(design_rainfall_mm), float(curve_number), float(channel_threshold_m2), assets,
        )
        backend = "rust_dem_hydrology"
    else:
        summary, polylines, risks = _analyze_dem_hydrology_py(
            z_grid, nx, ny, float(origin_x), float(origin_y), float(cell_size_m),
            float(design_rainfall_mm), float(curve_number), float(channel_threshold_m2), assets,
        )
        backend = "python_dem_hydrology"

    runoff_mm, runoff_m3, max_area, max_dep, chan_cnt, drain_m = summary
    high_cnt = sum(1 for r in risks if int(r[3]) == 2)
    med_cnt = sum(1 for r in risks if int(r[3]) == 1)
    out_cnt = sum(1 for r in risks if int(r[3]) == 3)
    return {
        "backend": backend,
        "grid_shape": [nx, ny],
        "cell_size_m": float(cell_size_m),
        "scs_cn_runoff_mm": round(float(runoff_mm), 3),
        "total_storm_runoff_m3": round(float(runoff_m3), 2),
        "max_contributing_area_m2": round(float(max_area), 2),
        "max_depression_depth_m": round(float(max_dep), 4),
        "channel_cell_count": int(chan_cnt),
        "drainage_polyline_count": len(polylines),
        "total_drainage_length_m": round(float(drain_m), 2),
        "drainage_polylines": [[[round(float(p[0]), 3), round(float(p[1]), 3)] for p in ln] for ln in polylines],
        "high_risk_asset_count": high_cnt,
        "medium_risk_asset_count": med_cnt,
        "outside_dem_asset_count": out_cnt,
        "asset_risks": [
            {
                "asset_id": int(r[0]),
                "x": round(float(pt[0]), 3),
                "y": round(float(pt[1]), 3),
                "in_bounds": int(r[3]) != 3,
                "depression_depth_m": None if int(r[3]) == 3 else round(float(r[1]), 4),
                "contributing_area_m2": None if int(r[3]) == 3 else round(float(r[2]), 2),
                "risk_level": _RISK_LABELS[int(r[3])],
            }
            for (pt, _aid), r in zip(assets, risks)
        ],
    }
