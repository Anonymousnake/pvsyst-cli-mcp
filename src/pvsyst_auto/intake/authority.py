"""Recognize operative owner and grid instruments without conferring authority on proposals."""

import re

from ..domain import require
from .offers import amount, commercial
from .sheets import PROJECT, REVISION, column, fraction, identifier, one, reject_unknown
from .tokens import NUMBER, Token, cited, measurement, scaled


OWNER = {"owner instruction", "owner instructions", "owner mandate", "owner letter", "owner authorization",
         "owner approval", "owner directive", "owner change order", "owner study mandate"}
UTILITY = {"utility permit", "grid permit", "connection permit", "interconnection approval", "grid approval",
           "utility approval", "interconnection permit", "grid connection approval"}
SIGNATURE = {"signed by", "issued by", "signature", "owner signature"}
DETAILS = SIGNATURE | {"issued on", "signed on", "instrument id", "permit id", "mandate id", "supersedes"}
PRIMARY = {"instruction", "instructions", "mandate", "authorization", "owner instruction"}
ACTION = PRIMARY | {"authorized action", "authorized changes", "authorised changes", "permitted changes", "approved changes"}
INSTRUCTION = ACTION | {"change", "retain", "locked", "locks", "locked fields", "immutable", "prohibitions",
                        "prohibited", "parent", "parent id", "immutable items", "restrictions"}
OPTIONS = {"options", "candidates", "authorized options", "approved options", "alternatives", "option", "candidate"}
STARTS = {"start limit", "maximum starts", "max starts", "allowed starts", "native starts", "start budget"}
REFERENCE = {"reference candidate", "reference option", "baseline option", "reference"}
STUDY_ONLY = {"study only authority", "study only planes", "sensitivity only planes"}
ZERO = {"zero loss comparison basis", "independent comparison basis"}
OBJECTIVES = {"e grid": "E_Grid", "grid energy": "E_Grid", "annual grid energy": "E_Grid",
              "year1 revenue": "year1_revenue", "year 1 revenue": "year1_revenue", "first year revenue": "year1_revenue",
              "incremental npv": "incremental_npv"}
FINANCE = {"valuation date": "valuation_date", "discount rate": "discount_rate", "study years": "study_years",
           "study horizon": "study_years", "degradation": "degradation"}
APPROVAL = {"approved ac capacity", "approved capacity", "plant ac approval", "approved plant ac capacity",
            "permitted ac capacity", "ac capacity approval"}
INJECTION = {"export limit", "export cap", "active injection limit", "revenue meter export limit",
             "grid export limit", "maximum export", "approved export limit", "active export limit",
             "export limit at revenue meter", "active injection at revenue meter", "meter export limit"}
OTHER_GRID = {"controller setting", "controller setpoint", "apparent power", "apparent power limit"}


def titles(roles):
    return {prefix + role for prefix in ("", "signed ", "issued ", "formally issued ") for role in roles}


def _proof(entries, roles):
    project = one(entries, PROJECT, required=True)
    heads = [token for name, token in entries if not name and token.key in titles(roles)]
    require(len(heads) == 1, "identify the issuing instrument")
    signature = one(entries, SIGNATURE)
    if signature:
        require(signature.key not in {"unsigned", "no", "pending", "draft", "none", "n/a"}, "missing signature")
    require(signature or heads[0].key not in roles, "unsigned instrument: provide signed or issued evidence")
    require(not any(re.search(r"\b(?:draft|unsigned|not issued|not signed|revoked)\b", token.value, re.I)
                    for name, token in entries), "unissued or revoked instrument")
    return cited(heads[0], project, signature, *(token for name, token in entries if name in (DETAILS | REVISION) - SIGNATURE))


def permit(book, entries):
    reject_unknown(book, entries, DETAILS | APPROVAL | INJECTION | OTHER_GRID, titles(UTILITY))
    proof = _proof(entries, UTILITY)
    for name, token in entries:
        if name not in APPROVAL | INJECTION:
            continue
        field = "approved_capacity" if name in APPROVAL else "export_limit"
        try:
            value = measurement(field, token.value, ())
            book.add(cited(token, proof), field, value, "approved", "project", book.project, "project")
        except ValueError as error:
            book.issue(token, str(error) + ": supply active power in W, kW or MW")


def corrections(permits):
    instruments = {}
    for book, entries in permits:
        identity = one(entries, {"permit id", "instrument id"})
        if identity:
            instruments.setdefault((identity.value, book.source.revision), []).append(book)
    replaced = {}
    for book, entries in permits:
        previous = one(entries, {"supersedes"})
        if not previous:
            continue
        match = re.fullmatch(r"([\w.-]+)\s+(?:revision|rev)\s+([\w.-]+)", previous.value, re.I)
        targets = instruments.get(match.groups() if match else None, [])
        require(len(targets) == 1 and book not in targets,
                "ambiguous superseded permit at " + book.source.source_id + ":" + previous.locator)
        target, = targets
        require(target not in replaced, "competing grid corrections")
        replaced[target] = (book, {fact.field for fact in book.facts})
    for target in replaced:
        seen = set()
        while target in replaced:
            require(target not in seen, "circular grid corrections")
            seen.add(target)
            target = replaced[target][0]
    for target, (replacement, fields) in replaced.items():
        target.facts[:] = [fact for fact in target.facts if fact.field not in fields]


def _count(token, suffix):
    match = re.fullmatch(r"(\d+)(?:\s+" + suffix + r")?", token.value, re.I)
    require(match, "expected integer " + suffix)
    return int(match[1])


def _tolerance(book, token, objective):
    if objective == "E_Grid":
        match = NUMBER.fullmatch(token.value)
        require(match and match[2] in ("kWh", "MWh"), "expected energy tolerance")
        return scaled(match[1], "1000" if match[2] == "MWh" else "1")
    require(objective, "objective required for tolerance")
    value, currency = amount(token, False)
    commercial(book, token, "currency", currency)
    return value


def _term(book, name, token, objective):
    if name in STARTS:
        return "start_limit", _count(token, "starts?")
    if name in REFERENCE:
        return "reference_candidate", identifier(token.value)
    if name in ZERO:
        return "zero_loss_comparison_basis", token.value
    if name == "objective":
        require(objective, "unknown objective")
        return "objective", objective
    if name == "relative tolerance":
        return "relative_tolerance", fraction(token)
    if name == "absolute tolerance":
        return "absolute_tolerance", _tolerance(book, token, objective)
    if name in FINANCE:
        field = FINANCE[name]
        value = token.value
        if field == "study_years":
            value = _count(token, "years?")
        elif field != "valuation_date":
            value = fraction(token)
        commercial(book, token, field, value)
    return None


def _subjects(book, name, token):
    for index, item in enumerate(re.split(r"\s*[,;|]\s*|\s+and\s+", token.value)):
        subject = identifier(item)
        part = Token(item, token.locator + f" | item:{index + 1}")
        if name in OPTIONS:
            book.add(part, "candidate", subject, "approved", "project", book.project, column(part))
        else:
            book.add(part, "study_only_authority", token.value, "study_only", "plane", subject, "project")


def owner(book, entries, text):
    allowed = (DETAILS | INSTRUCTION | OPTIONS | STARTS | REFERENCE | STUDY_ONLY | ZERO | set(FINANCE)
               | {"objective", "relative tolerance", "absolute tolerance"}) - {"supersedes"}
    reject_unknown(book, entries, allowed, titles(OWNER))
    proof = _proof(entries, OWNER)
    lines = (line.strip() for line in text.splitlines() if line.strip())
    clauses = [(token, token.value if name in PRIMARY else line)
               for (name, token), line in zip(entries, lines, strict=True) if name in INSTRUCTION]
    if any(name in ACTION for name, token in entries):
        operative = "\n".join(line for token, line in clauses)
        evidence = cited(clauses[0][0].part(operative), proof, *(token for token, line in clauses[1:]))
        book.add(evidence, "authorization", operative, "approved", "project", book.project, "project")
    elif not any(name in ZERO | STUDY_ONLY for name, token in entries):
        book.issue(proof, "missing operative owner instruction")
    objective = one(entries, {"objective"})
    for name, token in entries:
        evidence = cited(token, proof)
        try:
            if name in OPTIONS | STUDY_ONLY:
                _subjects(book, name, evidence)
            elif term := _term(book, name, evidence, OBJECTIVES.get(objective.key) if objective else None):
                book.add(evidence, *term, "approved", "project", book.project, "project")
        except ValueError as error:
            book.issue(token, ("commercial: " if name in FINANCE else "") + str(error))


def replacements(facts):
    options = {(fact.source_id, fact.normalized) for fact in facts if fact.field == "candidate"}
    pattern = re.compile(r"(?:authorized changes:\s*)?([\w.-]+) replaces common (geometry|equipment|register|plane origin)\.?", re.I)
    for fact in facts:
        if fact.field != "authorization":
            continue
        for clause in fact.normalized.splitlines():
            match = pattern.fullmatch(clause)
            if match and (fact.source_id, match[1]) in options:
                yield "candidate=" + match[1], match[2].lower().replace(" ", "_")


def disputes(facts, overrides):
    common = {}
    for fact in facts:
        if fact.model_column == "project" and fact.field in {"equipment", "geometry", "plane_origin", "roof_section"}:
            common.setdefault(fact.context[:-1], set()).add(fact.normalized)
    for fact in facts:
        shared = common.get(fact.context[:-1])
        if not shared or not fact.model_column.startswith("candidate="):
            continue
        if shared != {fact.normalized} and (fact.model_column, fact.field) not in overrides:
            yield f"competing common and {fact.model_column} {fact.field} at {fact.source_id}:{fact.locator}"
    for field in ("approved_capacity", "export_limit"):
        approvals = [fact for fact in facts if fact.field == field and fact.model_column == "project"]
        if len({fact.normalized for fact in approvals}) > 1:
            yield "conflicting grid approvals for " + field + ": " + ", ".join(fact.source_id for fact in approvals)
