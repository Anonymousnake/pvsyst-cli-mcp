"""Explicit offer and meter-price axes; economics and settlement belong to decision."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
import re

from ..domain import require
from .sheets import OPTION, PROJECT, PROVENANCE, column, fraction, identifier, labels, one, reject_unknown
from .sheets import table, table_parts, unit_value, validate_scope
from .tokens import NUMBER, cited, scaled


OFFER_NAMES = {
    "module": "module", "module model": "module", "panel model": "module", "inverter": "inverter",
    "inverter model": "inverter", "capital cost": "capital_cost", "capex": "capital_cost", "full cost": "capital_cost",
    "incremental cost": "incremental_cost", "delta cost": "incremental_cost", "delta capex": "incremental_cost",
    "annual opex": "annual_opex", "annual operating cost": "annual_opex", "opex": "annual_opex",
    "offer status": "offer_status", "status": "offer_status", "issue date": "issue_date", "issued": "issue_date",
    "valid until": "valid_until", "expiry": "valid_until", "currency": "currency", "degradation": "degradation",
    "reference option": "reference_candidate", "reference candidate": "reference_candidate",
    **dict.fromkeys(OPTION, "option"), **dict.fromkeys(PROJECT, "project"),
}
COSTS = {"capital_cost", "incremental_cost", "annual_opex"}
OFFER_TITLES = {"offer", "commercial offer", "signed offer", "price quotation", "quotation", "equipment offer"}
TITLES = {"settlement agreement", "owner settlement agreement", "signed owner settlement agreement",
          "signed owner settlement contract",
          "electricity tariff", "tariff schedule", "meter tariff", "energy prices", "tariff"}
RATES = {"export rate": "export", "export tariff": "export", "import rate": "import", "import tariff": "import"}
SETTLEMENT = {"settlement boundary": "settlement_boundary", "settlement deduction": "settlement_deduction"}


def commercial(book, token, field, value, axis="project"):
    if field in ("issue_date", "valid_until", "valuation_date"):
        require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) and date.fromisoformat(value).isoformat() == value,
                "expected ISO date")
    book.add(token, field, value, "declared", "commercial", book.project, axis)


def amount(token, annual, currency=None):
    match = NUMBER.fullmatch(token.value)
    require(match, "invalid monetary amount")
    unit = match[2] or currency or ""
    pattern = r"([A-Z]{3})/(?:year|yr|a)" if annual else r"([A-Z]{3})"
    parsed = re.fullmatch(pattern, unit)
    require(parsed and (not currency or currency == parsed[1]), "incompatible_units: specify currency and period")
    return scaled(match[1], "1"), parsed[1]


def _offer_item(book, field, token, unit, option, currency):
    axis = column(option)
    evidence = cited(token, option, currency)
    if field in COSTS:
        annual = field == "annual_opex"
        if annual and currency and not unit and NUMBER.fullmatch(token.value) and not NUMBER.fullmatch(token.value)[2]:
            require("annual" in token.locator.casefold(), "missing opex period")
            unit = currency.value + "/year"
        value, iso = amount(unit_value(token, unit), annual, currency.value if currency else None)
        if not currency:
            commercial(book, evidence, "currency", iso, axis)
    else:
        require(not unit or field == "degradation", "incompatible_units")
        if field in ("module", "inverter"):
            book.add(evidence, "equipment", token.value, "declared", field, book.project, axis)
            return
        if field == "reference_candidate":
            return
        value = token.key if field == "offer_status" else token.value
        if field == "degradation":
            value = fraction(unit_value(token, unit))
    commercial(book, evidence, field, value, axis)


def _offer_rows(book, text):
    prefix, body = table_parts(text)
    if body:
        defaults = OPTION | {"currency", "issue date", "valid until", "offer status", "reference option"}
        yield from table(text, OFFER_NAMES, book=book, titles=OFFER_TITLES, defaults=defaults)
        return
    entries = tuple(labels(prefix))
    validate_scope(entries, book.project)
    reject_unknown(book, entries, set(OFFER_NAMES), OFFER_TITLES)
    row = {}
    for name, token in entries:
        if name in OFFER_NAMES and name not in PROVENANCE:
            field = OFFER_NAMES[name]
            require(field not in row, "duplicate offer field at " + token.locator)
            row[field] = (token, "")
    yield row


def offers(book, text, reference):
    for row in _offer_rows(book, text):
        option = row.get("option", (None, ""))[0]
        currency = row.get("currency", (None, ""))[0]
        if currency and not currency.value:
            currency = None
        if "project" in row:
            require(row["project"][0].value == book.project, "project_scope_mismatch at " + row["project"][0].locator)
        base = row.get("reference_candidate", (None, ""))[0]
        if base and base.value != reference:
            book.issue(base, "commercial: offer reference differs from signed reference")
        for field, (token, unit) in row.items():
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
                book.issue(token, "commercial: " + str(error))


def _price(book, token, direction, band="", unit=""):
    require(direction in ("import", "export"), "missing tariff direction")
    match = NUMBER.fullmatch(unit_value(token, unit).value)
    require(match, "invalid energy rate")
    price = re.fullmatch(r"([A-Z]{3})/(kWh|MWh|Wh)", match[2])
    require(price, "incompatible_units: require ISO currency per unit energy")
    value = scaled(match[1], {"Wh": "1000", "kWh": "1", "MWh": ".001"}[price[2]])
    commercial(book, token, "tariff", value, f"tariff:{direction}{band}:{price[1]}")


def _band(row):
    band = ""
    if "month" in row:
        month = row["month"][0].value
        if month.casefold() not in ("all", "annual"):
            require(month.isdecimal() and 1 <= int(month) <= 12, "invalid tariff month")
            band = f":m{int(month)}"
    if "start" in row or "end" in row:
        require("start" in row and "end" in row, "incomplete tariff hours")
        hours = [row[name][0].value.removesuffix(":00") for name in ("start", "end")]
        require(all(hour.isdecimal() for hour in hours), "invalid tariff hours")
        start, end = map(int, hours)
        require(0 <= start < end <= 24, "invalid tariff window")
        band += f":h{start}-{end}"
    return band


def rates(book, text):
    aliases = {"start hour": "start", "end hour": "end", "price": "rate", "energy rate": "rate",
               **RATES, **dict.fromkeys(PROJECT, "project")}
    for row in table(text, aliases, book=book, titles=TITLES):
        token = next(iter(row.values()))[0]
        try:
            require(row.keys() <= {"project", "direction", "rate", "import", "export", "start", "end", "month"},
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
                    _price(book, cited(cell, *(value for value, unit in row.values())), direction, band, unit)
                except ValueError as error:
                    book.issue(cell, "commercial: " + str(error))
        except ValueError as error:
            book.issue(token, "commercial: " + str(error))


def terms(book, entries):
    allowed = set(SETTLEMENT) | set(RATES) | {"account", "period", "signed by", "issued by"}
    reject_unknown(book, entries, allowed, TITLES)
    for name, token in entries:
        try:
            if name in RATES:
                _price(book, token, RATES[name])
            if name in SETTLEMENT:
                account = one(entries, {"account"}, required=True)
                period = one(entries, {"period"}, required=True)
                require(re.fullmatch(r"[0-9]{4}", period.value), "expected calendar year")
                axis = f"account={identifier(account.value)}|period={period.value}"
                commercial(book, cited(token, account, period), SETTLEMENT[name], token.value, axis)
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
