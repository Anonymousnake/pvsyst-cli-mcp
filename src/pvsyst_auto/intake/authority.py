"""Recognize operative owner and grid instruments without conferring authority on proposals."""

from datetime import date
import re

from ..domain import require
from .offers import amount, commercial, replacements
from .sheets import PROJECT, REVISION, column, fraction, identifier, one, reject_unknown, validate_scope
from .tokens import NUMBER, Token, cited, key, measurement, scaled


OWNER = {"owner instruction", "owner instructions", "owner mandate", "owner letter", "owner authorization",
         "owner approval", "owner directive", "owner change order", "owner study mandate", "owner authorisation",
         "owner comparison mandate", "owner study authorization", "owner study instructions", "owner brief"}
UTILITY = {"utility permit", "grid permit", "connection permit", "interconnection approval", "grid approval",
           "utility approval", "interconnection permit", "grid connection approval", "grid connection permit",
           "utility connection permit", "grid permit correction", "utility permit correction", "connection approval"}
SIGNATURE = {"signed by", "issued by", "signature", "owner signature", "signatory"}
STATUS = {"status", "signature status", "approval status", "signed", "issued"}
ISSUE_DATES = {"issued on", "issued date", "issue date", "date issued", "date of issue"}
SIGN_DATES = {"signed on", "signed date", "signature date", "date signed", "date of signature"}
DOCUMENT_DATES = {"instrument date", "permit date", "mandate date"}
IDENTITIES = {"id", "instrument id", "permit id", "mandate id"}
DETAILS = SIGNATURE | STATUS | ISSUE_DATES | SIGN_DATES | DOCUMENT_DATES | IDENTITIES | {"supersedes"}
PRIMARY = {"instruction", "instructions", "mandate", "authorization", "authorisation", "owner instruction",
           "owner mandate", "operative instruction", "authorized scope"}
ACTION = PRIMARY | {"authorized action", "authorized changes", "authorised changes", "permitted changes", "approved changes"}
INSTRUCTION = ACTION | {"change", "retain", "locked", "locks", "locked fields", "immutable", "prohibitions",
                        "prohibited", "parent", "parent id", "immutable items", "restrictions", "operative restriction",
                        "locked items", "prohibited changes", "locked parameters", "do not change", "keep", "preserve"}
OPTIONS = {"options", "candidates", "authorized options", "approved options", "alternatives", "option", "candidate",
           "named candidates", "authorized candidates", "approved candidates", "allowed candidates", "named options",
           "candidate ids", "option ids", "allowed options", "authorised candidates", "authorised options"}
STARTS = {"start limit", "maximum starts", "max starts", "allowed starts", "native starts", "start budget",
          "native start budget", "maximum native starts", "maximum native simulations", "budget", "native simulations",
          "max native simulations", "simulation budget", "native simulation budget", "native start limit"}
REFERENCE = {"reference candidate", "reference option", "baseline option", "reference", "baseline candidate", "reference case"}
STUDY_ONLY = {"study only authority", "study only planes", "sensitivity only planes", "study only plane",
              "sensitivity only plane", "sensitivity only authority", "study only", "sensitivity only"}
ZERO = {"zero loss comparison basis", "independent comparison basis", "zero loss basis", "zero loss comparison",
        "independent zero loss basis", "independent zero loss comparison basis"}
OBJECTIVES = {"e grid": "E_Grid", "grid energy": "E_Grid", "annual grid energy": "E_Grid", "annual energy": "E_Grid",
              "annual e grid": "E_Grid", "annual energy (e grid)": "E_Grid", "annual exported energy": "E_Grid",
              "year1 revenue": "year1_revenue", "year 1 revenue": "year1_revenue", "first year revenue": "year1_revenue",
              "incremental npv": "incremental_npv", "net present value": "incremental_npv", "npv": "incremental_npv",
              "incremental net present value": "incremental_npv", "net present value (npv)": "incremental_npv"}
FINANCE = {"valuation date": "valuation_date", "discount rate": "discount_rate", "study years": "study_years",
           "study horizon": "study_years", "degradation": "degradation", "annual degradation": "degradation",
           "analysis period": "study_years", "study period": "study_years", "discount": "discount_rate",
           "degradation rate": "degradation", "annual discount rate": "discount_rate", "valuation as of": "valuation_date",
           "analysis years": "study_years", "project lifetime": "study_years", "financial horizon": "study_years"}
APPROVAL = {"approved ac capacity", "approved capacity", "plant ac approval", "approved plant ac capacity",
            "permitted ac capacity", "ac capacity approval", "approved ac", "approved plant ac", "approved ac power",
            "approved ac plant capacity", "ac approval", "plant approved ac capacity"}
INJECTION = {"export limit", "export cap", "active injection limit", "revenue meter export limit",
             "grid export limit", "maximum export", "approved export limit", "active export limit",
             "export limit at revenue meter", "active injection at revenue meter", "meter export limit", "injection cap",
             "injection limit", "active injection cap", "approved injection limit", "active export cap", "maximum injection",
             "injection cap at revenue meter", "revenue meter injection cap", "revenue meter active injection cap",
             "active injection limit at revenue meter", "active injection cap at revenue meter", "revenue meter export cap",
             "export cap at revenue meter", "active power export limit", "zero export", "zero injection"}
APPARENT = {"apparent power", "apparent power limit", "apparent power rating", "apparent power cap", "apparent capacity"}
OTHER_GRID = APPARENT | {"controller setting", "controller setpoint", "controller limit", "controller export setting",
                         "controller set point", "controller export limit", "controller export setpoint", "controller cap"}
OWNER_FIELDS = (DETAILS | INSTRUCTION | OPTIONS | STARTS | REFERENCE | STUDY_ONLY | ZERO | set(FINANCE)
                | {"objective", "relative tolerance", "absolute tolerance", "tolerance"}) - {"supersedes"}
GRID_FIELDS = DETAILS | APPROVAL | INJECTION | OTHER_GRID
UNSAFE = re.compile(r"\b(?:unsigned|unissued|draft|pending|revoked|denied|refused|rejected|invalid|expired|withdrawn|"
                    r"unapproved|unauthori[sz]ed|provisional|proposed only|proposal only|non binding|for review only|"
                    r"not (?:yet )?(?:issued|signed|approved|"
                    r"authori[sz]ed|valid|binding|provided|available|applicable|executed)|no (?:signature|approval|authori[sz]ation))\b", re.I)
MISSING_SIGNER = {"yes", "no", "none", "n/a", "na", "unknown", "tbd", "tbc", "false", "missing", "to be signed",
                  "to be issued", "not supplied", "not present", "unconfirmed", "absent", "unsigned", "proposal"}
LIMIT = r"(?:maximum(?: of)?|at most|no more than|up to|max\.?)"
RUNS = r"(?:native\s+)?(?:starts?|simulations?|runs?)"
MEASURE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*(?:W|kW|MW)"
METER = r"(?:\s+at (?:the )?(?:revenue )?meter)?"


def titles(roles):
    return {prefix + role for prefix in ("", "signed ", "issued ", "formally issued ") for role in roles}


def _title(token):
    return key(re.sub(r"[():,#–—]", " ", token.value).replace("’s", "").replace("'s", ""))


def _heading(title, roles):
    prefix = re.match(r"(?:signed|issued|formally issued) ", title)
    body = title[prefix.end():] if prefix else title
    for role in sorted(roles, key=len, reverse=True):
        if body == role or body.startswith(role + " "):
            return bool(prefix), body[len(role):].strip()
    return None


def title_kind(token):
    title = _title(token)
    for kind, roles in (("authority", OWNER), ("grid_permit", UTILITY)):
        if _heading(title, roles):
            return kind
        if UNSAFE.search(title) and any(re.search(rf"\b{role}\b", title) for role in roles):
            return kind
    return None


def _natural(name, token, value):
    return name, cited(token.part(value), token)


def _grid_clause(token):
    text = token.value
    zero = (r"(?:no[ -](?:active )?(?:export|injection)(?: (?:is )?(?:allowed|permitted))?"
            r"|zero[ -](?:export|injection)(?: (?:is )?(?:required|mandatory|enforced))?)")
    location = re.sub(r" at (?:the )?(?:revenue )?meter\b", "", text, count=1, flags=re.I)
    if re.fullmatch(zero, location, re.I):
        return _natural("zero export", token, "required")
    match = re.fullmatch(r"(?:the )?(?:utility |grid operator )?(?:approves? |approved |permitted )?(?:plant )?ac "
                         rf"(?:plant )?capacity (?:is )?(?:approved |permitted )?(?:at |of )?({MEASURE})", text, re.I)
    if match and re.search(r"\b(?:approves?|approved|permitted)\b", text, re.I):
        return _natural("approved ac capacity", token, match[1])
    match = re.fullmatch(rf"(?:the )?(?:active (?:power )?)?(?:injection|export){METER} (?:is |shall be |must be )?"
                         rf"(?:capped at|limited to|not to exceed|must not exceed|shall not exceed|cap|limit) ({MEASURE}){METER}", text, re.I)
    if match:
        return _natural("injection limit", token, match[1])
    if match := re.fullmatch(r"(?:the )?(controller (?:setting|setpoint|limit)|apparent power(?: limit)?) (?:is |of )?(.+)", text, re.I):
        return _natural(key(match[1]), token, match[2])
    return None


def clause(name, token):
    if name in {"objective", "goal", "ranking objective", "comparison objective", "optimization objective"}:
        return "objective", token
    if name in {"tolerance", "tie tolerance", "decision tolerance"}:
        relative = re.search(r"(?:%|percent|fraction|p\.u\.)$", token.value, re.I)
        return ("relative tolerance" if relative else "absolute tolerance"), token
    if name or title_kind(token) or token.key in {"no deductions", "no further deductions"}:
        return name, token
    if re.search(r"\b(?:locked|immutable|unchanged|prohibited|forbidden|not allowed)\b", token.value, re.I):
        return "operative restriction", token
    if result := _grid_clause(token):
        return result
    return _owner_clause(token)


def _owner_clause(token):
    text = token.value
    if re.fullmatch(rf"{LIMIT}\s+\d+\s+{RUNS}", text, re.I):
        return "start limit", token
    if match := re.fullmatch(r"(?:maximi[sz]e|rank by|optimise for|optimize for)\s+(.+)", text, re.I):
        return _natural("objective", token, match[1])
    if match := re.fullmatch(r"(?:use |take )?([\w.-]+) as (?:the )?(?:reference|baseline)(?: option| candidate)?", text, re.I):
        return _natural("reference candidate", token, match[1])
    if match := re.fullmatch(r"(?:planes? )?([\w.-]+(?:,\s*[\w.-]+| and [\w.-]+)*) (?:is |are )?(?:for )?(?:sensitivity|study)[ -]only", text, re.I):
        return _natural("study only planes", token, match[1])
    if re.fullmatch(r"(?:compare|comparison (?:is )?(?:authorized|permitted))\b.*\b(?:regardless of (?:observed )?(?:loss(?:es)?|clipping)|even (?:if|when|with) (?:zero (?:loss(?:es)?|clipping)|(?:loss(?:es)?|clipping) (?:is|are) zero))", text, re.I):
        return "zero loss comparison basis", token
    if match := re.fullmatch(r"(?:study|sensitivity)[ -]only (?:for )?planes? (.+)", text, re.I):
        return _natural("study only planes", token, match[1])
    if match := re.fullmatch(r"(?:tie )?tolerance (?:of |is )?(.+)", text, re.I):
        return clause(*_natural("tolerance", token, match[1]))
    if result := _labelled(token):
        return result
    return _instruction(token)


def _instruction(token):
    text = token.value
    if re.match(r"^(?:(?:we|i|(?:the )?owner) )?(?:authori[sz]e[sd]?|approve[sd]?|instructs?|compare|evaluate|study|design|reconstruct|revise|replace|change|adjust|set|simulate|model)\b", text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:keep|retain|preserve|lock(?:ed)?|freeze|do not|must not|never|no|prohibit(?:ed)?|forbid|only)\b", text, re.I):
        return "operative restriction", token
    return "", token


def _labelled(token):
    fields = (APPROVAL | INJECTION | OTHER_GRID | STARTS | FINANCE.keys() | OPTIONS | REFERENCE | STUDY_ONLY
              | ZERO | SIGNATURE | ISSUE_DATES | SIGN_DATES | DOCUMENT_DATES | IDENTITIES
              | {"supersedes", "relative tolerance", "absolute tolerance", "objective"})
    for label in sorted(fields, key=len, reverse=True):
        match = re.fullmatch(label.replace(" ", r"[ -]") + r"\s+(?:(?:is|are|of|at)\s+)?(.+)", token.value, re.I)
        if match:
            return _natural(label, token, match[1])
    return None


def _instrument_details(entries):
    one(entries, IDENTITIES)
    for names in (ISSUE_DATES, SIGN_DATES, DOCUMENT_DATES | {"date"}):
        if token := one(entries, names):
            require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", token.value), "expected ISO instrument date at " + token.locator)
            try:
                date.fromisoformat(token.value)
            except ValueError as error:
                raise ValueError("invalid instrument date at " + token.locator) from error


def _affirmed(entries, roles, heading):
    affirmed, description = _heading(heading, roles)
    signers = {}
    if inline := re.fullmatch(r"(signed by|issued by) (.+)", description):
        require(inline[2] not in MISSING_SIGNER and re.search(r"\w", inline[2]), "missing signature")
        signers[inline[1]] = inline[2]
        affirmed = True
    for name, token in entries:
        if name in SIGNATURE:
            require(re.search(r"\w", token.value) and token.key not in MISSING_SIGNER, "missing signature")
            require(roles == OWNER or name != "owner signature", "owner signature is not utility approval")
            role = "issued by" if name == "issued by" else "signed by"
            require(signers.setdefault(role, token.key) == token.key, "contradictory " + role + " declarations")
            affirmed |= name != "signatory"
        if name in STATUS:
            positive = _positive_status(name, token)
            affirmed |= positive
    require(affirmed, "unsigned instrument: provide signed or issued evidence")


def _positive_status(name, token):
    if name in {"signed", "issued"}:
        require(token.key in {"yes", name}, "unconfirmed instrument status")
        return True
    positive = token.key in {"signed", "issued", "formally issued"}
    require(positive or token.key in {"approved", "final", "active"}, "unconfirmed instrument status")
    return positive


def _proof(entries, roles):
    project = one(entries, PROJECT, required=True)
    kind = "authority" if roles == OWNER else "grid_permit"
    heads = [token for name, token in entries if not name and title_kind(token) == kind]
    require(len(heads) == 1, "identify the issuing instrument")
    heading = _title(heads[0])
    require(not UNSAFE.search(heading) and not any(UNSAFE.search(token.key) for name, token in entries),
            "unissued or revoked instrument")
    require(not re.search(r"\b(?:proposal|proposed|preliminary)\b", heading), "proposal is not an issuing instrument")
    _instrument_details(entries)
    _affirmed(entries, roles, heading)
    evidence = DETAILS | REVISION | {"date", "document id"}
    return cited(heads[0], project, *(token for name, token in entries if name in evidence))


def _instrument(book, entries, roles, fields):
    entries = tuple(clause(name, token) for name, token in entries)
    entries = tuple((name + " on" if name in {"issued", "signed"} and re.match(r"\d{4}-", token.value) else name, token)
                    for name, token in entries)
    validate_scope(entries, book.project)
    proof = _proof(entries, roles)
    reject_unknown(book, entries, fields, {proof.key})
    return entries, proof


def _setting(name, token):
    units = {"VA", "kVA", "MVA"} if name in APPARENT else {"W", "kW", "MW", "%"}
    match = NUMBER.fullmatch(token.value)
    require(match and match[2] in units, "incompatible_units: clarify non-operative grid setting")
    value = scaled(match[1], "1")
    require(value >= 0 and (match[2] != "%" or value <= 100), "invalid grid setting")


def permit(book, entries):
    entries, proof = _instrument(book, entries, UTILITY, GRID_FIELDS)
    for name, token in entries:
        if name in OTHER_GRID:
            try:
                _setting(name, token)
            except ValueError as error:
                book.issue(token, str(error))
        if name not in APPROVAL | INJECTION:
            continue
        field = "approved_capacity" if name in APPROVAL else "export_limit"
        try:
            if name in {"zero export", "zero injection"}:
                require(token.key in {"required", "yes", "mandatory", "enforced"}, "unclear zero export requirement")
                value = 0.0
            elif field == "export_limit" and token.key in {"zero", "zero export", "zero injection", "no export"}:
                value = 0.0
            else:
                value = measurement(field, token.value, ())
            book.add(cited(token, proof), field, value, "approved", "project", book.project, "project")
        except ValueError as error:
            book.issue(token, str(error) + ": supply active power in W, kW or MW")


def corrections(permits):
    permits = [(book, tuple(clause(name, token) for name, token in entries)) for book, entries in permits]
    instruments = {}
    for book, entries in permits:
        identity = one(entries, IDENTITIES)
        if identity:
            instruments.setdefault((book.project, identity.value, book.source.revision), []).append(book)
    replaced = {}
    for book, entries in permits:
        previous = one(entries, {"supersedes"})
        if not previous:
            continue
        match = re.fullmatch(r"(?:permit\s+)?([\w.-]+),?\s+(?:revision|rev\.?)\s+([\w.-]+)", previous.value, re.I)
        targets = instruments.get((book.project, *match.groups()) if match else None, [])
        require(len(targets) == 1 and book not in targets,
                "ambiguous superseded permit at " + book.source.source_id + ":" + previous.locator)
        target, = targets
        require(target not in replaced, "competing grid corrections")
        fields = {fact.field for fact in book.facts} & {"approved_capacity", "export_limit"}
        require(fields and not book.diagnostics, "incomplete grid correction")
        replaced[target] = (book, fields)
    for target in replaced:
        seen = set()
        while target in replaced:
            require(target not in seen, "circular grid corrections")
            seen.add(target)
            target = replaced[target][0]
    for target, (replacement, fields) in replaced.items():
        target.facts[:] = [fact for fact in target.facts if fact.field not in fields]


def _count(token, suffix):
    match = re.fullmatch(rf"(?:{LIMIT}\s+)?(\d+)(?:\s+{suffix})?", token.value, re.I)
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
        if name == "budget":
            require(re.search(rf"\b{RUNS}$", token.value, re.I), "specify starts in budget")
        return "start_limit", _count(token, RUNS)
    if name in REFERENCE:
        return "reference_candidate", identifier(token.value)
    if name in ZERO:
        require(not re.search(r"\b(?:no|not|none|without permission|never|prohibited|forbidden|false|n/a|tbd)\b", token.value, re.I),
                "missing affirmative independent zero-loss basis")
        return "zero_loss_comparison_basis", token.value
    if name == "objective":
        require(objective, "unknown objective")
        return "objective", objective
    if name in {"absolute tolerance", "relative tolerance"}:
        token = token.part(re.sub(r"^(?:\+/-|±)\s*", "", token.value))
    if name == "relative tolerance":
        return "relative_tolerance", fraction(token)
    if name == "absolute tolerance":
        return "absolute_tolerance", _tolerance(book, token, objective)
    if name in FINANCE:
        field = FINANCE[name]
        value = token.value
        if field == "study_years":
            value = _count(token, "(?:years?|yrs?)")
        elif field != "valuation_date":
            value = fraction(token.part(re.sub(r"\s*(?:/(?:year|yr)|per year|annually)$", "", token.value, flags=re.I)))
        commercial(book, token, field, value)
    return None


def _subjects(book, name, token):
    values = re.sub(r"^(?:planes?|options?|candidates?)\s+", "", token.value, flags=re.I)
    subjects = [identifier(item) for item in re.split(r"\s*[,;|]\s*(?:and\s+)?|\s+and\s+", values, flags=re.I)]
    require(not any(key(item) in {"none", "no", "yes", "tbd", "all", "unknown"} for item in subjects), "name explicit subjects")
    for index, subject in enumerate(subjects):
        part = Token(subject, token.locator + f" | item:{index + 1}")
        if name in OPTIONS:
            book.add(part, "candidate", subject, "approved", "project", book.project, column(part))
        else:
            book.add(part, "study_only_authority", token.value, "study_only", "plane", subject, "project")


def _instruction_text(name, token, fragment):
    prefix = re.match(r"\s*([^:;|=]+)\s*[:=]\s*", fragment)
    label = name + ": "
    if prefix and key(prefix[1]) == name:
        label = prefix[0].lstrip()
        fragment = fragment[prefix.end():]
    value = token.value
    if fragment.startswith(value + "."):
        value += "."
    return value if name in PRIMARY | {"operative restriction"} else label + value


def _operative(entries, text):
    lines = text.splitlines()
    previous = None
    result = ""
    for name, token in entries:
        if name not in INSTRUCTION:
            continue
        location = re.match(r"line:(\d+)(?::char:(\d+))?", token.locator)
        line = int(location[1]) if location else None
        fragment = lines[line - 1][int(location[2] or 1) - 1:] if line and line <= len(lines) else ""
        if result:
            result += "; " if line and line == previous and name == "operative restriction" else "\n"
        result += _instruction_text(name, token, fragment)
        previous = line
    return result


def _authorize(book, entries, proof, text):
    clauses = [token for name, token in entries if name in INSTRUCTION]
    if any(name in ACTION for name, token in entries):
        operative = _operative(entries, text)
        evidence = cited(clauses[0].part(operative), proof, *clauses[1:])
        if re.search(r"\b(?:no|never|do not|must not|prohibit(?:ed|ions?)?[:=]?)\s+(?:further |any )?(?:native )?(?:starts?|runs?|simulate\w*|simulations?|launch\w*|execute\w*)\b", operative, re.I):
            book.issue(evidence, "prohibited owner action")
        if re.search(r"\b(?:study|sensitivity)[ -]only\b", operative, re.I) and not any(name in STUDY_ONLY for name, token in entries):
            book.issue(evidence, "identify study-only planes explicitly")
        book.add(evidence, "authorization", operative, "approved", "project", book.project, "project")
    elif not any(name in ZERO | STUDY_ONLY for name, token in entries):
        book.issue(proof, "missing operative owner instruction")


def _comparison(token):
    match = re.fullmatch(r"(?:(?:we|i|(?:the )?owner) )?(?:authori[sz]es? (?:the )?comparison of |compare |evaluate )"
                         r"(?:the )?(?:named |proposed )?(?:(?:candidates?|options?|alternatives?|designs?) )?"
                         r"([\w.-]+(?:(?:,\s*(?:and )?| and )[\w.-]+)+)", token.value, re.I)
    if match:
        return cited(token.part(match[1]), token)
    return None


def owner(book, entries, text):
    entries, proof = _instrument(book, entries, OWNER, OWNER_FIELDS)
    _authorize(book, entries, proof, text)
    target = one(entries, {"objective"})
    objective = OBJECTIVES.get(re.sub(r"^maximi[sz]e ", "", target.key)) if target else None
    explicit = any(name in OPTIONS for name, token in entries)
    for name, token in entries:
        evidence = cited(token, proof)
        try:
            if name in OPTIONS | STUDY_ONLY:
                _subjects(book, name, evidence)
            elif name in PRIMARY and not explicit and (comparison := _comparison(evidence)):
                _subjects(book, "candidates", comparison)
            elif term := _term(book, name, evidence, objective):
                book.add(evidence, *term, "approved", "project", book.project, "project")
        except ValueError as error:
            book.issue(token, ("commercial: " if name in FINANCE else "") + str(error))


def disputes(facts, overrides):
    common = {}
    for fact in facts:
        if fact.model_column == "project" and fact.field in {"equipment", "geometry", "plane_origin", "roof_section"}:
            common.setdefault((fact.field, fact.scope, fact.applicability), set()).add(fact.normalized)
    for fact in facts:
        shared = common.get((fact.field, fact.scope, fact.applicability))
        if not shared or not fact.model_column.startswith("candidate="):
            continue
        if shared != {fact.normalized} and (fact.model_column, fact.field) not in overrides:
            yield f"competing common and {fact.model_column} {fact.field} at {fact.source_id}:{fact.locator}"
    for field in ("approved_capacity", "export_limit"):
        approvals = [fact for fact in facts if fact.field == field and fact.model_column == "project"]
        if len({fact.normalized for fact in approvals}) > 1:
            yield "conflicting grid approvals for " + field + ": " + ", ".join(fact.source_id for fact in approvals)
