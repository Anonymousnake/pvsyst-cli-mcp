"""Read COLLADA 1.4.1 PVcase geometries, transforms, and instance metadata."""
from __future__ import annotations
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from pvsyst_auto.scene._cad_coverage import CadCoverage, check_obstacle_capacity, pvc_obstacle_mesh
from pvsyst_auto.scene._pvc_capacity import _infer_grid_counts, pvc_capacity
from pvsyst_auto.scene.dxf_import import downsample_xyz_points, read_bounded_cad_bytes
from pvsyst_auto.scene.pvc_clustering import estimate_pvc_pitch as _estimate_pvc_pitch, filter_pvc_subset, normalize_azimuth_deg
from pvsyst_auto.validation import finite_number as _finite

COLLADA_141_NS = "http://www.collada.org/2005/11/COLLADASchema"
MAX_CAD_TABLES = 2000
MAX_PVC_NODE_DEPTH = 64
MAX_PVC_INSTANCES = 50_000
MAX_PVC_TERRAIN_POINTS = 500_000
_EPS = 1e-9
_TERRAIN_RE = re.compile(r"(?:topo|terrain|dtm|dem|contour|elev|ground|grade|surf)", re.I)


def _sub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _norm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    length = math.sqrt(_dot(v, v))
    if not math.isfinite(length) or length <= _EPS:
        return None
    return (v[0] / length, v[1] / length, v[2] / length)


def _clamp(val: float, lo: float, hi: float) -> float: return max(lo, min(hi, val))
def _mat_flip_xy() -> list[list[float]]: return [[-1.0, 0.0, 0.0, 0.0], [0.0, -1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]]
def _mat_identity() -> list[list[float]]: return [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
def _mat_mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]: return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def _mat_rotate(ax: float, ay: float, az: float, angle_deg: float) -> list[list[float]]:
    axis = _norm((ax, ay, az))
    if axis is None:
        return _mat_identity()
    ux, uy, uz = axis
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    t = 1.0 - c
    return [
        [t * ux * ux + c, t * ux * uy - s * uz, t * ux * uz + s * uy, 0.0],
        [t * ux * uy + s * uz, t * uy * uy + c, t * uy * uz - s * ux, 0.0],
        [t * ux * uz - s * uy, t * uy * uz + s * ux, t * uz * uz + c, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _mat_apply(m: list[list[float]], pt: tuple[float, float, float]) -> tuple[float, float, float]:
    return tuple(m[r][0] * pt[0] + m[r][1] * pt[1] + m[r][2] * pt[2] + m[r][3] for r in range(3))


def _parse_pvc_geometries(root: ET.Element, unit_meter: float) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    ns = {"c": COLLADA_141_NS}
    materials = {
        mat.get("id", ""): mat.get("name", mat.get("id", ""))
        for mat in root.findall(".//c:library_materials/c:material", ns)
        if mat.get("id")
    }
    geoms: dict[str, dict[str, Any]] = {}
    for geom in root.findall("c:library_geometries/c:geometry", ns):
        gid = geom.get("id", "")
        mesh = geom.find("c:mesh", ns)
        if not gid or mesh is None:
            continue
        sources: dict[str, list[float]] = {}
        for src in mesh.findall("c:source", ns):
            sid = src.get("id", "")
            fa = src.find("c:float_array", ns)
            if sid and fa is not None and fa.text:
                sources[sid] = [_finite(float(v) * unit_meter, f"{gid}.float_array") for v in fa.text.split()]

        pos_id: str | None = None
        verts_el = mesh.find("c:vertices", ns)
        if verts_el is not None:
            for inp in verts_el.findall("c:input", ns):
                if inp.get("semantic") == "POSITION":
                    pos_id = (inp.get("source") or "").lstrip("#")
                    break
        raw_coords = sources.get(pos_id or "") or next(iter(sources.values()), [])
        if len(raw_coords) < 9 or len(raw_coords) % 3 != 0:
            raise ValueError(f"Geometry {gid!r} lacks complete 3D vertex triples")
        points = [(raw_coords[i], raw_coords[i + 1], raw_coords[i + 2]) for i in range(0, len(raw_coords), 3)]

        triangles: list[list[int]] = []
        tri_mats: list[str] = []
        for prim_tag in ("triangles", "polylist"):
            for prim in mesh.findall(f"c:{prim_tag}", ns):
                if mat_sym := prim.get("material", ""):
                    tri_mats.append(mat_sym)
                inputs = prim.findall("c:input", ns)
                offsets = [int(i.get("offset", "0")) for i in inputs]
                if any(o < 0 for o in offsets):
                    raise ValueError(f"Geometry {gid!r} contains negative input offset")
                stride = max(offsets, default=0) + 1
                v_off = next((int(i.get("offset", "0")) for i in inputs if i.get("semantic") in ("VERTEX", "POSITION")), 0)
                p_el = prim.find("c:p", ns)
                if p_el is None or not p_el.text:
                    continue
                idx_vals = [int(v) for v in p_el.text.split()]
                if prim_tag == "triangles":
                    step = 3 * stride
                    for j in range(0, len(idx_vals) - step + 1, step):
                        t = [idx_vals[j + k * stride + v_off] for k in range(3)]
                        if len(set(t)) == 3 and all(0 <= vi < len(points) for vi in t):
                            triangles.append(t)
                elif (vcount_el := prim.find("c:vcount", ns)) is not None and vcount_el.text:
                    pos = 0
                    for vc_str in vcount_el.text.split():
                        vc = int(vc_str)
                        if vc < 3 or pos + vc * stride > len(idx_vals):
                            raise ValueError(f"Geometry {gid!r} polylist index count is truncated")
                        poly = [idx_vals[pos + k * stride + v_off] for k in range(vc)]
                        pos += vc * stride
                        for k in range(1, vc - 1):
                            t = [poly[0], poly[k], poly[k + 1]]
                            if len(set(t)) == 3 and all(0 <= vi < len(points) for vi in t):
                                triangles.append(t)

        fp = mesh.find(".//c:frame_parameters", ns)
        tp = mesh.find(".//c:tracker_parameters", ns)
        kind = "fixed" if fp is not None else ("tracker" if tp is not None else "other")
        params: dict[str, Any] = {}
        if (param_el := fp if fp is not None else tp) is not None:
            for ch in param_el:
                tag = ch.tag.split("}")[-1]
                if tag == "axis_vertices":
                    params["axis_vertices"] = [
                        (vals[0], vals[1], vals[2])
                        for fa in ch.findall("c:float_array", ns)
                        if fa.text and len(vals := [float(v) * unit_meter for v in fa.text.split()]) == 3
                    ]
                elif ch.text is not None:
                    params[tag] = ch.text.strip()
        geoms[gid] = {"id": gid, "name": geom.get("name", gid), "kind": kind, "points": points,
                      "triangles": triangles, "material_symbols": tri_mats, "params": params}
    return materials, geoms


def _pvc_module_params(params: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        _finite(float(params.get("module_width") or 1000.0) / 1000.0, "module_width", positive=True),
        _finite(float(params.get("module_height") or 2000.0) / 1000.0, "module_height", positive=True),
        _finite(float(params.get("module_x_spacing") or 20.0) / 1000.0, "module_x_spacing", minimum=0.0),
        _finite(float(params.get("module_y_spacing") or 20.0) / 1000.0, "module_y_spacing", minimum=0.0),
    )


def _extract_top_quad(wpts: list[tuple[float, float, float]], tris: list[list[int]]) -> tuple[list[tuple[float, float, float]], tuple[float, float, float]]:
    from pvsyst_auto.scene._scene_geom_rust import extract_pvc_top_quads_batch

    ident = [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
    return extract_pvc_top_quads_batch([(wpts, [(t[0], t[1], t[2]) for t in tris], ident)])[0]


def _fixed_table_from_pvc(
    name: str, wpts: list[tuple[float, float, float]], tris: list[list[int]], params: dict[str, Any],
    m: list[list[float]] | None = None, *, is_south: bool = False,
    precomputed_top: tuple[list[tuple[float, float, float]], tuple[float, float, float]] | None = None,
) -> dict[str, Any]:
    quad, n = precomputed_top if precomputed_top is not None else _extract_top_quad(wpts, tris)
    slope_dir = (n[0], n[1], n[2]) if math.hypot(n[0], n[1]) > 1e-6 else (0.0, 1.0, 0.0)

    def _pair_pose(pair: tuple[tuple[tuple[float, float, float], tuple[float, float, float]], tuple[tuple[float, float, float], tuple[float, float, float]]], flip: bool = False):
        e1, e2 = pair
        m1, m2 = tuple(0.5 * (e1[0][ax] + e1[1][ax]) for ax in range(3)), tuple(0.5 * (e2[0][ax] + e2[1][ax]) for ax in range(3))
        long_len, larg_len = 0.5 * (math.dist(e1[0], e1[1]) + math.dist(e2[0], e2[1])), math.dist(m1, m2)
        sc = abs(m2[2] - m1[2]) / larg_len if larg_len > 1e-6 else 0.0
        use_e1 = m1[2] <= m2[2] - 1e-4 or (abs(m1[2] - m2[2]) <= 1e-4 and (m1[0] * slope_dir[0] + m1[1] * slope_dir[1]) >= (m2[0] * slope_dir[0] + m2[1] * slope_dir[1]))
        eff_e1 = (not use_e1) if flip else use_e1
        bot, origin_m, top_mid = (e1, m1, m2) if eff_e1 else (e2, m2, m1)
        long_s, larg_s = math.dist(bot[0], bot[1]), math.dist(origin_m, top_mid)
        if long_s <= 1e-6 or larg_s <= 1e-6:
            return None
        e_up = _norm(_sub(top_mid, origin_m))
        assert e_up is not None
        edge_vec = _sub(bot[1], bot[0])
        if _dot(edge_vec, _cross(n, e_up)) < 0.0:
            edge_vec = _sub(bot[0], bot[1])
        e_long = _norm(edge_vec)
        assert e_long is not None
        horiz = math.hypot(e_long[0], e_long[1])
        bs = _clamp(math.degrees(math.atan2(e_long[2], horiz)) if horiz > 1e-6 else 0.0, -45.0, 45.0)
        raw_az = math.degrees(math.atan2(-e_long[1], e_long[0])) if horiz > 1e-6 else 0.0
        az = round(normalize_azimuth_deg(-raw_az if is_south else raw_az), 3)
        az = 0.0 if abs(az) < 1e-9 else az
        tlt = round(math.degrees(math.atan2(max(0.0, e_up[2]), max(0.0, n[2]))), 3)
        return {"long_len": long_len, "larg_len": larg_len, "sin_chord": sc, "origin_m": origin_m, "long_shed": long_s,
                "larg_shed": larg_s, "e_long": e_long, "e_up": e_up, "base_slope": bs, "az_deg": az, "tilt_deg": tlt, "_pair": pair}

    pa = _pair_pose(((quad[0], quad[1]), (quad[3], quad[2])))
    pb = _pair_pose(((quad[1], quad[2]), (quad[0], quad[3])))
    if pa is None or pb is None:
        raise ValueError(f"PV frame {name!r} has degenerate zero-area dimensions")

    mw, ml, sx, sy = _pvc_module_params(params)
    chosen = None
    ambiguity_note: str | None = None

    def _opt_num(*keys: str) -> float | None:
        for k in keys:
            if (raw := params.get(k)) is not None:
                try:
                    val = float(raw)
                    if math.isfinite(val):
                        return val
                except (ValueError, TypeError):
                    pass
        return None

    av_raw = params.get("axis_vertices") or []
    if len(av_raw) >= 2:
        a1 = _mat_apply(m, av_raw[0]) if m is not None else av_raw[0]
        a2 = _mat_apply(m, av_raw[1]) if m is not None else av_raw[1]
        if (d_ax := _norm(_sub(a2, a1))) is not None:
            da, db = abs(_dot(pa["e_long"], d_ax)), abs(_dot(pb["e_long"], d_ax))
            if abs(da - db) > 1e-4:
                chosen = pa if da >= db else pb
    if chosen is None and (decl_tilt := _opt_num("tilt", "tilt_angle", "table_tilt")) is not None:
        ea, eb = abs(pa["tilt_deg"] - decl_tilt), abs(pb["tilt_deg"] - decl_tilt)
        if abs(ea - eb) > 1e-3:
            chosen = pa if ea <= eb else pb
    decl_az = _opt_num("azimuth", "table_azimuth")
    def _az_err(p_az: float) -> float:
        return abs(((p_az - normalize_azimuth_deg(decl_az)) + 180.0) % 360.0 - 180.0)
    def _best_az_err(pose) -> float:
        err = _az_err(pose["az_deg"])
        if pose["sin_chord"] <= 1e-4 and (flipped := _pair_pose(pose["_pair"], flip=True)) is not None:
            return min(err, _az_err(flipped["az_deg"]))
        return err
    if chosen is None and decl_az is not None:
        ea, eb = _best_az_err(pa), _best_az_err(pb)
        if abs(ea - eb) > 1e-3:
            chosen = pa if ea <= eb else pb
    decl_rows, decl_cols = _opt_num("module_rows", "rows", "rows_count"), _opt_num("module_columns", "cols", "columns", "columns_count")
    raw_orient = (params.get("module_orientation") or params.get("orientation") or "").strip().lower()
    allowed_orients = ("moPortrait",) if "portrait" in raw_orient else (("moLandscape",) if "landscape" in raw_orient else ("moLandscape", "moPortrait"))
    if chosen is None and (decl_rows is not None or decl_cols is not None or raw_orient):
        def _grid_err(pose) -> float:
            best_e = math.inf
            for ok in allowed_orients:
                cw, ch = (ml, mw) if ok == "moLandscape" else (mw, ml)
                nc = max(1, round(decl_cols)) if decl_cols and decl_cols >= 1 else max(1, round((pose["long_shed"] + sx) / (cw + sx)))
                nr = max(1, round(decl_rows)) if decl_rows and decl_rows >= 1 else max(1, round((pose["larg_shed"] + sy) / (ch + sy)))
                best_e = min(best_e, abs(pose["long_shed"] - (nc * cw + max(0, nc - 1) * sx)) + abs(pose["larg_shed"] - (nr * ch + max(0, nr - 1) * sy)))
            return best_e
        ea, eb = _grid_err(pa), _grid_err(pb)
        if abs(ea - eb) > 1e-3:
            chosen = pa if ea <= eb else pb

    if chosen is None:
        if abs(pa["sin_chord"] - pb["sin_chord"]) <= 1e-4:
            if abs(pa["long_len"] - pb["long_len"]) <= 1e-4:
                chosen = pa
                if decl_az is None:
                    ambiguity_note = f"Frame {name!r}: flat square geometry without axis or orientation metadata; row axis resolved from vertex order"
            else:
                chosen = pa if pa["long_len"] >= pb["long_len"] else pb
        else:
            hi, lo = (pa, pb) if pa["sin_chord"] >= pb["sin_chord"] else (pb, pa)
            if lo["sin_chord"] <= 1e-4 and hi["sin_chord"] < 0.35 and lo["long_shed"] > lo["larg_shed"] + 1e-4:
                chosen = lo
                if decl_az is None:
                    ambiguity_note = f"Frame {name!r}: flat sloped-terrain geometry ({lo['long_shed']:.2f}x{lo['larg_shed']:.2f} m, slope={lo['base_slope']:.2f} deg) lacks axis/tilt metadata and was resolved as wide-row BaseSlope"
            else:
                chosen = hi
    if decl_az is not None and chosen["sin_chord"] <= 1e-4 and (flipped := _pair_pose(chosen["_pair"], flip=True)) is not None:
        if _az_err(flipped["az_deg"]) + 1e-3 < _az_err(chosen["az_deg"]):
            chosen = flipped

    orient, n_rows, n_cols = _infer_grid_counts(chosen["long_shed"], chosen["larg_shed"], mw, ml, sx, sy, tracker=False,
                                                 allowed_orients=allowed_orients, decl_rows=decl_rows, decl_cols=decl_cols)
    az_deg = chosen["az_deg"]
    az_rad = math.radians(az_deg)
    tbl = {
        "kind": "fixed", "name": name, "origin_m": [round(chosen["origin_m"][0], 6), round(chosen["origin_m"][1], 6), round(chosen["origin_m"][2], 6)],
        "long_shed_m": round(chosen["long_shed"], 6), "larg_shed_m": round(chosen["larg_shed"], 6), "tilt_deg": chosen["tilt_deg"],
        "azimuth_deg": az_deg, "base_slope_deg": round(chosen["base_slope"], 3), "module_orient": orient,
        "module_rows": n_rows, "module_columns": n_cols, "module_count": n_rows * n_cols,
        "module_width_m": mw, "module_length_m": ml, "spacing_x_m": sx, "spacing_y_m": sy,
        "normal_xy": (round(math.sin(az_rad), 6), round(math.cos(az_rad), 6)),
    }
    if ambiguity_note is not None:
        tbl["orientation_ambiguous"] = True
        tbl["axis_ambiguity_note"] = ambiguity_note
    return tbl


def _tracker_table_from_pvc(
    name: str, wpts: list[tuple[float, float, float]], tris: list[list[int]], params: dict[str, Any],
    m: list[list[float]], *, is_south: bool = False,
    precomputed_top: tuple[list[tuple[float, float, float]], tuple[float, float, float]] | None = None,
) -> dict[str, Any]:
    quad, _ = precomputed_top if precomputed_top is not None else _extract_top_quad(wpts, tris)
    av_raw = params.get("axis_vertices") or []
    if len(av_raw) >= 2:
        a1, a2 = _mat_apply(m, av_raw[0]), _mat_apply(m, av_raw[1])
    elif math.dist(quad[0], quad[1]) >= math.dist(quad[1], quad[2]):
        a1 = tuple(0.5 * (quad[0][ax] + quad[3][ax]) for ax in range(3))
        a2 = tuple(0.5 * (quad[1][ax] + quad[2][ax]) for ax in range(3))
    else:
        a1 = tuple(0.5 * (quad[0][ax] + quad[1][ax]) for ax in range(3))
        a2 = tuple(0.5 * (quad[3][ax] + quad[2][ax]) for ax in range(3))
    d = _sub(a2, a1)
    if d[1] < -1e-6 or (abs(d[1]) <= 1e-6 and d[0] < 0.0):
        a1, a2, d = a2, a1, _sub(a1, a2)
    axis_len = math.sqrt(_dot(d, d))
    if axis_len <= 1e-6:
        raise ValueError(f"Tracker {name!r} has degenerate axis length")
    d_unit = (d[0] / axis_len, d[1] / axis_len, d[2] / axis_len)
    raw_ax = math.degrees(math.atan2(d_unit[0], d_unit[1]))
    axis_az = round(normalize_azimuth_deg(-raw_ax if is_south else raw_ax), 3)
    horiz = math.hypot(d_unit[0], d_unit[1])
    axis_tilt = _clamp(math.degrees(math.atan2(d_unit[2], horiz)) if horiz > 1e-6 else 0.0, -45.0, 45.0)
    origin_m = tuple(0.5 * (a1[ax] + a2[ax]) for ax in range(3))
    e01, e12 = _sub(quad[1], quad[0]), _sub(quad[2], quad[1])
    if abs(_dot(e01, d_unit)) >= abs(_dot(e12, d_unit)):
        larg_shed, long_shed = max(axis_len, math.sqrt(_dot(e01, e01))), math.sqrt(_dot(e12, e12))
    else:
        larg_shed, long_shed = max(axis_len, math.sqrt(_dot(e12, e12))), math.sqrt(_dot(e01, e01))
    mw, ml, sx, sy = _pvc_module_params(params)
    orient, n_rows, n_cols = _infer_grid_counts(long_shed, larg_shed, mw, ml, sx, sy, tracker=True)
    return {
        "kind": "tracker", "name": name, "origin_m": [round(origin_m[0], 6), round(origin_m[1], 6), round(origin_m[2], 6)],
        "long_shed_m": round(long_shed, 6), "larg_shed_m": round(larg_shed, 6),
        "axis_azimuth_deg": axis_az, "axis_tilt_deg": round(axis_tilt, 3),
        "min_phi_deg": round(_clamp(float(params.get("min_phi", -60.0)), -90.0, 0.0), 2),
        "max_phi_deg": round(_clamp(float(params.get("max_phi", 60.0)), 0.0, 90.0), 2),
        "module_orient": orient, "module_rows": n_rows, "module_columns": n_cols, "module_count": n_rows * n_cols,
        "module_width_m": mw, "module_length_m": ml, "spacing_x_m": sx, "spacing_y_m": sy,
    }


def parse_pvc_141(
    workspace: Path, pvc_name: str, *, pvc_subset: str | None = None,
    coordinate_system: str = "gis_enu", site_latitude: float | None = None,
    _max_node_depth: int | None = None, _max_instances: int | None = None,
    _max_terrain_points: int | None = None,
) -> dict[str, Any]:
    """Parse a UserData/*.pvc COLLADA 1.4.1 file (PVcase) into PVsyst native 3D tables, obstacles, and terrain."""
    max_node_depth = MAX_PVC_NODE_DEPTH if _max_node_depth is None else _max_node_depth
    max_instances = MAX_PVC_INSTANCES if _max_instances is None else _max_instances
    max_terrain_points = MAX_PVC_TERRAIN_POINTS if _max_terrain_points is None else _max_terrain_points
    if coordinate_system not in ("gis_enu", "pvsyst"):
        raise ValueError("coordinate_system must be 'gis_enu' or 'pvsyst'")
    is_south = site_latitude is not None and float(site_latitude) < 0.0
    flip_180 = (coordinate_system == "gis_enu") and (not is_south)
    _, raw = read_bounded_cad_bytes(workspace, pvc_name, ".pvc")
    text = raw.decode("utf-8-sig")
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        raise ValueError("DOCTYPE and ENTITY declarations are rejected for .pvc security")
    root = ET.fromstring(text)
    if root.tag != f"{{{COLLADA_141_NS}}}COLLADA" or root.get("version") != "1.4.1":
        raise ValueError("Expected COLLADA 1.4.1 (.pvc) XML root; use read_house_pv_scene for COLLADA 1.5.0 (.pvc2)")

    ns = {"c": COLLADA_141_NS}
    unit_el = root.find("c:asset/c:unit", ns)
    unit_meter = _finite(float(unit_el.get("meter", "1.0")) if unit_el is not None else 1.0, "asset/unit@meter", positive=True)
    unit_name = unit_el.get("name", "meter") if unit_el is not None else "meter"
    materials, geoms = _parse_pvc_geometries(root, unit_meter)
    scene_ref = root.find("c:scene/c:instance_visual_scene", ns)
    target_sid = (scene_ref.get("url") or "").lstrip("#") if scene_ref is not None else ""
    vis_scenes = root.findall("c:library_visual_scenes/c:visual_scene", ns)
    vis_scene = next((vs for vs in vis_scenes if target_sid and vs.get("id") == target_sid), vis_scenes[0] if vis_scenes else None)
    if vis_scene is None:
        raise ValueError("Missing library_visual_scenes/visual_scene in .pvc file")

    fixed_tables, tracker_tables, obstacles, terrain_pts, terrain_tris, used_names = [], [], [], [], [], set()
    pending_frames: list[tuple[str, str, dict[str, Any], list[list[float]]]] = []
    instance_count = [0]
    coverage = CadCoverage(
        "pvc", unit_name, unit_meter,
        {"coordinate_system": coordinate_system, "xy_rotated_180_to_pvsyst": flip_180,
         "hemisphere": "south" if is_south else "north"},
    )

    def _walk(node: ET.Element, parent_m: list[list[float]], depth: int = 0) -> None:
        if depth > max_node_depth:
            raise ValueError(f".pvc node nesting depth exceeds ceiling ({max_node_depth})")
        m = parent_m
        for ch in node:
            tag = ch.tag.split("}")[-1]
            if tag == "matrix" and ch.text and len(vals := [float(v) for v in ch.text.split()]) == 16:
                mat = [vals[r * 4:(r + 1) * 4] for r in range(4)]
                for ax in range(3):
                    mat[ax][3] *= unit_meter
                m = _mat_mul(m, mat)
            elif tag == "translate" and ch.text and len(vals := [float(v) * unit_meter for v in ch.text.split()]) == 3:
                tm = _mat_identity()
                tm[0][3], tm[1][3], tm[2][3] = vals
                m = _mat_mul(m, tm)
            elif tag == "rotate" and ch.text and len(vals := [float(v) for v in ch.text.split()]) == 4:
                m = _mat_mul(m, _mat_rotate(vals[0], vals[1], vals[2], vals[3]))
            elif tag == "scale" and ch.text and len(vals := [float(v) for v in ch.text.split()]) == 3:
                sm = _mat_identity()
                sm[0][0], sm[1][1], sm[2][2] = vals
                m = _mat_mul(m, sm)

        node_label = node.get("name") or node.get("id") or "CadObj"
        for ch in node:
            tag = ch.tag.split("}")[-1]
            if tag == "instance_geometry":
                geom = geoms.get((gid := (ch.get("url") or "").lstrip("#")))
                if geom is None:
                    continue
                instance_count[0] += 1
                if instance_count[0] > max_instances:
                    raise ValueError(f".pvc instance count exceeds ceiling ({max_instances})")
                if len(pending_frames) >= MAX_CAD_TABLES:
                    raise ValueError(f".pvc table count exceeds ceiling ({MAX_CAD_TABLES})")
                bound_names = [materials.get((im.get("target") or "").lstrip("#"), im.get("symbol", "")) for im in ch.findall(".//c:instance_material", ns)]
                label_all = " ".join([gid, geom["name"], node_label, *bound_names, *geom["material_symbols"]])
                is_terrain = geom["kind"] not in ("fixed", "tracker") and bool(_TERRAIN_RE.search(label_all))
                if is_terrain and len(terrain_pts) + len(geom["points"]) > max_terrain_points:
                    raise ValueError(f".pvc terrain point count exceeds ceiling ({max_terrain_points})")
                base_name = f"{node_label}_{gid}" if len(node_label) < 60 else gid
                if geom["kind"] in ("fixed", "tracker"):
                    pending_frames.append((geom["kind"], base_name, geom, m))
                else:
                    wpts = [_mat_apply(m, p) for p in geom["points"]]
                    if is_terrain:
                        t_off = len(terrain_pts)
                        terrain_pts.extend(wpts)
                        terrain_tris.extend((t_off + a, t_off + b, t_off + c) for a, b, c in (geom.get("triangles") or ()))
                    elif geom["triangles"]:
                        uniq, suffix = base_name, 1
                        while uniq.casefold() in used_names:
                            suffix += 1
                            uniq = f"{base_name}_{suffix}"
                        used_names.add(uniq.casefold())
                        mesh, simplified = pvc_obstacle_mesh(wpts, geom["triangles"], uniq)
                        if mesh is not None:
                            obstacles.append(mesh)
                            coverage.obstacle(gid, accepted=True, simplified=simplified)
                        else:
                            coverage.obstacle(gid, accepted=False)
                            coverage.note(gid, "degenerate_obstacle_triangles")
            elif tag == "node":
                _walk(ch, m, depth + 1)

    init_m = _mat_flip_xy() if flip_180 else _mat_identity()
    for top_node in vis_scene.findall("c:node", ns):
        _walk(top_node, init_m, 0)

    check_obstacle_capacity(len(obstacles), source=f".pvc file {pvc_name!r}")
    if pending_frames:
        from pvsyst_auto.scene._scene_geom_rust import extract_pvc_instances_top_quads

        geom_map: dict[int, int] = {}
        geom_templates: list[tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]] = []
        inst_list: list[tuple[int, list[float]]] = []
        for _, _, g, mat in pending_frames:
            gid_key = id(g)
            gi = geom_map.get(gid_key)
            if gi is None:
                gi = len(geom_templates)
                geom_map[gid_key] = gi
                geom_templates.append((g["points"], [(t[0], t[1], t[2]) for t in g["triangles"]]))
            inst_list.append((gi, [v for row in mat for v in row]))
        top_quads = extract_pvc_instances_top_quads(geom_templates, inst_list)
        for (fkind, base_name, geom, mat), top_qn in zip(pending_frames, top_quads):
            if fkind == "fixed":
                fixed_tables.append(_fixed_table_from_pvc(base_name, [], [], geom["params"], mat, is_south=is_south, precomputed_top=top_qn))
            else:
                tracker_tables.append(_tracker_table_from_pvc(base_name, [], [], geom["params"], mat, is_south=is_south, precomputed_top=top_qn))
            table = (fixed_tables if fkind == "fixed" else tracker_tables)[-1]
            if not all(geom["params"].get(key) for key in ("module_width", "module_height")):
                table["module_dimensions_defaulted"] = True
            table.update(pvc_capacity([table]))


    scene_kind = "mixed" if (fixed_tables and tracker_tables) else ("fixed" if fixed_tables else ("tracker" if tracker_tables else None))
    if scene_kind is None:
        raise ValueError(f"No PV <frame_parameters> or <tracker_parameters> geometries found in {pvc_name}")
    tables = fixed_tables if scene_kind == "fixed" else (tracker_tables if scene_kind == "tracker" else [*fixed_tables, *tracker_tables])
    xs, ys, zs = [t["origin_m"][0] for t in tables], [t["origin_m"][1] for t in tables], [t["origin_m"][2] for t in tables]
    rep, ambiguous_notes = tables[0], [t["axis_ambiguity_note"] for t in fixed_tables if t.get("axis_ambiguity_note")]
    summary: dict[str, Any] = {
        "format": "pvc_1.4.1", "file_name": pvc_name, "scene_kind": scene_kind, "unit_name": unit_name, "unit_meter": unit_meter,
        "coordinate_system": coordinate_system, "xy_rotated_180_to_pvsyst": flip_180,
        "hemisphere": "south" if is_south else "north",
        "table_count": len(tables), "fixed_count": len(fixed_tables), "tracker_count": len(tracker_tables),
        "inferred_module_count": sum(t["module_count"] for t in tables),
        **pvc_capacity(tables),
        "obstacle_count": len(obstacles), "terrain_point_count": len(terrain_pts),
        "bounds_m": {"min_x": round(min(xs), 3), "max_x": round(max(xs), 3), "min_y": round(min(ys), 3), "max_y": round(max(ys), 3), "min_z": round(min(zs), 3), "max_z": round(max(zs), 3)},
        "module_spec": {k: rep[k] for k in ("module_width_m", "module_length_m", "module_orient", "spacing_x_m", "spacing_y_m", "module_rows", "module_columns")},
        "tables": tables, "obstacles": obstacles, "terrain_points": downsample_xyz_points(terrain_pts) if len(terrain_pts) >= 3 else [],
        **({"terrain_mesh_vertices": t_mesh[0], "terrain_triangles": t_mesh[1]}
           if (t_mesh := (__import__("pvsyst_auto.scene.terrain", fromlist=["dedup_indexed_terrain_mesh"]).dedup_indexed_terrain_mesh(terrain_pts, terrain_tris))) is not None else {}),
        "cad_coverage": coverage.summary(), "warnings": ambiguous_notes,
    }
    if fixed_tables:
        area_f = sum(t["long_shed_m"] * t["larg_shed_m"] for t in fixed_tables)
        dom_t = sum(t["tilt_deg"] * t["long_shed_m"] * t["larg_shed_m"] for t in fixed_tables) / area_f
        sx_n, sy_n = sum(t["normal_xy"][0] * t["long_shed_m"] * t["larg_shed_m"] for t in fixed_tables), sum(t["normal_xy"][1] * t["long_shed_m"] * t["larg_shed_m"] for t in fixed_tables)
        dom_a = math.degrees(math.atan2(sx_n, sy_n)) if math.hypot(sx_n, sy_n) > 1e-6 else 0.0
        summary.update(dominant_tilt_deg=round(dom_t, 2), dominant_azimuth_deg=round(dom_a, 2),
                       pitch_estimate_m=_estimate_pvc_pitch(fixed_tables, tracker=False, az_deg=(-dom_a if is_south else dom_a)))
    if tracker_tables:
        sx_a = sum(math.sin(math.radians(t["axis_azimuth_deg"])) * t["long_shed_m"] * t["larg_shed_m"] for t in tracker_tables)
        sy_a = sum(math.cos(math.radians(t["axis_azimuth_deg"])) * t["long_shed_m"] * t["larg_shed_m"] for t in tracker_tables)
        dom_ax = math.degrees(math.atan2(sx_a, sy_a)) if math.hypot(sx_a, sy_a) > 1e-6 else 0.0
        summary.update(dominant_axis_azimuth_deg=round(dom_ax, 2), min_phi_deg=min(t["min_phi_deg"] for t in tracker_tables),
                       max_phi_deg=max(t["max_phi_deg"] for t in tracker_tables),
                       pitch_estimate_m=_estimate_pvc_pitch(tracker_tables, tracker=True, az_deg=(-dom_ax if is_south else dom_ax)))
    if pvc_subset is not None:
        filtered = filter_pvc_subset(summary, pvc_subset)
        filtered["cad_coverage"] = summary["cad_coverage"]
        return filtered
    return summary
