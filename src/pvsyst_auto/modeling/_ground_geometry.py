"""Shared ground geometry defaults and native collector-width conventions."""
from __future__ import annotations

import math
from typing import Any


_TRACKER_DEFAULTS = {
    "axis_azimuth_deg": 0.0, "min_phi_deg": -60.0, "max_phi_deg": 60.0,
    "backtracking": True, "irrad_optimiz": False,
    "central_gap_m": 0.0, "pitch_slope_deg": 0.0,
    "wind_stow": False, "wind_stow_speed_ms": 12.0, "wind_stow_position_deg": 0.0,
}
TRACKER_ONLY_KEYS = frozenset(_TRACKER_DEFAULTS)
_PHI_ALIASES = {"phi_min_deg": "min_phi_deg", "phi_max_deg": "max_phi_deg"}


def flat_layout(layout: dict | None) -> dict[str, Any]:
    """Flatten internal tracker aliases without introducing defaults before validation."""
    out = {key: val for key, val in (layout or {}).items() if val is not None}
    nested = out.pop("tracker", {})
    if not isinstance(nested, dict):
        raise ValueError("ground_layout.tracker must be an object")
    for key, value in nested.items():
        key = _PHI_ALIASES.get(key, key)
        if key not in TRACKER_ONLY_KEYS:
            raise ValueError(f"Unknown ground_layout.tracker parameter: {key}")
        if value is not None:
            out.setdefault(key, value)
    if "row_spacing_m" in out:
        out.setdefault("spacing_y_m", out.pop("row_spacing_m"))
    # Normalize equivalent integer and float measures before digesting. Keep
    # counts and booleans intact so strict input validation can still reject them.
    for key, value in out.items():
        if type(value) is int and key.endswith(("_m", "_deg", "_ms")):
            out[key] = float(value)
    return out


def tracker_geometry(layout: dict | None, azimuth: float | None = None) -> dict[str, Any]:
    """Return native names for a public layout or an internal tracker specification."""
    flat = flat_layout(layout)
    for alias, key in _PHI_ALIASES.items():
        if alias in flat:
            flat.setdefault(key, flat[alias])
    if azimuth is not None:
        flat.setdefault("axis_azimuth_deg", azimuth)
    return {k: flat.get(k, default) for k, default in _TRACKER_DEFAULTS.items()}


def resolve_utility_field_type(scope: str, ground_layout: dict | None) -> tuple[str, bool]:
    """Map (scope, ground_layout.model_mode) to native (field_type, include_3d_scene)."""
    from pvsyst_auto.scene.partition import is_partition_shading_requested

    layout = ground_layout or {}
    if scope == "ground_dome":
        return ("Dome", True)
    has_3d = (
        layout.get("model_mode", "unlimited") == "3d"
        or layout.get("site_polygon") is not None
        or bool(layout.get("exclusion_zones"))
        or bool(layout.get("obstacles"))
        or layout.get("terrain") is not None
        or layout.get("pvc_name") is not None
        or layout.get("dxf_name") is not None
        or layout.get("gis_name") is not None
        or is_partition_shading_requested(layout.get("electrical_shading"))
    )
    if scope == "ground_sheds":
        return ("RegularSheds", True) if has_3d else ("Sheds", False)
    if scope == "ground_tracker":
        return ("TrackHorizNSAxis", True) if has_3d else ("UnlimTracking", False)
    raise ValueError(f"Not a utility scope: {scope!r}")


def pitch_and_rows(scope: str, layout: dict) -> tuple[float, int]:
    """Use the utility defaults, including one row per face of an east-west dome."""
    pitch, rows = {"ground_tracker": (12.0, 2), "ground_dome": (6.0, 1), "ground_sheds": (10.0, 2)}[scope]
    pitch = layout.get("pitch_m", pitch)
    rows = layout.get("module_rows", rows)
    if type(pitch) not in (float, int) or not math.isfinite(pitch) or pitch <= 0:
        raise ValueError("pitch_m must be a positive finite number")
    if type(rows) is not int or rows < 1:
        raise ValueError("module_rows must be a positive integer")
    return float(pitch), rows


def collector_width_m(rows: int, chord_m: float, row_spacing_m: float) -> float:
    """PVsyst uses one face, inter-module gaps included, rounded to millimetres."""
    return round(rows * chord_m + (rows - 1) * row_spacing_m, 3)


def ground_coverage_ratio(width_m: float, pitch_m: float, *, dome: bool = False) -> float:
    return round(width_m * (2 if dome else 1) / pitch_m, 4)


def resolved_geometry(scope: str, layout: dict | None, width_m: float, height_m: float,
                      azimuth: float | None = None) -> dict[str, Any]:
    """Bind effective dimensions to the solve using the same rules as native synthesis."""
    flat = flat_layout(layout)
    pitch, rows = pitch_and_rows(scope, flat)
    gap = float(flat.get("spacing_y_m", 0.02))
    orientation = flat.get("module_orientation", "portrait")
    chord = width_m if orientation == "landscape" else height_m
    width = collector_width_m(rows, chord, gap)
    evidence: dict[str, Any] = {}
    if flat.get("collector_width_m") is not None and not resolve_utility_field_type(scope, flat)[1]:
        width = float(flat["collector_width_m"])
        if not math.isfinite(chord) or chord <= 0 or not math.isfinite(gap) or gap < 0:
            raise ValueError("Module chord must be positive and row spacing non-negative, both finite")
        if "module_rows" not in flat or flat.get("_rows_from_width"):
            rows = max(1, int(round((width + gap) / (chord + gap))))
            evidence.update(module_rows_inferred=True, module_chord_m=chord)
        else:
            implied = collector_width_m(rows, chord, gap)
            if abs(width - implied) > 0.5 * chord:
                evidence["module_rows_width_mismatch"] = (
                    f"Explicit module_rows={rows} ({orientation}) implies a collector width of {implied:.3f} m, "
                    f"but collector_width_m is {width:.3f} m. Keeping NModInWidth={rows} "
                    "for unlimited-shed electrical shading."
                )
    result = {
        **evidence,
        "module_rows": rows, "pitch_m": pitch, "spacing_y_m": gap, "collector_width_m": width,
        "gcr": ground_coverage_ratio(width, pitch, dome=scope == "ground_dome"),
    }
    if scope == "ground_tracker":
        result.update(tracker_geometry(flat, azimuth))
    return result
