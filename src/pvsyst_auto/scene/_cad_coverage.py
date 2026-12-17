"""Response-only accounting and pure geometry helpers for CAD imports."""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from pvsyst_auto.scene.author import MAX_OBSTACLES
from pvsyst_auto.scene.dxf_geometry import _simplify_closed_polygon
from pvsyst_auto.scene.exclusions import (
    is_self_intersecting_polygon,
    point_in_polygon,
    polygon_area,
    round_closed_polygon,
    segments_intersect,
)
from pvsyst_auto.scene.reader import validate_site_polygon

_OBSTACLE_FIELDS = (
    "candidate_obstacles", "accepted_obstacles", "rejected_obstacles",
    "simplified_obstacles", "assumed_height_obstacles",
)
DXF_DEFAULT_OBSTACLE_HEIGHT_M = 4.0
_DXF_UNITS = {
    0: "unitless", 1: "inch", 2: "foot", 3: "mile", 4: "millimeter", 5: "centimeter",
    6: "meter", 7: "kilometer", 8: "microinch", 9: "mil", 10: "yard",
    14: "decimeter",
}


def dxf_units_name(code: int) -> str:
    return _DXF_UNITS.get(code, "unknown")


@dataclass
class _Counts:
    obstacles: Counter[str] = field(default_factory=Counter)
    deliberate_exclusions: Counter[str] = field(default_factory=Counter)
    parse_failures: Counter[str] = field(default_factory=Counter)

    def summary(self) -> dict[str, Any]:
        return {
            **{key: self.obstacles[key] for key in _OBSTACLE_FIELDS},
            "deliberate_exclusions": self.deliberate_exclusions.total(),
            "deliberate_exclusion_reasons": dict(sorted(self.deliberate_exclusions.items())),
            "parse_failures": self.parse_failures.total(),
            "parse_failure_reasons": dict(sorted(self.parse_failures.items())),
        }


class CadCoverage:
    """Counts are grouped by DXF layer or by PVC geometry ID (all its instances)."""

    def __init__(self, source_format: str, units: str, unit_scale: float, coordinate_transform: dict[str, Any]):
        self.source_format = source_format
        self.units = units
        self.unit_scale = unit_scale
        self.transform = coordinate_transform
        self.totals = _Counts()
        self.groups: dict[str, _Counts] = {}
        self.reduction_reasons: set[str] = set()
        self.boundary_candidates = 0
        self.boundary_selection_basis: str | None = None
        self.boundary_layers: list[str] = []

    def _counts(self, group: str | None) -> tuple[_Counts, ...]:
        if group is None:
            return (self.totals,)
        if group not in self.groups:
            self.groups[group] = _Counts()
        return (self.totals, self.groups[group])

    def obstacle(self, group: str, *, accepted: bool, simplified: bool = False, assumed_height: bool = False) -> None:
        for counts in self._counts(group):
            counts.obstacles["candidate_obstacles"] += 1
            counts.obstacles["accepted_obstacles" if accepted else "rejected_obstacles"] += 1
            counts.obstacles["simplified_obstacles"] += bool(accepted and simplified)
            counts.obstacles["assumed_height_obstacles"] += bool(accepted and assumed_height)
        if not accepted:
            self.reduction_reasons.add("obstacles_rejected")
        if accepted and simplified:
            self.reduction_reasons.add("obstacles_simplified")
        if accepted and assumed_height:
            self.reduction_reasons.add("obstacle_height_assumed")

    def note(self, group: str | None, reason: str, *, deliberate: bool = False, count: int = 1) -> None:
        """Distinguish deliberate geometry omissions from parse/geometry failures."""
        if count > 0:
            for counts in self._counts(group):
                counter = counts.deliberate_exclusions if deliberate else counts.parse_failures
                counter[reason] += count
            self.reduction_reasons.add(reason)

    def summary(self) -> dict[str, Any]:
        return {
            "source_format": self.source_format,
            "units": self.units,
            "unit_scale": self.unit_scale,
            "coordinate_transform": self.transform,
            **self.totals.summary(),
            "by_layer" if self.source_format == "dxf" else "by_object": {
                name: counts.summary() for name, counts in sorted(self.groups.items())
            },
            "boundary_candidates": self.boundary_candidates,
            "boundary_selection_basis": self.boundary_selection_basis,
            "boundary_layers": self.boundary_layers,
            **({"assumed_height_m": DXF_DEFAULT_OBSTACLE_HEIGHT_M}
               if self.totals.obstacles["assumed_height_obstacles"] else {}),
            "fidelity": "reduced" if self.reduction_reasons else "full",
            "fidelity_scope": "imported_cad_geometry",
            "reduction_reasons": sorted(self.reduction_reasons),
        }


def check_obstacle_capacity(cad_count: int, inline_count: int = 0, *, source: str = "CAD") -> None:
    total = cad_count + inline_count
    if total > MAX_OBSTACLES:
        raise ValueError(
            f"Combined {source} ({cad_count}) and inline ({inline_count}) obstacles "
            f"({total}) exceed the maximum of {MAX_OBSTACLES}; reduce the obstacle count or narrow the CAD selection"
        )


def merge_obstacles(cad_obs: list[dict[str, Any]], user_obs: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    check_obstacle_capacity(len(cad_obs), len(user_obs or ()))
    if not cad_obs and not user_obs:
        return None
    merged = [*cad_obs]
    seen = {str(o["name"]).casefold() for o in merged}
    for obs in user_obs or ():
        item, name = dict(obs), str(obs.get("name", "UserObstacle"))
        while name.casefold() in seen:
            name += "_usr"
        item["name"] = name
        seen.add(name.casefold())
        merged.append(item)
    return merged


def pvc_obstacle_mesh(
    points: list[tuple[float, float, float]], triangles: list[list[int]], name: str,
) -> tuple[dict[str, Any] | None, bool]:
    """Keep the existing PVC mesh cleanup and report any triangle it removes."""
    verts = [[round(x, 5), round(y, 5), round(z, 5)] for x, y, z in points]
    seen: set[tuple[tuple[float, ...], ...]] = set()
    faces = []
    for a, b, c in triangles:
        pa, pb, pc = tuple(verts[a]), tuple(verts[b]), tuple(verts[c])
        ux, uy, uz = (q - p for p, q in zip(pa, pb))
        vx, vy, vz = (q - p for p, q in zip(pa, pc))
        cross = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        if math.sqrt(sum(k * k for k in cross)) <= 1e-8:
            continue
        key = tuple(sorted((pa, pb, pc)))
        if key not in seen:
            seen.add(key)
            faces.append([a, b, c])
    return ({"kind": "mesh", "name": name, "vertices": verts, "triangles": faces} if faces else None,
            len(faces) != len(triangles))


class AmbiguousDxfBoundaryError(ValueError):
    """Failed selection, with the ledger available to the CAD preview response."""

    def __init__(self, message: str, coverage: CadCoverage):
        super().__init__(message)
        self.cad_coverage = coverage.summary()


def _is_nested(inner: list[tuple[float, float]], outer: list[tuple[float, float]]) -> bool:
    # Strict containment: touching/crossing loops are not safely interpreted as holes.
    for axis in (0, 1):
        iv, ov = [p[axis] for p in inner], [p[axis] for p in outer]
        if min(iv) <= min(ov) or max(iv) >= max(ov):
            return False
    if not point_in_polygon(*inner[0], outer):
        return False
    return not any(
        segments_intersect(*a, *b, *c, *d)
        for a, b in zip(inner, inner[1:] + inner[:1])
        for c, d in zip(outer, outer[1:] + outer[:1])
    )


def select_dxf_boundary(
    polygons: list[tuple[str, list[tuple[float, float]], bool]],
    filename: str, *, explicit: bool, coverage: CadCoverage,
) -> tuple[list[tuple[float, float]], bool]:
    candidates: list[tuple[float, str, list[tuple[float, float]], bool, bool]] = []
    for layer, raw, sampled in polygons:
        simp, simplified = _simplify_closed_polygon(raw, 64)
        try:
            pts = validate_site_polygon(round_closed_polygon(simp, 4))
            if is_self_intersecting_polygon(pts):
                raise ValueError("self-intersecting boundary")
        except ValueError:
            coverage.note(layer, "invalid_boundary_polygon")
            continue
        candidates.append((polygon_area(raw), layer, pts, simplified, sampled))
    if not candidates:
        raise ValueError(f"No closed boundary polygon found in DXF {filename!r}; verify layer mapping via dxf_layers.boundary")

    best = max(candidates, key=lambda candidate: candidate[0])
    alternatives = [item for item in candidates if item is not best and not _is_nested(item[2], best[2])]
    coverage.boundary_candidates = len(candidates)
    coverage.boundary_layers = sorted({item[1] for item in candidates})
    if alternatives and not explicit:
        coverage.boundary_selection_basis = "ambiguous"
        coverage.reduction_reasons.add("boundary_ambiguous")
        layers = ", ".join(repr(layer) for layer in coverage.boundary_layers)
        raise AmbiguousDxfBoundaryError(
            f"DXF {filename!r} has {len(candidates)} candidate boundary polygons on layers {layers}, "
            "including multiple non-nested building boundaries; explicitly select a layer via dxf_layers.boundary",
            coverage,
        )

    coverage.boundary_selection_basis = "explicit_layer" if explicit else "single"
    alternative_ids = {id(item) for item in alternatives}
    for item in candidates:
        if item is not best:
            coverage.note(item[1], "unselected_boundary" if id(item) in alternative_ids else "nested_boundary_not_imported", deliberate=True)
    if best[4]:
        coverage.reduction_reasons.add("boundary_curve_discretized")
    if best[3]:
        coverage.reduction_reasons.add("boundary_simplified")
    return best[2], best[3]
