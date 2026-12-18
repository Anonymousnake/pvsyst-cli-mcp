"""Pure 2D/3D rooftop polygon, triangulation, parapet obstacle, and mesh-extraction primitives."""
from __future__ import annotations

import math
from typing import Any

_EPS = 1e-6


def rotate_xy(x: float, y: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return (x * c - y * s, x * s + y * c)


def signed_area_2d(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    # Translate before taking cross products; projected site grids may have
    # million-metre offsets despite a footprint only a few metres across.
    x0, y0 = pts[0]
    return 0.5 * math.fsum((a[0]-x0)*(b[1]-y0) - (b[0]-x0)*(a[1]-y0)
                           for a, b in zip(pts[1:], pts[2:]))


def ensure_ccw(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    clean: list[tuple[float, float]] = []
    for x, y in pts:
        if not clean or math.hypot(x - clean[-1][0], y - clean[-1][1]) > 1e-7:
            clean.append((float(x), float(y)))
    if len(clean) > 1 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1e-7:
        clean.pop()
    if len(clean) >= 3:
        filtered: list[tuple[float, float]] = []
        m = len(clean)
        for i in range(m):
            a, b, c = clean[(i - 1) % m], clean[i], clean[(i + 1) % m]
            abx, aby = b[0] - a[0], b[1] - a[1]
            bcx, bcy = c[0] - b[0], c[1] - b[1]
            cross = abs(abx * bcy - aby * bcx)
            dot = abx * bcx + aby * bcy
            if cross <= 1e-9 * max(1.0, math.hypot(abx, aby) * math.hypot(bcx, bcy)) and dot > 0.0:
                continue
            filtered.append(b)
        if len(filtered) >= 3:
            clean = filtered
    return clean if signed_area_2d(clean) >= 0.0 else list(reversed(clean))


def _point_in_tri_2d(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> bool:
    def _cross(o: tuple[float, float], u: tuple[float, float], v: tuple[float, float]) -> float:
        return (u[0] - o[0]) * (v[1] - o[1]) - (u[1] - o[1]) * (v[0] - o[0])

    return _cross(a, b, p) >= -1e-9 and _cross(b, c, p) >= -1e-9 and _cross(c, a, p) >= -1e-9


def triangulate_polygon_2d(poly: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Ear-clipping triangulation of a simple 2D polygon returning CCW triangle index triples."""
    pts = ensure_ccw(poly)
    from pvsyst_auto.scene._scene_geom_rust import triangulate_polygon_2d_fast

    return triangulate_polygon_2d_fast(pts)


def planar_roof_surface_mesh(
    name: str,
    poly_ccw: list[tuple[float, float]],
    *,
    eave_height_m: float,
    roof_tilt_deg: float = 0.0,
) -> dict[str, Any]:
    """Emit a strictly planar upward-facing triangle sheet covering the top roof face."""
    pts = ensure_ccw(poly_ccw)
    tris = triangulate_polygon_2d(pts)
    y_min = min(p[1] for p in pts)
    slope = math.tan(math.radians(roof_tilt_deg)) if roof_tilt_deg > 0 else 0.0
    verts = [[round(x, 6), round(y, 6), round(eave_height_m + (y - y_min) * slope, 6)] for x, y in pts]
    return {"name": name, "vertices": verts, "triangles": [list(t) for t in tris]}


def extrude_roof_prism(
    name: str,
    poly_ccw: list[tuple[float, float]],
    *,
    eave_height_m: float,
    roof_tilt_deg: float = 0.0,
) -> dict[str, Any]:
    """Build a closed watertight house slab/prism mesh whose top face tilts along +Y at roof_tilt_deg."""
    pts = ensure_ccw(poly_ccw)
    tris_top = triangulate_polygon_2d(pts)
    n = len(pts)
    y_min = min(p[1] for p in pts)
    slope = math.tan(math.radians(roof_tilt_deg)) if roof_tilt_deg > 0 else 0.0
    bottom = [[round(x, 6), round(y, 6), 0.0] for x, y in pts]
    top = [[round(x, 6), round(y, 6), round(eave_height_m + (y - y_min) * slope, 6)] for x, y in pts]
    vertices = bottom + top
    faces: list[list[int]] = []
    for a, b, c in tris_top:
        faces.append([n + a, n + b, n + c])
        faces.append([a, c, b])
    for i in range(n):
        j = (i + 1) % n
        faces.append([i, j, n + j])
        faces.append([i, n + j, n + i])
    return {"name": name, "vertices": vertices, "triangles": faces}


def parapet_walls_3d(
    perimeter_3d: list[list[float]],
    *,
    parapet_height_m: float,
    thickness_m: float,
    max_walls: int = 32,
) -> list[dict[str, Any]]:
    """Build WallObstacle segments along an ordered 3D roof perimeter."""
    if parapet_height_m <= 0.0:
        return []
    if len(perimeter_3d) > max_walls:
        raise ValueError(
            f"Roof perimeter has {len(perimeter_3d)} edges, exceeding {max_walls} parapet segments; "
            "simplify roof_polygon vertices or omit parapet_height_m"
        )
    walls: list[dict[str, Any]] = []
    n = len(perimeter_3d)
    for idx in range(n):
        p1 = perimeter_3d[idx]
        p2 = perimeter_3d[(idx + 1) % n]
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) <= 0.05:
            continue
        walls.append({
            "kind": "wall",
            "name": f"RoofParapet_{len(walls) + 1:02d}",
            "start_m": [round(float(p1[0]), 6), round(float(p1[1]), 6), round(float(p1[2]), 6)],
            "end_m": [round(float(p2[0]), 6), round(float(p2[1]), 6), round(float(p2[2]), 6)],
            "height_m": round(float(parapet_height_m), 6),
            "thickness_m": round(float(thickness_m), 6),
        })
    return walls


def parapet_walls(
    poly_ccw: list[tuple[float, float]],
    *,
    eave_height_m: float,
    parapet_height_m: float,
    thickness_m: float,
    roof_tilt_deg: float = 0.0,
    max_walls: int = 32,
) -> list[dict[str, Any]]:
    """Build WallObstacle segments along polygon edges sitting at top roof elevation."""
    if parapet_height_m <= 0.0:
        return []
    pts = ensure_ccw(poly_ccw)
    y_min = min(p[1] for p in pts)
    slope = math.tan(math.radians(roof_tilt_deg)) if roof_tilt_deg > 0 else 0.0
    perim = [[x, y, eave_height_m + (y - y_min) * slope] for x, y in pts]
    return parapet_walls_3d(perim, parapet_height_m=parapet_height_m, thickness_m=thickness_m, max_walls=max_walls)


def obstacle_cutout_polygons(
    obstacles: list[dict[str, Any]],
    *,
    roof_z_floor: float,
    clearance_m: float = 0.2,
) -> list[list[tuple[float, float]]]:
    """Extract 2D XY exclusion boxes for obstacles overlapping/above roof surface."""
    cutouts: list[list[tuple[float, float]]] = []
    for obs in obstacles:
        if not isinstance(obs, dict):
            continue
        kind = obs.get("kind")
        xs: list[float] = []
        ys: list[float] = []
        zs: list[float] = []
        if kind == "building":
            ox, oy, oz = (float(v) for v in obs["origin_m"])
            l_m, w_m, h_m = float(obs["length_m"]), float(obs["width_m"]), float(obs["height_m"])
            rot = float(obs.get("rotation_deg", 0.0))
            for lx in (0.0, l_m):
                for ly in (0.0, w_m):
                    rx, ry = rotate_xy(lx, ly, rot)
                    xs.append(ox + rx)
                    ys.append(oy + ry)
            roof = obs.get("roof")
            ridge_rise = 0.0
            if isinstance(roof, dict) and roof.get("kind") == "gable":
                pitch = float(roof.get("pitch_deg", 0.0))
                if 0.0 < pitch < 90.0:
                    ridge_rise = 0.5 * w_m * math.tan(math.radians(pitch))
            zs = [oz, oz + h_m + ridge_rise]
        elif kind == "wall":
            sx, sy, sz = (float(v) for v in obs["start_m"])
            ex, ey, ez = (float(v) for v in obs["end_m"])
            t = float(obs.get("thickness_m", 0.2)) * 0.5
            h_m = float(obs["height_m"])
            dx, dy = ex - sx, ey - sy
            length = max(1e-6, math.hypot(dx, dy))
            nx, ny = -dy / length * t, dx / length * t
            for px, py in ((sx - nx, sy - ny), (ex - nx, ey - ny), (ex + nx, ey + ny), (sx + nx, sy + ny)):
                xs.append(px)
                ys.append(py)
            zs = [min(sz, ez), max(sz, ez) + h_m]
        elif kind == "mesh":
            for v in obs.get("vertices") or ():
                xs.append(float(v[0]))
                ys.append(float(v[1]))
                zs.append(float(v[2]))
        elif kind == "tree":
            ox, oy, oz = (float(v) for v in obs["origin_m"])
            r = max(float(obs.get("crown_diameter_m", 1.0)), float(obs.get("trunk_diameter_m", 0.2))) * 0.5
            xs = [ox - r, ox + r]
            ys = [oy - r, oy + r]
            zs = [oz, oz + float(obs.get("top_height_m", 1.0))]
        if not xs or not ys or max(zs) < roof_z_floor:
            continue
        x0, x1 = min(xs) - clearance_m, max(xs) + clearance_m
        y0, y1 = min(ys) - clearance_m, max(ys) + clearance_m
        cutouts.append([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
    return cutouts


def extract_mesh_roof_surface(
    meshes: list[dict[str, Any]],
    *,
    roof_mesh_name: str | None = None,
) -> dict[str, Any]:
    """Extract upward planar basis, boundary polygon, tilt, and azimuth from an existing house.meshes surface."""
    def _validated_mesh(part: Any) -> tuple[list[list[float]], list[list[int]]]:
        if not isinstance(part, dict):
            raise ValueError("Each house.meshes entry must be an object")
        m_name = str(part.get("name") or "<unnamed>")
        verts_raw = part.get("vertices")
        tris_raw = part.get("triangles")
        if not isinstance(verts_raw, list) or not verts_raw:
            raise ValueError(f"Roof mesh {m_name!r} vertices must be a non-empty list")
        verts: list[list[float]] = []
        for vi, v in enumerate(verts_raw):
            if not isinstance(v, (list, tuple)) or len(v) != 3:
                raise ValueError(f"Roof mesh {m_name!r} vertex[{vi}] must have 3 coordinates")
            coords: list[float] = []
            for k, val in enumerate(v):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    raise ValueError(f"Roof mesh {m_name!r} vertex[{vi}][{k}] must be finite")
                coords.append(float(val))
            verts.append(coords)
        n_v = len(verts)
        if not isinstance(tris_raw, list) or not tris_raw:
            raise ValueError(f"Roof mesh {m_name!r} triangles must be a non-empty list")
        tris: list[list[int]] = []
        for ti, f in enumerate(tris_raw):
            if (
                not isinstance(f, (list, tuple))
                or len(f) != 3
                or any(type(idx) is not int or not 0 <= idx < n_v for idx in f)
            ):
                raise ValueError(f"Roof mesh {m_name!r} triangle[{ti}] has invalid/out-of-range vertex index")
            tris.append([f[0], f[1], f[2]])
        return verts, tris

    def _tri_normal(verts: list[list[float]], f: list[int]) -> tuple[float, float, float]:
        a, b, c = verts[f[0]], verts[f[1]], verts[f[2]]
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        ln = math.hypot(nx, ny, nz)
        return (nx / ln, ny / ln, nz / ln) if ln > 1e-9 else (0.0, 0.0, 0.0)

    candidates: list[dict[str, Any]] = []
    for part in meshes:
        if roof_mesh_name is not None and isinstance(part, dict) and part.get("name") != roof_mesh_name:
            continue
        verts, tris = _validated_mesh(part)
        up_tris = [(f, n) for f in tris if (n := _tri_normal(verts, f))[2] > 1e-4]
        if not up_tris:
            continue
        ref_n = up_tris[0][1]
        a0 = verts[up_tris[0][0][0]]
        coplanar = all(abs(sum(ref_n[k] * (v[k] - a0[k]) for k in range(3))) <= 1e-3 for v in verts)
        consistent = all(sum(ref_n[k] * n[k] for k in range(3)) >= 1.0 - 1e-3 for _, n in up_tris)
        if roof_mesh_name is not None and (not coplanar or not consistent):
            raise ValueError(f"Selected roof_mesh {roof_mesh_name!r} must be a single upward planar surface")
        if coplanar and consistent:
            candidates.append({"part": part, "normal": ref_n, "up_tris": [f for f, _ in up_tris]})

    if not candidates:
        raise ValueError(
            "Could not locate an upward planar roof_mesh"
            + (f" named {roof_mesh_name!r}" if roof_mesh_name else " in house.meshes; name roof_mesh explicitly")
        )
    if len(candidates) > 1 and roof_mesh_name is None:
        raise ValueError(
            "Multiple planar upward house.meshes found ("
            + ", ".join(c["part"]["name"] for c in candidates)
            + "); specify auto_layout.roof.roof_mesh explicitly"
        )
    chosen = candidates[0]
    part, verts = chosen["part"], chosen["part"]["vertices"]
    nx, ny, nz = chosen["normal"]
    tilt_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, nz)))), 6)
    if tilt_deg < 1e-4:
        tilt_deg, u_hat, v_hat, rot_deg = 0.0, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), 0.0
    else:
        ux, uy = -ny, nx
        uh = math.hypot(ux, uy)
        u_hat = (ux / uh, uy / uh, 0.0) if uh > 1e-9 else (1.0, 0.0, 0.0)
        v_hat = (ny * u_hat[2] - nz * u_hat[1], nz * u_hat[0] - nx * u_hat[2], nx * u_hat[1] - ny * u_hat[0])
        if v_hat[2] < 0:
            u_hat = (-u_hat[0], -u_hat[1], 0.0)
            v_hat = (-v_hat[0], -v_hat[1], -v_hat[2])
        rot_deg = round(math.degrees(math.atan2(nx, -ny)), 6)

    edge_counts: dict[tuple[int, int], int] = {}
    dir_edges: list[tuple[int, int]] = []
    for a, b, c in chosen["up_tris"]:
        for e0, e1 in ((a, b), (b, c), (c, a)):
            key = (min(e0, e1), max(e0, e1))
            edge_counts[key] = edge_counts.get(key, 0) + 1
            dir_edges.append((e0, e1))
    boundary = [(e0, e1) for e0, e1 in dir_edges if edge_counts[(min(e0, e1), max(e0, e1))] == 1]
    if any(cnt > 2 for cnt in edge_counts.values()):
        raise ValueError(f"Roof mesh {part['name']!r} has non-manifold shared interior edge")
    out_edges: dict[int, list[int]] = {}
    for e0, e1 in boundary:
        out_edges.setdefault(e0, []).append(e1)
    if len(boundary) < 3 or any(len(nxts) != 1 for nxts in out_edges.values()):
        raise ValueError(f"Roof mesh {part['name']!r} has non-manifold or pinched boundary topology")
    next_map = {e0: nxts[0] for e0, nxts in out_edges.items()}
    unvisited = set(next_map)
    rings: list[list[int]] = []
    while unvisited:
        start = next(e0 for e0, _ in boundary if e0 in unvisited)
        cur = start
        ring: list[int] = []
        ring_seen: set[int] = set()
        while cur in unvisited and cur not in ring_seen:
            unvisited.remove(cur)
            ring_seen.add(cur)
            ring.append(cur)
            nxt = next_map.get(cur)
            if nxt is None:
                raise ValueError(f"Roof mesh {part['name']!r} boundary loop failed to close")
            cur = nxt
        if cur != start or len(ring) < 3:
            raise ValueError(f"Roof mesh {part['name']!r} boundary loop failed to close cleanly")
        rings.append(ring)

    origin_3d = verts[chosen["up_tris"][0][0]]
    outer_loops: list[list[tuple[float, float]]] = []
    hole_loops: list[list[tuple[float, float]]] = []
    for ring in rings:
        loop_uv = [
            (
                sum((verts[vi][k] - origin_3d[k]) * u_hat[k] for k in range(3)),
                sum((verts[vi][k] - origin_3d[k]) * v_hat[k] for k in range(3)),
            )
            for vi in ring
        ]
        area_s = signed_area_2d(loop_uv)
        if area_s > 1e-6:
            outer_loops.append(loop_uv)
        elif area_s < -1e-6:
            hole_loops.append(ensure_ccw(loop_uv))
        else:
            raise ValueError(f"Roof mesh {part['name']!r} contains a degenerate boundary loop")

    if len(outer_loops) != 1:
        raise ValueError(
            f"Roof mesh {part['name']!r} must form a single connected outer roof surface (found {len(outer_loops)} islands)"
        )
    return {
        "mesh_name": part["name"],
        "origin_3d": origin_3d,
        "u_hat": u_hat,
        "v_hat": v_hat,
        "normal": (nx, ny, nz),
        "tilt_deg": tilt_deg,
        "rotation_deg": rot_deg,
        "polygon_uv": ensure_ccw(outer_loops[0]),
        "hole_polygons_uv": hole_loops,
        "z_floor": min(verts[vi][2] for f in chosen["up_tris"] for vi in f),
    }


def make_support_plane_mesh(
    name: str,
    origin: list[float],
    column_span_m: float,
    slope_span_m: float,
    tilt_deg: float,
    rotation_deg: float = 0.0,
) -> dict[str, Any]:
    """Emit a minimal upward-facing 2-triangle planar support mesh flush with a PV table."""
    tilt_rad = math.radians(tilt_deg)
    down, drop = slope_span_m * math.cos(tilt_rad), slope_span_m * math.sin(tilt_rad)
    local = [(0.0, 0.0, 0.0), (column_span_m, 0.0, 0.0), (column_span_m, down, drop), (0.0, down, drop)]
    verts: list[list[float]] = []
    for px, py, pz in local:
        rx, ry = rotate_xy(px, py, rotation_deg) if rotation_deg else (px, py)
        verts.append([round(origin[0] + rx, 6), round(origin[1] + ry, 6), round(origin[2] + pz, 6)])
    return {"name": name, "vertices": verts, "triangles": [[0, 1, 2], [0, 2, 3]]}


def layout_coordinate_transform(
    *, mode: str, uv_center: tuple[float, float], mesh_ctx: dict[str, Any] | None,
    roof_azimuth_deg: float, applied_azimuth_deg: float, auto_optimized: bool,
    roof_tilt_deg: float, eave_height_m: float, min_y: float,
) -> dict[str, Any]:
    """Describe the actual packing pivot, not a bounding-box or an area centroid."""
    u, v = uv_center
    origin_xy = list(mesh_ctx["origin_3d"][:2]) if mesh_ctx else [0.0, 0.0]
    world = [origin_xy[0] + u, origin_xy[1] + v]
    out = {
        "mode": mode, "uv_center_xy": [u, v], "origin_3d_xy": origin_xy,
        "roof_azimuth_deg": roof_azimuth_deg, "applied_azimuth_deg": applied_azimuth_deg,
        "rot_delta_deg": applied_azimuth_deg - roof_azimuth_deg,
        "auto_optimized": auto_optimized,
    }
    if mode == "roof_flat_dome":
        out["east_azimuth_deg"] = applied_azimuth_deg
    if mode == "roof_flush":
        # Existing mesh V is an along-slope distance. Parametric V is plan Y.
        if mesh_ctx:
            basis = {k: list(mesh_ctx[k]) for k in ("origin_3d", "u_hat", "v_hat", "normal")}
            world = [
                basis["origin_3d"][k] + u * basis["u_hat"][k] + v * basis["v_hat"][k]
                for k in (0, 1)
            ]
            basis["v_coordinate"] = "along_slope"
        else:
            a = math.radians(roof_tilt_deg)
            basis = {
                "origin_3d": [0.0, 0.0, eave_height_m - min_y * math.tan(a)],
                "u_hat": [1.0, 0.0, 0.0], "v_hat": [0.0, math.cos(a), math.sin(a)],
                "normal": [0.0, -math.sin(a), math.cos(a)], "v_coordinate": "plan_y",
                "v_scale": 1.0 / math.cos(a),
            }
        out["plane_basis"] = basis
    out["rotation_center_xy"] = world.copy()
    out["world_center_xy"] = world
    return out


def rotate_obstacles_xy(obstacles: list[dict[str, Any]], cx: float, cy: float, deg: float) -> list[dict[str, Any]]:
    def _rot_pt(pt: list[float]) -> list[float]:
        rx, ry = rotate_xy(pt[0] - cx, pt[1] - cy, deg)
        return [round(cx + rx, 6), round(cy + ry, 6), pt[2]]

    out: list[dict[str, Any]] = []
    for obs in obstacles:
        copy_o = dict(obs)
        k = copy_o.get("kind")
        if k in ("building", "tree"):
            copy_o["origin_m"] = _rot_pt(copy_o["origin_m"])
            copy_o["rotation_deg"] = round(((float(copy_o.get("rotation_deg", 0.0)) + deg + 180.0) % 360.0) - 180.0, 4)
        elif k == "wall":
            copy_o["start_m"] = _rot_pt(copy_o["start_m"])
            copy_o["end_m"] = _rot_pt(copy_o["end_m"])
        elif k == "mesh":
            copy_o["vertices"] = [_rot_pt(v) for v in copy_o["vertices"]]
        out.append(copy_o)
    return out


def net_polygon_area_2d(outer_poly, holes):
    """Area of outer minus the union of holes, by vertical-slab integration.

    Between successive vertices or edge crossings the vertical order is fixed,
    so the length of exposed roof is affine and midpoint integration is exact.
    """
    gross = abs(signed_area_2d(outer_poly))
    if not holes or gross == 0:
        return gross
    xmin, xmax = min(x for x, _ in outer_poly), max(x for x, _ in outer_poly)
    cuts = {xmin, xmax}
    edges = []
    for ring, poly in enumerate([outer_poly, *holes]):
        for p, q in zip(poly, [*poly[1:], poly[0]]):
            (a, b), (c, d) = (p, q) if p[0] <= q[0] else (q, p)
            if c <= xmin or a >= xmax:
                continue
            cuts.update((max(xmin, a), min(xmax, c)))
            if a != c:
                edges.append((a, c, b, (d-b)/(c-a), ring))
    edges.sort()
    active = []
    for a, c, b, m, ring in edges:
        active = [e for e in active if e[1] > a]
        for u, v, y, slope, other in active:
            if m == slope or other == ring:
                continue
            x = a + (y + slope*(a-u) - b)/(m-slope)
            if max(a, xmin) < x < min(c, v, xmax):
                cuts.add(x)
        active.append((a, c, b, m, ring))
    boundaries = sorted(cuts)
    areas = []
    active, index = [], 0
    for lo, hi in zip(boundaries, boundaries[1:]):
        x = lo + (hi-lo)/2
        active = [e for e in active if e[1] > lo]
        while index < len(edges) and edges[index][0] <= lo:
            if edges[index][1] > lo:
                active.append(edges[index])
            index += 1
        events = sorted((y + m*(x-a), ring) for a, c, y, m, ring in active)
        inside = set()
        previous = length = 0.0
        for y, ring in events:
            if len(inside) == 1 and 0 in inside:
                length += y-previous
            inside.symmetric_difference_update((ring,))
            previous = y
        areas.append((hi-lo)*length)
    return min(gross, max(0.0, math.fsum(areas)))
