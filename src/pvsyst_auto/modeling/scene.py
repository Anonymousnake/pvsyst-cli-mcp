"""Unified internal 3D scene representation bridging rooftop and ground-mount PV designs."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from typing import Any

from pvsyst_auto.modeling._ground_geometry import flat_layout, resolved_geometry, tracker_geometry
from pvsyst_auto.scene.author import _rotate_z

_MIN_AREA = 1e-8


def _finite_vec3(raw: Any, label: str) -> tuple[float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise ValueError(f"{label} must be a 3-element coordinate vector")
    vals = []
    for axis in raw:
        if isinstance(axis, bool) or not isinstance(axis, (int, float)) or not math.isfinite(float(axis)):
            raise ValueError(f"{label} must contain finite numbers")
        vals.append(float(axis))
    return (vals[0], vals[1], vals[2])


def _clean_key(raw: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(raw).strip())
    return cleaned.strip("_") or "item"


from pvsyst_auto.scene.geometry import cross as _cross, subtract as _sub


def _norm(v: tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _unit_normal(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> tuple[float, float, float] | None:
    cr = _cross(_sub(b, a), _sub(c, a))
    mag = _norm(cr)
    if mag <= _MIN_AREA:
        return None
    return (cr[0] / mag, cr[1] / mag, cr[2] / mag)


def _validate_mesh(
    vertices: tuple[tuple[float, float, float], ...],
    triangles: tuple[tuple[int, int, int], ...],
    label: str,
) -> list[str]:
    errs: list[str] = []
    n_verts = len(vertices)
    if n_verts < 3 or not triangles:
        errs.append(f"{label}: mesh requires at least 3 vertices and 1 triangle")
        return errs
    for idx, tri in enumerate(triangles):
        if len(tri) != 3 or any(type(v) is not int or not (0 <= v < n_verts) for v in tri):
            errs.append(f"{label}: triangle {idx} references out-of-range vertex index")
            continue
        if len({tri[0], tri[1], tri[2]}) != 3:
            errs.append(f"{label}: triangle {idx} repeats a vertex index")
            continue
        if _unit_normal(vertices[tri[0]], vertices[tri[1]], vertices[tri[2]]) is None:
            errs.append(f"{label}: triangle {idx} is degenerate (near-zero area)")
    return errs


def _transform_mesh_to_enu(
    raw_vertices: list[Any],
    raw_triangles: list[Any],
    turn_deg: float,
    label: str,
) -> tuple[tuple[tuple[float, float, float], ...], tuple[tuple[int, int, int], ...]]:
    verts = tuple(_rotate_z(_finite_vec3(v, f"{label}.vertex"), turn_deg) for v in raw_vertices)
    tris = tuple((int(f[0]), int(f[1]), int(f[2])) for f in raw_triangles)
    return verts, tris


@dataclass(frozen=True)
class SceneSurface:
    """One roof face, ground plane, or terrain mesh in ENU world coordinates (+X East, +Y North, +Z Up)."""

    surface_id: str
    name: str
    kind: str  # "roof_mesh" | "ground_plane" | "terrain"
    vertices: tuple[tuple[float, float, float], ...]
    triangles: tuple[tuple[int, int, int], ...]
    normal_enu: tuple[float, float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "name": self.name,
            "kind": self.kind,
            "vertex_count": len(self.vertices),
            "triangle_count": len(self.triangles),
        }


@dataclass(frozen=True)
class SceneTable:
    """One PV module table with fixed tilt or single-axis tracker motion bounds."""

    table_id: str
    name: str
    parent_surface_id: str
    orientation_id: int
    subarray_id: int
    mount_kind: str  # "fixed" | "tracker_hsat"
    tilt_deg: float
    azimuth_deg: float  # COLLADA / compass azimuth: North=0, East=90, South=180, West=270
    field_azimuth_deg: float  # PVsyst azimuth (South=0 in northern hemisphere)
    origin_enu: tuple[float, float, float]
    world_rotation_deg: float  # Z-rotation mapping table local (+X cols, +Y/+Z up-slope) into ENU
    module_rows: int
    module_columns: int
    module_orientation: str  # "portrait" | "landscape"
    module_width_m: float
    module_length_m: float
    row_spacing_m: float
    column_spacing_m: float
    tracker_axis_azimuth_deg: float | None = None
    tracker_phi_min_deg: float | None = None
    tracker_phi_max_deg: float | None = None
    represented_tables: int = 1  # Unlimited arrays have one aggregate grid per orientation.

    @property
    def module_count(self) -> int:
        return self.module_rows * self.module_columns

    def surface_normal_enu(self) -> tuple[float, float, float]:
        """Unit normal vector pointing out of the front PV surface in ENU coordinates."""
        tilt = math.radians(self.tilt_deg)
        local_n = (0.0, -math.sin(tilt), math.cos(tilt))
        return _rotate_z(local_n, self.world_rotation_deg)

    def cell_center_enu(self, row: int, col: int, *, normal_offset_m: float = 0.0) -> tuple[float, float, float]:
        """Return 3D ENU coordinates for 1-based (row, col) module center."""
        if not (1 <= row <= self.module_rows and 1 <= col <= self.module_columns):
            raise ValueError(f"Cell ({row}, {col}) outside table {self.name!r} ({self.module_rows}x{self.module_columns})")
        along = self.module_width_m if self.module_orientation == "landscape" else self.module_length_m
        across = self.module_length_m if self.module_orientation == "landscape" else self.module_width_m
        u = (col - 1) * (across + self.column_spacing_m) + 0.5 * across
        v = (row - 1) * (along + self.row_spacing_m) + 0.5 * along
        tilt = math.radians(self.tilt_deg)
        local_pt = (u, v * math.cos(tilt), v * math.sin(tilt))
        rot_pt = _rotate_z(local_pt, self.world_rotation_deg)
        px = self.origin_enu[0] + rot_pt[0]
        py = self.origin_enu[1] + rot_pt[1]
        pz = self.origin_enu[2] + rot_pt[2]
        if normal_offset_m != 0.0:
            nx, ny, nz = self.surface_normal_enu()
            px += nx * normal_offset_m
            py += ny * normal_offset_m
            pz += nz * normal_offset_m
        return (px, py, pz)

    def corner_points_enu(self) -> tuple[tuple[float, float, float], ...]:
        """Return the 4 ENU world corners of this table (low-left, low-right, high-right, high-left)."""
        along = self.module_width_m if self.module_orientation == "landscape" else self.module_length_m
        across = self.module_length_m if self.module_orientation == "landscape" else self.module_width_m
        col_span = self.module_columns * across + max(0, self.module_columns - 1) * self.column_spacing_m
        slope_span = self.module_rows * along + max(0, self.module_rows - 1) * self.row_spacing_m
        tilt = math.radians(self.tilt_deg)
        down = slope_span * math.cos(tilt)
        drop = slope_span * math.sin(tilt)
        local_corners = ((0.0, 0.0, 0.0), (col_span, 0.0, 0.0), (col_span, down, drop), (0.0, down, drop))
        out = []
        for pt in local_corners:
            rot = _rotate_z(pt, self.world_rotation_deg)
            out.append((self.origin_enu[0] + rot[0], self.origin_enu[1] + rot[1], self.origin_enu[2] + rot[2]))
        return tuple(out)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "table_id": self.table_id,
            "name": self.name,
            "parent_surface_id": self.parent_surface_id,
            "orientation_id": self.orientation_id,
            "subarray_id": self.subarray_id,
            "mount_kind": self.mount_kind,
            "tilt_deg": round(self.tilt_deg, 3),
            "field_azimuth_deg": round(self.field_azimuth_deg, 3),
            "grid": f"{self.module_rows}x{self.module_columns}",
            "module_count": self.module_count,
        }
        if self.mount_kind != "fixed":
            out["tracker_bounds_deg"] = [self.tracker_phi_min_deg, self.tracker_phi_max_deg]
        return out


@dataclass(frozen=True)
class SceneObstacle:
    """One 3D shading obstacle (building, wall, tree proxy, or custom mesh) in ENU coordinates."""

    obstacle_id: str
    name: str
    kind: str  # "building" | "wall" | "tree" | "mesh"
    vertices: tuple[tuple[float, float, float], ...]
    triangles: tuple[tuple[int, int, int], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "obstacle_id": self.obstacle_id,
            "name": self.name,
            "kind": self.kind,
            "vertex_count": len(self.vertices),
            "triangle_count": len(self.triangles),
        }


@dataclass(frozen=True)
class UnifiedScene:
    """Shared scene contract for rooftop meshes, ground .pvc imports, and regular ground layouts."""

    scene_id: str
    source_kind: str  # "house_mesh" | "ground_pvc" | "ground_regular"
    latitude_deg: float | None
    longitude_deg: float | None
    altitude_m: float
    anchor_azimuth_deg: float
    surfaces: tuple[SceneSurface, ...]
    tables: tuple[SceneTable, ...]
    obstacles: tuple[SceneObstacle, ...]
    mesh_preserved: bool = True
    validation_errors: tuple[str, ...] = ()

    @property
    def total_modules(self) -> int:
        return sum(t.module_count for t in self.tables)


def _stable_scene_id(source_kind: str, surface_ids: list[str], table_ids: list[str], obstacle_ids: list[str],
                     *, geometry: list | None = None) -> str:
    identity = {"source_kind": source_kind, "surfaces": surface_ids, "tables": table_ids, "obstacles": obstacle_ids}
    if geometry is not None:
        identity["geometry"] = geometry
    payload = json.dumps(
        identity,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"scene_{source_kind}_{hashlib.sha256(payload).hexdigest()[:12]}"


def _validate_scene(
    surfaces: tuple[SceneSurface, ...],
    tables: tuple[SceneTable, ...],
    obstacles: tuple[SceneObstacle, ...],
) -> tuple[str, ...]:
    errors: list[str] = []
    surface_ids = {s.surface_id for s in surfaces}
    if len(surface_ids) != len(surfaces):
        errors.append("Duplicate surface_id detected in scene")
    if len({t.table_id for t in tables}) != len(tables):
        errors.append("Duplicate table_id detected in scene")
    if len({o.obstacle_id for o in obstacles}) != len(obstacles):
        errors.append("Duplicate obstacle_id detected in scene")
    for surf in surfaces:
        if surf.vertices or surf.triangles:
            errors.extend(_validate_mesh(surf.vertices, surf.triangles, f"surface:{surf.name}"))
    for obs in obstacles:
        errors.extend(_validate_mesh(obs.vertices, obs.triangles, f"obstacle:{obs.name}"))
    for tbl in tables:
        if tbl.parent_surface_id and tbl.parent_surface_id not in surface_ids:
            errors.append(f"table:{tbl.name} references unknown parent surface {tbl.parent_surface_id!r}")
        if tbl.module_rows < 1 or tbl.module_columns < 1:
            errors.append(f"table:{tbl.name} requires positive module_rows and module_columns")
        if tbl.mount_kind == "tracker_hsat":
            if tbl.tracker_phi_min_deg is None or tbl.tracker_phi_max_deg is None:
                errors.append(f"table:{tbl.name} tracker requires explicit tracker_phi_min_deg and tracker_phi_max_deg")
            elif tbl.tracker_phi_min_deg >= tbl.tracker_phi_max_deg:
                errors.append(f"table:{tbl.name} tracker_phi_min_deg must be less than tracker_phi_max_deg")
    return tuple(errors)


def build_scene_from_house(
    pocket: dict[str, Any],
    tables: list[dict[str, Any]],
    obstacles: list[dict[str, Any]] | None,
    source: dict[str, Any],
    modules: dict[str, Any],
) -> UnifiedScene:
    """Build a UnifiedScene in ENU coordinates from validated house meshes, tables, and obstacles."""
    site = source.get("site") or {}
    raw_lat = site.get("latitude")
    raw_lon = site.get("longitude")
    lat = float(raw_lat) if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and math.isfinite(float(raw_lat)) else None
    lon = float(raw_lon) if isinstance(raw_lon, (int, float)) and not isinstance(raw_lon, bool) and math.isfinite(float(raw_lon)) else None
    alt = float(site.get("altitude", 0.0))
    anchor_azim = float(source.get("azimuth_deg", 180.0))
    # Matches author.py:758 COLLADA SceneRoot Z-rotation into ENU (+X East, +Y North, +Z Up).
    turn_enu = 180.0 - anchor_azim

    orientations = source.get("orientations") or []
    by_orient: dict[int, list[dict[str, Any]]] = {}
    for item in orientations:
        by_orient.setdefault(int(item["id"]), []).append(item)

    surfaces: list[SceneSurface] = []
    surface_by_name: dict[str, str] = {}
    for mesh in pocket.get("meshes") or ():
        name = str(mesh["name"])
        sid = f"surface/house/{_clean_key(name)}"
        verts, tris = _transform_mesh_to_enu(mesh["vertices"], mesh["triangles"], turn_enu, f"house.{name}")
        normal = _unit_normal(verts[tris[0][0]], verts[tris[0][1]], verts[tris[0][2]]) if tris else None
        surfaces.append(SceneSurface(surface_id=sid, name=name, kind="roof_mesh", vertices=verts, triangles=tris, normal_enu=normal))
        surface_by_name[name] = sid

    scene_tables: list[SceneTable] = []
    for idx, tbl in enumerate(tables, 1):
        tname = str(tbl.get("name", f"PVTable{idx}"))
        roof_name = str(tbl.get("roof_mesh", ""))
        parent_id = surface_by_name.get(roof_name, surfaces[0].surface_id if surfaces else "surface/house/default")
        oid = int(tbl.get("orientation_id", 1))
        if "source_subarray_id" in tbl:
            sub_id = int(tbl["source_subarray_id"])
        elif orientations:
            matches = by_orient.get(oid) or []
            sub_id = int(matches[0].get("subarray_id", oid)) if len(matches) == 1 else oid
        else:
            sub_id = 1
        table_azim = float(tbl.get("azimuth_deg", anchor_azim))
        field_azim = (table_azim - 180.0 + 180.0) % 360.0 - 180.0
        local_origin = _finite_vec3(tbl.get("origin_m", [0.0, 0.0, 0.0]), f"table.{tname}.origin_m")
        origin_enu = _rotate_z(local_origin, turn_enu)
        local_rot = float(tbl.get("rotation_deg", 0.0))
        world_rot = turn_enu + local_rot
        panel = tbl.get("module_geometry") or modules
        tid = f"table/{_clean_key(roof_name or 'house')}/{_clean_key(tname)}"
        scene_tables.append(
            SceneTable(
                table_id=tid,
                name=tname,
                parent_surface_id=parent_id,
                orientation_id=oid,
                subarray_id=sub_id,
                mount_kind="fixed",
                tilt_deg=float(tbl["tilt_deg"]),
                azimuth_deg=table_azim,
                field_azimuth_deg=field_azim,
                origin_enu=origin_enu,
                world_rotation_deg=world_rot,
                module_rows=int(tbl["module_rows"]),
                module_columns=int(tbl["module_columns"]),
                module_orientation=str(tbl["orientation"]),
                module_width_m=float(panel["width_m"]),
                module_length_m=float(panel["length_m"]),
                row_spacing_m=float(tbl.get("row_spacing_m", 0.0)),
                column_spacing_m=float(tbl.get("column_spacing_m", 0.0)),
            )
        )

    scene_obstacles: list[SceneObstacle] = []
    for obs in obstacles or ():
        oname = str(obs["name"])
        okind = str(obs["kind"])
        oid_str = f"obstacle/{_clean_key(okind)}/{_clean_key(oname)}"
        verts, tris = _transform_mesh_to_enu(obs["vertices"], obs["triangles"], turn_enu, f"obstacle.{oname}")
        scene_obstacles.append(SceneObstacle(obstacle_id=oid_str, name=oname, kind=okind, vertices=verts, triangles=tris))

    surf_t, tbl_t, obs_t = tuple(surfaces), tuple(scene_tables), tuple(scene_obstacles)
    errs = _validate_scene(surf_t, tbl_t, obs_t)
    scene_id = _stable_scene_id("house_mesh", [s.surface_id for s in surf_t], [t.table_id for t in tbl_t], [o.obstacle_id for o in obs_t])
    return UnifiedScene(
        scene_id=scene_id,
        source_kind="house_mesh",
        latitude_deg=lat,
        longitude_deg=lon,
        altitude_m=alt,
        anchor_azimuth_deg=anchor_azim,
        surfaces=surf_t,
        tables=tbl_t,
        obstacles=obs_t,
        mesh_preserved=True,
        validation_errors=errs,
    )


def _is_paired_dome_orientations(orientations: list[dict[str, Any]]) -> bool:
    if len(orientations) != 2:
        return False
    a, b = orientations
    ta, tb = float(a.get("tilt_deg", 0.0)), float(b.get("tilt_deg", 0.0))
    if ta <= 0.0 or abs(ta - tb) > 1e-3:
        return False
    aa, ab = float(a.get("azimuth_deg", 0.0)), float(b.get("azimuth_deg", 0.0))
    return abs(((aa - ab) % 360.0) - 180.0) <= 1e-3


def build_scene_from_ground(
    *,
    latitude_deg: float | None = None,
    longitude_deg: float | None = None,
    altitude_m: float = 0.0,
    orientations: list[dict[str, Any]],
    source_kind: str = "ground_regular",
    multi_layout: dict[str, Any] | None = None,
    module_width_m: float = 1.134,
    module_length_m: float = 2.278,
    tracker_spec: dict[str, Any] | None = None,
) -> UnifiedScene:
    """Build a UnifiedScene summary for regular ground arrays or imported .pvc ground scenes."""
    ground_id = "surface/ground/site"
    surfaces = (
        SceneSurface(
            surface_id=ground_id,
            name="GroundSite",
            kind="terrain" if source_kind == "ground_pvc" else "ground_plane",
            vertices=(),
            triangles=(),
            normal_enu=(0.0, 0.0, 1.0),
        ),
    )
    is_tracker = isinstance(tracker_spec, dict) and bool(tracker_spec)
    mount_kind = "tracker_hsat" if is_tracker else "fixed"
    tables: list[SceneTable] = []
    dx = dy = 0.0
    panel_orientation = 'portrait'
    geometry_tokens = []
    is_dome = False
    if multi_layout and multi_layout.get("sub_orientations"):
        from pvsyst_auto.scene.orientations import build_multi_orient_3d_tables
        multi_layout = flat_layout(multi_layout)
        dx, dy = (float(multi_layout.get(key, 0.02)) for key in ('spacing_x_m', 'spacing_y_m'))
        panel_orientation = multi_layout.get('module_orientation', 'portrait')
        entries = []
        for orient, zone in zip(orientations, multi_layout['sub_orientations']):
            entries.append({**zone, **orient, 'module_count': orient['modules_assigned'],
                            'pitch_m': zone.get('pitch_m', multi_layout.get('pitch_m', 10.0)),
                            'shed_count': zone.get('shed_count', multi_layout.get('shed_count', 10))})
        orientations = build_multi_orient_3d_tables(
            entries, module_width_m=module_width_m, module_length_m=module_length_m,
            module_orient='moLandscape' if panel_orientation == 'landscape' else 'moPortrait',
            spacing_x_m=dx, spacing_y_m=dy, default_rows=multi_layout.get('module_rows', 2),
            default_clearance_m=multi_layout.get('ground_clearance_m', 0.5))
    elif multi_layout is not None or tracker_spec:
        # Regular ground layouts share the module dimensions supplied by the resolved design.
        # A tracker also carries the canonical resolved layout in tracker_spec.
        layout = flat_layout(tracker_spec if is_tracker else multi_layout)
        is_dome = (not is_tracker) and (
            any(k in layout for k in ("dome_wiring", "top_spacing_m"))
            or _is_paired_dome_orientations(orientations)
        )
        scope = "ground_tracker" if is_tracker else ("ground_dome" if is_dome else "ground_sheds")
        geometry = resolved_geometry(scope, layout, module_width_m, module_length_m)
        geometry.update({k: layout[k] for k in ("shed_count", "top_spacing_m") if k in layout})
        orientations = [{**geometry, **orient} for orient in orientations]
        panel_orientation = layout.get("module_orientation", "portrait")
    face_mult = 2 if (is_dome and len(orientations) == 1) else 1
    for idx, orient in enumerate(orientations, 1):
        oid = int(orient.get("orientation_id", idx))
        tilt = float(orient.get("tilt_deg", 0.0))
        field_azim = float(orient.get("azimuth_deg", 0.0))
        if is_tracker:
            tracker = tracker_geometry(tracker_spec, field_azim)
            field_azim = float(tracker["axis_azimuth_deg"])
        compass_azim = (180.0 + field_azim) % 360.0
        n_mods = max(1, int(orient.get("modules_assigned", orient.get("module_total", 1))))
        tname = orient.get('name', f'GroundOrient{oid}')
        west, south, up = orient.get('origin_m', (0.0, 0.0, 0.0))
        rows = int(orient.get("module_rows", 1))
        columns = orient.get("module_columns")
        if columns is None:
            # An aggregate grid represents all wired modules, not one full grid per shed.
            if rows < 1 or n_mods % rows:
                rows = 1
            columns = n_mods // rows
        geometry_tokens.append({k: orient[k] for k in ("module_rows", "pitch_m", "collector_width_m", "top_spacing_m")
                                if orient.get(k) is not None})
        if orient.get("table_count") is not None:
            rep_tables = max(1, int(orient["table_count"]))
        elif orient.get("shed_count") is not None:
            rep_tables = max(1, int(orient["shed_count"])) * face_mult
        else:
            rep_tables = face_mult
        tables.append(
            SceneTable(
                table_id=f"table/ground/{_clean_key(tname)}",
                name=tname,
                parent_surface_id=ground_id,
                orientation_id=oid,
                subarray_id=int(orient.get("subarray_id", oid)),
                mount_kind=mount_kind,
                tilt_deg=0.0 if is_tracker else tilt,
                azimuth_deg=compass_azim,
                field_azimuth_deg=field_azim,
                origin_enu=(-west, -south, up),
                world_rotation_deg=180.0 - compass_azim,
                module_rows=rows,
                module_columns=int(columns),
                represented_tables=rep_tables,
                module_orientation=panel_orientation,
                module_width_m=float(module_width_m),
                module_length_m=float(module_length_m),
                row_spacing_m=dy,
                column_spacing_m=dx,
                tracker_axis_azimuth_deg=field_azim if is_tracker else None,
                tracker_phi_min_deg=float(tracker["min_phi_deg"]) if is_tracker else None,
                tracker_phi_max_deg=float(tracker["max_phi_deg"]) if is_tracker else None,
            )
        )
    tbl_t = tuple(tables)
    errs = _validate_scene(surfaces, tbl_t, ())
    scene_id = _stable_scene_id(source_kind, [ground_id], [t.table_id for t in tbl_t], [],
                                geometry=[(asdict(t), token) for t, token in zip(tbl_t, geometry_tokens)])
    return UnifiedScene(
        scene_id=scene_id,
        source_kind=source_kind,
        latitude_deg=float(latitude_deg) if latitude_deg is not None else None,
        longitude_deg=float(longitude_deg) if longitude_deg is not None else None,
        altitude_m=float(altitude_m),
        anchor_azimuth_deg=tables[0].azimuth_deg if tables else 180.0,
        surfaces=surfaces,
        tables=tbl_t,
        obstacles=(),
        mesh_preserved=False,
        validation_errors=errs,
    )


def scene_summary(scene: UnifiedScene) -> dict[str, Any]:
    """Return a compact, user-friendly scene summary for tool responses."""
    tracker = next((t for t in scene.tables if t.mount_kind == "tracker_hsat"), None)
    return {
        "scene_id": scene.scene_id,
        "source_kind": scene.source_kind,
        "surface_count": len(scene.surfaces),
        "table_count": sum(t.represented_tables for t in scene.tables),
        "obstacle_count": len(scene.obstacles),
        "total_modules": scene.total_modules,
        "mount_kinds": sorted({t.mount_kind for t in scene.tables}),
        **({"tracker": {
            "axis_azimuth_deg": tracker.tracker_axis_azimuth_deg,
            "min_phi_deg": tracker.tracker_phi_min_deg,
            "max_phi_deg": tracker.tracker_phi_max_deg,
        }} if tracker is not None else {}),
        "mesh_preserved": scene.mesh_preserved,
        **({"validation_errors": list(scene.validation_errors)} if scene.validation_errors else {}),
    }
