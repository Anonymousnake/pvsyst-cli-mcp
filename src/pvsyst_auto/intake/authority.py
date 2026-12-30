"""Recognize operative owner and grid instruments without conferring authority on proposals."""

from datetime import date
import json
import re

from ..domain import require
from ..domain.evidence import grid_conflicts
from .offers import amount, commercial, replacements as offer_replacements
from .sheets import PROJECT, REVISION, column, fraction, identifier, one, reject_unknown, validate_scope
from .tokens import NUMBER, Token, cited, key, measurement, scaled


OWNER = {"owner instruction", "owner instructions", "owner mandate", "owner letter", "owner authorization",
         "owner approval", "owner directive", "owner change order", "owner study mandate", "owner authorisation",
         "owner comparison mandate", "owner study authorization", "owner study instructions", "owner brief",
         "owner decision", "owner study decision", "owner direction", "owner consent", "owner study instruction",
         "owner design mandate", "owner comparison instructions", "owner authorization letter", "owner work order",
         "owner instructions and constraints", "owner approval letter", "owner study brief", "project owner mandate",
         "owner comparison decision", "owner study order", "owner study authorisation", "owner study directive",
         "owner revision mandate", "owner as built mandate", "owner design instruction", "owner revision instruction"}
MEMOS = {prefix + subject + suffix for prefix in ("", "owner ")
         for subject in ("allocation", "revision", "independent comparison", "allocation revision", "zero loss")
         for suffix in (" memo", " memorandum", " authorization")}
OWNER.update(MEMOS)
UTILITY = {"utility permit", "grid permit", "connection permit", "interconnection approval", "grid approval",
           "utility approval", "interconnection permit", "grid connection approval", "grid connection permit",
           "utility connection permit", "grid permit correction", "utility permit correction", "connection approval",
           "utility decision", "grid decision", "utility connection approval", "network approval", "export permit",
           "interconnection decision", "utility export approval", "distribution utility approval", "connection decision",
           "network operator approval", "utility authorization", "grid authorization", "utility approval correction",
           "corrected utility permit", "corrected grid permit", "utility interconnection approval", "grid operator decision",
           "utility permission", "utility connection decision", "utility interconnection decision", "utility export permit",
           "distribution operator approval", "grid operator approval", "grid connection decision",
           "utility letter", "utility approval letter", "utility permit letter", "utility interconnection permit",
           "utility export authorization", "utility connection letter", "superseding utility permit"}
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
DETAILS = SIGNATURE | ISSUER | STATUS | ISSUE_DATES | SIGN_DATES | DOCUMENT_DATES | IDENTITIES | {"supersedes", "instrument details"}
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
              "first year net revenue": "year1_revenue", "discounted incremental value": "incremental_npv",
              "energy only": "E_Grid", "year one revenue": "year1_revenue", "year one net revenue": "year1_revenue"}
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
                | {"objective", "relative tolerance", "absolute tolerance", "tolerance", "study terms", "owner context"}) - {"supersedes"}
GRID_FIELDS = DETAILS | APPROVAL | INJECTION | OTHER_GRID | METER_SCOPE | {"grid statement", "grid context", "permit reference tail"}
UNSAFE = re.compile(r"\b(?:unsigned|unissued|draft|pending|revoked|denied|refused|rejected|invalid|expired|withdrawn|"
                    r"unapproved|unauthori[sz]ed|provisional|proposed only|proposal only|non binding|for review only|"
                    r"copied (?:approval|signature)|for information only|request only|not for issue|awaiting signature|"
                    r"not (?:yet )?(?:issued|signed|approved|"
                    r"authori[sz]ed|valid|binding|provided|available|applicable|executed)|no (?:signature|approval|authori[sz]ation))\b", re.I)
MISSING_SIGNER = {"yes", "no", "none", "n/a", "na", "unknown", "tbd", "tbc", "false", "missing", "to be signed",
                  "to be issued", "not supplied", "not present", "unconfirmed", "absent", "unsigned", "proposal"}
LIMIT = r"(?:maximum(?: of)?|at most|no more than|up to|max\.?)"
RUNS = r"(?:native\s+)?(?:starts?|simulations?|runs?|launch(?:es)?)"
WORDS = "zero one two three four five six seven eight nine ten".split()
COUNT = r"(?:\d+|" + "|".join(WORDS) + ")"
CODE = r"[\w]+(?:[.-][\w]+)*"
ISO = r"\d{4}-\d{2}-\d{2}"
REPLACED_CLAIM = r"(?:export limit|export cap|injection limit|approved (?:ac )?capacity)"
PERMIT_REFERENCE = re.compile(
    rf"(?:(?:the )?(?:(?:earlier|prior|previous) )?(?:utility |grid )?(?:permit|approval|decision|letter) )?(?P<id>{CODE})"
    rf"(?:,?\s+(?P<paren>\()?(?:revision|rev\.?)\s+(?P<revision>{CODE})(?(paren)\)))?"
    rf"(?:,?\s+dated\s+(?P<date>{ISO}))?(?:,?\s+(?:for )?(?P<claim>{REPLACED_CLAIM})(?: only)?)?", re.I)
PROJECT_CODE = rf"\bproject(?: (?:id|code|number|reference))?\s*(?:[:=#]\s*|\s+)(?:is )?({CODE})\b"
ENTITY_CODE = re.compile(rf"\b(?:project|permit|approval|option|candidate|alternative|section|plane|revision|rev\.?)"
                         rf"\s+(?=[\w.-]*\d)(?=[\w.-]*[a-z]){CODE}\b", re.I)
HAZARD = re.compile(r"\b(?:interlocks?|hazard\w*|unsafe|trip(?:s|ped|ping)?|derat\w*|suspens\w*|suspend\w*|"
                    r"emergency|danger\w*|shut[ -]?down|fire|safety|overcurrent|overvoltage)\b|"
                    r"(?<!\w)(?<!\w[-.])-?(?:\d+(?:\.\d+)?|\.\d+)\s*(?:m?A|k?V|Hz|°C)\b|[<>≤≥]", re.I)
MEASURE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*(?:W|kW|MW)"
METER = r"(?:\s+at (?:the )?(?:revenue )?meter)?"
METER_ID = r"at (?:the )?(?:(?:revenue )?meter|poi|pcc)(?: id)?\s+([\w.-]+)"
REVIEW = r"\b(?:document[ -]only (?:review|assessment|audit)|(?:desk|desktop|document|documentary) review only)\b"
NO_STARTS = (r"\b(?:no|never|do not|must not|prohibit(?:ed|ions?)?[:=]?)\s+(?:further |any )?(?:native )?"
             r"(?:starts?|runs?|simulate\w*|simulations?|launch\w*|execute\w*)\b")


def titles(roles):
    return {prefix + role for prefix in ("", "signed ", "issued ", "formally issued ") for role in roles}


def _title(token):
    return key(re.sub(r"[()\[\]:,#–—·•|/]", " ", token.value).replace("’s", "").replace("'s", ""))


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
        if UNSAFE.search(title) and not _use_hold(title) and any(re.search(rf"\b{role}\b", title) for role in roles):
            return kind
    return None


def _natural(name, token, value):
    return name, cited(token.part(value), token)


def _project_codes(text, heading):
    for match in re.finditer(PROJECT_CODE, text, re.I):
        if match[1].casefold() not in {"owner", "lifetime", "site", "scope", "design", "manager", "and", "is", "at", "shall", "must", "with"}:
            yield match[1]
    if heading:
        boundary = r"(?=\s*(?:$|[,;|·•—–]|[\[(]?(?:rev|revision|signed|issued|dated)\b))"
        for match in re.finditer(rf"[\[(]({CODE})[\])]|\s+[—–·•]\s*({CODE}){boundary}", text, re.I):
            code = match[1] or match[2]
            if key(code) not in {"signed", "issued", "approved", "draft", "final", "owner", "utility"} and not re.fullmatch(ISO, code):
                yield code


def _metadata(token, heading=False):
    text = token.value
    for code in dict.fromkeys(_project_codes(text, heading)):
        yield _natural("project", token, code)
    if match := re.search(rf"\b(?:revision|rev\.?)\s*[:#=]?\s+({CODE})\b", text, re.I):
        if match[1].casefold() not in {"memo", "memorandum", "authorization", "instruction", "instructions", "study", "of", "for"}:
            yield _natural("revision", token, match[1])
    if match := re.search(rf"\b(?:permit|approval|decision) (?:id |number |no\.? |#)?({CODE})\b", text, re.I):
        if re.search(r"\d", match[1]) or match[1].isupper():
            yield _natural("permit id", token, match[1])
    for match in re.finditer(rf"\b(issued?|signed|dated|issue date)(?: on)?\s*[:=]?\s*({ISO})\b", text, re.I):
        yield _natural("signed on" if key(match[1]) == "signed" else "issue date", token, match[2])
    party = rf"\b(issuer|(?:signed|issued)(?: (?:on )?{ISO})? by)\s*[:=]?\s+(.+?)"
    boundary = rf"(?=\s+(?:on {ISO}|for project|(?:and )?(?:signed|issued|dated)\b)|[,;|·•—–]|$)"
    for match in re.finditer(party + boundary, text, re.I):
        label = "issuer" if key(match[1]) == "issuer" else match[1].split()[0].lower() + " by"
        yield _natural(label, token, match[2])
    if match := re.search(rf"\bsite(?: id)?\s*[:=]?\s+({CODE})\b", text, re.I):
        yield _natural("site", token, match[1])


def _identity(entries):
    for name, token in entries:
        if not name and title_kind(token):
            yield name, token
            yield from _metadata(token, True)
            if purpose := re.search(r"\bowner (as[ -]built|revision|design) (?:mandate|instruction)\b", token.value, re.I):
                yield _natural("purpose", token, purpose[1])
        elif name == "instrument details":
            yield from _metadata(token)
        elif name in SIGNATURE and (match := re.fullmatch(rf"(.+?) (?:on |dated )({ISO})", token.value, re.I)):
            yield _natural(name, token, match[1])
            yield _natural("issue date" if name == "issued by" else "signed on", token, match[2])
        else:
            yield name, token
            if name in INSTRUCTION | {"owner context", "study terms", "grid statement"}:
                for code in _project_codes(token.value, False):
                    yield _natural("project", token, code)


POINT_NAME = r"(?:(?:revenue )?meter|poi|pcc|point of (?:inter)?connection)"
POINT_TEXT = rf"\b{POINT_NAME}(?: id)?(?: is)?\s+((?!(?:is|at|shall|must|may|for|and|has|export|injection|limit|effective|active)\b){CODE})\b"
CONTROL_TEXT = re.compile(
    rf"(?:both |the |each of (?:the )?)?(?:(?:commissioned|installed|plant|export) )*(?:controllers?|limiters?) "
    rf"(?P<names>{CODE}(?:(?:,\s*(?:and )?| and | & )(?:controller )?{CODE})*) "
    r"(?:(?:are|is|were|was|have been|has been|both|each|all|now|export|limits?|setpoints?|settings?) )*"
    rf"(?P<verb>commissioned|installed|configured|set|saved|verified|programmed|recorded) "
    rf"(?:to limit (?:active )?(?:export|injection) )?(?:at|to|for) (?P<value>{MEASURE})(?: each)?", re.I)
GRID_LINK = (r"(?:(?:is|are|was|shall be|must be|shall|must|may|approved|permitted|limited|capped|set|fixed|"
             r"not|exceed|exceeds|at|to|of|up to|maximum|cap|limit|rating|output|power|for|a|an)\s+)*")


def _power_reading(text):
    if re.search(r"\b(?:requested|proposed|target|pending|import|reactive|denied|not(?! exceed\b)|would)\b", text, re.I):
        return None
    if match := re.fullmatch(rf"(?:the )?(?:inverter )?apparent (?:power|capacity) {GRID_LINK}([\d.]+\s*[kM]?VA)", text, re.I):
        return "apparent power", match[1]
    terminal = re.fullmatch(rf"(?:the )?(?:inverter )?terminals? (?:ac |active )?{GRID_LINK}({MEASURE})", text, re.I)
    terminal = terminal or re.fullmatch(rf"(?:the )?(?:inverter |active )?(?:output |power )?{GRID_LINK}({MEASURE}) at (?:the )?(?:inverter )?terminals?", text, re.I)
    if terminal:
        return "inverter terminal output", terminal[1]
    capacity = r"(?:installed |plant )?(?:ac )?(?:plant |nameplate )?capacity"
    prefix = r"(?:(?:the )?(?:utility|grid operator|network operator|we) )?(?:hereby )?"
    approval = rf"{prefix}(?:approves?|permits?|approved|permitted) (?:an? |the )?"
    match = re.fullmatch(rf"(?:the )?{approval}({MEASURE})(?: of)? {capacity}", text, re.I)
    match = match or re.fullmatch(rf"(?:the )?(?:{approval})?{capacity} {GRID_LINK}({MEASURE})(?: ac)?", text, re.I)
    if match and re.search(r"\b(?:approv\w*|permit\w*)\b", text, re.I):
        return "approved capacity", match[1]
    flow = r"(?:net |active |power |electricity )*(?:injection|export)(?: of active power)?"
    if re.fullmatch(rf"(?:no|zero)[ -]{flow}(?: (?:is )?(?:required|allowed|permitted|mandatory|enforced))?", text, re.I):
        return "export limit", "0 kW"
    match = re.fullmatch(rf"(?:the )?(?:{approval})?(?:maximum |permitted |approved )?{flow} {GRID_LINK}({MEASURE}|zero)", text, re.I)
    match = match or re.fullmatch(rf"{approval}(?:up to |a maximum of )?({MEASURE})(?: of)? {flow}", text, re.I)
    if match and re.search(r"\b(?:limit\w*|cap\w*|maximum|exceed|permits?|permitted|approv\w*)\b", text, re.I):
        return "export limit", "0 kW" if key(match[1]) == "zero" else match[1]
    return None


def _grid_readings(token):
    text = re.sub(rf"^for {PROJECT_CODE},?\s+|,?\s+for {PROJECT_CODE}$", "", token.value, flags=re.I)
    permit = re.fullmatch(rf"under permit ({CODE})(?: revision ({CODE}))?,? (.+)", text, re.I)
    if permit:
        yield _natural("permit id", token, permit[1])
        if permit[2]:
            yield _natural("revision", token, permit[2])
        text = re.sub(r" at (?:the )?inverter terminals$", "", permit[3], flags=re.I)
        text = re.sub(r"\bcapacity remains ", "capacity is ", text, flags=re.I)
    if start := re.search(rf",? effective from ({ISO})$", text, re.I):
        yield _natural("effective from", token, start[1])
        text = text[:start.start()]
    text = re.sub(r"(\d\s*[kM]?W) of active (?:power|export)\b", r"\1", text, flags=re.I)
    period = re.search(rf"\b(?:effective|valid)(?: period)? (?:is )?({DATES})\b", text, re.I)
    if period:
        yield _natural("effective period", token, period[1])
        text = (text[:period.start()] + text[period.end():]).strip(", ")
    if not text:
        return
    point = re.search(POINT_TEXT, text, re.I)
    if point:
        prefix = re.sub(r"\b(?:at|on|for|through) (?:the )?$", "", text[:point.start()], flags=re.I)
        text = (prefix.rstrip(", ") + " " + text[point.end():].lstrip(", ")).strip()
        if text.lower() in {"", "the"}:
            yield _natural("meter id", token, point[1])
            return
    text = re.sub(r"\s+at (?:the )?(?:revenue )?meter\b", "", text, flags=re.I)
    suffix = " at meter " + point[1] if point else ""
    if control := CONTROL_TEXT.fullmatch(text):
        names = re.split(r",\s*(?:and )?| and | & ", control["names"], flags=re.I)
        if len(set(names)) != len(names) or any(key(name) in {"import", "proposed", "reactive", "target"} for name in names):
            yield "ambiguous controllers", token
            return
        saved = re.search(r"\b(?:commissioned|installed|saved)\b", text, re.I)
        label = "saved controller limit" if saved else "controller setting"
        for name in names:
            part = cited(token.part(control["value"] + suffix), token, token.part("controller " + name))
            yield label, part
    elif reading := _power_reading(text):
        name, value = reading
        yield _natural(name, token, value + suffix if name in INJECTION else value)
    else:
        yield "unrecognized grid statement", token


def _grid_statement(token):
    parts = re.split(r"(?:,\s*(?:and )?|\s+(?:and|but|while)\s+)(?=(?:the )?(?:active (?:power )?(?:injection|export)|"
                     r"apparent power|inverter terminal|(?:approved )?ac capacity|export (?:is |cap|limit)))", token.value, flags=re.I)
    if len(parts) == 1 or not re.search(r"\d\s*[kM]?(?:W|VA)\b", parts[0], re.I):
        yield from _grid_readings(token)
        return
    for part in parts:
        yield from _grid_readings(cited(token.part(part), token))


def _grid_clause(token):
    text = token.value
    if re.fullmatch(r"(?:this |the )?limit applies to aggregate injection(?:, even when (?:the )?plant operates more than one converter)?|"
                    r"(?:please )?file this signed copy in place of (?:the )?earlier letter|"
                    r"it is not the injection setting", text, re.I):
        return "grid context", token
    if match := re.fullmatch(r"(?:the )?inverter nameplate reads ([\d.]+\s*[kM]?VA)", text, re.I):
        return _natural("apparent power", token, match[1])
    if re.search(r"\b(?:controller[s]?|limiters?|capacity|injection|export|terminals?|apparent power|revenue meter|poi|pcc|effective|valid)\b", text, re.I):
        readings = tuple(_grid_statement(token))
        if any(name in GRID_FIELDS for name, value in readings):
            return "grid statement", token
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


def _detail_clause(token):
    if re.fullmatch(rf"{CODE},?\s+for {REPLACED_CLAIM}(?: only)?", token.value, re.I):
        return "permit reference tail", token
    if not re.match(rf"^(?:(?:signed|issued)(?: on)? {ISO}|(?:this )?(?:permit|approval) (?:id |number )?{CODE}\b|"
                    rf"(?:for )?{PROJECT_CODE}[,.]?$|(?:this (?:letter|mandate|instrument) )?(?:was |is )?(?:signed|issued) by )",
                    token.value, re.I):
        return None
    if tuple(_metadata(token)):
        return "instrument details", token
    return None


def clause(name, token):
    if not name and title_kind(token):
        return name, token
    if name in INSTRUCTION | {""}:
        if _nonoperative(token.value):
            return "operative restriction", token
        safety_text = re.sub(rf"^under permit {CODE}(?=\s+we approve\b)", "", token.value, flags=re.I)
        safety_text = ENTITY_CODE.sub("", safety_text)
        if HAZARD.search(safety_text) or _unrecognized_control(token.value):
            return "unrecognized safety clause", token
    if not name and (detail := _detail_clause(token)):
        return detail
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
    if name or token.key in {"no deductions", "no further deductions"}:
        return name, token
    if match := re.fullmatch(r"(?:this (?:(?:letter|decision|permit|approval|instrument) )?)?(?:supersedes|replaces|corrects) (.+)", token.value, re.I):
        return _natural("supersedes", token, match[1])
    if re.search(rf"\b(?:{ONLY}|compare|evaluate|reconstruct|revise)\b|{REVIEW}", token.value, re.I):
        return _owner_clause(token)
    if re.search(r"\b(?:locked|immutable|unchanged|prohibited|forbidden|not allowed|must not change)\b", token.value, re.I):
        return "operative restriction", token
    if result := _grid_clause(token):
        return result
    return _owner_clause(token)


ONLY = r"(?:study|analysis|simulation|sensitivity|modelling|modeling)[ -]only"
LOSS = r"(?:(?:observed |measured |baseline |inverter )*(?:loss(?:es)?|clipping|curtailment|IL_Imax|IL_Pmax))"
LOSS_PAIR = rf"{LOSS}(?:\s*(?:/|or|and)\s*{LOSS})?"
INDEPENDENT = (rf"(?:regardless of (?:whether )?(?:any )?{LOSS}(?: (?:is|are) (?:observed|present))?|"
               rf"independent(?:ly)? of {LOSS_PAIR}|(?:even (?:if|when|with)|despite) (?:(?:zero|no) {LOSS_PAIR}(?: (?:is|are) observed)?|"
               rf"(?:the )?{LOSS_PAIR} (?:is|are|was|were|at|remains?|equals?|reads?|=) (?:zero|0(?:\.0+)?|absent|not observed)))")
RECOVERY = re.compile(r"\b(?:recover(?:ed|y|ing|s)?|recaptur\w*|avoid(?:ed|ing)?|mitigat\w*|reduc\w*)\b.{0,35}"
                      rf"\b{LOSS}\b|\b{LOSS}\b.{{0,30}}\b(?:recover\w*|recaptur\w*)\b", re.I)
RESTRICTED_USES = r"recommend\w*|construct\w*|build\w*|quot(?:e|ing|ation)\w*|procurement|selection"
DENIAL = r"no|not|never|without|withheld|withhold\w*|prohibit\w*|forbid\w*|barred|excluded|restricted|on hold"
CONTEXT = re.compile(r"\b(?:deliver\w*|historical\w*|warrant(?:y|ies)|vendor proposal|prior year|last year|year[ -]end|cash flows?|"
                     r"layouts?|rows?|tables?|two[ -]up|across|aisles?|pitch|tilt|azimuth|sections?|planes?|"
                     r"conductors?|cables?|routes?|wiring|rewir\w*|strings?|groups?|trackers?|inverters?|modules?|"
                     r"equipment|as[ -]?built|retrofit|schedules?|baseline|retained|invariants?)\b", re.I)
REQUEST = re.compile(r"^(?:(?:we|i|(?:the )?(?:owner|client|applicant)) )?(?:hereby )?"
                     r"(?:requests?|seeks?|proposes?|appl(?:y|ies) for|await(?:s|ing)?)\b|"
                     r"^(?:this (?:letter |document |instrument )?is (?:only )?(?:a )?|a )?(?:proposal|request) (?:to|for)\b|"
                     r"\b(?:approval|consent|authori[sz]ation) (?:is )?(?:requested|sought)\b", re.I)
AWAITING = re.compile(r"\b(?:subject to|awaiting|pending|requires?) (?:the )?(?:owner |utility )?"
                      r"(?:approval|consent|authori[sz]ation)\b", re.I)
DENIED_ACTION = re.compile(r"\b(?:do not|cannot|never|not) (?:hereby )?(?:authori[sz]e|permit|approve|compare|evaluate)\b", re.I)
STUDY_ACTION = re.compile(r"\b(?:simulat\w*|compar\w*|evaluat\w*|study|analysis|starts?|launch\w*|runs?)\b", re.I)


def _nonoperative(text):
    if REQUEST.search(text):
        return True
    if AWAITING.search(text) or DENIED_ACTION.search(text):
        return not _use_restriction(text)
    return False


def _use_hold(text):
    return re.search(rf"\b(?:{RESTRICTED_USES})\b", text, re.I) and re.search(rf"\b(?:{DENIAL})\b", text, re.I)


def _use_restriction(text):
    action = re.split(r"\b(?:pending|until|before|after|subject to|for (?:this|the) study)\b", text, maxsplit=1, flags=re.I)[0]
    return _use_hold(action) and not STUDY_ACTION.search(action)


def _unrecognized_control(text):
    if re.search(r"\b(?:until further|may (?:not )?proceed|must cease|work stoppage|cease work|embargo|moratorium)\b", text, re.I):
        return not _independent(text)
    if re.search(r"\b(?:shall|must|may) not exceed\b", text, re.I):
        return not re.search(r"\b(?:export|injection|starts?|simulations?|launches|runs?)\b", text, re.I)
    if re.search(r"\b(?:rating|maximum|minimum|limit|cap)\b.*\d", text, re.I):
        return not re.search(r"\b(?:export|injection|controller|apparent|terminal|capacity|starts?|simulations?|launches|runs?|budget)\b", text, re.I)
    if not re.search(r"\b(?:prohibit\w*|forbid\w*|not (?:allowed|permitted)|must not|shall not|do not|never)\b", text, re.I):
        return False
    known = rf"{RESTRICTED_USES}|change\w*|substitut\w*|replac\w*|rewir\w*|simulat\w*|starts?|launch\w*|runs?|export|injection|recover\w*"
    return not re.search(rf"\b(?:{known})\b", text, re.I)


def _whole_study(text):
    return re.fullmatch(rf"(?:(?:this |the )?(?:(?:whole|entire) )?(?:study|comparison|analysis|exercise|project|all options) "
                        rf"(?:(?:is|are|remains?) )?)?(?:for )?{ONLY}(?: (?:for )?(?:the )?(?:whole|entire) study)?", text, re.I)


def _independent(text):
    if not re.search(INDEPENDENT, text, re.I):
        return False
    positive = r"(?:compare|evaluate|assess)\b|(?:compar\w*|evaluat\w*|study|analysis|allocation|revision)\b.*\b(?:authori[sz]ed|permitted|approved|allowed|may proceed)"
    return re.search(rf"\b(?:{positive}|(?:authori[sz]e[sd]?|permit[s]?|approve[sd]?|allow[s]?)\b.*\b(?:compar\w*|study|analysis|revision|allocation))\b", text, re.I)


def _study_clause(token):
    text = token.value
    if re.search(r"\b(?:uncertainty|tolerance)\b", text, re.I) and re.search(r"\b(?:certificate|certification)\b", text, re.I):
        return "study terms", token
    match = re.fullmatch(r"(?:maximi[sz]e|rank (?:options )?by|optimise for|optimize for)\s+(.+)", text, re.I)
    if match and key(match[1]) in OBJECTIVES:
        return _natural("objective", token, match[1])
    if match := re.fullmatch(r"(?:use |take )?(?:(?:option|candidate) )?([\w.-]+) (?:as|is) (?:the )?"
                             r"(?:reference|baseline)(?: option| candidate| design)?", text, re.I):
        return _natural("reference candidate", token, match[1])
    if _whole_study(text):
        return "whole study restriction", token
    if match := re.fullmatch(r"(?:(?:planes?|sections?) )?([\w.-]+(?:,\s*[\w.-]+| and [\w.-]+)*) (?:is |are )?(?:for )?(?:sensitivity|study|analysis)[ -]only", text, re.I):
        return _natural("study only planes", token, match[1])
    if match := re.fullmatch(r"(?:study|sensitivity|analysis)[ -]only (?:for )?(?:planes?|sections?) (.+)", text, re.I):
        return _natural("study only planes", token, match[1])
    if _prose_terms(text):
        return "study terms", token
    if match := re.fullmatch(r"(?:(?:tie |decision )?tolerance|uncertainty) (?:of |is )?(.+)", text, re.I):
        return clause(*_natural("tolerance", token, match[1]))
    return None


def _owner_clause(token):
    text = token.value
    if re.search(REVIEW, text, re.I):
        return "operative instruction", token
    if RECOVERY.search(text):
        return "operative restriction", token
    if _independent(text):
        return "operative instruction", token
    if re.search(INDEPENDENT, text, re.I):
        return "owner context", token
    if _use_hold(text):
        return "operative restriction", token
    if re.match(rf"^(?:and )?{CODE}\s*\(", text, re.I):
        return "owner context", token
    if re.search(r"\b(?:compare|evaluate|reconstruct|revise|instructs?|"
                 r"authori[sz]es? (?:an? |the )?(?:comparison|revision|design|study|analysis|reconstruction))\b", text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:design|simulate|assess|model|verify|review)\b", text, re.I) and not re.match(r"design options\b", text, re.I):
        return "operative instruction", token
    if result := _study_clause(token):
        return result
    if re.search(r"\b(?:authori[sz]es?|(?:comparison|study) is authori[sz]ed)\b", text, re.I):
        return "operative instruction", token
    if re.search(rf"\b{ONLY}\b", text, re.I) or _positive_analysis(text):
        return "operative restriction", token
    if result := _labelled(token):
        return result
    return _instruction(token)


def _instruction(token):
    text = token.value
    if re.match(r"^use [\w.-]+ as (?:the )?reference (?:option|candidate)\b|"
                r"^for [\w.-]+ (?:add|transfer|disconnect|isolate)\b", text, re.I):
        return "operative instruction", token
    if re.fullmatch(r"(?:this )?letter covers (?:the )?\w+ scope only|neither allowance can be carried to the other study|"
                    r"[\w.-]+ keeps (?:the )?(?:entire )?installed plant in service and entails no new purchase|"
                    r"we need a firm replacement quote before committing funds", text, re.I):
        return "operative restriction", token
    if re.match(REVIEW, text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:(?:we|i|(?:the )?owner) )?(?:hereby )?(?:authori[sz]es?|approves?|instructs?|compare|"
                r"evaluate|assess|study|design|reconstruct|revise|replace|substitute|change|adjust|set|simulate|model|review|verify|"
                r"increase|decrease|reduce|raise|lower|rotate|move|vary)\b", text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:for )?(?:(?:option|candidate|alternative) )?[\w.-]+(?:,|:)? (?:may (?:only )?|shall )?"
                r"(?:replace|substitute|override|change|adjust|increase|decrease|reduce|raise|lower|rotate|move|set|vary)s?\b", text, re.I):
        return "operative instruction", token
    if re.match(r"^(?:keep|retain|preserve|lock(?:ed)?|freeze|do not|must not|never|no|prohibit(?:ed)?|forbid|only|leave)\b", text, re.I):
        return "operative restriction", token
    disclosure = re.match(r"^(?:report|disclose|show|list|(?:this|it) is not)\b", text, re.I)
    if disclosure and any(re.search(pattern, text, re.I) for pattern in TARGETS.values()):
        return "owner context", token
    if CONTEXT.search(text) and not re.search(r"\b(?:maximum|minimum|rating|rated|must|shall|limit)\b", text, re.I):
        return "owner context", token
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
    if inline := re.search(r"(?:^| )by (.+)$", description):
        _check_party("by", inline[1], roles)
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
    require(not any(re.search(r"\b(?:superseded by|obsolete revision)\b", token.key) for _, token in entries),
            "superseded or obsolete revision: supply the current instrument")
    require(not UNSAFE.search(heading) and not any(UNSAFE.search(token.key) for name, token in entries
                                                  if name not in INSTRUCTION - ACTION and not _use_hold(token.value)),
            "unissued or revoked instrument: check signature, unsigned draft or invalid status")
    require(not re.search(r"\b(?:proposal|proposed(?! (?:changes|layouts|options|designs)\b)|preliminary|application|request|copy|copied|example)\b", heading),
            "proposal is not an issuing instrument")
    for name, token in entries:
        if name in INSTRUCTION | {"owner context", "study terms", "grid statement", ""}:
            require(not _nonoperative(token.value), "a request is not an operative decision at " + token.locator)
    _instrument_details(entries)
    _affirmed(entries, roles, heading)
    evidence = DETAILS | REVISION | {"date", "document id", "site", "site name"}
    return cited(proof, project, *(token for name, token in entries if name in evidence and token is not proof))


def _instrument(book, entries, roles, fields):
    if roles == OWNER:
        entries = tuple(_identity(_owner_entries(entries)))
    validate_scope(entries, book.project)
    revision = one(entries, REVISION)
    require(not revision or book.source.revision in {"unversioned", revision.value}, "revision differs from document")
    proof = _proof(entries, roles)
    reject_unknown(book, entries, fields | {"site", "site name"}, {proof.key})
    if site := one(entries, {"site", "site name"}):
        book.add(cited(site, proof), "site", site.value, "declared", "project", book.project, "project")
    return entries, proof


def _setting(name, token):
    units = {"VA", "kVA", "MVA"} if name in APPARENT else {"W", "kW", "MW", "%"}
    match = NUMBER.fullmatch(token.value)
    require(match and match[2] in units, "incompatible_units: clarify non-operative grid setting")
    value = scaled(match[1], "1")
    require(value >= 0 and (match[2] != "%" or value <= 100), "invalid grid setting")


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
        expanded = []
        for name, token in _identity(shared + section):
            if name == "grid statement":
                expanded.extend(_grid_statement(token))
            elif name == "permit reference tail":
                if expanded and expanded[-1][0] == "supersedes" and re.search(r"\brev$", expanded[-1][1].value, re.I):
                    label, head = expanded.pop()
                    expanded.append((label, cited(head.part(head.value + ". " + token.value), head, token)))
                else:
                    expanded.append(("unrecognized grid statement", token))
            else:
                expanded.append((name, token))
        yield _grid_role(section), tuple(expanded)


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


def _decision_date(entries):
    issued = one(entries, ISSUE_DATES | DOCUMENT_DATES | {"date"}) or one(entries, SIGN_DATES)
    return issued.value if issued else None


def _precedence(entries, earlier):
    current, prior = _decision_date(entries), _decision_date(earlier)
    require(not prior or current and current >= prior, "correction predates superseded permit or lacks issue date")
    issuer, previous = _issuer_identity(entries), _issuer_identity(earlier)
    require(issuer and issuer == previous, "correction issuer differs from superseded permit; identify the same utility")


def _matches_permit(book, entries, scope, reference):
    identity = _decision_identity(entries)
    if book.project != scope or not identity or identity.value != reference["id"]:
        return False
    revision = one(entries, REVISION)
    actual = revision.value if revision else book.source.revision
    if reference["revision"] and reference["revision"] != actual:
        return False
    return not reference["date"] or reference["date"] == _decision_date(entries)


def _correction(book, entries, previous, decisions):
    match = PERMIT_REFERENCE.fullmatch(previous.value)
    error = "ambiguous superseded permit at " + book.source.source_id + ":" + previous.locator
    require(match, error)
    if match["date"]:
        prior = date.fromisoformat(match["date"]).isoformat()
        current = _decision_date(entries)
        require(current and current >= prior, "correction predates cited issue or lacks issue date at " + previous.locator)
    targets = [(other, section) for other, section in decisions
               if _matches_permit(other, section, book.project, match)]
    replacements = _approval_facts(book, entries)
    if match["claim"]:
        field = "approved_capacity" if key(match["claim"]) in APPROVAL else "export_limit"
        replacements = tuple(fact for fact in replacements if fact.field == field)
    require(replacements and not book.diagnostics, "incomplete grid correction")
    if not targets:
        signed = any(name in SIGNATURE - {"issued by", "signatory", "signed for"} or not name and token.key.startswith("signed ")
                     for name, token in entries)
        dated = one(entries, ISSUE_DATES | DOCUMENT_DATES | {"date"})
        require(len(decisions) == 1 and (signed or dated), error)
        return
    require(len(targets) == 1 and book is not targets[0][0], error)
    target, earlier = targets[0]
    _precedence(entries, earlier)
    for replacement in replacements:
        matching = [fact for fact in _approval_facts(target, earlier) if fact.context == replacement.context]
        require(matching, "no matching superseded approval for " + replacement.field + " at " + previous.locator)
        for fact in matching:
            yield fact.fact_id, replacement.fact_id


def corrections(permits):
    decisions = [(book, section) for book, entries in permits for roles, section in _grid_sections(entries)
                 if roles == UTILITY]
    replaced = {}
    for book, entries in decisions:
        previous = one(entries, {"supersedes"})
        if not previous:
            continue
        for target, replacement in _correction(book, entries, previous, decisions):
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


PERCENT = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)\s*(?:%|percent\b|fraction\b|p\.u\.)"
VALUE_LINK = r"\s*(?:(?:is|of|at|to|equals?|as of)\s+|[:=]\s*)?"
RATES = {
    "discount rate": r"(?:real |annual )?discount(?:ing)?(?: rate)?",
    "degradation": r"(?:annual )?(?:energy |output |module )?degradation(?: rate)?",
    "tariff escalation": r"(?:annual )?tariff (?:escalation|growth|escalator)",
    "opex escalation": r"(?:annual )?(?:opex|operating costs?) (?:escalation|growth|escalator)",
}
TARGETS = {
    "incremental npv": r"(?:incremental )?(?:npv|net present value)|discounted incremental value",
    "year 1 revenue": r"(?:first[ -]year|year[ -]?(?:1|one)) (?:net )?(?:revenue|settlement)",
    "e grid": r"(?:annual )?e[ _-]grid|energy[ -]only|(?:annual |signed |net |exported )+(?:grid )?energy|grid energy",
}
RANKING = (r"\b(?:maximi[sz]e|(?:rank|select)(?: (?:the )?(?:options|alternatives|candidates))? by|optimi[sz]e for|"
           r"(?:objective|criterion)(?: is| of)?|(?:evaluate|compare)\b[^;.!?]*?\b(?:on|by))"
           r"(?:\s*[:=]\s*|\s+)(?:the )?(?:highest )?")
HORIZON = re.compile(r"\b(\d+)[ -]years? (?:horizon|study|analysis|valuation|npv|cash[ -]?flows?|period|lifetime)\b|"
                     r"\b(?:horizon|study period|analysis period|lifetime|over) (?:of |is )?(?:a )?(\d+)[ -]years?\b"
                     r"(?! (?:of )?(?:histor\w*|warranty|age|delivery|service|operation)\b)", re.I)
UNCERTAINTY = r"(?:tie |decision )?(?:uncertainty|tolerance|threshold|band)"
ABSOLUTE = r"(?:[A-Z]{3}\s+[\d,.]+|[\d,.]+\s*(?:[kM]?Wh|[A-Z]{3}))\b"


def _ranking_terms(text):
    negated = r"\b(?:not|no|without) (?:an? )?$"
    for name, pattern in TARGETS.items():
        for match in re.finditer(rf"{RANKING}(?:{pattern})\b(?! degradation)", text, re.I):
            if not re.search(negated, text[:match.start()], re.I):
                yield "objective", name
    for match in re.finditer(r"\benergy[ -]only (?:comparison|study)\b", text, re.I):
        if not re.search(negated, text[:match.start()], re.I):
            yield "objective", "e grid"


def _horizons(text):
    for match in HORIZON.finditer(text):
        if match[0].lower().startswith("over "):
            clause = re.split(r"[,;.]|\b(?:evaluate|compare|calculate|discount|value|model)\b", text[:match.start()], flags=re.I)[-1]
            clause = re.sub(r"\b\d+[ -]year warranty\b", "", clause, flags=re.I)
            if re.search(r"\b(?:histor\w*|warranty|age|delivery|delivered|service)\b", clause, re.I):
                continue
        yield "study years", match[1] or match[2]


def _prose_terms(text):
    terms = list(_ranking_terms(text))
    for name, rate in RATES.items():
        pattern = rf"\b{rate}\b{VALUE_LINK}({PERCENT})|({PERCENT})\s+(?:annual )?{rate}\b"
        for match in re.finditer(pattern, text, re.I):
            terms.append((name, match[1] or match[2]))
    for match in re.finditer(rf"\b(?:valuation(?: date)?|value(?:d)? (?:as of|on)|base date){VALUE_LINK}({ISO})", text, re.I):
        terms.append(("valuation date", match[1]))
    terms.extend(_horizons(text))
    if re.search(UNCERTAINTY, text, re.I):
        for name, numeric in (("relative", PERCENT), ("absolute", ABSOLUTE)):
            pattern = rf"\b(?:{name}(?: {UNCERTAINTY})?|{UNCERTAINTY}(?: (?:is )?{name})?){VALUE_LINK}(?:±|\+/-)?\s*({numeric})|({numeric})\s+(?:{name}|{UNCERTAINTY})\b"
            for match in re.finditer(pattern, text, re.I):
                terms.append((name + " tolerance", match[1] or match[2]))
    starts = re.findall(rf"\b({COUNT})\s+{RUNS}\b", text, re.I)
    total = re.search(rf"\b({COUNT})\s+(?:{RUNS}\s+)?(?:in total|total|overall|combined)\b", text, re.I)
    if starts and total:
        starts = [total[1]]
    terms.extend(("start limit", str(WORDS.index(value.lower())) if value.lower() in WORDS else value) for value in starts)
    return tuple(dict.fromkeys(terms))


def _count(token, suffix):
    if match := re.fullmatch(rf"(?:{LIMIT}\s+)?({COUNT})\s+{suffix}(?: in total| maximum)?", token.value, re.I):
        if match[1].casefold() in WORDS:
            return WORDS.index(match[1].casefold())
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
        if "native" in name and token.key in WORDS:
            return "start_limit", WORDS.index(token.key)
        return "start_limit", _count(token, RUNS)
    if name in REFERENCE:
        return "reference_candidate", identifier(re.sub(r"^(?:option|candidate|alternative) ", "", token.value, flags=re.I))
    if name in ZERO:
        reason = re.sub(INDEPENDENT, "", token.value, flags=re.I)
        require(not RECOVERY.search(reason), "a recovered-loss claim is not independent zero-loss authority")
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
    text = re.sub(r"\s*\([^()]*\)", "", token.value)
    values = re.split(r"\s*[,;|]\s*(?:and\s+)?|\s+(?:and|versus|vs\.?|against|with|relative to)\s+", text, flags=re.I)
    subjects = [identifier(re.sub(r"^(?:planes?|sections?|options?|candidates?|alternatives?|designs?)\s+", "", item, flags=re.I))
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
    return value if name in PRIMARY | {"operative restriction", "owner context"} else label + value


def _operative(entries, text):
    lines = text.splitlines()
    previous = None
    result = ""
    for name, token in entries:
        if name not in INSTRUCTION | {"owner context"}:
            continue
        location = re.match(r"line:(\d+)(?::char:(\d+))?", token.locator)
        line = int(location[1]) if location else None
        fragment = lines[line - 1][int(location[2] or 1) - 1:] if line and line <= len(lines) else ""
        if result:
            result += "; " if line and line == previous and name == "operative restriction" and not result.endswith(".") else "\n"
        result += _instruction_text(name, token, fragment)
        previous = line
    return result


def _launch_restriction(book, entries, evidence):
    if re.search(REVIEW, evidence.value, re.I):
        limits = [token for name, token in entries if name in STARTS]
        if not limits:
            book.add(evidence, "start_limit", 0, "approved", "project", book.project, "project")
        elif any(not re.fullmatch(rf"(?:{LIMIT} )?(?:0|zero)(?: {RUNS})?", token.value, re.I) for token in limits):
            book.issue(evidence, "document-only review conflicts with a nonzero start budget")
    elif re.search(NO_STARTS, evidence.value, re.I):
        book.issue(evidence, "prohibited owner action")


def _authorize(book, entries, proof, text):
    clauses = [token for name, token in entries if name in INSTRUCTION | {"owner context"}]
    if _heading(_title(proof), MEMOS):
        if not any(name in ZERO for name, token in entries):
            book.issue(proof, "missing affirmative independent zero-loss basis")
        return
    if any(name in ACTION and _affirmative(token) for name, token in entries):
        operative = _operative(entries, text)
        evidence = cited(clauses[0].part(operative), proof, *clauses[1:])
        _launch_restriction(book, entries, evidence)
        conditional = r"\b(?:unless|subject to|conditional on|provided that|pending approval)\b"
        if any(re.search(conditional, token.value, re.I) and not _use_restriction(token.value) for token in clauses):
            book.issue(evidence, "clarify conditional owner instruction before acting")
        if _study_permission(operative) and not any(name in STUDY_ONLY for name, token in entries):
            _restricted_scope(book, evidence)
        book.add(evidence, "authorization", operative, "approved", "project", book.project, "project")
    elif not any(name in ZERO | STUDY_ONLY for name, token in entries):
        book.issue(proof, "missing operative owner instruction")


def _affirmative(token):
    return not re.match(r"^(?:signed|issued|dated|approved on|not|no|do not|never|prohibit|forbid)\b", token.value, re.I)


def _positive_analysis(text):
    positive = re.search(r"\b(?:permit\w*|authori[sz]\w*|allow\w*|may)\b", text, re.I)
    activity = re.search(r"\b(?:sensitivity|simulation|analysis|simulate|analyse|analyze)\b", text, re.I)
    return positive and activity


def _study_permission(text):
    return re.search(rf"\b{ONLY}\b", text, re.I) or _positive_analysis(text) and _use_hold(text)


def _restricted_scope(book, evidence):
    relevant = [part for part in re.split(r"[;\n]|\.(?=\s)", evidence.value)
                if re.search(r"\b(?:sensitivity|analysis|simulation|study[ -]only|model[l]?ing[ -]only)\b", part, re.I)]
    text = " ".join(relevant)
    match = re.search(rf"\b(?:planes?|sections?) ({CODE}(?:(?:,\s*(?:and )?| and )(?:section |plane )?{CODE})*)", text, re.I)
    whole = re.search(r"\b(?:whole|entire) (?:study|comparison)\b", text, re.I)
    if match and not whole:
        _subjects(book, "study only planes", cited(evidence.part(match[1]), evidence))
    elif not whole and re.search(r"\b(?:planes?|sections?)\b", text, re.I):
        book.issue(evidence, "identify study-only planes or specify the entire study")
    else:
        book.add(evidence, "study_only_authority", evidence.value, "study_only", "plane", book.project, "project")


def _comparison(token):
    text = re.sub(r"\s*\([^()]*\)", "", token.value)
    comparison = re.search(rf" (?:against|relative to) (?:the )?(?:retained baseline |reference candidate )?({CODE})$", text, re.I)
    if comparison and re.search(rf"(?<![\w.-]){re.escape(comparison[1])}(?![\w.-])", text[:comparison.start()]):
        text = text[:comparison.start()]
    text = re.sub(r"\b(?:the )?retained baseline (?=\w)", "", text, flags=re.I)
    option = rf"(?:(?:candidate|option|alternative|design) )?{CODE}"
    match = re.search(r"\b(?:comparison of|compare|evaluate|assess)\s+(?:the )?(?:named |proposed )?"
                      r"(?:(?:candidates?|options?|alternatives?|designs?)\s*:?\s+)?"
                      rf"({option}(?:(?:,\s*(?:and )?| (?:and|versus|vs\.?|against|relative to|with) ){option})+)"
                      r"(?=$|[.,;]|\s+(?:for|by|on|in|with|using|to|at|as|over|regardless|even|independent\w*|under|only)\b)", text, re.I)
    if match:
        return cited(token.part(match[1]), token)
    return None


def _owner_entries(entries):
    result = []
    for name, token in entries:
        name, token = clause(name, token)
        if result and name == "owner context" and re.match(rf"^(?:and )?{CODE}\s*\(", token.value, re.I):
            previous, part = result[-1]
            if previous in PRIMARY | OPTIONS and part.value.endswith(","):
                result[-1] = previous, cited(part.part(part.value + " " + token.value), part, token)
                continue
        if name == "objective":
            target = re.sub(r"^(?:maximi[sz]e|highest|rank by) ", "", token.key)
            target = re.sub(r"\s*\((?:energy only|e grid)\)$", "", target)
            if target in OBJECTIVES:
                token = cited(token.part(OBJECTIVES[target]), token)
        result.append((name, token))
    return result


def _basis_terms(entries):
    instructions = [token for name, token in entries if name in INSTRUCTION | ZERO | {"owner context"}]
    for token in instructions:
        if RECOVERY.search(token.value) and not re.search(r"\b(?:no|not|never|without|prohibited|forbidden)\b", token.value, re.I):
            yield "invalid recovery claim", token
            return
    for name, token in entries:
        if name in ZERO or name in INSTRUCTION and _independent(token.value):
            yield "zero loss comparison basis", token
        elif name == "owner context" and re.search(INDEPENDENT, token.value, re.I):
            actions = [part for label, part in entries if label in ACTION and _affirmative(part)]
            if len(actions) == 1:
                combined = actions[0].part(actions[0].value + ". " + token.value)
                if _independent(combined.value):
                    yield "zero loss comparison basis", cited(combined, actions[0], token)


def _owner_terms(entries):
    for name, token in entries:
        if name in ZERO:
            continue
        yield name, token
        if name in OPTIONS and "(" in token.value:
            yield "owner context", token
        if name not in INSTRUCTION | {"study terms", "owner context"}:
            continue
        for term, value in _prose_terms(token.value):
            yield _natural(term, token, OBJECTIVES[value] if term == "objective" else value)
        if reference := re.search(rf"\b(?:use |using (?:the )?(?:installed )?)?({CODE}) (?:as|is) (?:the |our )?(?:retained baseline|reference (?:candidate|option))\b", token.value, re.I):
            yield _natural("reference candidate", token, reference[1])
        elif reference := re.search(rf"\b(?:against|relative to|retained baseline|reference (?:candidate|option) is) (?:the )?(?:retained baseline |reference candidate |option |candidate )?({CODE})", token.value, re.I):
            yield _natural("reference candidate", token, reference[1])
    yield from _basis_terms(entries)


def _candidate_sets(book, entries):
    named = set()
    comparisons = []
    baseline = None
    for name, token in entries:
        try:
            if name in OPTIONS:
                named.update(_subjects_list(token))
            elif name in PRIMARY and (comparison := _comparison(token)):
                comparisons.append((comparison, set(_subjects_list(comparison))))
            if name in OPTIONS | PRIMARY and (match := re.search(r"\bbase\b", token.value, re.I)):
                baseline = _natural("reference candidate", token, match[0])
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
    if baseline and baseline[1].value in named and not any(name in REFERENCE for name, token in entries):
        yield baseline


def owner(book, entries, text):
    entries, proof = _instrument(book, entries, OWNER, OWNER_FIELDS)
    entries = tuple(_owner_terms(entries))
    _authorize(book, entries, proof, text)
    target = one(entries, {"objective"})
    objective = OBJECTIVES.get(re.sub(r"^(?:maximi[sz]e|highest|rank by) ", "", target.key)) if target else None
    candidates = () if _heading(_title(proof), MEMOS) else _candidate_sets(book, entries)
    for name, token in (*entries, *candidates):
        evidence = cited(token, proof)
        try:
            if name == "invalid recovery claim":
                book.issue(token, "recovered-loss claims are not an independent comparison basis")
            elif name in OPTIONS | STUDY_ONLY:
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
    if not any(fact.field in {"candidate", "geometry"} for fact in facts):
        return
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
