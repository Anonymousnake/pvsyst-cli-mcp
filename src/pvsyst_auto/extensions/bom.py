"""Opt-in equipment quantities and one-way cable routes, in metres."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import InitVar, dataclass, field
from itertools import pairwise
from math import dist, fsum, isclose, isfinite, sqrt, ulp
import re
from typing import TYPE_CHECKING, Literal, get_args

from pvsyst_auto.domain import HoldSet, ModelPlan

if TYPE_CHECKING:
    from pvsyst_auto.native.kernel import TerrainGridIndex


Point = tuple[float, float, float]
RouteKind = Literal["direct", "combiner", "home_run", "ac"]
_AXIS_EPSILON_M = 1e-6
_VERTEX_STEP_M = 0.001
_MACHINE_PATH = re.compile(r"(?:^|\s)(?:[A-Za-z]:[\\/]|[\\/]|~[\\/]|file:|\.\.[\\/])", re.I)


def _check_kind(kind: RouteKind) -> None:
    if type(kind) is not str or kind not in get_args(RouteKind):
        raise ValueError("unknown cable route kind")


def _point(value: Point) -> Point:
    if type(value) is not tuple or len(value) != 3 or any(type(axis) not in (float, int) for axis in value):
        raise ValueError("expected an immutable XYZ point in metres")
    try:
        point = tuple(float(axis) or 0.0 for axis in value)
    except OverflowError as error:
        raise ValueError("coordinate out of range") from error
    if point != value or not all(map(isfinite, point)):
        raise ValueError("non-finite or lossy coordinate")
    return point


@dataclass(frozen=True, slots=True, order=True)
class RouteSegment:
    """Direct: string to inverter; combiner: string to box; home_run: box to inverter.

    AC starts at an inverter and ends at a named AC delivery point. Coordinates
    are west, south, up. One segment describes one circuit, not each conductor.
    """

    kind: RouteKind
    source_id: str
    target_id: str
    start_m: Point
    end_m: Point
    row_first: bool = True

    def __post_init__(self):
        _check_kind(self.kind)
        for identity in (self.source_id, self.target_id):
            if type(identity) is not str or not identity.strip() or not identity.isprintable():
                raise ValueError("expected a printable cable endpoint ID")
            if _MACHINE_PATH.search(identity):
                raise ValueError("machine path in cable endpoint ID")
        if type(self.row_first) is not bool:
            raise ValueError("row_first must be a boolean")
        object.__setattr__(self, "start_m", _point(self.start_m))
        object.__setattr__(self, "end_m", _point(self.end_m))


@dataclass(frozen=True, slots=True)
class CableRun:
    """The kernel rounds path vertices to millimetres, not the routed length."""

    segment: RouteSegment
    points_m: tuple[Point, ...]
    length_m: float

    def __post_init__(self):
        if type(self.segment) is not RouteSegment:
            raise ValueError("expected a route segment")
        if type(self.length_m) is not float or not isfinite(self.length_m) or self.length_m < 0:
            raise ValueError("invalid routed length")
        if type(self.points_m) is not tuple or len(self.points_m) not in (2, 3):
            raise ValueError("expected two or three route vertices")
        points = tuple(_point(point) for point in self.points_m)
        _check_geometry(self.segment, points)
        _check_length(self.segment, points, self.length_m)
        object.__setattr__(self, "points_m", points)


def _check_geometry(segment: RouteSegment, points: tuple[Point, ...]) -> None:
    start, end = segment.start_m, segment.end_m
    for reported, supplied in ((points[0], start), (points[-1], end)):
        for actual, expected in zip(reported, supplied, strict=True):
            if abs(actual - expected) > _VERTEX_STEP_M / 2 + 2 * ulp(expected):
                raise ValueError("route endpoint does not match segment")
    needs_bend = min(abs(start[0] - end[0]), abs(start[1] - end[1])) >= _AXIS_EPSILON_M
    if needs_bend != (len(points) == 3):
        raise ValueError("unexpected Manhattan route shape")
    if needs_bend:
        first, last = points[0], points[-1]
        bend = (last[0], first[1]) if segment.row_first else (first[0], last[1])
        if points[1][:2] != bend:
            raise ValueError("route bend does not match segment")


def _check_length(segment: RouteSegment, points: tuple[Point, ...], length: float) -> None:
    """Allow for two rounded vertices per leg without replacing the kernel length."""
    start, end = segment.start_m, segment.end_m
    minimum = dist(start, end)
    if (length == 0) != (start == end) or (length < minimum and not isclose(length, minimum, rel_tol=1e-15)):
        raise ValueError("routed length inconsistent with endpoints")
    rounded = sum(dist(first, last) for first, last in pairwise(points))
    precision = max(ulp(axis) for point in points for axis in point)
    per_leg = sqrt(3) * (_VERTEX_STEP_M + 4 * precision)
    tolerance = per_leg * (len(points) - 1) + _AXIS_EPSILON_M
    if not isclose(length, rounded, abs_tol=tolerance, rel_tol=1e-15):
        raise ValueError("routed length inconsistent with polyline")


def _route(segments: tuple[RouteSegment, ...], terrain: TerrainGridIndex | None) -> tuple[CableRun, ...]:
    if not segments:
        return ()
    from pvsyst_auto.native.kernel import route_manhattan_3d_batch_rs

    batch = [(*segment.start_m, *segment.end_m, segment.row_first) for segment in segments]
    results = route_manhattan_3d_batch_rs(batch, terrain)
    return tuple(CableRun(segment, tuple(points), length)
                 for segment, (points, length) in zip(segments, results, strict=True))


def _totals(runs: tuple[CableRun, ...]) -> tuple[float, float]:
    try:
        dc = fsum(run.length_m for run in runs if run.segment.kind != "ac")
        ac = fsum(run.length_m for run in runs if run.segment.kind == "ac")
    except OverflowError as error:
        raise ValueError("cable total out of range") from error
    return dc, ac


def _locate(positions, kind, identity, point):
    if positions.setdefault((kind, identity), point) != point:
        raise ValueError(f"inconsistent coordinates for {kind} {identity}")


def _missing_routes(segments, strings, inverter_ids):
    positions = {}
    feeds = set()
    boxes = {}
    home_runs = {}
    ac = set()
    for segment in segments:
        source, target = segment.source_id, segment.target_id
        if segment.kind in ("direct", "combiner"):
            if source not in strings or source in feeds:
                raise ValueError("unknown or duplicate string route")
            feeds.add(source)
            assignment = strings[source]
            if segment.kind == "direct":
                if target != assignment.inverter_id:
                    raise ValueError("route changes assigned inverter")
                _locate(positions, "inverter", target, segment.end_m)
            else:
                binding = (assignment.inverter_id, assignment.mppt)
                if boxes.setdefault(target, binding) != binding:
                    raise ValueError("combiner crosses inverter or MPPT assignments")
                _locate(positions, "combiner", target, segment.end_m)
        elif segment.kind == "home_run":
            if source in home_runs:
                raise ValueError("duplicate home run")
            home_runs[source] = target
            _locate(positions, "combiner", source, segment.start_m)
            _locate(positions, "inverter", target, segment.end_m)
        else:
            if source not in inverter_ids or source in ac:
                raise ValueError("unknown or duplicate AC inverter route")
            ac.add(source)
            _locate(positions, "inverter", source, segment.start_m)
            _locate(positions, "ac", target, segment.end_m)
    for box, target in home_runs.items():
        if box not in boxes or boxes[box][0] != target:
            raise ValueError("home run requires matching string feeds and inverter")
    return (tuple(sorted(strings.keys() - feeds)), tuple(sorted(boxes.keys() - home_runs.keys())),
            tuple(sorted(inverter_ids - ac)))


@dataclass(frozen=True, slots=True)
class ElectricalBom:
    """Project a plan without changing its wiring or restrictions.

    Only supplied segments are routed. DC and AC totals require complete
    coverage of their respective circuits. No slack or conductor multiplier
    is inferred; routed_m reports only the measured subset of a given kind.
    """

    model: InitVar[ModelPlan]
    segments: InitVar[tuple[RouteSegment, ...]] = ()
    terrain: InitVar[TerrainGridIndex | None] = field(default=None, kw_only=True)
    model_id: str = field(init=False)
    holds: HoldSet = field(init=False)
    modules_by_model: tuple[tuple[str, int], ...] = field(init=False)
    inverters_by_model: tuple[tuple[str, int], ...] = field(init=False)
    string_count: int = field(init=False)
    cable_runs: tuple[CableRun, ...] = field(init=False)
    missing_string_ids: tuple[str, ...] = field(init=False)
    missing_home_run_ids: tuple[str, ...] = field(init=False)
    missing_ac_inverter_ids: tuple[str, ...] = field(init=False)
    dc_cable_m: float | None = field(init=False)
    ac_cable_m: float | None = field(init=False)

    def __post_init__(self, model, segments, terrain):
        if type(model) is not ModelPlan:
            raise ValueError("expected a ModelPlan")
        if type(segments) is not tuple or any(type(item) is not RouteSegment for item in segments):
            raise ValueError("expected a tuple of RouteSegment values")
        strings = {item.string_id: item for item in model.spec.wiring.topology.strings}
        modules = Counter()
        for assignment in strings.values():
            modules[assignment.module_model] += assignment.module_count
        inverters = Counter(item.model for item in model.inverters)
        ordered = tuple(sorted(segments))
        inverter_ids = {item.inverter_id for item in model.inverters}
        missing_feeds, missing_home_runs, missing_ac = _missing_routes(ordered, strings, inverter_ids)
        runs = _route(ordered, terrain)
        dc, ac = _totals(runs)
        object.__setattr__(self, "model_id", model.model_id)
        object.__setattr__(self, "holds", model.holds)
        object.__setattr__(self, "modules_by_model", tuple(sorted(modules.items())))
        object.__setattr__(self, "inverters_by_model", tuple(sorted(inverters.items())))
        object.__setattr__(self, "string_count", len(strings))
        object.__setattr__(self, "cable_runs", runs)
        object.__setattr__(self, "missing_string_ids", missing_feeds)
        object.__setattr__(self, "missing_home_run_ids", missing_home_runs)
        object.__setattr__(self, "missing_ac_inverter_ids", missing_ac)
        object.__setattr__(self, "dc_cable_m", None if missing_feeds or missing_home_runs else dc)
        object.__setattr__(self, "ac_cable_m", None if missing_ac else ac)

    @property
    def module_count(self) -> int:
        return sum(count for _, count in self.modules_by_model)

    @property
    def inverter_count(self) -> int:
        return sum(count for _, count in self.inverters_by_model)

    def routed_m(self, kind: RouteKind) -> float | None:
        _check_kind(kind)
        lengths = [run.length_m for run in self.cable_runs if run.segment.kind == kind]
        return fsum(lengths) if lengths else None


def _segment(item: Mapping[str, object]) -> RouteSegment:
    required = {"kind", "source_id", "target_id", "start_m", "end_m"}
    if not isinstance(item, Mapping) or not required <= item.keys() <= required | {"row_first"}:
        raise ValueError("expected route kind, source_id, target_id, start_m, end_m and optional row_first")
    if not all(isinstance(item[key], (list, tuple)) for key in ("start_m", "end_m")):
        raise ValueError("route endpoints must be XYZ arrays in metres")
    return RouteSegment(item["kind"], item["source_id"], item["target_id"],
                        tuple(item["start_m"]), tuple(item["end_m"]), item.get("row_first", True))


def summarize_bom(model: ModelPlan, *, routes: Sequence[Mapping[str, object]] | None = None) -> dict[str, object]:
    """Count installed equipment and report only the cable circuits supplied for routing."""
    if routes is None:
        routes = ()
    if not isinstance(routes, Sequence) or isinstance(routes, (str, bytes, bytearray)):
        raise ValueError("expected a sequence of cable routes")
    bom = ElectricalBom(model, tuple(_segment(item) for item in routes))
    risks = ["One-way Manhattan routes exclude cable slack and conductor multipliers."]
    if bom.dc_cable_m is None:
        risks.append(f"DC routing is missing for {len(bom.missing_string_ids)} strings and "
                     f"{len(bom.missing_home_run_ids)} combiner home runs.")
    if bom.ac_cable_m is None:
        risks.append(f"AC routing is missing for {len(bom.missing_ac_inverter_ids)} inverters.")
    return dict(
        model_id=bom.model_id,
        modules_by_model=[dict(model=m, count=c) for m, c in bom.modules_by_model],
        module_count=bom.module_count,
        inverters_by_model=[dict(model=m, count=c) for m, c in bom.inverters_by_model],
        inverter_count=bom.inverter_count, string_count=bom.string_count,
        dc_cable_m=bom.dc_cable_m, ac_cable_m=bom.ac_cable_m,
        routed_by_kind={kind: bom.routed_m(kind) for kind in get_args(RouteKind)},
        cable_runs=[dict(kind=run.segment.kind, source_id=run.segment.source_id,
                         target_id=run.segment.target_id, length_m=run.length_m,
                         points_m=[list(point) for point in run.points_m]) for run in bom.cable_runs],
        missing_string_ids=list(bom.missing_string_ids),
        missing_home_run_ids=list(bom.missing_home_run_ids),
        missing_ac_inverter_ids=list(bom.missing_ac_inverter_ids),
        unverified_items=risks,
    )


__all__ = ("Point", "RouteKind", "RouteSegment", "CableRun", "ElectricalBom", "summarize_bom")
