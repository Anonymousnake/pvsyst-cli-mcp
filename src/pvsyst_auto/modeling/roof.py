"""Conventional roof sections, in plan metres with east/north/up world axes."""

from dataclasses import dataclass
import math
import sys
from typing import Literal, get_args

from pvsyst_auto.domain import (
    ConstraintPolicy, EvidenceLedger, Hold, HoldSet, InstalledWiring, ParentLineage, Plane, ProjectSpec,
    fingerprint, require,
)
from pvsyst_auto.domain.values import HoldCode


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
    for across, uphill, rows, columns, count in blocks:
        require((rows, columns, count) == (1, 1, 1), "expected individual roof modules")
        low = options.eave_height_m + ((uphill - eave) * math.tan(tilt) if flush else 0.0)
        high = low + rise
        require(math.isfinite(high), "nonfinite roof elevation")
        if options.max_high_edge_m is not None and high > options.max_high_edge_m + 1e-9:
            raise RoofFitError("roof section high edge exceeded")
        right = across + options.module_width_m
        back = uphill + depth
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
    """Group occupied sections by area-weighted orientation, never by evidence authority."""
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


def _typed_restriction_holds(ledger, plane_id):
    holds = []
    for claim in ledger.active_restrictions:
        if claim.subject not in (plane_id, ledger.scope):
            continue
        if claim.scope not in ("plane", "project"):
            continue
        uses = tuple(use for use in claim.prohibited_uses if use in ("launch", "compare", "recommend", "construct", "quote"))
        if uses:
            code = claim.code if claim.code in get_args(HoldCode) else "unresolved_conflict"
            try:
                hold = Hold(code, plane_id, claim.scope, uses, (claim.claim_id,),
                            "Resolve the active typed roof restriction.")
            except ValueError:
                hold = Hold("unresolved_conflict", plane_id, claim.scope, uses,
                            (claim.claim_id,), "Resolve the active typed roof restriction.")
            holds.append(hold)
    return tuple(holds)


def _section_holds(ledger, plane_id, geometry_id, citation):
    geometry = ledger.cite(geometry_id, "geometry")
    require(geometry.applicability == plane_id, "cite geometry for the exact roof plane")
    fact = None
    if citation in ledger.resolved_ids:
        fact = ledger.cite(citation, "roof_section", "study_only_authority")
    remedy = f"Document roof section {plane_id} at geometry revision {geometry.revision}"
    valid = (fact is not None and fact.applicability == plane_id
             and fact.revision == geometry.revision)
    if fact is not None and fact.field == "study_only_authority":
        valid = valid and fact.fact_id in ledger.authority_ids
    if not valid:
        evidence = (geometry.fact_id,) if fact is None else (geometry.fact_id, fact.fact_id)
        return (Hold("roof_authority_missing", plane_id, "plane",
                     ("launch", "compare", "recommend", "construct", "quote"), evidence,
                     remedy + " or cite explicit study-only authority for that plane and revision"),)
    if fact.field == "roof_section":
        return _typed_restriction_holds(ledger, plane_id)
    restrictions = (
        ("sensitivity_only", ("recommend", "construct", "quote")),
        ("recommendation_restricted", ("recommend",)),
        ("construction_restricted", ("construct",)),
        ("quotation_restricted", ("quote",)),
    )
    evidence = tuple(item.fact_id for item in ledger.facts
                     if item.fact_id in ledger.resolved_ids
                     and item.field == "geometry" and item.applicability == plane_id
                     and item.revision == fact.revision
                     and (not fact.model_column.startswith("candidate=")
                          or item.model_column == fact.model_column
                          or not item.model_column.startswith("candidate=")))
    require(geometry_id in evidence, "study permission belongs to another candidate")
    typed = tuple(Hold(code, plane_id, "plane", uses, (*evidence, fact.fact_id), remedy)
                  for code, uses in restrictions)
    return typed + _typed_restriction_holds(ledger, plane_id)


def roof_holds(ledger: EvidenceLedger, planes: tuple[Plane, ...]) -> HoldSet:
    """Resolve each plane separately and retain all existing restrictions."""
    require(type(ledger) is EvidenceLedger, "provide the resolved roof ledger")
    require(type(planes) is tuple and planes and all(type(plane) is Plane for plane in planes),
            "select the roof planes")
    require(len({plane.plane_id for plane in planes}) == len(planes), "duplicate roof plane")
    sections = {(plane.plane_id, plane.geometry_fact_id, plane.roof_authority_id) for plane in planes}
    resolved = [item for item in ledger.facts if item.fact_id in ledger.resolved_ids]
    options = {item.model_column for item in resolved if item.field == "candidate"}
    if options:
        for study in resolved:
            if study.field != "study_only_authority" or study.fact_id not in ledger.authority_ids:
                continue
            for geometry in resolved:
                if geometry.field != "geometry" or geometry.applicability != study.applicability:
                    continue
                columns = {geometry.model_column, study.model_column}.intersection(options)
                if len(columns) <= 1 and geometry.revision == study.revision:
                    sections.add((geometry.applicability, geometry.fact_id, study.fact_id))
    return ledger.holds | HoldSet(tuple(hold for section in sections for hold in _section_holds(ledger, *section)))


def _revised_sections(parent, child):
    previous = {plane.plane_id: plane for plane in parent.planes}
    previous_ids = {citation for plane in parent.planes
                    for citation in (plane.geometry_fact_id, plane.roof_authority_id) if citation}
    for plane in child.planes:
        original = previous.get(plane.plane_id)
        if original == plane:
            for citation in (plane.geometry_fact_id, plane.roof_authority_id):
                prior = parent.ledger.cite(citation, "geometry", "roof_section", "study_only_authority")
                require(child.ledger.cite(citation, prior.field) == prior,
                        "do not rebind retained roof evidence to another fact or revision")
            continue
        require(previous_ids.isdisjoint((plane.geometry_fact_id, plane.roof_authority_id)),
                "cite separate geometry and section authority for the changed plane")
        if original is None:
            continue
        prior = parent.ledger.cite(original.geometry_fact_id, "geometry")
        current = child.ledger.cite(plane.geometry_fact_id, "geometry")
        require((prior.source_id, prior.revision) != (current.source_id, current.revision),
                "cite a separately issued survey or revised geometry source")


def validate_roof_revision(parent: ProjectSpec, child: ProjectSpec, *, policy: ConstraintPolicy) -> None:
    """Check the exact child circuits and cited planes against the frozen change policy.

    A roof geometry change digest is fingerprint('roof-geometry', child.planes).
    """
    require(type(parent) is ProjectSpec and type(child) is ProjectSpec and type(policy) is ConstraintPolicy,
            "provide parent and child specifications and a revision policy")
    require(parent.family == child.family == "ci_roof" and child.purpose == "revision",
            "provide a roof parent and a separate revision")
    require(child.parent == ParentLineage(parent.spec_id, parent.wiring.topology.topology_id),
            "wrong roof revision parent")
    require(policy.ledger == child.ledger and policy.scope == parent.ledger.scope
            and child.intent.site == parent.intent.site,
            "bind revision policy to the child ledger and parent scope")
    holds = roof_holds(child.ledger, child.planes)
    child.holds.includes(holds)
    require(not (child.holds | policy.holds).prohibits("launch"), "resolve roof launch holds before revision")
    _revision_authority(parent, child, policy)
    _revised_sections(parent, child)


def _revision_authority(parent, child, policy):
    previous = (parent.wiring.supporting_fact_ids if type(parent.wiring) is InstalledWiring
                else parent.wiring.authorization_ids)
    eligible = set(child.wiring.authorization_ids).difference(previous)
    changes = tuple(change for change in policy.changes
                    if change.authorization_id in child.ledger.authority_ids)
    require(any(change.key == "wiring" and change.authorization_id in eligible
                and change.change_sha256 == child.wiring.topology.topology_id for change in changes),
            "separately authorize the exact child topology")
    if parent.planes != child.planes:
        digest = fingerprint("roof-geometry", child.planes)
        require(any(change.key == "geometry" and change.change_sha256 == digest for change in changes),
                "authorize the exact revised roof geometry")
