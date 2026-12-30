"""Explicit offer and meter-price axes; economics and settlement belong to decision."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
import json
import re

from ..domain import require
from . import commercial as pricing, survey
from .sheets import OPTION, PROJECT, PROVENANCE, column, fraction, identifier, labels, one, reject_unknown
from .sheets import table, table_parts, unit_value, validate_scope
from .tokens import NUMBER, Token, cited, key, measurement, scaled


GEOMETRY = {field: survey.DIMENSIONS[field][1] for field in ("tilt_deg", "pitch_m", "elevation_m", "wiring_loss", "mismatch")}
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
    "quote id": "quote_id", "quote number": "quote_id", "quotation id": "quote_id", "offer id": "quote_id",
    "quotation number": "quote_id", "quote ref": "quote_id", "quote reference": "quote_id", "contract id": "quote_id",
    "effective date": "effective_date", "valid from": "effective_date", "effective from": "effective_date",
    "effective": "effective_date", "price effective date": "effective_date", "quote date": "issue_date",
    "quote status": "offer_status", "quotation status": "offer_status", "price status": "offer_status",
    "pricing status": "offer_status", "base option": "reference_candidate", "relative to": "reference_candidate",
    "cost reference": "reference_candidate", "reference option id": "reference_candidate", "baseline": "reference_candidate",
    "tariff escalation": "tariff_escalation", "annual tariff escalation": "tariff_escalation",
    "opex escalation": "opex_escalation", "annual opex escalation": "opex_escalation",
    "export limit": "export_limit", "export cap": "export_limit", "grid export limit": "export_limit",
    "proposed module model": "module", "proposed inverter model": "inverter", "option name": "option",
    **dict.fromkeys(survey.PLANES, "plane"), **dict.fromkeys(survey.SOUTH, "azimuth_deg"),
    **{label: field for field in GEOMETRY if field in survey.DIMENSIONS for label in survey.DIMENSIONS[field][0]},
    **dict.fromkeys(OPTION, "option"), **dict.fromkeys(PROJECT, "project"),
}
for prefix in ("whole plant", "total", "full", "plant", "whole system"):
    for label in ("capex", "capital cost", "upfront cost", "upfront"):
        OFFER_NAMES[f"{prefix} {label}"] = "capital_cost"
    for label in ("opex", "annual opex", "annual operating cost", "annual o&m"):
        OFFER_NAMES[f"{prefix} {label}"] = "annual_opex"
for prefix in ("incremental", "delta", "additional"):
    for label in ("upfront", "upfront cost", "capital cost", "capex", "cost"):
        OFFER_NAMES[f"{prefix} {label}"] = "incremental_cost"
    for label in ("opex", "annual opex", "annual operating cost", "annual o&m", "recurring cost", "yearly opex"):
        OFFER_NAMES[f"{prefix} {label}"] = "incremental_opex"
OFFER_NAMES.update({"upfront cost": "capital_cost", "annual o&m": "annual_opex", "opex delta": "incremental_opex",
                    "annual opex delta": "incremental_opex", "annual incremental opex": "incremental_opex",
                    "annual delta opex": "incremental_opex", "option id": "option", "alternative id": "option"})
COSTS = {"capital_cost", "incremental_cost", "annual_opex", "incremental_opex"}
DELTA_BASIS = {"incremental_cost": "capital_cost", "incremental_opex": "annual_opex"}
PRICE_ALTERNATIVES = {**DELTA_BASIS, **{whole: delta for delta, whole in DELTA_BASIS.items()}}
RETAINED = {"retained", "existing", "retained baseline", "existing baseline", "retain", "no purchase", "no new purchase"}
PERCENTAGES = {"degradation", "tariff_escalation", "opex_escalation"}
QUOTE_TERMS = {"currency", "quote_id", "issue_date", "effective_date", "valid_until", "offer_status"}
OFFER_TITLES = {"offer", "commercial offer", "signed offer", "price quotation", "quotation", "equipment offer",
                "offers", "commercial offers", "commercial options", "option offers", "quotations", "vendor offer",
                "commercial quotation", "price offer", "quote", "supplier offer", "option pricing", "quote register",
                "pricing schedule", "commercial register", "commercial schedule", "price schedule", "quotation register",
                "firm quotation", "supplier quotation", "vendor quotation", "commercial quote", "price register",
                "commercial terms", "price list", "quotation schedule", "binding quotation", "budgetary quotation"}
TITLES = {"settlement agreement", "owner settlement agreement", "signed owner settlement agreement",
          "signed owner settlement contract",
          "electricity tariff", "tariff schedule", "meter tariff", "energy prices", "tariff", "invoice",
          "electricity invoice", "utility invoice", "energy invoice", "electricity bill", "utility bill", "meter invoice",
          "settlement terms", "settlement contract", "settlement", "time of use tariff", "tou tariff", "invoice extract",
          "meter settlement", "energy tariff", "electricity rates", "settlement schedule", "energy settlement"}
RATES = {direction + suffix: direction for direction in ("import", "export")
         for suffix in ("", " rate", " tariff", " unit rate", " unit price", " price", " energy rate", " energy price",
                        " settlement rate", " kwh rate")}
RATES.update({"import debit": "import", "import charge": "import", "import debit rate": "import",
              "export credit": "export", "export credit rate": "export", "feed in tariff": "export",
              "energy import": "import", "energy export": "export", "import debit price": "import",
              "export credit price": "export"})
RATES.update({f"flat {label}": direction for label, direction in RATES.items()})
BOUNDARY = {"settlement boundary", "settlement channel", "meter boundary", "boundary", "settlement basis"}
DEDUCTION = {"settlement deduction", "settlement deductions", "deductions", "deduction", "deduction inclusion",
             "settlement inclusion", "inclusions", "inclusion", "settlement inclusions"}
SETTLEMENT = {**dict.fromkeys(BOUNDARY, "settlement_boundary"), **dict.fromkeys(DEDUCTION, "settlement_deduction")}
ACCOUNT = {"account", "account id", "account number", "settlement account", "meter account", "billing account",
           "exclusive account", "settlement account id"}
PERIOD = {"period", "calendar year", "billing period", "settlement period", "settlement year", "invoice period"}
TOTALS = {"total", "invoice total", "bill total", "total due", "amount due", "total amount", "subtotal", "tax",
          "total import", "total export", "import total", "export total", "total billed", "energy total"}
TERM_FIELDS = set(SETTLEMENT) | set(RATES) | ACCOUNT | PERIOD | TOTALS | {
    "signed by", "issued by", "invoice id", "invoice number", "invoice date", "currency", "tou window", "time window"}
HOUR = r"(\d{1,2}(?::\d\d)?)"
WINDOW = rf"{HOUR}(?:\s+inclusive)?\s*(?:-|–|—|to|until)\s*{HOUR}(?:\s+exclusive)?"
FLOW = r"(?:grid )?(imports?|exports?|imported energy|exported energy)"
PROSE_LABEL = re.compile("(" + "|".join(re.escape(label).replace(r"\ ", "[ -]")
                         for label in sorted((TERM_FIELDS | OFFER_NAMES.keys()) - PROVENANCE,
                                             key=lambda label: (-len(label), label))) + r")\s+(?:(?:is|of|at)\s+)?(.+)", re.I)
TERM_BREAK = re.compile(r"(?:,\s*(?:and |while )?|\s+(?:and|while|with)\s+)(?=(?:the )?(?:"
                        r"(?:flat |tou |time[ -]of[ -]use )?(?:grid )?(?:imports?|exports?|imported|exported)|"
                        r"credit exports?|charge imports?|settle|deduct|no (?:further |additional )?deductions?|"
                        r"(?:service and )?losses)\b)", re.I)


def settlement_title(token):
    return token.key in TITLES


def _directional_rate(text):
    if paid := re.fullmatch(r"pay (.+) for imports?", text, re.I):
        return "import", paid[1]
    prefix = re.fullmatch(rf"(?:from |during )?{WINDOW},?\s+(.+)", text, re.I)
    statement = prefix[3] if prefix else text
    passive = re.fullmatch(rf"{FLOW}\s+(?:(?:is|are|will be)\s+)?(credited|charged|priced|billed|paid|settled|costs?|earns?)"
                           r"\s+(?:at |for )?(.+)", statement, re.I)
    imperative = re.fullmatch(r"(credit|charge|price|pay for) (imports?|exports?) (?:at |for )?(.+)", statement, re.I)
    if passive:
        flow, verb, rate = passive.groups()
    elif imperative:
        verb, flow, rate = imperative.groups()
    else:
        return None
    direction = flow[:6].lower()
    reversed_verbs = {"export": {"charge", "charged", "billed", "cost", "costs"},
                      "import": {"credit", "credited", "paid", "pay for", "earn", "earns"}}
    if verb.lower() in reversed_verbs[direction]:
        return direction, text
    if prefix:
        rate = f"{prefix[1]}-{prefix[2]} {rate}"
    return direction, rate


def clause(name, token):
    if name.startswith(("tou ", "time of use ")):
        rate = re.sub(r"^(?:tou|time of use) ", "", name)
        if rate in RATES:
            return rate, token
    if name in TERM_FIELDS or not name and settlement_title(token):
        return name, token
    if name:
        band = re.fullmatch(rf"(.+?) {HOUR} {HOUR}", name)
        if band and band[1] in RATES:
            return band[1], cited(token.part(f"{band[2]}-{band[3]} {token.value}"), token)
        return name, token
    text = re.sub(r"^(?:the )?(?:(?:tou|time[ -]of[ -]use) (?=(?:import|export)\b))?", "", token.value, flags=re.I)
    if re.match(r"(?:module|panel) (?:width|length)\b", text, re.I):
        return name, token
    if match := re.fullmatch(r"(?:use |settle (?:on|at|using) |settlement (?:uses|is (?:on|at|based on)) )"
                             r"(E_Grid|EOutInv)(?: only)?(?: for settlement)?", text, re.I):
        return "settlement boundary", cited(token.part(match[1]), token)
    if match := re.fullmatch(r"(E_Grid|EOutInv) is (?:the )?settlement boundary", text, re.I):
        return "settlement boundary", cited(token.part(match[1]), token)
    if re.fullmatch(r"(?:service and )?losses (?:are )?(?:already )?included in (?:the )?(?:metered )?E_Grid", text, re.I):
        return "settlement deduction", cited(token.part("included"), token)
    if rate := _directional_rate(text):
        return rate[0], cited(token.part(rate[1]), token)
    if match := re.fullmatch(r"for (?:the )?(?:settlement )?account (.+)", text, re.I):
        return "account", cited(token.part(match[1]), token)
    if re.fullmatch(r"(?:(?:service and )?losses (?:are )?(?:already )?included|deduct nothing|no (?:further |additional )?deductions?|"
                    r"deduct (?:external )?service(?: once (?:each|per) hour)?)", text, re.I):
        return "settlement deduction", cited(token.part(text), token) if text != token.value else token
    if match := PROSE_LABEL.fullmatch(text):
        return key(match[1]), cited(token.part(match[2]), token)
    return name, token


def commercial(book, token, field, value, axis="project"):
    if field in ("issue_date", "valid_until", "valuation_date", "effective_date"):
        if re.fullmatch(r"\d{4}/\d{2}/\d{2}", value):
            value = value.replace("/", "-")
        require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) and date.fromisoformat(value).isoformat() == value,
                "expected ISO date")
    book.add(token, field, value, "declared", "commercial", book.project, axis)


def _denomination(text):
    text = re.sub(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?=\.\d+|\s|$)", lambda match: match[0].replace(",", ""), text)
    match = re.fullmatch(r"([A-Z]{3})\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+))(.*)", text)
    if match:
        text = f"{match[2]} {match[1]}{match[3]}"
    return re.sub(r"\s*(?:/|\bper\b)\s*", "/", text)


def amount(token, annual, currency=None):
    text = token.value
    if text.startswith("(") and text.endswith(")"):
        text = _denomination(text[1:-1].strip())
        require(not text.startswith(("+", "-")), "ambiguous amount sign")
        text = "-" + text
    match = NUMBER.fullmatch(_denomination(text))
    require(match, "invalid monetary amount")
    unit = match[2] or currency or ""
    if currency and unit.startswith("/"):
        unit = currency + unit
    if annual and re.fullmatch(r"[A-Z]{3}", unit) and re.search(r"(?:^|[ =|_-])(?:annual|yearly)[ _-]", token.locator, re.I):
        unit += "/year"
    pattern = r"([A-Z]{3})/(?:year|yr|a)" if annual else r"([A-Z]{3})"
    parsed = re.fullmatch(pattern, unit)
    require(parsed and (not currency or currency == parsed[1]), "incompatible_units: specify currency and period")
    return scaled(match[1], "1"), parsed[1]


def _offer_item(book, field, token, unit, option, currency, context):
    axis = column(option)
    evidence = cited(token, option, *(basis for basis in context if basis is not token))
    if field in COSTS:
        annual = field in {"annual_opex", "incremental_opex"}
        value, iso = amount(unit_value(token.part(_denomination(token.value)), unit), annual, currency.value if currency else None)
        if not currency:
            commercial(book, evidence, "currency", iso, axis)
    else:
        require(not unit or field in PERCENTAGES, "incompatible_units")
        if field in ("module", "inverter"):
            require(token.key not in {"none", "unknown", "tbd", "n/a"}, "missing equipment model")
            book.add(cited(token, option), "equipment", token.value, "declared", field, book.project, axis)
            return
        value = token.key if field == "offer_status" else token.value
        if field == "offer_status":
            if value in {"binding", "firm and binding", "binding offer", "firm offer", "firm quote", "fixed and firm",
                         "firm quotation", "binding quotation"}:
                value = "firm"
            elif value in {"indicative only", "estimate", "budgetary", "non binding", "nonbinding", "provisional", "budgetary quotation"}:
                value = "indicative"
        if field == "quote_id":
            require(token.key not in {"unknown", "none", "tbd", "n/a"} and re.fullmatch(r"[\w][\w./-]*", value),
                    "expected one quote identifier")
        if field in PERCENTAGES:
            value = fraction(unit_value(token, unit))
    commercial(book, evidence, field, value, axis)


def _offer_rows(book, text):
    prefix, body = table_parts(text)
    if body:
        defaults = {name for name, field in OFFER_NAMES.items() if field in QUOTE_TERMS | PERCENTAGES | {
            "option", "reference_candidate", "plane"}}
        entries = tuple(labels(prefix))
        for row in table(text, OFFER_NAMES, book=book, titles=OFFER_TITLES, defaults=defaults):
            yield _title_status(row, entries)
        return
    entries = tuple(clause(name, token) for name, token in labels(prefix))
    validate_scope([(name, token) for name, token in entries if name not in OFFER_NAMES or name in PROJECT], book.project)
    reject_unknown(book, entries, set(OFFER_NAMES), OFFER_TITLES)
    row, defaults = {}, {}
    for name, token in entries:
        if name in OFFER_NAMES and name not in PROJECT:
            field = OFFER_NAMES[name]
            if field == "option":
                if field in row:
                    yield _title_status(row, entries)
                    row = defaults.copy()
                else:
                    defaults = row.copy()
            require(field not in row, "duplicate offer field at " + token.locator)
            row[field] = (token, "")
    yield _title_status(row, entries)


def _title_status(row, entries):
    titles = {"firm quotation": "firm", "binding quotation": "firm", "budgetary quotation": "indicative"}
    for name, token in entries:
        if not name and token.key in titles:
            status = titles[token.key]
            if "offer_status" in row:
                stated = row["offer_status"][0].key
                allowed = {"firm", "binding", "firm and binding"} if status == "firm" else {"indicative", "budgetary"}
                if stated and stated not in RETAINED:
                    require(stated in allowed, "commercial: contradictory quotation status at " + token.locator)
            else:
                row["offer_status"] = (token, "")
    return row


def _replacements(facts):
    options = {(fact.source_id, fact.revision, fact.applicability, fact.normalized) for fact in facts if fact.field == "candidate"}
    pattern = re.compile(r"(?:(?:authori[sz]ed|permitted|approved) changes\s*[:=]\s*)?([\w.-]+) replaces common (geometry|equipment|register|plane origin)\.?", re.I)
    for fact in facts:
        if fact.field != "authorization":
            continue
        for text in fact.normalized.splitlines():
            replacement = re.fullmatch(r"for ([\w.-]+) replace (?:the )?inverter with ([\w.-]+?)\.?", text, re.I)
            if replacement and (fact.source_id, fact.revision, fact.applicability, replacement[1]) in options:
                axis = "candidate=" + replacement[1]
                models = {item.normalized for item in facts if item.field == "equipment" and item.scope == "inverter"
                          and item.model_column == axis}
                if models == {replacement[2]}:
                    yield axis, "equipment", fact
                continue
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
    facts = tuple(facts)
    permissions = {(axis, field) for axis, field, proof in _replacements(facts)}
    scoped = {(fact.model_column, fact.applicability): fact.normalized for fact in survey.overrides(facts)}
    for axis, plane in scoped:
        if (axis, "geometry") not in permissions:
            for fact in facts:
                if fact.field == "geometry" and fact.model_column == axis:
                    common = {item.normalized for item in facts if item.field == "geometry"
                              and item.model_column == "project" and item.applicability == fact.applicability}
                    require(fact.normalized in common or scoped.get((axis, fact.applicability)) == fact.normalized,
                            "unapproved geometry outside signed plane scope at " + fact.locator)
            permissions.add((axis, "geometry"))
    yield from sorted(permissions)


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
        if any(fact.field == "authorization" and fact.applicability == book.project for fact in facts):
            proofs.extend(fact for fact in survey.overrides(facts) if fact.model_column == axis
                          and fact.applicability == base.applicability and fact.normalized == normalized)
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
    if base and base.value and base.value != reference:
        book.issue(base, "commercial: offer reference differs from signed reference for " + column(option))
    currency = row.get("currency", (None, ""))[0]
    return option, base, currency if currency and currency.value else None


def _objective(facts):
    values = {fact.normalized for fact in facts if fact.field == "objective" and fact.condition == "approved"}
    return next(iter(values)) if len(values) == 1 else None


def _delta_context(field, row, reference, base, facts):
    signed = [fact for fact in facts if fact.field == "reference_candidate"]
    explicit = base and base.value
    whole = row.get(DELTA_BASIS[field])
    paired = explicit and whole and whole[0].value
    require(reference and (signed or paired), "signed cost reference required")
    require(not explicit or explicit == reference, "offer reference differs from signed reference")
    require(all(fact.normalized == reference for fact in signed), "conflicting signed cost reference")
    return tuple(_reference(fact) for fact in sorted(signed, key=lambda fact: fact.fact_id))


def _retained(row, option, reference, base):
    if not option or option.value != reference or base and base.value and base.value != reference:
        return False
    status = row["offer_status"][0].key if "offer_status" in row else ""
    if status and status not in RETAINED:
        return False
    prices = {field: token.value for field, (token, unit) in row.items() if field in COSTS and token.value}
    for field in {"incremental_cost", "incremental_opex", "capital_cost"} & prices.keys():
        match = NUMBER.fullmatch(_denomination(prices[field]))
        if not match or not re.fullmatch(r"[+-]?(?:0+(?:\.0*)?|\.0+)", match[1]):
            return False
    deltas = DELTA_BASIS.keys() & row.keys()
    return status in RETAINED or "capital_cost" in prices or bool(deltas and deltas <= prices.keys())


def _missing_offer(book, field, token, row, option, retained, physical):
    if field in ("module", "inverter"):
        book.issue(token, "missing equipment for " + column(option))
        return
    if physical and field in COSTS | QUOTE_TERMS | PERCENTAGES:
        return
    if retained and field in COSTS | QUOTE_TERMS:
        return
    if field in COSTS:
        alternative = row.get(PRICE_ALTERNATIVES[field])
        if alternative and alternative[0].value:
            return
    book.issue(token, f"commercial: missing_value {field} for {column(option)}")


def _physical_quote(book, row, option):
    terms = [token for field, (token, unit) in row.items() if field in COSTS | QUOTE_TERMS - {"currency"}]
    if terms and not any(token.value for token in terms):
        book.issue(terms[0], "commercial: no quotation supplied for " + column(option))


def _owner_terms(book, facts):
    return tuple({fact.fact_id: fact for fact in (*facts, *book.facts) if fact.scope == "project" and
                  fact.applicability == book.project and fact.model_column in ("project", fact.field) and
                  fact.condition == "approved" and fact.field in {"reference_candidate", "objective"}}.values())


def offers(book, text, reference, *, facts=()):
    facts = tuple(facts)
    owner = _owner_terms(book, facts)
    signed = {fact.normalized for fact in owner if fact.field == "reference_candidate"}
    signed_reference = next(iter(signed)) if len(signed) == 1 else None
    if reference is None:
        reference = signed_reference
    physical = _objective(owner) == "E_Grid"
    for row in _offer_rows(book, text):
        option, base, currency = _axes(book, row, reference)
        _physical(book, row, facts, option)
        retained = reference == signed_reference and _retained(row, option, signed_reference, base)
        if physical and not retained:
            _physical_quote(book, row, option)
        context = tuple(token for field, (token, unit) in row.items() if field in QUOTE_TERMS | {"reference_candidate"})
        for field, (token, unit) in row.items():
            if field in PHYSICAL | {"option", "project", "reference_candidate"}:
                continue
            if field not in OFFER_NAMES.values():
                book.issue(token, "unknown_offer_column: " + field)
                continue
            if not token.value:
                _missing_offer(book, field, token, row, option, retained, physical)
                continue
            if retained and field == "offer_status":
                continue
            try:
                evidence = context
                if field in DELTA_BASIS:
                    evidence += _delta_context(field, row, reference, base, owner)
                _offer_item(book, field, token, unit, option, currency, evidence)
            except ValueError as error:
                prefix = "" if field in {"module", "inverter"} else "commercial: "
                book.issue(token, f"{prefix}{error} for {column(option)}")


def _hours(start, end):
    hours = [value.removesuffix(":00") for value in (start, end)]
    require(all(hour.isdecimal() for hour in hours), "invalid tariff hours")
    first, last = map(int, hours)
    require(0 <= first < last <= 24, "invalid tariff window")
    return f":h{first}-{last}"


def _intervals(text):
    text = re.sub(rf"between {HOUR} and {HOUR}", r"\1-\2", text, flags=re.I)
    return re.sub(rf"\[\s*{HOUR}\s*,\s*{HOUR}\s*\)", r"\1-\2", text)


def _window(text):
    match = re.fullmatch(WINDOW, _intervals(text), re.I)
    require(match, "invalid tariff window")
    return _hours(*match.groups())


def _rate_band(text, band):
    text = _intervals(text)
    match = re.fullmatch(rf"(?:from |during )?{WINDOW}\s*[:=,]?\s+(?:at )?(.+)", text, re.I)
    if match:
        require(":h" not in band, "ambiguous tariff window")
        return match[3], band + _hours(match[1], match[2])
    match = re.fullmatch(rf"(.+?)\s+(?:from |during |for )?{WINDOW}", text, re.I)
    if not match:
        match = re.fullmatch(rf"(.+?)\s+\({WINDOW}\)", text, re.I)
    if match:
        require(":h" not in band, "ambiguous tariff window")
        return match[1], band + _hours(match[2], match[3])
    flat = re.fullmatch(r"(?:(?:a )?flat(?: rate)?(?: of)? |all hours[: ]+)(.+)|(.+?) (?:flat|(?:for )?all hours|at all times)", text, re.I)
    if flat:
        require(":h" not in band, "flat rate with tariff window")
        text = flat[1] or flat[2]
    return text, band


def _price(book, token, direction, band="", unit="", currency=None):
    require(direction in ("import", "export"), "missing tariff direction")
    text, band = _rate_band(token.value, band)
    match = NUMBER.fullmatch(_denomination(unit_value(token.part(text), unit).value))
    require(match, "invalid energy rate")
    value, iso = pricing.energy_price(match[1], match[2], currency.value if currency else None)
    commercial(book, cited(token, currency), "tariff", value, f"tariff:{direction}{band}:{iso}")


def _band(row):
    band = ""
    for field, (token, unit) in row.items():
        if field in ("import", "export", "rate"):
            continue
        allowed = {"start": {"h", "inclusive"}, "end": {"h", "exclusive"}}
        require(not unit or unit.casefold() in allowed.get(field, set()), "ambiguous tariff endpoint or axis unit at " + token.locator)
    if "month" in row:
        month = row["month"][0].value
        if month.casefold() not in ("all", "annual"):
            require(month.isdecimal() and 1 <= int(month) <= 12, "invalid tariff month")
            band = f":m{int(month)}"
    if "start" in row or "end" in row:
        require("start" in row and "end" in row, "incomplete tariff hours")
        require("window" not in row, "ambiguous tariff window")
        start, end = row["start"][0].value, row["end"][0].value
        band += _hours(start, end)
    elif "window" in row:
        window = row["window"][0]
        if window.key not in ("flat", "all", "all hours"):
            band += _window(window.value)
    return band


def rates(book, text):
    aliases = {"start hour": "start", "end hour": "end", "price": "rate", "energy rate": "rate",
               "unit rate": "rate", "unit price": "rate", "tou window": "window", "time window": "window",
               "start time": "start", "end time": "end", "from": "start", "to": "end",
               "start inclusive": "start", "end exclusive": "end", "from inclusive": "start", "to exclusive": "end",
               "interval": "window", "hours": "window", "flow": "direction", "meter direction": "direction",
               **RATES, **dict.fromkeys(PROJECT, "project")}
    prefix, body = table_parts(text)
    entries = tuple(labels(prefix))
    terms(book, entries, has_table=bool(body))
    if not body:
        return
    entries = tuple(_term_entries(entries))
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
                prices = [(RATES.get(row["direction"][0].key), row["rate"])]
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


def _deduction(token):
    if token.key in {"excluded", "not included", "external", "deduct once each hour"}:
        return token.value
    return pricing.deduction(token.key)


def _prose_rates(book, name, token, currency, window):
    band = _window(window.value) if window else ""
    parts = re.split(r",\s+(?=(?:from\s+)?\d{1,2}(?::\d\d)?\s*(?:[-–—]|to\b))", token.value, flags=re.I)
    remainder = re.fullmatch(r"(.+?)(?:,\s*|\s+and\s+)(?:otherwise|(?:at |for )?all other hours)\s*[:=]?\s*(.+)",
                             parts[-1], re.I)
    if remainder:
        parts[-1] = remainder[1]
    windows = []
    for part in parts:
        price, interval = _rate_band(part, band)
        require(not name.startswith("flat ") or not interval, "flat rate with tariff window")
        if remainder:
            require(interval and not window, "specify tariff windows before remaining hours")
            windows.append(tuple(map(int, interval.removeprefix(":h").split("-"))))
        _price(book, cited(token.part(price), token, window), RATES[name], interval, currency=currency)
    if not remainder:
        return
    cursor = 0
    require(sum(end - start for start, end in windows) < 24, "no remaining tariff hours")
    for start, end in sorted(windows) + [(24, 24)]:
        require(cursor <= start, "overlapping tariff windows")
        if cursor < start:
            rate = cited(token.part(remainder[2]), token)
            _price(book, rate, RATES[name], f":h{cursor}-{start}", currency=currency)
        cursor = end


def _term_entries(entries):
    for name, token in entries:
        account = re.fullmatch(r"(?:we )?settle account ([\w.-]+) for (\d{4}) at (?:the )?(E_Grid|EOutInv) settlement boundary", token.value, re.I)
        if not name and account:
            for field, value in zip(("account", "period", "settlement boundary"), account.groups()):
                yield field, cited(token.part(value), token)
            continue
        if not name and re.fullmatch(r"(?:these )?flat rates apply (?:at )?every hour(?:, including weekends)?", token.value, re.I):
            yield "flat coverage", token
            continue
        if not name and re.match(rf"(?:from |during )?{WINDOW},?\s+", token.value, re.I):
            name, token = clause(name, token)
        split = not name or name in TERM_FIELDS
        if re.match(r"(?:the )?service and losses\b", token.value, re.I):
            split = False
        parts = TERM_BREAK.split(token.value) if split else [token.value]
        for index, part in enumerate(parts):
            value = cited(token.part(part), token) if len(parts) > 1 else token
            field, value = clause(name if not index else "", value)
            if field in ACCOUNT and (scope := re.fullmatch(r"([\w.-]+)(?:,? (?:for|in|during) |, )"
                                                          r"(?:the )?(?:calendar year |year )?(\d{4})", value.value, re.I)):
                yield field, cited(value.part(scope[1]), value)
                yield "period", cited(value.part(scope[2]), value)
            else:
                yield field, value


def terms(book, entries, *, has_table=False):
    entries = tuple(_term_entries(entries))
    validate_scope(entries, book.project)
    reject_unknown(book, entries, TERM_FIELDS | {"flat coverage"}, TITLES)
    currency = one(entries, {"currency"})
    window = one(entries, {"tou window", "time window"})
    if not has_table and not any(name in RATES for name, token in entries):
        totals = [token for name, token in entries if name in TOTALS]
        if totals:
            book.issue(totals[0], "commercial: supply directional unit rates, not bill totals")
    for name, token in entries:
        try:
            if name in RATES:
                _prose_rates(book, name, token, currency, window)
            if name in SETTLEMENT:
                axis, account, period = _axis(entries)
                value = pricing.boundary(token.key) if name in BOUNDARY else _deduction(token)
                commercial(book, cited(token, account, period), SETTLEMENT[name], value, axis)
        except ValueError as error:
            book.issue(token, "commercial: " + str(error))


def _unique(group, field):
    facts = group.get(field, ())
    if len({fact.normalized for fact in facts}) == 1:
        return facts[0].normalized
    return None


def _locations(facts):
    return ", ".join(sorted({f"{fact.source_id}:{fact.revision}:{fact.locator}" for fact in facts}))


def _validity(axis, group, valuation):
    issued, effective, expires = (_unique(group, field) for field in ("issue_date", "effective_date", "valid_until"))
    start = max(issued or "", effective or "")
    dates = [fact for field in ("issue_date", "effective_date", "valid_until") for fact in group.get(field, ())]
    if expires and start > expires:
        yield f"commercial: invalid offer validity window for {axis} at " + _locations(dates)
    elif valuation and (valuation < start or expires and valuation > expires):
        yield f"commercial: valuation outside offer validity for {axis} at " + _locations(dates)


def _quote_checks(axis, group, valuation, objective):
    sources = defaultdict(set)
    for field in sorted(QUOTE_TERMS | COSTS | PERCENTAGES):
        if group.get(field) and _unique(group, field) is None:
            yield f"commercial: conflicting {field} for {axis} at " + _locations(group[field])
        if field in COSTS | (QUOTE_TERMS - {"currency"}):
            for fact in group.get(field, ()):
                sources[fact.source_id, fact.revision].add(field)
    if len(sources) > 1 and any("quote_id" not in fields for fields in sources.values()):
        yield f"commercial: identify matching quote across sources for {axis}: " + ", ".join(
            f"{name}:{revision}" for name, revision in sorted(sources))
    yield from _validity(axis, group, valuation)
    status = _unique(group, "offer_status")
    if objective != "E_Grid" and status and status != "firm":
        yield f"commercial: {status} offer for {axis} at " + _locations(group["offer_status"])


def _cost_checks(axis, group, baseline, valuation, objective):
    yield from _quote_checks(axis, group, valuation, objective)
    currency, original_currency = _unique(group, "currency"), _unique(baseline, "currency")
    if currency and original_currency and currency != original_currency and COSTS & group.keys():
        yield f"commercial: different cost currencies for {axis} at " + _locations(group["currency"] + baseline["currency"])
        return
    for whole, increment, label in (("capital_cost", "incremental_cost", "cost"), ("annual_opex", "incremental_opex", "opex")):
        full, delta, original = _unique(group, whole), _unique(group, increment), _unique(baseline, whole)
        if delta is None:
            continue
        if group is baseline and delta != 0:
            yield f"commercial: nonzero reference incremental {label} for {axis} at " + _locations(group[increment])
        elif full is not None and original is not None:
            if not currency or not original_currency:
                yield "commercial: specify cost currencies for " + axis
            elif Decimal(str(full)) - Decimal(str(original)) != Decimal(str(delta)):
                sources = group[increment] + group[whole] + baseline[whole]
                yield f"commercial: incremental {label} mismatch for {axis} at " + _locations(sources)


def _window_disputes(rows, annual):
    affected = defaultdict(list)
    for month in range(1, 13):
        windows = {(start, end, fact.normalized) for period, start, end, iso, fact in rows
                   if period is None or int(period) == month}
        cursor = 0 if annual else None
        for start, end, value in sorted(windows):
            if cursor is not None and start != cursor:
                affected["overlapping" if start < cursor else "incomplete"].append(month)
                break
            cursor = end
        else:
            if annual and cursor != 24:
                affected["incomplete"].append(month)
    return affected


def _tariff_checks(facts, objective):
    prices = defaultdict(list)
    for fact in facts:
        if fact.field != "tariff":
            continue
        match = re.fullmatch(r"tariff:(import|export)(?::m(\d+))?(?::h(\d+)-(\d+))?:([A-Z]{3})", fact.model_column)
        if match:
            prices[match[1]].append((match[2], int(match[3] or 0), int(match[4] or 24), match[5], fact))
    currencies = {iso for rows in prices.values() for month, start, end, iso, fact in rows}
    if len(currencies) > 1:
        yield "commercial: conflicting tariff currencies at " + _locations(row[-1] for rows in prices.values() for row in rows)
    for direction, rows in sorted(prices.items()):
        annual = objective in {"year1_revenue", "incremental_npv"} or any(row[0] is None for row in rows)
        for error, months in _window_disputes(rows, annual).items():
            yield f"commercial: {error} {direction} tariff hours in months {months} at " + _locations(row[-1] for row in rows)


def _project_disputes(facts):
    objective = _objective(facts)
    yield from _tariff_checks(facts, objective)
    groups = defaultdict(lambda: defaultdict(list))
    for fact in facts:
        if fact.model_column == "project" or fact.model_column.startswith("candidate="):
            groups[fact.model_column][fact.field].append(fact)
    common = groups["project"]
    reference = _unique(common, "reference_candidate")
    baseline = groups.get("candidate=" + reference, {}) if reference else {}
    for axis, group in sorted(groups.items()):
        yield from _cost_checks(axis, group, baseline, _unique(common, "valuation_date"), objective)


def disputes(facts):
    projects = defaultdict(list)
    for fact in facts:
        if fact.scope in {"commercial", "project"}:
            projects[fact.applicability].append(fact)
    for project in sorted(projects):
        yield from _project_disputes(projects[project])
