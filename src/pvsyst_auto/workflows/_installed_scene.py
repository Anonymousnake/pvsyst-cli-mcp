"""Count checks and serialization evidence for finite fixed-tilt utility scenes."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256


def check_scene_count(source, scene_modules, electrical_modules, *, as_built):
    if scene_modules != electrical_modules:
        detail = "; the modeled scene does not represent the as_built wiring" if as_built else ""
        raise ValueError(
            f"{source} scene module count ({scene_modules}) disagrees with electrical module count "
            f"({electrical_modules}){detail}"
        )


def scene_limitation(summary):
    if not summary.get("include_3d_scene"):
        return "Unlimited rows do not establish installed row positions or local shading effects."
    cad = summary.get("cad_import") or {}
    if cad.get("format") == "pvc_1.4.1":
        basis = "Imported PVC table grids"
        if cad.get("slot_basis") != "table_grid_counts":
            basis = "PVC area limits and inferred counts (physical grid capacity uncertain)"
    elif summary.get("ground_3d_layout"):
        basis = "Automatic boundary fill and modeled module counts"
    else:
        basis = "Generated row dimensions and modeled module counts"
    return f"{basis} do not verify surveyed row positions or actual shading effects."


def _positive_int(block, field):
    value = int(block.one(field)[1])
    if value < 1:
        raise ValueError(f"Invalid {field} in {block.object_type}")
    return value


def _check_installed_orientations(blocks, slots, layout):
    wired = Counter()
    for block in blocks:
        if block.object_type == "pvSubArray":
            wired[_positive_int(block, "NoOrientation")] += (
                _positive_int(block, "NModSerie") * _positive_int(block, "NStringCh")
            )
    for orientation in sorted(slots.keys() | wired.keys()):
        check_scene_count(f"Orientation {orientation}", slots[orientation], wired[orientation], as_built=True)
    for orientation, group in enumerate(layout.get("sub_orientations") or (), start=1):
        if all(group.get(key) is not None for key in ("shed_count", "module_rows", "module_columns")):
            declared = group["shed_count"] * group["module_rows"] * group["module_columns"]
            check_scene_count(f"Declared orientation {orientation}", declared, wired[orientation], as_built=True)


def fixed_scene_inventory(text, blocks, summary, spec, plan):
    """Measure the native scene, expanding a repeated shed object into its tables."""
    shading = [block for block in blocks if block.object_type == "pvShading"]
    if len(shading) != 1:
        raise ValueError("Expected one native 3D shading scene for fixed-tilt tables")
    slots = Counter()
    table_count = obstacle_count = 0
    for block in blocks:
        if block.object_type in ("pvShdGenObject", "pvShdElemObject"):
            obstacle_count += 1
        elif block.object_type in ("pvShdArrayTable", "pvShdArrayShed"):
            repeats = _positive_int(block, "NElemChamps")
            table_count += repeats
            slots[_positive_int(block, "NoOrient")] += (
                repeats * _positive_int(block, "NModInHeight") * _positive_int(block, "NModInWidth")
            )
    layout = summary.get("ground_3d_layout") or summary.get("cad_import") or {}
    expected_tables = layout.get("table_count")
    if not layout and not summary.get("sub_orientations"):
        expected_tables = summary.get("shed_count")
    if not table_count or (expected_tables is not None and table_count != expected_tables):
        raise ValueError(f"Native table count ({table_count}) disagrees with fixed-tilt layout ({expected_tables})")
    if summary.get("obstacle_count") is not None and obstacle_count != summary["obstacle_count"]:
        raise ValueError(f"Native obstacle count ({obstacle_count}) disagrees with layout ({summary['obstacle_count']})")
    if spec.get("purpose") == "as_built":
        check_scene_count("Native 3D", sum(slots.values()), plan["module_count"], as_built=True)
        _check_installed_orientations(blocks, slots, spec.get("ground_layout") or {})
    lines = text.splitlines()
    content = "\n".join(
        line for block in blocks if block.object_type in ("pvOrient", "pvShading")
        for line in lines[block.line - 1:block.end_line]
    )
    return {"table_count": table_count, "obstacle_count": obstacle_count, "module_slots": sum(slots.values()),
            "scene_sha256": sha256(content.encode("utf-8")).hexdigest()}
