"""Conventional roof sections, in plan metres with east/north/up world axes."""

from dataclasses import dataclass
import math
import sys
from typing import Literal

from pvsyst_auto.domain import Plane, require
from .ground import _fits


Polygon = tuple[tuple[float, float], ...]
Point = tuple[float, float, float]
Quad = tuple[Point, Point, Point, Point]


class RoofFitError(ValueError):
    """The requested roof array cannot fit within the boundary, setbacks, cutouts, or height limit."""


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class RoofOptions:
    """Flush row gaps follow the slope; raised rows use horizontal clear gaps.

    Setbacks and cutout clearances are plan distances. Eave height is the low
    edge datum at the downslope boundary, or at every raised row on a flat deck.
    """

    module_width_m: float
    module_length_m: float
    column_spacing_m: float
    row_spacing_m: float
    setback_m: float
    cutout_clearance_m: float
    eave_height_m: float
    mounting: Literal["flush", "raised"]
    max_high_edge_m: float | None = None

    def __post_init__(self):
        require(self.mounting in ("flush", "raised"), "specify flush or raised roof mounting")
        for value in (self.module_width_m, self.module_length_m):
            require(_finite(value) and value > 0, "provide positive finite module dimensions in metres")
        for value in (self.column_spacing_m, self.row_spacing_m, self.setback_m,
                      self.cutout_clearance_m, self.eave_height_m):
            require(_finite(value) and value >= 0, "provide nonnegative finite roof distances in metres")
        if self.max_high_edge_m is not None:
            require(_finite(self.max_high_edge_m) and self.max_high_edge_m >= self.eave_height_m,
                    "section high edge must be at or above the eave")


def _ring(polygon):
    require(type(polygon) is tuple and len(polygon) >= 3, "supply a polygon with three or more vertices")
    for point in polygon:
        require(type(point) is tuple and len(point) == 2 and all(map(_finite, point)),
                "provide finite XY pairs in metres")
    if polygon[-1] == polygon[0]:
        polygon = polygon[:-1]
    require(len(set(polygon)) == len(polygon) >= 3, "remove duplicate roof vertices")
    return polygon


@dataclass(frozen=True, slots=True)
class _Frame:
    east: float
    north: float
    cosine: float
    sine: float

    def local(self, polygon):
        points = []
        for east, north in polygon:
            delta_east = east - self.east
            delta_north = north - self.north
            points.append((delta_east * self.cosine - delta_north * self.sine,
                           delta_east * self.sine + delta_north * self.cosine))
        return tuple(points)

    def world(self, across, uphill, height):
        return (self.east + across * self.cosine + uphill * self.sine,
                self.north - across * self.sine + uphill * self.cosine, height)


def _exclusions(boundary, cutouts, clearance):
    from pvsyst_auto.native.kernel import (
        check_polygons_self_intersecting_rs, clip_polygon_2d_rs, offset_polygon_2d_rs,
    )

    rings = (boundary, *cutouts)
    require(not any(check_polygons_self_intersecting_rs(rings)), "repair intersecting roof edges")
    for ring in rings:
        area = math.fsum(start[0] * end[1] - start[1] * end[0]
                         for start, end in zip(ring, ring[1:] + ring[:1]))
        require(math.isfinite(area) and abs(area) > 2e-9, "repair degenerate roof polygon")
    exclusions = []
    for cutout in cutouts:
        expanded = offset_polygon_2d_rs(cutout, clearance)
        require(expanded, "cutout clearance collapsed; split the obstruction")
        fragments, overlap = clip_polygon_2d_rs(boundary, expanded, "intersection")
        require(math.isfinite(overlap) and overlap >= 0, "invalid roof cutout intersection")
        if overlap > 0:
            require(fragments, "unresolved roof cutout intersection")
            exclusions.append(tuple(map(tuple, expanded)))
    return tuple(exclusions)


def _reserve(occupied, across, uphill, step, pitch):
    """Check a proposed grid cell against its neighbors, including partial overlaps."""
    require(_finite(across) and _finite(uphill), "invalid roof position")
    column, row = math.floor(across / step), math.floor(uphill / pitch)
    for x in range(column - 1, column + 2):
        for y in range(row - 1, row + 2):
            for left, front in occupied.get((x, y), ()):
                require(abs(left - across) >= step - 1e-7 or abs(front - uphill) >= pitch - 1e-7,
                        "overlapping roof tables or insufficient spacing")
    occupied.setdefault((column, row), []).append((across, uphill))


def plan_roof_layout(
    boundary: Polygon, cutouts: tuple[Polygon, ...], *, plane: Plane, options: RoofOptions,
) -> tuple[Quad, ...]:
    """Pack one selected plane, one upward-wound XYZ quad per module, up to capacity."""
    require(type(plane) is Plane and type(options) is RoofOptions, "provide plane and roof options")
    require(plane.tilt_deg < 90, "vertical planes have no roof footprint")
    require(plane.module_capacity <= sys.maxsize, "roof module capacity exceeds the packing index range")
    require(type(cutouts) is tuple, "provide a tuple of cutout polygons")
    boundary = _ring(boundary)
    azimuth = math.radians(plane.azimuth_deg)
    frame = _Frame(*boundary[0], math.cos(azimuth), math.sin(azimuth))
    local = frame.local(boundary)
    holes = tuple(frame.local(_ring(cutout)) for cutout in cutouts)
    exclusions = _exclusions(local, holes, options.cutout_clearance_m)
    tilt = math.radians(plane.tilt_deg)
    depth = options.module_length_m * math.cos(tilt)
    rise = options.module_length_m * math.sin(tilt)
    flush = options.mounting == "flush"
    pitch = depth + options.row_spacing_m * (math.cos(tilt) if flush else 1.0)
    require(depth > 1e-6 and options.module_width_m > 1e-6, "module footprint below packing precision")
    from pvsyst_auto.native.kernel import pack_roof_grid_rs

    blocks = pack_roof_grid_rs(local, exclusions, options.setback_m, options.module_width_m,
                               depth, options.column_spacing_m, pitch, False, 1, plane.module_capacity)
    if not blocks:
        raise RoofFitError("no roof modules fit; review dimensions, setbacks and cutouts")
    eave = min(point[1] for point in local)
    quads = []
    occupied = {}
    for across, uphill, rows, columns, count in blocks:
        require((rows, columns, count) == (1, 1, 1), "expected individual roof modules")
        low = options.eave_height_m + ((uphill - eave) * math.tan(tilt) if flush else 0.0)
        high = low + rise
        require(math.isfinite(high), "nonfinite roof elevation")
        if options.max_high_edge_m is not None and high > options.max_high_edge_m + 1e-9:
            raise RoofFitError("roof section high edge exceeded")
        right = across + options.module_width_m
        back = uphill + depth
        bounds = ((across, right), (uphill, back))
        require(_fits(bounds, local, inside=True, setback=options.setback_m),
                "table crosses roof boundary or setback")
        require(all(_fits(bounds, hole, inside=False) for hole in exclusions), "table overlaps roof cutout")
        _reserve(occupied, across, uphill, options.module_width_m + options.column_spacing_m, pitch)
        quads.append((frame.world(across, uphill, low), frame.world(right, uphill, low),
                      frame.world(right, back, high), frame.world(across, back, high)))
    return tuple(quads)


def _occupied_area(plane, quad):
    require(type(quad) is tuple and len(quad) == 4, "provide four roof module corners")
    for point in quad:
        require(type(point) is tuple and len(point) == 3 and all(map(_finite, point)),
                "provide finite XYZ roof coordinates")
    origin, right, far, back = quad
    width = math.dist(origin, right)
    length = math.dist(origin, back)
    require(math.isfinite(width * length) and min(width, length) > 1e-6, "degenerate module footprint")
    azimuth = math.radians(plane.azimuth_deg)
    frame = _Frame(*origin[:2], math.cos(azimuth), math.sin(azimuth))
    tilt = math.radians(plane.tilt_deg)
    depth = length * math.cos(tilt)
    high = origin[2] + length * math.sin(tilt)
    expected = (frame.world(width, 0, origin[2]), frame.world(width, depth, high), frame.world(0, depth, high))
    require(all(math.dist(point, target) <= 1e-7 for point, target in zip((right, far, back), expected)),
            "module corners do not match the selected roof plane orientation")
    return width * length


def cluster_roof_orientations(
    layouts: tuple[tuple[Plane, tuple[Quad, ...]], ...], *, tolerance_deg: float,
) -> tuple[tuple[str, ...], ...]:
    """Group occupied sections by area-weighted orientation."""
    require(type(layouts) is tuple and layouts, "supply occupied roof sections")
    require(_finite(tolerance_deg) and tolerance_deg >= 0, "provide a finite angular tolerance")
    planes, counts, areas = [], [], []
    for layout in layouts:
        require(type(layout) is tuple and len(layout) == 2, "pair each roof plane with its occupied quads")
        plane, quads = layout
        require(type(plane) is Plane and type(quads) is tuple and 0 < len(quads) <= plane.module_capacity,
                "invalid roof occupancy")
        area = math.fsum(_occupied_area(plane, quad) for quad in quads)
        planes.append(plane)
        counts.append(len(quads))
        areas.append(area)
    require(len({plane.plane_id for plane in planes}) == len(planes), "duplicate roof section")
    from pvsyst_auto.native.kernel import cluster_pvc_orientations_rs

    groups = cluster_pvc_orientations_rs(
        [plane.tilt_deg for plane in planes], [plane.azimuth_deg for plane in planes],
        areas, [0.0] * len(planes), counts, areas, tolerance_deg,
    )
    return tuple(sorted(tuple(sorted(planes[index].plane_id for index in group[0])) for group in groups))
