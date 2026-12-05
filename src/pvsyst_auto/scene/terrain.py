"""Pure-Python 3D terrain DEM triangulation, optional GeoTIFF reader, table draping, and pvShdGround emitter.

Zero heavy dependencies by default:
- Supports inline XYZ point clouds, regular elevation grids, or workspace CSV files (local metric XYZ or lon/lat).
- Optional GeoTIFF (.tif/.tiff) direct read when the `[geo]` extra (`rasterio`) is installed.
- Pure-Python Bowyer-Watson Delaunay triangulation + barycentric elevation/slope interpolation.
- Emits PVsyst 8.1.7 `pvShdGround` blocks and drapes both `pvShdArrayTable` (sheds) and `pvShdArrayTracking` (trackers).
"""
from __future__ import annotations

import csv
from decimal import Decimal, ROUND_FLOOR
import heapq
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.scene.exclusions import (
    point_in_polygon,
    point_segment_distance,
    rect_overlaps_any_polygon,
)
from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.validation import finite_number as _finite
from pvsyst_auto.validation import SEED_RECORD_VERSION, SYNTH_VERSION

_EPS = 1e-9
_EARTH_R_M = 6371000.0


def project_lonlat_to_enu(
    points_lonlatz: list[tuple[float, float, float]],
    *,
    origin_lon: float | None = None,
    origin_lat: float | None = None,
) -> list[tuple[float, float, float]]:
    """Project (lon_deg, lat_deg, z_m) into local East-North-Up meters."""
    if not points_lonlatz:
        return []
    lon0 = origin_lon if origin_lon is not None else sum(p[0] for p in points_lonlatz) / len(points_lonlatz)
    lat0 = origin_lat if origin_lat is not None else sum(p[1] for p in points_lonlatz) / len(points_lonlatz)
    cos_lat0 = math.cos(math.radians(lat0))
    out: list[tuple[float, float, float]] = []
    for lon, lat, z in points_lonlatz:
        dlon = ((lon - lon0 + 180.0) % 360.0) - 180.0
        x = math.radians(dlon) * _EARTH_R_M * cos_lat0
        y = math.radians(lat - lat0) * _EARTH_R_M
        out.append((x, y, z))
    return out


def _dedup_points(points: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    seen: dict[tuple[int, int], tuple[float, float, float]] = {}
    for x, y, z in points:
        key = (round(x * 1000), round(y * 1000))
        if key not in seen:
            seen[key] = (x, y, z)
    return list(seen.values())


def _circumcircle_contains(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, px: float, py: float) -> bool:
    """Return True if (px, py) lies strictly inside the circumcircle of CCW triangle (a, b, c)."""
    # Orient CCW first
    cross = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
    if abs(cross) <= 1e-12:
        return False
    if cross < 0:
        bx, by, cx, cy = cx, cy, bx, by
    adx, ady = ax - px, ay - py
    bdx, bdy = bx - px, by - py
    cdx, cdy = cx - px, cy - py
    ad2 = adx * adx + ady * ady
    bd2 = bdx * bdx + bdy * bdy
    cd2 = cdx * cdx + cdy * cdy
    det = (
        adx * (bdy * cd2 - bd2 * cdy)
        - ady * (bdx * cd2 - bd2 * cdx)
        + ad2 * (bdx * cdy - bdy * cdx)
    )
    return det > 1e-10


def triangulate_2d(points: list[tuple[float, float, float]]) -> list[tuple[int, int, int]]:
    """Bowyer-Watson 2D Delaunay triangulation returning CCW triangle index tuples (Rust-accelerated when available)."""
    rs = get_rust_core()
    if rs is not None:
        return rs.triangulate_2d_rs(points)
    n = len(points)
    if n < 3:
        raise ValueError("Terrain triangulation requires at least 3 non-collinear points")
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx = max_x - min_x
    dy = max_y - min_y
    delta = max(dx, dy, 1.0)
    mid_x = 0.5 * (min_x + max_x)
    mid_y = 0.5 * (min_y + max_y)

    # Super-triangle enclosing all points comfortably
    st0 = (mid_x - 20.0 * delta, mid_y - 20.0 * delta)
    st1 = (mid_x + 20.0 * delta, mid_y - 20.0 * delta)
    st2 = (mid_x, mid_y + 20.0 * delta)
    coords = [(p[0], p[1]) for p in points] + [st0, st1, st2]
    i0, i1, i2 = n, n + 1, n + 2
    triangles: list[tuple[int, int, int]] = [(i0, i1, i2)]

    for p_idx in range(n):
        px, py = coords[p_idx]
        bad: list[tuple[int, int, int]] = []
        keep: list[tuple[int, int, int]] = []
        for tri in triangles:
            a, b, c = tri
            if _circumcircle_contains(
                coords[a][0], coords[a][1],
                coords[b][0], coords[b][1],
                coords[c][0], coords[c][1],
                px, py,
            ):
                bad.append(tri)
            else:
                keep.append(tri)
        edge_count: dict[tuple[int, int], int] = {}
        directed_edges: list[tuple[int, int]] = []
        for a, b, c in bad:
            for u, v in ((a, b), (b, c), (c, a)):
                key = (u, v) if u < v else (v, u)
                edge_count[key] = edge_count.get(key, 0) + 1
                directed_edges.append((u, v))
        triangles = keep
        for u, v in directed_edges:
            key = (u, v) if u < v else (v, u)
            if edge_count[key] == 1:
                # Ensure CCW orientation
                ux, uy = coords[u]
                vx, vy = coords[v]
                if (vx - ux) * (py - uy) - (vy - uy) * (px - ux) >= 0:
                    triangles.append((u, v, p_idx))
                else:
                    triangles.append((v, u, p_idx))

    final: list[tuple[int, int, int]] = []
    for a, b, c in triangles:
        if a >= n or b >= n or c >= n:
            continue
        ax, ay = coords[a]
        bx, by = coords[b]
        cx, cy = coords[c]
        area2 = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
        if abs(area2) <= 1e-8:
            continue
        final.append((a, b, c) if area2 > 0 else (a, c, b))
    if not final:
        raise ValueError("Terrain points are collinear and cannot form a 3D surface")
    return final


class TerrainMesh:
    """Triangulated 3D terrain surface supporting elevation/slope sampling and PVsyst pvShdGround export."""

    def __init__(self, vertices: list[tuple[float, float, float]], triangles: list[tuple[int, int, int]], *, name: str = "Terrain_DEM"):
        self.vertices = vertices
        self.triangles = triangles
        self.name = name
        xs = [v[0] for v in vertices]
        ys = [v[1] for v in vertices]
        zs = [v[2] for v in vertices]
        self.bounds = {
            "min_x": min(xs), "max_x": max(xs),
            "min_y": min(ys), "max_y": max(ys),
            "min_z": min(zs), "max_z": max(zs),
        }
        self._rs_index = None
        rs = get_rust_core()
        if rs is not None and triangles:
            self._rs_index = rs.TerrainGridIndex(vertices, triangles)
            self._tri_meta: list[tuple[float, float, float, float, tuple[float, float, float]]] = []
        else:
            # Precompute per-triangle bounding boxes & normals for fast pure-Python sampling
            self._tri_meta = []
            for a, b, c in triangles:
                va, vb, vc = vertices[a], vertices[b], vertices[c]
                ux, uy, uz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
                vx, vy, vz = vc[0] - va[0], vc[1] - va[1], vc[2] - va[2]
                nx = uy * vz - uz * vy
                ny = uz * vx - ux * vz
                nz = ux * vy - uy * vx
                norm = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
                nx, ny, nz = nx / norm, ny / norm, nz / norm
                if nz < 0:
                    nx, ny, nz = -nx, -ny, -nz
                self._tri_meta.append((
                    min(va[0], vb[0], vc[0]), max(va[0], vb[0], vc[0]),
                    min(va[1], vb[1], vc[1]), max(va[1], vb[1], vc[1]),
                    (nx, ny, nz),
                ))

    def sample(self, x: float, y: float) -> tuple[float, tuple[float, float, float]]:
        """Return (z_m, unit_normal=(nx, ny, nz)) at (x, y) via barycentric interpolation."""
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("Terrain sample coordinates must be finite")
        if self._rs_index is not None:
            return self._rs_index.sample(float(x), float(y))
        for (a, b, c), (minx, maxx, miny, maxy, normal) in zip(self.triangles, self._tri_meta):
            if x < minx - 1e-6 or x > maxx + 1e-6 or y < miny - 1e-6 or y > maxy + 1e-6:
                continue
            va, vb, vc = self.vertices[a], self.vertices[b], self.vertices[c]
            denom = (vb[1] - vc[1]) * (va[0] - vc[0]) + (vc[0] - vb[0]) * (va[1] - vc[1])
            if abs(denom) <= 1e-12:
                continue
            w1 = ((vb[1] - vc[1]) * (x - vc[0]) + (vc[0] - vb[0]) * (y - vc[1])) / denom
            w2 = ((vc[1] - va[1]) * (x - vc[0]) + (va[0] - vc[0]) * (y - vc[1])) / denom
            w3 = 1.0 - w1 - w2
            if w1 >= -1e-5 and w2 >= -1e-5 and w3 >= -1e-5:
                z = w1 * va[2] + w2 * vb[2] + w3 * vc[2]
                return z, normal

        # Fallback: nearest triangle centroid for points slightly outside convex hull
        best_dist2 = float("inf")
        best_z = 0.0
        best_normal = (0.0, 0.0, 1.0)
        for (a, b, c), (_, _, _, _, normal) in zip(self.triangles, self._tri_meta):
            va, vb, vc = self.vertices[a], self.vertices[b], self.vertices[c]
            cx = (va[0] + vb[0] + vc[0]) / 3.0
            cy = (va[1] + vb[1] + vc[1]) / 3.0
            d2 = (x - cx) ** 2 + (y - cy) ** 2
            if d2 < best_dist2:
                best_dist2 = d2
                best_z = (va[2] + vb[2] + vc[2]) / 3.0
                best_normal = normal
        return best_z, best_normal

    def slope_deg_along_direction(self, x: float, y: float, dx: float, dy: float, span_m: float = 2.0) -> float:
        """Compute terrain slope angle (deg) along unit horizontal vector (dx, dy) around (x, y)."""
        mag = math.hypot(dx, dy)
        if mag <= _EPS:
            return 0.0
        ux, uy = dx / mag, dy / mag
        half = max(0.5, 0.5 * span_m)
        z0, _ = self.sample(x - ux * half, y - uy * half)
        z1, _ = self.sample(x + ux * half, y + uy * half)
        return math.degrees(math.atan2(z1 - z0, 2.0 * half))

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "vertex_count": len(self.vertices),
            "triangle_count": len(self.triangles),
            "bounds_m": {k: round(v, 3) for k, v in self.bounds.items()},
            "elevation_span_m": round(self.bounds["max_z"] - self.bounds["min_z"], 3),
        }


def _load_csv_points(csv_path: Path, coordinate_system: str) -> list[tuple[float, float, float]]:
    text = csv_path.read_text(encoding="utf-8-sig")
    sample = "\n".join(text.splitlines()[:5])
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.reader(text.splitlines(), delimiter=delimiter)
    pts: list[tuple[float, float, float]] = []
    for row in reader:
        cleaned = [cell.strip() for cell in row if cell.strip()]
        if len(cleaned) < 3:
            continue
        try:
            x, y, z = float(cleaned[0]), float(cleaned[1]), float(cleaned[2])
        except ValueError:
            continue  # Skip header/comment lines
        if all(math.isfinite(v) for v in (x, y, z)):
            pts.append((x, y, z))
    if len(pts) < 3:
        raise ValueError(f"Terrain CSV {csv_path.name} yielded fewer than 3 valid (x, y, z) points")
    return project_lonlat_to_enu(pts) if coordinate_system == "lonlat" else pts


def _load_geotiff_points(tif_path: Path, *, max_grid_dim: int = 25) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    try:
        import rasterio  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ValueError(
            "GeoTIFF (.tif) terrain reading requires the optional [geo] extra: "
            "install with `pip install pvsyst-cli-mcp[geo]` (rasterio)."
        ) from exc

    with rasterio.open(tif_path) as src:
        band = src.read(1)
        rows, cols = band.shape
        if rows < 2 or cols < 2:
            raise ValueError(f"GeoTIFF {tif_path.name} must have at least 2x2 elevation pixels")
        step_r = max(1, math.ceil(rows / max_grid_dim))
        step_c = max(1, math.ceil(cols / max_grid_dim))
        nodata = src.nodata
        is_geo = bool(src.crs and src.crs.is_geographic)
        r_indices = list(range(0, rows, step_r))
        if r_indices[-1] != rows - 1:
            r_indices.append(rows - 1)
        c_indices = list(range(0, cols, step_c))
        if c_indices[-1] != cols - 1:
            c_indices.append(cols - 1)

        raw_pts: list[tuple[float, float, float]] = []
        for r in r_indices:
            for c in c_indices:
                z = float(band[r, c])
                if not math.isfinite(z) or (nodata is not None and abs(z - float(nodata)) <= 1e-6):
                    continue
                x, y = src.xy(r, c)
                raw_pts.append((float(x), float(y), z))

    if len(raw_pts) < 3:
        raise ValueError(f"GeoTIFF {tif_path.name} has fewer than 3 valid elevation pixels")
    if is_geo:
        pts = project_lonlat_to_enu(raw_pts)
    else:
        # Center projected metric coordinates around site centroid for clean PVsyst 3D coordinates
        mx = sum(p[0] for p in raw_pts) / len(raw_pts)
        my = sum(p[1] for p in raw_pts) / len(raw_pts)
        pts = [(p[0] - mx, p[1] - my, p[2]) for p in raw_pts]
    pts = _dedup_points(pts)
    return pts, triangulate_2d(pts)


def build_terrain_mesh(terrain_spec: dict[str, Any], *, workspace: Path | None = None) -> TerrainMesh:
    """Validate and construct a TerrainMesh from inline XYZ points, workspace CSV, or GeoTIFF."""
    if not isinstance(terrain_spec, dict):
        raise ValueError("terrain must be an object")
    name = str(terrain_spec.get("name") or "Terrain_DEM").strip() or "Terrain_DEM"
    coord_sys = str(terrain_spec.get("coordinate_system") or "local_m")
    if coord_sys not in ("local_m", "lonlat"):
        raise ValueError("terrain.coordinate_system must be 'local_m' or 'lonlat'")

    has_points = terrain_spec.get("points") is not None
    has_csv = terrain_spec.get("csv_name") is not None
    has_tif = terrain_spec.get("geotiff_name") is not None
    has_auto_dem = bool(terrain_spec.get("auto_dem"))
    if sum(bool(x) for x in (has_points, has_csv, has_tif, has_auto_dem)) != 1:
        raise ValueError("Specify exactly one terrain source: points, csv_name, geotiff_name, or auto_dem=True")

    if has_auto_dem:
        from pvsyst_auto.scene.gis_import import fetch_open_meteo_dem_grid
        lat = _finite(terrain_spec.get("latitude"), "terrain.latitude")
        lon = _finite(terrain_spec.get("longitude"), "terrain.longitude")
        ext = _finite(terrain_spec.get("extent_m", 200.0), "terrain.extent_m")
        if ext < 10.0 or ext > 20000.0:
            raise ValueError("terrain.extent_m must be in [10, 20000] meters")
        half = 0.5 * ext
        grid_dim = int(terrain_spec.get("dem_grid_dim", 9))
        offline = bool(terrain_spec.get("offline", False))
        dem = fetch_open_meteo_dem_grid(
            origin_lon=lon, origin_lat=lat,
            min_x_m=-half, max_x_m=half, min_y_m=-half, max_y_m=half,
            grid_dim=grid_dim, offline=offline,
        )
        if not dem["ok"]:
            raise ValueError(dem.get("warning") or "Auto-DEM fetch failed")
        raw_pts = [(float(p[0]), float(p[1]), float(p[2])) for p in dem["points"]]
        verts = _dedup_points(raw_pts)
        tris = triangulate_2d(verts)
        return TerrainMesh(verts, tris, name=name)

    if has_tif:
        tif_name = str(terrain_spec["geotiff_name"])
        if workspace is None:
            raise ValueError("workspace is required to load terrain.geotiff_name")
        tif_path = workspace_file(workspace, "UserData", tif_name, Path(tif_name).suffix or ".tif")
        if not tif_path.is_file():
            raise FileNotFoundError(f"Terrain GeoTIFF not found in UserData: {tif_name}")
        max_dim = int(terrain_spec.get("max_grid_dim", 25))
        verts, tris = _load_geotiff_points(tif_path, max_grid_dim=max(4, min(60, max_dim)))
        return TerrainMesh(verts, tris, name=name)

    if has_csv:
        csv_name = str(terrain_spec["csv_name"])
        if workspace is None:
            raise ValueError("workspace is required to load terrain.csv_name")
        csv_path = workspace_file(workspace, "UserData", csv_name, ".csv")
        if not csv_path.is_file():
            raise FileNotFoundError(f"Terrain CSV not found in UserData: {csv_name}")
        raw_pts = _load_csv_points(csv_path, coord_sys)
    else:
        pts_in = terrain_spec["points"]
        if not isinstance(pts_in, list) or not 3 <= len(pts_in) <= 2500:
            raise ValueError("terrain.points must be a list of 3..2500 [x, y, z] coordinates")
        parsed: list[tuple[float, float, float]] = []
        for idx, item in enumerate(pts_in):
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValueError(f"terrain.points[{idx}] must be [x, y, z]")
            parsed.append((
                _finite(item[0], f"terrain.points[{idx}][0]"),
                _finite(item[1], f"terrain.points[{idx}][1]"),
                _finite(item[2], f"terrain.points[{idx}][2]"),
            ))
        raw_pts = project_lonlat_to_enu(parsed) if coord_sys == "lonlat" else parsed

    verts = _dedup_points(raw_pts)
    if len(verts) < 3:
        raise ValueError("Terrain requires at least 3 distinct (x, y) coordinates")
    tris = triangulate_2d(verts)
    return TerrainMesh(verts, tris, name=name)


def emit_pvshd_ground(
    mesh: TerrainMesh,
    *,
    object_index: int,
    no_obj_created: int | None = None,
    version: str = SEED_RECORD_VERSION,
) -> list[str]:
    """Emit a verified PVsyst 8.1.7 `PVObject_<idx>=pvShdGround` block."""
    oid = no_obj_created if no_obj_created is not None else object_index
    ox = sum(v[0] for v in mesh.vertices) / len(mesh.vertices)
    oy = sum(v[1] for v in mesh.vertices) / len(mesh.vertices)
    oz = sum(v[2] for v in mesh.vertices) / len(mesh.vertices)

    n_tris = len(mesh.triangles)
    lines = [
        f"      PVObject_{object_index}=pvShdGround",
        f"        Comment={mesh.name}",
        f"        Version={version}",
        "        Flags=$00200006",
        f"        NoObjCreated={oid}",
        f"        NPElements={4 * n_tris}",
        "        NPElemRes=400",
        f"        NElements={n_tris}",
        "        ColorTechn=$FF00",
        "        ColorSurf=$FF00",
        "        ColorBord=$FF00",
        f"        DOrigine={ox:.6f},{oy:.6f},{oz:.6f}",
        "        DInclin=0.000000",
        "        BaseSlope=0.000000",
        "        DAzimut=0.000000",
        "        Source=osGroundCSV",
        f"        Sommets, TPoly3D={len(mesh.vertices)} Point3D",
    ]
    for idx, (vx, vy, vz) in enumerate(mesh.vertices, start=1):
        lines.append(f"          Point_{idx}={vx - ox:.6f},{vy - oy:.6f},{vz - oz:.6f}")

    # Encode faces as -1,i0,i1,i2,... wrapped cleanly into Faces / Faces_contd lines
    tokens: list[str] = []
    for a, b, c in mesh.triangles:
        tokens.extend(("-1", str(a), str(b), str(c)))
    chunk_size = 48  # 12 triangles per line
    chunks = [tokens[i:i + chunk_size] for i in range(0, len(tokens), chunk_size)]
    for c_idx, chunk in enumerate(chunks):
        prefix = "        Faces=" if c_idx == 0 else "        Faces_contd="
        suffix = ",contd," if c_idx < len(chunks) - 1 else ","
        lines.append(prefix + ",".join(chunk) + suffix)

    lines.append("      End of PVObject pvShdGround")
    return lines


def _q_slope(milli: int) -> float:
    return 0.0 if milli == 0 else milli / 1000.0


def _table_bounds_box(tbl: dict[str, Any], *, az_rad: float, top_spacing_m: float | None) -> tuple[float, float, float, float]:
    from pvsyst_auto.scene.reader import _rotate
    from pvsyst_auto.workflows.report_layout import _table_corners_3d

    pts_world = (
        [p for face in ("front", "back") for p in _table_corners_3d({**tbl, "kind": "dome", "dome_face": face, "top_spacing_m": top_spacing_m})]
        if top_spacing_m is not None
        else _table_corners_3d({**tbl, "kind": "fixed", "type_origine": 2})
    )
    pts_rot = [_rotate(x, y, az_rad) for x, y, _ in pts_world]
    return min(p[0] for p in pts_rot), max(p[0] for p in pts_rot), min(p[1] for p in pts_rot), max(p[1] for p in pts_rot)


def _box_within_bounds(
    u0: float, u1: float, v0: float, v1: float,
    *, poly_rot: list[tuple[float, float]] | None, setback_m: float, excl_rot: list[list[tuple[float, float]]],
) -> bool:
    from pvsyst_auto.scene.reader import _rect_inside_polygon

    if poly_rot is not None:
        eps = 2e-6 if (u1 - u0 > 1e-5 and v1 - v0 > 1e-5) else 0.0
        if not _rect_inside_polygon(u0 + eps, u1 - eps, v0 + eps, v1 - eps, poly_rot, setback_m):
            return False
    if excl_rot and rect_overlaps_any_polygon(u0, u1, v0, v1, excl_rot):
        return False
    return True


def _find_best_permitted_slope(
    tbl: dict[str, Any],
    *,
    tbl_label: Any,
    az_rad: float,
    target_m: int,
    max_milli: int,
    max_base_slope_deg: float,
    poly_rot: list[tuple[float, float]] | None,
    setback_m: float,
    excl_rot: list[list[tuple[float, float]]],
    top_spacing_m: float | None,
) -> float:
    cache: dict[int, tuple[bool, tuple[float, float, float, float]]] = {}

    def _eval(m: int) -> tuple[bool, tuple[float, float, float, float]]:
        if m not in cache:
            box = _table_bounds_box({**tbl, "base_slope_deg": _q_slope(m)}, az_rad=az_rad, top_spacing_m=top_spacing_m)
            cache[m] = (_box_within_bounds(*box, poly_rot=poly_rot, setback_m=setback_m, excl_rot=excl_rot), box)
        return cache[m]

    ok0, box0 = _eval(target_m)
    if ok0:
        return _q_slope(target_m)
    if poly_rot is not None:
        u0_0, u1_0, v0_0, v1_0 = box0
        eps0 = 2e-6 if (v1_0 - v0_0 > 1e-5) else 0.0
        py_min, py_max = min(p[1] for p in poly_rot), max(p[1] for p in poly_rot)
        if v0_0 + eps0 < py_min + setback_m - 1e-6 or v1_0 - eps0 > py_max - setback_m + 1e-6:
            raise ValueError(
                f"Table {tbl_label!r} exceeds site/exclusion bounds at every permitted base_slope_deg in [-{max_base_slope_deg}, +{max_base_slope_deg}]"
            )
    long_s = float(tbl.get("long_shed_m", 4.0))
    larg_s = float(tbl.get("larg_shed_m", 2.0))
    tilt_rad = math.radians(float(tbl.get("tilt_deg", 20.0)))
    lip = (0.5 * long_s + abs(larg_s * math.sin(tilt_rad))) * (math.pi / 180_000.0)

    def _cert_infeasible(a: int, b: int, mid: int, box: tuple[float, float, float, float]) -> bool:
        u0, u1, v0, v1 = box
        pad = lip * max(mid - a, b - mid) + 1e-5
        if poly_rot is not None:
            eps = 2e-6 if (u1 - u0 > 1e-5 and v1 - v0 > 1e-5) else 0.0
            bu0, bu1, bv0, bv1 = u0 + eps, u1 - eps, v0 + eps, v1 - eps
            n_p = len(poly_rot)
            samples = (
                (bu0, bv0), (bu1, bv0), (bu1, bv1), (bu0, bv1),
                (0.5 * (bu0 + bu1), bv0), (0.5 * (bu0 + bu1), bv1),
                (bu0, 0.5 * (bv0 + bv1)), (bu1, 0.5 * (bv0 + bv1)),
                (0.5 * (bu0 + bu1), 0.5 * (bv0 + bv1)),
            )
            for sx, sy in samples:
                d_edge = min(
                    point_segment_distance(sx, sy, poly_rot[i][0], poly_rot[i][1], poly_rot[(i + 1) % n_p][0], poly_rot[(i + 1) % n_p][1])
                    for i in range(n_p)
                )
                if not point_in_polygon(sx, sy, poly_rot):
                    if d_edge > pad + 1e-6:
                        return True
                elif setback_m > 0.0 and d_edge < setback_m - pad - 1e-6:
                    return True
            cu0, cu1, cv0, cv1 = bu0 + pad, bu1 - pad, bv0 + 1e-5, bv1 - 1e-5
            if cu0 < cu1 and cv0 < cv1 and any(cu0 < px < cu1 and cv0 < py < cv1 for px, py in poly_rot):
                return True
        if excl_rot:
            cu0_ex, cu1_ex, cv0_ex, cv1_ex = u0 + pad, u1 - pad, v0 + 1e-5, v1 - 1e-5
            if cu0_ex < cu1_ex and cv0_ex < cv1_ex:
                tol_ex = 1e-7 * max(u1 - u0 + 2.0 * pad, v1 - v0 + 2e-5, 1.0) / max(cu1_ex - cu0_ex, cv1_ex - cv0_ex, 1.0) + 1e-12
                if rect_overlaps_any_polygon(cu0_ex, cu1_ex, cv0_ex, cv1_ex, excl_rot, tol=tol_ex):
                    return True
        return False

    def _key(a: int, b: int) -> tuple[int, int, int, int]:
        d = 0 if a <= target_m <= b else min(abs(a - target_m), abs(b - target_m))
        mabs = 0 if a <= 0 <= b else min(abs(a), abs(b))
        return (d, mabs, a, b)

    heap: list[tuple[int, int, int, int]] = []
    if -max_milli < target_m:
        heapq.heappush(heap, _key(-max_milli, target_m - 1))
    if target_m < max_milli:
        heapq.heappush(heap, _key(target_m + 1, max_milli))

    best_m: int | None = None
    best_score: tuple[int, int] | None = None
    while heap:
        d, mabs, a, b = heapq.heappop(heap)
        if best_score is not None and (d, mabs) >= best_score:
            break
        if b - a <= 4:
            for m in sorted(range(a, b + 1), key=lambda v: (abs(v - target_m), abs(v))):
                sc = (abs(m - target_m), abs(m))
                if best_score is not None and sc >= best_score:
                    break
                if _eval(m)[0]:
                    best_m, best_score = m, sc
                    break
            continue
        mid = (a + b) // 2
        ok, box = _eval(mid)
        if ok:
            sc = (abs(mid - target_m), abs(mid))
            if best_score is None or sc < best_score:
                best_m, best_score = mid, sc
        elif _cert_infeasible(a, b, mid, box):
            continue
        if a < mid:
            heapq.heappush(heap, _key(a, mid - 1))
        if mid < b:
            heapq.heappush(heap, _key(mid + 1, b))

    if best_m is None:
        raise ValueError(
            f"Table {tbl_label!r} exceeds site/exclusion bounds at every permitted base_slope_deg in [-{max_base_slope_deg}, +{max_base_slope_deg}]"
        )
    if not _eval(best_m)[0]:
        raise ValueError(f"Selected base_slope_deg failed final bounds verification for table {tbl_label!r}")
    return _q_slope(best_m)


def drape_shed_tables_on_terrain(
    tables: list[dict[str, Any]],
    mesh: TerrainMesh,
    *,
    ground_clearance_m: float = 0.8,
    follow_slope: bool = True,
    max_base_slope_deg: float = 20.0,
    site_polygon: list[list[float]] | None = None,
    setback_m: float = 0.0,
    exclusion_zones: list[list[list[float]]] | None = None,
    top_spacing_m: float | None = None,
) -> list[dict[str, Any]]:
    """Drape finite ground shed tables onto terrain Z elevation and optional local east-west BaseSlope."""
    from pvsyst_auto.scene.reader import _rotate

    max_s = _finite(max_base_slope_deg, "max_base_slope_deg", minimum=0.0)
    max_milli = int((Decimal(str(max_s)) * 1000).to_integral_value(rounding=ROUND_FLOOR))
    poly_world = [(float(p[0]), float(p[1])) for p in site_polygon] if site_polygon is not None else None
    excl_world = [[(float(p[0]), float(p[1])) for p in z] for z in exclusion_zones] if exclusion_zones else []
    draped: list[dict[str, Any]] = []
    for tbl_idx, tbl in enumerate(tables):
        t = dict(tbl)
        ox, oy, _ = t["origin_m"]
        z_ground, _ = mesh.sample(ox, oy)
        z_new = round(z_ground + ground_clearance_m, 6)
        t["origin_m"] = [ox, oy, z_new]
        if follow_slope:
            az_rad = math.radians(float(t.get("azimuth_deg", 0.0)))
            # Table row axis is east-west rotated by azimuth
            dx, dy = math.cos(az_rad), -math.sin(az_rad)
            span = float(t.get("long_shed_m", 4.0))
            slope = mesh.slope_deg_along_direction(ox, oy, dx, dy, span_m=span)
            clamped = max(-max_s, min(max_s, slope))
            target_m = max(-max_milli, min(max_milli, round(clamped * 1000)))
            if poly_world is not None or excl_world:
                poly_rot = [_rotate(x, y, az_rad) for x, y in poly_world] if poly_world is not None else None
                excl_rot = [[_rotate(x, y, az_rad) for x, y in ep] for ep in excl_world]
                final_slope = _find_best_permitted_slope(
                    t, tbl_label=t.get("name", tbl_idx), az_rad=az_rad, target_m=target_m,
                    max_milli=max_milli, max_base_slope_deg=max_base_slope_deg,
                    poly_rot=poly_rot, setback_m=setback_m, excl_rot=excl_rot, top_spacing_m=top_spacing_m,
                )
            else:
                final_slope = _q_slope(target_m)
            if abs(final_slope) > max_s:
                raise ValueError(f"Clamped base_slope_deg ({final_slope}) exceeds max_base_slope_deg ({max_base_slope_deg})")
            t["base_slope_deg"] = final_slope
        draped.append(t)
    return draped


def build_terrain_tracker_shading(
    mesh: TerrainMesh,
    *,
    tracker_count: int,
    pitch_ew_m: float,
    axis_azimuth_deg: float = 0.0,
    module_rows: int = 1,
    module_columns: int = 28,
    module_width_m: float = 1.134,
    module_length_m: float = 2.278,
    module_name: str = "PV Module",
    module_orient: str = "moPortrait",
    spacing_x_m: float = 0.02,
    spacing_y_m: float = 0.02,
    ground_clearance_m: float = 1.5,
    follow_slope: bool = True,
    max_axis_tilt_deg: float = 15.0,
    articulated_segments: int = 1,
    max_joint_angle_deg: float = 2.0,
    avoid_exceeding_slope: bool = False,
    obstacles: list[dict[str, Any]] | None = None,
    electrical_shading: Any = None,
    series_modules: int | None = None,
    is_half_cut: bool = False,
    version: str = SYNTH_VERSION,
) -> tuple[list[str], dict[str, Any]]:
    """Build a 3D pvShading scene with per-tracker draped pvShdArrayTracking + pvShdGround terrain."""
    from pvsyst_auto.scene.author import obstacle_profiles
    from pvsyst_auto.scene.partition import (
        compute_table_partition_dims,
        normalize_electrical_shading,
        shading_header_kwargs,
    )
    from pvsyst_auto.scene.reader import emit_shading_obstacles, pv_shading_header

    cfg = normalize_electrical_shading(electrical_shading)
    if module_orient == "moLandscape":
        dim_along_axis = module_length_m
        dim_across_axis = module_width_m
    else:
        dim_along_axis = module_width_m
        dim_across_axis = module_length_m
    long_shed = module_rows * dim_across_axis + max(0, module_rows - 1) * spacing_y_m
    larg_shed = module_columns * dim_along_axis + max(0, module_columns - 1) * spacing_x_m
    if int(articulated_segments) > 1 or avoid_exceeding_slope:
        from pvsyst_auto.scene.tracker_layout import build_tracker_3d_shading
        cx0 = 0.5 * (mesh.bounds["min_x"] + mesh.bounds["max_x"])
        cy0 = 0.5 * (mesh.bounds["min_y"] + mesh.bounds["max_y"])
        az_rad = math.radians(axis_azimuth_deg)
        step_dx, step_dy = math.cos(az_rad), -math.sin(az_rad)
        start_offset = -0.5 * (tracker_count - 1) * pitch_ew_m
        reg_tables = [{
            "name": f"TrackerRow{t_i + 1:02d}_T01", "row_index": t_i + 1,
            "module_rows": module_rows, "module_columns": module_columns, "module_count": module_rows * module_columns,
            "long_shed_m": long_shed, "larg_shed_m": larg_shed, "axis_azimuth_deg": axis_azimuth_deg, "axis_tilt_deg": 0.0,
            "origin_m": [cx0 + (start_offset + t_i * pitch_ew_m) * step_dx, cy0 + (start_offset + t_i * pitch_ew_m) * step_dy, ground_clearance_m],
        } for t_i in range(tracker_count)]
        lines_art, sum_art = build_tracker_3d_shading(
            reg_tables, module_name=module_name, module_width_m=module_width_m, module_length_m=module_length_m,
            module_orient=module_orient, spacing_x_m=spacing_x_m, spacing_y_m=spacing_y_m,
            ground_clearance_m=ground_clearance_m, obstacles=obstacles, terrain_mesh=mesh,
            terrain_opts={
                "drape_tables": True, "follow_slope": follow_slope, "max_axis_tilt_deg": max_axis_tilt_deg,
                "articulated_segments": articulated_segments, "max_joint_angle_deg": max_joint_angle_deg,
                "avoid_exceeding_slope": avoid_exceeding_slope, "pitch_m": pitch_ew_m,
            },
            electrical_shading=electrical_shading, series_modules=series_modules, is_half_cut=is_half_cut, version=version,
        )
        kept_mods = sum(int(t["module_columns"]) * module_rows for t in (sum_art or {}).get("trackers", []))
        if avoid_exceeding_slope and kept_mods != tracker_count * module_rows * module_columns:
            raise ValueError(
                f"avoid_exceeding_slope pruned regular DEM trackers ({kept_mods} of {tracker_count * module_rows * module_columns} modules remain); "
                "adjust max_axis_tilt_deg, max_joint_angle_deg, or target capacity to match terrain"
            )
        return lines_art, (sum_art or {})
    if cfg["mode"] == "partition":
        dx_mod, dy_mod, _, _ = compute_table_partition_dims(
            long_shed_m=long_shed,
            larg_shed_m=larg_shed,
            module_rows=module_rows,
            module_columns=module_columns,
            module_orient=module_orient,
            is_tracker=True,
            electrical_shading=cfg,
            series_modules=series_modules,
            is_half_cut=is_half_cut,
        )
    else:
        dx_mod = dim_across_axis + spacing_y_m
        dy_mod = larg_shed

    parsed_obstacles = obstacle_profiles(obstacles) if obstacles else []
    total_objs = tracker_count + 1 + len(parsed_obstacles)

    cx0 = 0.5 * (mesh.bounds["min_x"] + mesh.bounds["max_x"])
    cy0 = 0.5 * (mesh.bounds["min_y"] + mesh.bounds["max_y"])
    az_rad = math.radians(axis_azimuth_deg)
    # Tracker axis runs N-S (+y rotated by azimuth); rows step E-W (+x rotated by azimuth)
    axis_dx, axis_dy = math.sin(az_rad), math.cos(az_rad)
    step_dx, step_dy = math.cos(az_rad), -math.sin(az_rad)

    lines = pv_shading_header(
        "3D Terrain-draped horizontal N-S tracker shading scene",
        total_objs,
        **shading_header_kwargs(cfg),
    )

    tracker_summaries: list[dict[str, Any]] = []
    start_offset = -0.5 * (tracker_count - 1) * pitch_ew_m
    obj_idx = 0
    for t_idx in range(tracker_count):
        obj_idx += 1
        s_off = start_offset + t_idx * pitch_ew_m
        tx = cx0 + s_off * step_dx
        ty = cy0 + s_off * step_dy
        z_g, _ = mesh.sample(tx, ty)
        tz = z_g + ground_clearance_m
        axis_tilt = 0.0
        if follow_slope:
            axis_tilt = mesh.slope_deg_along_direction(tx, ty, axis_dx, axis_dy, span_m=larg_shed)
            axis_tilt = max(-max_axis_tilt_deg, min(max_axis_tilt_deg, axis_tilt))
        tracker_summaries.append({
            "index": t_idx + 1,
            "origin_m": [round(tx, 3), round(ty, 3), round(tz, 3)],
            "axis_tilt_deg": round(axis_tilt, 3),
        })
        lines.extend([
            f"      PVObject_{obj_idx}=pvShdArrayTracking",
            f"        Comment=Tracker #{t_idx + 1}",
            f"        Version={version}",
            "        Flags=$02208064",
            f"        NoObjCreated={obj_idx}",
            "        ColorTechn=$00FF0000",
            "        ColorSurf=$00FF9999",
            "        ColorBord=$00505050",
            f"        DOrigine={tx:.6f},{ty:.6f},{tz:.6f}",
            f"        DInclin={axis_tilt:.6f}",
            "        BaseSlope=0.000000",
            f"        DAzimut={axis_azimuth_deg:.6f}",
            "        Source=osPVsyst",
            "      NElemChamps=1",
            "      NoOrient=1",
            f"      PanneauPVName={module_name};{module_width_m:.3f};{module_length_m:.3f}",
            f"      ModSpacingX={spacing_x_m:.3f}",
            f"      ModSpacingY={spacing_y_m:.3f}",
            f"      NModInHeight={module_rows}",
            f"      NModInWidth={module_columns}",
            f"      ModuleOrient={module_orient}",
            f"      DXModule={dx_mod:.3f}",
            f"      DYModule={dy_mod:.3f}",
            f"        LongShed={long_shed:.6f}",
            f"        LargShed={larg_shed:.6f}",
            "        Cadre=0.000,0.000,0.000,0.000,",
            "        TypeOrigine=2",
            "        PitchNS=0.000",
            "        PitchEW=0.000",
            "        AxisOrig=2",
            "      End of PVObject pvShdArrayTracking",
        ])

    obj_idx += 1
    lines.extend(emit_pvshd_ground(mesh, object_index=obj_idx, version=SEED_RECORD_VERSION))

    lines.extend(emit_shading_obstacles(parsed_obstacles, start_index=obj_idx + 1))

    lines.extend([
        "    End of ListeObjets",
        "  End of PVObject pvShading",
    ])
    return lines, {
        "terrain": mesh.summary(),
        "tracker_count": tracker_count,
        "trackers": tracker_summaries,
    }
