"""PVsyst shading objects shared by the field compiler and readback checks."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import json
import math

from .. import domain
from ..domain import require


def _angle(value):
    exact = Decimal(str(value))
    return f"{exact:.6f}" if exact == exact.quantize(Decimal("0.000001")) else f"{exact:f}"


def _point(point):
    return ",".join(f"{value:.6f}" for value in point)


def _check_module_name(name):
    require(isinstance(name, str) and name and name == name.strip() and name.isprintable() and ";" not in name,
            "invalid scene component name")


def _module_name(name, width, length):
    _check_module_name(name)
    return f"{name};{width:.15g};{length:.15g}"


def horizon_rows(horizon):
    if horizon is None:
        return ()
    require(type(horizon) is domain.HorizonProfile, "expected resolved horizon profile")
    points = tuple(horizon.points_deg) + ((0.0, 0.0),) * (100 - len(horizon.points_deg))
    return ("PVObject_Horizon=pvHorizon", f"  Comment={horizon.name}", "  Flags=$01", "  FracAlbedo=1.000",
            "  HorizonLine=TCubicProfile", "    NPtsMax=100", f"    NPtsEff={len(horizon.points_deg)}",
            "    LastCompile=$81", "    Mode=1",
            *(f"    Point_{index}={azimuth:.1f},{elevation:.1f}" for index, (azimuth, elevation) in enumerate(points, 1)),
            "  End of TCubicProfile", "End of PVObject pvHorizon")


@dataclass(frozen=True)
class Orientation:
    mount: domain.PlaneMount
    pair: int | None
    chord: float | None
    bifacial: domain.ResolvedBifacial | None


def orientation_map(plant):
    mounts = {m.plane_id: m for m in plant.mounts}
    rear = {spec.orientation_id: spec for spec in plant.bifacial}
    planes, chords = {}, {}
    pairs = defaultdict(set)
    for array in plant.arrays:
        for key in array.orientation_ids:
            require(planes.setdefault(key, array.plane_id) == array.plane_id, "conflicting orientation planes")
            if mounts[array.plane_id].dome:
                pairs[array.plane_id].add(key)
    for table in plant.tables:
        key = table.orientation_id
        if mounts[planes[key]].tracking:
            require(chords.setdefault(key, table.depth_m) == table.depth_m, "inconsistent tracker chord")
    partners = {}
    for ids in pairs.values():
        require(len(ids) == 2, "expected paired Dome orientations")
        front, back = sorted(ids)
        partners[front], partners[back] = back, front
    return {key: Orientation(mounts[plane], partners.get(key), chords.get(key), rear.get(key))
            for key, plane in sorted(planes.items())}


def _dome_pairs(tables, orientations):
    """NoPairField addresses the other object's NoObjCreated, independently of NoOrient."""
    objects = {}
    for number, table in enumerate(tables, 2):
        key = table.orientation_id, table.origin_m
        if orientations[table.orientation_id].pair:
            require(key not in objects, "duplicate Dome face")
            objects[key] = number
    result = {}
    for (orientation, origin), number in objects.items():
        other = orientations[orientation].pair, origin
        require(other in objects, "unpaired Dome origin")
        result[number] = objects[other]
    return result


def _check_dimensions(table, mount, width, length):
    across, slope = (length, width) if mount.orientation == "landscape" else (width, length)
    span = table.columns * across + (table.columns - 1) * mount.spacing_x_m
    depth = table.rows * slope + (table.rows - 1) * mount.spacing_y_m
    if mount.tracking:
        depth += mount.tracking.central_gap_m
    require(min(width, length) > 0 and math.isclose(span, table.width_m, rel_tol=1e-12, abs_tol=1e-6)
            and math.isclose(depth, table.depth_m, rel_tol=1e-12, abs_tol=1e-6), "table differs from PAN geometry")


def _spans(table, mount):
    if mount.tracking:
        return table.depth_m, table.width_m
    return table.width_m, table.depth_m


def _partition(table, mount):
    length, breadth = _spans(table, mount)
    partition = mount.partition
    if partition:
        x, y = partition.partitions_x, partition.partitions_y
        if mount.tracking:
            x, y = y, x
        return (f"DXModule={length / x:.6f}", f"DYModule={breadth / y:.6f}",
                f"FracOmbreMod={partition.electrical_effect_fraction:.3f}")
    if mount.tracking or mount.dome:
        return (f"DXModule={length:.6f}", f"DYModule={breadth:.6f}")
    return ()


def _table_rows(index, table, field, panel, dimensions, mount, pair=None, main=False):
    width, length = dimensions
    _check_dimensions(table, mount, width, length)
    track = mount.tracking
    long_shed, larg_shed = _spans(table, mount)
    kind, flags = "pvShdArrayTable", "$02200024"
    extra = ["  Cadre=0.000000,0.000000,0.000000,0.000000,"]
    if track:
        kind, flags = "pvShdArrayTracking", "$02200074"
        extra = ["  PitchNS=0.000", f"  PitchEW={field.pitch_m:.3f}", "  AxisOrig=2"]
    elif mount.dome:
        kind, flags = "pvShdArrayDome", "$02200054"
        extra = [f"  PitchNS={field.pitch_m:.3f}", "  PitchEW=0.000", f"  IsMainField={main}",
                 f"  TopSpacing={mount.dome.top_spacing_m:.3f}", f"  NoPairField={pair}"]
    return [f"PVObject_{index}={kind}", "  Version=8.1.7", f"  Flags={flags}",
            f"  NoObjCreated={index + 1}", "  NPElemRes=10", f"  DOrigine={_point(table.origin_m)}",
            f"  DInclin={_angle(0 if track else field.tilt_deg)}", "  BaseSlope=0.000000",
            f"  DAzimut={_angle(track.axis_azimuth_deg if track else field.azimuth_deg)}",
            "  Source=osPVsyst" if track or mount.dome else "  Source=osPVCollada",
            "  NElemChamps=1", f"  NoOrient={table.orientation_id}",
            f"  PanneauPVName={_module_name(panel, width, length)}", f"  ModSpacingX={mount.spacing_x_m:.3f}",
            f"  ModSpacingY={mount.spacing_y_m:.3f}", f"  NModInHeight={table.rows}", f"  NModInWidth={table.columns}",
            "  ModuleOrient=moLandscape" if mount.orientation == "landscape" else "  ModuleOrient=moPortrait",
            *("  " + row for row in _partition(table, mount)),
            f"  LongShed={long_shed:.6f}", f"  LargShed={larg_shed:.6f}",
            "  TypeOrigine=2" if track or mount.dome else "  TypeOrigine=1", *extra, f"End of PVObject {kind}"]


def _mesh_rows(index, mesh):
    origin = mesh.vertices_m[0]
    points = tuple(tuple(value - base for value, base in zip(point, origin)) for point in mesh.vertices_m)
    faces = ",".join(",".join(("-1", *(str(vertex) for vertex in face))) for face in mesh.triangles) + ","
    rows = [f"PVObject_{index}=pvShdGenObject", "  Version=8.1.7", "  Flags=$02200006",
            f"  NoObjCreated={index + 1}", f"  NPElements={4 * len(mesh.triangles)}", f"  NElements={len(mesh.triangles)}",
            "  ColorSurf=$00C0C0C0", f"  DOrigine={_point(origin)}", "  DInclin=0.000000", "  BaseSlope=0.000000",
            "  DAzimut=0.000000", "  Source=osPVCollada", f"  Sommets, TPoly3D={len(points)} Point3D"]
    rows.extend(f"    Point_{number}={_point(point)}" for number, point in enumerate(points, 1))
    rows.extend(("  End of TPoly3D", f"  Faces={faces}", "End of PVObject pvShdGenObject"))
    return rows


def _tree_rows(index, tree):
    params = ",".join(f"{value:.3f}" for value in (tree.top_height_m, tree.middle_height_m, tree.bottom_height_m,
                                                     tree.trunk_height_m, tree.crown_diameter_m, tree.trunk_diameter_m)) + ","
    return (f"PVObject_{index}=pvShdElemObject", f"  Comment=Tree {tree.id}", "  Version=8.1.7", "  Flags=$02200004",
            f"  NoObjCreated={index + 1}", "  ColorSurf=$8000", "  ColorBord=$275E", f"  DOrigine={_point(tree.origin_m)}",
            "  DInclin=0.000000", "  BaseSlope=0.000000", f"  DAzimut={tree.rotation_deg:.3f}",
            "  Source=osPVsyst", "  ObjetElemType=oeTree", f"  Params={params}", "End of PVObject pvShdElemObject")


def render_scene(groups, fields, panel, *, plant, components):
    """Field keys are plane IDs. Table coordinates are already native west/south/up."""
    objects = []
    if plant is not None:
        arrays = {a.id: a for a in plant.arrays}
        orientations = orientation_map(plant)
        pairs = _dome_pairs(plant.tables, orientations)
        for index, table in enumerate(plant.tables, 1):
            array = arrays[table.array_id]
            orient = orientations[table.orientation_id]
            main = orient.pair is not None and table.orientation_id < orient.pair
            objects.append(_table_rows(index, table, fields[array.plane_id], array.module_model,
                                       components[array.module_model], orient.mount, pairs.get(index + 1), main))
        for obstacle in plant.obstacles:
            render = _mesh_rows if isinstance(obstacle, domain.Mesh) else _tree_rows
            objects.append(render(len(objects) + 1, obstacle))
    else:
        for key, ((plane, field), origins) in enumerate(zip(fields.items(), groups, strict=True), 1):
            mount = domain.PlaneMount(plane, "portrait", 0., 0., "fixed")
            for origin in origins:
                table = domain.TablePlacement(plane, key, origin, field.rows, field.columns,
                                              field.columns * field.module_width_m, field.rows * field.module_length_m)
                objects.append(_table_rows(len(objects) + 1, table, field, panel, components[panel], mount))
    total = len(objects)
    members = "".join(f"{index + 2}," for index in range(total))
    partitions = plant is not None and any(m.partition for m in plant.mounts)
    flags = "$000A0300" if partitions else "$20000100"
    fraction = () if partitions else ("  FracOmbreMod=1.000",)
    return ("PVObject_Ombrage=pvShading", "  Comment=Survey", f"  Flags={flags}", "  Precision=1",
            *fraction, "  FracOmbreThin=0.400", "  DisplayedRef=refGeographical",
            f"  ListeObjets, list of={total} TShdObject", *("    " + row for obj in objects for row in obj),
            "  End of ListeObjets", "  ObjectsGroups, list of=1 TGroupeObjetsOmbrage", "    ObjectsGroup=1",
            "      PVObject_=pvShdObjectGroup", "        Comment=Survey", "        Version=8.1.7",
            "        Flags=$00", f"        Objects={members}", "      End of PVObject pvShdObjectGroup",
            "  End of List ObjectsGroups", "End of PVObject pvShading")


def _fields(rows):
    fields = {}
    for row in rows:
        key, sep, value = row.partition("=")
        if sep:
            key = key.strip()
            require(key not in fields, "duplicate scene field " + key)
            fields[key] = value if key == "PanneauPVName" else value.strip()
    return fields


def _verify_horizon(rows, horizon):
    markers = [i for i, row in enumerate(rows) if row.startswith("PVObject_") and row.endswith("=pvHorizon")]
    require(len(markers) == rows.count("End of PVObject pvHorizon") == int(horizon is not None),
            "saved horizon presence mismatch")
    if horizon is None:
        return
    start = markers[0]
    end = rows.index("End of PVObject pvHorizon", start)
    profile = _fields(rows[start:end])
    require(profile.get("PVObject_Horizon") == "pvHorizon" and profile.get("Comment") == horizon.name
            and profile.get("HorizonLine") == "TCubicProfile" and profile.get("NPtsMax") == "100"
            and profile.get("NPtsEff") == str(len(horizon.points_deg)) and profile.get("Flags") == "$01",
            "saved horizon profile mismatch")
    points = {key: raw for key, raw in profile.items() if key.startswith("Point_")}
    expected = horizon.points_deg + ((0., 0.),) * (100 - len(horizon.points_deg))
    require(points == {f"Point_{i}": f"{x:.1f},{y:.1f}" for i, (x, y) in enumerate(expected, 1)},
            "saved horizon points mismatch")


def _verify_obstacle(kind, fields, item):
    require(fields.get("DInclin") == fields.get("BaseSlope") == "0.000000", "unexpected obstacle slope")
    if isinstance(item, domain.Tree):
        params = (item.top_height_m, item.middle_height_m, item.bottom_height_m, item.trunk_height_m,
                  item.crown_diameter_m, item.trunk_diameter_m)
        require(kind == "pvShdElemObject" and fields.get("ObjetElemType") == "oeTree"
                and fields.get("DOrigine") == _point(item.origin_m) and fields.get("DAzimut") == f"{item.rotation_deg:.3f}"
                and fields.get("Params") == "".join(f"{v:.3f}," for v in params), "saved tree mismatch")
        return
    _verify_mesh(kind, fields, item)


def _verify_mesh(kind, fields, item):
    origin = item.vertices_m[0]
    require(kind == "pvShdGenObject" and fields.get("DOrigine") == _point(origin)
            and fields.get("DAzimut") == "0.000000"
            and fields.get("Sommets, TPoly3D") == f"{len(item.vertices_m)} Point3D", "saved mesh origin mismatch")
    points = {k: v for k, v in fields.items() if k.startswith("Point_")}
    require(len(points) == len(item.vertices_m), "saved mesh vertex count mismatch")
    for i, vertex in enumerate(item.vertices_m, 1):
        relative = tuple(x - base for x, base in zip(vertex, origin, strict=True))
        require(points.get(f"Point_{i}") == _point(relative), "saved mesh vertex mismatch")
    require(fields.get("NPElements") == str(len(item.triangles) * 4)
            and fields.get("NElements") == str(len(item.triangles))
            and fields.get("Faces") == "".join(f"-1,{a},{b},{c}," for a, b, c in item.triangles),
            "saved mesh faces mismatch")


def _verify_table(kind, fields, table, plane, pitch, panel, orient, pair):
    mount = orient.mount
    track = mount.tracking
    module, width, length = fields.get("PanneauPVName", "").rsplit(";", 2)
    _check_module_name(module)
    require(module == panel, "saved table PAN mismatch")
    _check_dimensions(table, mount, float(width), float(length))
    module_orient = ("moLandscape", "moLandScape") if mount.orientation == "landscape" else ("moPortrait",)
    require(fields.get("ModuleOrient") in module_orient and fields.get("NoOrient") == str(table.orientation_id)
            and fields.get("DOrigine") == _point(table.origin_m) and fields.get("NElemChamps") == "1"
            and fields.get("DInclin") == _angle(0 if track else plane.tilt_deg)
            and fields.get("DAzimut") == _angle(track.axis_azimuth_deg if track else plane.azimuth_deg)
            and fields.get("BaseSlope") == "0.000000", "saved table placement mismatch")
    _verify_dimensions(fields, table, mount)
    _verify_mount(kind, fields, table, orient, pair, pitch)


def _verify_dimensions(fields, table, mount):
    length, breadth = _spans(table, mount)
    require(fields.get("NModInHeight") == str(table.rows) and fields.get("NModInWidth") == str(table.columns)
            and fields.get("ModSpacingX") == f"{mount.spacing_x_m:.3f}"
            and fields.get("ModSpacingY") == f"{mount.spacing_y_m:.3f}"
            and fields.get("LongShed") == f"{length:.6f}" and fields.get("LargShed") == f"{breadth:.6f}",
            "saved table dimensions mismatch")
    observed = {k: v for k, v in fields.items() if k in ("DXModule", "DYModule", "FracOmbreMod")}
    require(observed == _fields(_partition(table, mount)), "saved partition mismatch")


def _verify_mount(kind, fields, table, orient, pair, pitch):
    mount = orient.mount
    track = mount.tracking
    require(fields.get("TypeOrigine") == ("2" if track or mount.dome else "1"), "saved table origin type mismatch")
    if track:
        require(kind == "pvShdArrayTracking" and fields.get("PitchEW") == f"{pitch:.3f}"
                and fields.get("AxisOrig") == "2", "saved tracker mismatch")
    elif mount.dome:
        require(kind == "pvShdArrayDome" and fields.get("IsMainField") == str(table.orientation_id < orient.pair)
                and fields.get("NoPairField") == str(pair) and fields.get("TopSpacing") == f"{mount.dome.top_spacing_m:.3f}"
                and fields.get("PitchNS") == f"{pitch:.3f}", "saved Dome pair mismatch")
    else:
        require(kind == "pvShdArrayTable", "saved fixed table mismatch")


def verify_detailed_scene(model, body, rows):
    plant = model.spec.intent.plant
    _verify_horizon(body, plant.horizon)
    orientations = orientation_map(plant)
    pairs = _dome_pairs(plant.tables, orientations)
    planes = {p.plane_id: p for p in model.spec.planes}
    pitch = {key: json.loads(model.spec.ledger.cite(p.geometry_fact_id, "geometry").normalized)["pitch_m"]
             for key, p in planes.items()}
    arrays = {a.id: a for a in plant.arrays}
    total = len(plant.tables) + len(plant.obstacles)
    marker = f"ListeObjets, list of={total} TShdObject"
    require(rows.count(marker) == rows.count("End of ListeObjets") == 1, "saved detailed scene count mismatch")
    pos = rows.index(marker) + 1
    header = _fields(rows[:pos])
    flags = "$000A0300" if any(m.partition for m in plant.mounts) else "$20000100"
    require(header.get("Flags") == flags and sum(r.startswith("PVObject_") for r in rows) == total + 1,
            "saved shading mode or object inventory mismatch")
    stop = rows.index("End of ListeObjets")
    for index, item in enumerate((*plant.tables, *plant.obstacles), 1):
        require(pos < stop, "missing scene object")
        key, _, kind = rows[pos].partition("=")
        require(key == f"PVObject_{index}", "saved scene object order mismatch")
        end = rows.index("End of PVObject " + kind, pos)
        fields = _fields(rows[pos + 1:end])
        require(fields.get("NoObjCreated") == str(index + 1), "saved object identity mismatch")
        if isinstance(item, domain.TablePlacement):
            array = arrays[item.array_id]
            _verify_table(kind, fields, item, planes[array.plane_id], pitch[array.plane_id], array.module_model,
                          orientations[item.orientation_id], pairs.get(index + 1))
        else:
            _verify_obstacle(kind, fields, item)
        pos = end + 1
    members = "".join(f"{i + 2}," for i in range(total))
    group = _fields(rows[pos:])
    require(pos == stop and group.get("PVObject_") == "pvShdObjectGroup" and group.get("Objects") == members
            and rows.count("End of PVObject pvShdObjectGroup") == 1, "saved scene group mismatch")
