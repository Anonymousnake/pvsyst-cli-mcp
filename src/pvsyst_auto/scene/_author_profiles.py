"""Geometry profiles and validation for authored PV scenes."""
from __future__ import annotations
import math
from pvsyst_auto.pvobject import pan_validation_fields
from pvsyst_auto.scene._model_identity import same_pan_model
from pvsyst_auto.scene._surface_topology import SceneValidationError as SurfaceValidationError, surface_loops
from pvsyst_auto.validation import finite_number as _finite
from pvsyst_auto.scene.geometry import coordinate_text as _num, rotate_z as _rotate_z

TOL, SMALLEST = 1e-6, 5e-7
HOUSE_KEYS = ("length_m", "width_m", "eave_height_m", "roof")
LAYOUT_KEYS = ("module_rows", "module_columns", "orientation", "row_spacing_m",
               "column_spacing_m", "clearance_m", "edge_margin_m")
GEOMETRY_KEYS = ("model_name", "nom_power_wp", "width_m", "length_m", "geometry_depth_m")
PLACED_LAYOUT_KEYS = ("module_rows", "module_columns", "orientation", "row_spacing_m",
                      "column_spacing_m", "origin_m", "roof_mesh")
MAX_PARTS, MAX_VERTICES, MAX_TRIANGLES = 128, 50000, 100000
MAX_OBSTACLES, MAX_TABLES = 64, 64
DEFAULT_MODULE_DEPTH_M = 0.035

class SceneValidationError(ValueError):
    """Bounded, actionable input diagnostics without mutating authored geometry."""
    def __init__(self, diagnostics):
        self.diagnostics = diagnostics[:100]
        self.truncated = len(diagnostics) > 100
        super().__init__("; ".join(row["message"] for row in self.diagnostics[:3]))

def _diagnostic(code, path, message, *, part=None, triangle=None, repair_hint=None):
    res = {"code": code, "path": path, "message": message,
           "repair_hint": repair_hint or "Correct the indicated input and submit a new preview."}
    if part is not None:
        res["part"] = part
    if triangle is not None:
        res["triangle"] = triangle
    return res

def _name(value):
    _vfail(not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 120,
           "Names must be 1..120 characters without surrounding whitespace")
    return value

def _vfail(cond, msg, *args):
    if cond:
        raise ValueError(msg % args if args else msg)

def _paired(fields, root, alias, label):
    """Both owning declarations must agree; conflicting or duplicate keys raise."""
    found = []
    for name in (root, alias):
        if (entry := fields.get(name)) is None:
            continue
        _vfail(len(entry) != 1, f"PAN {name} must occur exactly once")
        found.append((name, _finite(float(entry[0]), f"PAN {name}", positive=True)))
    _vfail(not found, f"PAN does not declare {label}")
    _vfail(len(found) == 2 and abs(found[0][1] - found[1][1]) > TOL * max(1.0, abs(found[0][1])),
           f"PAN {label} disagrees between {root} and {alias}")
    return found[0][1]

def _pick(fields, names, label):
    for name in names:
        if (entry := fields.get(name)) is None:
            continue
        _vfail(len(entry) != 1, f"PAN {name} must occur exactly once")
        _vfail(not (text := entry[0].strip()), f"PAN {name} must not be empty")
        return text
    raise ValueError(f"PAN does not declare {label}")

def _resolve_depth(fields, explicit):
    if explicit is not None:
        return explicit["depth_m"], "caller-provided"
    entries = fields.get("Depth")
    if entries and len(entries) == 1:
        try:
            parsed = float(entries[0])
            if math.isfinite(parsed) and parsed > 0:
                return parsed, "pan-commercial-depth"
        except ValueError:
            pass
    return DEFAULT_MODULE_DEPTH_M, "default-frame-depth"

def module_profile(fields, explicit=None):
    """Read PAN width/height in metres (XML scales by 1000 downstream)."""
    short_side, long_side = _paired(fields, "Width", "LargApp", "module width"), _paired(fields, "Height", "LongApp", "module height")
    try:
        nom_power = float(_pick(fields, ("PNom", "PNomModule"), "nom_power"))
    except ValueError:
        raise ValueError("PAN nom_power must be a number") from None
    _vfail(not math.isfinite(nom_power) or nom_power <= 0, "PAN nom_power must be a finite positive number")
    name, (depth, depth_source) = _pick(fields, ("Model",), "Model"), _resolve_depth(fields, explicit)
    if explicit is not None:
        makers = fields.get("Manufacturer", ())
        maker = makers[0] if len(makers) == 1 else ""
        _vfail(not same_pan_model(explicit["name"], name, maker, filename=explicit.get("pan_filename")),
               "module_geometry.model_name disagrees with the loose PAN")
        for label, actual, wanted in (("width_m", short_side, explicit["width_m"]),
                                      ("length_m", long_side, explicit["length_m"]), ("nom_power_wp", nom_power, explicit["nom_power"])):
            _vfail(abs(actual - wanted) > TOL * max(1.0, abs(actual)), f"module_geometry.{label} disagrees with the loose PAN")
    return {"length_m": long_side, "width_m": short_side, "nom_power": nom_power,
            "name": name, "depth_m": depth, "depth_source": depth_source, "metadata_source": "source-pan"}

def caller_geometry(geometry):
    """Validate explicit module metadata for a native database PAN reference."""
    if geometry is None:
        return None
    _vfail(not isinstance(geometry, dict) or set(geometry) != set(GEOMETRY_KEYS), "module_geometry must declare exactly " + ", ".join(GEOMETRY_KEYS))
    _vfail(not isinstance(geometry["model_name"], str) or not geometry["model_name"].strip(), "module_geometry.model_name must be non-empty text")
    return {"name": geometry["model_name"].strip(), "nom_power": _finite(geometry["nom_power_wp"], "nom_power_wp", positive=True),
            "length_m": _finite(geometry["length_m"], "length_m", positive=True), "width_m": _finite(geometry["width_m"], "width_m", positive=True),
            "depth_m": _finite(geometry["geometry_depth_m"], "geometry_depth_m", positive=True)}

def resolve_modules(components, pan_name, geometry):
    """Resolve loose workspace/builtin PAN metadata, falling back to explicit geometry."""
    explicit, pan_path = caller_geometry(geometry), None
    for library in ("workspace", "builtin"):
        if not (library == "builtin" and components.builtin is None) and (c := components._path("PAN", pan_name, library)).is_file():
            pan_path = c
            break
    if pan_path is None:
        _vfail(explicit is None, "The referenced PAN is neither a loose workspace nor an installed-library file; "
                                 "module_geometry is required and no vendor value is guessed")
        return explicit | {"metadata_source": "caller-provided-for-native-database-reference", "depth_source": "caller-provided"}, None
    pan_bytes = components._read(pan_path)
    inspected = components._inspect("PAN", pan_bytes)
    if inspected["format"] != "text":
        _vfail(explicit is None, "The referenced PAN is legacy binary and cannot be parsed; module_geometry is required")
        return explicit | {"metadata_source": "caller-provided-for-native-database-reference", "depth_source": "caller-provided"}, (pan_path, pan_bytes)
    _vfail(bool(inspected["structural_errors"]), "PAN has structural errors: " + "; ".join(inspected["structural_errors"]))
    _vfail(bool(inspected["known_value_errors"]), "PAN has value errors: " + "; ".join(inspected["known_value_errors"]))
    if explicit:
        explicit = {**explicit, "pan_filename": pan_path.name}
    return module_profile(pan_validation_fields(components._text("PAN", pan_bytes)[1]), explicit), (pan_path, pan_bytes)

def _per_table_geometry(layout):
    result = {}
    tables = layout.get("tables") if isinstance(layout, dict) else None
    if not isinstance(tables, list):
        return result
    for entry in tables:
        if not isinstance(entry, dict) or (geometry := entry.get("module_geometry")) is None:
            continue
        identifier = entry.get("source_subarray_id")
        if identifier is None:
            identifier = entry.get("orientation_id")
        else:
            _vfail(type(entry.get("orientation_id")) is not int or entry["orientation_id"] < 1, "source_subarray_id requires the table's orientation_id")
        _vfail(type(identifier) is not int or identifier < 1, "module_geometry is only supported on named tables that declare orientation_id")
        caller_geometry(geometry)
        _vfail(identifier in result and result[identifier] != geometry, f"Tables on source owner {identifier} declare conflicting module_geometry")
        result[identifier] = geometry
    return result

def resolve_source_geometry(components, source, module_geometry, layout=None):
    """Resolve each source group's module metadata once; returns (default_modules, pan_snapshots)."""
    groups = source.get("orientations") or []
    if not groups:
        modules, snapshot = resolve_modules(components, source["pan_name"], module_geometry)
        return modules, ([snapshot] if snapshot is not None else [])
    explicit = _per_table_geometry(layout)
    shared = len({group["pan_name"].casefold() for group in groups}) == 1
    snapshots = []
    for group in groups:
        identity = group.get("subarray_id", group["id"])
        requested = explicit.get(identity) or (module_geometry if shared else None)
        try:
            resolved, snapshot = resolve_modules(components, group["pan_name"], requested)
        except ValueError as exc:
            raise ValueError("Source orientation %d needs its own module geometry (%s): %s"
                             % (identity, group["pan_name"], exc)) from None
        if snapshot is not None and snapshot not in snapshots:
            snapshots.append(snapshot)
        group["module_geometry"] = resolved
    return groups[0]["module_geometry"], snapshots

def _vector(values, label):
    _vfail(not isinstance(values, list) or len(values) != 3, f"{label} must contain three numbers")
    return [_finite(value, label) for value in values]

def _vec_num(values, label):
    return [float(_num(v)) for v in _vector(values, label)]

def _sub(a, b):
    return [a[i] - b[i] for i in range(3)]

def _dot(a, b):
    value = sum(a[i] * b[i] for i in range(3))
    _vfail(not math.isfinite(value), "Derived geometry is not finite")
    return value

def _normal(a, b, c):
    u, v = _sub(b, a), _sub(c, a)
    normal = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
    length = math.hypot(*normal)
    _vfail(not math.isfinite(length) or length == 0, "Mesh triangles must be finite and non-degenerate")
    return [value / length for value in normal]

def _surface_details(exc, part):
    details = exc.to_dict()
    for edge in details["bad_edges"]:
        edge["coords"] = [list(part["vertices"][i]) for i in edge["vertices"]]
    return details

def mesh_house_profile(house):
    if set(house) != {"kind", "meshes"} or not isinstance(house["meshes"], list):
        raise SceneValidationError([_diagnostic("mesh_fields", "house.meshes", "A mesh house must declare exactly kind and meshes")])
    if not 1 <= len(house["meshes"]) <= MAX_PARTS:
        raise SceneValidationError([_diagnostic("mesh_count", "house.meshes", f"Declare 1..{MAX_PARTS} named house meshes")])
    parts, names, vertex_count, triangle_count, errors = [], set(), 0, 0, []
    for index, part in enumerate(house["meshes"]):
        path = f"house.meshes[{index}]"
        if not isinstance(part, dict) or set(part) != {"name", "vertices", "triangles"}:
            errors.append(_diagnostic("mesh_fields", path, "Each mesh must declare exactly name, vertices and triangles"))
            continue
        try:
            name = _name(part["name"])
        except ValueError as exc:
            errors.append(_diagnostic("mesh_name", path + ".name", str(exc)))
            continue
        if name.casefold() in names:
            errors.append(_diagnostic("duplicate_mesh_name", path + ".name", "House mesh names must be unique, ignoring case", part=name))
        names.add(name.casefold())
        vertices, triangles = part["vertices"], part["triangles"]
        if not isinstance(vertices, list) or len(vertices) < 3:
            errors.append(_diagnostic("mesh_vertices", path + ".vertices", "Each mesh needs at least three vertices", part=name))
            continue
        if not isinstance(triangles, list) or not triangles:
            errors.append(_diagnostic("mesh_triangles", path + ".triangles", "Each mesh needs explicit triangle indices", part=name))
            continue
        vertex_count, triangle_count = vertex_count + len(vertices), triangle_count + len(triangles)
        if vertex_count > MAX_VERTICES or triangle_count > MAX_TRIANGLES:
            errors.append(_diagnostic("mesh_ceiling", path, "House mesh payload exceeds the adapter vertex/triangle ceiling", part=name))
            break
        serialized = []
        for vi, vertex in enumerate(vertices):
            try:
                serialized.append(_vec_num(vertex, "Mesh vertex"))
            except ValueError as exc:
                serialized.append(None)
                errors.append(_diagnostic("mesh_coordinate", f"{path}.vertices[{vi}]", str(exc), part=name))
        seen_faces = set()
        for ti, triangle in enumerate(triangles):
            face_path = f"{path}.triangles[{ti}]"
            if (not isinstance(triangle, list) or len(triangle) != 3
                    or any(type(idx) is not int or not 0 <= idx < len(vertices) for idx in triangle) or len(set(triangle)) != 3):
                errors.append(_diagnostic("triangle_indices", face_path, "Triangles require three distinct, in-range, zero-based integer indices", part=name, triangle=ti))
                continue
            if any(serialized[v] is None for v in triangle):
                continue
            points = [serialized[v] for v in triangle]
            try:
                _normal(*points)
                key = tuple(sorted(tuple(p) for p in points))
                _vfail(key in seen_faces, "A coincident triangle is repeated within this mesh")
                seen_faces.add(key)
            except ValueError as exc:
                row = _diagnostic("triangle_geometry", face_path, str(exc), part=name, triangle=ti, repair_hint="Replace the indicated triangle; check vertex coordinates, six-decimal collapse and duplicated faces.")
                if not errors:  # Attach topology to the first legacy rejection, after the size and index guards.
                    try:
                        surface_loops(serialized, triangles[:ti + 1], [], {}, object_name=name, source_path=path)
                    except SurfaceValidationError as invalid:
                        row.update(_surface_details(invalid, part))
                errors.append(row)
        parts.append({"name": name, "vertices": serialized, "triangles": triangles})
        if len(errors) > 100:
            break
    if errors:
        raise SceneValidationError(errors)
    return {"kind": "mesh", "meshes": parts}

def _inside_triangle(point, a, b, c):
    normal = _normal(a, b, c)
    for start, end in ((a, b), (b, c), (c, a)):
        u, v = _sub(end, start), _sub(point, start)
        if _dot([u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]], normal) < -TOL * max(1.0, math.hypot(*u)):
            return False
    return True

def house_profile(house):
    """Validate mesh or rectangular-roof house inputs."""
    if isinstance(house, dict) and house.get("kind") == "mesh":
        return mesh_house_profile(house)
    _vfail(not isinstance(house, dict) or set(house) != set(HOUSE_KEYS), "house must declare exactly length_m, width_m, eave_height_m and roof")
    length, width, eave = (_finite(house[k], k, positive=True) for k in ("length_m", "width_m", "eave_height_m"))
    roof = house["roof"]
    _vfail(not isinstance(roof, dict) or roof.get("kind") not in ("flat", "gable"), "roof.kind must be flat or gable")
    if roof["kind"] == "flat":
        _vfail(set(roof) != {"kind"}, "flat roof accepts only kind")
        return {"kind": "flat", "length_m": length, "width_m": width, "eave_height_m": eave, "roof_rise_m": 0.0, "pitch_deg": None}
    _vfail(set(roof) != {"kind", "pitch_deg"}, "gable roof accepts only kind and pitch_deg")
    pitch = _finite(roof["pitch_deg"], "roof.pitch_deg", positive=True, maximum=90.0)
    _vfail(not 0.0 < pitch < 90.0, "roof.pitch_deg must be strictly between 0 and 90 degrees")
    ridge = (width / 2.0) * math.tan(math.radians(pitch))
    _vfail(not math.isfinite(ridge), "Derived ridge height is not finite")
    return {"kind": "gable", "length_m": length, "width_m": width, "eave_height_m": eave, "roof_rise_m": ridge, "pitch_deg": pitch}

def _box_faces():
    return [[0, 2, 1], [0, 3, 2], [0, 1, 5], [0, 5, 4], [3, 6, 2], [3, 7, 6],
            [0, 4, 7], [0, 7, 3], [1, 2, 6], [1, 6, 5], [4, 5, 6], [4, 6, 7]]

def _wall_mesh(start, end, height_m, thickness_m):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    _vfail(length <= 1e-4, "Wall start_m and end_m must be separated by > 0.1 mm in XY")
    nx, ny, z0, z1 = -dy / length * (thickness_m / 2.0), dx / length * (thickness_m / 2.0), start[2], end[2]
    pts = [(cx, cy, cz + dh) for dh in (0.0, height_m)
           for cx, cy, cz in ((start[0] - nx, start[1] - ny, z0), (end[0] - nx, end[1] - ny, z1),
                              (end[0] + nx, end[1] + ny, z1), (start[0] + nx, start[1] + ny, z0))]
    return [[float(_num(c)) for c in p] for p in pts], _box_faces()

def _tree_proxy_mesh(origin, top_h, trunk_h, crown_d, trunk_d, rotation_deg):
    """Low-poly closed prism proxy for COLLADA preview; native export emits oeTree."""
    ox, oy, oz = origin

    def box_at(hw, z0, z1):
        return [[float(_num(ox + rx)), float(_num(oy + ry)), float(_num(oz + rz))] for rx, ry, rz in (
            _rotate_z((sx * hw, sy * hw, z), rotation_deg) for z in (z0, z1) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)))]

    return box_at(trunk_d / 2.0, 0.0, trunk_h) + box_at(crown_d / 2.0, trunk_h, trunk_h + max(top_h - trunk_h, 0.05)), _box_faces() + [[i + 8 for i in f] for f in _box_faces()]

def _obs_rot(raw, prefix):
    rot = _finite(raw.get("rotation_deg", 0.0), f"{prefix}.rotation_deg", minimum=-360.0, maximum=360.0)
    _vfail(not -360.0 < rot < 360.0, f"{prefix}.rotation_deg must be strictly between -360 and 360")
    return rot

def _obs_keys(raw, req, opt, label):
    _vfail(not req <= set(raw) <= (req | opt), f"{label} declares unexpected or missing keys")

def obstacle_profiles(obstacles, existing_names=()):
    """Validate and normalize optional scene obstacles (building, tree, wall, mesh)."""
    if obstacles is None:
        return []
    if not isinstance(obstacles, list) or not 1 <= len(obstacles) <= MAX_OBSTACLES:
        raise SceneValidationError([_diagnostic("obstacle_list", "obstacles", f"obstacles must be a non-empty list of at most {MAX_OBSTACLES} entries")])
    names, records, vertex_count, triangle_count, errors = {n.casefold() for n in existing_names}, [], 0, 0, []
    for index, raw in enumerate(obstacles):
        path = f"obstacles[{index}]"
        if not isinstance(raw, dict) or "kind" not in raw:
            errors.append(_diagnostic("obstacle_fields", path, "Each obstacle must be an object declaring kind"))
            continue
        kind = raw.get("kind")
        if kind not in ("building", "tree", "wall", "mesh"):
            errors.append(_diagnostic("obstacle_kind", path + ".kind", "Obstacle kind must be building, tree, wall, or mesh"))
            continue
        try:
            name = _name(raw.get("name"))
            _vfail(name.casefold() in names, "Obstacle names must be unique and distinct from house mesh names")
            names.add(name.casefold())
            if kind == "building":
                _obs_keys(raw, {"kind", "name", "origin_m", "length_m", "width_m", "height_m"}, {"rotation_deg", "roof"}, "building obstacle")
                origin = _vec_num(raw["origin_m"], "building.origin_m")
                length, width, height = (_finite(raw[k], f"building.{k}", positive=True) for k in ("length_m", "width_m", "height_m"))
                rot, roof = _obs_rot(raw, "building"), raw.get("roof")
                pts, tris = house_mesh(house_profile({"length_m": length, "width_m": width, "eave_height_m": height, "roof": roof if roof is not None else {"kind": "flat"}}))
                verts = [[float(_num(origin[i] + _rotate_z(p, rot)[i])) for i in range(3)] for p in pts]
                spec = {"kind": "building", "name": name, "origin_m": origin, "length_m": length, "width_m": width,
                        "height_m": height, "rotation_deg": rot, **({"roof": roof} if roof is not None else {})}
                rec = {"kind": "building", "name": name, "vertices": verts, "triangles": [list(f) for f in tris], "spec": spec}
            elif kind == "wall":
                _obs_keys(raw, {"kind", "name", "start_m", "end_m", "height_m"}, {"thickness_m"}, "wall obstacle")
                start, end = (_vec_num(raw[k], f"wall.{k}") for k in ("start_m", "end_m"))
                height, thick = _finite(raw["height_m"], "wall.height_m", positive=True), _finite(raw.get("thickness_m", 0.2), "wall.thickness_m", positive=True)
                verts, faces = _wall_mesh(start, end, height, thick)
                spec = {"kind": "wall", "name": name, "start_m": start, "end_m": end, "height_m": height, "thickness_m": thick}
                rec = {"kind": "wall", "name": name, "vertices": verts, "triangles": faces, "spec": spec}
            elif kind == "mesh":
                _vfail(set(raw) != {"kind", "name", "vertices", "triangles"}, "mesh obstacle requires exactly kind, name, vertices, and triangles")
                sub = mesh_house_profile({"kind": "mesh", "meshes": [{"name": name, "vertices": raw["vertices"], "triangles": raw["triangles"]}]})["meshes"][0]
                spec = {"kind": "mesh", "name": name, "vertices": sub["vertices"], "triangles": sub["triangles"]}
                rec = {**spec, "spec": spec}
            else:
                req = {"kind", "name", "origin_m", "top_height_m", "middle_height_m", "bottom_height_m", "trunk_height_m", "crown_diameter_m", "trunk_diameter_m"}
                _obs_keys(raw, req, {"rotation_deg"}, "tree obstacle")
                origin = _vec_num(raw["origin_m"], "tree.origin_m")
                top_h, mid_h, bot_h, trunk_h, crown_d, trunk_d = (
                    _finite(raw[k], f"tree.{k}", positive=True)
                    for k in ("top_height_m", "middle_height_m", "bottom_height_m", "trunk_height_m", "crown_diameter_m", "trunk_diameter_m"))
                rot = _obs_rot(raw, "tree")
                verts, faces = _tree_proxy_mesh(origin, top_h, trunk_h, crown_d, trunk_d, rot)
                spec = {"kind": "tree", "name": name, "origin_m": origin, "top_height_m": top_h, "middle_height_m": mid_h,
                        "bottom_height_m": bot_h, "trunk_height_m": trunk_h, "crown_diameter_m": crown_d, "trunk_diameter_m": trunk_d, "rotation_deg": rot}
                rec = {**spec, "vertices": verts, "triangles": faces, "spec": spec}
            vertex_count, triangle_count = vertex_count + len(rec["vertices"]), triangle_count + len(rec["triangles"])
            _vfail(vertex_count > MAX_VERTICES or triangle_count > MAX_TRIANGLES, "Obstacles exceed the adapter vertex/triangle ceiling")
            records.append(rec)
        except (ValueError, SceneValidationError) as exc:
            row = _diagnostic("obstacle_invalid", path, str(exc))
            if isinstance(exc, SceneValidationError) and "bad_edges" in exc.diagnostics[0]:
                row.update(exc.diagnostics[0], code="obstacle_invalid", path=path, source_path=path)
            errors.append(row)
    if errors:
        raise SceneValidationError(errors)
    return records

def house_mesh(profile):
    """Closed box for a flat roof; symmetric gable prism with ridge parallel to local X."""
    length, width, eave = profile["length_m"], profile["width_m"], profile["eave_height_m"]
    base = [(x, y, z) for z in (0, eave) for x, y in ((0, 0), (length, 0), (length, width), (0, width))]
    if profile["kind"] == "flat":
        return base, [tuple(f) for f in _box_faces()]
    ridge, half = eave + profile["roof_rise_m"], width / 2.0
    return base + [(0, half, ridge), (length, half, ridge)], [
        (0, 2, 1), (0, 3, 2), (0, 1, 5), (0, 5, 4), (3, 6, 2), (3, 7, 6), (0, 4, 8), (0, 8, 7),
        (0, 7, 3), (1, 2, 6), (1, 6, 9), (1, 9, 5), (4, 9, 8), (4, 5, 9), (7, 8, 9), (7, 9, 6)]
