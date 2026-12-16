"""Physical module grids and collector envelopes in .pvc scenes (no I/O)."""
from __future__ import annotations

import math
from typing import Any

_GRID = "table_grid_counts"
_FALLBACK = "area_cap_fallback"


def area_cap(area: float, module_area: float) -> int:
    """PVsyst's independent collector-area ceiling, not a count of grid positions."""
    return math.floor((area * 1.001 + 1e-9) / module_area)


def _grid_issue(table: dict[str, Any], pan: tuple[float, float] | None) -> str | None:
    rows, cols = table.get("module_rows"), table.get("module_columns")
    if not all(type(n) is int and n > 0 for n in (rows, cols)) or rows * cols != table.get("module_count"):
        return "missing or inconsistent table grid counts"
    if table.get("orientation_ambiguous"):
        return "ambiguous table orientation"
    width, length = table.get("module_width_m"), table.get("module_length_m")
    if not width or not length or table.get("module_dimensions_defaulted"):
        return "missing PVC module dimensions"
    # Permit rotated PANs, millimetre rounding, but not same-area modules of different shape.
    if pan and not all(math.isclose(a, b, rel_tol=0.001, abs_tol=0.002)
                       for a, b in zip(sorted(pan), sorted((width, length)))):
        return "PAN dimensions mismatch PVC module dimensions"
    orient = table.get("module_orient")
    if orient not in ("moLandscape", "moPortrait"):
        return "unknown module orientation"
    col, row = (length, width) if orient == "moLandscape" else (width, length)
    along, chord = table["long_shed_m"], table["larg_shed_m"]
    if table.get("kind") == "tracker":
        along, chord = chord, along
    for n, size, gap, span in ((cols, col, table.get("spacing_x_m", 0), along),
                               (rows, row, table.get("spacing_y_m", 0), chord)):
        if not math.isclose(n * size + (n - 1) * gap, span, rel_tol=0.001, abs_tol=0.005):
            return "ambiguous grid: counts, module dimensions and gaps do not fit table geometry"
    return None


def pvc_capacity(tables: list[dict[str, Any]], pan: tuple[float, float] | None = None) -> dict[str, Any]:
    """Compute before display rounding; never let accumulated gaps create grid slots."""
    outer = math.fsum(t["long_shed_m"] * t["larg_shed_m"] for t in tables)
    count = sum(int(t.get("module_count") or 0) for t in tables)
    sizes = {(t.get("module_width_m"), t.get("module_length_m")) for t in tables}
    area = math.prod(pan) if pan else None
    if area is None and len(sizes) == 1 and all(next(iter(sizes))):
        area = math.prod(next(iter(sizes)))
    issue = next((msg for t in tables if (msg := _grid_issue(t, pan))), None)
    face = count * area if pan else math.fsum(
        (t.get("module_count") or 0) * (t.get("module_width_m") or 0) * (t.get("module_length_m") or 0)
        for t in tables
    )
    slots = count
    if area:
        limit = area_cap(outer, area)
        slots = limit if issue else min(count, limit)
    return {
        "collector_area_m2": round(outer, 2),
        "module_face_area_m2": round(face, 6),
        "available_slots": slots,
        "slot_module_area_m2": area,
        "slot_basis": _FALLBACK if issue else _GRID,
        **({"slot_diagnostic": f"{_FALLBACK}: {issue}"} if issue else {}),
    }


def cluster_slots(cluster: dict[str, Any], module_area: float | None) -> int:
    """Legacy summaries without grid evidence retain the collector-area fallback."""
    area = float(cluster.get("collector_area_m2") or 0.0)
    if not module_area or area <= 0:
        return int(cluster.get("module_count") or 0)
    if cluster.get("slot_module_area_m2") == module_area:
        return cluster["available_slots"]
    limit = area_cap(area, module_area)
    if cluster.get("slot_module_area_m2") and not math.isclose(
            cluster["slot_module_area_m2"], module_area, rel_tol=0.004):
        return limit
    if cluster.get("slot_basis") == _GRID:
        return min(limit, int(cluster["module_count"]))
    return limit


def _infer_grid_counts(
    span_u: float, span_v: float, mw: float, ml: float, sx: float, sy: float, *, tracker: bool,
    allowed_orients: tuple[str, ...] = ("moLandscape", "moPortrait"),
    decl_rows: float | None = None, decl_cols: float | None = None,
) -> tuple[str, int, int]:
    """Choose portrait/landscape yielding best integer fit along shed/tracker axes."""
    best: tuple[float, int, str, int, int] | None = None
    for orient_key in allowed_orients:
        if tracker:
            chord_m, along_m = (mw, ml) if orient_key == "moLandscape" else (ml, mw)
            rows_span, cols_span = span_u, span_v
        else:
            cell_w, cell_h = (ml, mw) if orient_key == "moLandscape" else (mw, ml)
            chord_m, along_m = cell_h, cell_w
            cols_span, rows_span = span_u, span_v
        raw_r = (rows_span + sy) / (chord_m + sy) if chord_m + sy > 0 else 1.0
        raw_c = (cols_span + sx) / (along_m + sx) if along_m + sx > 0 else 1.0
        n_r = max(1, round(decl_rows)) if (decl_rows is not None and decl_rows >= 1) else (
            max(1, round(raw_r)) if abs(raw_r - round(raw_r)) <= 0.12 else max(1, int(math.floor(raw_r + 1e-6)))
        )
        n_c = max(1, round(decl_cols)) if (decl_cols is not None and decl_cols >= 1) else (
            max(1, round(raw_c)) if abs(raw_c - round(raw_c)) <= 0.12 else max(1, int(math.floor(raw_c + 1e-6)))
        )
        score = abs(raw_r - n_r) + (0.25 * abs(raw_c - n_c) if tracker else abs(raw_c - n_c))
        cand = (score, 0 if orient_key == "moLandscape" else 1, orient_key, n_r, n_c)
        if best is None or cand < best:
            best = cand
    assert best is not None
    return best[2], best[3], best[4]
