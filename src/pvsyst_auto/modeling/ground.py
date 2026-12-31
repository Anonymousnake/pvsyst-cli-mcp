"""Finite fixed sheds in the PVsyst frame: west, south, up, in metres."""

from dataclasses import dataclass
import math
from typing import Literal

from pvsyst_auto.domain.values import Value, finite_number, require
from pvsyst_auto.modeling.shading import Quad, dot_product


Polygon = tuple[tuple[float, float], ...]
_TOLERANCE_M = 1e-7


class GroundFitError(ValueError):
    """No complete table fits in the usable ground area."""


@dataclass(frozen=True, slots=True)
class GroundOptions(Value):
    """Pitch is horizontal; clearance is measured at the lowest table corner."""

    tilt_deg: float
    azimuth_deg: float
    pitch_m: float
    module_width_m: float
    module_length_m: float
    module_rows: int
    ground_clearance_m: float
    module_orientation: Literal["portrait", "landscape"] = "portrait"
    spacing_x_m: float = 0.0
    spacing_y_m: float = 0.0
    setback_m: float = 0.0
    base_slope_deg: float = 0.0
    max_table_columns: int | None = None

    def _check(self):
        require(0 <= self.tilt_deg < 90, "tilt_deg must be in [0, 90) for a finite shed")
        require(-180 <= self.azimuth_deg <= 180, "azimuth_deg outside [-180, 180]")
        require(-45 <= self.base_slope_deg <= 45, "base_slope_deg outside [-45, 45]")
        require(0 < self.module_rows <= 2**31 - 1, "invalid module_rows")
        if self.max_table_columns is not None:
            require(0 < self.max_table_columns <= 2**31 - 1, "invalid max_table_columns")
        require(min(self.module_width_m, self.module_length_m) > 1e-6, "invalid module dimensions")
        require(min(self.spacing_x_m, self.spacing_y_m, self.setback_m, self.ground_clearance_m) >= 0,
                "negative module spacing, setback or clearance")
        require(self.projected_depth_m > 1e-6, "degenerate horizontal table depth")
        require(self.cell_width_m * self.shed_depth_m > 1e-6, "degenerate table area for ray casting")
        require(self.pitch_m > self.projected_depth_m, "pitch_m must exceed horizontal table depth")

    @property
    def cell_width_m(self):
        return self.module_width_m if self.module_orientation == "portrait" else self.module_length_m

    @property
    def shed_depth_m(self):
        cell = self.module_length_m if self.module_orientation == "portrait" else self.module_width_m
        return self.module_rows * cell + (self.module_rows - 1) * self.spacing_y_m

    @property
    def projected_depth_m(self):
        return self.shed_depth_m * math.cos(math.radians(self.tilt_deg))


def _turn(start, end, point):
    return ((end[0] - start[0]) * (point[1] - start[1])
            - (end[1] - start[1]) * (point[0] - start[0]))


def _intersects(start, end, other, last):
    for axis in (0, 1):
        if max(start[axis], end[axis]) < min(other[axis], last[axis]):
            return False
        if max(other[axis], last[axis]) < min(start[axis], end[axis]):
            return False
    return (_turn(start, end, other) * _turn(start, end, last) <= 0
            and _turn(other, last, start) * _turn(other, last, end) <= 0)


def _check_edges(points):
    edges = tuple(zip(points, points[1:] + points[:1]))
    for index, (start, end) in enumerate(edges):
        previous = points[index - 1]
        if _turn(previous, start, end) == 0:
            dot = sum((previous[axis] - start[axis]) * (end[axis] - start[axis]) for axis in (0, 1))
            require(dot < 0, "overlapping polygon edges")
        for offset in range(index + 2, len(edges)):
            if index == 0 and offset == len(edges) - 1:
                continue
            require(not _intersects(start, end, *edges[offset]), "self-intersecting polygon")


def _polygon(points: Polygon) -> Polygon:
    require(type(points) is tuple and 3 <= len(points) <= 65, "provide a polygon with 3..64 vertices")
    require(all(type(point) is tuple and len(point) == 2 for point in points), "expected XY pairs in metres")
    vertices = tuple((finite_number(west), finite_number(south)) for west, south in points)
    if vertices[0] == vertices[-1]:
        vertices = vertices[:-1]
    require(3 <= len(vertices) <= 64 and len(set(vertices)) == len(vertices), "invalid or repeated vertices")
    require(all(abs(value) <= 1e9 for point in vertices for value in point), "use local metre coordinates")
    _check_edges(vertices)
    signed = math.fsum(_turn(vertices[0], start, end) for start, end in zip(vertices, vertices[1:]))
    require(abs(signed) > 2e-3, "degenerate polygon area")
    return vertices


def _horizontal(points, azimuth):
    angle = math.radians(azimuth)
    cosine, sine = math.cos(angle), math.sin(angle)
    return tuple((point[0] * cosine - point[1] * sine, point[0] * sine + point[1] * cosine)
                 for point in points)


def _check_grid(boundary, options):
    across, along = zip(*boundary)
    width = max(across) - min(across) - 2 * options.setback_m
    length = max(along) - min(along) - 2 * options.setback_m
    cell = options.cell_width_m * math.cos(math.radians(options.base_slope_deg))
    if width < cell - _TOLERANCE_M or length < options.projected_depth_m - _TOLERANCE_M:
        raise GroundFitError("no tables fit: check dimensions and setback")
    rows = 1 + (length - options.projected_depth_m) / options.pitch_m
    require(rows * (1 + width / cell) <= 10_000_000, "layout too large: subdivide the parcel")


def _enters_footprint(start, end, bounds):
    """Clip a polygon edge against the open shed envelope; edge contact is allowed."""
    entry, exit_at = 0.0, 1.0
    for origin, target, (lower, upper) in zip(start, end, bounds):
        lower += _TOLERANCE_M
        upper -= _TOLERANCE_M
        if max(origin, target) <= lower or min(origin, target) >= upper:
            return False
        if origin != target:
            delta = target - origin
            near, far = sorted(((lower - origin) / delta, (upper - origin) / delta))
            entry = max(entry, near)
            exit_at = min(exit_at, far)
    return entry < exit_at


def _clearance(bounds, start, end):
    """Minimum separation for a segment already known not to enter the envelope."""
    delta = (end[0] - start[0], end[1] - start[1])
    length_squared = dot_product(delta, delta)
    require(length_squared > 0, "degenerate projected polygon edge")
    nearest = math.inf
    for point in (start, end):
        gaps = (max(lower - value, value - upper, 0.0) for value, (lower, upper) in zip(point, bounds))
        nearest = min(nearest, math.hypot(*gaps))
    for across in bounds[0]:
        for along in bounds[1]:
            offset = (across - start[0], along - start[1])
            parameter = min(1.0, max(0.0, dot_product(offset, delta) / length_squared))
            nearest = min(nearest, math.hypot(offset[0] - parameter * delta[0], offset[1] - parameter * delta[1]))
    return nearest


def _fits(bounds, polygon, *, inside, setback=0.0):
    """Without an edge crossing, the centre determines containment for the whole envelope."""
    across, along = (sum(interval) / 2 for interval in bounds)
    contained = False
    previous = polygon[-1]
    for point in polygon:
        if _enters_footprint(previous, point, bounds):
            return False
        if setback > 0 and _clearance(bounds, previous, point) < setback - _TOLERANCE_M:
            return False
        if (previous[1] > along) != (point[1] > along):
            ratio = (along - previous[1]) / (point[1] - previous[1])
            if across < previous[0] + ratio * (point[0] - previous[0]):
                contained = not contained
        previous = point
    return contained == inside


def _table_spec(row, options):
    require(type(row) in (list, tuple) and len(row) == 6, "invalid placement row")
    row_id, table_id, columns, span, west, south = row
    require(all(type(count) is int and count > 0 for count in (row_id, table_id, columns)),
            "invalid table inventory")
    span, west, south = map(finite_number, (span, west, south))
    if options.max_table_columns is not None:
        require(columns <= options.max_table_columns, "table exceeds column limit")
    expected = columns * options.cell_width_m + (columns - 1) * options.spacing_x_m
    require(math.isclose(span, expected), "inconsistent table span")
    centre = options.ground_clearance_m + span * abs(math.sin(math.radians(options.base_slope_deg))) / 2
    return (0, west, south, centre, span, options.shed_depth_m, options.tilt_deg, options.azimuth_deg,
            options.base_slope_deg, 0, 0.0, False)


def _corners(points, spec, options):
    require(type(points) in (list, tuple) and len(points) == 4, "invalid table corner count")
    require(all(type(point) in (list, tuple) and len(point) == 3 for point in points), "invalid table corners")
    quad = tuple(tuple(finite_number(value) for value in point) for point in points)
    projected = _horizontal(quad, options.azimuth_deg)
    (centre, front), = _horizontal((spec[1:3],), options.azimuth_deg)
    slope = math.radians(options.base_slope_deg)
    rise = options.shed_depth_m * math.sin(math.radians(options.tilt_deg))
    for index, (across, along) in enumerate(projected):
        offset = spec[4] / 2 if index in (1, 2) else -spec[4] / 2
        lift = rise if index >= 2 else 0.0
        target = (centre + offset * math.cos(slope) - lift * math.sin(slope),
                  front - (options.projected_depth_m if index >= 2 else 0.0),
                  spec[3] + offset * math.sin(slope) + lift * math.cos(slope))
        require(math.dist((across, along, quad[index][2]), target) <= _TOLERANCE_M,
                "invalid 3D table position or orientation")
    bounds = tuple((min(axis), max(axis)) for axis in zip(*projected))
    return quad, bounds


def _validated_layout(corners, specs, options, boundary, exclusions):
    require(type(corners) in (list, tuple) and len(corners) == len(specs), "missing table corners")
    tables = []
    previous = None
    for points, spec in zip(corners, specs):
        quad, bounds = _corners(points, spec, options)
        require(_fits(bounds, boundary, inside=True, setback=options.setback_m),
                "table crosses parcel boundary or setback: subdivide the parcel")
        require(all(_fits(bounds, cutout, inside=False) for cutout in exclusions), "table overlaps exclusion")
        if previous is not None:
            next_row = bounds[1][0] >= previous[1][0] + options.pitch_m - _TOLERANCE_M
            same_row = abs(bounds[1][0] - previous[1][0]) <= _TOLERANCE_M
            separated = bounds[0][0] >= previous[0][1] - _TOLERANCE_M
            require(next_row or (same_row and separated), "overlapping or unordered table placement")
        tables.append(quad)
        previous = bounds
    return tuple(tables)


def plan_ground_layout(boundary: Polygon, exclusions: tuple[Polygon, ...], *, options: GroundOptions) -> tuple[Quad, ...]:
    """Pack in the rotated ground plane, then lift each finite table about its low-edge centre."""
    require(type(options) is GroundOptions, "supply GroundOptions")
    require(type(exclusions) is tuple, "supply immutable exclusion polygons")
    parcel = _polygon(boundary)
    cutouts = tuple(_polygon(polygon) for polygon in exclusions)
    local_boundary = _horizontal(parcel, options.azimuth_deg)
    local_cutouts = tuple(_horizontal(cutout, options.azimuth_deg) for cutout in cutouts)
    _check_grid(local_boundary, options)
    from pvsyst_auto.native.kernel import batch_table_corners_3d_rs, plan_ground_polygon_layout_rs

    rise = options.shed_depth_m * math.sin(math.radians(options.tilt_deg))
    rows = plan_ground_polygon_layout_rs(
        parcel, cutouts, options.azimuth_deg, options.pitch_m, options.cell_width_m, options.spacing_x_m,
        options.setback_m, options.projected_depth_m, options.base_slope_deg, rise, options.max_table_columns,
    )
    require(type(rows) in (list, tuple), "invalid ground layout")
    if not rows:
        raise GroundFitError("no tables fit: check exclusions, pitch and setback")
    specs = tuple(_table_spec(row, options) for row in rows)
    corners = batch_table_corners_3d_rs(specs)
    return _validated_layout(corners, specs, options, local_boundary, local_cutouts)
