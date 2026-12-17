"""Pure-stdlib ASCII .dxf parser extracting site polygon, exclusion zones, 3D obstacles, and terrain."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.scene._cad_coverage import (
    CadCoverage,
    DXF_DEFAULT_OBSTACLE_HEIGHT_M,
    check_obstacle_capacity,
    dxf_units_name,
    select_dxf_boundary,
)
from pvsyst_auto.scene.author import MAX_OBSTACLES, obstacle_profiles
from pvsyst_auto.scene.dxf_geometry import (
    _apply_mat,
    _discretize_arc,
    _discretize_bulge_chain,
    _discretize_circle,
    _discretize_ellipse,
    _discretize_spline,
    _extrude_3d_prism,
    _insert_matrix,
    _mat_identity,
    _mat_mul,
    _ocs_matrix,
    _simplify_closed_polygon,
    _stitch_open_loops,
)
from pvsyst_auto.scene.exclusions import MAX_EXCLUSION_ZONES, is_self_intersecting_polygon, polygon_area, round_closed_polygon, validate_exclusion_zones
from pvsyst_auto.scene.reader import validate_site_polygon
from pvsyst_auto.validation import finite_number as _finite

MAX_DXF_BYTES = 64 * 1024 * 1024
MAX_DXF_TERRAIN_POINTS = 2500
MAX_DXF_INSERT_DEPTH = 8
MAX_DXF_ENTITIES = 50000
MAX_DXF_VERTICES = 500_000

_INSUNITS_TO_M: dict[int, float] = {
    0: 1.0, 1: 0.0254, 2: 0.3048, 3: 1609.344, 4: 0.001, 5: 0.01,
    6: 1.0, 7: 1000.0, 8: 1e-6, 9: 0.0254 / 1000.0, 10: 0.9144, 14: 0.1,
}
_EXCLUSION_RE = re.compile(r"(?:excl|keepout|road|pad|pond|buffer|void|hole|no_?pv)", re.I)
_BOUNDARY_RE = re.compile(r"(?:bound|site|parcel|perimet|fence|property|pv_?area|limit)", re.I)
_OBSTACLE_RE = re.compile(r"(?:obst|bldg|build|shade|shadow|tree|struct|wall)", re.I)
_TERRAIN_RE = re.compile(r"(?:topo|terrain|dtm|dem|contour|elev|ground|grade|surf)", re.I)
_DXF_LAYER_ROLES = frozenset(("boundary", "obstacles", "terrain", "exclusions"))


def read_bounded_cad_bytes(workspace: Path, filename: str, expected_ext: str) -> tuple[Path, bytes]:
    """Read a workspace UserData CAD file enforcing 64 MiB ceiling and extension safety."""
    path = workspace_file(workspace, "UserData", filename, expected_ext)
    if not path.is_file():
        raise ValueError(f"CAD file not found in workspace UserData: {filename}")
    if path.stat().st_size > MAX_DXF_BYTES:
        raise ValueError(f"CAD file exceeds 64 MiB limit: {filename}")
    with path.open("rb") as handle:
        raw = handle.read(MAX_DXF_BYTES + 1)
    if len(raw) > MAX_DXF_BYTES:
        raise ValueError(f"CAD file exceeds 64 MiB limit: {filename}")
    return path, raw


def downsample_xyz_points(points: list[tuple[float, float, float]], limit: int = MAX_DXF_TERRAIN_POINTS) -> list[list[float]]:
    """Deduplicate XYZ points at 1 cm XY tolerance and bound to limit."""
    seen: dict[tuple[int, int], tuple[float, float, float]] = {}
    for x, y, z in points:
        key = (round(x * 100.0), round(y * 100.0))
        if key not in seen:
            seen[key] = (x, y, z)
    deduped = list(seen.values())
    if len(deduped) > limit:
        step = len(deduped) / limit
        deduped = [deduped[int(i * step)] for i in range(limit)]
    return [[round(x, 4), round(y, 4), round(z, 4)] for x, y, z in deduped]


def normalize_dxf_layers(dxf_layers: dict[str, Any] | None) -> dict[str, set[str]]:
    """Validate and case-fold optional DXF layer role mapping."""
    if dxf_layers is None:
        return {}
    if not isinstance(dxf_layers, dict):
        raise ValueError("dxf_layers must be an object mapping boundary/exclusions/obstacles/terrain to layer names")
    out: dict[str, set[str]] = {}
    for role, val in dxf_layers.items():
        if role not in _DXF_LAYER_ROLES:
            raise ValueError(
                f"Unsupported dxf_layers role {role!r}; choose 'boundary', 'exclusions', 'obstacles', or 'terrain'"
            )
        names = [val] if isinstance(val, str) else val if isinstance(val, list) else None
        if names is None or not names or any(not isinstance(s, str) or not s.strip() for s in names):
            raise ValueError(f"dxf_layers.{role} must be a non-empty layer name or list of layer names")
        out[role] = {s.strip().casefold() for s in names}
    return out


def _classify_layer(layer: str, role_map: dict[str, set[str]]) -> str | None:
    lf = layer.casefold()
    for role in ("boundary", "exclusions", "obstacles", "terrain"):
        if lf in role_map.get(role, ()):
            return role
    for role, pattern in (
        ("exclusions", _EXCLUSION_RE), ("boundary", _BOUNDARY_RE),
        ("terrain", _TERRAIN_RE), ("obstacles", _OBSTACLE_RE),
    ):
        if role not in role_map and pattern.search(layer):
            return role
    return None


def _expand_dxf_entities(raw_entities: list[dict[str, Any]], blocks: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Expand top-level entities and nested BLOCK/INSERT references into concrete entities."""
    expanded: list[dict[str, Any]] = []
    entity_counts: dict[str, int] = {}
    work_steps, vertex_steps = [0], [0]

    def _charge_verts(n: int) -> None:
        vertex_steps[0] += n
        if vertex_steps[0] > MAX_DXF_VERTICES:
            raise ValueError(f"DXF expanded vertex count exceeded ceiling ({MAX_DXF_VERTICES})")

    def _walk(items: list[dict[str, Any]], mat: tuple[tuple[float, float, float, float], ...], parent_layer: str, depth: int, active: set[str]) -> None:
        for ent in items:
            work_steps[0] += 1
            if work_steps[0] > MAX_DXF_ENTITIES:
                raise ValueError(f"DXF entity/INSERT expansion exceeded maximum budget ({MAX_DXF_ENTITIES})")
            t, raw_layer = ent["type"], ent.get("layer", "0")
            layer = parent_layer if (raw_layer == "0" and parent_layer != "0") else raw_layer
            if t == "INSERT":
                entity_counts["INSERT"] = entity_counts.get("INSERT", 0) + 1
                rows, cols = int(ent.get("rows", 1)), int(ent.get("cols", 1))
                if rows < 1 or cols < 1:
                    raise ValueError("DXF INSERT rows and cols must be >= 1")
                if rows * cols > MAX_DXF_ENTITIES or work_steps[0] + rows * cols > MAX_DXF_ENTITIES:
                    raise ValueError(f"DXF INSERT array ({rows}x{cols}) exceeds maximum expansion budget ({MAX_DXF_ENTITIES})")
                bkey = ent["name"].casefold()
                blk = blocks.get(bkey)
                if blk is None or bkey in active:
                    continue
                if depth >= MAX_DXF_INSERT_DEPTH:
                    raise ValueError(f"DXF INSERT nesting depth exceeded maximum ({MAX_DXF_INSERT_DEPTH})")
                rot = ent["rot"]
                c, s = math.cos(math.radians(rot)), math.sin(math.radians(rot))
                m_ocs = _ocs_matrix(ent.get("nx", 0.0), ent.get("ny", 0.0), ent.get("nz", 1.0))
                active.add(bkey)
                try:
                    for ir in range(rows):
                        for ic in range(cols):
                            work_steps[0] += 1
                            if work_steps[0] > MAX_DXF_ENTITIES:
                                raise ValueError(f"DXF entity/INSERT expansion exceeded maximum budget ({MAX_DXF_ENTITIES})")
                            dx, dy = ic * ent["col_sp"] * c - ir * ent["row_sp"] * s, ic * ent["col_sp"] * s + ir * ent["row_sp"] * c
                            m_ins = _insert_matrix(tuple(blk["base"]), (ent["x"] + dx, ent["y"] + dy, ent["z"]), (ent["sx"], ent["sy"], ent["sz"]), rot)
                            _walk(blk["entities"], _mat_mul(mat, _mat_mul(m_ocs, m_ins)), layer, depth + 1, active)
                finally:
                    active.remove(bkey)
                continue

            entity_counts[t] = entity_counts.get(t, 0) + 1
            m_ent = _mat_mul(mat, _ocs_matrix(ent.get("nx", 0.0), ent.get("ny", 0.0), ent.get("nz", 1.0))) if ("nx" in ent or "ny" in ent or "nz" in ent) else mat
            ext_v = lambda m, tk: (m[0][2] * tk, m[1][2] * tk, m[2][2] * tk)
            if t == "LWPOLYLINE":
                _charge_verts(len(ent["pts"]))
                local = _discretize_bulge_chain([(p[0], p[1], ent["z0"], p[2]) for p in ent["pts"]], ent["closed"], _charge_verts, precharged=True)
                expanded.append({"type": "CURVE", "layer": layer, "closed": ent["closed"], "ext": ext_v(m_ent, ent["thick"]), "pts": [_apply_mat(m_ent, p) for p in local]})
            elif t == "POLYLINE":
                vlist = ent["vertices"]
                if ent["flag"] & 64:
                    _charge_verts(len(vlist))
                    expanded.append({"type": "POLYFACE", "layer": layer, "vertices": vlist, "pts3": [_apply_mat(mat, (v["x"], v["y"], v["z"])) for v in vlist if (v["flag"] & 128) and (v["flag"] & 64)]})
                else:
                    closed, is_3d_poly = bool(ent["flag"] & 1), bool(ent["flag"] & 8)
                    m_poly = mat if is_3d_poly else m_ent
                    _charge_verts(len(vlist))
                    local = _discretize_bulge_chain([(v["x"], v["y"], v["z"] if is_3d_poly else ent["z0"], v.get("bulge", 0.0)) for v in vlist], closed, _charge_verts, precharged=True)
                    expanded.append({"type": "CURVE", "layer": layer, "closed": closed, "ext": ext_v(m_poly, ent["thick"]), "pts": [_apply_mat(m_poly, p) for p in local]})
            elif t in ("CIRCLE", "ARC", "ELLIPSE", "SPLINE"):
                if t == "CIRCLE": local, full, ex_v, mt = _discretize_circle(ent["cx"], ent["cy"], ent["cz"], ent["r"]), True, ext_v(m_ent, ent["thick"]), m_ent
                elif t == "ARC": local, full = _discretize_arc(ent["cx"], ent["cy"], ent["cz"], ent["r"], ent["start"], ent["end"]); ex_v, mt = ext_v(m_ent, ent["thick"]), m_ent
                elif t == "ELLIPSE": local, full = _discretize_ellipse(ent); ex_v, mt = (0.0, 0.0, 0.0), mat
                else: local, full = _discretize_spline(ent); ex_v, mt = (0.0, 0.0, 0.0), mat
                _charge_verts(len(local))
                expanded.append({"type": "CURVE", "layer": layer, "closed": full, "ext": ex_v, "pts": [_apply_mat(mt, p) for p in local]})
            elif t == "LINE":
                _charge_verts(2)
                expanded.append({"type": "CURVE", "layer": layer, "closed": False, "ext": (0.0, 0.0, 0.0), "pts": [_apply_mat(mat, (ent["x1"], ent["y1"], ent["z1"])), _apply_mat(mat, (ent["x2"], ent["y2"], ent["z2"]))]})
            elif t == "3DFACE":
                _charge_verts(4)
                c = ent["coords"]
                expanded.append({"type": "3DFACE", "layer": layer, "pts": [_apply_mat(mat, (c.get(10 + k, 0.0), c.get(20 + k, 0.0), c.get(30 + k, 0.0))) for k in range(4)]})
            elif t == "POINT":
                _charge_verts(1)
                wx, wy, wz = _apply_mat(mat, (ent["x"], ent["y"], ent["z"]))
                expanded.append({"type": "POINT", "layer": layer, "x": wx, "y": wy, "z": wz})

    _walk(raw_entities, _mat_identity(), "0", 0, set())
    return expanded, entity_counts


def parse_ascii_dxf(workspace: Path, dxf_name: str, *, dxf_layers: dict[str, Any] | None = None, unit_scale: float | None = None) -> dict[str, Any]:
    """Parse a UserData/*.dxf ASCII file into site_polygon, exclusion_zones, obstacles, and terrain."""
    _, raw = read_bounded_cad_bytes(workspace, dxf_name, ".dxf")
    if raw.lstrip().startswith(b"AutoCAD Binary DXF"):
        raise ValueError(f"Binary DXF is not supported ({dxf_name}); save or export as ASCII DXF")
    role_map = normalize_dxf_layers(dxf_layers)
    scale_override = _finite(unit_scale, "dxf_unit_scale", positive=True) if unit_scale is not None else None
    text = raw.decode("utf-8-sig", errors="replace")
    insunits_code, blocks, raw_entities = require_rust_core().parse_dxf_document_rs(text)
    entities, entity_counts = _expand_dxf_entities(raw_entities, blocks)
    scale = scale_override if scale_override is not None else _INSUNITS_TO_M.get(insunits_code, 1.0)

    boundary_polys: list[list[tuple[float, float]]] = []
    fallback_polys: list[list[tuple[float, float]]] = []
    exclusion_polys: list[list[tuple[float, float]]] = []
    open_chains: dict[tuple[str, str | None], list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]] = {}
    obstacles: list[dict[str, Any]] = []
    obs_faces_by_layer: dict[str, tuple[list[list[float]], list[list[int]]]] = {}
    seen_face_keys: dict[str, set[tuple[tuple[float, float, float], ...]]] = {}
    terrain_pts: list[tuple[float, float, float]] = []
    layers_seen: set[str] = set()
    used_obs: set[str] = set()
    boundary_items: list[tuple[str, list[tuple[float, float]], bool]] = []
    fallback_items: list[tuple[str, list[tuple[float, float]], bool]] = []
    coverage = CadCoverage("dxf", dxf_units_name(insunits_code), scale, {"unit_scale": scale, "insunits_code": insunits_code})

    def _add_face_obs(layer: str, corners: list[tuple[float, float, float]], indices: list[int]) -> None:
        verts, faces = obs_faces_by_layer.setdefault(layer, ([], []))
        seen, base = seen_face_keys.setdefault(layer, set()), len(verts)
        verts.extend([[round(p[0], 5), round(p[1], 5), round(p[2], 5)] for p in corners])
        for k in range(1, len(indices) - 1):
            tri = [base + indices[0], base + indices[k], base + indices[k + 1]]
            pa, pb, pc = (verts[vi] for vi in tri)
            u, v = (pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]), (pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2])
            cx, cy, cz = u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]
            if cx * cx + cy * cy + cz * cz > 1e-12:
                key = tuple(sorted((tuple(pa), tuple(pb), tuple(pc))))
                if key not in seen:
                    seen.add(key)
                    faces.append(tri)

    def _route_closed(pts3: list[tuple[float, float, float]], ext: tuple[float, float, float], role: str | None, idx_tag: int, layer: str = "0") -> None:
        if role == "obstacles":
            assumed_h = False
            if any(abs(c) > 0.0 for c in ext):
                prism = _extrude_3d_prism(pts3, ext)
            else:
                zs_p = [p[2] for p in pts3]
                zmin, zmax = min(zs_p), max(zs_p)
                dz = zmax - zmin
                if dz > 0.0:
                    z_base, h = zmin, dz
                elif zmin > 0.0:
                    z_base, h = 0.0, zmin
                elif zmin < 0.0:
                    z_base, h = zmin, 0.0
                else:
                    z_base, h, assumed_h = 0.0, DXF_DEFAULT_OBSTACLE_HEIGHT_M, True
                prism = _extrude_3d_prism([(p[0], p[1], z_base) for p in pts3], (0.0, 0.0, h))
            if prism is not None:
                verts, faces = prism
                oname = f"DXF_Obs_{idx_tag}"
                while oname.casefold() in used_obs: oname += "_1"
                used_obs.add(oname.casefold())
                obstacles.append({"kind": "mesh", "name": oname, "vertices": verts, "triangles": faces})
                coverage.obstacle(layer, accepted=True, assumed_height=assumed_h)
            else:
                coverage.obstacle(layer, accepted=False)
                coverage.note(layer, "unextrudable_obstacle_prism")
        else:
            pts2 = [(p[0], p[1]) for p in pts3]
            if role == "exclusions": exclusion_polys.append(pts2)
            elif role == "boundary":
                boundary_polys.append(pts2)
                boundary_items.append((layer, pts2, False))
            else:
                fallback_polys.append(pts2)
                fallback_items.append((layer, pts2, False))

    for idx_e, ent in enumerate(entities):
        layer = ent.get("layer", "0")
        layers_seen.add(layer)
        role, t = _classify_layer(layer, role_map), ent["type"]
        if t == "CURVE":
            pts3 = [(x * scale, y * scale, z * scale) for x, y, z in ent["pts"]]
            if not pts3: continue
            if role == "terrain":
                terrain_pts.extend(pts3)
                continue
            ext = (ent["ext"][0] * scale, ent["ext"][1] * scale, ent["ext"][2] * scale)
            close_gap = math.dist(pts3[0], pts3[-1]) if role == "obstacles" else math.hypot(pts3[0][0] - pts3[-1][0], pts3[0][1] - pts3[-1][1])
            auto_closed = not ent["closed"] and len(pts3) >= 4 and close_gap <= 1e-4
            if auto_closed: pts3 = pts3[:-1]
            if (ent["closed"] or auto_closed) and len(pts3) >= 3:
                _route_closed(pts3, ext, role, idx_e + 1, layer)
            elif len(pts3) >= 2: open_chains.setdefault((layer.casefold(), role), []).append((pts3, ext))
        elif t == "POLYFACE":
            v_pts = [(x * scale, y * scale, z * scale) for x, y, z in ent["pts3"]]
            if role == "terrain": terrain_pts.extend(v_pts)
            elif role == "obstacles" and v_pts:
                for v in ent["vertices"]:
                    if (v["flag"] & 128) and not (v["flag"] & 64) and len(v["idx"]) >= 3:
                        idxs = [abs(i) - 1 for i in v["idx"] if 1 <= abs(i) <= len(v_pts)]
                        if len(idxs) >= 3: _add_face_obs(layer, [v_pts[i] for i in idxs], list(range(len(idxs))))
        elif t == "3DFACE":
            pts_f = [(x * scale, y * scale, z * scale) for x, y, z in ent["pts"]]
            if math.hypot(pts_f[3][0] - pts_f[2][0], pts_f[3][1] - pts_f[2][1]) <= 1e-7 and abs(pts_f[3][2] - pts_f[2][2]) <= 1e-7:
                pts_f = pts_f[:3]
            if role == "terrain": terrain_pts.extend(pts_f)
            elif role == "obstacles": _add_face_obs(layer, pts_f, list(range(len(pts_f))))
        elif t == "POINT" and role in ("terrain", None): terrain_pts.append((ent["x"] * scale, ent["y"] * scale, ent["z"] * scale))

    stitch_tag = len(entities)
    for (lyr_key, role), chains in open_chains.items():
        for stitched_pts3, stitched_ext in _stitch_open_loops(chains, match_3d=(role == "obstacles")):
            stitch_tag += 1
            _route_closed(stitched_pts3, stitched_ext, role, stitch_tag, lyr_key)

    for lyr, (verts, faces) in obs_faces_by_layer.items():
        if faces:
            oname = re.sub(r"\s+", "_", lyr)[:40] or "DXF_Mesh"
            while oname.casefold() in used_obs:
                oname += "_1"
            used_obs.add(oname.casefold())
            obstacles.append({"kind": "mesh", "name": oname, "vertices": verts, "triangles": faces})
            coverage.obstacle(lyr, accepted=True)
    check_obstacle_capacity(len(obstacles), source=f"DXF {dxf_name!r}")
    if obstacles:
        obstacle_profiles(obstacles)

    excl_candidates: list[tuple[float, list[list[float]]]] = []
    for raw_ex in exclusion_polys:
        simp_ex, _ = _simplify_closed_polygon(raw_ex, 64)
        rounded_ex = round_closed_polygon(simp_ex, 4)
        if len(rounded_ex) < 3:
            continue
        pts_ex = [(p[0], p[1]) for p in rounded_ex]
        if is_self_intersecting_polygon(pts_ex):
            raise ValueError(f"DXF {dxf_name!r} contains a self-intersecting exclusion polygon")
        if (area := polygon_area(pts_ex)) > 1e-3:
            excl_candidates.append((area, rounded_ex))
    if len(excl_candidates) > MAX_EXCLUSION_ZONES:
        raise ValueError(
            f"DXF {dxf_name!r} defines {len(excl_candidates)} exclusion zones, exceeding the maximum of {MAX_EXCLUSION_ZONES}; "
            "merge/simplify keepouts or narrow dxf_layers.exclusions"
        )
    excl_candidates.sort(key=lambda item: item[0], reverse=True)
    exclusion_zones = [poly for _, poly in excl_candidates]
    if exclusion_zones:
        validate_exclusion_zones(exclusion_zones)

    explicit_boundary = bool(isinstance(dxf_layers, dict) and dxf_layers.get("boundary"))
    validated, simplified = select_dxf_boundary(
        boundary_items or fallback_items, dxf_name, explicit=explicit_boundary and bool(boundary_items), coverage=coverage,
    )
    site_polygon = [[x, y] for x, y in validated]
    return {
        "format": "ascii_dxf", "file_name": dxf_name, "unit_scale": scale, "insunits_code": insunits_code,
        "layers": sorted(layers_seen), "entity_counts": entity_counts, "site_polygon": site_polygon,
        "site_area_m2": round(polygon_area(validated), 2), "boundary_simplified": simplified,
        "exclusion_zones": exclusion_zones, "obstacles": obstacles, "cad_coverage": coverage.summary(),
        "terrain_points": downsample_xyz_points(terrain_pts) if len(terrain_pts) >= 3 else [],
        "bounds_m": {"min_x": round(min(p[0] for p in site_polygon), 3), "max_x": round(max(p[0] for p in site_polygon), 3),
                     "min_y": round(min(p[1] for p in site_polygon), 3), "max_y": round(max(p[1] for p in site_polygon), 3)},
    }
