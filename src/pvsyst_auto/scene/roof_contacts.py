"""Intersection of authored roof rectangles and obstacle meshes in metres."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import ceil, dist, floor

from pvsyst_auto.scene.geometry import cross as _cross, subtract as _sub

# Keep contact at the native writer's millimetre scale. No thickness or setback
# is inferred for a module; this is an audit of its reference plane.
_CONTACT_M = 0.001
_EPS = 1e-9


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _unit(vector):
    length = dist(vector, (0, 0, 0))
    return tuple(x / length for x in vector)


def _frame(quad):
    origin, right, _, high = quad
    x, y = _unit(_sub(right, origin)), _unit(_sub(high, origin))
    return origin, (x, y, _cross(x, y))


def _local(point, frame):
    origin, axes = frame
    offset = _sub(point, origin)
    return tuple(_dot(offset, axis) for axis in axes)


def _clip(poly, axis, limit, side):
    if not poly:
        return []
    previous = poly[-1]
    previous_d = side * (previous[axis] - limit)
    output = []
    for current in poly:
        current_d = side * (current[axis] - limit)
        if (current_d < 0) != (previous_d < 0):
            fraction = previous_d / (previous_d - current_d)
            output.append(tuple(a + fraction * (b - a) for a, b in zip(previous, current)))
        if current_d >= 0:
            output.append(current)
        previous, previous_d = current, current_d
    return output


def _clip_xy(poly, x0, x1, y0, y1):
    for axis, bound, direction in ((0, x0, 1), (0, x1, -1), (1, y0, 1), (1, y1, -1)):
        poly = _clip(poly, axis, bound, direction)
    return poly


def _section(triangle):
    return _clip(_clip(triangle, 2, -_CONTACT_M, 1), 2, _CONTACT_M, -1)


def _bounds_overlap(points_a, points_b):
    return all(min(max(a), max(b)) >= max(min(a), min(b)) - _CONTACT_M
               for a, b in zip(zip(*points_a), zip(*points_b)))


def rectangles_interfere(first, second):
    """Check physical intersection of two rectangular table interiors, in 3D."""
    if not _bounds_overlap(first, second):
        return False
    # Check the interior of both rectangles so shared edges remain valid.
    frame = _frame(first)
    width, length = dist(first[0], first[1]), dist(first[0], first[3])
    _, (u, v, _) = _frame(second)
    inset = tuple(tuple(p[k] + _CONTACT_M * (du * u[k] + dv * v[k]) for k in range(3))
                  for p, (du, dv) in zip(second, ((1, 1), (-1, 1), (-1, -1), (1, -1))))
    points = [_local(p, frame) for p in inset]
    for a, b, c in ((0, 1, 2), (0, 2, 3)):
        band = _section([points[a], points[b], points[c]])
        if _clip_xy(band, _CONTACT_M, width - _CONTACT_M, _CONTACT_M, length - _CONTACT_M):
            return True
    return False


def _closed(triangles):
    edges = Counter(tuple(sorted(pair)) for a, b, c in triangles for pair in ((a, b), (a, c), (b, c)))
    return bool(edges) and all(count == 2 for count in edges.values())


def _spans(low, high, size, step, count):
    first = max(0, ceil((low - size - _EPS) / step))
    last = min(count - 1, floor((high + _EPS) / step))
    return range(first, last + 1)


def _ray_z(triangle, x, y):
    """Height where a ray along the local module normal crosses a triangle."""
    a, b, c = triangle
    u, v = _sub(b, a), _sub(c, a)
    det = u[0] * v[1] - u[1] * v[0]
    if abs(det) <= _EPS:
        return None
    t = ((x - a[0]) * v[1] - (y - a[1]) * v[0]) / det
    s = (u[0] * (y - a[1]) - u[1] * (x - a[0])) / det
    if t >= -_EPS and s >= -_EPS and t + s <= 1 + _EPS:
        return a[2] + t * u[2] + s * v[2]
    return None


def _table_obstacle_contacts(table, obstacle, *, closed):
    quad = table.corner_points_enu()
    if not _bounds_overlap(quad, obstacle.vertices):
        return {}
    frame = _frame(quad)
    vertices = [_local(point, frame) for point in obstacle.vertices]
    across, along = table.module_width_m, table.module_length_m
    if table.module_orientation == "landscape":
        across, along = along, across
    x_step, y_step = across + table.column_spacing_m, along + table.row_spacing_m
    intersections, crossings = {}, defaultdict(list)
    for face in obstacle.triangles:
        triangle = [vertices[i] for i in face]
        band = _section(triangle)
        polygon = triangle if closed else band
        if not polygon:
            continue
        xs, ys, _ = zip(*polygon)
        cols = _spans(min(xs), max(xs), across, x_step, table.module_columns)
        rows = _spans(min(ys), max(ys), along, y_step, table.module_rows)
        for row in rows:
            y = row * y_step
            for col in cols:
                x = col * x_step
                cell = (row + 1, col + 1)
                if cell in intersections:
                    continue
                if _clip_xy(band, x, x + across, y, y + along):
                    intersections[cell] = "mesh_surface_contact"
                elif closed:
                    # A small deterministic offset avoids common shared mesh
                    # edges without changing cells or the contact calculation.
                    z = _ray_z(triangle, x + across * 0.5000037, y + along * 0.4999973)
                    if z is not None and z > _CONTACT_M:
                        crossings[cell].append(z)
    for cell, heights in crossings.items():
        previous = float("-inf")
        count = 0
        for z in sorted(heights):
            if z - previous > _EPS:
                count += 1
                previous = z
        if cell not in intersections and count % 2:
            intersections[cell] = "inside_closed_mesh"
    return intersections


def roof_obstacle_contacts(scene):
    """Return module-plane contacts keyed by authored table name, row and column."""
    contacts = defaultdict(list)
    proxies = []
    open_meshes = []
    for obstacle in scene.obstacles:
        closed = _closed(obstacle.triangles)
        if not closed:
            open_meshes.append(obstacle.name)
        if obstacle.kind == "tree":
            proxies.append(obstacle.name)
        for table in scene.tables:
            for (row, col), kind in _table_obstacle_contacts(table, obstacle, closed=closed).items():
                contacts[(table.name, row, col)].append({"obstacle": obstacle.name, "kind": kind,
                                                        "geometry": "tree_proxy" if obstacle.kind == "tree" else "authored_mesh"})
    return contacts, {"contact_tolerance_m": _CONTACT_M, "open_mesh_surface_only": open_meshes,
                      "tree_proxy_obstacles": proxies}
