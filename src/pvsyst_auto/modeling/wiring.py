"""Shade-aware per-cell string layout solver for PVsyst native pvModuleLayout ($20100900)."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any

from pvsyst_auto.modeling.scene import SceneTable, UnifiedScene

_RAY_EPS = 1e-7
_CELL_NORMAL_OFFSET_M = 0.005
_MIN_RAY_T = 0.01
_SAMPLE_DOYS = (355, 80, 172)  # Winter solstice, equinox, summer solstice
_SAMPLE_HOURS = tuple(range(6, 19))  # True solar time 06:00 .. 18:00


@dataclass(frozen=True)
class _TriangleBatch:
    aabb_min: tuple[float, float, float]
    aabb_max: tuple[float, float, float]
    triangles: tuple[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]], ...]
    owner_table_id: str | None = None


def _sub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _ray_hits_aabb(
    origin: tuple[float, float, float],
    direction: tuple[float, float, float],
    bmin: tuple[float, float, float],
    bmax: tuple[float, float, float],
) -> bool:
    tmin = _MIN_RAY_T
    tmax = 1e12
    for i in range(3):
        d = direction[i]
        o = origin[i]
        if abs(d) < 1e-12:
            if o < bmin[i] or o > bmax[i]:
                return False
        else:
            inv_d = 1.0 / d
            t1 = (bmin[i] - o) * inv_d
            t2 = (bmax[i] - o) * inv_d
            if t1 > t2:
                t1, t2 = t2, t1
            if t1 > tmin:
                tmin = t1
            if t2 < tmax:
                tmax = t2
            if tmin > tmax:
                return False
    return tmax >= _MIN_RAY_T


def _ray_hits_triangle(
    origin: tuple[float, float, float],
    direction: tuple[float, float, float],
    v0: tuple[float, float, float],
    v1: tuple[float, float, float],
    v2: tuple[float, float, float],
) -> bool:
    """Moller-Trumbore ray-triangle intersection returning True if hit at t > _MIN_RAY_T."""
    edge1 = _sub(v1, v0)
    edge2 = _sub(v2, v0)
    h = _cross(direction, edge2)
    a = _dot(edge1, h)
    if -_RAY_EPS < a < _RAY_EPS:
        return False
    f = 1.0 / a
    s = _sub(origin, v0)
    u = f * _dot(s, h)
    if u < -1e-6 or u > 1.0 + 1e-6:
        return False
    q = _cross(s, edge1)
    v = f * _dot(direction, q)
    if v < -1e-6 or u + v > 1.0 + 1e-6:
        return False
    t = f * _dot(edge2, q)
    return t > _MIN_RAY_T


def _collect_occluders(scene: UnifiedScene) -> list[_TriangleBatch]:
    batches: list[_TriangleBatch] = []
    for item in (*scene.surfaces, *scene.obstacles):
        if not item.vertices or not item.triangles:
            continue
        tris = tuple(
            (item.vertices[a], item.vertices[b], item.vertices[c])
            for a, b, c in item.triangles
        )
        xs = [v[0] for v in item.vertices]
        ys = [v[1] for v in item.vertices]
        zs = [v[2] for v in item.vertices]
        batches.append(
            _TriangleBatch(
                aabb_min=(min(xs), min(ys), min(zs)),
                aabb_max=(max(xs), max(ys), max(zs)),
                triangles=tris,
            )
        )
    # Include other PV tables as mutual shading occluders (excluded when ray-casting for self).
    for tbl in scene.tables:
        corners = tbl.corner_points_enu()
        xs = [v[0] for v in corners]
        ys = [v[1] for v in corners]
        zs = [v[2] for v in corners]
        batches.append(
            _TriangleBatch(
                aabb_min=(min(xs), min(ys), min(zs)),
                aabb_max=(max(xs), max(ys), max(zs)),
                triangles=((corners[0], corners[1], corners[2]), (corners[0], corners[2], corners[3])),
                owner_table_id=tbl.table_id,
            )
        )
    return batches


def _sun_samples_enu(latitude_deg: float) -> list[tuple[tuple[float, float, float], float]]:
    """Return list of (sun_dir_enu, clear_sky_beam_weight) across seasonal sunlit true-solar hours."""
    lat = math.radians(latitude_deg)
    samples: list[tuple[tuple[float, float, float], float]] = []
    for doy in _SAMPLE_DOYS:
        decl = math.radians(23.45 * math.sin(math.radians(360.0 * (284 + doy) / 365.0)))
        for hour in _SAMPLE_HOURS:
            ha = math.radians(15.0 * (hour - 12.0))
            sin_alt = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)
            if sin_alt <= math.sin(math.radians(5.0)):
                continue
            alt = math.asin(max(-1.0, min(1.0, sin_alt)))
            cos_alt = math.cos(alt)
            # East (+X), North (+Y), Up (+Z) exact spherical astronomy vector:
            # East = -cos(decl)*sin(ha) -> positive in morning (ha < 0), negative in afternoon (ha > 0)
            # North = cos(lat)*sin(decl) - sin(lat)*cos(decl)*cos(ha) -> negative (South) at noon in NH
            east = -math.cos(decl) * math.sin(ha)
            north = math.cos(lat) * math.sin(decl) - math.sin(lat) * math.cos(decl) * math.cos(ha)
            up = sin_alt
            mag = math.sqrt(east * east + north * north + up * up)
            sun_dir = (east / mag, north / mag, up / mag)
            beam_w = max(0.05, (sin_alt ** 0.35) * (1.0 if doy == 80 else 0.9))
            if cos_alt > 1e-6:
                samples.append((sun_dir, beam_w))
    return samples


def compute_table_shadow_matrix(
    scene: UnifiedScene,
    table: SceneTable,
    occluders: list[_TriangleBatch] | None = None,
) -> tuple[dict[tuple[int, int], list[int]], list[float]]:
    """Compute binary per-cell shade bitvectors and POA beam weights across sunlit hours."""
    if scene.latitude_deg is None:
        raise ValueError("Site latitude is required to compute solar shading vectors.")
    batches = _collect_occluders(scene) if occluders is None else occluders
    normal = table.surface_normal_enu()
    sun_samples = _sun_samples_enu(scene.latitude_deg)
    active_rays: list[tuple[tuple[float, float, float], float]] = []
    for sun_dir, beam_w in sun_samples:
        cos_aoi = _dot(sun_dir, normal)
        if cos_aoi > 0.02:
            active_rays.append((sun_dir, beam_w * cos_aoi))

    weights = [w for _, w in active_rays]
    matrix: dict[tuple[int, int], list[int]] = {}
    for r in range(1, table.module_rows + 1):
        for c in range(1, table.module_columns + 1):
            origin = table.cell_center_enu(r, c, normal_offset_m=_CELL_NORMAL_OFFSET_M)
            row_bits: list[int] = []
            for sun_dir, _ in active_rays:
                hit = False
                for batch in batches:
                    if batch.owner_table_id == table.table_id:
                        continue
                    if not _ray_hits_aabb(origin, sun_dir, batch.aabb_min, batch.aabb_max):
                        continue
                    for v0, v1, v2 in batch.triangles:
                        if _ray_hits_triangle(origin, sun_dir, v0, v1, v2):
                            hit = True
                            break
                    if hit:
                        break
                row_bits.append(1 if hit else 0)
            matrix[(r, c)] = row_bits
    return matrix, weights


def _neighbors(r: int, c: int, rows: int, cols: int) -> list[tuple[int, int]]:
    out = []
    if r > 1:
        out.append((r - 1, c))
    if r < rows:
        out.append((r + 1, c))
    if c > 1:
        out.append((r, c - 1))
    if c < cols:
        out.append((r, c + 1))
    return out


def is_four_connected(cells: list[tuple[int, int]] | set[tuple[int, int]]) -> bool:
    """Return True if a non-empty set of grid (row, col) cells forms one 4-connected region."""
    cell_set = set(cells)
    if not cell_set:
        return False
    start = next(iter(cell_set))
    visited = {start}
    queue = deque([start])
    while queue:
        r, c = queue.popleft()
        for nxt in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
            if nxt in cell_set and nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return len(visited) == len(cell_set)


def _remaining_components_feasible(
    unassigned: set[tuple[int, int]],
    open_group: set[tuple[int, int]],
    rows: int,
    cols: int,
    string_len: int,
) -> bool:
    """Verify unassigned components remain partitionable while growing open_group."""
    rem_need = string_len - len(open_group)
    seen: set[tuple[int, int]] = set()
    reachable_cells = 0
    for cell in unassigned:
        if cell in seen:
            continue
        comp_size = 0
        touches_open = False
        q = deque([cell])
        seen.add(cell)
        while q:
            r, c = q.popleft()
            comp_size += 1
            for nxt in _neighbors(r, c, rows, cols):
                if nxt in open_group:
                    touches_open = True
                elif nxt in unassigned and nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        if rem_need == 0 or not touches_open:
            if comp_size % string_len != 0:
                return False
        else:
            reachable_cells += comp_size
    if rem_need > 0 and reachable_cells < rem_need:
        return False
    return True


def _row_serpentine_groups(rows: int, cols: int, string_len: int) -> list[list[tuple[int, int]]]:
    order: list[tuple[int, int]] = []
    for r in range(1, rows + 1):
        c_range = range(1, cols + 1) if (r % 2 == 1) else range(cols, 0, -1)
        for c in c_range:
            order.append((r, c))
    return [order[i : i + string_len] for i in range(0, len(order), string_len)]


def _col_serpentine_groups(rows: int, cols: int, string_len: int) -> list[list[tuple[int, int]]]:
    order: list[tuple[int, int]] = []
    for c in range(1, cols + 1):
        r_range = range(1, rows + 1) if (c % 2 == 1) else range(rows, 0, -1)
        for r in r_range:
            order.append((r, c))
    return [order[i : i + string_len] for i in range(0, len(order), string_len)]


def _rectangular_tile_candidates(rows: int, cols: int, string_len: int) -> list[tuple[str, list[list[tuple[int, int]]]]]:
    candidates: list[tuple[str, list[list[tuple[int, int]]]]] = []
    for br in range(1, rows + 1):
        if string_len % br != 0 or rows % br != 0:
            continue
        bc = string_len // br
        if bc < 1 or cols % bc != 0:
            continue
        groups: list[list[tuple[int, int]]] = []
        for r0 in range(1, rows + 1, br):
            for c0 in range(1, cols + 1, bc):
                grp = [(r, c) for r in range(r0, r0 + br) for c in range(c0, c0 + bc)]
                groups.append(grp)
        candidates.append((f"rect_{br}x{bc}", groups))
    return candidates


def _shadow_clustered_candidate(
    rows: int,
    cols: int,
    string_len: int,
    shadow: dict[tuple[int, int], list[int]],
    weights: list[float],
) -> list[list[tuple[int, int]]] | None:
    """Grow 4-connected shadow-coherent strings while maintaining remainder divisibility."""
    unassigned = {(r, c) for r in range(1, rows + 1) for c in range(1, cols + 1)}
    n_hours = len(weights)

    def cell_shade_load(cell: tuple[int, int]) -> float:
        bits = shadow[cell]
        return sum(weights[h] for h in range(n_hours) if bits[h])

    def bit_distance(a: list[int], b: list[int]) -> float:
        return sum(weights[h] for h in range(n_hours) if a[h] != b[h])

    groups: list[list[tuple[int, int]]] = []
    while unassigned:
        seed = max(unassigned, key=lambda cell: (cell_shade_load(cell), -cell[0], -cell[1]))
        group = [seed]
        group_set = {seed}
        unassigned.remove(seed)
        seed_bits = shadow[seed]

        while len(group) < string_len:
            frontier = sorted(
                {
                    nxt
                    for cell in group
                    for nxt in _neighbors(cell[0], cell[1], rows, cols)
                    if nxt in unassigned
                },
                key=lambda cand: (bit_distance(seed_bits, shadow[cand]), -cell_shade_load(cand), cand[0], cand[1]),
            )
            chosen = None
            for cand in frontier:
                unassigned.remove(cand)
                group_set.add(cand)
                if _remaining_components_feasible(unassigned, group_set, rows, cols, string_len):
                    chosen = cand
                    break
                group_set.remove(cand)
                unassigned.add(cand)
            if chosen is None:
                return None
            group.append(chosen)
        if not is_four_connected(group_set):
            return None
        groups.append(group)
    return groups


def score_string_groups(
    groups: list[list[tuple[int, int]]],
    shadow: dict[tuple[int, int], list[int]],
    weights: list[float],
) -> tuple[float, float]:
    """Return (electrical_mismatch_loss_index, total_beam_reference) using concave string mismatch."""
    n_hours = len(weights)
    if n_hours == 0 or not groups:
        return 0.0, 0.0
    mismatch_sum = 0.0
    total_beam = 0.0
    for h in range(n_hours):
        w = weights[h]
        if w <= 0.0:
            continue
        for grp in groups:
            m = len(grp)
            total_beam += w * m
            n_shd = sum(shadow[cell][h] for cell in grp)
            if 0 < n_shd < m:
                frac = n_shd / m
                # Excess electrical shading mismatch above linear shading (zero at f=0 or f=1,
                # strictly concave so concentrating simultaneous shade into one string always wins).
                mismatch_sum += w * m * ((frac ** 0.45) - frac)
    return mismatch_sum, total_beam


def _solve_single_table(
    table: SceneTable,
    string_len: int,
    shadow: dict[tuple[int, int], list[int]],
    weights: list[float],
) -> dict[str, Any]:
    rows, cols = table.module_rows, table.module_columns
    candidates: list[tuple[str, float, list[list[tuple[int, int]]]]] = []

    row_groups = _row_serpentine_groups(rows, cols, string_len)
    candidates.append(("row_serpentine", 0.0, row_groups))
    col_groups = _col_serpentine_groups(rows, cols, string_len)
    candidates.append(("col_serpentine", 1e-6, col_groups))
    for label, grp in _rectangular_tile_candidates(rows, cols, string_len):
        candidates.append((label, 2e-6, grp))
    clustered = _shadow_clustered_candidate(rows, cols, string_len, shadow, weights)
    if clustered is not None:
        candidates.append(("shade_clustered", 5e-6, clustered))

    baseline_mismatch, total_beam = score_string_groups(row_groups, shadow, weights)
    best_label = "row_serpentine"
    best_groups = row_groups
    best_mismatch = baseline_mismatch
    best_rank = baseline_mismatch

    for label, tie_penalty, grp in candidates:
        if any(len(g) != string_len or not is_four_connected(g) for g in grp):
            continue
        mismatch, _ = score_string_groups(grp, shadow, weights)
        rank = mismatch + tie_penalty * max(1.0, total_beam)
        if rank + 1e-9 < best_rank:
            best_label, best_groups, best_mismatch, best_rank = label, grp, mismatch, rank

    # Deterministic string ordering: sort strings by lowest (row, col)
    best_groups = [sorted(g) for g in best_groups]
    best_groups.sort(key=lambda g: g[0])
    shaded_cells = sum(1 for bits in shadow.values() if any(bits))
    reduction_pct = (
        round((baseline_mismatch - best_mismatch) / baseline_mismatch * 100.0, 2)
        if baseline_mismatch > 1e-9
        else 0.0
    )
    return {
        "strategy": best_label,
        "groups": best_groups,
        "shaded_cell_count": shaded_cells,
        "baseline_mismatch_index": round(baseline_mismatch, 4),
        "selected_mismatch_index": round(best_mismatch, 4),
        "estimated_mismatch_reduction_pct": reduction_pct,
    }


def check_native_wiring_compatibility(
    scene: UnifiedScene,
    string_ranges: dict[int, tuple[int, int, int]],
) -> list[dict[str, Any]]:
    """Return structured details of any table whose module count is not an exact multiple of NModSerie."""
    by_sub: dict[int, list[SceneTable]] = {}
    for tbl in scene.tables:
        by_sub.setdefault(tbl.subarray_id, []).append(tbl)
    incompatible: list[dict[str, Any]] = []
    for sub_id, (_first_str, _last_str, n_mod_serie) in sorted(string_ranges.items()):
        for tbl in by_sub.get(sub_id, ()):
            if tbl.module_count % n_mod_serie != 0:
                incompatible.append({
                    "table": tbl.name,
                    "subarray_id": sub_id,
                    "module_count": tbl.module_count,
                    "n_mod_serie": n_mod_serie,
                })
    return incompatible


def solve_shade_aware_string_layout(
    scene: UnifiedScene,
    string_ranges: dict[int, tuple[int, int, int]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Solve a 4-connected shade-aware StringLayoutBinding for all tables in a UnifiedScene.

    Args:
        scene: UnifiedScene in ENU coordinates (must be a fixed-plane house_mesh scene).
        string_ranges: {subarray_id: (first_global_string, last_global_string, n_mod_serie)}
            matching ``scene.mapping.source_string_ranges``.

    Returns:
        (string_layout_dict, wiring_summary_dict)
    """
    if scene.source_kind != "house_mesh":
        raise ValueError("Shade-aware native wiring is only supported on rooftop mesh scenes.")
    if scene.validation_errors:
        raise ValueError("Scene geometry validation failed: " + "; ".join(scene.validation_errors))
    if any(t.mount_kind != "fixed" for t in scene.tables):
        raise ValueError("Shade-aware native wiring is only supported on fixed-tilt PV tables.")
    seen_names: set[str] = set()
    for tbl in scene.tables:
        key = tbl.name.casefold()
        if key in seen_names:
            raise ValueError(f"Duplicate PV table name {tbl.name!r} cannot be bound unambiguously in string_layout.")
        seen_names.add(key)

    occluders = _collect_occluders(scene)
    by_sub: dict[int, list[SceneTable]] = {}
    for tbl in scene.tables:
        by_sub.setdefault(tbl.subarray_id, []).append(tbl)

    if set(by_sub) != set(string_ranges):
        raise ValueError(
            f"Scene table subarrays {sorted(by_sub)} do not match source electrical subarrays {sorted(string_ranges)}."
        )

    table_bindings: dict[str, dict[str, Any]] = {}
    table_summaries: list[dict[str, Any]] = []
    total_baseline = 0.0
    total_selected = 0.0

    for sub_id, (first_str, last_str, n_mod_serie) in sorted(string_ranges.items()):
        sub_tables = by_sub[sub_id]
        expected_strings = last_str - first_str + 1
        total_cells = sum(t.module_count for t in sub_tables)
        if total_cells != expected_strings * n_mod_serie:
            raise ValueError(
                f"Subarray {sub_id} tables hold {total_cells} modules, expected {expected_strings} x {n_mod_serie}."
            )
        non_divisible = [t.name for t in sub_tables if t.module_count % n_mod_serie != 0]
        if non_divisible:
            raise ValueError(
                f"Subarray {sub_id} table(s) {non_divisible} do not hold an exact multiple of "
                f"NModSerie={n_mod_serie}; split strings across disconnected tables require explicit string_layout."
            )

        next_gstr = first_str
        for tbl in sub_tables:
            shadow, weights = compute_table_shadow_matrix(scene, tbl, occluders)
            solved = _solve_single_table(tbl, n_mod_serie, shadow, weights)
            groups = solved["groups"]
            if len(groups) != tbl.module_count // n_mod_serie:
                raise ValueError(f"Internal wiring error on table {tbl.name!r}: string count mismatch")
            cells: list[dict[str, int]] = []
            assigned: dict[tuple[int, int], int] = {}
            for grp in groups:
                gstr = next_gstr
                next_gstr += 1
                if not (first_str <= gstr <= last_str):
                    raise ValueError(f"Global string {gstr} out of subarray {sub_id} range {first_str}..{last_str}")
                for r, c in grp:
                    assigned[(r, c)] = gstr
            # Emit in deterministic row-major order
            for r in range(1, tbl.module_rows + 1):
                for c in range(1, tbl.module_columns + 1):
                    cells.append({"row": r, "col": c, "global_string": assigned[(r, c)]})
            table_bindings[tbl.table_id] = {"name": tbl.name, "subarray_id": sub_id, "cells": cells}
            total_baseline += solved["baseline_mismatch_index"]
            total_selected += solved["selected_mismatch_index"]
            table_summaries.append(
                {
                    "table": tbl.name,
                    "subarray_id": sub_id,
                    "strategy": solved["strategy"],
                    "strings": len(groups),
                    "modules_per_string": n_mod_serie,
                    "shaded_cells": solved["shaded_cell_count"],
                    "estimated_mismatch_reduction_pct": solved["estimated_mismatch_reduction_pct"],
                }
            )
        if next_gstr != last_str + 1:
            raise ValueError(f"Subarray {sub_id} did not assign all global strings {first_str}..{last_str}")

    ordered_tables = [table_bindings[t.table_id] for t in scene.tables]
    overall_reduction = (
        round((total_baseline - total_selected) / total_baseline * 100.0, 2)
        if total_baseline > 1e-9
        else 0.0
    )
    summary = {
        "wiring_mode": "shade_aware_native",
        "wiring_fidelity": "exact_module_layout",
        "table_count": len(ordered_tables),
        "total_cells": scene.total_modules,
        "all_strings_contiguous": True,
        "estimated_mismatch_reduction_pct": overall_reduction,
        "tables": table_summaries,
    }
    return {"tables": ordered_tables}, summary


def build_advisory_wiring(scene: UnifiedScene, *, reason: str) -> dict[str, Any]:
    """Return standalone shading-aware wiring guidance when native pvModuleLayout cannot be applied."""
    recommendations: list[dict[str, Any]] = []
    occluders = _collect_occluders(scene) if scene.source_kind == "house_mesh" else []
    for tbl in scene.tables:
        if scene.source_kind == "house_mesh" and tbl.mount_kind == "fixed":
            shadow, weights = compute_table_shadow_matrix(scene, tbl, occluders)
            row_load = [
                sum(weights[h] for c in range(1, tbl.module_columns + 1) for h in range(len(weights)) if shadow[(r, c)][h])
                for r in range(1, tbl.module_rows + 1)
            ]
            col_load = [
                sum(weights[h] for r in range(1, tbl.module_rows + 1) for h in range(len(weights)) if shadow[(r, c)][h])
                for c in range(1, tbl.module_columns + 1)
            ]
            row_spread = (max(row_load) - min(row_load)) if row_load else 0.0
            col_spread = (max(col_load) - min(col_load)) if col_load else 0.0
            pattern = (
                "group_by_columns_or_vertical_blocks"
                if col_spread > row_spread * 1.15
                else "group_by_horizontal_rows"
            )
            recommendations.append(
                {
                    "table": tbl.name,
                    "subarray_id": tbl.subarray_id,
                    "suggested_grouping": pattern,
                    "shaded_cells": sum(1 for bits in shadow.values() if any(bits)),
                }
            )
        else:
            recommendations.append(
                {
                    "table": tbl.name,
                    "subarray_id": tbl.subarray_id,
                    "suggested_grouping": "group_equally_shaded_rows_into_dedicated_strings_and_mppts",
                }
            )
    return {
        "applied_to_simulation": False,
        "reason": reason,
        "recommendations": recommendations,
    }
