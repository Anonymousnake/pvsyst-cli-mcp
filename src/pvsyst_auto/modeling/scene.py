"""Resolve detailed tables, site geometry and far shading from the physical circuits."""

from collections import defaultdict
from dataclasses import dataclass, replace
import math

from .. import domain
from ..domain import require
from .effects import resolve_effects
from .electrical import _fields, _number
from .ground import _check_edges, _fits
from .roof import _Frame, _ring
from .storage import battery_matches, resolve_storage
from .wiring import Circuit, array_wiring, checked_circuits, dome_faces, physical_inverters


def _native(point):
    """ENU to PVsyst west/south/up, also its own inverse."""
    east, north, up = point
    return -east, -north, up


def _frame(origin, azimuth):
    angle = math.radians(azimuth)
    return _Frame(*(origin or (0, 0)), math.cos(angle), math.sin(angle))


def _horizon(source):
    if not isinstance(source, domain.HorizonDEM):
        return source
    from ..native.kernel import extract_dem_horizon_360_rs

    points, used = extract_dem_horizon_360_rs(
        source.points_m, *source.origin_m, n_sectors=source.sectors, min_radius_m=source.min_radius_m,
        max_radius_m=source.max_radius_m, earth_curvature=source.earth_curvature, pvsyst_frame=False,
    )
    require(used > 0, "DEM has no valid distant points within the horizon radii")
    return domain.HorizonProfile("Custom Horizon", tuple((round(a, 1), round(h, 1)) for a, h in points))


def _prism(key, base, height):
    vertices = base + tuple((x, y, z + height) for x, y, z in base)
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7)]
    for i in range(4):
        j = (i + 1) % 4
        faces.extend(((i, j, j + 4), (i, j + 4, i + 4)))
    return domain.Mesh(key, tuple(map(_native, vertices)), tuple(faces))


def _obstacle(obj):
    if isinstance(obj, domain.Building):
        x, y, z = obj.origin_m
        frame = _frame((x, y), obj.rotation_deg)
        w, d = obj.length_m, obj.width_m
        base = tuple(frame.world(a, b, z) for a, b in ((0, 0), (w, 0), (w, d), (0, d)))
        return _prism(obj.id, base, obj.height_m)
    if isinstance(obj, domain.Wall):
        x, y, z = obj.start_m
        u, v, h = obj.end_m
        span = math.hypot(u - x, v - y)
        require(span > 0, f"{obj.id}: a wall needs horizontal extent")
        scale = obj.thickness_m / (2 * span)
        dx, dy = (y - v) * scale, (u - x) * scale
        base = ((x - dx, y - dy, z), (u - dx, v - dy, h), (u + dx, v + dy, h), (x + dx, y + dy, z))
        return _prism(obj.id, base, obj.height_m)
    if isinstance(obj, domain.Tree):
        return replace(obj, origin_m=_native(obj.origin_m))
    return replace(obj, vertices_m=tuple(map(_native, obj.vertices_m)))


def _boundary(g, field):
    w, d = field.width_m, field.depth_m
    return _ring(g.boundary) if g.boundary else ((0, 0), (w, 0), (w, d), (0, d))


def _height(mount, field, distance):
    if mount.mounting == "flush":
        return field.elevation_m + distance * math.tan(math.radians(field.tilt_deg))
    return field.elevation_m


def _outward(boundary):
    area = math.fsum(a[0] * b[1] - b[0] * a[1] for a, b in zip(boundary, boundary[1:] + boundary[:1]))
    return 1.0 if area >= 0 else -1.0


def _perimeter(g, field, mount):
    boundary = _boundary(g, field)
    eave = min(y for _, y in boundary)
    frame = _frame(g.origin_m, field.azimuth_deg)
    points = tuple(frame.world(x, y, _height(mount, field, y - eave)) for x, y in boundary)
    return tuple(zip(points, points[1:] + points[:1])), _outward(boundary)


def _offset_edge(a, b, sign, distance):
    dx, dy = b[0] - a[0], b[1] - a[1]
    span = math.hypot(dx, dy)
    if span <= 0:
        return a, b
    nx, ny = sign * dy / span * distance, -sign * dx / span * distance
    return (a[0] + nx, a[1] + ny, a[2]), (b[0] + nx, b[1] + ny, b[2])


def _overlap(start, end, edge):
    """Interval occupied by a coincident 3D segment, including split ridge edges."""
    axis = max(range(3), key=lambda i: abs(end[i] - start[i]))
    positions = []
    for point in edge:
        t = (point[axis] - start[axis]) / (end[axis] - start[axis])
        if math.dist(point, _along(start, end, t)) > 1e-6:
            return None
        positions.append(t)
    low, high = max(0, min(positions)), min(1, max(positions))
    return (low, high) if (high - low) * math.dist(start, end) > 1e-6 else None


def _along(start, end, t):
    return tuple(a + (b - a) * t for a, b in zip(start, end))


def _outer_edges(perimeters, key):
    for a, b in perimeters[key]:
        shared = [_overlap(a, b, edge) for other, edges in perimeters.items() if other != key for edge in edges]
        left = 0
        for low, high in sorted(filter(None, shared)) + [(1, 1)]:
            if (low - left) * math.dist(a, b) > 1e-6:
                yield _along(a, b, left), _along(a, b, low)
            left = max(left, high)


def _obstacles(design, fields, mounts):
    objects = design.features.obstacles
    yield from map(_obstacle, objects)
    if not any(m.parapet_height_m for m in mounts.values()):
        return
    walls = [(w.start_m, w.end_m) for w in objects if isinstance(w, domain.Wall)]
    perimeters = {}
    signs = {}
    for g, f in zip(design.geometry, fields, strict=True):
        perimeters[g.plane_id], signs[g.plane_id] = _perimeter(g, f, mounts[g.plane_id])
    for key, mount in mounts.items():
        if mount.parapet_height_m:
            offset = mount.parapet_thickness_m / 2 + 0.05
            for index, (a, b) in enumerate(_outer_edges(perimeters, key), 1):
                require(not any(_overlap(a, b, wall) for wall in walls), f"{key}: duplicate wall and parapet")
                start, end = _offset_edge(a, b, signs[key], offset)
                yield _obstacle(domain.Wall(f"{key}:parapet:{index}", start, end, mount.parapet_height_m,
                                            mount.parapet_thickness_m))


def _bifacial(circuit, mount, field, features, orientation):
    spec = circuit.bifacial or features.bifacial
    if spec is None or not spec.enabled:
        return None
    require(not mount.dome, "Dome does not support 2D bifacial shading")
    pan = circuit.module
    native = _fields(pan)
    flags = native.get("flags", ())
    require(len(flags) == 1 and int(flags[0].removeprefix("$"), 16) & 0x00800000,
            f"{pan.model}: missing bifacial PAN flag 0x00800000")
    declared = _number(native, "BifacialityFactor", optional=True)
    factor = spec.bifaciality_factor if spec.bifaciality_factor is not None else declared
    require(factor is not None and 0 < factor <= 1
            and (declared is None or math.isclose(declared, factor, rel_tol=0, abs_tol=1e-6)),
            f"{pan.model}: missing or conflicting PAN bifaciality factor")
    albedo = spec.ground_albedo if spec.ground_albedo is not None else features.losses.albedo
    require(not isinstance(albedo, tuple), "supply scalar bifacial ground_albedo with monthly project albedo")
    height = spec.height_above_ground_m
    if height is None:
        height = mount.tracking.axis_height_m if mount.tracking else field.elevation_m
        if height == 0:
            height = 1.0
    model = "Trackers2D" if mount.tracking else "Sheds2D"
    return domain.ResolvedBifacial(orientation, model, "RegularSheds", factor, albedo,
                                   spec.rear_shading_factor, spec.mismatch_loss_factor, height)


def panel_dimensions(module):
    native = _fields(module)
    size = _number(native, "LargApp"), _number(native, "LongApp")
    require(min(size) > 0, f"{module.model}: invalid PAN dimensions")
    return size


def _chord(g, mount, length, rows):
    depth = rows * length + (rows - 1) * mount.spacing_y_m
    tracking = mount.tracking
    if tracking:
        depth += tracking.central_gap_m
        require(g.pitch_m >= depth, "tracker pitch below rotating chord")
        slope = math.radians(tracking.pitch_slope_deg)
        sweep = max(abs(math.radians(angle) - slope) for angle in (tracking.min_phi_deg, tracking.max_phi_deg))
        drop = depth * math.sin(min(math.pi / 2, sweep)) / (2 * math.cos(slope))
        require(tracking.axis_height_m > drop, "tracker rotation envelope hits ground")
        return depth, depth
    projected = depth * math.cos(math.radians(g.tilt_deg))
    if mount.dome:
        projected = 2 * projected + mount.dome.top_spacing_m
    return depth, projected


@dataclass(frozen=True, slots=True)
class _Rack:
    circuit: Circuit
    rows: int
    columns: int
    width: float
    depth: float
    footprint: float
    copies: int


_MIN_TABLE_GAP_M = 0.02


def _row_capacity(span, width, gap):
    """Allow a gap between adjacent items, with no gap at either end."""
    return math.floor((span + gap + 1e-7) / (width + gap))


def rack_sizes(g, mount, circuits, width, depth, family):
    """Keep module dimensions on the PAN. All orientation and gaps are applied per table."""
    rows = g.module_rows or 1
    racks = []
    pitch = g.pitch_m
    if mount.tracking:
        width, depth = depth, width
    span, run = width - 2 * g.setback_m, depth - 2 * g.setback_m
    for c in circuits:
        cell, length = panel_dimensions(c.module)
        if mount.orientation == "landscape":
            cell, length = length, cell
        chord, footprint = _chord(g, mount, length, rows)
        minimum = footprint + (0.5 if family == "fixed_ground" else 0)
        if mount.mounting == "flush":
            minimum = footprint + mount.spacing_y_m * math.cos(math.radians(g.tilt_deg))
        if g.pitch_m is None:
            pitch = max(pitch or 0, minimum)
        faces = 2 if mount.dome and c.face is None else 1
        units, remainder = divmod(c.module_count, faces * rows)
        require(not remainder, f"{c.id}: incomplete module rows or Dome pair")
        columns = g.table_columns
        if columns is None:
            columns = 1 if g.exclusions or g.boundary else table_columns(
                units, span, cell, run, footprint, pitch, mount.spacing_x_m)
        count, remainder = divmod(units, columns)
        require(not remainder, f"{c.id}: incomplete {columns} x {rows} table")
        across = columns * cell + (columns - 1) * mount.spacing_x_m
        if (mount.mounting == "flush" and g.pitch_m is None and mount.spacing_y_m == 0
                and count > 1):
            per_row = max(1, _row_capacity(span, across, mount.spacing_x_m or _MIN_TABLE_GAP_M))
            band_count = math.ceil(count / per_row)
            spaced = footprint + _MIN_TABLE_GAP_M * math.cos(math.radians(g.tilt_deg))
            if band_count <= 1 or footprint + (band_count - 1) * spaced <= run + 1e-7:
                pitch = max(pitch or 0, spaced)
        racks.append(_Rack(c, rows, columns, across, chord, footprint, count))
    return tuple(racks), pitch


def table_columns(units, span, cell, depth, projected, pitch, spacing_x_m=0.0):
    """Choose the widest complete table that fits, including side-by-side clearance."""
    available = _row_capacity(span, cell, spacing_x_m)
    bands = 1 + math.floor((depth - projected + 1e-7) / max(projected, pitch))
    if available <= 0 or bands <= 0:
        return 1
    best = (False, False, 1)
    for divisor in range(1, min(available, math.isqrt(units)) + 1):
        if units % divisor:
            continue
        for columns in (units // divisor, divisor):
            if columns > available:
                continue
            width = columns * cell + (columns - 1) * spacing_x_m
            per_row = _row_capacity(span, width, spacing_x_m or _MIN_TABLE_GAP_M)
            count = units // columns
            # Keep the nominal grouping for capacity diagnostics if no spaced layout fits.
            fits = count <= bands * per_row
            nominal = count <= bands * (available // columns)
            best = max(best, (fits, nominal, columns))
    return best[2]


def _bindings(racks, mount, field, features, arrays, bifacial):
    """A Dome keeps its paired orientation numbers, including explicit per-face wiring."""
    first = 1 + max((max(a.orientation_ids) for a in arrays), default=0)
    bindings = {}
    orientations = {}
    for rack in racks:
        c = rack.circuit
        rear = _bifacial(c, mount, field, features, first)
        strings = c.strings
        if mount.dome:
            ids = (first, first + 1) if not c.face else (first + (c.face == "back"),)
            if not c.face:
                front, back = dome_faces(c, mount.dome)
                strings = front + back
        else:
            # Equal fixed orientations can share a record. A different rear model or
            # tracker chord needs its own native parameters even at identical angles.
            key = rear, rack.depth if rear or mount.tracking else None
            if key not in orientations:
                orientation = first + len(orientations)
                orientations[key] = orientation
                if rear:
                    bifacial.append(replace(rear, orientation_id=orientation))
            ids = (orientations[key],)
        devices = tuple(dict.fromkeys(s.inverter_id for s in strings))
        binding = domain.ArrayBinding(c.id, len(arrays) + 1, c.plane_id, c.module.model, c.inverter.model,
                                      tuple(s.string_id for s in strings), devices, ids)
        arrays.append(binding)
        bindings[c.id] = ids
    return bindings


def _bays(racks, ids):
    faces = {"front": [], "back": []}
    for rack in racks:
        orientations = ids[rack.circuit.id]
        if rack.circuit.face:
            faces[rack.circuit.face].extend([(rack, orientations[0])] * rack.copies)
        else:
            for _ in range(rack.copies):
                yield tuple((rack, key) for key in orientations)
    require(len(faces["front"]) == len(faces["back"]), "Dome needs matching front and back tables")
    for front, back in zip(faces["front"], faces["back"]):
        # With a shared low-edge origin each face reconstructs the ridge from its own slope length.
        require(math.isclose(front[0].depth, back[0].depth, rel_tol=0, abs_tol=1e-6),
                "Dome slopes must meet at the same ridge height")
        yield front, back


def _fits_site(bounds, boundary, cutouts, g):
    return _fits(bounds, boundary, inside=True, setback=g.setback_m) and all(
        _fits(bounds, ring, inside=False, setback=g.clearance_m) for ring in cutouts)


def _pack_positions(g, mount, field, bays, table_gap_x):
    rings = (_boundary(g, field), *map(_ring, g.exclusions))
    for ring in rings:
        _check_edges(ring)
    if mount.tracking:
        rings = tuple(tuple((y, x) for x, y in ring) for ring in rings)
    boundary, *holes = rings
    xs, ys = zip(*boundary)
    left, right = min(xs) + g.setback_m, max(xs) - g.setback_m
    bottom, top = min(ys) + g.setback_m, max(ys) - g.setback_m
    x, y = left, bottom
    occupied = 0
    for bay in bays:
        width = max(rack.width for rack, _ in bay)
        depth = max(rack.footprint for rack, _ in bay)
        while True:
            require(width <= right - left + 1e-7 and y + depth <= top + 1e-7,
                    f"{g.plane_id}: insufficient space for {bay[0][0].circuit.id} tables")
            if x + width > right + 1e-7:
                pitch = field.pitch_m if field.pitch_m else depth
                require(pitch >= occupied - 1e-7, f"{g.plane_id}: pitch below table footprint")
                x, y, occupied = left, y + pitch, 0
                continue
            bounds = ((x, x + width), (y, y + depth))
            if _fits_site(bounds, boundary, holes, g):
                break
            x += width + table_gap_x
        yield bay, x, y, width, depth, min(ys)
        x += width + table_gap_x
        occupied = max(occupied, depth)


def _positions(g, mount, field, bays):
    """Pack complete bays on one local grid, reserving the full two-face or swept footprint."""
    items = tuple(bays)
    if mount.spacing_x_m == 0 and len(items) > 1:
        try:
            return tuple(_pack_positions(g, mount, field, items, _MIN_TABLE_GAP_M))
        except ValueError:
            # A cutout may require the original grid, but no two bays may share a row on it.
            positions = tuple(_pack_positions(g, mount, field, items, 0.0))
            if len({y for _, _, y, *_ in positions}) != len(positions):
                raise
            return positions
    return tuple(_pack_positions(g, mount, field, items, mount.spacing_x_m))


def _rectangle(frame, x, y, width, depth, low, high):
    points = tuple(frame.world(a, b, 0)[:2] for a, b in (
        (x, y), (x + width, y), (x + width, y + depth), (x, y + depth)))
    return points, low, high


def _overlaps(first, second):
    a, bottom, top = first
    b, low, high = second
    if top < low - 1e-7 or high < bottom - 1e-7:
        return False
    for polygon in (a, b):
        for x, y in (polygon[1], polygon[3]):
            dx, dy = x - polygon[0][0], y - polygon[0][1]
            tolerance = 1e-7 * math.hypot(dx, dy)
            left = [u * dx + v * dy for u, v in a]
            right = [u * dx + v * dy for u, v in b]
            if max(left) <= min(right) + tolerance or max(right) <= min(left) + tolerance:
                return False
    return True


def _place(g, field, mount, bays, prior):
    tracking = mount.tracking
    frame = _frame(g.origin_m, field.azimuth_deg)
    envelopes = []
    for bay, x, y, width, depth, eave in _positions(g, mount, field, bays):
        if tracking:
            centre = y + depth / 2
            z = field.elevation_m + tracking.axis_height_m + (centre - eave) * math.tan(
                math.radians(tracking.pitch_slope_deg))
            # TypeOrigine=2 starts at the axis endpoint and extends along native +Y.
            point = frame.world(centre, x + width, z)
            sweep = depth / 2 * math.sin(math.radians(max(-tracking.min_phi_deg, tracking.max_phi_deg)))
            envelope = _rectangle(frame, y, x, depth, width, z - sweep, z + sweep)
        else:
            z = _height(mount, field, y - eave)
            # TypeOrigine=1 spans [-width, 0] in native X. A Dome is centred on its front edge.
            point = frame.world(x + width / 2 if mount.dome else x, y, z)
            rise = max(r.depth for r, _ in bay) * math.sin(math.radians(g.tilt_deg))
            envelope = _rectangle(frame, x, y, width, depth, z, z + rise)
        require(not any(_overlaps(envelope, other) for other in prior), f"{g.plane_id}: overlapping tables")
        envelopes.append(envelope)
        for rack, orientation in bay:
            yield domain.TablePlacement(rack.circuit.id, orientation, _native(point), rack.rows, rack.columns,
                                        rack.width, rack.depth)
    prior.extend(envelopes)


def _wired_design(design, circuits):
    """Supply the actual strings for each cable owner, including co-located arrays."""
    arrays = design.features.subarrays
    if not arrays or all(a.wiring.topology for a in arrays):
        return design
    resolved = []
    for array, circuit in zip(arrays, circuits, strict=True):
        topology = array.wiring.topology or domain.Topology(array.id, circuit.strings)
        resolved.append(replace(array, wiring=array_wiring(array, topology)))
    return replace(design, wiring=replace(design.wiring, topology=None),
                   features=replace(design.features, subarrays=tuple(resolved)))


def _sharing(arrays):
    """Use the lowest logical ID in each connected set of inverter owners."""
    owners = defaultdict(set)
    for array in arrays:
        for device in array.inverter_ids:
            owners[device].add(array.native_id)
    peers = {a.native_id: set().union(*(owners[key] for key in a.inverter_ids)) for a in arrays}
    leaders = {}
    for array in arrays:
        key = array.native_id
        if key not in leaders and len(peers[key]) > 1:
            pending = [key]
            while pending:
                member = pending.pop()
                if member not in leaders:
                    leaders[member] = key
                    pending.extend(peers[member])
    return tuple(replace(a, power_sharing_id=leaders[a.native_id]) if a.native_id in leaders else a for a in arrays)


def _storage(design, components, load, ledger):
    spec = design.features.storage
    if spec is None:
        return None
    batteries = [c for c in components if c.kind == "BTR"]
    if ledger and spec.battery:
        for doc in ledger.documents:
            if doc.display_name.lower().endswith(".btr") and spec.battery.source_id in (doc.logical_id, doc.display_name):
                spec = replace(spec, battery=domain.ComponentRef("BTR", doc.sha256))
                break
    choices = []
    for index, battery in enumerate(batteries, 1):
        name = "Battery.BTR" if len(batteries) == 1 else f"Battery_{index}.BTR"
        if battery_matches(spec.battery, battery, name):
            choices.append((battery, name))
    require(len(choices) == 1, "missing or ambiguous BTR battery")
    battery, name = choices[0]
    return resolve_storage(spec, battery, load=load, battery_file=name, export_limit_kw=design.export_limit_kw)


def resolve_scene(design, fields, topology, components, *, ledger=None,
                  load: domain.LoadSeries | None = None) -> domain.ResolvedPlant:
    """Resolve all physical placements before asking the effects solver for circuit losses.

    Positions and obstacle vertices in the solved scene are native west/south/up.
    Fixed and Dome width/depth are LongShed/LargShed for one face. A tracker
    uses width along the axis (LargShed) and depth across it (LongShed, including
    the central gap). Origins are ready for DOrigine without another transform.
    """
    features = design.features
    mounts = {m.plane_id: m for m in features.mounts}
    circuits = checked_circuits(design, topology, components)
    devices = physical_inverters(circuits)
    groups = defaultdict(list)
    for circuit in circuits:
        groups[circuit.plane_id].append(circuit)
    arrays, tables, bifacial, envelopes = [], [], [], []
    for g, field in zip(design.geometry, fields, strict=True):
        mount = mounts[g.plane_id]
        require(g.origin_m is not None or g.boundary or len(fields) == 1,
                "missing plane_origin for multi-plane site")
        racks, _ = rack_sizes(g, mount, groups[g.plane_id], field.width_m, field.depth_m, design.family)
        ids = _bindings(racks, mount, field, features, arrays, bifacial)
        tables.extend(_place(g, field, mount, _bays(racks, ids), envelopes))
    effects = resolve_effects(_wired_design(design, circuits), components=components,
                              topology=topology, inverters=devices)
    return domain.ResolvedPlant(features.mounts, tuple(_obstacles(design, fields, mounts)),
                                _horizon(features.horizon), _sharing(arrays), tuple(tables), tuple(bifacial), effects,
                                storage=_storage(design, components, load, ledger))
