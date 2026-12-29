"""Recognize operative owner and grid instruments without conferring authority on proposals."""

from datetime import date
import json
import re

from ..domain import ConflictRecord, fingerprint, require
from .offers import amount, commercial, replacements as offer_replacements
from .sheets import PROJECT, REVISION, column, fraction, identifier, one, reject_unknown, validate_scope
from .tokens import NUMBER, Token, cited, key, measurement, scaled


OWNER = {"owner instruction", "owner instructions", "owner mandate", "owner letter", "owner authorization",
         "owner approval", "owner directive", "owner change order", "owner study mandate", "owner authorisation",
         "owner comparison mandate", "owner study authorization", "owner study instructions", "owner brief",
         "owner decision", "owner study decision", "owner direction", "owner consent", "owner study instruction",
         "owner design mandate", "owner comparison instructions", "owner authorization letter", "owner work order",
         "owner instructions and constraints", "owner approval letter", "owner study brief", "project owner mandate",
         "owner comparison decision", "owner study order", "owner study authorisation", "owner study directive"}
UTILITY = {"utility permit", "grid permit", "connection permit", "interconnection approval", "grid approval",
           "utility approval", "interconnection permit", "grid connection approval", "grid connection permit",
           "utility connection permit", "grid permit correction", "utility permit correction", "connection approval",
           "utility decision", "grid decision", "utility connection approval", "network approval", "export permit",
           "interconnection decision", "utility export approval", "distribution utility approval", "connection decision",
           "network operator approval", "utility authorization", "grid authorization", "utility approval correction",
           "corrected utility permit", "corrected grid permit", "utility interconnection approval", "grid operator decision",
           "utility permission", "utility connection decision", "utility interconnection decision", "utility export permit",
           "distribution operator approval", "grid operator approval", "grid connection decision"}
COMMISSIONING = {"commissioning", "controller commissioning", "export controller commissioning", "commissioning report",
                 "commissioning record", "commissioning certificate", "commissioning statement", "as built settings",
                 "as built controller settings", "installed controller settings", "plant controller commissioning",
                 "commissioning sheet", "commissioning log", "commissioning test report", "commissioned controller settings",
                 "installer commissioning report", "installer commissioning record", "commissioned export controls"}
SIGNATURE = {"signed by", "issued by", "signature", "owner signature", "signatory", "utility signature",
             "installer signature", "commissioned by", "signed for", "approved by"}
ISSUER = {"issuer", "issuing authority", "issuing party", "issuing organization", "issuer role", "issuing body"}
STATUS = {"status", "signature status", "approval status", "signed", "issued"}
ISSUE_DATES = {"issued on", "issued date", "issue date", "date issued", "date of issue"}
SIGN_DATES = {"signed on", "signed date", "signature date", "date signed", "date of signature"}
DOCUMENT_DATES = {"instrument date", "permit date", "mandate date"}
IDENTITIES = {"id", "instrument id", "permit id", "mandate id", "decision id", "permit number", "approval id",
              "permit reference", "instrument number", "decision reference"}
DETAILS = SIGNATURE | ISSUER | STATUS | ISSUE_DATES | SIGN_DATES | DOCUMENT_DATES | IDENTITIES | {"supersedes"}
PRIMARY = {"instruction", "instructions", "mandate", "authorization", "authorisation", "owner instruction",
           "owner mandate", "operative instruction", "authorized scope", "authorised scope", "owner decision",
           "decision", "directive", "study mandate", "owner authorization", "study instruction", "scope of work"}
ACTION = PRIMARY | {"authorized action", "authorized changes", "authorised changes", "permitted changes", "approved changes",
                    "allowed changes", "permitted variations", "allowed variations", "authorized overrides", "allowed change"}
INSTRUCTION = ACTION | {"change", "retain", "locked", "locks", "locked fields", "immutable", "prohibitions",
                        "prohibited", "parent", "parent id", "immutable items", "restrictions", "operative restriction",
                        "locked items", "prohibited changes", "locked parameters", "do not change", "keep", "preserve",
                        "purpose", "study purpose", "invariants", "constraints", "fixed items", "must retain", "unchanged",
                        "permitted uses", "prohibited uses", "prohibition", "not permitted", "change scope", "study scope",
                        "permitted use", "restriction", "use restrictions", "scope of changes", "exceptions", "overrides"}
OPTIONS = {"options", "candidates", "authorized options", "approved options", "alternatives", "option", "candidate",
           "named candidates", "authorized candidates", "approved candidates", "allowed candidates", "named options",
           "candidate ids", "option ids", "allowed options", "authorised candidates", "authorised options",
           "approved alternatives", "authorized alternatives", "named alternatives", "allowed alternatives",
           "comparison options", "alternative", "design options", "alternatives to compare"}
STARTS = {"start limit", "maximum starts", "max starts", "allowed starts", "native starts", "start budget",
          "native start budget", "maximum native starts", "maximum native simulations", "budget", "native simulations",
          "max native simulations", "simulation budget", "native simulation budget", "native start limit",
          "native start cap", "start cap", "run budget", "maximum native runs", "native runs", "max native starts",
          "simulation cap", "native run cap", "maximum simulations", "launch budget", "maximum runs", "native launch cap",
          "native launch budget", "authorized starts", "authorised starts", "allowed native starts"}
REFERENCE = {"reference candidate", "reference option", "baseline option", "reference", "baseline candidate", "reference case",
             "baseline", "reference design", "reference alternative", "base option", "comparison reference"}
STUDY_ONLY = {"study only authority", "study only planes", "sensitivity only planes", "study only plane",
              "sensitivity only plane", "sensitivity only authority", "study only", "sensitivity only", "analysis only",
              "analysis only planes", "analysis only authority", "whole study restriction"}
ZERO = {"zero loss comparison basis", "independent comparison basis", "zero loss basis", "zero loss comparison",
        "independent zero loss basis", "independent zero loss comparison basis", "independent business reason",
        "independent reason for comparison", "independent comparison reason", "independent comparison authority"}
OBJECTIVES = {"e grid": "E_Grid", "grid energy": "E_Grid", "annual grid energy": "E_Grid", "annual energy": "E_Grid",
              "annual e grid": "E_Grid", "annual energy (e grid)": "E_Grid", "annual exported energy": "E_Grid",
              "year1 revenue": "year1_revenue", "year 1 revenue": "year1_revenue", "first year revenue": "year1_revenue",
              "incremental npv": "incremental_npv", "net present value": "incremental_npv", "npv": "incremental_npv",
              "incremental net present value": "incremental_npv", "net present value (npv)": "incremental_npv",
              "annual signed grid energy": "E_Grid", "annual net grid energy": "E_Grid", "annual grid export": "E_Grid",
              "annual signed energy": "E_Grid", "first year settlement": "year1_revenue", "year 1 settlement": "year1_revenue",
              "first year net revenue": "year1_revenue", "discounted incremental value": "incremental_npv"}
FINANCE = {"valuation date": "valuation_date", "discount rate": "discount_rate", "study years": "study_years",
           "study horizon": "study_years", "degradation": "degradation", "annual degradation": "degradation",
           "analysis period": "study_years", "study period": "study_years", "discount": "discount_rate",
           "degradation rate": "degradation", "annual discount rate": "discount_rate", "valuation as of": "valuation_date",
           "analysis years": "study_years", "project lifetime": "study_years", "financial horizon": "study_years",
           "annual energy degradation": "degradation", "energy degradation": "degradation", "analysis horizon": "study_years",
           "tariff escalation": "tariff_escalation", "annual tariff escalation": "tariff_escalation",
           "opex escalation": "opex_escalation", "annual opex escalation": "opex_escalation",
           "operating cost escalation": "opex_escalation", "valuation horizon": "study_years", "real discount rate": "discount_rate"}
APPROVAL = {"approved ac capacity", "approved capacity", "plant ac approval", "approved plant ac capacity",
            "permitted ac capacity", "ac capacity approval", "approved ac", "approved plant ac", "approved ac power",
            "approved ac plant capacity", "ac approval", "plant approved ac capacity", "approved nameplate capacity",
            "approved ac nameplate", "approved ac nameplate capacity", "approved installed ac capacity"}
INJECTION = {"export limit", "export cap", "active injection limit", "revenue meter export limit",
             "grid export limit", "maximum export", "approved export limit", "active export limit",
             "export limit at revenue meter", "active injection at revenue meter", "meter export limit", "injection cap",
             "injection limit", "active injection cap", "approved injection limit", "active export cap", "maximum injection",
             "injection cap at revenue meter", "revenue meter injection cap", "revenue meter active injection cap",
             "active injection limit at revenue meter", "active injection cap at revenue meter", "revenue meter export cap",
             "export cap at revenue meter", "active power export limit", "zero export", "zero injection",
             "permitted export", "permitted export limit", "approved export cap", "maximum active injection",
             "maximum active export", "export limit at poi", "active power injection limit", "approved active export limit",
             "approved export", "metered export limit", "metered injection limit", "meter export cap", "active export limit at poi"}
APPARENT = {"apparent power", "apparent power limit", "apparent power rating", "apparent power cap", "apparent capacity"}
TERMINAL = {"inverter terminal output", "inverter terminal limit", "inverter output limit", "terminal output",
            "inverter terminal power", "inverter terminal ac output", "inverter terminal active power", "inverter ac output"}
CONTROLS = {"controller setting", "controller setpoint", "controller limit", "controller export setting",
            "controller set point", "controller export limit", "controller export setpoint", "controller cap",
            "controller export cap", "export controller setting", "export controller setpoint", "export controller limit",
            "plant controller setpoint", "export setpoint", "export setting", "active power setpoint", "export set point"}
INSTALLED = {prefix + name for prefix in ("commissioned ", "installed ", "as built ", "saved ", "commissioned saved ")
             for name in CONTROLS | {"export limit", "injection limit", "export cap"}}
INSTALLED.update(prefix + "saved " + name for prefix in ("controller ", "commissioned controller ", "export controller ")
                 for name in ("limit", "export limit", "export setting", "setpoint", "setting", "export cap"))
OTHER_GRID = APPARENT | TERMINAL | CONTROLS | INSTALLED
POINT = {"meter", "meter id", "meter point", "revenue meter", "revenue meter id", "poi", "poi id", "pcc",
         "connection point", "point of connection", "point of interconnection", "metering point", "export point"}
FROM = {"effective from", "effective date", "effective start", "valid from", "start date", "effective on"}
UNTIL = {"effective until", "effective through", "valid until", "valid through", "end date", "effective end"}
PERIOD = {"effective period", "validity period", "validity", "effective dates"}
DIRECTION = {"direction", "flow direction", "power direction", "meter direction"}
METER_SCOPE = POINT | FROM | UNTIL | PERIOD | DIRECTION
OWNER_FIELDS = (DETAILS | INSTRUCTION | OPTIONS | STARTS | REFERENCE | STUDY_ONLY | ZERO | set(FINANCE)
                | {"objective", "relative tolerance", "absolute tolerance", "tolerance"}) - {"supersedes"}
GRID_FIELDS = DETAILS | APPROVAL | INJECTION | OTHER_GRID | METER_SCOPE
UNSAFE = re.compile(r"\b(?:unsigned|unissued|draft|pending|revoked|denied|refused|rejected|invalid|expired|withdrawn|"
                    r"unapproved|unauthori[sz]ed|provisional|proposed only|proposal only|non binding|for review only|"
                    r"copied (?:approval|signature)|for information only|request only|not for issue|awaiting signature|"
                    r"not (?:yet )?(?:issued|signed|approved|"
                    r"authori[sz]ed|valid|binding|provided|available|applicable|executed)|no (?:signature|approval|authori[sz]ation))\b", re.I)
MISSING_SIGNER = {"yes", "no", "none", "n/a", "na", "unknown", "tbd", "tbc", "false", "missing", "to be signed",
                  "to be issued", "not supplied", "not present", "unconfirmed", "absent", "unsigned", "proposal"}
LIMIT = r"(?:maximum(?: of)?|at most|no more than|up to|max\.?)"
RUNS = r"(?:native\s+)?(?:starts?|simulations?|runs?|launch(?:es)?)"
MEASURE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*(?:W|kW|MW)"
METER = r"(?:\s+at (?:the )?(?:revenue )?meter)?"
METER_ID = r"at (?:the )?(?:(?:revenue )?meter|poi|pcc)(?: id)?\s+([\w.-]+)"
REVIEW = r"\b(?:document[ -]only (?:review|assessment|audit)|(?:desk|desktop|document|documentary) review only)\b"
NO_STARTS = (r"\b(?:no|never|do not|must not|prohibit(?:ed|ions?)?[:=]?)\s+(?:further |any )?(?:native )?"
             r"(?:starts?|runs?|simulate\w*|simulations?|launch\w*|execute\w*)\b")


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
    for kind, roles in (("authority", OWNER), ("grid_permit", UTILITY | COMMISSIONING)):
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
                         rf"(?:capped at|limited to|not to exceed|must not exceed|shall not exceed|cap|limit) "
                         rf"({MEASURE}(?: {METER_ID})?){METER}", text, re.I)
    if match:
        return _natural("injection limit", token, match[1])
    match = re.fullmatch(rf"(?:the )?(?:utility |network operator |grid operator )?(?:approves?|permits?|allows?) "
                         rf"(?:a |an )?(?:maximum )?(?:active (?:power )?)?(?:export|injection){METER} "
                         rf"(?:(?:limit|cap) )?(?:of |up to |at )?({MEASURE}){METER}", text, re.I)
    if match:
        return _natural("approved export limit", token, match[1])
    match = re.fullmatch(rf"(?:the )?(?:(?:plant |export )?controller|export limiter)(?: [\w.-]+)? "
                         rf"(?:(?:is |was |has been )?(commissioned|installed|configured|set|saved|verified) )"
                         rf"(?:to limit (?:active )?(?:export|injection) )?(?:at|to|for) ({MEASURE}){METER}", text, re.I)
    if match:
        name = "commissioned controller setting" if key(match[1]) in {"commissioned", "installed", "saved"} else "controller setting"
        return _natural(name, token, match[2])
    if match := re.fullmatch(r"(?:effective|valid) (?:from )?(.+? (?:to|through|until) .+)", text, re.I):
        return _natural("effective period", token, match[1])
    if match := re.fullmatch(r"(?:the )?(controller (?:setting|setpoint|limit)|apparent power(?: limit)?) (?:is |of )?(.+)", text, re.I):
        return _natural(key(match[1]), token, match[2])
    return None


def _uncertainty(name, token):
    if name in {"tolerance", "tie tolerance", "decision tolerance", "uncertainty", "uncertainty band", "tie band"}:
        if match := re.fullmatch(r"(absolute|relative)\s+(.+)", token.value, re.I):
            return _natural(key(match[1]) + " tolerance", token, match[2])
        if match := re.fullmatch(r"(.+)\s+(absolute|relative)", token.value, re.I):
            return _natural(key(match[2]) + " tolerance", token, match[1])
        relative = re.search(r"(?:%|percent|fraction|p\.u\.)$", token.value, re.I)
        return ("relative tolerance" if relative else "absolute tolerance"), token
    if match := re.fullmatch(r"(relative|absolute) (?:tie |decision )?(?:tolerance|uncertainty|threshold|band)", name):
        return match[1] + " tolerance", token
    return None


def _controller_label(name):
    if name in INSTALLED:
        return name
    if re.search(r"\b(?:proposed|requested|target|import|reactive|apparent)\b", name):
        return None
    if re.fullmatch(r"(?:(?:commissioned|installed) )?(?:export )?controller [\w.]+ saved (?:export )?(?:setpoint|setting|limit|cap)", name):
        return "saved controller limit"
    if re.fullmatch(r"(?:controller|export controller) [\w.]+ (?:export )?(?:setpoint|setting|limit)", name):
        return "controller setting"
    return None


def clause(name, token):
    if name in {"issued", "signed"} and re.match(r"\d{4}-", token.value):
        return name + " on", token
    if name in {"objective", "goal", "ranking objective", "comparison objective", "optimization objective",
                "decision objective", "ranking criterion", "selection criterion", "rank by"}:
        return "objective", token
    if tolerance := _uncertainty(name, token):
        return tolerance
    if name in {"replaces", "superseded permit", "corrects", "supersedes permit"}:
        return "supersedes", token
    if control := _controller_label(name):
        return control, token
    if name in {"owner signed by", "utility signed by", "installer signed by"}:
        return name.split()[0] + " signature", token
    if re.fullmatch(r"(?:for )?(?:option|candidate|alternative) [\w. ]+", name) and re.search(
            r"\b(?:replace|substitute|override|retain|increase|decrease|reduce|set|change|adjust|raise|lower|move|rotate)s?\b", token.value, re.I):
        return "operative instruction", cited(token.part(name + ": " + token.value), token)
    if name or title_kind(token) or token.key in {"no deductions", "no further deductions"}:
        return name, token
    if re.search(r"\b(?:locked|immutable|unchanged|prohibited|forbidden|not allowed|must not change)\b", token.value, re.I):
        return "operative restriction", token
    if result := _grid_clause(token):
        return result
    return _owner_clause(token)


ONLY = r"(?:study|analysis|simulation|sensitivity|modelling|modeling)[ -]only"
LOSS = r"(?:(?:observed |measured |baseline |inverter )*(?:loss(?:es)?|clipping|curtailment|IL_Imax|IL_Pmax))"
INDEPENDENT = (rf"(?:regardless of (?:whether )?(?:any )?{LOSS}(?: (?:is|are) (?:observed|present))?|"
               rf"independent(?:ly)? of {LOSS}|even (?:if|when|with) (?:(?:zero|no) {LOSS}(?: (?:is|are) observed)?|"
               rf"{LOSS} (?:is|are) (?:zero|absent|not observed)))")


def _whole_study(text):
    return re.fullmatch(rf"(?:(?:this |the )?(?:(?:whole|entire) )?(?:study|comparison|analysis|exercise|project|all options) "
                        rf"(?:(?:is|are|remains?) )?)?(?:for )?{ONLY}(?: (?:for )?(?:the )?(?:whole|entire) study)?", text, re.I)


def _independent(text):
    return re.fullmatch(rf"(?:(?:we|i|(?:the )?owner) )?(?:authori[sz]es? )?(?:compare|evaluate|comparison (?:is )?"
                        rf"(?:authori[sz]ed|permitted|approved))\b[^;]*?\s+{INDEPENDENT}(?: (?:for|because of) .+)?", text, re.I)


def _owner_clause(token):
    text = token.value
    if re.fullmatch(rf"{LIMIT}\s+\d+\s+{RUNS}", text, re.I):
        return "start limit", token
    if match := re.fullmatch(rf"(?:(?:we |i )?(?:allow|authori[sz]e) |(?:the )?budget (?:is |allows? )?)?"
                             rf"(?:{LIMIT} )?(\d+) {RUNS}(?: (?:maximum|in total|are (?:allowed|authori[sz]ed)))?", text, re.I):
        return _natural("start limit", token, match[1])
    if match := re.fullmatch(r"(?:maximi[sz]e|rank (?:options )?by|optimise for|optimize for)\s+(.+)", text, re.I):
        return _natural("objective", token, match[1])
    if match := re.fullmatch(r"(?:use |take )?(?:(?:option|candidate) )?([\w.-]+) (?:as|is) (?:the )?"
                             r"(?:reference|baseline)(?: option| candidate| design)?", text, re.I):
        return _natural("reference candidate", token, match[1])
    if _whole_study(text):
        return "whole study restriction", token
    if match := re.fullmatch(r"(?:planes? )?([\w.-]+(?:,\s*[\w.-]+| and [\w.-]+)*) (?:is |are )?(?:for )?(?:sensitivity|study|analysis)[ -]only", text, re.I):
        return _natural("study only planes", token, match[1])
    if _independent(text) and re.match(r"comparison\b", text, re.I):
        return "zero loss comparison basis", token
    if match := re.fullmatch(r"(?:study|sensitivity|analysis)[ -]only (?:for )?planes? (.+)", text, re.I):
        return _natural("study only planes", token, match[1])
    if match := re.fullmatch(r"(?:(?:tie |decision )?tolerance|uncertainty) (?:of |is )?(.+)", text, re.I):
        return clause(*_natural("tolerance", token, match[1]))
    if result := _labelled(token):
        return result
    return _instruction(token)


def _instruction(token):
    text = token.value
    if re.match(REVIEW, text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:(?:we|i|(?:the )?owner) )?(?:hereby )?(?:authori[sz]e[sd]?|approve[sd]?|instructs?|compare|"
                r"evaluate|assess|study|design|reconstruct|revise|replace|substitute|change|adjust|set|simulate|model|review|verify|"
                r"increase|decrease|reduce|raise|lower|rotate|move|vary)\b", text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:for )?(?:(?:option|candidate|alternative) )?[\w.-]+(?:,|:)? (?:may (?:only )?|shall )?"
                r"(?:replace|substitute|override|change|adjust|increase|decrease|reduce|raise|lower|rotate|move|set|vary)s?\b", text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:keep|retain|preserve|lock(?:ed)?|freeze|do not|must not|never|no|prohibit(?:ed)?|forbid|only|leave)\b", text, re.I):
        return "operative restriction", token
    return "", token


def _labelled(token):
    fields = (GRID_FIELDS | STARTS | FINANCE.keys() | OPTIONS | REFERENCE | STUDY_ONLY | ZERO
              | {"relative tolerance", "absolute tolerance", "objective", "purpose"})
    for label in sorted(fields, key=len, reverse=True):
        match = re.fullmatch(label.replace(" ", r"[ -]") + r"\s+(?:(?:is|are|of|at)\s+)?(.+)", token.value, re.I)
        if match:
            return _natural(label, token, match[1])
    return None


def _instrument_details(entries):
    one(entries, IDENTITIES)
    _issuer_identity(entries)
    one(entries, {"issuer role"})
    for names in (ISSUE_DATES, SIGN_DATES, DOCUMENT_DATES | {"date"}):
        if token := one(entries, names):
            require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", token.value), "expected ISO instrument date at " + token.locator)
            try:
                date.fromisoformat(token.value)
            except ValueError as error:
                raise ValueError("invalid instrument date at " + token.locator) from error


ROLE_WORDS = {
    "owner": r"owner|asset holder|proprietor|client",
    "utility": (r"utility|dso|dno|distribution operator|distribution network operator|grid operator|network operator|"
                r"grid authority|electricity distributor|distribution system operator|distribution company"),
    "installer": r"installer|commissioning (?:engineer|team|agent|contractor)|commissioner|epc|integrator",
    "third party": r"manufacturer|vendor|supplier|bidder|consultant|surveyor|broker|contractor|sales|applicant",
}


def _role_words(text):
    text = key(text).replace("commissioning contractor", "commissioning agent")
    return {role for role, words in ROLE_WORDS.items() if re.search(rf"\b(?:{words})\b", text)}


def _issuer_identity(entries):
    named = {}
    for names in (ISSUER - {"issuer role"}, {"issued by"}):
        token = one(entries, names)
        if not token or any(re.fullmatch(words, token.key) for words in ROLE_WORDS.values()):
            continue
        require(not re.search(r"\bor\b|[|;]", token.key), "ambiguous issuer at " + token.locator)
        named[token.key] = token
    require(len(named) <= 1, "contradictory issuer declarations: " + ", ".join(token.locator for token in named.values()))
    return next(iter(named), None)


def _check_party(name, value, roles):
    expected = "owner" if roles == OWNER else "utility" if roles == UTILITY else "installer"
    require(re.search(r"\w", value) and value not in MISSING_SIGNER, "missing signature or issuer")
    require(not re.search(r"\b(?:copied|forwarded|on file|requested|unverified|not the|not an?)\b", value),
            "provide the issuing party's own decision")
    parties = _role_words(value)
    if name.endswith(" signature") or name == "commissioned by":
        parties.add("installer" if name == "commissioned by" else name.split()[0])
    allowed = {expected, "utility"} if roles == COMMISSIONING else {expected}
    require(parties <= allowed, f"wrong issuer: require {expected} evidence, not " + ", ".join(sorted(parties - allowed)))
    require(name != "issuer role" or parties, "unrecognized issuer role")


def _affirmed(entries, roles, heading):
    affirmed, description = _heading(heading, roles) or (False, "")
    signers = {}
    if inline := re.search(r"(?:^| )(signed by|issued by|by) (.+)$", description):
        _check_party(inline[1], inline[2], roles)
        if inline[1] != "by":
            signers[inline[1]] = inline[2]
            affirmed = True
    for name, token in entries:
        if name in SIGNATURE | ISSUER:
            _check_party(name, token.key, roles)
        if name in SIGNATURE:
            role = "issued by" if name == "issued by" else "signed by"
            require(signers.setdefault(role, token.key) == token.key, "contradictory " + role + " declarations")
            affirmed |= name not in {"signatory", "signed for"}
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


def _instrument_title(entries, roles):
    kind = "authority" if roles == OWNER else "grid_permit"
    heads = [token for name, token in entries if not name and title_kind(token) == kind]
    require(len(heads) <= 1, "identify the issuing instrument")
    heading = _title(heads[0]) if heads else ""
    if heads:
        require(_heading(heading, roles), "wrong issuing instrument")
        proof = heads[0]
    else:
        expected = "owner" if roles == OWNER else "utility" if roles == UTILITY else "installer"
        parties = [token for name, token in entries if name in ISSUER | {"issued by", "signed by"}
                   and expected in _role_words(token.value)]
        require(parties, "identify the issuing instrument and issuer role")
        proof = parties[0]
    return heading, proof


def _proof(entries, roles):
    project = one(entries, PROJECT, required=True)
    heading, proof = _instrument_title(entries, roles)
    require(not UNSAFE.search(heading) and not any(UNSAFE.search(token.key) for name, token in entries
                                                  if name not in INSTRUCTION - ACTION),
            "unissued or revoked instrument")
    require(not re.search(r"\b(?:proposal|proposed|preliminary|application|request|copy|copied|example)\b", heading),
            "proposal is not an issuing instrument")
    for name, token in entries:
        if name in ACTION:
            require(not re.search(r"^(?:(?:we|i|the owner) )?(?:request|seek|propose|apply for|await)\b|"
                                  r"\b(?:subject to|awaiting|pending|requires?) (?:owner |utility )?(?:approval|consent)\b",
                                  token.value, re.I), "a request is not an operative decision at " + token.locator)
    _instrument_details(entries)
    _affirmed(entries, roles, heading)
    evidence = DETAILS | REVISION | {"date", "document id"}
    return cited(proof, project, *(token for name, token in entries if name in evidence and token is not proof))


def _instrument(book, entries, roles, fields):
    entries = tuple(clause(name, token) for name, token in entries)
    validate_scope(entries, book.project)
    revision = one(entries, REVISION)
    require(not revision or revision.value == book.source.revision, "revision differs from document")
    proof = _proof(entries, roles)
    reject_unknown(book, entries, fields, {proof.key})
    return entries, proof


def _setting(name, token):
    units = {"VA", "kVA", "MVA"} if name in APPARENT else {"W", "kW", "MW", "%"}
    match = NUMBER.fullmatch(token.value)
    require(match and match[2] in units, "incompatible_units: clarify non-operative grid setting")
    value = scaled(match[1], "1")
    require(value >= 0 and (match[2] != "%" or value <= 100), "invalid grid setting")


ISO = r"\d{4}-\d{2}-\d{2}"
DATES = rf"(?:from )?({ISO})\s*(?:to|through|until|–|—|/|\.\.|-)\s*({ISO})"


def _grid_role(section):
    title = next((_title(token) for name, token in section if not name and title_kind(token)), "")
    if title:
        return COMMISSIONING if _heading(title, COMMISSIONING) else UTILITY
    installers = (token for name, token in section if name in ISSUER | SIGNATURE)
    return COMMISSIONING if any("installer" in _role_words(token.value) for token in installers) else UTILITY


def _grid_sections(entries):
    entries = tuple(clause(name, token) for name, token in entries)
    shared = tuple(entry for entry in entries if entry[0] in PROJECT | REVISION)
    local = tuple(entry for entry in entries if entry[0] not in PROJECT | REVISION)
    heads = [index for index, (name, token) in enumerate(local) if not name and title_kind(token) == "grid_permit"]
    cuts = [0, *heads[1:], len(local)]
    for start, end in zip(cuts, cuts[1:]):
        section = local[start:end]
        yield _grid_role(section), shared + section


def _meter_period(entries):
    start, end = one(entries, FROM), one(entries, UNTIL)
    if period := one(entries, PERIOD):
        match = re.fullmatch(DATES, period.value, re.I)
        require(match and not (start or end), "clarify effective period at " + period.locator)
        start, end = period.part(match[1]), period.part(match[2])
    for bound in (start, end):
        if bound:
            require(re.fullmatch(ISO, bound.value) and date.fromisoformat(bound.value).isoformat() == bound.value,
                    "expected ISO effective date at " + bound.locator)
    require(not (start and end) or start.value <= end.value, "reversed meter effective period")
    return start, end


def _meter_axis(entries):
    point = one(entries, POINT)
    direction = one(entries, DIRECTION)
    require(not direction or direction.key in {"export", "injection", "active export", "active injection", "export only"},
            "identify export direction; do not apply import or bidirectional limits to export")
    if point:
        require(point.key not in MISSING_SIGNER and not re.search(r"\b(?:and|or|except)\b|[,;|]", point.value, re.I),
                "identify a single meter point at " + point.locator)
    start, end = _meter_period(entries)
    if not (point or start or end):
        return "project"
    values = [token.value if token else "" for token in (point, start, end)]
    return "meter:" + json.dumps([*values, "export"], separators=(",", ":"))


def _grid_value(name, token, roles):
    if name in APPARENT | TERMINAL or name in CONTROLS and roles != COMMISSIONING:
        _setting(name, token)
        return None
    if name in INSTALLED | CONTROLS:
        return "controller_limit", "installed", measurement("controller_limit", token.value, ())
    require(roles == UTILITY, "commissioning cannot grant approval; identify an installed controller setting or supply a utility decision")
    if name in APPROVAL:
        return "approved_capacity", "approved", measurement("approved_capacity", token.value, ())
    if name in {"zero export", "zero injection"}:
        require(token.key in {"required", "yes", "mandatory", "enforced"}, "unclear zero export requirement")
        value = 0.0
    elif token.key in {"zero", "zero export", "zero injection", "no export"}:
        value = 0.0
    else:
        value = measurement("export_limit", token.value, ())
    return "export_limit", "approved", value


def _scoped_value(name, token, entries, axis):
    match = re.fullmatch(rf"({MEASURE}) {METER_ID}(?:,? (?:effective )?({DATES}))?", token.value, re.I)
    if not match or name not in INJECTION | CONTROLS | INSTALLED:
        return token, axis
    local = (*entries, ("meter id", token.part(match[2])))
    if match[3]:
        local = (*local, ("effective period", token.part(match[3])))
    return token.part(match[1]), _meter_axis(local)


def _permit_section(book, entries, roles):
    entries, proof = _instrument(book, entries, roles, GRID_FIELDS)
    require(roles == UTILITY or not one(entries, {"supersedes"}), "commissioning cannot supersede utility approval")
    axis = _meter_axis(entries)
    scope = tuple(token for name, token in entries if name in METER_SCOPE)
    for name, token in entries:
        if name not in APPROVAL | INJECTION | OTHER_GRID:
            continue
        try:
            value_token, column_name = _scoped_value(name, token, entries, axis)
            if result := _grid_value(name, value_token, roles):
                field, condition, value = result
                if field == "approved_capacity":
                    column_name = "project"
                book.add(cited(token, proof, *scope), field, value, condition, "project", book.project, column_name)
        except ValueError as error:
            book.issue(token, str(error) + ("" if name in APPARENT else ": supply active power in W, kW or MW"))


def permit(book, entries):
    sections = tuple(_grid_sections(entries))
    for roles, section in sections:
        try:
            _permit_section(book, section, roles)
        except ValueError as error:
            if len(sections) == 1:
                raise
            head = next((token for name, token in section if not name), section[0][1])
            book.issue(head, str(error))


def _approval_facts(book, section):
    locations = tuple(token.locator + " | " for name, token in section if name in APPROVAL | INJECTION)
    return tuple(fact for fact in book.facts if fact.field in {"approved_capacity", "export_limit"}
                 and fact.locator.startswith(locations))


def _decision_identity(entries):
    return one(entries, IDENTITIES) or one(entries, {"document id"})


def _precedence(entries, earlier):
    dates = ISSUE_DATES | DOCUMENT_DATES | {"date"}
    current = one(entries, dates)
    prior = one(earlier, dates)
    require(not (current and prior) or current.value >= prior.value, "correction predates superseded permit")
    issuer, previous = _issuer_identity(entries), _issuer_identity(earlier)
    require(issuer == previous, "correction issuer differs from superseded permit; identify the same utility")


def _correction(book, entries, previous, instruments):
    match = re.fullmatch(r"(?:(?:utility |grid )?(?:permit|approval|decision)\s+)?([\w.-]+),?\s+"
                         r"(?:revision|rev\.?)\s+([\w.-]+)(?:,?\s+(?:for )?(export limit|export cap|injection limit|"
                         r"approved (?:ac )?capacity)(?: only)?)?", previous.value, re.I)
    targets = instruments.get((book.project, match[1], match[2]) if match else None, [])
    require(len(targets) == 1 and book is not targets[0][0],
            "ambiguous superseded permit at " + book.source.source_id + ":" + previous.locator)
    target, earlier = targets[0]
    _precedence(entries, earlier)
    replacements = _approval_facts(book, entries)
    if match[3]:
        field = "approved_capacity" if key(match[3]) in APPROVAL else "export_limit"
        replacements = tuple(fact for fact in replacements if fact.field == field)
    require(replacements and not book.diagnostics, "incomplete grid correction")
    for replacement in replacements:
        matching = [fact for fact in _approval_facts(target, earlier) if fact.context == replacement.context]
        require(matching, "no matching superseded approval for " + replacement.field + " at " + previous.locator)
        for fact in matching:
            yield fact.fact_id, replacement.fact_id


def corrections(permits):
    decisions = [(book, section) for book, entries in permits for roles, section in _grid_sections(entries)
                 if roles == UTILITY]
    instruments = {}
    for book, entries in decisions:
        identity = _decision_identity(entries)
        if identity:
            instruments.setdefault((book.project, identity.value, book.source.revision), []).append((book, entries))
    replaced = {}
    for book, entries in decisions:
        previous = one(entries, {"supersedes"})
        if not previous:
            continue
        for target, replacement in _correction(book, entries, previous, instruments):
            require(target not in replaced, "competing grid corrections")
            replaced[target] = replacement
    for target in replaced:
        seen = set()
        while target in replaced:
            require(target not in seen, "circular grid corrections")
            seen.add(target)
            target = replaced[target]
    for book, entries in decisions:
        book.facts[:] = [fact for fact in book.facts if fact.fact_id not in replaced]


def _grid_groups(facts):
    groups = {}
    for fact in facts:
        if fact.field not in {"approved_capacity", "export_limit", "controller_limit"}:
            continue
        point, start, end, direction = "", "", "", "export"
        axis = "project" if fact.model_column == fact.field else fact.model_column
        if axis.startswith("meter:"):
            point, start, end, direction = json.loads(axis[6:])
            axis = "project"
        quantity = "capacity" if fact.field == "approved_capacity" else "export"
        group = fact.applicability, axis, quantity, point, direction
        groups.setdefault(group, []).append((start, end, fact))
    return groups


def grid_conflicts(facts):
    for group, members in sorted(_grid_groups(facts).items()):
        project, axis, quantity, point, direction = group
        periods = sorted({start for start, end, fact in members})
        conflicts = set()
        for instant in periods:
            active = [fact for start, end, fact in members if start <= instant and (not end or instant <= end)]
            if len({fact.normalized for fact in active}) > 1:
                conflicts.add(tuple(sorted({fact.fact_id for fact in active})))
        for ids in sorted(conflicts):
            if any(set(ids) < set(other) for other in conflicts):
                continue
            remedy = "Provide a single applicable utility capacity approval" if quantity == "capacity" else (
                "Reconcile the utility export approval and all commissioned controller settings at " + (point or "the project meter"))
            yield ConflictRecord(fingerprint("intake.grid_authority", ids), "grid_authority", ids,
                                 ("launch", "compare", "recommend", "construct", "quote"),
                                 remedy + " for " + project + "; cite the effective period and any signed supersession.")


def _count(token, suffix):
    match = re.fullmatch(rf"(?:{LIMIT}\s+)?(\d+)(?:\s+{suffix})?(?: in total| maximum)?", token.value, re.I)
    require(match, "expected integer " + suffix)
    return int(match[1])


def _tolerance(book, token, objective):
    if objective == "E_Grid":
        match = NUMBER.fullmatch(token.value)
        scales = {"Wh": "0.001", "kWh": "1", "MWh": "1000"}
        require(match and match[2] in scales, "expected energy tolerance")
        return scaled(match[1], scales[match[2]])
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
        return "reference_candidate", identifier(re.sub(r"^(?:option|candidate|alternative) ", "", token.value, flags=re.I))
    if name in ZERO:
        reason = re.sub(INDEPENDENT, "", token.value, flags=re.I)
        require(token.key not in MISSING_SIGNER and not re.search(
            r"\b(?:no|not|none|without permission|never|prohibited|forbidden|false|n/a|tbd|only if|conditional|provided that|"
            r"subject to|unless|if|requires? (?:observed|positive)|(?:reduce|avoid|mitigate|recover) (?:inverter )?(?:clipping|losses))\b",
            reason, re.I),
                "missing affirmative independent zero-loss basis")
        require(not re.search(rf"\b{LOSS}\b", reason, re.I) or _independent(token.value),
                "a performance claim is not independent zero-loss authority")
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
            value = fraction(token.part(re.sub(r"\s*(?:/\s*(?:year|yr|a)|per (?:year|annum)|annually|p\.a\.?)$", "", token.value, flags=re.I)))
        commercial(book, token, field, value)
    return None


def _subjects_list(token):
    values = re.split(r"\s*[,;|]\s*(?:and\s+)?|\s+(?:and|versus|vs\.?|against|with)\s+", token.value, flags=re.I)
    subjects = [identifier(re.sub(r"^(?:planes?|options?|candidates?|alternatives?|designs?)\s+", "", item, flags=re.I))
                for item in values]
    require(not any(key(item) in MISSING_SIGNER | {"all", "true"} for item in subjects), "name explicit subjects")
    require(len(set(subjects)) == len(subjects), "duplicate named subjects")
    return subjects


def _subjects(book, name, token):
    whole = name in STUDY_ONLY and not name.endswith(("plane", "planes")) and (
        _whole_study(token.value) or token.key in {"yes", "whole study", "entire study", "all options", "whole comparison"})
    subjects = [book.project] if whole else _subjects_list(token)
    for index, subject in enumerate(subjects):
        part = Token(subject if name in OPTIONS else token.value, token.locator + f" | item:{index + 1}")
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
    elif prefix and name == "operative instruction" and key(token.value).startswith(key(prefix[1]) + ":"):
        return prefix[0].lstrip() + token.value.split(":", 1)[1].strip()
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


def _launch_restriction(book, entries, evidence):
    if re.search(REVIEW, evidence.value, re.I):
        limits = [token for name, token in entries if name in STARTS]
        if not limits:
            book.add(evidence, "start_limit", 0, "approved", "project", book.project, "project")
        elif any(not re.fullmatch(rf"(?:{LIMIT} )?0(?: {RUNS})?", token.value, re.I) for token in limits):
            book.issue(evidence, "document-only review conflicts with a nonzero start budget")
    elif re.search(NO_STARTS, evidence.value, re.I):
        book.issue(evidence, "prohibited owner action")


def _authorize(book, entries, proof, text):
    clauses = [token for name, token in entries if name in INSTRUCTION]
    if any(name in ACTION for name, token in entries):
        operative = _operative(entries, text)
        evidence = cited(clauses[0].part(operative), proof, *clauses[1:])
        _launch_restriction(book, entries, evidence)
        if re.search(r"\b(?:unless|subject to|conditional on|provided that|pending approval)\b", operative, re.I):
            book.issue(evidence, "clarify conditional owner instruction before acting")
        if re.search(rf"\b{ONLY}\b", operative, re.I) and not any(name in STUDY_ONLY for name, token in entries):
            _restricted_scope(book, evidence)
        book.add(evidence, "authorization", operative, "approved", "project", book.project, "project")
    elif not any(name in ZERO | STUDY_ONLY for name, token in entries):
        book.issue(proof, "missing operative owner instruction")


def _restricted_scope(book, evidence):
    match = re.search(rf"\bplanes? ([\w.-]+(?:(?:,\s*| and )[\w.-]+)*) (?:is |are )?(?:for )?{ONLY}\b", evidence.value, re.I)
    whole = re.search(r"\b(?:whole|entire) (?:study|comparison)\b", evidence.value, re.I)
    if match and not whole:
        _subjects(book, "study only planes", cited(evidence.part(match[1]), evidence))
    elif not whole and re.search(r"\bplanes?\b", evidence.value, re.I):
        book.issue(evidence, "identify study-only planes or specify the entire study")
    else:
        book.add(evidence, "study_only_authority", evidence.value, "study_only", "plane", book.project, "project")


def _comparison(token):
    text = re.sub(rf",?\s+{INDEPENDENT}(?: (?:for|because of) .+)?$", "", token.value, flags=re.I)
    text = re.sub(rf"\s+(?:for )?{ONLY}$", "", text, flags=re.I)
    option = r"(?:(?:candidate|option|alternative|design) )?[\w.-]+"
    match = re.fullmatch(r"(?:(?:we|i|(?:the )?owner) )?(?:hereby )?(?:(?:authori[sz]es?|approves?) (?:the )?comparison of |compare |evaluate |assess )"
                         r"(?:the )?(?:named |proposed )?(?:(?:candidates?|options?|alternatives?|designs?) )?"
                         rf"({option}(?:(?:,\s*(?:and )?| (?:and|versus|vs\.?|against|with) ){option})+)", text, re.I)
    if match:
        return cited(token.part(match[1]), token)
    return None


def _owner_terms(entries):
    for name, token in entries:
        yield name, token
        if name in PRIMARY and _independent(token.value):
            yield "zero loss comparison basis", token


def _candidate_sets(book, entries):
    named = set()
    comparisons = []
    for name, token in entries:
        try:
            if name in OPTIONS:
                named.update(_subjects_list(token))
            elif name in PRIMARY and (comparison := _comparison(token)):
                comparisons.append((comparison, set(_subjects_list(comparison))))
        except ValueError as error:
            book.issue(token, str(error))
    if any(name in {"alternatives", "alternative", "authorized alternatives", "approved alternatives"} for name, token in entries):
        reference = one(entries, REFERENCE)
        if reference and reference.value not in named:
            named.add(reference.value)
            yield "candidates", reference
    for token, subjects in comparisons:
        if named and subjects != named:
            book.issue(token, "conflicting signed candidate sets; clarify all named options")
        elif not named:
            named = subjects
            yield "candidates", token


def owner(book, entries, text):
    entries, proof = _instrument(book, entries, OWNER, OWNER_FIELDS)
    _authorize(book, entries, proof, text)
    target = one(entries, {"objective"})
    objective = OBJECTIVES.get(re.sub(r"^(?:maximi[sz]e|highest|rank by) ", "", target.key)) if target else None
    for name, token in (*_owner_terms(entries), *_candidate_sets(book, entries)):
        evidence = cited(token, proof)
        try:
            if name in OPTIONS | STUDY_ONLY:
                _subjects(book, name, evidence)
            elif term := _term(book, name, evidence, objective):
                book.add(evidence, *term, "approved", "project", book.project, "project")
        except ValueError as error:
            book.issue(token, ("commercial: " if name in FINANCE else "") + str(error))


def _equipment_veto(instruction, candidate):
    for line in re.split(r"[;\n]", instruction):
        if not re.search(r"\b(?:equipment|modules?|inverters?|panels?|substitutions?)\b", line, re.I):
            continue
        if not re.search(r"\b(?:retain|keep|preserve|unchanged|lock(?:ed)?|immutable|fixed|prohibit\w*|forbid\w*|"
                         r"no|never|do not|must not|not (?:allowed|permitted|authori[sz]ed))\b", line, re.I):
            continue
        target = re.search(r"\b(?:candidate|option|alternative)\s+([\w.-]+)", line, re.I)
        if not target or target[1].rstrip(".") == candidate:
            return True
    return False


def replacements(facts):
    facts = tuple(facts)
    mandates = [fact.normalized for fact in facts if fact.field == "authorization"]
    for axis, field in offer_replacements(facts):
        if field == "equipment" and any(_equipment_veto(text, axis.removeprefix("candidate=")) for text in mandates):
            continue
        yield axis, field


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
