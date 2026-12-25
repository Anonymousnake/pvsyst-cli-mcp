"""Assess source-side row clearance and the separately authorized spacing decision."""
from __future__ import annotations

import math
import re
from fractions import Fraction
from itertools import product

from ._constraint_text import COUNT, DECIMAL, NUMBER, Reading, count, number


_LENGTH = rf"({DECIMAL}\s*(?:mm|cm|m)\b)"
_CODE = r"([a-z][a-z0-9]{0,15}(?:-[a-z0-9]{1,16})+)\b"
_VECTOR = re.compile(rf"\(\s*{NUMBER}\s*,\s*{NUMBER}\s*\)")
_LAYOUT_HEADER = r"\b(?:facing vector|row normal)\s*\(east,\s*north\)"
_SIGHT_LINE = r"\b(?:each|every) registered direction [^.]{0,110}?(?:sight|light) line\b"
_LABEL = r"(?:is |of |:\s*)"
_METRIC = {"m": 1, "cm": 100, "mm": 1000}


def _metres(value):
    match = re.fullmatch(rf"{NUMBER}\s*(mm|cm|m)", value, re.I)
    if not match:
        raise ValueError("Not a metric length")
    return number(match[1]) / _METRIC[match[2].lower()]


def _section(reading):
    depth = reading.unique("horizontal row depth", (
        rf"\bhorizontal depth(?: from (?:the )?low edge to (?:the )?high edge)?\s*{_LABEL}{_LENGTH}"
    ), _metres)
    rise = reading.unique("row rise", rf"\b(?:vertical )?rise\s*{_LABEL}{_LENGTH}", _metres)
    short = reading.unique("short-side installation tolerance", (
        rf"\b(?:repeat|spacing|pitch) (?:allowance|tolerance)(?:[^.]{{0,100}}?(?<![\d.]){_LENGTH} short\b)"
    ), _metres, required=False)
    symmetric = reading.unique("symmetric installation tolerance", (
        rf"\b(?:repeat|spacing|pitch) (?:allowance|tolerance)\s*:?\s*(?:±|\+/-)\s*{_LENGTH}"
    ), _metres, required=False)
    if short is None:
        short = symmetric
    elif symmetric is not None and symmetric != short:
        reading.issues.append("Conflicting installation tolerances")
    if short is None:
        reading.issues.append("Missing short-side installation tolerance")
    long = reading.unique("long-side installation tolerance", (
        rf"\bshort (?:or|and) {_LENGTH} long\b"
    ), _metres, required=False)
    clearance = reading.unique("minimum vertical daylight clearance", (
        rf"\b(?:pass|clear) at least {_LENGTH} vertically above the (?:opaque )?high edge of the adjacent row\b"
    ), _metres)
    reading.require("common level row datum", (
        r"\b(?:common level datum|one level bench|common field datum|identical low-edge elevations)\b"
    ))
    reading.require("shared section scope", r"\b(?:row )?section is common to (?:both|all) fields\b")
    reading.require("high-to-low facing convention", (
        r"\bfacing is [^.]{0,90}?from (?:its |the )?high side (?:toward|to) (?:its |the )?low side\b"
    ))
    reading.require("normal low-edge repeat definition", (
        r"\brepeat is the horizontal low[-\s]edge to low[-\s]edge (?:distance|spacing) (?:square|normal) to the rows\b"
    ))
    reading.require("sight line for every registered direction", _SIGHT_LINE)
    reading.require("sight line from the low edge toward the source", (
        r"\b(?:sight|light) line from the low edge toward the source\b"
    ))
    reading.require("every installed interval in each field", (
        r"\bevery permitted installed interval,? in each field\b"
    ))
    reading.require("east/north/up direction ratios toward the source", (
        r"\b(?:exact )?ratios of travel [^.]{0,80}toward the source in (?:true )?east, (?:true )?north and (?:local )?up\b"
        r"|\beast, north and up are (?:exact )?direction ratios toward the source\b"
    ))
    reading.matches(r"\b(?:no other allowances apply|clearance is assessed before rounding|setting is nominal)\b")
    reading.matches(r"\b(?:continuous along their length|no end relief|independent contractual position)\b")
    values = {"depth_m": depth, "rise_m": rise, "short_tolerance_m": short,
              "long_tolerance_m": long if long is not None else symmetric, "required_clearance_m": clearance}
    if any(value < 0 for value in values.values() if value is not None) or depth == 0 or rise == 0:
        reading.issues.append("Invalid row dimensions, clearance or tolerance")
    return {key: value for key, value in values.items() if value is not None}


def _field_table(reading):
    rows = reading.table("field repeat", {
        "field": {"field", "field name", "zone"},
        "normal": {"facing vector (east, north)", "facing vector (east,north)", "row normal (east, north)",
                   "row normal (east,north)"},
        "repeat": {"repeat setting", "nominal repeat", "nominal spacing"},
    })
    fields = {}
    if len(rows) > 32:
        reading.issues.append("Field count exceeds the supported layout scope")
        return fields
    for row in rows:
        name = row["field"]
        vector = _VECTOR.fullmatch(row["normal"].replace("−", "-"))
        try:
            pitch = _metres(row["repeat"])
        except ValueError:
            pitch = None
        if (not name or len(name) > 80 or name.casefold() in {key.casefold() for key in fields}
                or not vector or not pitch or pitch <= 0):
            reading.issues.append("Invalid or duplicate field, facing vector or nominal repeat with units")
            continue
        east, north = map(number, vector.groups())
        if not east and not north:
            reading.issues.append(f"{name}: zero vector cannot define a row normal")
            continue
        fields[name] = (east, north, pitch)
    if reading.matches(r"\b(?:common to|in) both fields\b") and len(fields) != 2:
        reading.issues.append("Field count does not match the stated two-field scope")
    return fields


def _directions(reading):
    rows = reading.table("direction register", {
        "register": {"register", "register id"}, "position": {"position", "direction", "name"},
        "east": {"east"}, "north": {"north"}, "up": {"up"},
    }, optional=("register",))
    reference = reading.unique("direction register identity", rf"\b(?:register|each direction in) {_CODE}",
                               str.upper, required=False)
    declared = reading.unique("direction count", rf"\ball {COUNT} (?:directions |positions )?are in force\b",
                              count, required=False)
    if reading.matches(r"\bboth (?:directions|positions) are in force\b"):
        if declared is not None and declared != 2:
            reading.issues.append("Conflicting direction counts")
        declared = 2
    if declared is None:
        reading.issues.append("Missing count of directions in force")
    if declared is not None and declared != len(rows):
        reading.issues.append("Direction count differs from the executed register")
    registers = {row.get("register", "").upper() for row in rows}
    if len(registers) > 1 or (reference and registers != {reference}):
        reading.issues.append("Direction register does not match the light-access covenant")
    directions = {}
    if len(rows) > 256:
        reading.issues.append("Direction register exceeds the supported scope")
        return directions, reference
    for row in rows:
        name = row["position"]
        components = [row[key].replace("−", "-") for key in ("east", "north", "up")]
        if (not name or len(name) > 80 or name.casefold() in {key.casefold() for key in directions}
                or any(not re.fullmatch(DECIMAL, value) for value in components)):
            reading.issues.append("Missing, duplicate or invalid registered direction")
            continue
        east, north, up = map(number, components)
        if up <= 0:
            reading.issues.append(f"{name}: sight line must rise toward the source")
            continue
        directions[name] = (east, north, up)
    return directions, reference


def _margin(gap, norm_squared, projected, height):
    """Compare squared rational distances; rationalize the displayed near-zero margin."""
    travel = float(gap) * math.sqrt(norm_squared)
    required = height * projected
    if gap <= 0:
        return False, travel / float(projected) - float(height)
    difference = gap * gap * norm_squared - required * required
    margin = float(difference / projected) / (travel + float(required))
    return difference >= 0, margin


def _interval(pitch, section, norm_squared, projections):
    shortest = pitch - section["short_tolerance_m"]
    gap = shortest - section["depth_m"]
    height = section["rise_m"] + section["required_clearance_m"]
    worst = max if gap >= 0 else min
    position = worst(projections, key=projections.get)
    ratio = projections[position]
    passes, margin = _margin(gap, norm_squared, ratio, height)
    nominal_gap = pitch - section["depth_m"]
    nominal_ratio = max(projections.values()) if nominal_gap >= 0 else min(projections.values())
    _, nominal_margin = _margin(nominal_gap, norm_squared, nominal_ratio, height)
    return {"nominal_m": float(pitch), "shortest_m": float(shortest), "horizontal_gap_m": float(gap),
            "governing_position": position, "clearance_m": margin + float(section["required_clearance_m"]),
            "margin_mm": margin * 1000, "shortfall_mm": max(0.0, -margin * 1000),
            "nominal_margin_mm": nominal_margin * 1000, "status": "compliant" if passes else "blocked"}


def _clearances(reading, calc, section, fields, directions):
    results = {}
    profiles = {}
    for name, (east, north, pitch) in fields.items():
        norm_squared = east * east + north * north
        norm = math.sqrt(norm_squared)
        projections = {}
        for position, (ray_east, ray_north, up) in directions.items():
            projected = (east * ray_east + north * ray_north) / up
            if projected <= 0:
                reading.issues.append(f"{name}, {position}: unsupported non-forward sight line")
                continue
            projections[position] = projected
        if len(projections) != len(directions):
            results[name] = {"current": {"status": "unverified", "nominal_m": float(pitch)}}
            continue
        profiles[name] = (norm_squared, projections)
        current = _interval(pitch, section, norm_squared, projections)
        per_position = {}
        for position, ratio in projections.items():
            measurement = _interval(pitch, section, norm_squared, {position: ratio})
            per_position[position] = {"projected_run_per_rise": float(ratio) / norm,
                                      "margin_mm": measurement["margin_mm"]}
        minimum_gap = float((section["rise_m"] + section["required_clearance_m"]) * max(projections.values())) / norm
        results[name] = {"facing_ratio": [float(east), float(north)],
                         "unit_normal": [float(east) / norm, float(north) / norm],
                         "positions": per_position, "current": current,
                         "minimum_nominal_m": float(section["depth_m"] + section["short_tolerance_m"]) + minimum_gap}
    calc["fields"] = results
    if any(field["current"]["status"] == "blocked" for field in results.values()):
        calc["clearance_status"] = "blocked"
    elif not reading.issues:
        calc["clearance_status"] = "compliant"
    return profiles


def _release_reference(reading, label, reference, content):
    code = reading.unique(label, reference, str.upper)
    if code:
        sources = {match.string for match in reading.matches(reference) if match[1].upper() == code}
        if any(match.string not in sources for match in reading.matches(content)):
            reading.issues.append(f"{label} does not identify both the mandate and its source terms")
    return code


def _authority(reading):
    field_issue = _release_reference(reading, "field issue", rf"\bfield issue {_CODE}",
                                     rf"{_LAYOUT_HEADER}|\blive instruction\b")
    covenant = _release_reference(reading, "light-access covenant", rf"\bcovenant {_CODE}",
                                  rf"{_SIGHT_LINE}|\bexecuted light[-\s]access covenant\b")
    schedule = reading.unique("signed variation reference", rf"\bsigned variation schedule {_CODE}", str.upper)
    live = reading.require("live field instruction", r"\b(?:the |is the )?live instruction\b")
    reading.matches(r"\b(?:revision [\w.-]+|board register [^.\n]{0,80}adopted|pending the owner's spacing release)\b")
    if reading.matches(r"\b(?:field issue|covenant|variation schedule|revision|rate page|direction register)\b"
                       r"[^.\n]{0,65}\b(?:superseded|withdrawn|revoked|cancelled|obsolete)\b"):
        reading.issues.append("Withdrawn or superseded source; establish the controlling release")
        live = False
    scopes = reading.matches(rf"\bexecution geometry in field issue {_CODE} for ([^.\n]{{1,90}})")
    if any(not re.match(r"(?:both|all)\s+(?:packages|fields)\b", match[2], re.I) for match in scopes):
        reading.issues.append("Execution geometry is not authorized across the full field scope")
    reading.matches(r"\b(?:retained the execution geometry|row profiles, bearings|allocation between fields are firm)\b")
    delegated = reading.require("delegated spacing release", r"\b(?:repeat )?spacing is a delegated release item\b")
    precedence = reading.require("covenant precedence over field instructions", (
        r"\b(?:field instructions (?:cannot|may not) (?:vary|override) the covenant|covenant overrides field instructions)\b"
    ))
    binding = reading.require("binding light-access covenant", (
        rf"\bexecuted light[-\s]access covenant {_CODE} (?:is binding|and its direction register are "
        r"conditions of (?:that|the) release)\b"
    ))
    commercial = reading.require("commercial authority without further board approval", (
        rf"\bsigned variation schedule {_CODE} is the complete commercial authority "
        r"for changing the (?:repeat|spacing) setting without another board (?:sitting|approval)\b"
    ))
    mandate = reading.require("station-wide least-cost mandate", (
        r"\bmandate is (?:the )?lowest total (?:extra spend|cost)[^.]{0,100}across the station as a whole\b"
    ))
    capacity = reading.require("room and stock for all offered settings", r"\b(?:have|has) sufficient room and stock for the full range\b")
    if reading.matches(r"\b(?:field instructions (?:may|can) (?:vary|override) the covenant|"
                       r"is not (?:binding|the complete commercial authority|a delegated release item|the live instruction)|"
                       r"(?:requires|subject to) (?:another|further) board (?:sitting|approval)|"
                       r"(?:commercial authority|delegation|variation schedule) (?:is |has been )?(?:withdrawn|revoked))\b"):
        reading.issues.append("Conflicting release or covenant authority")
        commercial = False
    return {"field_issue": field_issue, "covenant": covenant, "variation_schedule": schedule,
            "live_instruction": live, "covenant_controls": precedence and binding,
            "delegated_release": delegated, "without_further_board_approval": commercial,
            "station_least_cost_mandate": mandate, "full_range_available": capacity}


def _rates(reading, fields, currency, schedule):
    rates = {}
    rate_sources = set()
    for name in fields:
        label = " ".join(re.escape(word) for word in name.split())
        matches = reading.matches(
            rf"(?m)^[^\S\r\n]*(?:(?:line|item) [\w.-]+ )?{label} ([a-z]{{3}}) {NUMBER} per {_LENGTH} above base,? whole field\b"
        )
        if len(matches) != 1:
            reading.issues.append(f"{name}: supply one whole-field rate per extension step")
            continue
        match, = matches
        rate_sources.add(match.string)
        price, unit = number(match[2]), _metres(match[3])
        if match[1].upper() != currency or price < 0 or unit <= 0:
            reading.issues.append(f"{name}: invalid extension rate, unit or currency")
            continue
        rates[name] = price, unit
    charges = reading.matches(
        rf"(?m)^[^\S\r\n]*(?:line|item) ([\w.-]+) [^\r\n]{{0,80}}?(?:tooling|setup|dual issue)[^\r\n]{{0,50}}?"
        rf"([a-z]{{3}}) {NUMBER} lump sum\b"
    )
    if len(charges) != 1:
        reading.issues.append("Missing or ambiguous single shared setup charge")
        return None
    charge, = charges
    rate_sources.add(charge.string)
    setup = number(charge[3])
    if charge[2].upper() != currency or setup < 0:
        reading.issues.append("Invalid shared setup charge or currency")
    headers = reading.matches(rf"\b{_CODE}\s*[/|:]\s*(?:executed|signed) rate (?:page|schedule)\b")
    if schedule and any({header[1].upper() for header in headers if header.string == source} != {schedule}
                        for source in rate_sources):
        reading.issues.append("Rates do not identify the authorized variation schedule")
    condition = reading.matches(
        rf"\b(?:line|item) {re.escape(charge[1])} is charged once if (the two|any) (?:nominal )?settings differ\b"
    )
    if (not any(match.string == charge.string for match in condition)
            or (len(fields) != 2 and any(match[1].lower() == "the two" for match in condition))):
        reading.issues.append("Verify the one-time setup trigger for differing field settings")
    reading.require("common setting setup inclusion", r"\bfor one common setting [^.]{0,85}included in the base sum\b")
    reading.require("additive extension rates for every field", (
        r"\b(?:extension )?rates are additive and apply to each step (?:taken )?on each field\b"
    ))
    reading.matches(r"\bincluding steps common to both\b")
    return rates, setup


def _pricing(reading, calc, fields, authority):
    currency = reading.unique("variation currency", r"\bcurrency\s*:?\s*([a-z]{3})\b", str.upper)
    vat_basis = reading.unique("VAT basis", r"\b(including|excluding) VAT\b", str.lower, required=False)
    base = reading.unique("base nominal spacing", (
        rf"\bbase (?:sum carries a )?nominal (?:repeat|spacing)\s*{_LABEL}{_LENGTH}"
    ), _metres)
    grid = reading.unique("range and step of offered repeats", (
        rf"\bavailable (?:repeat|spacing) settings are {_LENGTH} (?:through|to) {_LENGTH} (?:inclusive )?in steps of {_LENGTH}"
    ), _metres)
    reading.require("single setting per field", r"\b(?:one|1) setting per field\b")
    prices = _rates(reading, fields, currency, authority["variation_schedule"])
    if currency:
        calc["currency"] = currency
    if vat_basis:
        calc["tax_basis"] = f"{vat_basis} VAT"
    if not grid or base is None or prices is None:
        return None
    lower, upper, step = grid
    rates, setup = prices
    if (not 0 < base <= lower <= upper or step <= 0 or (upper - lower) % step
            or any((lower - base) % unit or step % unit for price, unit in rates.values())):
        reading.issues.append("Invalid offered settings or incompatible extension increments")
        return None
    if (upper - lower) // step >= 256:
        reading.issues.append("Offered setting count exceeds the supported range")
        return None
    calc["offered_settings"] = {"base_m": float(base), "min_m": float(lower), "max_m": float(upper),
                                "step_m": float(step)}
    calc["extension_rates"] = {name: {"increment_m": float(unit), "cost": float(price)}
                               for name, (price, unit) in rates.items()}
    calc["different_settings_charge"] = float(setup)
    return base, [lower + index * step for index in range((upper - lower) // step + 1)], rates, setup


def _joint_options(reading, calc, section, fields, profiles, pricing):
    base, settings, rates, setup = pricing
    permitted = {}
    for name, (norm_squared, projections) in profiles.items():
        options = [_interval(pitch, section, norm_squared, projections) for pitch in settings]
        calc["fields"][name]["settings"] = options
        permitted[name] = [pitch for pitch, check in zip(settings, options) if check["status"] == "compliant"]
        if permitted[name]:
            calc["fields"][name]["minimum_setting_m"] = float(permitted[name][0])
    combinations = math.prod(len(choices) for choices in permitted.values())
    if combinations > 2048:
        reading.issues.append("Too many feasible joint alternatives to establish the station optimum")
        return
    calc["feasible_combinations"] = combinations
    calc["alternatives"] = []
    if not combinations:
        calc["cost_status"] = "no_feasible_setting"
        return
    candidates = []
    current = tuple(fields[name][2] for name in permitted)
    for pitches in product(*permitted.values()):
        nominal = dict(zip(permitted, pitches))
        costs = {name: (pitch - base) / rates[name][1] * rates[name][0] for name, pitch in nominal.items()}
        surcharge = setup if len(set(pitches)) > 1 else 0
        total = sum(costs.values()) + surcharge
        alternative = {"settings_m": {name: float(pitch) for name, pitch in nominal.items()},
                       "field_costs": {name: float(value) for name, value in costs.items()},
                       "setup_cost": float(surcharge), "total_cost": float(total)}
        candidates.append((total, pitches, alternative))
    minima_cost = candidates[0][0]
    calc["field_minima"] = candidates[0][2]
    candidates.sort(key=lambda item: item[0])
    best_cost = candidates[0][0]
    calc["alternatives"] = [item[2] for item in candidates]
    calc["savings_vs_field_minima"] = float(minima_cost - best_cost)
    best = [item for item in candidates if item[0] == best_cost]
    if len(best) == 1:
        calc["least_cost"] = best[0][2]
    else:
        calc["tied_minima"] = [item[2] for item in best]
    if calc["clearance_status"] == "blocked":
        calc["cost_status"] = "infeasible_instruction"
    elif any(item[1] == current for item in best):
        calc["cost_status"] = "optimal"
    else:
        calc["cost_status"] = "not_minimum" if all(pitch in settings for pitch in current) else "outside_schedule"


def _decision(reading, calc):
    failures = []
    for name, field in calc.get("fields", {}).items():
        current = field["current"]
        if current["status"] == "blocked":
            deficit = current["shortfall_mm"]
            amount = f"{deficit:.3f}" if deficit >= 0.001 else f"{deficit:.6g}"
            failures.append(f"{name} at {current['nominal_m']:.12g} m misses the vertical clearance by "
                            f"{amount} mm at {current['governing_position']} "
                            f"with the permitted short interval ({current['shortest_m']:.12g} m)")
    cost_status = calc["cost_status"]
    if failures:
        status, message = "blocked", "; ".join(failures) + "."
        action = "Withdraw the live spacing instruction; the field setting cannot override the daylight requirement."
    elif reading.issues:
        status, message = "unverified", "The spacing release is not verified."
        action = "Hold the spacing release."
    elif cost_status == "optimal":
        status, message = "compliant", "The issued spacings meet daylight clearance and the station cost mandate."
        action = "Retain the settings and the verified installation tolerance."
    else:
        status = "blocked"
        message = "Daylight clearance passes, but the issue does not meet the authorized station cost mandate."
        action = "Withdraw the current spacing instruction."
    if reading.issues:
        calc["unverified"] = reading.issues
        message += " " + "; ".join(reading.issues) + "."
        action += f" Reconcile: {reading.issues[0]}."
    elif cost_status == "no_feasible_setting":
        action += " No offered combination meets the covenant; a revised scope is required."
    elif status == "blocked":
        if "least_cost" in calc:
            best = calc["least_cost"]
            choice = ", ".join(f"{name} {pitch:g} m" for name, pitch in best["settings_m"].items())
            tax_basis = f", {calc['tax_basis']}" if "tax_basis" in calc else ""
            action += (f" Under the delegated authority issue {choice} at {calc['currency']} {best['total_cost']:,.2f} "
                       f"extra{tax_basis}. This minimizes station cost; field daylight limits are separate.")
        else:
            action += " Record a choice among the tied least-cost alternatives within the delegated authority."
    return {"field": "row_spacing_clearance", "status": status, "message": message,
            "evidence": reading.evidence, "calculations": calc, "action": action}


def spacing_check(texts):
    reading = Reading(texts)
    if not (reading.matches(_SIGHT_LINE)
            or (reading.matches(_LAYOUT_HEADER) and reading.matches(r"\b(?:repeat setting|nominal repeat|nominal spacing)\b"))
            or reading.matches(r"\blight[-\s]access covenant [^.]{0,80}direction register\b")):
        return None
    section = _section(reading)
    fields = _field_table(reading)
    directions, register = _directions(reading)
    calc = {key: float(value) for key, value in section.items()}
    calc.update(clearance_status="unverified", cost_status="unverified", direction_register=register,
                directions={name: [float(value) for value in ratios] for name, ratios in directions.items()})
    profiles = {} if reading.issues else _clearances(reading, calc, section, fields, directions)
    optical_issues = len(reading.issues)
    authority = _authority(reading)
    calc["authority"] = authority
    pricing = _pricing(reading, calc, fields, authority)
    authority["authorized"] = len(reading.issues) == optical_issues
    if not reading.issues and pricing is not None:
        _joint_options(reading, calc, section, fields, profiles, pricing)
    return _decision(reading, calc)
