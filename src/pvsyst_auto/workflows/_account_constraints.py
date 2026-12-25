"""Reconcile isolated energy registers, physical stock and a proposed cut schedule."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from ._constraint_text import COUNT, DECIMAL, NUMBER, Reading, count, number


_MPPT = r"(?:tracker|MPPT)"
_TEMP = r"(?:deg(?:ree)?s?\.?|°)\s*C\b"
_PCT = r"(?:percent|%)"
_TO = r"\s*(?:to|through|-)\s*"
_ACCOUNT = {"roof account", "account", "energy account", "billing account"}
_REFERENCE = r"([a-z][\w-]{0,30}\d[\w-]{0,12})\b"
_VOLTAGE = rf"({DECIMAL}\s*k?V)\b"
_ASSIGNMENT = r"(?:belongs|is assigned|must belong|must be assigned) (?:wholly |exclusively )?to (?:one|a single) account\b"
_ISOLATION = (
    rf"\b{_MPPT} {_ASSIGNMENT}"
    rf"|\b(?:each|every) {_MPPT} (?:must |shall )?(?:serve|serves|feed|feeds) (?:only )?(?:one|a single) account\b"
    rf"|\b(?:one|a single) account per {_MPPT}\b|\baccounts (?:cannot|must not|may not) share (?:a |an )?{_MPPT}s?\b"
)


def _stock_and_cuts(reading):
    stock = reading.table("position inventory", {
        "account": _ACCOUNT, "bay": {"bay", "bay id", "zone"}, "runs": {"physical runs", "runs"},
        "positions": {"positions per run", "modules per run"}, "book": {"book", "book id", "bay book"},
    }, optional=("book",))
    references = {match[1].upper() for match in reading.matches(rf"\bbay book {_REFERENCE}")}
    books = {row.get("book", "").upper() for row in stock}
    if len(books) > 1 or (references and books != references) or any("book" in row and not row["book"] for row in stock):
        reading.issues.append("Conflicting or missing inventory book references")
        stock = []
    schedule = reading.table("cut schedule", {
        "account": _ACCOUNT, "strings": {"return pairs", "strings", "string count", "number of strings"},
        "length": {"modules per string", "string length", "modules in series"},
    })
    if reading.matches(r"\breturn[_\s]+pairs\b") and not reading.require("one string per return pair", (
        r"\b(?:each return pair (?:lands|carries|serves) (?:one|1) (?:complete )?string|one string per return pair)\b"
    )):
        schedule = []
    modules = Counter()
    cuts = defaultdict(Counter)
    seen = set()
    for row in stock:
        key = row["account"], row["bay"]
        if not all(key) or key in seen or not _positive_counts(row, "runs", "positions"):
            reading.issues.append("Invalid or duplicate bay inventory; supply all physical counts")
            modules.clear()
            break
        seen.add(key)
        modules[row["account"]] += int(row["runs"]) * int(row["positions"])
    for row in schedule:
        if not row["account"] or not _positive_counts(row, "strings", "length"):
            reading.issues.append("Invalid string count or series length; supply complete cuts")
            cuts.clear()
            break
        cuts[row["account"]][int(row["length"])] += int(row["strings"])
    if modules and cuts and set(modules) != set(cuts):
        reading.issues.append("Cut accounts and inventory accounts differ; confirm the account mapping")
    return dict(modules), dict(cuts)


def _positive_counts(row, *keys):
    return all(re.fullmatch(r"[0-9]{1,7}", row[key]) and int(row[key]) > 0 for key in keys)


def _plant_scope(reading):
    counts = {count(match[1]) for match in reading.matches(rf"\b{COUNT} (?:central )?(?:roof )?inverters?\b")}
    if reading.matches(r"\ba single (?:central )?(?:roof )?inverter\b"):
        counts.add(1)
    if counts != {1}:
        reading.issues.append("Confirm a single inverter; do not apply a per-inverter MPPT count to a fleet")
    interfaces = reading.matches(rf"\bplant interface {_REFERENCE}")
    acceptance = reading.matches(rf"\b{_REFERENCE}\s*[/|:]\s*electrical acceptance schedule\b")
    if interfaces or acceptance:
        references = {match[1].upper() for match in interfaces}
        approved = reading.matches(rf"\bplant interface {_REFERENCE} is incorporated in this approval\b")
        if (len(references) != 1 or references != {match[1].upper() for match in acceptance}
                or references != {match[1].upper() for match in approved}
                or reading.matches(rf"\bplant interface {_REFERENCE} is (?:not incorporated|superseded|withdrawn)\b")):
            reading.issues.append("Confirm the controlling electrical acceptance schedule against the owner approval")
            return False
    return counts == {1}


def _cut_authority(reading):
    priority = reading.require("owner precedence over supply orders", (
        r"\b(?:supply call-off|purchase order)[^.]{0,100}(?:cannot|may not) (?:amend|override)[^.]{0,90}"
        r"|\bowner (?:terms|constraints) take precedence over (?:supply|purchase) orders\b"
    ))
    roles = reading.matches(r"\bchanges to cuts and terminations are within ([\w-]+)(?:['’]s?)? remit before cutting\b")
    roles += reading.matches(r"\b([\w-]+) controls cut changes before cutting\b")
    delegated = {match[1].casefold(): match[1] for match in roles}
    required = reading.unique("replacement cut signatory", (
        r"\breplacement schedule(?: within the reservation)? (?:needs|requires) (?:a |an )?([\w-]+) signature\b"
    ), str, required=False)
    conflict = reading.matches(
        r"\b(?:supply call-off|purchase order)[^.]{0,100}(?:can|may) (?:amend|override)\b"
        r"|\bchanges to cuts and terminations are outside [^.]{0,60}remit\b"
        r"|\b(?:replacement schedule|cut authority|cut order|call-off) (?:is |has been )?(?:withdrawn|superseded|revoked)\b"
    )
    if conflict or not priority or not required or set(delegated) != {required.casefold()}:
        reading.issues.append("Reconcile the replacement signature with the owner's delegated cut authority")
        return None, False
    uncut = reading.require("confirmation that the reserved reels remain uncut", (
        r"\b(?:has not (?:yet )?cut the reels|reels (?:are|remain) uncut|cutting has not (?:yet )?started)\b"
    ))
    if not uncut or reading.matches(r"\b(?:has (?:already )?cut the reels|reels (?:were|have been) cut)\b"):
        if uncut:
            reading.issues.append("Conflicting cut status for reserved reels")
        return None, False
    unchanged = reading.matches(r"\breplacement schedule[^.]{0,180}with no change to the quoted sum\s*(?:\.|$)")
    return delegated[required.casefold()], bool(unchanged)


def _equipment(reading):
    trackers = reading.unique("independent MPPT count", rf"\b{COUNT} (?:independent {_MPPT}s?|{_MPPT}s)\b", count)
    sockets = reading.unique("parallel socket count", rf"\b{COUNT} sockets? (?:in parallel|per {_MPPT})\b", count)
    if not reading.require("one string per socket", (
        r"\b(?:each socket accepts (?:one|1) (?:whole )?(?:series )?string|one string per socket)\b"
    )):
        sockets = None
    equal = reading.require("same-length rule per MPPT", (
        rf"\bstrings (?:on|sharing) (?:a |the )?(?:common |same )?{_MPPT} (?:must|shall) "
        r"(?:have (?:equal numbers of modules in series|(?:the )?same length|equal lengths)|be (?:of )?(?:equal|the same) length)\b"
        rf"|\b(?:same|equal)-length strings (?:per|on each) {_MPPT}\b"))
    reading.require("permission for different lengths across independent MPPTs", (
        rf"\blengths on independent {_MPPT}s need not match\b"
        rf"|\bindependent {_MPPT}s may have different string lengths\b"
    ))
    reading.require("permission to leave sockets unused", (
        r"\b(?:string or a blank|unused sockets receive [^.]{0,35}blanks|unused sockets (?:are )?permitted)\b"
    ))
    if trackers == 0 or sockets == 0:
        reading.issues.append("MPPT and socket counts must be positive")
    return trackers, sockets, equal


def _tracker_ids(reading, available):
    ranges = reading.matches(rf"\b{_MPPT}s[:,]? ([a-z]+)(\d{{1,6}}){_TO}([a-z]+)(\d{{1,6}})\b")
    labels = {match.groups() for match in ranges}
    if not labels or not available:
        return None
    prefix, first, end_prefix, last = next(iter(labels))
    if len(labels) != 1 or prefix != end_prefix or int(last) - int(first) + 1 != available:
        reading.issues.append("Conflicting MPPT identifiers and count")
        return None
    if available <= 128:
        padding = len(first) if first.startswith("0") else 0
        return [prefix + str(index).zfill(padding) for index in range(int(first), int(last) + 1)]
    return None


def _volts(value):
    if value.lower().endswith("kv"):
        return number(value[:-2].strip()) * 1000
    return number(value[:-1].strip())


def _ratings(reading):
    common = reading.require("one electrical rating set across all accounts", (
        r"\b(?:one electrical bin throughout|all modules have the same electrical ratings|single electrical bin)\b"
    ))
    reading.matches(r"\b(?:rated-duty acceptance uses the narrower band|no further correction factors|"
                    r"limits apply before rounding|linear voltage coefficients|no line drop|"
                    r"drop bounds apply throughout [^.]{0,100})\b")
    values = {}
    for name, unit in (("Voc", "V"), ("Vmp", "V"), ("Imp", "A"), ("Isc", "A")):
        values[name] = reading.unique(f"module {name} ({unit})", rf"\b{name}\s*[:=]?\s*{NUMBER}\s*{unit}\b")
    for name in ("Voc", "Vmp"):
        values[f"beta_{name}"] = reading.unique(f"{name} coefficient (%/°C)",
            rf"(?<![\d.]){NUMBER}\s*{_PCT}\s*(?:per|/)\s*{_TEMP} for {name}\b")
    for name in ("Imp", "Isc"):
        values[f"factor_{name}"] = reading.unique(f"{name} design current factor",
            rf"(?<![\d.]){NUMBER}\s*(?:times|x|×)\s*{name}\b")
    values["reference_c"] = reading.unique("electrical reference temperature", rf"\b(?:cell temperature of|reference temperature:) {NUMBER}\s*{_TEMP}")
    endpoints = reading.unique("cell endpoints", rf"\bcell endpoints (?:are|:) {NUMBER}\s*{_TEMP} (?:and|to) {NUMBER}\s*{_TEMP}")
    values["voc_allowance_pct"] = reading.unique("cold Voc production allowance",
        rf"\b(?:open[-\s]circuit|Voc) includes a (?:positive )?production allowance of {NUMBER}\s*{_PCT} "
        r"applied to (?:the )?(?:temperature[-\s]adjusted|cold) Voc\b")
    values["hot_drop_pct"] = reading.unique("hot Vmp drop",
        rf"\b(?:low|hot) Vmp (?:case )?includes a drop of {NUMBER}\s*{_PCT} of (?:the )?hot (?:string )?Vmp\b")
    high_drop = reading.require("high Vmp drop basis", r"\b(?:high|cold) Vmp (?:case )?(?:takes|includes|has) no drop\b")
    vmp_basis = reading.require("Vmp allowance basis", r"\bno production allowance on Vmp\b")
    values["module_system_v"] = reading.unique("module system voltage", rf"(?<![\d.]){_VOLTAGE} system rating\b", _volts)
    values["absolute_v"] = reading.unique("absolute inverter voltage",
        rf"\b(?:absolute open[-\s]circuit ceiling|absolute (?:DC|Voc) limit)(?: at the inverter)?\s*:\s*{_VOLTAGE}", _volts)
    for name, label in (("tracking", r"(?:tracking|MPPT) range"), ("rated", r"rated[-\s]duty band")):
        band = reading.unique(f"{name} voltage band", rf"\b{label}\s*:\s*{NUMBER}(?:\s*V)?{_TO}{NUMBER}\s*V\b")
        if band:
            values[f"{name}_min_v"], values[f"{name}_max_v"] = band
        else:
            return None
    for name, label in (("continuous", "continuous input"), ("withstand", r"short[-\s]circuit withstand")):
        pair = reading.unique(f"{name} socket and MPPT ratings",
            rf"\b{label} per socket\s*/\s*per {_MPPT}\s*:\s*{NUMBER}\s*A\s*/\s*{NUMBER}\s*A\b")
        if not pair:
            return None
        values[f"socket_{name}_a"], values[f"mppt_{name}_a"] = pair
    values["module_wp"] = reading.unique("module Wp", rf"(?<![\d.]){NUMBER}\s*Wp\b")
    powers = reading.unique("permitted plant and MPPT nameplate",
        rf"\b(?:permitted |maximum )?array nameplate\s*:?\s*{NUMBER}\s*kWp in total and {NUMBER}\s*kWp (?:on any one|per) {_MPPT}\b")
    if not (common and high_drop and vmp_basis and endpoints and powers) or None in values.values():
        return None
    values["array_kwp"], values["mppt_kwp"] = powers
    cold, hot = endpoints
    ref = values["reference_c"]
    signed = {"beta_Voc", "beta_Vmp", "reference_c", "voc_allowance_pct", "hot_drop_pct"}
    if (any(value <= 0 for key, value in values.items() if key not in signed)
            or not -273 < cold <= ref <= hot or cold == hot
            or not 0 <= values["hot_drop_pct"] < 100 or values["voc_allowance_pct"] < 0
            or values["beta_Voc"] > 0 or values["beta_Vmp"] > 0
            or values["Voc"] <= values["Vmp"] or values["Isc"] < values["Imp"]
            or any(values[f"{name}_min_v"] > values[f"{name}_max_v"] for name in ("tracking", "rated"))):
        reading.issues.append("Invalid electrical ratings or unsupported temperature basis")
        return None
    values["cold_c"], values["hot_c"] = endpoints
    return values


def _electrical(reading, sockets):
    rating = _ratings(reading)
    if not rating or not sockets:
        return None

    def adjusted(field, temperature):
        delta = temperature - rating["reference_c"]
        return rating[field] * (1 + rating[f"beta_{field}"] * delta / 100)

    voc = adjusted("Voc", rating["cold_c"]) * (1 + rating["voc_allowance_pct"] / 100)
    high = adjusted("Vmp", rating["cold_c"])
    low = adjusted("Vmp", rating["hot_c"]) * (1 - rating["hot_drop_pct"] / 100)
    if not 0 < low <= high < voc:
        reading.issues.append("Inconsistent endpoint voltages")
        return None
    continuous = rating["Imp"] * rating["factor_Imp"]
    withstand = rating["Isc"] * rating["factor_Isc"]
    parallel = min(sockets, rating["mppt_continuous_a"] // continuous, rating["mppt_withstand_a"] // withstand)
    if continuous > rating["socket_continuous_a"] or withstand > rating["socket_withstand_a"]:
        parallel = 0
    minimum = math.ceil(max(rating["rated_min_v"], rating["tracking_min_v"]) / low)
    max_voc = min(rating["absolute_v"], rating["module_system_v"]) // voc
    max_vmp = min(rating["rated_max_v"], rating["tracking_max_v"]) // high
    maximum = min(max_voc, max_vmp)
    return {
        "inputs": {name: float(value) for name, value in rating.items()},
        "cold_voc_v": float(voc), "cold_vmp_v": float(high), "hot_vmp_v": float(low),
        "max_series_by_voc": max_voc, "max_series_by_vmp": max_vmp, "modules_per_string": [minimum, maximum],
        "continuous_a_per_string": float(continuous), "withstand_a_per_string": float(withstand),
        "parallel_current_and_socket_limit": parallel,
        "max_modules_per_mppt": rating["mppt_kwp"] * 1000 // rating["module_wp"],
        "max_modules_total": rating["array_kwp"] * 1000 // rating["module_wp"],
    }


def _capacity(electrical, length):
    return min(electrical["parallel_current_and_socket_limit"], electrical["max_modules_per_mppt"] // length)


def _check_cuts(calc, cuts, reservation):
    problems = []
    electrical = calc.get("electrical")
    modules = calc.get("modules_by_account")
    scheduled = {account: sum(length * amount for length, amount in groups.items()) for account, groups in cuts.items()}
    calc["scheduled_modules_by_account"] = scheduled
    total = sum(sum(groups.values()) for groups in cuts.values())
    calc["total_strings"] = total
    if modules and modules != scheduled:
        problems.append("Scheduled cuts do not preserve the approved module count by account")
    if reservation:
        pairs, shortest, longest = reservation
        if total > pairs or any(not shortest <= length <= longest for groups in cuts.values() for length in groups):
            problems.append("Cuts exceed the reserved quantity or length range")
    if electrical and sum(scheduled.values()) > electrical["max_modules_total"]:
        problems.append("Array nameplate limit exceeded")
    sockets = calc.get("sockets_per_mppt")
    if not sockets:
        return problems
    demand = {}
    for account, groups in cuts.items():
        needed = 0
        for length, quantity in groups.items():
            capacity = sockets
            if electrical:
                lower, upper = electrical["modules_per_string"]
                if not lower <= length <= upper:
                    problems.append(f"{account}: {length} modules outside the electrical range {lower}–{upper}")
                capacity = _capacity(electrical, length)
                if not capacity:
                    problems.append(f"{account}: even one string exceeds a current or nameplate limit")
                    capacity = sockets
            needed += (quantity + capacity - 1) // capacity
        demand[account] = needed if calc["equal_length_per_mppt"] else (sum(groups.values()) + sockets - 1) // sockets
    if calc["isolated_accounts"]:
        required = sum(demand.values())
        calc.update(mppts_by_account=demand, required_mppts=required)
        available = calc.get("available_mppts")
        if available and required > available:
            detail = ", ".join(f"{key}: {value}" for key, value in demand.items())
            problems.insert(0, f"Account isolation requires {required} MPPTs ({detail}); only {available} available for {total} strings")
    return problems


def _replacement(calc, reservation, reading):
    """Minimize occupied trackers, then strings, subject to the shared pair budget."""
    electrical = calc["electrical"]
    inventory = calc["modules_by_account"]
    available = calc["available_mppts"]
    pairs, shortest, longest = reservation
    lower, upper = electrical["modules_per_string"]
    lower, upper = max(lower, shortest), min(upper, longest)
    if lower > upper or sum(inventory.values()) > electrical["max_modules_total"] or len(inventory) > available:
        return None
    if available > 128 or upper > 256 or calc["sockets_per_mppt"] > 32:
        reading.issues.append("Replacement exceeds the bounded allocation search")
        return None
    options = [(length, parallel) for length in range(upper, lower - 1, -1)
               for parallel in range(_capacity(electrical, length), 0, -1)]
    if not options:
        return None
    peak = max(length * parallel for length, parallel in options)
    plans = {0: (0, ())}
    remaining = 500_000
    for account, target in inventory.items():
        next_plans = {}
        for used, (strings, path) in plans.items():
            if target > (available - used) * peak:
                continue
            states = {0: (strings, path)}
            for occupied in range(used + 1, available + 1):
                following = {}
                remaining -= len(states) * len(options)
                if remaining < 0:
                    reading.issues.append("Replacement search budget exhausted; no feasibility conclusion")
                    return None
                for modules, (consumed, prefix) in states.items():
                    for length, parallel in options:
                        subtotal = modules + length * parallel
                        quantity = consumed + parallel
                        if quantity > pairs or not 0 <= target - subtotal <= (available - occupied) * peak:
                            continue
                        dest = next_plans if subtotal == target else following
                        key = occupied if subtotal == target else subtotal
                        if key not in dest or quantity < dest[key][0]:
                            dest[key] = (quantity, prefix + ((account, length, parallel),))
                states = following
                if not states:
                    break
        if not next_plans:
            return None
        plans = next_plans
    required = min(plans)
    total, path = plans[required]
    loading = []
    cuts = Counter()
    for index, (account, length, parallel) in enumerate(path, 1):
        row = {"mppt": index, "account": account, "modules_per_string": length, "strings": parallel,
               "unused_sockets": calc["sockets_per_mppt"] - parallel}
        if "tracker_ids" in calc:
            row["tracker_id"] = calc["tracker_ids"][index - 1]
        loading.append(row)
        cuts[account, length] += parallel
    return {"required_mppts": required, "total_strings": total, "loading": loading,
            "cuts": [{"account": account, "modules_per_string": length, "strings": amount}
                     for (account, length), amount in cuts.items()],
            "status": "proposed_not_released"}


def account_check(texts):
    reading = Reading(texts)
    if not any(re.search(r"\b(?:MPPTs?|inverters?|physical[_\s]+runs|parallel sockets?)\b", text.text, re.I)
               for text in texts):
        return None
    isolated = bool(reading.matches(_ISOLATION))
    if reading.matches(rf"\bregister {_ASSIGNMENT}"):
        register_link = reading.matches(
            rf"\b(?:(?:DC )?energy register of each {_MPPT}|(?:one|1) (?:energy )?register per {_MPPT})\b"
            rf"|\b{_MPPT}s?[^.]{{0,50}}\. each has [^.]{{0,60}}(?:one|1) (?:energy )?register\b"
        )
        isolated = isolated or bool(register_link)
    if not isolated:
        schedule = reading.matches(
            r"\baccount\b[^\r\n]{0,100}modules[_\s]+per[_\s]+string\b"
            r"|\bmodules[_\s]+per[_\s]+string\b[^\r\n]{0,100}account\b"
        )
        if not schedule:
            return None
    if not isolated:
        reading.issues.append("Confirm whether each MPPT register must belong to one account")
    if reading.matches(rf"\b(?:accounts (?:can|may) share (?:a |an )?{_MPPT}|mixed[-\s]account tracking is permitted|"
                       r"register may be shared|permits mixed[-\s]face tracking)\b"):
        reading.issues.append("Conflicting account-sharing authority; retain isolation pending owner resolution")
    reading.matches(r"\b(?:signed by [^.|\n]{1,65}|[\w-]+ signature covers stock[^.]{0,75}|active call-off for [^.\n]{1,70})")
    reading.matches(r"\b(?:one|1) energy register\b")
    reading.matches(r"\bpermits neither mixed-face tracking nor an estimated split\b")
    reading.matches(r"\b[^.\n]{0,25}retains control of the account boundary|changes to cuts and terminations[^.]{0,145}")
    binding = reading.require("one module per position", r"\b(?:one|1) module (?:in each|per) position\b")
    complete = reading.require("full position allocation", r"\b(?:capital approval covers all positions|all positions are fixed)\b")
    if reading.matches(r"\b(?:approval covers only|only selected positions|position allocations are provisional)\b"):
        reading.issues.append("Partial approval cannot establish the full module inventory")
        complete = False
    reading.require("permission to string across bays within an account", (
        r"\b(?:strings (?:may|can) cross bays within the same account|allows strings to run through any of its bays)\b"
    ))
    modules, cuts = _stock_and_cuts(reading)
    available, sockets, equal = _equipment(reading)
    plant_bound = _plant_scope(reading)
    if not plant_bound:
        available = None
    previous_issues = len(reading.issues)
    tracker_ids = _tracker_ids(reading, available)
    if len(reading.issues) != previous_issues:
        available = None
    electrical = _electrical(reading, sockets) if plant_bound else None
    reservation = reading.unique("reserved pair and cut limits",
        rf"\b(?:reservation|order) covers up to {COUNT} (?:pairs|strings)[^.]{{0,100}}lengths from {COUNT}{_TO}{COUNT} modules\b", count)
    if reservation and not (reservation[0] > 0 and 0 < reservation[1] <= reservation[2]):
        reading.issues.append("Invalid reservation limits")
        reservation = None
    signature, unchanged = _cut_authority(reading)
    calc = {"isolated_accounts": isolated, "equal_length_per_mppt": equal}
    if available:
        calc["available_mppts"] = available
    if tracker_ids:
        calc["tracker_ids"] = tracker_ids
    if sockets:
        calc["sockets_per_mppt"] = sockets
    if modules and binding and complete:
        calc["modules_by_account"] = modules
    if electrical:
        calc["electrical"] = electrical
    if reservation:
        calc["reservation"] = {"max_strings": reservation[0], "modules_per_string": list(reservation[1:])}
    if signature:
        calc["required_signatory"] = signature
    problems = []
    if cuts:
        calc["cuts"] = [{"account": account, "strings": amount, "modules_per_string": length}
                        for account, groups in cuts.items() for length, amount in groups.items()]
        problems = _check_cuts(calc, cuts, reservation)
    if problems:
        status = "blocked"
        message = ". ".join(problems) + "."
        action = "Hold the current cut order."
        if not reading.issues:
            proposal = _replacement(calc, reservation, reading)
            if proposal:
                calc["replacement"] = proposal
                action += " Replace the schedule; the proposed loading preserves the approved plant and fits the reservation."
                if unchanged:
                    action += " No change to the quoted sum is required."
        if signature and "replacement" in calc:
            action += f" Obtain the {signature} signature on the replacement cut ticket before cutting."
        elif not signature:
            action += " Reconcile owner authority and reel status before scheduling any replacement."
        elif not reading.issues:
            action += " No replacement fits the approved equipment, inventory and reservation."
    elif reading.issues:
        status = "unverified"
        message = "The isolated cut schedule cannot be verified."
        action = "Hold cutting and reconcile the missing or conflicting source terms."
    else:
        status = "compliant"
        message = "The cut schedule fits the isolated MPPTs, electrical limits and reserved stock."
        action = "Retain the account and equal-length grouping; feasibility is not a release signature."
    if reading.issues:
        calc["unverified"] = reading.issues
        message += " " + "; ".join(reading.issues) + "."
    return {"field": "account_mppt_allocation", "status": status, "message": message,
            "evidence": reading.evidence, "calculations": calc, "action": action}
