"""Serialize PVsyst mesh and parametric tree records for both CAD and house imports."""
from pvsyst_auto.validation import HEADLESS_RECORD_VERSION
from pvsyst_auto.scene.geometry import rotate_z as _rotate_z

FORMAT = {
    "shading_scalars": [("Precision", "1"), ("FracOmbreMod", "1.000"), ("FracOmbreThin", "0.400"), ("DisplayedRef", "refGeographical")],
    "version": HEADLESS_RECORD_VERSION, "table_flags": "$02200024", "table_npelemres": "10",
    "table_colors": [("ColorTechn", "$00FF0000"), ("ColorSurf", "$00FF9999"), ("ColorBord", "$00505050")],
    "gen_flags": "$02200006", "gen_color": "$00C0C0C0", "group_flags": "$00", "source": "osPVCollada",
    "type_origine": "1", "nelemchamps": "1", "cadre": "0.000000,0.000000,0.000000,0.000000,",
    "modspacing": "0.000", "base_slope": "0.000000", "moduleorient": {"landscape": "moLandScape", "portrait": "moPortrait"},
    "ml_owner_flags": "$0B00", "ml_glob_state": "mlDefStrings", "ml_subfields_origin": "so3DShadings",
    "ml_table_flags": "$05", "ml_table_state": "mlDefStrings",
}

def _n6(value):
    return f"{0.0 if value == 0 else float(value):.6f}"

def _n3(value):
    return f"{0.0 if value == 0 else float(value):.3f}"

def _faces(obj):
    return obj["triangles"] if "triangles" in obj else obj["faces"]

def _kv(indent, *pairs):
    pad = " " * indent
    return [f"{pad}{k}={v}" for k, v in pairs]


def _shd_object(idx, noc, world, faces):
    """Serialize one pvShdGenObject block."""
    origin = world[0]
    local = [[p[k] - origin[k] for k in range(3)] for p in world]
    npe = sum(1 + len(face) for face in faces)
    lines = [f"      PVObject_{idx}=pvShdGenObject", *_kv(
        8, ("Version", FORMAT["version"]), ("Flags", FORMAT["gen_flags"]), ("NoObjCreated", noc),
        ("NPElements", npe), ("NElements", len(faces)), ("ColorSurf", FORMAT["gen_color"]),
        ("DOrigine", ",".join(_n6(v) for v in origin)), ("DInclin", FORMAT["base_slope"]),
        ("BaseSlope", FORMAT["base_slope"]), ("DAzimut", FORMAT["base_slope"]), ("Source", FORMAT["source"]),
    ), f"        Sommets, TPoly3D={len(world)} Point3D"]
    lines.extend("          Point_%d=" % i + ",".join(_n6(v) for v in p) for i, p in enumerate(local, 1))
    lines.append("        End of TPoly3D")
    lines.append("        Faces=" + "".join("-1," + ",".join(str(i) for i in face) + "," for face in faces))
    return [*lines, "      End of PVObject pvShdGenObject"]


def _shd_tree(idx, noc, obstacle, anchor_azim, turn):
    """Serialize one parametric tree pvShdElemObject (ObjetElemType=oeTree)."""
    world_origin = _rotate_z(tuple(obstacle["origin_m"]), turn)
    keys = ("top_height_m", "middle_height_m", "bottom_height_m", "trunk_height_m", "crown_diameter_m", "trunk_diameter_m")
    params = ",".join(_n3(obstacle[k]) for k in keys) + ","
    return [
        f"      PVObject_{idx}=pvShdElemObject",
        *_kv(8, ("Comment", obstacle["name"]), ("Version", FORMAT["version"]), ("Flags", "$02200004"),
             ("NoObjCreated", noc), ("ColorSurf", "$8000"), ("ColorBord", "$275E"),
             ("DOrigine", ",".join(_n6(v) for v in world_origin)), ("DInclin", FORMAT["base_slope"]),
             ("BaseSlope", FORMAT["base_slope"]), ("DAzimut", _n6(anchor_azim + obstacle["rotation_deg"])),
             ("Source", "osPVsyst"), ("ObjetElemType", "oeTree"), ("Params", params)),
        "      End of PVObject pvShdElemObject",
    ]
