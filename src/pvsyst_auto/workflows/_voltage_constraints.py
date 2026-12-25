"""Review cold withstand and sustained hot operation at fitted converter terminals."""
from __future__ import annotations

import re

from ._constraint_text import COUNT, DECIMAL, Reading, count
from ._voltage_register import circuit_groups, controlling_documents
from ._voltage_window import adjusted_voltage, exact_text, quantity, voltage_window


_DUTY = r"(?:continuous|sustained)[-\s]duty MPPT (?:band|range)"
_TEMP_NUMBER = rf"(?:(?:minus|plus) )?{DECIMAL}"
_TEMP_UNIT = r"(?:deg(?:rees?)? C|°\s*C|℃)"
_CELL = rf"({_TEMP_NUMBER}\s*{_TEMP_UNIT}) cell (?:temperature|temp)\b"
_MODULE = {
    "reference_c": (r"reference cell temperature", "C"),
    "irradiance_w_m2": (r"reference irradiance", "W/m2"),
    "voc_v": (r"open[-\s]circuit voltage(?: \(Voc\))?|Voc(?! temperature)", "V"),
    "vmp_v": (r"maximum[-\s]power voltage(?: \(Vmp\))?|Vmp(?! temperature)", "V"),
    "voc_per_k": (r"Voc temperature coefficient", "per_K"),
    "vmp_per_k": (r"Vmp temperature coefficient", "per_K"),
    "module_limit_v": (r"(?:permitted|maximum) DC system voltage", "V"),
    "operating_bound_a": (r"design (?:bound on|maximum) operating current", "A"),
    "short_circuit_bound_a": (r"design (?:bound on|maximum) short[-\s]circuit current", "A"),
}
_HARDWARE = {
    "converter_limit_v": (r"absolute (?:max\.?|maximum) DC voltage(?:,? including open circuit)?", "V"),
    "cable_limit_v": (r"DC cable(?: assembly)? working voltage", "V"),
    "operating_limit_a": (r"maximum operating current per (?:tracker|MPPT)", "A"),
    "short_circuit_limit_a": (r"maximum (?:array )?short[-\s]circuit current per (?:tracker|MPPT)", "A"),
}


def _measure(reading, field, pattern, unit):
    try:
        return reading.unique(field, pattern, lambda raw: quantity(raw, unit))
    except ValueError:
        reading.issues.append(f"Invalid {field}; confirm the value and units ({unit})")
        return None


def _ratings(order, supply, book):
    values = {}
    for document, fields in ((supply, _MODULE), (book, _HARDWARE)):
        for key, (label, unit) in fields.items():
            pattern = rf"(?m)^[^\S\r\n]*(?:{label})(?=\s|[:=])[^\S\r\n]*[:=]?[^\S\r\n]*([^\r\n]+)"
            values[key] = _measure(document, key.replace("_", " "), pattern, unit)
    values["cold_c"] = _measure(order, "cold open-circuit cell temperature",
                                rf"\bcold open[-\s]circuit (?:state|condition) at {_CELL}", "C")
    values["hot_c"] = _measure(order, "hot production cell temperature",
                               rf"\bhot (?:production|operating) (?:state|condition) at {_CELL}", "C")
    values["imp_cell_c"] = _measure(supply, "hot Imp cell temperature", rf"\bImp at {_CELL}", "C")
    values["hot_imp_a"] = _measure(supply, "hot Imp",
                                   r"(?m)^\s*Imp at [^\r\n]+?cell temperature\s*[:=]?\s*([^\r\n]+)", "A")
    limits = supply.matches(rf"\bvalid from ({_TEMP_NUMBER})\s*({_TEMP_UNIT})? (?:through|to) "
                            rf"({_TEMP_NUMBER})\s*({_TEMP_UNIT}) cell temperature\b")
    try:
        ranges = {(quantity(match[1] + (match[2] or match[4]), "C"), quantity(match[3] + match[4], "C"))
                  for match in limits}
    except ValueError:
        ranges = set()
    if len(ranges) != 1:
        supply.issues.append("Confirm one coefficient validity range in cell degrees Celsius")
    else:
        values["valid_min_c"], values["valid_max_c"] = ranges.pop()
    if None in values.values():
        return values
    if any(value <= 0 for key, value in values.items() if key.endswith(("_v", "_a", "_w_m2"))):
        supply.issues.append("Nonpositive voltage, current or irradiance")
    if "valid_min_c" in values and not (
        values["valid_min_c"] <= values["cold_c"] < values["hot_c"] <= values["valid_max_c"]
    ):
        supply.issues.append("Confirm cell states within the released temperature range")
    if values["imp_cell_c"] != values["hot_c"] or values["hot_imp_a"] > values["operating_bound_a"]:
        supply.issues.append("Hot Imp must apply at the hot cell state and respect the design current bound")
    if values["vmp_v"] >= values["voc_v"]:
        supply.issues.append("Check module reference Vmp against Voc")
    return values


def _require_control(document, label, pattern):
    prefix = r"(?:\b(?:never|not|no longer|without|excluding) (?:the )?)?"
    suffix = r"(?:,? (?:except|excluding|unless|but|only if)\b)?"
    matches = document.matches(rf"{prefix}(?:{pattern}){suffix}")
    if not matches:
        document.issues.append(f"Missing {label}")
    for match in matches:
        clause = " ".join(match[0].lower().split())
        if label == "independent fill":
            clause = clause.replace("need not", "")
        if re.search(r"\b(?:not|never|no longer|without|except|excluding|unless|but|only if|unsigned)\b", clause):
            document.issues.append(f"Negated or conditional {label}; confirm the controlling terms")
            break


def _acceptance(reading, order, supply, book):
    grade = {
        "approval for all bays": r"\bapproved for (?:both|all) (?:production )?bays\b",
        "single released grade": r"\b(?:same electrical grade|single (?:electrical grade|lot))\b",
        "design ratings at reference irradiance": (
            r"\b(?:design (?:properties|ratings)|coefficients and currents) (?:apply )?at (?:the )?reference irradiance\b"),
        "linear relative voltage coefficients": r"\bcoefficients are linear [^.]{0,60}relative to [^.]{0,50}reference voltages\b",
        "module tails included in ratings": r"\b(?:values|ratings|voltages) include (?:the )?module tails\b",
        "released hot operating point": r"\bhot operating point [^.]{0,65}hot Imp\b",
        "correction policy": r"\bno (?:other|additional) corrections apply\b",
    }
    hardware = {
        "common DC ratings": r"\bDC (?:terminal )?ratings (?:common to|apply to) (?:both|all) builds\b",
        "per-tracker DC terminal basis": r"\bper (?:tracker|MPPT) at (?:the )?(?:cabinet|converter) terminals\b",
    }
    required = {
        "reference irradiance for both states": (
            r"\bboth (?:states )?use (?:the )?(?:(?:release sheet['’]s|same|released) )?reference irradiance\b"),
        "cold withstand rule": r"\bcold (?:state|condition) [^.]{0,65}all (?:applicable )?DC withstand limits\b",
        "specified hot current": r"\bhot duty [^.]{0,70}hot (?:maximum[-\s]power current|Imp)\b",
        "continuous-duty band at converter terminals": (
            rf"\b(?:converter|cabinet) terminals must (?:fall|be|remain) (?:in|within) [^.]{{0,50}}{_DUTY}"
            r"[^.]{0,40}(?:at|including) part[-\s]load\b"),
        "inclusive limits": r"\b(?:boundaries|limits|endpoints) are inclusive\b",
        "complete electrical basis": r"\bcomplete electrical basis\b",
        "one series string per row": r"\b(?:one|1) (?:conventional )?series string per row\b",
        "individual tracker and cable pair": r"\beach string [^.]{0,45}(?:own|individual) pair and dedicated tracker\b",
        "direct connection without parallels": r"\bdirect,? with no parallel (?:branches|strings)\b",
        "independent fill": r"\b(?:rows need not have the same fill|rows may (?:differ|vary) in (?:length|fill))\b",
        "complete round-trip resistance": (
            r"\bhot loop resistance [^.]{0,65}(?:complete (?:outgoing and return|round[-\s]trip) pair|round[-\s]trip resistance)"
            r"[^.]{0,40}(?:all )?joints [^.]{0,45}tails [^.]{0,40}(?:converter|cabinet) terminals\b"),
        "retained converters, builds and pairs": (
            r"\bconverters,? [^.]{0,40}builds and [^.]{0,40}pairs (?:stay|remain|retain|are kept) "
            r"[^.]{0,40}\bregistered positions\b"),
        "signed change authority": (
            r"\bchanges to [^.]{0,50}assets or [^.]{0,20}duty basis require (?:a |the )?(?:new )?signed "
            r"(?:works )?(?:issue|revision)\b"),
    }
    for document, rules in ((order, required), (supply, grade), (book, hardware)):
        for label, pattern in rules.items():
            _require_control(document, label, pattern)
    order.matches(r"\bcustody transfers together [^.]{0,60}acceptance\b")
    book.matches(r"\b(?:continuous[-\s]duty entry [^.]{0,100}sustained|general tracking [^.]{0,90}reduced[-\s]duty)\b")
    conflicts = {
        "acceptance limits": r"(?:limits|boundaries|endpoints) are (?:exclusive|not inclusive)|"
                             r"(?:cold state|hot duty) [^.]{0,20}not (?:subject to|at|operation)",
        "loop loss": r"one[-\s]way resistance|(?:double|twice) the (?:hot )?loop resistance|"
                     r"hot loop resistance [^.]{0,35}(?:one[-\s]way|per conductor|excludes|not (?:the|a) complete)",
        "wiring or row fill": r"rows must have the same fill|(?:strings|rows) (?:share|use a common) tracker",
        "joint custody": r"(?:separate|partial|independent) (?:handover|acceptance) (?:is )?(?:allowed|permitted)|"
                         r"bays (?:can|may) be (?:accepted|handed over) separately",
        "coefficient convention": r"coefficients are (?:not linear|absolute)|not relative to [^.]{0,45}reference voltages",
        "correction policy": r"(?:additional|extra) (?:voltage )?corrections (?:are required|must be applied)|"
                             r"(?:add|apply) (?:a )?[\d.]+\s*(?:%|percent) (?:allowance|correction|tolerance)",
        "continuous duty": r"(?:use|apply) the general tracking (?:range|band) for (?:hot|continuous) duty|"
                           r"(?:general tracking|pickup) [^.]{0,40}(?:replaces|overrides) (?:the )?continuous[-\s]duty",
    }
    for label, pattern in conflicts.items():
        if reading.matches(rf"\b(?:{pattern})\b"):
            reading.issues.append(f"Conflicting {label} instructions")


def _scope(reading, order, supply, book, identity):
    rows = order.unique("occupied rows per bay", rf"\beach bay (?:receives|has) {COUNT} occupied rows\b", count)
    trackers = book.unique("independent trackers per cabinet", rf"\b{COUNT} independent (?:trackers|MPPTs)\b", count)
    bays = order.unique("handover bay count", rf"\b{COUNT} bays (?:form|share) (?:a|one) handover\b", count,
                        required=False)
    if order.matches(r"\bboth bays (?:form|share) (?:a|one) handover\b"):
        if bays not in (None, 2):
            reading.issues.append("Conflicting bay counts")
        bays = 2
    if not bays or not rows or not trackers:
        reading.issues.append("Confirm positive handover bay, row and tracker counts")
    if bays != 2 and supply.matches(r"\bapproved for both (?:production )?bays\b"):
        reading.issues.append("Lot approval does not match the declared handover bay count")
    physical = order.unique("per-row integer fill range", (
        rf"\b(?:whole number|integer(?: length)?) from {COUNT} to {COUNT} (?:modules|laminates) per row\b"), count)
    if physical and not 1 <= physical[0] <= physical[1]:
        reading.issues.append("Invalid physical row limits")
    groups = circuit_groups(reading, book, identity, bays, rows, trackers)
    if any(group.count > 1 for group in groups):
        _require_control(order, "common pair specification within each circuit range",
                         r"\bcircuit range [^.]{0,100}pairs (?:share|have|of|with) (?:the )?same specification\b")
    for match in order.matches(r"\b(?:arrays above|handover bays:) ([^.]{1,180})\."):
        names = re.split(r",\s*(?:and\s+)?|\s+and\s+", match[1], flags=re.I)
        named = {" ".join(name.split()).casefold() for name in names}
        if named != {group.bay.casefold() for group in groups}:
            reading.issues.append("The signed register and order name different bays")
    return {"register": identity["register"], "documents": identity, "bays": bays,
            "rows_per_bay": rows, "trackers_per_cabinet": trackers,
            "physical_modules": list(physical) if physical else None}, groups


def _display(record, field):
    return record.get(field + "_exact", str(record[field]).removesuffix(".0"))


def _empty_window(group, window):
    first, last = window["physical_modules"]
    cold_max = window["cold_max_modules"]
    hot_min, hot_max = window["hot_min_modules"], window["hot_max_modules"]
    lower, upper = map(exact_text, group.band)
    message = (f"{group.bay} ({group.cabinet}, {group.circuits}): no whole string length fits the physical "
               f"range {first}-{last}, cold maximum {cold_max} at {_display(window, 'cold_limit_v')} V and hot terminal "
               f"minimum {hot_min}, maximum {hot_max} modules ({lower}-{upper} V on build {group.stamp} "
               f"after {_display(window, 'hot_drop_v')} V loop drop)")
    if first <= cold_max < hot_min <= min(last, hot_max) and cold_max > 0:
        below, above = window["boundaries"]
        message += (f". At {cold_max} modules the hot terminal voltage is {_display(below, 'hot_terminal_v')} V "
                    f"({_display(window, 'hot_shortfall_v')} V below continuous duty); at {hot_min} modules cold Voc "
                    f"is {_display(above, 'cold_voc_v')} V ({_display(window, 'cold_excess_v')} V over withstand)")
    return message


def _assess(calc, values, groups):
    cold = adjusted_voltage(values["voc_v"], values["voc_per_k"], values["cold_c"], values["reference_c"])
    hot = adjusted_voltage(values["vmp_v"], values["vmp_per_k"], values["hot_c"], values["reference_c"])
    withstand = {part: values[part + "_limit_v"] for part in ("module", "cable", "converter")}
    calc.update(cold_voc_v=float(cold), hot_vmp_v=float(hot), groups=[], zones={},
                circuit_count=sum(group.count for group in groups), inclusive=True)
    calc["temperature_basis"] = {
        "convention": "Linear relative change from each reference voltage; percent divided by 100 per kelvin.",
        "cold_delta_c": float(values["cold_c"] - values["reference_c"]),
        "hot_delta_c": float(values["hot_c"] - values["reference_c"]),
        "cold_voc_factor": float(cold / values["voc_v"]), "hot_vmp_factor": float(hot / values["vmp_v"]),
    }
    calc["loss_basis"] = ("Cold open circuit has zero current and zero cable drop. At the specified hot Imp, "
                          "subtract I × R once per complete pair from string Vmp. I²R is instantaneous loop "
                          "loss at that test point, not a production estimate.")
    failures = []
    for mode in ("operating", "short_circuit"):
        bound, limit = values[mode + "_bound_a"], values[mode + "_limit_a"]
        if bound > limit:
            failures.append(f"The {mode.replace('_', ' ')} design current of {exact_text(bound)} A exceeds "
                            f"the {exact_text(limit)} A per-tracker rating")
    current_ok = not failures
    for group in groups:
        window = voltage_window(physical=calc["physical_modules"], cold_voc=cold, hot_vmp=hot, withstand=withstand,
                                band=group.band, hot_current=values["hot_imp_a"], loop_ohm=group.loop_ohm)
        window["voltage_status"] = window["status"]
        if not current_ok:
            window["status"] = "blocked"
        calc["groups"].append({"entry": group.entry, "bay": group.bay, "cabinet": group.cabinet,
                               "circuits": group.circuits, "count": group.count, "build_stamp": group.stamp,
                               "ac_line_v": float(group.line_v), **window})
        if window["voltage_status"] == "blocked":
            failures.append(_empty_window(group, window))
    for bay in dict.fromkeys(group.bay for group in groups):
        entries = [entry for entry in calc["groups"] if entry["bay"] == bay]
        passed = all(entry["status"] == "compliant" for entry in entries)
        count_in_bay = sum(entry["count"] for entry in entries)
        loss = sum(group.count * group.loop_ohm * values["hot_imp_a"] ** 2 for group in groups if group.bay == bay)
        calc["zones"][bay] = {
            "status": "compliant" if passed else "blocked", "circuit_count": count_in_bay,
            "hot_loop_loss_w": float(loss), "entries": [entry["entry"] for entry in entries],
            "module_count_range": [sum(entry["count"] * entry["modules_per_string"][index] for entry in entries)
                                   for index in (0, 1)] if passed else [],
        }
    calc["handover"] = {"scope": list(calc["zones"]), "hold": bool(failures),
                        "blocked_bays": [bay for bay, zone in calc["zones"].items() if zone["status"] == "blocked"]}
    return failures


def _feasible_groups(calc):
    results = []
    for group in calc["groups"]:
        if group["status"] == "compliant":
            first, last = group["modules_per_string"]
            limits = f"only {first}" if first == last else f"{first}-{last}"
            results.append(f"{group['bay']} ({group['circuits']}): {limits} modules per string")
    return "; ".join(results)


def voltage_check(texts):
    signals = Reading(texts)
    markers = (rf"\b{_DUTY}\b", r"\bhot[_\s-]loop[_\s-](?:resistance|m?ohms?|milliohms?|m?Ω)\b",
               r"\bcold open[-\s]circuit (?:state|condition)\b")
    if sum(bool(signals.matches(pattern)) for pattern in markers) < 2:
        return None
    reading = Reading(texts)
    order, supply, book, identity = controlling_documents(reading)
    calc = {"documents": identity}
    failures = []
    if not reading.issues:
        _acceptance(reading, order, supply, book)
        values = _ratings(order, supply, book)
        calc, groups = _scope(reading, order, supply, book, identity)
        calc["ratings"] = {key: float(value) for key, value in values.items() if value is not None}
    evidence = sorted(reading.evidence or signals.evidence, key=lambda item: (item["source_id"], item["line"]))
    source_groups = {item["group"] for item in evidence if item.get("group")}
    if len(source_groups) > 1:
        reading.issues.append("Separate the controlling sources by design group before checking string voltages")
        calc = {"source_groups": sorted(source_groups)}
    if not reading.issues:
        try:
            failures = _assess(calc, values, groups)
        except ValueError as exc:
            reading.issues.append(str(exc))
    if reading.issues:
        calc["unverified"] = reading.issues
        status = "unverified"
        message = "The string voltage window is not verified. " + "; ".join(reading.issues) + "."
        action = "Hold the handover. Which signed documents establish the missing or conflicting controls?"
    elif failures:
        status = "blocked"
        message = "; ".join(failures) + "."
        if passed := _feasible_groups(calc):
            message += f" Electrically feasible but held: {passed}."
        scope = ", ".join(calc["handover"]["scope"])
        blocked = ", ".join(calc["handover"]["blocked_bays"])
        action = (f"Hold the joint handover ({scope}). Pickup and general tracking do not satisfy continuous duty. "
                  f"Which signed works revision will the owner authorize for {blocked} to change the retained "
                  "hardware or duty basis before all circuits are rechecked together?")
    else:
        status = "compliant"
        message = "Cold withstand and hot terminal duty permit: " + _feasible_groups(calc) + "."
        action = "Keep each row within its own verified inclusive module range and retain its dedicated tracker."
    return {"field": "string_voltage_window", "status": status, "message": message, "action": action,
            "calculations": calc, "evidence": evidence}
