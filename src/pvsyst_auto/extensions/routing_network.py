"""Orthogonal cable routes on roof grids with explicit bridges and risers."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
import csv
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count, pairwise, product
from math import fsum, isfinite
from pathlib import Path
from typing import Literal

from pvsyst_auto.domain import require


Point3D = tuple[float, float, float]
_EdgeKey = tuple[Point3D, Point3D]
_AXIS_LIMIT = 80
_DROP_ERROR = "vertical elevation drop requires a declared vertical shaft"


@dataclass(frozen=True, slots=True)
class ModulePlacement:
    id: str
    zone: str
    center_m: Point3D
    width_m: float
    length_m: float
    orientation_axis: str
    tilt_deg: float
    azimuth_deg: float
    pmax_wp: float


@dataclass(frozen=True, slots=True)
class KeepOutZone:
    id: str
    kind: Literal["gutter", "duct", "maintenance", "obstacle"]
    min_xy: tuple[float, float]
    max_xy: tuple[float, float]
    z_range_m: tuple[float, float] | None = None


@dataclass(frozen=True, slots=True)
class CrossingPoint:
    id: str
    point_m: Point3D
    obstacle_id: str | None = None
    extra_length_m: float = 0.5


@dataclass(frozen=True, slots=True)
class VerticalShaft:
    id: str
    top_m: Point3D
    bottom_m: Point3D
    bend_allowance_m: float = 1.0


@dataclass(frozen=True, slots=True)
class RoutedPath:
    source_id: str
    target_id: str
    kind: str
    waypoints_m: tuple[Point3D, ...]
    one_way_m: float
    horizontal_m: float
    vertical_m: float
    bend_count: int
    edge_keys: tuple[_EdgeKey, ...]
    uses_crossing_ids: tuple[str, ...]
    uses_shaft_ids: tuple[str, ...]


def _number(value: object) -> float:
    require(isinstance(value, (str, float, int)) and not isinstance(value, bool), "expected a number")
    try:
        number = float(value)
    except OverflowError as error:
        raise ValueError("number out of range") from error
    require(isfinite(number), "expected a finite number")
    return number


def _point(value: object) -> Point3D:
    require(isinstance(value, (tuple, list)) and len(value) == 3, "expected an XYZ point")
    x, y, z = value
    return _number(x), _number(y), _number(z)


def _module(row: Mapping[str, object]) -> ModulePlacement:
    def field(name: str, header: str, default: object = None) -> object:
        return row.get(name, row.get(header, default))

    module_id = str(field("id", "编号") or "").strip()
    require(module_id, "missing module ID")
    width = _number(field("width_m", "投影宽_m"))
    length = _number(field("length_m", "投影长_m"))
    power = _number(field("pmax_wp", "功率_Wp"))
    require(min(width, length, power) > 0, "expected positive module dimensions and power")
    if "center_m" in row:
        center = row["center_m"]
        if isinstance(center, str):
            center = center.strip().strip("()[]").split(",")
    elif "西南角X_m" in row:
        center = (_number(row.get("西南角X_m")) + width / 2,
                  _number(row.get("西南角Y_m")) + length / 2, row.get("下沿面西南角标高_m"))
    else:
        center = (row.get("x_m"), row.get("y_m"), row.get("z_m"))
    return ModulePlacement(
        module_id, str(field("zone", "分区", "")), _point(center), width, length,
        str(field("orientation_axis", "长边方向", "")), _number(field("tilt_deg", "顺坡倾角_deg", 0)),
        _number(field("azimuth_deg", "方位角_deg") or 0), power,
    )


def load_module_placements(source: Path | str | Sequence[Mapping[str, object]]) -> tuple[ModulePlacement, ...]:
    """English XYZ values are centres. Chinese XY values locate the southwest corner."""
    if isinstance(source, (str, Path)):
        with Path(source).open(encoding="utf-8-sig", newline="") as stream:
            modules = tuple(map(_module, csv.DictReader(stream)))
    else:
        modules = tuple(map(_module, source))
    require(len({module.id for module in modules}) == len(modules), "duplicate module ID")
    return modules


@dataclass(frozen=True, slots=True)
class _Block:
    id: str
    raw_left: float
    raw_right: float
    raw_bottom: float
    raw_top: float
    left: float
    right: float
    bottom: float
    top: float

    def intersects(self, a: Point3D, b: Point3D, *, physical: bool = False) -> bool:
        """An orthogonal segment may touch or follow the selected boundary."""
        if physical:
            left, right, bottom, top = self.raw_left, self.raw_right, self.raw_bottom, self.raw_top
        else:
            left, right, bottom, top = self.left, self.right, self.bottom, self.top
        return (min(a[0], b[0]) < right and max(a[0], b[0]) > left
                and min(a[1], b[1]) < top and max(a[1], b[1]) > bottom)


def _blocks(zones: Sequence[KeepOutZone], clearance: float, z: float) -> tuple[_Block, ...]:
    active = []
    for zone in zones:
        left, bottom = map(_number, zone.min_xy)
        right, top = map(_number, zone.max_xy)
        require(left <= right and bottom <= top, "reversed keep-out bounds")
        if zone.z_range_m is not None:
            low, high = map(_number, zone.z_range_m)
            require(low <= high, "reversed keep-out elevation range")
            if not low <= z <= high:
                continue
        require(left < right or clearance > 0, "zero keep-out width")
        require(bottom < top or clearance > 0, "zero keep-out length")
        active.append(_Block(
            zone.id, left, right, bottom, top,
            left - clearance, right + clearance, bottom - clearance, top + clearance,
        ))
    return tuple(active)


def _sample(values: list[float], slots: int) -> list[float]:
    if len(values) <= slots:
        return values
    last = len(values) - 1
    return [values[round(i * last / max(1, slots - 1))] for i in range(slots)]


def _coordinates(fixed: Iterable[float], anchors: Iterable[float], extras: Iterable[float]) -> tuple[float, ...]:
    """Preserve construction coordinates and spread spare grid lines over the roof."""
    exact = set(fixed)
    require(len(exact) <= _AXIS_LIMIT, f"more than {_AXIS_LIMIT} required construction coordinates on one axis")
    exact.update(_sample(sorted(set(anchors) - exact), _AXIS_LIMIT - len(exact)))
    candidates = []
    for value in sorted(set(extras)):
        if candidates and value - candidates[-1] <= 0.25:
            continue
        if all(abs(value - x) > 0.25 for x in exact):
            candidates.append(value)
    exact.update(_sample(candidates, _AXIS_LIMIT - len(exact)))
    return tuple(sorted(exact))


def _elevations(points: Sequence[Point3D], tolerance: float, shafts: Sequence[VerticalShaft]) -> dict[float, float]:
    """Bound the full layer span and keep both ends of even a short shaft distinct."""
    floors = {}
    terminals = set()
    for shaft in shafts:
        low, high = sorted((shaft.top_m[2], shaft.bottom_m[2]))
        require(low < high, "shaft must have a vertical span")
        floors[high] = max(low, floors.get(high, low))
        terminals.update((low, high))
    groups = []
    for z in sorted({p[2] for p in points}):
        if not groups or z - groups[-1][0] > tolerance or floors.get(z, -float("inf")) >= groups[-1][0]:
            groups.append([])
        groups[-1].append(z)
    levels = {}
    for group in groups:
        anchors = [z for z in group if z in terminals] or group
        levels.update(dict.fromkeys(group, (anchors[0] + anchors[-1]) / 2))
    return levels


def _key(a: Point3D, b: Point3D) -> _EdgeKey:
    x, y, z = a
    u, v, w = b
    first = round(x, 3), round(y, 3), round(z, 3)
    second = round(u, 3), round(v, 3), round(w, 3)
    return (first, second) if first <= second else (second, first)


@dataclass(frozen=True, slots=True)
class _Edge:
    end: Point3D
    axis: str
    key: _EdgeKey
    length: float
    crossing: CrossingPoint | None = None
    shaft: VerticalShaft | None = None


_Graph = dict[Point3D, list[_Edge]]


def _link(graph: _Graph, a: Point3D, b: Point3D, *, crossing: CrossingPoint | None = None,
          shaft: VerticalShaft | None = None) -> None:
    if shaft:
        axis = "Z"
        key = _key(shaft.top_m, shaft.bottom_m)
        length = abs(shaft.top_m[2] - shaft.bottom_m[2]) + shaft.bend_allowance_m
    else:
        require(a[2] == b[2] and (a[0] == b[0] or a[1] == b[1]), "expected a horizontal grid edge")
        axis = "X" if a[0] != b[0] else "Y"
        key = _key(a, b)
        length = abs(a[0] - b[0]) + abs(a[1] - b[1])
    graph.setdefault(a, []).append(_Edge(b, axis, key, length, crossing, shaft))
    graph.setdefault(b, []).append(_Edge(a, axis, key, length, crossing, shaft))


class _Layer:
    def __init__(self, z: float, blocks: tuple[_Block, ...], fixed: Sequence[Point3D],
                 anchors: Sequence[Point3D], extras: Sequence[Point3D]):
        self.z = z
        self.blocks = blocks
        xs = [x for block in blocks for x in (block.left, block.right)]
        ys = [y for block in blocks for y in (block.bottom, block.top)]
        self.xs = _coordinates(xs + [p[0] for p in fixed], (p[0] for p in anchors), (p[0] for p in extras))
        self.ys = _coordinates(ys + [p[1] for p in fixed], (p[1] for p in anchors), (p[1] for p in extras))

    def check(self, point: Point3D) -> None:
        require(not any(block.intersects(point, point, physical=True) for block in self.blocks),
                "route endpoint inside a keep-out")

    def _entry(self, graph: _Graph, point: Point3D) -> Point3D:
        """Only a terminal stub can traverse the clearance margin."""
        self.check(point)
        if not any(block.intersects(point, point) for block in self.blocks):
            return point

        # Overlapping envelopes can put the first clear exit on a different block.
        x, y, z = point
        candidates = set()
        for block in self.blocks:
            if block.bottom < y < block.top:
                candidates.update(((block.left, y, z), (block.right, y, z)))
            if block.left < x < block.right:
                candidates.update(((x, block.bottom, z), (x, block.top, z)))
        for exit_pt in sorted(candidates, key=lambda p: (abs(p[0] - x) + abs(p[1] - y), p)):
            if any(block.intersects(exit_pt, exit_pt) or block.intersects(point, exit_pt, physical=True)
                   for block in self.blocks):
                continue
            _link(graph, point, exit_pt)
            return exit_pt
        raise ValueError("no unobstructed exit from keep-out clearance")

    def connect(self, graph: _Graph, a: Point3D, b: Point3D) -> None:
        if a != b and not any(block.intersects(a, b) for block in self.blocks):
            _link(graph, a, b)

    def build(self, graph: _Graph) -> None:
        for a, b in _segments(self.xs, self.ys, self.z):
            self.connect(graph, a, b)

    def bridge(self, graph: _Graph, crossing: CrossingPoint) -> None:
        x, y, _ = crossing.point_m
        hits = [block for block in self.blocks if block.intersects(crossing.point_m, crossing.point_m)]
        require(len(hits) == 1 and crossing.obstacle_id in (None, hits[0].id),
                "crossing must lie in its keep-out alone")
        block = hits[0]
        # Each span passes through the crossing as a single edge, with no turn inside.
        spans = (((block.left, y, self.z), (block.right, y, self.z)),
                 ((x, block.bottom, self.z), (x, block.top, self.z)))
        for a, b in spans:
            if not any(other.intersects(a, b) for other in self.blocks if other is not block):
                _link(graph, a, b, crossing=crossing)

    def attach(self, graph: _Graph, *points: Point3D) -> None:
        """Connect each endpoint to the surrounding corners, splitting overlapping stubs."""
        points = tuple(self._entry(graph, p) for p in points)
        links = set()
        for x, y, z in points:
            if x in self.xs and y in self.ys:
                continue
            xs = _cell(self.xs, x, [p[0] for p in points])
            ys = _cell(self.ys, y, [p[1] for p in points])
            links.update(_segments(xs, ys, z))
        for a, b in sorted(links):
            if a[0] in self.xs and b[0] in self.xs and a[1] in self.ys and b[1] in self.ys:
                continue
            self.connect(graph, a, b)


def _segments(xs: Sequence[float], ys: Sequence[float], z: float) -> Iterable[_EdgeKey]:
    for (x, u), y in product(pairwise(xs), ys):
        yield (x, y, z), (u, y, z)
    for x, (y, v) in product(xs, pairwise(ys)):
        yield (x, y, z), (x, v, z)


def _cell(lines: tuple[float, ...], value: float, endpoints: list[float]) -> list[float]:
    i = bisect_left(lines, value)
    if i < len(lines) and lines[i] == value:
        return [value]
    low = lines[i - 1] if i else min(endpoints)
    high = lines[i] if i < len(lines) else max(endpoints)
    return sorted({low, high, *(v for v in endpoints if low <= v <= high)})


_State = tuple[Point3D, str | None]


def _turn(incoming: str | None, outgoing: str) -> bool:
    return (incoming, outgoing) in (("X", "Y"), ("Y", "X"))


def _search(graph: _Graph, stubs: _Graph, start: Point3D, end: Point3D, used: Collection[_EdgeKey],
            discount: float, bend: float) -> list[_Edge]:
    # A shaft preserves XY. Even a fully shared route must pay this much in plan.
    factor = 1 - discount if used else 1.0

    def remaining(p: Point3D) -> float:
        return factor * (abs(end[0] - p[0]) + abs(end[1] - p[1]))

    serial = count()
    initial: _State = (start, None)
    queue = [(remaining(start), 0.0, next(serial), initial)]
    costs = {initial: 0.0}
    previous: dict[_State, tuple[_State, _Edge]] = {}
    while queue:
        _, negative_cost, _, state = heappop(queue)
        cost = -negative_cost
        if cost != costs[state]:
            continue
        node, incoming = state
        if node == end:
            result = []
            while state != initial:
                state, edge = previous[state]
                result.append(edge)
            return result[::-1]
        parent = previous[state][0][0] if state in previous else None
        for edge in graph.get(node, []) + stubs.get(node, []):
            # Returning along a discounted shaft cannot substitute for a horizontal bend.
            if edge.end == parent:
                continue
            length = edge.length + (edge.crossing.extra_length_m if edge.crossing else 0)
            step = length * factor if edge.key in used else length
            candidate = cost + step + bend * _turn(incoming, edge.axis)
            target = (edge.end, edge.axis)
            if candidate < costs.get(target, float("inf")):
                costs[target] = candidate
                previous[target] = state, edge
                heappush(queue, (candidate + remaining(edge.end), -candidate, next(serial), target))
    raise ValueError("no unobstructed route between endpoints")


def _between(a: Point3D, middle: Point3D, b: Point3D) -> bool:
    return all(min(u, w) <= v <= max(u, w) for u, v, w in zip(a, middle, b))


def _result(start: Point3D, edges: list[_Edge], bend: float, source: str, target: str, kind: str) -> RoutedPath:
    points = [start]
    incoming = None
    turns = 0
    for edge in edges:
        turns += _turn(incoming, edge.axis)
        if incoming == edge.axis and _between(points[-2], points[-1], edge.end):
            points[-1] = edge.end
        else:
            points.append(edge.end)
        incoming = edge.axis
    horizontal = fsum(e.length for e in edges if not e.shaft)
    vertical = fsum(e.length for e in edges if e.shaft)
    extra = fsum(e.crossing.extra_length_m for e in edges if e.crossing)
    return RoutedPath(
        source, target, kind, tuple(points), horizontal + vertical + extra + turns * bend,
        horizontal, vertical, turns, tuple(e.key for e in edges),
        tuple(e.crossing.id for e in edges if e.crossing),
        tuple(e.shaft.id for e in edges if e.shaft),
    )


def _by_layer(points: Sequence[Point3D], levels: Mapping[float, float]) -> dict[float, list[Point3D]]:
    groups = defaultdict(list)
    for point in points:
        groups[levels[point[2]]].append(point)
    return groups


class RoutableNetwork3D:
    """Reusable grids with a maximum layer span of min(2 m, max_roof_step_m).

    Shaft landings, bridges and clearance lines take priority over tray anchors
    and module coordinates. A grid allows 80 construction lines per axis.
    """

    def __init__(
        self, keep_outs: Sequence[KeepOutZone] = (), crossings: Sequence[CrossingPoint] = (),
        shafts: Sequence[VerticalShaft] = (), tray_anchors: Sequence[Point3D] = (),
        extra_points: Sequence[Point3D] = (), *, clearance_m: float = 0.25,
        bend_allowance_m: float = 0.35, shared_tray_discount: float = 0.35, max_roof_step_m: float = 4.5,
    ):
        self._clearance = _number(clearance_m)
        self._bend = _number(bend_allowance_m)
        self._discount = _number(shared_tray_discount)
        self._tolerance = min(2.0, _number(max_roof_step_m))
        require(min(self._clearance, self._bend, self._tolerance) >= 0, "negative distance or allowance")
        require(0 <= self._discount <= 1, "invalid tray discount")
        self._zones = tuple(keep_outs)
        for group in (self._zones, crossings, shafts):
            ids = {item.id.strip() for item in group}
            require(len(ids) == len(group) and "" not in ids, "missing or duplicate routing ID")
        anchors = [_point(p) for p in tray_anchors]
        fixed = []
        for crossing in crossings:
            require(_number(crossing.extra_length_m) >= 0, "negative crossing allowance")
            fixed.append(_point(crossing.point_m))
        for shaft in shafts:
            require(_number(shaft.bend_allowance_m) >= 0, "negative shaft allowance")
            require(shaft.top_m[:2] == shaft.bottom_m[:2], "vertical shaft must preserve XY")
            fixed.extend((_point(shaft.top_m), _point(shaft.bottom_m)))
        extras = [_point(p) for p in extra_points]
        self._levels = _elevations(fixed + anchors + extras, self._tolerance, shafts)
        required, trays, samples = (_by_layer(points, self._levels) for points in (fixed, anchors, extras))
        self._graph: _Graph = {}
        self._layers = {}
        for z in sorted(set(self._levels.values())):
            blocks = _blocks(self._zones, self._clearance, z)
            self._layers[z] = _Layer(z, blocks, required[z], trays[z], samples[z])
            self._layers[z].build(self._graph)
        for crossing in crossings:
            self._layers[self._levels[crossing.point_m[2]]].bridge(self._graph, crossing)
        self._components = {z: {z} for z in self._layers}
        for shaft in shafts:
            self._add_shaft(shaft)

    def _add_shaft(self, shaft: VerticalShaft) -> None:
        top = self._snap(shaft.top_m)
        bottom = self._snap(shaft.bottom_m)
        require(top[2] != bottom[2], "shaft endpoints must serve separate layers")
        self._layers[top[2]].attach(self._graph, top)
        self._layers[bottom[2]].attach(self._graph, bottom)
        _link(self._graph, top, bottom, shaft=shaft)
        joined = self._components[top[2]] | self._components[bottom[2]]
        for z in joined:
            self._components[z] = joined

    def _snap(self, point: Point3D, error: str = "unserved elevation layer") -> Point3D:
        x, y, z = point
        if z in self._levels:
            return x, y, self._levels[z]
        layer = min(self._layers, key=lambda level: abs(level - z))
        require(abs(z - layer) <= self._tolerance, error)
        return x, y, layer

    def segment_blocked(self, a: Point3D, b: Point3D) -> bool:
        """Clip a straight lead to physical keep-outs, allowing contact along XY boundaries."""
        for zone in self._zones:
            start, stop = 0.0, 1.0
            bounds = (*zip(zone.min_xy, zone.max_xy), zone.z_range_m)
            # Clip the inclusive elevation range first, then the open XY interior.
            for axis in (2, 0, 1):
                if bounds[axis] is None:
                    continue
                low, high = map(_number, bounds[axis])
                origin, delta = a[axis], b[axis] - a[axis]
                if delta == 0:
                    if low < origin < high or (axis == 2 and low <= origin <= high):
                        continue
                    break
                enter, leave = sorted(((low - origin) / delta, (high - origin) / delta))
                if axis != 2 and (enter >= stop or leave <= start):
                    break
                start, stop = max(start, enter), min(stop, leave)
                if start > stop:
                    break
            else:
                return True
        return False

    def route_path(
        self, start_m: Point3D, end_m: Point3D, *, source_id: str, target_id: str,
        kind: str, used_edges: Collection[_EdgeKey] | None = None,
    ) -> RoutedPath:
        """Snap to roof elevations and discount shared edges only during search.

        With no declared grid, the endpoints define a single roof. Vertical
        metres include shaft allowances. Installed risers use the actual drops.
        """
        start, end = _point(start_m), _point(end_m)
        stubs: _Graph = {}
        if not self._layers:
            require(abs(start[2] - end[2]) <= self._tolerance, _DROP_ERROR)
            z = (start[2] + end[2]) / 2
            start, end = (*start[:2], z), (*end[:2], z)
            layer = _Layer(z, _blocks(self._zones, self._clearance, z), [], [], [start, end])
            layer.build(stubs)
            layer.attach(stubs, start, end)
        else:
            different_levels = abs(start[2] - end[2]) > self._tolerance
            error = _DROP_ERROR if different_levels else "unserved elevation layer"
            start, end = self._snap(start, error), self._snap(end, error)
            if start[2] == end[2]:
                require(not different_levels, _DROP_ERROR)
                self._layers[start[2]].attach(stubs, start, end)
            else:
                require(end[2] in self._components[start[2]], _DROP_ERROR)
                self._layers[start[2]].attach(stubs, start)
                self._layers[end[2]].attach(stubs, end)
        edges = _search(self._graph, stubs, start, end, used_edges or (), self._discount, self._bend)
        return _result(start, edges, self._bend, source_id, target_id, kind)


def shared_tray_summary(paths: Sequence[RoutedPath]) -> dict[str, object]:
    """Measure installed spans once. Sharing ratio is the fraction of horizontal tray saved."""
    circuits: dict[_EdgeKey, list[str]] = defaultdict(list)
    for path in paths:
        for key in set(path.edge_keys):
            if key[0] != key[1]:
                circuits[key].append(path.kind)

    segments = []
    horizontal = []
    risers = []
    separate = []
    for (start, end), kinds in sorted(circuits.items()):
        length = fsum(abs(a - b) for a, b in zip(start, end))
        if start[2] == end[2]:
            horizontal.append(length)
            separate.append(length * len(kinds))
        else:
            risers.append(length)
        segments.append(dict(start_m=start, end_m=end, length_m=length,
                             circuit_count=len(kinds), kinds=sorted(set(kinds))))
    tray = fsum(horizontal)
    total = fsum(separate)
    return {
        "shared_tray_m": tray,
        "vertical_riser_m": fsum(risers),
        "total_circuit_one_way_m": fsum(path.one_way_m for path in paths),
        "tray_sharing_ratio": 1 - tray / total if total else 0.0,
        "max_circuits_in_tray": max(map(len, circuits.values()), default=0),
        "crossing_ids_used": sorted({name for path in paths for name in path.uses_crossing_ids}),
        "shaft_ids_used": sorted({name for path in paths for name in path.uses_shaft_ids}),
        "tray_segments": segments,
    }
