"""Explicit offer and meter-price axes; economics and settlement belong to decision."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
import json
import re

from ..domain import require
from . import survey
from .sheets import OPTION, PROJECT, PROVENANCE, column, fraction, identifier, labels, one, reject_unknown
from .sheets import table, table_parts, unit_value, validate_scope
from .tokens import NUMBER, Token, cited, key, measurement, scaled


GEOMETRY = {field: survey.DIMENSIONS[field][1] for field in ("tilt_deg", "pitch_m", "wiring_loss", "mismatch")}
GEOMETRY["azimuth_deg"] = survey.azimuth
PHYSICAL = set(GEOMETRY) | {"plane", "export_limit"}
OFFER_NAMES = {
    "module": "module", "module model": "module", "panel model": "module", "inverter": "inverter",
    "inverter model": "inverter", "capital cost": "capital_cost", "capex": "capital_cost", "full cost": "capital_cost",
    "incremental cost": "incremental_cost", "delta cost": "incremental_cost", "delta capex": "incremental_cost",
    "annual opex": "annual_opex", "annual operating cost": "annual_opex", "opex": "annual_opex",
    "offer status": "offer_status", "status": "offer_status", "issue date": "issue_date", "issued": "issue_date",
    "valid until": "valid_until", "expiry": "valid_until", "currency": "currency", "degradation": "degradation",
    "reference option": "reference_candidate", "reference candidate": "reference_candidate", "reference": "reference_candidate",
    "issue": "issue_date", "offer date": "issue_date", "date issued": "issue_date", "issued on": "issue_date",
    "expires": "valid_until", "expiry date": "valid_until", "valid through": "valid_until", "valid to": "valid_until",
    "expiration date": "valid_until", "validity end": "valid_until", "annual degradation": "degradation",
    "capex delta": "incremental_cost", "delta": "incremental_cost", "incremental capex": "incremental_cost",
    "capital expenditure": "capital_cost", "total capex": "capital_cost", "annual operating expenditure": "annual_opex",
    "annual operating costs": "annual_opex", "yearly opex": "annual_opex", "iso currency": "currency",
    "export limit": "export_limit", "export cap": "export_limit", "grid export limit": "export_limit",
    "proposed module model": "module", "proposed inverter model": "inverter", "option name": "option",
    **dict.fromkeys(survey.PLANES, "plane"), **dict.fromkeys(survey.SOUTH, "azimuth_deg"),
    **{label: field for field in GEOMETRY if field in survey.DIMENSIONS for label in survey.DIMENSIONS[field][0]},
    **dict.fromkeys(OPTION, "option"), **dict.fromkeys(PROJECT, "project"),
}
COSTS = {"capital_cost", "incremental_cost", "annual_opex"}
OFFER_TITLES = {"offer", "commercial offer", "signed offer", "price quotation", "quotation", "equipment offer",
                "offers", "commercial offers", "commercial options", "option offers", "quotations", "vendor offer",
                "commercial quotation", "price offer", "quote", "supplier offer", "option pricing"}
TITLES = {"settlement agreement", "owner settlement agreement", "signed owner settlement agreement",
          "signed owner settlement contract",
          "electricity tariff", "tariff schedule", "meter tariff", "energy prices", "tariff", "invoice",
          "electricity invoice", "utility invoice", "energy invoice", "electricity bill", "utility bill", "meter invoice",
          "settlement terms", "settlement contract", "settlement", "time of use tariff", "tou tariff", "invoice extract"}
RATES = {direction + suffix: direction for direction in ("import", "export")
         for suffix in ("", " rate", " tariff", " unit rate", " unit price", " price", " energy rate", " energy price")}
BOUNDARY = {"settlement boundary", "settlement channel", "meter boundary", "boundary", "settlement basis"}
DEDUCTION = {"settlement deduction", "settlement deductions", "deductions", "deduction", "deduction inclusion",
             "settlement inclusion", "inclusions", "inclusion", "settlement inclusions"}
SETTLEMENT = {**dict.fromkeys(BOUNDARY, "settlement_boundary"), **dict.fromkeys(DEDUCTION, "settlement_deduction")}
ACCOUNT = {"account", "account id", "account number", "settlement account", "meter account", "billing account"}
PERIOD = {"period", "calendar year", "billing period", "settlement period", "settlement year", "invoice period"}
TOTALS = {"total", "invoice total", "bill total", "total due", "amount due", "total amount", "subtotal", "tax",
          "total import", "total export", "import total", "export total", "total billed", "energy total"}
TERM_FIELDS = set(SETTLEMENT) | set(RATES) | ACCOUNT | PERIOD | TOTALS | {
    "signed by", "issued by", "invoice id", "invoice number", "invoice date", "currency", "tou window", "time window"}
WINDOW = r"(\d{1,2}(?::\d\d)?)\s*(?:-|–|to)\s*(\d{1,2}(?::\d\d)?)"


def settlement_title(token):
    return token.key in TITLES


def clause(name, token):
    if name in TERM_FIELDS or not name and settlement_title(token):
        return name, token
    if name:
        band = re.fullmatch(r"(import|export)(?: (?:unit )?(?:rate|price|tariff))? (\d{1,2}(?::\d\d)?) (\d{1,2}(?::\d\d)?)", name)
        if band:
            return band[1] + " rate", token.part(f"{band[2]}-{band[3]} {token.value}")
        return name, token
    text = token.value
    if re.match(r"(?:module|panel) (?:width|length)\b", text, re.I):
        return name, token
    if match := re.fullmatch(r"(?:use |settle (?:on|at) )(E_Grid|EOutInv)(?: only)?", text, re.I):
        return "settlement boundary", cited(token.part(match[1]), token)
    if re.fullmatch(r"(?:(?:service and )?losses (?:are )?(?:already )?included|deduct nothing|no (?:further )?deductions?)", text, re.I):
        return "settlement deduction", token
    for label in sorted(TERM_FIELDS | OFFER_NAMES.keys(), key=len, reverse=True):
        if label in PROVENANCE:
            continue
        match = re.fullmatch(label.replace(" ", r"[ -]") + r"\s+(?:(?:is|of|at)\s+)?(.+)", text, re.I)
        if match:
            return label, cited(token.part(match[1]), token)
    return name, token


def commercial(book, token, field, value, axis="project"):
    if field in ("issue_date", "valid_until", "valuation_date"):
        require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) and date.fromisoformat(value).isoformat() == value,
                "expected ISO date")
    book.add(token, field, value, "declared", "commercial", book.project, axis)


def _denomination(text):
    match = re.fullmatch(r"([A-Z]{3})\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+))(.*)", text)
    if match:
        text = f"{match[2]} {match[1]}{match[3]}"
    return re.sub(r"\s*(?:/|\bper\b)\s*", "/", text)


def amount(token, annual, currency=None):
    match = NUMBER.fullmatch(_denomination(token.value))
    require(match, "invalid monetary amount")
    unit = match[2] or currency or ""
    if annual and re.fullmatch(r"[A-Z]{3}", unit) and re.search(r"\b(?:annual|yearly)[ _]", token.locator, re.I):
        unit += "/year"
    pattern = r"([A-Z]{3})/(?:year|yr|a)" if annual else r"([A-Z]{3})"
    parsed = re.fullmatch(pattern, unit)
    require(parsed and (not currency or currency == parsed[1]), "incompatible_units: specify currency and period")
    return scaled(match[1], "1"), parsed[1]


def _offer_item(book, field, token, unit, option, currency):
    axis = column(option)
    evidence = cited(token, option, currency)
    if field in COSTS:
        annual = field == "annual_opex"
        value, iso = amount(unit_value(token, unit), annual, currency.value if currency else None)
        if not currency:
            commercial(book, evidence, "currency", iso, axis)
    else:
        require(not unit or field == "degradation", "incompatible_units")
        if field in ("module", "inverter"):
            require(token.key not in {"none", "unknown", "tbd", "n/a"}, "missing equipment model")
            book.add(evidence, "equipment", token.value, "declared", field, book.project, axis)
            return
        if field == "reference_candidate":
            return
        value = token.key if field == "offer_status" else token.value
        if field == "offer_status" and value in {"binding", "firm and binding", "binding offer", "firm offer"}:
            value = "firm"
        if field == "degradation":
            value = fraction(unit_value(token, unit))
    commercial(book, evidence, field, value, axis)


def _offer_rows(book, text):
    prefix, body = table_parts(text)
    if body:
        defaults = {name for name, field in OFFER_NAMES.items() if field in {
            "option", "currency", "issue_date", "valid_until", "offer_status", "reference_candidate", "plane"}}
        yield from table(text, OFFER_NAMES, book=book, titles=OFFER_TITLES, defaults=defaults)
        return
    entries = tuple(clause(name, token) for name, token in labels(prefix))
    validate_scope(entries, book.project)
    reject_unknown(book, entries, set(OFFER_NAMES), OFFER_TITLES)
    row, defaults = {}, {}
    for name, token in entries:
        if name in OFFER_NAMES and name not in PROVENANCE:
            field = OFFER_NAMES[name]
            if field == "option":
                if field in row:
                    yield row
                    row = defaults.copy()
                else:
                    defaults = row.copy()
            require(field not in row, "duplicate offer field at " + token.locator)
            row[field] = (token, "")
    yield row


def _replacements(facts):
    options = {(fact.source_id, fact.revision, fact.applicability, fact.normalized) for fact in facts if fact.field == "candidate"}
    pattern = re.compile(r"(?:(?:authori[sz]ed|permitted|approved) changes\s*[:=]\s*)?([\w.-]+) replaces common (geometry|equipment|register|plane origin)\.?", re.I)
    for fact in facts:
        if fact.field != "authorization":
            continue
        for text in fact.normalized.splitlines():
            match = pattern.fullmatch(text)
            if not match or (fact.source_id, fact.revision, fact.applicability, match[1]) not in options:
                continue
            subject = match[2].lower()
            if not _locked(fact.normalized, subject):
                yield "candidate=" + match[1], subject.replace(" ", "_"), fact


def _locked(text, subject):
    fields = {"geometry": "geometry|survey|tilt|pitch|azimuth|wiring loss|mismatch", "equipment": "equipment|module|inverter",
              "register": "register|circuits?|topology|wiring", "plane origin": "origin|coordinates"}
    for line in re.split(r"[;\n]", text):
        if re.search(r"\b(?:locks?|locked|immutable|retain|keep|unchanged|preserve|prohibit\w*|no changes?|do not|must not|never)\b", line, re.I):
            if re.search(rf"\b(?:{fields[subject]}|everything|all fields)\b", line, re.I):
                return True
    return False


def replacements(facts):
    for axis, field, proof in _replacements(facts):
        yield axis, field


def _reference(fact):
    return Token(fact.fact_id, f"{fact.source_id}:{fact.revision}:{fact.locator}")


def _grid_check(book, cell, facts):
    token, unit = cell
    value = measurement("export_limit", token.value, (unit,))
    approvals = [fact for fact in facts if fact.field == "export_limit" and fact.applicability == book.project
                 and fact.model_column == "project" and fact.condition == "approved"]
    require(approvals, "offer export limit requires a cited grid permit")
    require(all(fact.normalized == value for fact in approvals), "offer export limit differs from permit " +
            ", ".join(_reference(fact).locator for fact in approvals))


def _survey_basis(row, facts, axis):
    plane, unit = row.get("plane", (None, ""))
    require(not unit, "unexpected plane unit")
    subject = identifier(plane.value) if plane else None
    sources = [fact for fact in facts if fact.field == "geometry" and fact.model_column in {"project", axis}
               and (not subject or fact.applicability == subject)]
    require(len({fact.applicability for fact in sources}) == 1, "offer requires one unambiguous surveyed plane")
    specific = [fact for fact in sources if fact.model_column == axis]
    selected = specific or sources
    require(len({fact.normalized for fact in selected}) == 1, "conflicting survey geometry for " + axis)
    return selected


def _geometry(book, row, facts, option):
    require(option, "name the option for proposed geometry")
    axis = column(option)
    sources = _survey_basis(row, facts, axis)
    base = sources[0]
    field = json.loads(base.normalized)
    require(type(field) is dict and survey.geometry(field) == base.normalized, "expected canonical survey geometry")
    changes = {}
    tokens = []
    for name, parser in GEOMETRY.items():
        if name in row:
            token, unit = row[name]
            changes[name] = parser(unit_value(token, unit))
            tokens.append(token)
    require(changes, "plane without option geometry")
    normalized = survey.geometry({**field, **changes})
    proofs = []
    if normalized != base.normalized:
        proofs = [fact for candidate, subject, fact in _replacements(facts)
                  if candidate == axis and subject == "geometry" and fact.applicability == book.project]
        require(base.model_column == "project" and proofs, "offer conflicts with survey geometry at " + _reference(base).locator)
    raw = Token("; ".join(token.text for token in tokens), tokens[0].locator)
    evidence = cited(raw, option, row.get("plane", (None, ""))[0], *tokens, *map(_reference, sources + proofs))
    book.add(evidence, "geometry", normalized, "declared", "plane", base.applicability, axis)


def _physical(book, row, facts, option):
    if "export_limit" in row:
        try:
            _grid_check(book, row["export_limit"], facts)
        except ValueError as error:
            book.issue(row["export_limit"][0], str(error))
    if set(row) & (PHYSICAL - {"export_limit"}):
        try:
            _geometry(book, row, facts, option)
        except ValueError as error:
            token = next(cell for name, (cell, unit) in row.items() if name in PHYSICAL - {"export_limit"})
            book.issue(token, str(error))


def _axes(book, row, reference):
    for field in ("option", "project", "reference_candidate", "currency"):
        if field in row:
            token, unit = row[field]
            require(not unit, "unexpected offer axis unit at " + token.locator)
    option = row.get("option", (None, ""))[0]
    if option:
        identifier(option.value)
    if "project" in row:
        require(row["project"][0].value == book.project, "project_scope_mismatch at " + row["project"][0].locator)
    base = row.get("reference_candidate", (None, ""))[0]
    if base and base.value != reference:
        book.issue(base, "commercial: offer reference differs from signed reference")
    currency = row.get("currency", (None, ""))[0]
    return option, base, currency if currency and currency.value else None


def offers(book, text, reference, *, facts=()):
    for row in _offer_rows(book, text):
        option, base, currency = _axes(book, row, reference)
        _physical(book, row, facts, option)
        for field, (token, unit) in row.items():
            if field in PHYSICAL:
                continue
            if field in ("option", "project", "reference_candidate"):
                continue
            if field not in OFFER_NAMES.values():
                book.issue(token, "unknown_offer_column: " + field)
                continue
            if not token.value:
                book.issue(token, "missing equipment" if field in ("module", "inverter") else "commercial: missing_value")
                continue
            try:
                if field == "incremental_cost":
                    require(reference and (not base or base.value == reference), "signed cost reference required")
                _offer_item(book, field, token, unit, option, currency)
            except ValueError as error:
                book.issue(token, ("" if field in {"module", "inverter"} else "commercial: ") + str(error))


def _hours(start, end):
    hours = [value.removesuffix(":00") for value in (start, end)]
    require(all(hour.isdecimal() for hour in hours), "invalid tariff hours")
    first, last = map(int, hours)
    require(0 <= first < last <= 24, "invalid tariff window")
    return f":h{first}-{last}"


def _window(text):
    match = re.fullmatch(WINDOW, text, re.I)
    require(match, "invalid tariff window")
    return _hours(*match.groups())


def _rate_band(text, band):
    match = re.fullmatch(rf"(?:from )?{WINDOW}\s*[:=,]?\s+(.+)", text, re.I)
    if match:
        require(":h" not in band, "ambiguous tariff window")
        return match[3], band + _hours(match[1], match[2])
    match = re.fullmatch(rf"(.+?)\s+(?:from |during |for )?\(?{WINDOW}\)?", text, re.I)
    if match:
        require(":h" not in band, "ambiguous tariff window")
        return match[1], band + _hours(match[2], match[3])
    return text, band


def _price(book, token, direction, band="", unit="", currency=None):
    require(direction in ("import", "export"), "missing tariff direction")
    text, band = _rate_band(token.value, band)
    match = NUMBER.fullmatch(_denomination(unit_value(token.part(text), unit).value))
    require(match, "invalid energy rate")
    units = currency.value + match[2] if currency and match[2].startswith("/") else match[2]
    price = re.fullmatch(r"([A-Z]{3})/(kWh|MWh|Wh)", units)
    require(price, "incompatible_units: require ISO currency per unit energy")
    require(not currency or currency.value == price[1], "conflicting invoice currency")
    value = scaled(match[1], {"Wh": "1000", "kWh": "1", "MWh": ".001"}[price[2]])
    require(value >= 0, "negative tariff not supported")
    commercial(book, cited(token, currency), "tariff", value, f"tariff:{direction}{band}:{price[1]}")


def _band(row):
    band = ""
    if "month" in row:
        month = row["month"][0].value
        if month.casefold() not in ("all", "annual"):
            require(month.isdecimal() and 1 <= int(month) <= 12, "invalid tariff month")
            band = f":m{int(month)}"
    if "start" in row or "end" in row:
        require("start" in row and "end" in row, "incomplete tariff hours")
        require("window" not in row, "ambiguous tariff window")
        band += _hours(row["start"][0].value, row["end"][0].value)
    elif "window" in row:
        band += _window(row["window"][0].value)
    return band


def rates(book, text):
    aliases = {"start hour": "start", "end hour": "end", "price": "rate", "energy rate": "rate",
               "unit rate": "rate", "unit price": "rate", "tou window": "window", "time window": "window",
               "start time": "start", "end time": "end", "from": "start", "to": "end",
               **RATES, **dict.fromkeys(PROJECT, "project")}
    prefix, body = table_parts(text)
    entries = tuple(clause(name, token) for name, token in labels(prefix))
    terms(book, entries, has_table=True)
    currency = one(entries, {"currency"})
    window = one(entries, {"time window", "tou window"})
    for row in table(text, aliases):
        token = next(iter(row.values()))[0]
        try:
            for field, default in (("currency", currency), ("window", window)):
                if default:
                    require(field not in row, "ambiguous tariff " + field)
                    row[field] = (default, "")
            require(row.keys() <= {"project", "direction", "rate", "import", "export", "start", "end", "month", "window", "currency"},
                    "unknown tariff column")
            require("project" not in row or row["project"][0].value == book.project, "project_scope_mismatch")
            band = _band(row)
            if "direction" in row:
                require("rate" in row and not row.keys() & {"import", "export"}, "ambiguous tariff direction")
                prices = [(row["direction"][0].key, row["rate"])]
            else:
                prices = [(name, row[name]) for name in ("import", "export") if name in row]
                require(prices and "rate" not in row, "missing tariff direction")
            for direction, (cell, unit) in prices:
                try:
                    require(cell.value, "missing tariff price")
                    evidence = cited(cell, *(value for value, unit in row.values()))
                    _price(book, evidence, direction, band, unit, row.get("currency", (None, ""))[0])
                except ValueError as error:
                    book.issue(cell, "commercial: " + str(error))
        except ValueError as error:
            book.issue(token, "commercial: " + str(error))


def _axis(entries):
    account = one(entries, ACCOUNT, required=True)
    period = one(entries, PERIOD, required=True)
    year = re.fullmatch(r"(?:calendar year )?([0-9]{4})(?:-01-01\s+(?:to|through|–|-)\s+\1-12-31)?", period.value, re.I)
    require(year and year[1] != "0000", "expected calendar year")
    return f"account={identifier(account.value)}|period={year[1]}", account, period


def _boundary(token):
    if re.fullmatch(r"(?:grid injection |grid export |revenue meter )?\(?e grid\)?(?: only| at (?:the )?revenue meter)?", token.key):
        return "E_Grid"
    if re.fullmatch(r"(?:inverter output )?\(?eoutinv\)?(?: only)?", token.key):
        return "EOutInv"
    raise ValueError("invalid settlement boundary")


def _deduction(token):
    if re.fullmatch(r"(?:(?:service and )?losses (?:are )?)?(?:already )?included|deduct nothing|no (?:further )?deductions?", token.key):
        return "included"
    if token.key in {"excluded", "not included", "external", "deduct external service", "deduct once each hour"}:
        return "deduct_external_service" if token.key == "deduct external service" else token.value
    raise ValueError("clarify settlement deductions and inclusions")


def terms(book, entries, *, has_table=False):
    entries = tuple(clause(name, token) for name, token in entries)
    validate_scope(entries, book.project)
    reject_unknown(book, entries, TERM_FIELDS, TITLES)
    currency = one(entries, {"currency"})
    window = one(entries, {"tou window", "time window"})
    if not has_table and not any(name in RATES for name, token in entries):
        totals = [token for name, token in entries if name in TOTALS]
        if totals:
            book.issue(totals[0], "commercial: supply directional unit rates, not bill totals")
    for name, token in entries:
        try:
            if name in RATES:
                band = _window(window.value) if window else ""
                _price(book, cited(token, window), RATES[name], band, currency=currency)
            if name in SETTLEMENT:
                axis, account, period = _axis(entries)
                value = _boundary(token) if name in BOUNDARY else _deduction(token)
                commercial(book, cited(token, account, period), SETTLEMENT[name], value, axis)
        except ValueError as error:
            book.issue(token, "commercial: " + str(error))


def _unique(group, field):
    facts = group.get(field, ())
    if len({fact.normalized for fact in facts}) == 1:
        return facts[0].normalized
    return None


def _cost_checks(axis, group, baseline, valuation):
    issued, expires = _unique(group, "issue_date"), _unique(group, "valid_until")
    if issued and expires and issued > expires:
        yield "commercial: invalid offer validity window for " + axis
    elif valuation and (issued and valuation < issued or expires and valuation > expires):
        yield "commercial: valuation outside offer validity for " + axis
    full, delta = _unique(group, "capital_cost"), _unique(group, "incremental_cost")
    original = _unique(baseline, "capital_cost")
    if None in (full, delta, original):
        return
    currency = _unique(group, "currency")
    if not currency or currency != _unique(baseline, "currency"):
        yield "commercial: different cost currencies for " + axis
    elif Decimal(str(full)) - Decimal(str(original)) != Decimal(str(delta)):
        proof = group["incremental_cost"][0]
        yield f"commercial: incremental cost mismatch for {axis} at {proof.source_id}:{proof.locator}"


def disputes(facts):
    groups = defaultdict(lambda: defaultdict(list))
    for fact in facts:
        if fact.model_column == "project" or fact.model_column.startswith("candidate="):
            groups[fact.model_column][fact.field].append(fact)
    common = groups["project"]
    reference = _unique(common, "reference_candidate")
    baseline = groups.get("candidate=" + reference, {}) if reference else {}
    for axis, group in groups.items():
        yield from _cost_checks(axis, group, baseline, _unique(common, "valuation_date"))
