"""Roof packing and coordinate conversion shared by the spatial resolver."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import math

from pvsyst_auto.modeling.scene import SceneTable, build_scene_from_house
from pvsyst_auto.modeling.wiring import _collect_occluders, compute_table_shadow_matrix
from pvsyst_auto.scene.author import house_profile, obstacle_profiles
from pvsyst_auto.scene.exclusions import validate_exclusion_zones
from pvsyst_auto.scene.roof_geometry import (
    ensure_ccw,
    extract_mesh_roof_surface,
    make_support_plane_mesh,
    obstacle_cutout_polygons,
    rotate_obstacles_xy,
    rotate_xy,
)
from pvsyst_auto.scene.roof_layout import _pack_roof_grid

from pvsyst_auto.contracts.layout import PhysicalLayout, PhysicalRoof


@dataclass(frozen=True)
class Block:
    roof: PhysicalRoof
    table: SceneTable

    @property
    def plane(self) -> tuple[float, float]:
        return self.table.tilt_deg, round(field_azimuth(-self.table.world_rotation_deg), 6)


@dataclass(frozen=True)
class Cell:
    id: str
    block: Block
    row: int
    col: int
    center: tuple[float, float, float]
    shade: tuple[int, ...] | None
    shade_fraction: float | None

    @property
    def plane(self) -> tuple[float, float]:
        return self.block.plane

    @property
    def building(self) -> str:
        return self.block.roof.building_id


def field_azimuth(deg: float) -> float:
    return (deg + 180.0) % 360.0 - 180.0


def rotated(point, deg: float) -> list[float]:
    x, y = rotate_xy(point[0], point[1], deg)
    return [round(x, 6), round(y, 6), round(point[2], 6)]


def _identity(prefix: str, *parts) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return prefix + sha256(raw).hexdigest()[:24]


def _point(origin, u, v, along_u, along_v):
    return tuple(origin[i] + u * along_u[i] + v * along_v[i] for i in range(3))


def _dot(left, right):
    return math.fsum(a * b for a, b in zip(left, right))


def _roof_blocks(roof: PhysicalRoof, meshes, obstacles, modules, latitude):
    ctx = extract_mesh_roof_surface(meshes, roof_mesh_name=roof.roof_mesh)
    if ctx["tilt_deg"] > 60:
        raise ValueError(f"Roof {roof.roof_mesh!r} is steeper than 60 degrees")
    if any(round(s, 3) != s for s in (roof.row_spacing_m, roof.column_spacing_m)):
        raise ValueError(f"Roof {roof.roof_mesh!r} spacing must be representable in whole millimetres")

    o, u, v = ctx["origin_3d"], ctx["u_hat"], ctx["v_hat"]
    floor_tilt = ctx["tilt_deg"]
    tilt, rotation = floor_tilt, ctx["rotation_deg"]
    polygon, holes = ctx["polygon_uv"], ctx["hole_polygons_uv"]
    across, along = modules["width_m"], modules["length_m"]
    if roof.orientation == "landscape":
        across, along = along, across
    tilted = roof.mount == "flat_tilted"
    if tilted or (floor_tilt == 0 and roof.azimuth_deg is not None):
        if floor_tilt != 0:
            raise ValueError(f"Roof {roof.roof_mesh!r} requires a flat support for flat_tilted")
        rotation = -field_azimuth(roof.azimuth_deg or 0)
        polygon = [rotate_xy(x, y, -rotation) for x, y in polygon]
        holes = [[rotate_xy(x, y, -rotation) for x, y in hole] for hole in holes]
        u = (*rotate_xy(1, 0, rotation), 0.0)
        v = (*rotate_xy(0, 1, rotation), 0.0)
    if tilted:
        tilt = float(roof.tilt_deg if roof.tilt_deg is not None else 15.0)
        angle = math.radians(tilt)
        depth = along * math.cos(angle)
        alt = max(12.0, min(60.0, 90.0 - abs(latitude or 31.2) - 23.45))
        pitch = roof.pitch_m if roof.pitch_m is not None else depth + max(
            0.3, along * math.sin(angle) / math.tan(math.radians(alt))
        )
        if pitch <= depth + 0.05:
            raise ValueError(f"Roof {roof.roof_mesh!r} pitch_m must exceed projected panel depth by 0.05 m")
    else:
        if roof.pitch_m is not None or roof.tilt_deg is not None:
            raise ValueError(f"Roof {roof.roof_mesh!r} flush mounting takes tilt from its mesh and has no pitch_m")
        if floor_tilt and roof.azimuth_deg is not None and abs(field_azimuth(roof.azimuth_deg + rotation)) > 1e-5:
            raise ValueError(f"Roof {roof.roof_mesh!r} flush azimuth_deg conflicts with the mesh")
        depth, pitch = along, along + roof.row_spacing_m

    cutouts = validate_exclusion_zones(roof.access_corridors) + validate_exclusion_zones(roof.exclusion_zones)
    cutouts.extend(obstacle_cutout_polygons(
        obstacles, roof_z_floor=ctx["z_floor"] - 0.1,
        clearance_m=roof.obstacle_clearance_m if roof.obstacle_clearance_m is not None else 0.2,
    ))
    cos_floor = math.cos(math.radians(floor_tilt))
    # Vertical projection keeps setbacks and cutouts aligned with their original ENU XY footprints.
    uv_cutouts = [[(_dot((x - o[0], y - o[1]), u[:2]),
                   _dot((x - o[0], y - o[1]), v[:2]) / (cos_floor * cos_floor))
                  for x, y in zone] for zone in cutouts]
    # Anchor the packing grid independently of whichever triangle came first.
    du, dv = min(x for x, _ in polygon), min(y for _, y in polygon)
    o = _point(o, du, dv, u, v)
    def local(poly):
        return [(round(x - du, 8), round(y - dv, 8)) for x, y in poly]

    setback = roof.setback_m if roof.setback_m is not None else 0.3
    blocks = _pack_roof_grid(
        ensure_ccw(local(polygon)), cutouts=[local(z) for z in (*holes, *uv_cutouts)],
        setback_m=setback / cos_floor, cell_w=across, cell_along=depth, column_spacing_m=roof.column_spacing_m,
        row_pitch_m=pitch, merge_rows=not tilted, max_table_columns=roof.max_table_columns, max_tables=1025,
    )
    if len(blocks) >= 1025 or sum(b["modules"] for b in blocks) > 20000:
        raise ValueError(f"Roof {roof.roof_mesh!r} exceeds the candidate planning limit (1024 blocks or 20000 cells)")
    result = []
    for packed in sorted(blocks, key=lambda b: (b["v0"], b["u0"], b["rows"], b["cols"])):
        x, y, z = _point(o, packed["u0"], packed["v0"], u, v)
        mount_clearance = roof.mounting_clearance_m / math.cos(math.radians(tilt))
        origin = tuple(rotated((x, y, z + mount_clearance + (0.05 if tilted else 0.0)), 0))
        name = _identity("G-", roof.building_id, roof.roof_mesh, origin, rotation, tilt)
        table = SceneTable(
            table_id=name, name=name, parent_surface_id=roof.roof_mesh,
            orientation_id=1, subarray_id=1, mount_kind="fixed", tilt_deg=tilt,
            azimuth_deg=(180.0 - rotation) % 360.0, field_azimuth_deg=field_azimuth(-rotation),
            origin_enu=origin, world_rotation_deg=rotation, module_rows=packed["rows"],
            module_columns=packed["cols"], module_orientation=roof.orientation,
            module_width_m=modules["width_m"], module_length_m=modules["length_m"],
            row_spacing_m=roof.row_spacing_m, column_spacing_m=roof.column_spacing_m,
        )
        result.append(Block(roof, table))
    return result


def pack_cells(spec, options: PhysicalLayout, modules, latitude):
    house = house_profile(spec["house"])
    obstacles = spec.get("obstacles")
    obstacle_meshes = obstacle_profiles(obstacles, existing_names=[m["name"] for m in house["meshes"]])
    roofs = sorted(options.roofs, key=lambda r: (r.building_id, r.roof_mesh))
    if len({r.roof_mesh.casefold() for r in roofs}) != len(roofs):
        raise ValueError("Each roof_mesh may occur only once in physical_layout.roofs")
    blocks, availability = [], []
    for roof in roofs:
        roof_blocks = _roof_blocks(roof, house["meshes"], obstacles or [], modules, latitude)
        blocks.extend(roof_blocks)
        availability.append({"building_id": roof.building_id, "roof_mesh": roof.roof_mesh,
                             "available_positions": sum(b.table.module_count for b in roof_blocks)})
    if sum(row["available_positions"] for row in availability) > 20000:
        raise ValueError("physical_layout exceeds the total planning limit of 20000 candidate cells")

    occluders = None
    if latitude is not None and blocks:
        scene = build_scene_from_house(house, [], obstacle_meshes, {"site": {"latitude": latitude}}, modules)
        # Use fixed house and obstacle meshes so unused draft tables do not cast candidate shadows.
        occluders = _collect_occluders(scene)
    cells = {}
    for block in blocks:
        table = block.table
        matrix, weights = compute_table_shadow_matrix(scene, table, occluders) if occluders is not None else ({}, [])
        total_weight = math.fsum(weights)
        for row in range(1, table.module_rows + 1):
            for col in range(1, table.module_columns + 1):
                # Millimetre grid identity tolerates harmless native rounding and table re-partitioning.
                center = tuple(round(x, 6) for x in table.cell_center_enu(row, col))
                key = _identity("M-", block.roof.building_id, block.roof.roof_mesh,
                                tuple(round(x * 1000) for x in center), block.plane, block.roof.orientation)
                if key in cells:
                    raise ValueError(f"Coincident or indistinguishable physical module positions at {center}")
                shade = tuple(matrix[row, col]) if total_weight else None
                fraction = math.fsum(w * bit for w, bit in zip(weights, shade)) / total_weight if shade is not None else None
                cells[key] = Cell(key, block, row, col, center, shade, fraction)
    return house, cells, availability


def table_origin(table: SceneTable, row: int, col: int):
    across, along = table.module_width_m, table.module_length_m
    if table.module_orientation == "landscape":
        across, along = along, across
    tilt = math.radians(table.tilt_deg)
    down = (row - 1) * (along + table.row_spacing_m)
    dx, dy = rotate_xy((col - 1) * (across + table.column_spacing_m), down * math.cos(tilt), table.world_rotation_deg)
    return (table.origin_enu[0] + dx, table.origin_enu[1] + dy, table.origin_enu[2] + down * math.sin(tilt))


def rectangles(block_cells, owners):
    """Cover the chosen cells with native rectangular tables of one owner each."""
    available = {(cell.row, cell.col): cell for cell in block_cells}
    while available:
        row, col = min(available)
        owner = owners[available[row, col].id]
        def matches(r, c):
            cell = available.get((r, c))
            return cell is not None and owners[cell.id] == owner

        cols, rows = 1, 1
        while matches(row, col + cols):
            cols += 1
        while all(matches(row + rows, c) for c in range(col, col + cols)):
            rows += 1
        members = [available.pop((r, c)) for r in range(row, row + rows) for c in range(col, col + cols)]
        yield row, col, rows, cols, owner, members


def native_table(block: Block, row, col, rows, cols, anchor, name):
    table = block.table
    origin_enu = table_origin(table, row, col)
    origin = rotated(origin_enu, anchor)
    roof_mesh = block.roof.roof_mesh
    support = None
    if block.roof.mount == "flat_tilted":
        roof_mesh = "Support-" + name
        arm = table.module_width_m if table.module_orientation == "portrait" else table.module_length_m
        along = table.module_length_m if table.module_orientation == "portrait" else table.module_width_m
        span = cols * arm + (cols - 1) * table.column_spacing_m
        normal_gap = block.roof.mounting_clearance_m / math.cos(math.radians(table.tilt_deg))
        support_origin = [origin[0], origin[1], origin[2] - normal_gap]
        support = make_support_plane_mesh(roof_mesh, support_origin, span, along, table.tilt_deg, anchor + table.world_rotation_deg)
    return ({"name": name, "roof_mesh": roof_mesh, "origin_m": origin,
             "module_rows": rows, "module_columns": cols, "orientation": table.module_orientation,
             "row_spacing_m": table.row_spacing_m, "column_spacing_m": table.column_spacing_m}, support)


def native_house(house, obstacles, anchor):
    meshes = [mesh | {"vertices": [rotated(pt, anchor) for pt in mesh["vertices"]]} for mesh in house["meshes"]]
    return {"kind": "mesh", "meshes": meshes}, rotate_obstacles_xy(obstacles or [], 0, 0, anchor)
