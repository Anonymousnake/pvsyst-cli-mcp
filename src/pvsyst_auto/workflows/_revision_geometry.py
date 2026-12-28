"""Isolated tilt changes to fixed native orientations and their bound collectors."""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from decimal import Decimal
import math
from itertools import pairwise
from pathlib import Path

from pvsyst_auto.pvobject import objects, replace_value
from pvsyst_auto.results import fingerprint
from pvsyst_auto.scene.reader import shading_state

from ._design_grid_limit import stage_limit, terminal_request
from ._installed_scene import _check_installed_orientations, _positive_int
from ._roof_section import _AVERAGING, _native_number, _number, _study_authorized, check_roof_section


SCOPE = "fixed_tilt_geometry"
_STUDY = "Isolated tilt sensitivity only; not for construction, selection or quotation."
_COLLECTORS = {"pvShdArrayTable", "pvShdArrayShed"}
CONTROLLED = {"tilt_planes", "sfi_name", "sfi_sha256"}


def geometry_requested(changes, declarations, blocks):
    if (CONTROLLED | {"tilt_mode", "roof_sections"}).intersection(declarations):
        return True
    return "tilt" in changes and any(
        block.object_type in _COLLECTORS or block.object_type == "pvOrient" and block.one("FieldType")[1] == "Sheds"
        for block in blocks
    )


def _selected_planes(grouped, declarations):
    wired = set()
    for array in grouped["pvSubArray"]:
        wired.add(_positive_int(array, "NoOrientation"))
        if "NoOrientation2" in array.fields:
            if _positive_int(array, "NStrOrient1") >= _positive_int(array, "NStringCh"):
                raise ValueError("A split subarray must have active strings on both planes.")
            wired.add(_positive_int(array, "NoOrientation2"))
    native = {_positive_int(block, "NoOrient") for block in grouped["pvOrient"]}
    if not wired or not wired <= native:
        raise ValueError("Reconcile the wired NoOrientation IDs with the saved fixed planes before revising tilt.")
    selected = declarations.get("tilt_planes", sorted(wired))
    if (not isinstance(selected, list) or not selected or any(type(ident) is not int for ident in selected)
            or len(selected) != len(set(selected)) or not set(selected) <= wired):
        raise ValueError(f"Use declarations.tilt_planes with unique active NoOrient IDs from {sorted(wired)}.")
    return set(selected)


def _value(block, field):
    value = _native_number(block.one(field)[1])
    if not math.isfinite(value):
        raise ValueError(f"Invalid native {field} in {block.path}")
    return value


def _shed(plane, pitch, width, count):
    if pitch <= 0 or width <= 0:
        raise ValueError("Native shed pitch and collector width must be positive.")
    projection = width * math.cos(math.radians(plane["tilt_deg"]))
    source_projection = width * math.cos(math.radians(plane["source_tilt_deg"]))
    if pitch <= max(source_projection, projection):
        raise ValueError(f"Orientation {plane['orientation_id']}: shed pitch must exceed both source and proposed projections.")
    plane.update(status="verified", pitch_m=pitch, collector_width_m=width, shed_count=count,
                 projection_m=projection, clearance_m=pitch - projection)


def _ground_rows(plane, tables):
    angle = math.radians(plane["azimuth_deg"])
    sine, cosine = math.sin(angle), math.cos(angle)
    spans = []
    for table in tables:
        east, north, height = table["origin_m"]
        if height < 0:
            raise ValueError("Ground shed origin is below the level base.")
        station = east * sine + north * cosine
        center = east * cosine - north * sine
        half = float(table["values"]["LongShed"]) / 2
        spans.append((station, center - half, center + half))
    stations, rows = [], []
    for station, left, right in sorted(spans):
        if not stations or station - stations[-1] > 0.000002:
            stations.append(station)
            rows.append([])
        rows[-1].append((left, right))
    if any(previous[1] - current[0] > 0.000002 for row in rows for previous, current in pairwise(sorted(row))):
        raise ValueError("Overlapping ground collectors within a native row.")
    if len(stations) < 2:
        raise ValueError("No measurable ground row pitch in native table origins.")
    pitch = min(second - first for first, second in pairwise(stations))
    _shed(plane, pitch, plane["collector_width_m"], len(stations))
    plane["pitch_basis"] = "minimum native row spacing perpendicular to the collector axis"


def _scene(blocks, grouped, state, planes, candidate, selected):
    if state.get("issue") or "pvShdTable" in grouped:
        raise ValueError(state.get("issue") or "Cannot revise tilt with a dependent native shading table.")
    if state["mode"] != "active":
        if _COLLECTORS.intersection(grouped) or "pvModuleLayout" in grouped:
            raise ValueError("Collector or module layout has no active shading scene.")
        return False
    types = set(state["object_types"])
    repeated = "pvShdArrayShed" in types
    kind = "pvShdArrayShed" if repeated else "pvShdArrayTable"
    collectors = grouped.get(kind, ())
    if (types - {kind, "pvShdGenObject", "pvShdElemObject"} or _COLLECTORS.intersection(grouped) != {kind}
            or len(collectors) != state["object_types"].count(kind)
            or any(not row.path.startswith("PVObject_Ombrage/") for row in collectors)):
        raise ValueError("Unsupported or mixed native scene for a fixed tilt change.")
    layout = state["module_layout"]
    if layout["configured"] and layout["status"] != "stored_consistent":
        raise ValueError("Native module layout is not consistently bound to the stored tables.")
    bindings = state["pv_bindings"]
    if not repeated and bindings["status"] != "stored_consistent":
        raise ValueError("Inconsistent fixed table bindings: " + "; ".join(bindings["issues"]))
    origins = {_positive_int(block, "TypeOrigine") for block in collectors}
    if origins not in ({1}, {2}) or repeated and origins != {2}:
        raise ValueError("Unsupported or mixed native collector origins.")
    if origins == {2} and any(block.one("Flags")[1] != "$02200074" for block in collectors):
        raise ValueError("Unrecognized ground collector flags; cannot establish fixed row geometry.")
    slots = Counter()
    for block in collectors:
        ident = _positive_int(block, "NoOrient")
        if ident not in planes:
            raise ValueError(f"Collector references unknown NoOrient {ident}; reconcile the native scene first.")
        plane = planes[ident]
        width = _value(block, "LargShed")
        if width <= 0 or _value(block, "LongShed") <= 0:
            raise ValueError("Native collector dimensions must be positive.")
        count = _positive_int(block, "NElemChamps")
        if repeated:
            if (_value(block, "DInclin") != plane["source_tilt_deg"] or _value(block, "DAzimut") != plane["azimuth_deg"]
                    or _value(block, "BaseSlope") != 0):
                raise ValueError(f"Shed angles disagree with orientation {ident}.")
            if ident in slots or _value(block, "PitchEW") != 0:
                raise ValueError("Require one regular north-south pitch per fixed shed orientation.")
            origin = [float(part) for part in block.one("DOrigine")[1].split(",")]
            if len(origin) != 3 or not all(map(math.isfinite, origin)) or origin[2] < 0:
                raise ValueError("Require a finite above-ground shed origin.")
            _shed(plane, _value(block, "PitchNS"), width, count)
            slots[ident] = count * _positive_int(block, "NModInHeight") * _positive_int(block, "NModInWidth")
        elif count != 1 or width != plane.setdefault("collector_width_m", width):
            raise ValueError(f"Orientation {ident} requires a common slope length for all fixed tables.")
        if ident in selected:
            index = block.one("DInclin")[0]
            candidate[index] = replace_value(candidate[index], f"{plane['tilt_deg']:.6f}")
    if repeated:
        _check_installed_orientations(blocks, slots, {})
        if set(slots) != set(planes):
            raise ValueError("Every orientation requires a native shed field.")
    elif origins == {2}:
        if layout["configured"] or "pvShdObjectGroup" in grouped:
            raise ValueError("Grouped house tables cannot be interpreted as regular ground rows.")
        tables = defaultdict(list)
        for row in bindings["tables"]:
            tables[row["orientation_id"]].append(row)
        for ident, plane in planes.items():
            _ground_rows(plane, tables[ident])
    return origins == {2}


def _roof(planes, sections, section, authorization):
    if section is not None:
        if len(planes) != 1 or sections is not None:
            raise ValueError("One roof_section cannot cover multiple slopes; supply declarations.roof_sections by NoOrient.")
        sections = {str(next(iter(planes))): section}
    if sections is not None and (not isinstance(sections, dict) or sections.keys() != {str(ident) for ident in planes}):
        raise ValueError("declarations.roof_sections must cover exactly the native orientation IDs.")
    if sections is None and authorization is None:
        raise ValueError("Require a documented section per roof plane or explicit sensitivity_authorization for study only.")
    for ident, plane in planes.items():
        if sections is None:
            plane.update(status="unverified", construction_withheld=True,
                         issues=["No documented roof section; height, pitch and minimum clearance are unverified."])
            continue
        check = check_roof_section(sections[str(ident)], tilt_deg=plane["tilt_deg"],
                                   source_tilt_deg=plane["source_tilt_deg"], sensitivity_authorization=authorization)
        if check["status"] not in ("compliant", "sensitivity_only"):
            raise ValueError(f"Roof orientation {ident}: " + "; ".join(check["issues"]))
        if "collector_width_m" in plane and check["slope_length_m"] != plane["collector_width_m"]:
            raise ValueError(f"Roof orientation {ident}: section slope length differs from the native collector.")
        if check["clearance_m"] < 0:
            raise ValueError(f"Roof orientation {ident}: pitch causes overlapping collectors.")
        plane.update(check)


def prepare_geometry(store, record, lines, blocks, state, changes, handoff, section, authorization):
    if changes.keys() - {"scene_conflict_policy"} != {"tilt"} or changes.get("scene_conflict_policy", "block") != "block":
        raise ValueError("A fixed-scene revision requires only changes.tilt; azimuth and other inputs stay unchanged.")
    declarations = handoff["declarations"]
    controlled = bool(CONTROLLED.intersection(declarations))
    if controlled and (record.get("inverter_limit") or declarations.keys() & {
            "template", "wiring", "orientations", "tilt", "tilt_deg", "plane_tilts", "roof_section"}):
        raise ValueError("Tilt-only revision inherits the saved wiring and controls. Remove template, wiring, "
                         "inverter_limit and competing angles; use changes.tilt and declarations.tilt_planes only.")
    mode = declarations.get("tilt_mode", "absolute")
    value = changes["tilt"]
    if mode not in ("absolute", "per_slope_increment") or not _number(value) or not -90 <= value <= 90:
        raise ValueError("Require a finite tilt and declarations.tilt_mode absolute or per_slope_increment.")
    if authorization is not None and not _study_authorized(authorization):
        raise ValueError("sensitivity_authorization requires an explicit study authorization reference.")
    candidate = list(lines)
    planes = {}
    grouped = defaultdict(list)
    for block in blocks:
        grouped[block.object_type].append(block)
    kinds = {block.one("FieldType")[1] for block in grouped["pvOrient"]}
    if kinds not in ({"Sheds"}, {"FixedPlane"}) or "pvDomeOrient" in grouped or "Sheds" in kinds and state["mode"] == "active":
        raise ValueError("Require ordinary fixed orientations or unlimited sheds, not mixed geometry.")
    selected = _selected_planes(grouped, declarations)
    for block in grouped["pvOrient"]:
        ident = _positive_int(block, "NoOrient")
        if (ident in planes or block.one("Flags")[1] != "$00"
                or any(flag in block.fields and block.one(flag)[1] != "False" for flag in _AVERAGING)
                or "BaseSlope" in block.fields and _value(block, "BaseSlope") != 0):
            raise ValueError("Require distinct, fixed, non-averaged orientations on level bases.")
        source, azimuth = _value(block, "FieldTilt"), _value(block, "FieldAzim")
        target = Decimal(str(value if ident in selected else source))
        if ident in selected and mode == "per_slope_increment":
            target += Decimal(str(source))
        if not (0 <= source <= 90 and -180 <= azimuth <= 180 and 0 <= target <= 90 and target == round(target, 3)):
            raise ValueError(f"Orientation {ident}: require valid native angles and a tilt in [0, 90] at 0.001 degree precision.")
        plane = planes[ident] = dict(orientation_id=ident, source_tilt_deg=source, tilt_deg=float(target), azimuth_deg=azimuth)
        if "Sheds" in kinds:
            _shed(plane, _value(block, "Pitch"), _value(block, "CollectorWidth"), _positive_int(block, "NSheds"))
        if ident in selected and target != Decimal(str(source)):
            index = block.one("FieldTilt")[0]
            candidate[index] = replace_value(candidate[index], f"{target:.3f}")
    changed = {ident: plane for ident, plane in planes.items() if ident in selected
               and plane["tilt_deg"] != plane["source_tilt_deg"]}
    if controlled and not changed:
        raise ValueError("Choose a different tilt for at least one selected active plane.")
    ground = _scene(blocks, grouped, state, planes, candidate, changed) or "Sheds" in kinds
    sections = declarations.get("roof_sections")
    if ground:
        if section is not None or sections is not None:
            raise ValueError("Roof sections are not applicable to native fixed ground sheds.")
        name, status = "ground_geometry_check", "verified"
    else:
        _roof({ident: plane for ident, plane in planes.items() if ident in selected}, sections, section, authorization)
        name, status = "roof_section_check", "compliant"
    rows = list(planes.values())
    _match_handoff(handoff, rows, "source_tilt_deg")
    check = dict(tilt_mode=mode, planes=rows, status="sensitivity_only" if authorization else status,
                 engineering_approval="not_assessed",
                 construction_withheld=bool(authorization), readback_verified=False,
                 issues=[f"Orientation {row['orientation_id']}: {issue}" for row in rows for issue in row.get("issues", ())])
    text = "".join(candidate)
    if terminal := terminal_request(record.get("inverter_limit")):
        text = stage_limit(store, text, terminal)
        record["inverter_terminal"] = terminal
    record.update(scope=SCOPE, **{name: check})
    if controlled:
        check.update(selected_planes=sorted(selected), changed_planes=sorted(changed))
    record["changes"] = [{"field": f"orientations.{row['orientation_id']}.FieldTilt",
                          "before": row["source_tilt_deg"], "after": row["tilt_deg"]} for row in changed.values()]
    if section is not None:
        record["roof_section"] = deepcopy(section)
    if authorization:
        check["sensitivity_authorization"] = authorization
        record.update(sensitivity_authorization=authorization, recommendation_withheld=True,
                      construction_withheld=True, quotation_withheld=True)
        record["warnings"].append(_STUDY)
    return text


def _match_handoff(handoff, rows, field):
    orientations = handoff["saved"]["orientations"]
    actual = {row["id"]: (float(row["values"]["FieldTilt"]), float(row["values"]["FieldAzim"])) for row in orientations}
    if len(orientations) != len(rows) or actual != {row["orientation_id"]: (row[field], row["azimuth_deg"]) for row in rows}:
        raise ValueError("Native tilt or azimuth differs from its handoff.")


def write_geometry(store, cloned, text):
    path = store._path(cloned["project"], cloned["variant"])
    raw = store._read(path)
    store._check_hash(raw, cloned["sha256"])
    prefix = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    store._replace_checked(path, raw, prefix + text.encode("utf-8"))
    return {**cloned, "sha256": fingerprint(path)}


def verify_geometry(store, record, *, loading=False):
    if not loading:
        name = "ground_geometry_check" if "ground_geometry_check" in record else "roof_section_check"
        record[name].update(status="unverified", readback_verified=False, construction_withheld=True)
        record["input_handoff"].pop(name, None)
    project, variant = record["working_project"], record["working_variant"]
    original, source = record["source_project"], record["source_variant"]
    if project.casefold() == original.casefold() or variant == source:
        raise ValueError("A tilt revision requires an isolated project and variant.")
    source_hash = record["source_files"][f"{Path(original).stem}.{source}"]
    if (source_hash != record["working_files"][f"{Path(project).stem}.{source}"]
            or source_hash != record["source_handoff"]["input_snapshot"]["variant_sha256"]):
        raise ValueError("Tilt revision source or requested change differs from its binding.")
    raw = store._read(store._path(project, source))
    store._check_hash(raw, source_hash)
    text, lines = store._text(raw)
    expected = {"warnings": [], "inverter_limit": record.get("inverter_limit")}
    candidate = prepare_geometry(store, expected, lines, objects(text), shading_state(lines),
                                 record["requested_changes"], record["source_handoff"], record.get("roof_section"),
                                 record.get("sensitivity_authorization"))
    saved = store._read(store._path(project, variant))
    target_hash = record["working_files"][f"{Path(project).stem}.{variant}"]
    if target_hash != record["revision"]["sha256"] or target_hash != record["input_handoff"]["input_snapshot"]["variant_sha256"]:
        raise ValueError("Tilt revision differs from its saved handoff or revision hash.")
    store._check_hash(saved, target_hash)
    if store._text(saved)[0] != candidate:
        raise ValueError("Saved orientation or shading geometry differs from the requested native tilt revision.")
    name = "ground_geometry_check" if "ground_geometry_check" in expected else "roof_section_check"
    check = expected[name]
    handoff = record["input_handoff"]
    _match_handoff(handoff, check["planes"], "tilt_deg")
    if handoff["declarations"] != record["source_handoff"]["declarations"]:
        raise ValueError("Tilt declarations differ between source and revised handoffs.")
    for plane in check["planes"]:
        plane["native_tilt_deg"] = plane["tilt_deg"]
    check["readback_verified"] = True
    warnings = expected.pop("warnings")
    if loading:
        terminal = expected.pop("inverter_terminal", None)
        if (bool(terminal) != ("inverter_terminal" in record)
                or any(record.get(key) != value for key, value in expected.items()) or handoff.get(name) != check
                or record.get("source_preserved") is not True or warnings and
                (record["status"] != "needs_review" or _STUDY not in record["warnings"])):
            raise ValueError("Tilt evidence or study decision differs from native readback.")
    else:
        record[name] = check
        handoff[name] = deepcopy(check)
