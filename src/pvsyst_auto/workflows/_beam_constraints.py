"""Assess a source-defined, within-strip direct-beam right, not an energy loss."""
from __future__ import annotations

import re

from ._beam_geometry import Face, uniform_strip
from ._beam_register import authority, directions, documents, field_scope, stations
from ._constraint_text import COUNT, DECIMAL, NUMBER, Reading, count, number


_LENGTH = rf"({DECIMAL}\s*(?:mm|cm|m)\b)"
_IS = r"(?:is |of |measures |:\s*|=\s*)?"
_END = r"(?=\s*(?:[.;]|$))"
_AXIS = r"east[-\s]west"


def _metres(value):
    found = re.fullmatch(rf"{NUMBER}\s*(mm|cm|m)", value, re.I)
    return number(found[1]) / {"m": 1, "cm": 100, "mm": 1000}[found[2].lower()]


def _terms(reading):
    reading.require("full-front beam right for every row", (
        r"\b(?:full|entire) front (?:surface|face) of (?:each|every) (?:production )?row\b"))
    reading.require("within-strip scope for each field", (
        r"\b(?:between|among) rows (?:in|within) the same strip (?:in|of) (?:each|every) field\b"))
    reading.require("opaque outer-frame rectangle including joints", (
        r"\bopaque rectangle (?:through|bounded by|to) (?:the )?outer (?:front )?frame edges,? "
        r"including (?:the |all )?joints\b" + _END))
    reading.require("prohibition on positive screened area", (
        r"\b(?:any|a) positive area (?:screened|shaded|occluded) (?:by another row )?"
        r"(?:at (?:a|any) (?:witness |scheduled )?direction )?"
        r"(?:is (?:outside (?:the )?(?:agreed )?delivery|prohibited|not (?:allowed|permitted)|a (?:breach|failure))"
        r"|fails)\b" + _END))
    reading.require("permission for edge contact alone", (
        r"\bedge contact (?:alone )?is (?:permitted|allowed|acceptable)\b" + _END))
    reading.require("separate beam rights by strip", r"\brights are not pooled across strips\b")
    reading.require("signed sight from the front toward the source", (
        r"\bsigned (?:components|ratios)\b[^.]{0,65}\bfrom the front (?:surface|face) "
        r"towards? the source in (?:local )?true axes\b"))
    reading.require("direction ratios", r"\b(?:direction|sight) ratios\b")
    reading.require("complete set of witness directions", (
        r"\b(?:sights?|directions?) (?:constitute|form|cover|make up) the (?:whole|entire|complete) "
        r"(?:winter |beam )?schedule\b"))
    if reading.matches(r"\bedge contact (?:alone )?is (?:not |prohibited|forbidden)|\bexcluding (?:the )?joints\b"
                       r"|\brights (?:are|may be) pooled|\bfrom the source towards? the front\b"
                       r"|\b(?:away from the source|not signed (?:components|ratios)|"
                       r"not (?:dimensionless )?(?:direction|sight) ratios)\b"
                       r"|\b(?:other|additional|further) (?:sights|directions) (?:are|remain) (?:pending|required)\b"
                       r"|\bpositive area (?:screened|shaded|occluded)\b[^.]{0,80}\bis (?:allowed|permitted|not outside)\b"):
        reading.issues.append("Conflicting beam coverage, sight convention or edge-contact rule")
    return reading.unique("witness direction count", rf"\b{COUNT} (?:witness directions?|sights?)\b", count)


def _assembly(reading, calc, facing):
    length = reading.unique("outer module length", rf"\bouter length {_IS}{_LENGTH}", _metres)
    width = reading.unique("outer module width", rf"\bouter width {_IS}{_LENGTH}", _metres)
    columns = reading.unique("columns per row", rf"\b(?:a |each )?row (?:has|contains) {COUNT} columns?\b", count)
    stack = reading.unique("portrait modules per column", (
        rf"\bcolumn (?:consists of|has|contains) {COUNT} modules? in portrait\b"), count)
    across = reading.unique("joint between columns", (
        rf"\bbetween columns,? (?:the )?(?:joint|gap) {_IS}{_LENGTH}"
        rf"(?: (?:in the |along the )?{_AXIS}(?: direction)?)?" + _END), _metres, required=columns != 1)
    along = reading.unique("in-plane joint between modules", (
        rf"\b(?:joint|gap) between (?:the )?(?:\w+ )?(?:frames|modules) (?:in a column )?{_IS}{_LENGTH}"
        r" (?:along (?:that|the) plane|in the plane|along the slope)\b"), _metres, required=stack != 1)
    edges = reading.unique("long sides running up the inclined face", (
        r"\blong sides run up (?:the )?(?:face|slope) from (?:the )?low (north|south) edge "
        r"to (?:the )?high (north|south) edge\b"), str.lower)
    if edges and (edges[0] != facing or edges[0] == edges[1]):
        reading.issues.append("Module edge orientation disagrees with front facing")
    reading.require("common inclined plane", r"\b(?:same|one|single) inclined plane\b")
    reading.require("coplanar columns", r"\b(?:no cant between columns|all columns are coplanar)\b")
    reading.require("unobstructed front plane", (
        r"\b(?:no lip above|nothing projecting (?:past|above)) the front plane\b"))
    if reading.matches(r"\b(?:(?:columns|frames) are not coplanar|(?:a|the) cant between columns|"
                       r"(?:a|the) lip (?:projects |extends )?above the front plane)\b"):
        reading.issues.append("Conflicting evidence about the common front plane")
    if None in (columns, stack, length, width) or (columns != 1 and across is None) or (stack != 1 and along is None):
        return None
    if min(columns, stack, length, width) <= 0 or min(across or 0, along or 0) < 0 or length < width:
        reading.issues.append("Invalid module counts, frame dimensions or joints")
        return None
    row_length = columns * width + (columns - 1) * (across or 0)
    slope = stack * length + (stack - 1) * (along or 0)
    calc.update(columns_per_row=columns, modules_per_column=stack, module_length_m=float(length),
                module_width_m=float(width), column_joint_m=float(across or 0), module_joint_m=float(along or 0),
                row_length_m=float(row_length), slope_m=float(slope), face_area_m2=float(row_length * slope))
    return row_length, slope


def _layout(reading, card, register, calc):
    fields = reading.unique("number of fields", rf"\b{COUNT} (?:fixed )?(?:ground )?fields\b", count)
    strips = reading.unique("identical strips per field", (
        rf"\b{COUNT} identical strips? (?:side by side )?in (?:each|every) field\b"), count)
    rows = reading.unique("rows per strip", (
        rf"\bstrip (?:has|contains) {COUNT} (?:straight )?rows\b"), count)
    order = reading.unique("row numbering direction", r"\bnumbered from (north|south) to (north|south)\b", str.lower)
    pitch = reading.unique("row pitch", rf"\bpitch {_IS}{_LENGTH}", _metres)
    heading = reading.unique("pitch direction", (
        rf"\bpitch {_IS}{DECIMAL}\s*(?:mm|cm|m) horizontally (?:due )?(north|south) "
        r"between successive low edges\b"), str.lower)
    if order and (order[0] == order[1] or order[1] != heading):
        reading.issues.append("Pitch direction disagrees with row numbering")
    if any(value is not None and value <= 0 for value in (fields, strips, rows, pitch)):
        reading.issues.append("Expected positive field, strip and row counts and pitch")
        pitch = None
    reading.require("true east-west axes", rf"\brows (?:running|run) true {_AXIS}\b")
    reading.require("level row axes", rf"\brow axes are level(?: in the {_AXIS} direction)?"
                    r"(?:,? (?:with no|without) stagger)?" + _END)
    reading.require("aligned row ends", r"\b(?:with no|without) stagger\b" + _END)
    covered = reading.unique("common setting record for every strip", (
        rf"\bstations of the low front edge in (?:each|every) field,? common to all {COUNT} strips?\b"), count)
    if covered != strips:
        reading.issues.append("Station strip coverage disagrees with the production arrangement")
    reading.require("upward elevation convention", r"\belevation increases upwards?\b")
    reading.require("one straight low-edge grade", (
        r"\blow edges follow (?:one|a|a single) straight grade(?: between (?:the )?(?:recorded )?stations)?"
        r"(?:,? without bench steps)?" + _END))
    facing = reading.unique("front facing", r"\bfront (?:surfaces|faces) face true (north|south)\b", str.lower)
    tilt = reading.unique("tilt from horizontal", (
        rf"\bface true (?:north|south) at {NUMBER}\s*(?:deg(?:rees)?|°) (?:to|from) (?:the )?horizontal\b"))
    if reading.matches(r"\b(?:(?:rows|row ends) are staggered|with stagger|elevation increases downwards?|"
                       r"with (?:\w+ )?bench steps|(?:a|the) variable grade|row axes are not level)\b"):
        reading.issues.append("Conflicting row alignment or station convention")
    assembly = _assembly(card, calc, facing)
    face = None
    if assembly and facing and tilt is not None:
        try:
            face = Face.from_tilt(*assembly, tilt, facing)
            calc.update(facing=facing, tilt_deg=float(tilt), run_m=float(face.run_m), rise_m=float(face.rise_m))
        except ValueError as exc:
            reading.issues.append(str(exc))
    south_pitch = -pitch if heading == "north" and pitch else pitch
    surveys = stations(register, rows, south_pitch, strips, calc["authority"])
    if reading.matches(r"\bsouthing starts (?:again )?at zero\b") and any(
        survey.first.south_m for survey in surveys.values()
    ):
        reading.issues.append("Southing does not start at zero as specified")
    field_scope(reading, card, surveys)
    if fields is not None and len(surveys) != fields:
        reading.issues.append("Station coverage does not match the number of fields")
    if rows and strips and pitch:
        calc.update(field_count=fields, rows_per_strip=rows, strips_per_field=strips, pitch_m=float(pitch),
                    south_step_m=float(south_pitch))
    return face, surveys


def _assess(calc, face, surveys, sights):
    fields = {}
    failures = []
    totals = {label: {"screened_rows": 0, "screened_area_m2": 0.0} for label in sights}
    for name, survey in surveys.items():
        first, last = survey.first, survey.last
        results = {}
        ranges = []
        for label, sight in sights.items():
            try:
                result = uniform_strip(face, first, last, sight)
            except ValueError as exc:
                raise ValueError(f"{name} at {label}: {exc}") from exc
            result["screened_rows_in_field"] = result["screened_rows_per_strip"] * calc["strips_per_field"]
            result["screened_area_in_field_m2"] = result["screened_area_per_strip_m2"] * calc["strips_per_field"]
            totals[label]["screened_rows"] += result["screened_rows_in_field"]
            totals[label]["screened_area_m2"] += result["screened_area_in_field_m2"]
            if result["status"] == "blocked":
                ranges.append(result["screened_row_range"])
                failures.append(f"{name} at {label} ({result['screened_area_m2']:.6g} sq m per affected row, "
                                f"{result['screened_area_in_field_m2']:.6g} sq m in the field)")
            results[label] = result
        affected = []
        if ranges:
            affected = [min(pair[0] for pair in ranges), max(pair[1] for pair in ranges)]
        count_per_strip = affected[1] - affected[0] + 1 if affected else 0
        fields[name] = {
            "strips": survey.strips, "grade_per_m_south": float(survey.grade),
            "elevation_step_m": float((last.elevation_m - first.elevation_m) / (last.row - first.row)),
            "stations": [{"row": end.row, "south_m": float(end.south_m), "elevation_m": float(end.elevation_m)}
                         for end in (first, last)],
            "directions": results, "screened_row_range": affected,
            "distinct_screened_rows_per_strip": count_per_strip,
            "distinct_screened_rows": count_per_strip * calc["strips_per_field"],
            "status": "blocked" if affected else "compliant",
        }
    calc["fields"] = fields
    calc["direction_totals"] = totals
    calc["production_rows"] = len(fields) * calc["strips_per_field"] * calc["rows_per_strip"]
    calc["distinct_screened_rows"] = sum(field["distinct_screened_rows"] for field in fields.values())
    return failures


def beam_check(texts):
    reading = Reading(texts)
    parts = documents(reading)
    if parts is None:
        return None
    schedule, card, rider = parts
    release = authority(reading, schedule, card, rider)
    calc = {"scope": "Between production rows in the same strip, separately for each field and sight",
            "authority": release}
    sights = directions(rider, _terms(rider))
    calc["directions"] = {label: [float(value) for value in vector] for label, vector in sights.items()}
    face, surveys = _layout(schedule, card, reading, calc)
    evidence = {}
    for part in (reading, *parts):
        if part is not reading:
            reading.issues.extend(part.issues)
        for item in part.evidence:
            evidence[item["source_id"], item["sha256"], item["line"], item["quote"]] = item
    if len({item["group"] for item in evidence.values() if item.get("group")}) > 1:
        reading.issues.append("Constraint evidence spans distinct design groups")
    if not reading.issues:
        try:
            failures = _assess(calc, face, surveys, sights)
        except ValueError as exc:
            reading.issues.append(str(exc))
    if reading.issues:
        status = "unverified"
        calc["unverified"] = list(dict.fromkeys(reading.issues))
        message = "Cannot verify direct-beam access. " + "; ".join(calc["unverified"][:3]) + "."
        if len(calc["unverified"]) > 3:
            message += " See the full list of unresolved inputs in the calculations."
        action = ("Hold acceptance. Request matching binding documents, the executed rider and signed low-edge "
                  "stations; reconcile the cited discrepancies and recheck every field and sight.")
    elif failures:
        status = "blocked"
        summary = "; ".join(failures[:4])
        if len(failures) > 4:
            summary += f"; {len(failures) - 4} more field/sight failures"
        message = (f"Binding rider {release['rider']} fails: {summary}. "
                   f"{calc['distinct_screened_rows']} distinct production rows are screened across the sights.")
        action = ("Stop plant acceptance. Request either an owner reissue of the arrangement with its setting "
                  f"record or replacement of rider {release['rider']} by both signatories. Crews cannot substitute "
                  "fields. Recheck each strip at every sight before accepting the single delivery.")
    else:
        status = "compliant"
        message = "No positive front area is screened within any strip at the specified witness directions."
        action = "Retain the surveyed geometry and recheck the beam right if the arrangement changes."
    return {"field": "row_beam_clearance", "status": status, "message": message, "action": action,
            "calculations": calc, "evidence": list(evidence.values())}
