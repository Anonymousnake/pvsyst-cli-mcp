"""Freeze cited physical options and solve fixed-plane sites in survey-local axes."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import json
import math
import re
from typing import Literal

from .. import domain
from ..domain.evidence import equivalent
from ..domain.values import Value, finite_number, require
from .electrical import validate_electrical
from .ground import GroundOptions, plan_ground_layout
from .reconcile import ReconciliationIntent, reconcile
from .roof import RoofOptions, plan_roof_layout, roof_holds, validate_roof_revision
from .wiring import propose_wiring


@dataclass(frozen=True, slots=True)
class Field(Value):
    family: Literal["fixed_ground", "ci_roof"]
    tilt_deg: float
    azimuth_deg: float
    width_m: float
    depth_m: float
    elevation_m: float
    pitch_m: float
    module_width_m: float
    module_length_m: float
    columns: int
    rows: int
    wiring_loss: float
    mismatch: float

    def _check(self):
        require(self.columns > 0 and self.rows > 0, "invalid table dimensions")
        require(0 <= self.tilt_deg < 90 and -180 < self.azimuth_deg <= 180, "invalid survey orientation")
        require(self.elevation_m >= 0 and self.pitch_m >= 0, "invalid elevation or pitch")
        require(0 <= self.wiring_loss <= 1 and 0 <= self.mismatch <= 1, "invalid cited loss fraction")
        require(min(self.width_m, self.depth_m, self.module_width_m, self.module_length_m) > 0, "invalid field extent")


def _option(item):
    if item.model_column.startswith("candidate="):
        identifier = item.model_column.removeprefix("candidate=")
        require(identifier and identifier == identifier.strip(), "invalid candidate column")
        return identifier
    return None


def _facts(batch, name, candidate_id, applicability=None):
    return [item for item in batch.facts if item.field == name and _option(item) in (None, candidate_id)
            and (applicability is None or item.applicability == applicability)]


def fact(batch, name, *, scope=None, optional=False, candidate_id=None, applicability=None, revision=None):
    matches = [item for item in _facts(batch, name, candidate_id, applicability) if not scope or item.scope == scope]
    if not matches and optional:
        return None
    require(matches and equivalent(matches), "missing or ambiguous source field: " + name)
    return min(matches, key=lambda item: (item.revision != revision, _option(item) != candidate_id, item.fact_id))


def _decode_geometry(geometry):
    raw = geometry.normalized
    field = domain.decode_value(Field, json.loads(raw))
    require(domain.canonical_bytes(field).decode() == raw, "ambiguous survey geometry")
    return field


def _geometries(batch, candidate_id):
    planes = sorted({item.applicability for item in _facts(batch, "geometry", candidate_id)})
    require(planes, "missing or ambiguous source field: geometry")
    return tuple(fact(batch, "geometry", candidate_id=candidate_id, applicability=plane) for plane in planes)


def field_geometry(batch, *, model=None):
    if model is None:
        require(not any(_option(item) for item in batch.facts if item.field == "geometry"),
                "select the compiled model for option-specific geometry")
        citations = _geometries(batch, None)
    else:
        citations = tuple(model.spec.ledger.cite(plane.geometry_fact_id, "geometry") for plane in model.spec.planes)
        observed = {item.fact_id: item for item in batch.facts}
        require(all(observed.get(item.fact_id) == item for item in citations), "stale geometry citation")
        require(batch.sources == model.spec.ledger.sources, "stale survey sources")
    fields = tuple(map(_decode_geometry, citations))
    if model is not None:
        _check_survey_losses(model, fields)
    return fields[0] if len(fields) == 1 else fields


def _equipment(batch, components, candidate_id):
    entries = []
    for kind, snapshot in zip(("module", "inverter"), components, strict=True):
        citation = fact(batch, "equipment", scope=kind, candidate_id=candidate_id)
        require(snapshot.model == citation.normalized, "equipment document does not match native identity")
        entries.append(domain.Equipment(kind, snapshot.model, snapshot.sha256, citation.fact_id))
    return tuple(entries)


def _plane(batch, geometry, field, quantity, candidate_id):
    plane_id = geometry.applicability
    section = fact(batch, "roof_section", optional=True, candidate_id=candidate_id,
                   applicability=plane_id, revision=geometry.revision)
    if field.family == "fixed_ground":
        require(not section, "unexpected roof authority")
        return domain.Plane(plane_id, field.tilt_deg, field.azimuth_deg, quantity, geometry.fact_id)
    study = fact(batch, "study_only_authority", optional=True, candidate_id=candidate_id,
                 applicability=plane_id, revision=geometry.revision)
    authority = section or study
    return domain.Plane(plane_id, field.tilt_deg, field.azimuth_deg, quantity, geometry.fact_id,
                        authority.fact_id if authority else None)


def _inventory(batch, topology, candidate_id, owner, parent):
    counts = Counter()
    trackers = defaultdict(set)
    for string in topology.strings:
        counts[string.plane_id] += string.module_count
        trackers[string.inverter_id].add(string.mppt)
    for ports in trackers.values():
        require(sorted(ports) == list(range(1, len(ports) + 1)), "cannot renumber sparse physical MPPTs")
    geometry = _active_geometry(batch, topology, candidate_id, owner, parent)
    require(counts.keys() == {item.applicability for item in geometry}, "survey and register plane mismatch")
    fields = tuple(map(_decode_geometry, geometry))
    require(len({field.family for field in fields}) == 1, "mixed site families")
    require(len({(field.wiring_loss, field.mismatch) for field in fields}) == 1,
            "heterogeneous loss fractions require separate evidence and readback")
    planes = tuple(_plane(batch, item, field, counts[item.applicability], candidate_id)
                   for item, field in zip(geometry, fields, strict=True))
    return planes, fields


def _active_geometry(batch, topology, candidate_id, owner, parent):
    geometry = _geometries(batch, candidate_id)
    active = {item.plane_id for item in topology.strings}
    omitted = {item.applicability for item in geometry} - active
    if not omitted:
        return geometry
    instruction = _option_instruction(batch, owner, candidate_id)
    if parent:
        original = parent.execution.model.spec.wiring.topology
        isolated = _routes(instruction, original, topology.strings)[2]
        approved = {item.plane_id for item in original.strings if item.string_id in isolated}
        require(all(item.string_id in isolated for item in original.strings if item.plane_id in omitted),
                "missing circuits on retained plane")
    else:
        approved = {match[2] for match in _DISCONNECT.finditer(instruction.normalized)
                    if match[1] and match[1].lower() in ("section", "plane", "group")}
    require(omitted <= approved, "survey and register plane mismatch")
    return tuple(item for item in geometry if item.applicability in active)


_DENIED = re.compile(r"\b(?:denied|revoked|refused|unauthori[sz]ed|rejected|unsigned|draft|pending|"
                     r"not (?:approved|authori[sz]ed|permitted|signed)|no authori[sz]ation)\b", re.I)
_LEGACY_TILT = re.compile(r"Tilt [\d.]+ deg retain circuits ([a-f0-9]{64})")
_LOCK = (r"(?:lock(?:ed)?|retain(?:ed)?|keep|preserve|unchanged|fixed|freeze|frozen|immutable|"
         r"no changes? to|(?:do not|must not|never|cannot|not to) (?:change|replace|swap|alter|modify|adjust|rewire))")


def _mandate(batch, scope, purpose, candidate_id, authority_id):
    named = [item for item in batch.facts if item.field == "candidate" and item.applicability == scope]
    require(all(_option(item) == item.normalized for item in named), "candidate name and column mismatch")
    if purpose == "as_built":
        require(candidate_id is None, "reconstruct installed wiring without a proposed option")
        named = []
    if named or candidate_id is not None:
        require(candidate_id in {item.normalized for item in named}, "select an explicitly authorized candidate")
    owners = _facts(batch, "authorization", candidate_id, scope)
    if authority_id is not None:
        owners = [item for item in owners if item.fact_id == authority_id]
    require(owners and equivalent(owners), "missing or ambiguous scoped owner authorization")
    owner = min(owners, key=lambda item: item.fact_id)
    actions = {"as_built": r"as[ -]?built|reconstruct\w*|installed|baseline",
               "design": r"design\w*|propos\w*|new build|layout",
               "revision": r"revis\w*|change\w*|replace\w*|swap\w*|retrofit|repower|amend\w*|transfer\w*|rewire|upgrade|"
                           r"add(?:ing)? (?:a |an |one |second |new )*inverter|disconnect\w*|isolat\w*|conductor[ -]only"}
    action = actions[purpose]
    if named and purpose == "design":
        action += r"|compar\w*|alternatives?|options?|stud(?:y|ies)|evaluat\w*"
    for text in (owner.raw, owner.normalized):
        legacy = not named and purpose != "revision" and re.fullmatch(r"owner approval signed [\w.-]+", text, re.I)
        if purpose == "revision":
            legacy = _LEGACY_TILT.fullmatch(text)
        require(not _DENIED.search(text) and (legacy or re.search(rf"\b(?:{action})\b", text, re.I)),
                "owner authorization does not cover " + purpose)
        prohibited = r"launch\w*|runs?|simulat\w*|execut\w*|" + (r"revis\w*" if purpose == "revision" else action)
        require(not re.search(rf"\b(?:no|never|do not|must not|forbid(?:den)?|prohibit(?:ed)?)\s+(?:{prohibited})\b|"
                              rf"\b(?:{prohibited})\s+(?:is |are )?(?:forbidden|prohibited|not allowed)\b",
                              text, re.I), "prohibited owner action")
    return owner


def _option_instruction(batch, owner, candidate_id):
    names = {item.normalized for item in batch.facts if item.field == "candidate"}
    if not candidate_id or len(names) < 2:
        return owner
    other = "|".join(map(re.escape, sorted(names - {candidate_id})))
    qualifier = re.compile(rf"(?<![\w.-])(?:{other})(?![\w-]|\.\w)")
    chosen = _candidate_pattern(candidate_id)

    def scoped(text):
        names_pattern = "|".join(map(re.escape, sorted(names)))
        boundary = (rf"(?:,\s*(?:and\s+)?|\s+(?:and|versus|vs\.?)\s+)"
                    rf"(?=(?:(?:option|candidate)\s+)?(?:{names_pattern})(?![\w-]))")
        clauses = re.split(r"[;\n]|\.(?=\s)|" + boundary, text)
        return "\n".join(clause for clause in clauses if not qualifier.search(clause) or chosen.search(clause))

    return replace(owner, raw=scoped(owner.raw), normalized=scoped(owner.normalized))


def _candidate_pattern(candidate_id):
    return re.compile(rf"(?<![\w.-]){re.escape(candidate_id)}(?![\w-]|\.\w)")


def _unlocked(text, subject):
    key = rf"\b(?:{subject})\b"
    lock = (rf"\b{_LOCK}\b.*?{key}|{key}\s+(?:(?:is|are)\s+|must (?:remain|be)\s+)?{_LOCK}\b|"
            rf"\bno\s+(?:dc\s+)?{key}\s+(?:changes?|swaps?|replacements?|adjustments?)\b|"
            rf"{key}\s+(?:changes?\s+)?(?:prohibited|forbidden|not allowed)\b")
    for clause in re.split(r"[;\n]|\.(?=\s)|\b(?:but|except|then)\b|(?:,|\band)\s*(?=change|set|swap|replace|adjust)",
                           text, flags=re.I):
        require(not re.search(lock, clause, re.I), "locked or retained field: " + subject)


def _signed_target(clauses, key, target, unit, before):
    pattern = (rf"{key}(?:\s+from\s+([+-]?[\d.]+)\s*(deg(?:rees)?|°|m|%)?)?"
               r"\s*(to|=|:|at|of|by)?\s*([+-]?\d+(?:\.\d+)?)(?!\d|\.\d)\s*([a-zA-Z]+|°|%)?")
    values = [(clause, *match) for clause in clauses for match in re.findall(pattern, clause, re.I)]
    units = {"deg": ("deg", "degree", "degrees", "°"), "m": ("m", "metres", "meters"),
             "fraction": ("%", "fraction"), "count": ()}
    for clause, initial, initial_unit, operation, value, suffix in values:
        require(not suffix or suffix.lower() in units[unit], "wrong signed target unit")
        if initial:
            require(before is not None and initial_unit.lower() in units[unit]
                    and math.isclose(float(initial), before * (100 if initial_unit == "%" else 1), rel_tol=1e-12),
                    "wrong signed starting value for " + key)
        amount = float(value) / (100 if suffix == "%" else 1)
        if operation.lower() == "by":
            require(before is not None and unit in ("m", "deg") and suffix, "ambiguous relative target")
            downward = re.search(r"\b(?:decrease|lower|reduce)\b", clause, re.I)
            require(not downward or amount >= 0, "ambiguous relative direction")
            amount = before + (-amount if downward else amount)
        require(math.isclose(amount, target, rel_tol=1e-12), "missing exact signed target for " + key)
    require(values, "missing exact signed target for " + key)


def _authorize(owner, subject, *, target=None, name=None, plane=None, planes=(), unit="deg", locks=None, before=None):
    key = rf"\b(?:{subject})\b"
    for text in (owner.raw, owner.normalized):
        _unlocked(text, locks or subject)
        clauses = re.split(r"[;\n]|\.(?=\s)|\b(?:but|except)\b", text, flags=re.I)
        applicable = [clause for clause in clauses if re.search(key, clause, re.I)]
        if plane and len(planes) > 1:
            applicable = [clause for clause in applicable if re.search(rf"(?<![\w-]){re.escape(plane)}(?![\w-])", clause)
                          or re.search(r"\b(?:all|both) (?:planes|sections|roofs)\b", clause, re.I)]
        require(applicable, "missing signed change: " + subject)
        if target is not None:
            target_key = key
            if plane:
                target_key += rf"(?:\s+(?:of|on|for)\s+(?:(?:plane|section|face)\s+)?{re.escape(plane)}(?![\w.-]))?"
            _signed_target(applicable, target_key, target, unit, before)
        if name is not None:
            require(any(re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)", clause) for clause in applicable),
                    "missing exact signed replacement: " + name)


def _module_layout(owner, before, field, plane, planes, module_replaced):
    if not module_replaced:
        return before
    if (before.module_width_m, before.module_length_m) != (field.module_width_m, field.module_length_m):
        for text in (owner.raw, owner.normalized):
            _unlocked(text, r"geometry|survey|(?:module|panel) (?:dimensions?|size|width|length)")
    for key in ("columns", "rows"):
        if getattr(before, key) != getattr(field, key):
            _authorize(owner, key, target=getattr(field, key), unit="count", plane=plane.plane_id, planes=planes,
                       locks=key + "|geometry|survey|layout|table dimensions")
    return replace(before, module_width_m=field.module_width_m, module_length_m=field.module_length_m,
                   columns=field.columns, rows=field.rows)


def _geometry_changes(owner, prior, planes, fields, module_replaced, conductor):
    old = prior.spec
    active = {plane.plane_id for plane in planes}
    retained = tuple(plane for plane in old.planes if plane.plane_id in active)
    require(tuple(plane.plane_id for plane in planes) == tuple(plane.plane_id for plane in retained),
            "unapproved plane membership change")
    changed = set()
    for plane, field in zip(retained, fields, strict=True):
        before = _decode_geometry(old.ledger.cite(plane.geometry_fact_id, "geometry"))
        layout = _module_layout(owner, before, field, plane, planes, module_replaced)
        if layout != before:
            changed.add("geometry")
        require(replace(layout, tilt_deg=field.tilt_deg, azimuth_deg=field.azimuth_deg, pitch_m=field.pitch_m,
                        wiring_loss=field.wiring_loss, mismatch=field.mismatch) == field, "unapproved survey change")
        for key, subject in (("tilt_deg", "tilt|inclination"), ("azimuth_deg", "azimuth|bearing"),
                             ("pitch_m", "pitch|row spacing")):
            target = getattr(field, key)
            if getattr(before, key) != target:
                _authorize(owner, subject, target=target, before=getattr(before, key), plane=plane.plane_id, planes=planes,
                           unit="m" if key == "pitch_m" else "deg", locks=subject + "|geometry|orientation|survey")
                if key == "pitch_m":
                    require(plane.module_capacity > field.columns * field.rows, "pitch change requires multiple tables")
                changed.add("geometry")
        if field.wiring_loss != before.wiring_loss and conductor:
            require(math.isclose(field.wiring_loss, before.wiring_loss * conductor, rel_tol=1e-12),
                    "conductor loss differs from the signed fixed-route cross-section ratio")
            changed.add("losses")
        elif field.wiring_loss != before.wiring_loss:
            _authorize(owner, r"(?:dc[ -])?(?:wiring|conductors?|cables?|cabling)[ -]loss(?:es)?|dc loss(?:es)?",
                       target=field.wiring_loss, before=before.wiring_loss, unit="fraction",
                       locks="conductors?|cables?|cabling|loss(?:es)?")
            changed.add("losses")
        if field.mismatch != before.mismatch:
            _authorize(owner, "mismatch(?: loss)?", target=field.mismatch, before=before.mismatch,
                       unit="fraction", locks="mismatch|losses")
            changed.add("losses")
    return changed


def _verified_parent(parent):
    require(type(parent) is domain.NativeReceipt, "require a verified parent receipt")
    variant, = (item for item in parent.execution.dependencies if item.role == "variant")
    proofs = {"saved_model": variant.sha256, "dependencies": domain.fingerprint("native-inventory", parent.execution.dependencies),
              "intervals": domain.fingerprint("native-intervals", parent.result_sha256, parent.readback)}
    require(parent.saved_model.saved_sha256 == variant.sha256 and not parent.holds.prohibits("compare")
            and all(item.status == "verified" and item.evidence_sha256 == proofs[item.check] for item in parent.findings),
            "require a verified parent receipt")


def _replacement(owner, before, after):
    subject = "modules?|panels?|PAN" if after.kind == "module" else "inverters?|OND"
    _authorize(owner, subject, name=after.model, locks=subject + "|equipment|components?")
    destination = rf"(?<![\w.-]){re.escape(after.model)}(?![\w-]|\.\w)"
    for text in (owner.raw, owner.normalized):
        if before.model == after.model:
            require(re.search(rf"\b{after.sha256}\b", text), "same-model replacement requires signed component digest")
        clauses = re.split(r"[;\n]|\.(?=\s)", text)
        applicable = [clause for clause in clauses if re.search(rf"\b(?:{subject})\b", clause, re.I)]
        require(any(re.search(rf"(?:\b(?:to|with|by|use|install)\s+|[:=]\s*|\b(?:{subject})\s+){destination}", clause,
                              re.I) and not re.search(rf"{destination}\s+(?:to|with|by|->)\s+", clause, re.I)
                    for clause in applicable), "wrong signed replacement direction")


def _project_reference(text, scope):
    label = r"\b(project(?:[ _-]+(?:code|id|scope|reference|ref))?|scope)\b(\s*[:=#]\s*|\s+)"
    code = rf"({re.escape(scope)}(?![\w-]|\.\w)|[\w.-]+)"
    for match in re.finditer(label + code, text, re.I):
        reference = match[3].rstrip(".")
        if match[1].lower() == "project" and match[2].isspace() and reference.lower() in (
                "baseline", "revision", "as-built", "change", "to", "and", "with", "for", "by", "only"):
            continue
        require(reference == scope, "wrong signed project code")
    return re.search(rf"(?<![\w.-]){re.escape(scope)}(?![\w-]|\.\w)|"
                     r"\b(?:project(?!-)|baseline|as[ -]?built|(?:installed|existing) (?:plant|system|array|installation))\b",
                     text, re.I)


def _parent_reference(text, parent, topology, equipment, owner):
    original = parent.execution.model.spec
    legacy = _LEGACY_TILT.fullmatch(text)
    if legacy:
        require(legacy[1] == original.spec_id, "wrong signed parent reference")
        return
    scoped = _project_reference(text, original.ledger.scope)
    references = set(re.findall(r"\b[a-fA-F0-9]{64}\b", text))
    ids = {"spec": original.spec_id, "run": parent.run_id if references else None}
    labels = r"\b(?:(?:parent|baseline)[ _-]+)?(spec|run)[ _-]*id\b\s*[:=#]?\s*([\w.-]*)"
    for kind, token in re.findall(labels, text, re.I):
        require(token.rstrip(".") == ids[kind.lower()], "wrong signed parent reference")
    other = {topology.topology_id, *(item.sha256 for item in equipment)}
    require(references <= set(ids.values()) | other, "wrong signed parent reference")
    signed_project = owner.model_column == "project" and re.search(
        rf"={re.escape(original.ledger.scope)}(?: \| |$)", owner.locator)
    require(scoped or signed_project or references.intersection(ids.values()), "missing scoped project or parent reference")


_TAG = r"[\w][\w.-]*[\w-]|\w"
_SOCKET = (rf"(?:inverter\s+)?({_TAG})(?:\s*[/,:]\s*|\s+)(?:MPPT|tracker)?\s*#?([1-9]\d*)"
           rf"(?:\s*[/,:]\s*|\s+)(?:(?:terminal|socket|port|input)\s+)?({_TAG})(?![\w-])")
_MOVE = r"(?:moves?|moving|transfers?|transferring|reassigns?|reroutes?)"
_SELECTOR = (rf"(?:all\s+)?(?:the\s+)?(?:(?:strings?|circuits?|home[ -]?runs?)\s+(?:(?:on|in|from)\s+)?)?"
             rf"(?:(plane|group|section|range)\s+)?({_TAG})(?:\s*(?:through|thru|to|\.\.|[–—])\s*({_TAG}))?")
_TRANSFER = re.compile(rf"\b{_MOVE}\s+{_SELECTOR}(?:\s+from\s+{_SOCKET})?\s+(?:to|onto)\s+"
                       rf"(?:{_SOCKET}|(?:the\s+)?(?:new\s+)?(?:inverter\s+)?({_TAG})(?![\w/:-]))", re.I)
_ADDITION = re.compile(rf"\b(?:adds?|adding|install(?:s|ing)? (?:an? )?(?:second|additional|another))\s+"
                       rf"(?:(?:one|1|an?|new|second|additional|another)\s+)*"
                       rf"inverter(?:\s+unit)?(?:\s+(?!(?:and|with|to|for|per|as)\b)({_TAG}))?", re.I)
_DISCONNECT = re.compile(rf"\b(?:disconnects?|disconnecting|isolates?|isolating)\s+(?:the last )?{_SELECTOR}", re.I)
_TRACKER_MOVE = re.compile(rf"\b{_MOVE} { _SELECTOR} from ({_TAG}) to ({_TAG}),? using trackers? (\d+) through (\d+) "
                           r"in order and preserving (?:the )?terminal numbers", re.I)
_CONDUCTOR_ONLY = re.compile(r"\b(?:(?:dc[ -])?(?:conductors?|cables?|cabling)[ -]only|only (?:the )?(?:dc )?"
                             r"(?:conductors?|cables?|cabling)|(?:conductor |cable )?cross[ -]section[ -]only)\b", re.I)
_AREA = re.compile(r"(?<![\w.+-])(\d+(?:\.\d+)?)\s*mm(?:²|\^?2)\b", re.I)


def _signed_area(batch, owner, name):
    directive = _option_instruction(batch, owner, name)
    values = []
    for text in (directive.raw, directive.normalized):
        clauses = re.split(r"[;\n]|\.(?=\s)", text)
        areas = {float(value) for clause in clauses if _candidate_pattern(name).search(clause)
                 for value in _AREA.findall(clause)}
        require(len(areas) == 1 and min(areas) > 0, "supply one signed conductor cross-section for " + name)
        values.append(areas.pop())
    require(values[0] == values[1], "original and normalized conductor sizes differ")
    return values[0]


def _conductor_ratio(batch, owner, candidate_id):
    text = owner.normalized
    if not candidate_id or not _AREA.search(text):
        return None
    fixed = re.search(r"\b(?:fixed|same|unchanged|existing) (?:dc )?(?:routes?|paths?|lengths?)\b|"
                      r"\b(?:routes?|paths?|lengths?) (?:are |remain )?(?:fixed|unchanged)\b", text, re.I)
    if not (_CONDUCTOR_ONLY.search(text) or fixed):
        return None
    require(not re.search(r"\b(?:change|replace|extend|reroute)\s+(?:the )?(?:routes?|paths?|lengths?)\b", text, re.I),
            "conductor-only work must retain fixed paths")
    metals = {"Cu" if token.lower() in ("cu", "copper") else "Al"
              for token in re.findall(r"\b(?:copper|cu|aluminium|aluminum|al)\b", text, re.I)}
    require(len(metals) == 1, "cite one unchanged conductor material for fixed-route loss scaling")
    reference = fact(batch, "reference_candidate", applicability=owner.applicability)
    target = _signed_area(batch, owner, candidate_id)
    initial = _signed_area(batch, owner, reference.normalized)
    if target != initial:
        _unlocked(_option_instruction(batch, owner, candidate_id).normalized, r"cross[ -]sections?|conductor size|dc losses")
    return initial / target


def validate_conductor_register(batch, owner_id, name, members, reference):
    owner = next((item for item in batch.facts if item.fact_id == owner_id and item.field == "authorization"), None)
    if not owner or not name or not _conductor_ratio(batch, owner, name):
        return
    target = _signed_area(batch, owner, name)
    prior = {item.endpoint: item.conductor for item in reference}
    if prior:
        require(prior.keys() == {item.endpoint for item in members}, "conductor-only work must retain every endpoint")
    for item in members:
        conductor = item.conductor
        original = prior.get(item.endpoint)
        if original:
            require(conductor and original.length_m == conductor.length_m and original.metal == conductor.metal,
                    "conductor-only work must retain route lengths and metal")
        if conductor:
            require(conductor.area_mm2 == target, "proposed cross-section differs from signed conductor size")
            metal = r"cu|copper" if conductor.metal == "Cu" else r"al|aluminium|aluminum"
            require(re.search(rf"\b(?:{metal})\b", owner.normalized, re.I), "conductor metal differs from authorization")


def _check_survey_losses(model, fields):
    wiring = next(item.fraction for item in model.losses if item.kind == "dc_wiring")
    mismatch = next(item.fraction for item in model.losses if item.kind == "mismatch")
    require(all(field.mismatch == mismatch for field in fields), "uncited change to mismatch loss")
    if all(field.wiring_loss == wiring for field in fields):
        return
    spec = model.spec
    require(type(spec.wiring) is domain.ProposedWiring, "uncited change to installed wiring loss")
    owner, = (spec.ledger.cite(key, "authorization") for key in spec.wiring.authorization_ids)
    option = _physical_option(spec)
    names = {option} if option else {item.normalized for item in spec.ledger.facts if item.field == "candidate"}
    for name in sorted(names):
        ratio = _conductor_ratio(spec.ledger, owner, name)
        if ratio and all(field.wiring_loss * ratio == wiring for field in fields):
            return
    raise ValueError("uncited DC wiring loss differs from the surveyed basis")


def _conductor_fields(batch, owner, candidate_id, planes, fields):
    ratio = _conductor_ratio(batch, owner, candidate_id)
    if ratio is None:
        return fields
    reference = fact(batch, "reference_candidate", applicability=owner.applicability)
    for name in (candidate_id, reference.normalized):
        total = fact(batch, "total_quantity", applicability=owner.applicability, candidate_id=name)
        require(total.normalized == sum(plane.module_capacity for plane in planes), "conductor work must retain capacity")
    for kind in ("module", "inverter"):
        initial = fact(batch, "equipment", scope=kind, candidate_id=reference.normalized)
        proposed = fact(batch, "equipment", scope=kind, candidate_id=candidate_id)
        require(initial.normalized == proposed.normalized, "conductor work must retain equipment")
    adjusted = []
    for plane, field in zip(planes, fields, strict=True):
        common = fact(batch, "geometry", applicability=plane.plane_id, optional=True)
        if not common:
            common = fact(batch, "geometry", applicability=plane.plane_id, candidate_id=reference.normalized)
        baseline = _decode_geometry(common)
        require(replace(field, wiring_loss=baseline.wiring_loss) == baseline, "conductor work must retain geometry and mismatch")
        require(baseline.wiring_loss > 0, "supply the reference DC wiring loss for the fixed conductor paths")
        expected = baseline.wiring_loss * ratio
        if field.wiring_loss != baseline.wiring_loss:
            require(math.isclose(field.wiring_loss, expected, rel_tol=1e-12), "inconsistent fixed-route wiring loss")
        adjusted.append(replace(field, wiring_loss=expected))
    return tuple(adjusted)


def _selected_runs(topology, kind, first, last):
    runs = {run.string_id: run for run in topology.strings}
    if not last and (not kind or kind.casefold() == "range"):
        interval = re.fullmatch(r"(.*?\d+)(?:-|\.\.)(.*?\d+)", first)
        if not interval or first in runs:
            return {first}
        first, last = interval.groups()
    if last:
        start = re.fullmatch(r"(.*?)(\d+)", first)
        end = re.fullmatch(r"(.*?)(\d+)", last)
        require(start and end and end[1] in ("", start[1]), "identify one circuit range with a common prefix")
        low, high = int(start[2]), int(end[2])
        require(0 <= high - low < len(runs), "invalid or incomplete circuit range")
        width = len(start[2]) if start[2].startswith("0") else 1
        selected = {start[1] + str(number).zfill(width) for number in range(low, high + 1)}
        require(selected <= runs.keys(), "incomplete circuit range")
        return selected
    selected = {key for key, run in runs.items() if run.plane_id == first}
    if kind.casefold() == "group":
        by_prefix = {key for key in runs if re.fullmatch(re.escape(first) + r"[-_.]?\d+", key)}
        require(not selected or not by_prefix or selected == by_prefix, "ambiguous circuit group " + first)
        selected = selected or by_prefix
    require(selected, "unknown circuit group or plane " + first)
    return selected


def _transfers(sentence, topology, proposed):
    if ordered := _TRACKER_MOVE.search(sentence):
        selected = _selected_runs(topology, *ordered.groups()[:3])
        sources = {item.mppt for item in topology.strings if item.string_id in selected}
        start, stop = int(ordered[6]), int(ordered[7])
        require(0 < start <= stop and stop - start + 1 == len(sources), "signed tracker range differs from transfer")
        mapping = dict(zip(sorted(sources), range(start, stop + 1)))
        for item in topology.strings:
            if item.string_id in selected:
                require(item.inverter_id == ordered[4], "wrong signed source inverter")
                yield item.string_id, (ordered[4], str(item.mppt), None), (ordered[5], str(mapping[item.mppt]), None)
        return
    matches = tuple(_TRANSFER.finditer(sentence))
    verbs = re.findall(rf"\b{_MOVE}\s+(?:string|circuit|home[ -]?run|plane|group|range)s?\b", sentence, re.I)
    if len(matches) < len(verbs):
        scheduled = re.compile(rf"\b{_MOVE}\s+{_SELECTOR}\s+(?:as (?:shown|specified) in|per|according to) "
                               r"(?:the )?(?:proposed )?(?:register|schedule)\b", re.I)
        clauses = tuple(scheduled.finditer(sentence))
        require(proposed and len(matches) + len(clauses) == len(verbs),
                "identify the exact transfer string, inverter, MPPT and terminal")
        targets = {run.string_id: run.inverter_id for run in proposed}
        for clause in clauses:
            for run in _selected_runs(topology, *clause.groups()):
                require(run in targets, "missing proposed destination for " + run)
                yield run, (None, None, None), (targets[run], None, None)
    for match in matches:
        kind, first, last, *sockets = match.groups()
        start, end = tuple(sockets[:3]), tuple(sockets[3:6])
        if sockets[6]:
            end = (sockets[6], None, None)
        for run in _selected_runs(topology, kind, first, last):
            yield run, start, end


def _routing_actions(text, topology, proposed):
    moves, additions, isolated = {}, set(), set()
    register = False
    delimiter = r"[;\n]|\.(?=\s)|(?:,|\band\b|\bbut\b)\s*(?=no\b|do not|never|must not|transfer|move|add|disconnect)"
    for sentence in re.split(delimiter, text, flags=re.I):
        if re.search(r"\b(?:never|do not|must not|cannot|no|prohibit\w*|forbid\w*)\b", sentence, re.I):
            continue
        register |= bool(re.search(r"\b(?:per|use|follow|as (?:shown|specified) in|according to) (?:the )?"
                                   r"(?:proposed )?(?:register|schedule)\b", sentence, re.I))
        for run, start, end in _transfers(sentence, topology, proposed):
            require(moves.setdefault(run, (start, end)) == (start, end), "conflicting transfers for " + run)
        additions.update(_ADDITION.findall(sentence))
        for match in _DISCONNECT.finditer(sentence):
            isolated.update(_selected_runs(topology, *match.groups()))
    if "" in additions:
        existing = {run.inverter_id for run in topology.strings}
        targets = {target[0] for source, target in moves.values()} | {run.inverter_id for run in proposed}
        require(len(targets - existing) == 1, "identify the added inverter in the signed transfer or register")
        additions = additions - {""} | (targets - existing)
    if additions and not moves and proposed and register:
        moves = {run.string_id: ((None, None, None), (run.inverter_id, None, None))
                 for run in proposed if run.inverter_id in additions}
    require(not moves.keys() & isolated, "a terminal transfer cannot disconnect the same string")
    return moves, additions, isolated


def _routes(owner, topology, proposed=()):
    actions = _routing_actions(owner.normalized, topology, proposed)
    require(_routing_actions(owner.raw, topology, proposed) == actions, "original and normalized routing instructions differ")
    if any(actions):
        for text in (owner.raw, owner.normalized):
            require(not _CONDUCTOR_ONLY.search(text), "conductor-only work must retain every endpoint")
            protected = re.sub(r"\b(?:all )?(?:other|remaining|unaffected) (?:endpoints?|connections?|"
                               r"(?:string|circuit|terminal|mppt) assignments?)\b", "untouched paths", text, flags=re.I)
            _unlocked(protected, r"(?:string|circuit|terminal|mppt) assignments?|topology|endpoints?|connections?")
            for run in actions[0].keys() | actions[2]:
                _unlocked(protected, rf"(?:string|circuit|home[ -]?run) {re.escape(run)}(?![\w-])")
            if actions[1]:
                _unlocked(text, r"inverter (?:count|inventory|additions?)|physical inverters?|add(?:ing)? inverters?")
                require(not re.search(r"\bno (?:new |additional )?inverters?(?: additions?)?\b", text, re.I),
                        "signed prohibition on inverter addition")
            if actions[2]:
                _unlocked(text, r"disconnect(?:ing|ions?)?|string count|module count|connected quantity")
                require(not re.search(r"\b(?:no|never|do not|must not) disconnect\w*\b", text, re.I),
                        "signed prohibition on disconnection")
    return actions


def _apply_routes(topology, endpoints, actions, proposed=None):
    moves, additions, isolated = actions
    original = {item.string_id: item for item in topology.strings}
    devices = {item.inverter_id for item in topology.strings}
    require(moves.keys() | isolated <= original.keys(), "unknown or disconnected transfer string")
    require(not devices & additions, "added inverter already exists")
    require(original.keys() == endpoints.keys(), "supply the complete current terminal register before rerouting")
    require(all(endpoints[run][:2] == (item.inverter_id, str(item.mppt)) for run, item in original.items()),
            "current terminal register differs from the original circuit")
    routes = dict(endpoints)
    for run, (source, target) in moves.items():
        if source[0] and source[2] is None:
            source = (*source[:2], routes[run][2])
            target = (*target[:2], routes[run][2])
        require(not source[0] or routes[run] == source, "wrong signed source terminal for " + run)
        if target[1] is None:
            require(target[0] in additions or proposed, "identify the exact transfer string, inverter, MPPT and terminal")
            destination = proposed.get(run) if proposed else (target[0], *routes[run][1:])
            require(destination and destination[0] == target[0], "wrong proposed transfer destination for " + run)
            target = destination
        require(routes[run] != target, "transfer leaves the same terminal for " + run)
        require(target[0] in devices | additions, "unapproved physical inverter addition: " + target[0])
        routes[run] = target
    for run in isolated:
        del routes[run]
    require(routes and len(set(routes.values())) == len(routes), "empty or double-booked destination terminal")
    require({target[0] for target in routes.values()} == devices | additions,
            "retain existing inverters and provide explicit assignments for each added inverter")
    strings = tuple(replace(original[run], inverter_id=target[0], mppt=int(target[1]))
                    for run, target in sorted(routes.items()))
    identity = domain.fingerprint("signed-route", topology.topology_id, tuple(sorted(routes.items())))
    return domain.Topology(identity, strings), routes


def _parent_sockets(parent):
    spec = parent.execution.model.spec
    active = {item.string_id for item in spec.wiring.topology.strings}
    return {item.endpoint[0]: item.endpoint[1:] for item in spec.ledger.facts
            if item.endpoint and item.endpoint[0] in active and item.fact_id in spec.ledger.resolved_ids}


def _retained_wiring(batch, owner, topology, name, parent):
    selected = _option_evidence(batch, name, owner)
    panel = fact(selected, "equipment", scope="module", candidate_id=name)
    before = next(item for item in parent.execution.model.spec.equipment if item.kind == "module")
    if panel.normalized == before.model:
        return topology
    instruction = _option_instruction(batch, owner, name)
    _authorize(instruction, "modules?|panels?|PAN", name=panel.normalized, locks="modules?|panels?|equipment")
    require(all(item.module_model == before.model for item in topology.strings), "ambiguous module replacement")
    strings = tuple(replace(item, module_model=panel.normalized) for item in topology.strings)
    return domain.Topology(domain.fingerprint("replacement-register", topology.topology_id, panel.normalized), strings)


def signed_topology(batch, topology, endpoints, owner_id, name, parent, *, specific, reference=None):
    owner = next((item for item in batch.facts if item.field == "authorization" and item.fact_id == owner_id), None)
    require(owner, "cite a signed routing authority")
    instruction = _option_instruction(batch, owner, name)
    basis = parent.execution.model.spec.wiring.topology if parent else reference[0] if reference else topology
    actions = _routes(instruction, basis, topology.strings if specific else ())
    if parent:
        original = _parent_sockets(parent)
        if not any(actions):
            if original and endpoints:
                require(original == endpoints, "unsigned terminal transfer or disconnect")
            if original and topology != basis and not endpoints:
                require(_circuits(topology) == _circuits(basis), "supply exact terminal assignments for changed wiring")
            return topology if specific else _retained_wiring(batch, owner, basis, name, parent)
    else:
        if not any(actions):
            if reference and (_CONDUCTOR_ONLY.search(instruction.normalized) or _conductor_ratio(batch, owner, name)):
                require(_circuits(topology) == _circuits(basis) and endpoints == reference[1],
                        "conductor-only work must retain every endpoint")
            return topology
        require(not specific or reference, "supply the signed reference register to verify terminal changes")
        basis, original = reference or (topology, endpoints)
    child, destinations = _apply_routes(basis, original, actions, endpoints if specific else None)
    if specific:
        require(child.strings == tuple(sorted(topology.strings, key=lambda run: run.string_id)) and endpoints == destinations,
                "proposed register differs from the signed transfers or untouched endpoints")
    return child


def _check_transferred_strings(before, topology, actions):
    moves, additions, isolated = actions
    original = {run.string_id: run for run in before.strings}
    active = {run.string_id for run in topology.strings}
    require(active == original.keys() - isolated and moves.keys() <= active, "wrong connected circuit set")
    devices = {run.inverter_id for run in before.strings}
    require({run.inverter_id for run in topology.strings} == devices | additions, "wrong inverter inventory")
    for run in topology.strings:
        prior = original[run.string_id]
        if run.string_id in moves:
            _, target = moves[run.string_id]
            prior = replace(prior, inverter_id=target[0], mppt=int(target[1] or run.mppt))
        require(prior == run, "unauthorized change to transferred or retained circuit " + run.string_id)


def _wiring_changes(parent, owner, topology):
    before = parent.execution.model.spec.wiring.topology
    actions = _routes(owner, before, topology.strings)
    changed = set()
    if any(actions):
        sockets = _parent_sockets(parent)
        if any(target[1] is None for source, target in actions[0].values()):
            _check_transferred_strings(before, topology, actions)
        else:
            expected, _ = _apply_routes(before, sockets, actions)
            require(topology == expected, "child does not match the exact signed routing changes")
        if actions[1]:
            changed.add("equipment")
        if actions[2]:
            changed.add("capacity")
        changed.add("wiring")
    elif _circuits(before) != _circuits(topology):
        _authorize(owner, r"rewir\w*|circuits?|strings?|register|topology", name=topology.topology_id,
                   locks=r"wir(?:ing|es)|circuits?|strings?|register|topology|mppts?|assignments?|terminals?")
        require({item.inverter_id for item in topology.strings} == {item.inverter_id for item in before.strings},
                "unapproved physical inverter inventory change")
        changed.add("wiring")
    return changed


def _retained_reference(batch, owner, candidate_id):
    if not candidate_id:
        return False
    reference = fact(batch, "reference_candidate", applicability=owner.applicability, optional=True)
    if not reference or reference.normalized != candidate_id:
        return False
    option = _candidate_pattern(candidate_id)
    return all(any(option.search(clause) and re.search(r"\b(?:retain(?:ed|s)?|as[ -]built|unchanged)\b", clause, re.I)
                   for clause in re.split(r"[;\n]|\.(?=\s)", text)) for text in (owner.raw, owner.normalized))


def _revision(parent, owner, topology, planes, fields, equipment, physical, conductor, retained):
    prior = parent.execution.model
    original = prior.spec
    require(original.ledger.scope == owner.applicability and original.intent.mapped_wind == physical.mapped_wind,
            "unrelated parent scope or weather mapping")
    changes = _wiring_changes(parent, owner, topology)
    require(original.intent.site == physical.site and (original.intent.module_count == physical.module_count
            or "capacity" in changes and sum(item.module_count for item in topology.strings) == physical.module_count),
            "unapproved site or quantity change")
    for text in dict.fromkeys((owner.raw, owner.normalized)):
        _parent_reference(text, parent, topology, equipment, owner)
    replacements = set()
    for before, after in zip(original.equipment, equipment, strict=True):
        require(before.kind == after.kind, "equipment role changed")
        if (before.model, before.sha256) != (after.model, after.sha256):
            _replacement(owner, before, after)
            replacements.add(after.kind)
    changed = _geometry_changes(owner, prior, planes, fields, "module" in replacements, conductor)
    changed.update(changes)
    if replacements:
        changed.add("equipment")
    if conductor or _CONDUCTOR_ONLY.search(owner.normalized):
        require((changed == {"losses"} or not changed and conductor == 1) and all(field.mismatch == _decode_geometry(original.ledger.cite(
                plane.geometry_fact_id, "geometry")).mismatch for plane, field in zip(original.planes, fields, strict=True)),
                "conductor-only work requires a cited DC wiring loss change and no other physical change")
    require(changed or conductor == 1 or retained, "revision must change a specifically authorized physical input")
    if original.planes != planes and (original.family == "ci_roof" or len(original.planes) != len(planes) or any(
            old.module_capacity != new.module_capacity for old, new in zip(original.planes, planes, strict=True))):
        changed.add("geometry")
    return changed


def _circuits(topology):
    return {item.string_id: (item.inverter_id, item.mppt, item.plane_id, item.module_count)
            for item in topology.strings}


def _design_changes(batch, owner, candidate_id, planes, fields, equipment, physical):
    specific = {item.fact_id for item in batch.facts if _option(item) == candidate_id}
    changed = set()
    if any(item.fact_id in specific for item in equipment):
        changed.add("equipment")
    if physical.quantity_fact_id in specific:
        changed.add("capacity")
    instruction = _option_instruction(batch, owner, candidate_id)
    conductor = _conductor_ratio(batch, owner, candidate_id)
    if conductor:
        return {"losses"} if conductor != 1 else set()
    if _ADDITION.search(instruction.normalized):
        changed.add("equipment")
    if _DISCONNECT.search(instruction.normalized):
        changed.add("capacity")
    for plane, field in zip(planes, fields, strict=True):
        if plane.geometry_fact_id not in specific:
            continue
        common = fact(batch, "geometry", applicability=plane.plane_id, optional=True)
        if not common:
            changed.add("geometry")
            continue
        before = _decode_geometry(common)
        layout = replace(before, wiring_loss=field.wiring_loss, mismatch=field.mismatch)
        if before != layout:
            changed.add("losses")
        if field != layout:
            changed.add("geometry")
    return changed


def _check_installation(batch, claims, topology, original, owner, candidate_id, installed_reference):
    if installed_reference is not None:
        require(claims, "missing cited installed register")
        require(candidate_id and not original and installed_reference.topology_id != topology.topology_id
                and all(item.endpoint or item.normalized == installed_reference.topology_id for item in claims),
                "proposed register is not distinct from the cited installation")
        instruction = _option_instruction(batch, owner, candidate_id)
        actions = _routes(instruction, installed_reference, topology.strings)
        _check_transferred_strings(installed_reference, topology, actions)
    elif claims:
        require(original and all(item.endpoint or item.normalized == original.wiring.topology.topology_id
                                 for item in claims), "do not reinterpret an installed register as a proposal")
        _check_endpoints(original, claims)


def _circuit(batch, purpose, topology, parent, owner, planes, fields, equipment, physical, candidate_id, installed_reference):
    claims = [item for item in batch.facts if item.field == "installed_wiring" and item.applicability == owner.applicability]
    runs = {item.string_id for item in topology.strings}
    require(not any(item.normalized == "disconnected" and item.applicability in runs
                    for item in _facts(batch, "string_state", candidate_id)), "do not energize disconnected strings")
    if purpose == "as_built":
        wiring = domain.InstalledWiring(topology, tuple(sorted(item.fact_id for item in claims)))
        return wiring, None, ()
    original = parent.execution.model.spec if parent else None
    _check_installation(batch, claims, topology, original, owner, candidate_id, installed_reference)
    if original and original.wiring.topology == topology:
        topology = domain.Topology(domain.fingerprint("child-register", original.spec_id, owner.fact_id),
                                   topology.strings)
    wiring = propose_wiring(topology, authorization_ids=(owner.fact_id,), parent=original.wiring if original else None)
    lineage = None
    if original:
        instruction = _option_instruction(batch, owner, candidate_id)
        changed = _revision(parent, instruction, topology, planes, fields, equipment, physical,
                            _conductor_ratio(batch, owner, candidate_id), _retained_reference(batch, instruction, candidate_id))
        lineage = domain.ParentLineage(original.spec_id, original.wiring.topology.topology_id)
    elif candidate_id:
        changed = _design_changes(batch, owner, candidate_id, planes, fields, equipment, physical)
    else:
        return wiring, None, ()
    geometry_key = "roof-geometry" if fields[0].family == "ci_roof" else "geometry"
    digests = {"wiring": topology.topology_id, "geometry": domain.fingerprint(geometry_key, planes),
               "equipment": domain.fingerprint("equipment", equipment, tuple(sorted({run.inverter_id for run in topology.strings}))),
               "capacity": domain.fingerprint("capacity", physical.module_count),
               "losses": domain.fingerprint("losses", fields[0].wiring_loss, fields[0].mismatch)}
    changes = tuple(domain.AuthorizedChange(key, owner.fact_id, digest) for key, digest in digests.items()
                    if key == "wiring" or key in changed)
    return wiring, lineage, changes


def _check_endpoints(original, claims):
    assignments = _circuits(original.wiring.topology)
    sockets = {item.endpoint[0]: item.endpoint for item in original.ledger.facts
               if item.endpoint and item.fact_id in original.ledger.resolved_ids}
    for claim in claims:
        if claim.endpoint:
            run, inverter, mppt, terminal = claim.endpoint
            if claim.condition in ("disconnected", "locked_open"):
                require(run not in assignments, "installed connected string reported as disconnected")
            else:
                require(run in assignments and assignments[run][:2] == (inverter, int(mppt)), "installed endpoint changed")
            require(sockets.get(run, claim.endpoint) == claim.endpoint, "installed terminal changed")


def _requirements(batch, scope, loss_channel):
    objective = fact(batch, "objective", optional=True, applicability=scope)
    required = ("native_readback", loss_channel) if loss_channel else ("native_readback",)
    if objective and objective.normalized in ("year1_revenue", "incremental_npv"):
        required += ("settlement",)
        if objective.normalized == "incremental_npv":
            required += ("incremental_npv",)
    return required


def _study_restrictions(batch, scope):
    for permit in batch.facts:
        if permit.field != "study_only_authority":
            continue
        subject = permit.applicability
        whole = subject == scope
        citations = tuple(item.fact_id for item in batch.facts if item.field == "geometry"
                          and item.applicability == subject and item.revision == permit.revision
                          and (not _option(permit) or _option(item) in (None, _option(permit))))
        remedy = "Obtain signed authorization lifting the study-only restrictions for " + subject
        if not whole and any(item.fact_id in citations and '"ci_roof"' in item.normalized for item in batch.facts):
            remedy = f"Document roof section {subject} at geometry revision {permit.revision}"
        for code, uses in (("sensitivity_only", ("recommend", "construct", "quote")),
                           ("recommendation_restricted", ("recommend",)), ("construction_restricted", ("construct",)),
                           ("quotation_restricted", ("quote",))):
            yield domain.Hold(code, subject, "project" if whole else "plane", uses, (*citations, permit.fact_id), remedy)


def _common_holds(resolved, common):
    roles = {"sensitivity_only", "recommendation_restricted", "construction_restricted", "quotation_restricted"}
    coverage = defaultdict(list)
    for hold in common.holds:
        if hold.code in roles:
            coverage[hold.code, hold.scope, hold.subject, hold.prohibited_uses, hold.remedy].append(set(hold.evidence_ids))
    retained = []
    for hold in resolved.holds:
        key = hold.code, hold.scope, hold.subject, hold.prohibited_uses, hold.remedy
        if not any(evidence.issuperset(hold.evidence_ids) for evidence in coverage.get(key, ())):
            retained.append(hold)
    return domain.HoldSet(tuple(retained)) | common


def _quote_requirements(terms, common, reference):
    fields = {item.field for item in terms}
    shared = {item.field for item in common}
    states = {item.normalized for item in terms + common if item.field == "offer_status"}
    if not fields.intersection(("capital_cost", "incremental_cost")):
        yield "upfront cost"
    if not fields.intersection(("annual_opex", "incremental_opex")) and "annual_opex" not in shared:
        yield "annual operating cost"
    if states != {"firm"}:
        yield "firm status"
    if fields.intersection(("incremental_cost", "incremental_opex")) and len(reference) != 1:
        yield "signed reference option"
    for key in ("currency", "issue_date", "valid_until"):
        if len({item.normalized for item in terms + common if item.field == key}) != 1:
            yield key


def _retained_options(facts):
    reference = {item.normalized for item in facts if item.field == "reference_candidate"}
    for candidate in facts:
        if candidate.field != "candidate":
            continue
        name = candidate.normalized
        terms = [item for item in facts if _option(item) == name and item.scope == "commercial"]
        if not all({item.normalized for item in terms if item.field == key} == {0}
                   for key in ("incremental_cost", "incremental_opex")):
            continue
        if reference == {name}:
            yield name
        elif not reference:
            retained = rf"\b(?:retain(?:ed)?|existing|as[ -]built)\s+(?:baseline\s+|option\s+)?{re.escape(name)}(?![\w-])"
            if any(item.field == "authorization" and re.search(retained, item.normalized, re.I) for item in facts):
                yield name


def _needs_quotes(facts, objectives):
    pricing = any(item.field in ("capital_cost", "incremental_cost", "offer_status", "quote_id") for item in facts)
    return "incremental_npv" in objectives or not objectives and pricing


def _quote_gaps(batch, scope, objectives):
    facts = tuple(item for item in batch.facts if item.applicability == scope)
    if not _needs_quotes(facts, objectives):
        return
    candidates = {item.normalized for item in facts if item.field == "candidate"}
    reference = {item.normalized for item in facts if item.field == "reference_candidate"}
    retained = set(_retained_options(facts))
    common = [item for item in facts if item.scope == "commercial" and _option(item) is None]
    for name in sorted(candidates) or [None]:
        if name in retained:
            continue
        terms = [item for item in facts if item.scope == "commercial" and _option(item) == name]
        missing = tuple(_quote_requirements(terms, common, reference))
        if missing:
            evidence = tuple(item.fact_id for item in facts if item.field in ("objective", "reference_candidate") or
                             (_option(item) == name and (item.field == "candidate" or item.scope == "commercial")))
            subject = name or scope
            remedy = f"Supply a matching firm quote for {subject}: " + ", ".join(missing) + "."
            yield domain.Hold("commercial_gap", subject, "commercial", ("compare", "recommend", "quote"), evidence, remedy)


def _quote_issues(batch, facts, scope):
    retained = set(_retained_options(facts))
    issues = defaultdict(list)
    citations = defaultdict(set)
    for issue in batch.diagnostics:
        if not issue.startswith("commercial:"):
            continue
        sources = {source.source_id for source in batch.sources if source.source_id in issue}
        subject = _quote_subject(facts, issue, sources) or scope
        if subject in retained and re.search(r"\bmissing_value\b", issue) and re.search(
                r"\b(?:quote[ _]id|quotation[ _]id|offer[ _]status|issue[ _]date|valid[ _]until|expiry[ _]date)\b", issue, re.I):
            continue
        citations[subject].update(sources or (source.source_id for source in batch.sources))
        detail = issue.removeprefix("commercial:").strip().partition(" | ")[0]
        missing = sorted(source for source in sources if source not in detail)
        issues[subject].append(detail + (" [" + ", ".join(missing) + "]" if missing else ""))
    return issues, citations


def _commercial_holds(batch, scope, objectives):
    gaps = {hold.subject: hold for hold in _quote_gaps(batch, scope, objectives)}
    facts = tuple(item for item in batch.facts if item.applicability == scope)
    financial = bool(gaps or objectives & {"year1_revenue", "incremental_npv"})
    uses = ("compare", "recommend", "quote") if financial else ("quote",)
    issues, citations = _quote_issues(batch, facts, scope)
    if not financial:
        for item in batch.facts:
            if item.field != "offer_status" or item.applicability != scope or item.normalized == "firm":
                continue
            subject = _option(item) or scope
            citations[subject].add(item.fact_id)
            anchor = item.locator.partition(" | ")[0]
            if not any(anchor in message and item.source_id in message for message in issues[subject]):
                issues[subject].append(f"Supply a firm quote instead of {item.normalized} at {item.source_id}:{anchor}")
    for subject, messages in issues.items():
        remedy = f"Correct the commercial evidence for {subject}: " + "; ".join(dict.fromkeys(messages))
        if subject in gaps:
            citations[subject].update(gaps[subject].evidence_ids)
            remedy = gaps[subject].remedy + " " + remedy
        gaps[subject] = domain.Hold("commercial_gap", subject, "commercial", uses, tuple(citations[subject]), remedy)
    return tuple(gaps.values())


def _quote_subject(facts, issue, sources):
    candidates = {item.normalized for item in facts if item.field == "candidate"}
    option = re.search(r"\bcandidate=([\w.-]*[\w-])", issue)
    if option and option[1] in candidates:
        return option[1]
    row = re.search(r"\bline:\d+(?=:column:)", issue)
    if row:
        names = {_option(item) for item in facts if item.source_id in sources and item.scope == "commercial"
                 and item.locator.startswith(row[0] + ":column:") and _option(item) in candidates}
        if len(names) == 1:
            return next(iter(names))
    return None


def evidence_holds(batch, scope):
    objectives = {item.normalized for item in batch.facts if item.field == "objective" and item.applicability == scope}
    return domain.HoldSet((*_study_restrictions(batch, scope), *_commercial_holds(batch, scope, objectives)))


def _intent(batch, scope, candidate_id, weather_digest, mapped_wind, installed_reference):
    site = fact(batch, "site", candidate_id=candidate_id, applicability=scope)
    if installed_reference is not None:
        installed = fact(batch, "total_quantity", applicability=scope)
        require(installed.normalized == sum(item.module_count for item in installed_reference.strings),
                "installed register quantity differs from cited total")
        totals = [item for item in batch.facts if item.field == "total_quantity" and _option(item) == candidate_id
                  and item.applicability == scope and item.condition == "declared"]
        require(totals and equivalent(totals), "missing or ambiguous proposed register total")
        total = min(totals, key=lambda item: item.fact_id)
    else:
        total = fact(batch, "total_quantity", candidate_id=candidate_id, applicability=scope)
    limit = fact(batch, "export_limit", optional=True, candidate_id=candidate_id, applicability=scope)
    return domain.PhysicalIntent(site.normalized, site.fact_id, weather_digest, total.normalized, total.fact_id,
                                 mapped_wind, limit.normalized if limit else None, limit.fact_id if limit else None)


def _authorities(batch, scope, owner, planes, basis):
    selected = {plane.roof_authority_id for plane in planes}
    subjects = {plane.plane_id for plane in planes}
    named = any(item.field == "candidate" and item.applicability == scope for item in batch.facts)
    citations = {owner.fact_id}
    for item in batch.facts:
        if item.field == "study_only_authority" and (named or item.fact_id in selected or item.applicability in subjects):
            citations.add(item.fact_id)
        if item.applicability == scope and item.field in ("authorization", "zero_loss_comparison_basis"):
            citations.add(item.fact_id)
    if basis:
        require(basis.authority_id in citations, "missing independent zero-loss authority")
    return tuple(sorted(citations))


_GEOMETRY_TERMS = {"tilt_deg": r"tilt|inclination|slope", "azimuth_deg": r"azimuth|bearing",
                   "pitch_m": r"pitch|row spacing", "wiring_loss": r"(?:wiring|cable|dc) loss(?:es)?",
                   "mismatch": r"mismatch(?: loss)?"}
_CHANGE_VERB = re.compile(r"\b(?:changes?|sets?|adjusts?|increases?|decreases?|raises?|lowers?|reduces?|"
                          r"rotates?|revises?|alters?|modifies|modify)\b", re.I)


def _geometry_demands(instruction, candidate_id):
    option = _candidate_pattern(candidate_id)
    for clause in re.split(r"[;\n]|\.(?=\s)", instruction.normalized):
        if not option.search(clause) or not _CHANGE_VERB.search(clause):
            continue
        if re.search(r"\b(?:do not|no changes?|must not|never|prohibited|forbidden|unchanged)\b", clause, re.I):
            continue
        for attribute, subject in _GEOMETRY_TERMS.items():
            match = re.search(rf"\b(?:{subject})\b(?:\s+(?:of|on|for)\s+(?:(?:plane|section)\s+)?([\w.-]+))?", clause, re.I)
            if match and (match[1] or re.search(r"\b(?:to|by|at)\s*[+-]?\d|[+-]?\d+(?:\.\d+)?\s*(?:deg|°|m\b|%)", clause, re.I)):
                yield attribute, match[1], clause


def _geometry_delta(batch, candidate_id, planes, original, reason):
    changed = {}
    for plane in planes:
        target = [item for item in batch.facts if item.field == "geometry" and _option(item) == candidate_id
                  and item.applicability == plane]
        require(equivalent(target), reason + " for " + plane)
        if plane in original and original[plane].normalized != target[0].normalized:
            before, after = _decode_geometry(original[plane]), _decode_geometry(target[0])
            changed[plane] = {key for key in _GEOMETRY_TERMS if getattr(before, key) != getattr(after, key)}
    return changed


def _require_geometry(batch, instruction, candidate_id, specific, replaced):
    requested = tuple(_geometry_demands(instruction, candidate_id))
    if not requested and "geometry" not in replaced:
        return
    planes = {subject for field, scope, subject in specific if field == "geometry"}
    original = {item.applicability: item for item in batch.facts if item.field == "geometry" and not _option(item)}
    source = instruction.source_id + ":" + instruction.locator.partition(" | ")[0]
    reason = f"unresolved signed geometry for {candidate_id} at {source}: provide a matching changed survey"
    changed = _geometry_delta(batch, candidate_id, planes, original, reason)
    if "geometry" in replaced:
        require(changed, reason)
    for attribute, subject, clause in requested:
        matches = {plane for plane, keys in changed.items() if attribute in keys}
        if subject:
            matches.intersection_update((subject,))
        elif len(original) > 1:
            matches = {plane for plane in matches if _candidate_pattern(plane).search(clause)}
        require(matches, reason + ": " + clause)


def _option_evidence(batch, candidate_id, owner):
    if not candidate_id:
        return batch
    instruction = _option_instruction(batch, owner, candidate_id)
    if not any(item.field == "candidate" and item.normalized == candidate_id
               and (item.source_id, item.revision) == (owner.source_id, owner.revision)
               and item.applicability == owner.applicability for item in batch.facts):
        require(not tuple(_geometry_demands(instruction, candidate_id)), "missing signed candidate geometry authority")
        return batch
    replacement = re.compile(r"(?:(?:authori[sz]ed|permitted|approved) changes\s*[:=]\s*)?"
                             r"([\w.-]+) replaces common (geometry|equipment|plane origin)\.?", re.I)
    replaced_fields = {match[2].lower() for line in owner.normalized.splitlines()
                       if (match := replacement.fullmatch(line)) and match[1] == candidate_id}
    for name in replaced_fields:
        subjects = {"geometry": "geometry|tilt|azimuth|pitch|losses|mismatch", "equipment": "equipment|modules?|inverters?",
                    "plane origin": "origin|coordinates"}
        _authorize(instruction, name, name=candidate_id, locks=subjects[name])
    replaced_fields = {name.replace(" ", "_") for name in replaced_fields}
    specific = {(item.field, item.scope, item.applicability) for item in batch.facts
                if _option(item) == candidate_id and item.condition == "declared"
                and (item.field in replaced_fields or _linked_override(item, instruction, candidate_id))}
    _require_geometry(batch, instruction, candidate_id, specific, replaced_fields)
    facts = tuple(item for item in batch.facts if item.model_column != "project"
                  or (item.field, item.scope, item.applicability) not in specific)
    return domain.ExtractionBatch(batch.sources, facts)


def _linked_override(item, instruction, candidate_id):
    if item.field == "geometry":
        proof = rf"={re.escape(instruction.fact_id)}(?: \| |$)"
        return bool(re.search(proof, item.locator) and _candidate_pattern(candidate_id).search(instruction.normalized))
    if item.field != "equipment":
        return False
    subject = r"modules?|panels?|PAN" if item.scope == "module" else r"inverters?|OND"
    target = rf"(?<![\w.-]){re.escape(item.normalized)}(?![\w-]|\.\w)"
    option = rf"(?<![\w.-]){re.escape(candidate_id)}(?![\w-]|\.\w)"
    clauses = re.split(r"[;\n]|\.(?=\s)", instruction.normalized)
    matches = [clause for clause in clauses if re.search(option, clause) and re.search(target, clause)
               and re.search(rf"\b(?:{subject})\b", clause, re.I)
               and re.search(r"\b(?:replace|swap|use|install|substitute)\b", clause, re.I)]
    if matches:
        _unlocked(instruction.normalized, subject + "|equipment|components?")
    return bool(matches)


def solve(batch, *, scope, purpose, components, topology, weather_digest, mapped_wind, budget,
          parent=None, loss_channel=None, basis=None, candidate_id=None, authority_id=None, comparison=False,
          installed_reference=None):
    issues = [issue for issue in batch.diagnostics if not issue.startswith("commercial:")]
    require(not issues, "resolve extraction diagnostics before planning: " + "; ".join(issues))
    require((purpose == "revision") == (parent is not None), "provide a baseline only for a revision")
    if parent is not None:
        _verified_parent(parent)
    owner = _mandate(batch, scope, purpose, candidate_id, authority_id)
    maximum = fact(batch, "start_limit", optional=True, applicability=scope)
    require(not maximum or budget <= maximum.normalized, "budget exceeds signed start limit")
    selected = _option_evidence(batch, candidate_id, owner)
    planes, surveys = _inventory(selected, topology, candidate_id, owner, parent)
    fields = _conductor_fields(batch, owner, candidate_id, planes, surveys)
    equipment = _equipment(selected, components, candidate_id)
    physical = _intent(batch, scope, candidate_id, weather_digest, mapped_wind, installed_reference)
    wiring, lineage, changes = _circuit(batch, purpose, topology, parent, owner, planes, fields, equipment,
                                        physical, candidate_id, installed_reference)
    locked = ()
    if parent:
        permitted = {change.key for change in changes}
        locked = tuple(key for key, value in parent.execution.model.physical_inputs() if key not in permitted)
    intent = ReconciliationIntent(purpose, scope, fields[0].family,
                                  tuple((source.source_id, source.revision) for source in batch.sources),
                                  budget, (candidate_id or "field",), physical, planes, equipment, wiring, lineage,
                                  _authorities(batch, scope, owner, planes, basis), locked, changes,
                                  _requirements(batch, scope, loss_channel), basis)
    ledger, spec, policy = reconcile(batch, intent, ())
    require(spec is not None, "; ".join(hold.code + ": " + hold.remedy for hold in ledger.holds.holds))
    holds = _common_holds(ledger.holds, evidence_holds(batch, scope))
    if parent:
        holds = holds | parent.holds
    ledger = replace(ledger, holds=holds)
    spec = replace(spec, ledger=ledger, holds=holds)
    policy = replace(policy, ledger=ledger, holds=holds)
    if parent:
        _validate_parent(parent, spec, policy)
    model = _model(spec, components, fields, candidate_id, parent)
    field = surveys[0] if len(surveys) == 1 else surveys
    if model.feasible:
        try:
            placement(model, field)
        except ValueError as error:
            if not str(error).startswith("hard_infeasible:"):
                raise
            citations = tuple(plane.geometry_fact_id for plane in planes)
            finding = domain.Finding("hard_infeasible", scope, citations, str(error).partition(": ")[2])
            model = replace(model, findings=model.findings + (finding,), holds=_restrictions(spec, (finding,)))
    if not model.feasible and not (comparison and candidate_id):
        reasons = (item.detail for item in model.findings if item.status == "hard_infeasible")
        raise ValueError("hard_infeasible: " + "; ".join(reasons))
    return policy, model, field, owner.fact_id


def _restrictions(spec, findings):
    exclusions = tuple(domain.Hold("hard_infeasible", item.subject, "project", ("launch",), item.evidence_ids,
                                   "Revise the design: " + item.detail)
                       for item in findings if item.status == "hard_infeasible")
    return spec.holds | domain.HoldSet(exclusions)


def _capacity(spec, candidate_id):
    citation = fact(spec.ledger, "approved_capacity", candidate_id=candidate_id,
                    applicability=spec.ledger.scope, optional=True)
    return citation.normalized if citation else None


def _check_module_dimensions(panel, fields, parent):
    replacement = parent is not None and any(item.kind == "module" and item.sha256 != panel.sha256
                                              for item in parent.execution.model.spec.equipment)
    for key, attribute in (("LargApp", "module_width_m"), ("LongApp", "module_length_m")):
        measurements = [float(item.raw) for item in panel.fields if item.key == key]
        if not replacement and not measurements:
            continue
        require(len(measurements) == 1 and all(math.isclose(getattr(field, attribute), measurements[0])
                                               for field in fields), "hard_infeasible: survey and PAN dimensions disagree")


def _allocation_findings(spec, candidate_id, rating, ids):
    claims = tuple(item.fact_id for item in spec.equipment if item.kind == "inverter")
    permit = fact(spec.ledger, "approved_capacity", candidate_id=candidate_id,
                  applicability=spec.ledger.scope, optional=True)
    if permit and rating * len(ids) > permit.normalized:
        detail = (f"grid_authority: inverter capacity exceeds permit: {len(ids)} × {rating:g} kW "
                  f"> {permit.normalized:g} kW")
        yield domain.Finding("hard_infeasible", spec.ledger.scope, (*claims, permit.fact_id), detail)
    ports = defaultdict(set)
    for run in spec.wiring.topology.strings:
        ports[run.inverter_id, run.mppt].add((run.plane_id, run.module_model, run.module_count))
    for (device, tracker), patterns in sorted(ports.items()):
        if len(patterns) > 1:
            geometry = tuple(plane.geometry_fact_id for plane in spec.planes)
            yield domain.Finding("hard_infeasible", f"{device}:MPPT:{tracker}", (*claims, *geometry),
                                 "different planes or string lengths require independent MPPTs")


def _terminal_detail(finding, topology, inverter):
    if finding.detail != "terminal count exceeded":
        return finding
    runs = [run.string_id for run in topology.strings if f"{run.inverter_id}:MPPT:{run.mppt}" == finding.subject]
    detail = f"{finding.detail}: {len(runs)} strings ({', '.join(runs)}) > {inverter.terminals_per_mppt} inputs per MPPT"
    return replace(finding, detail=detail)


def _model(spec, components, fields, candidate_id, parent):
    panel, inverter = components
    ids = sorted({item.inverter_id for item in spec.wiring.topology.strings})
    ratings = [float(item.raw) for item in inverter.fields if item.key == "PMaxOUT"]
    capacity = _capacity(spec, candidate_id)
    require(capacity is not None or spec.intent.export_limit_kw is not None,
            "grid_authority: missing grid permit (approved_capacity or export_limit)")
    require(len(ratings) == 1 and math.isfinite(ratings[0]) and ratings[0] > 0 and ids,
            "grid_authority: supply a unique positive AC inverter rating")
    _check_module_dimensions(panel, fields, parent)
    devices = tuple(domain.Inverter(name, inverter.model, inverter.mppt_count) for name in ids)
    findings = validate_electrical(spec, devices, components=components)
    findings = tuple(_terminal_detail(item, spec.wiring.topology, inverter) for item in findings)
    findings += tuple(_allocation_findings(spec, candidate_id, ratings[0], ids))
    variables = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc")
    if spec.intent.mapped_wind:
        variables += ("WindVel",)
    losses = (domain.Loss("dc_wiring", fields[0].wiring_loss), domain.Loss("mismatch", fields[0].mismatch))
    return domain.ModelPlan(spec, devices, losses, variables, findings, _restrictions(spec, findings))


def _validate_parent(parent, spec, policy):
    original = parent.execution.model.spec
    require(spec.parent == domain.ParentLineage(original.spec_id, original.wiring.topology.topology_id),
            "wrong revision parent")
    origins = {plane.plane_id: point for plane, point in zip(original.planes, _origins(original), strict=True)}
    require(original.family == spec.family and tuple(origins.get(plane.plane_id) for plane in spec.planes) == _origins(spec),
            "unapproved plane relocation")
    require(original.ledger.scope == spec.ledger.scope == policy.scope, "unrelated parent scope")
    require(original.intent.export_limit_kw == spec.intent.export_limit_kw, "unapproved grid change: export limit")
    candidate, = policy.allowed_candidates
    require(_capacity(original, _physical_option(original)) == _capacity(spec, candidate),
            "unapproved AC permit change")
    if spec.family == "ci_roof":
        sections = roof_holds(spec.ledger, spec.planes)
        spec.holds.includes(_common_holds(sections, spec.holds))
        validate_roof_revision(original, replace(spec, holds=spec.holds | sections), policy=policy)


def approval(model, policy, owner, execution, parent, *, installed_reference=None):
    require(model == execution.model, "model changed after compilation")
    spec = model.spec
    require((spec.purpose == "revision") == (parent is not None), "revision requires its verified parent")
    candidate, = policy.allowed_candidates
    named = spec.purpose != "as_built" and any(item.field == "candidate" and item.applicability == policy.scope
                                               for item in spec.ledger.facts)
    identifier = candidate if named else None
    require(named or candidate == "field", "unexpected unnamed candidate")
    authority = _mandate(spec.ledger, policy.scope, spec.purpose, identifier, owner)
    selected = _option_evidence(spec.ledger, identifier, authority)
    require(spec.intent == _intent(spec.ledger, policy.scope, identifier, spec.intent.weather_sha256,
                                   spec.intent.mapped_wind, installed_reference), "candidate physical intent changed")
    require(all(item.fact_id == fact(selected, "equipment", scope=item.kind, candidate_id=identifier).fact_id
                for item in spec.equipment), "candidate equipment changed")
    require(set(_requirements(spec.ledger, policy.scope, None)) <= set(policy.required_evidence),
            "missing objective evidence")
    require(_active_geometry(selected, spec.wiring.topology, identifier, authority, parent) == tuple(
            spec.ledger.cite(plane.geometry_fact_id, "geometry")
            for plane in spec.planes), "candidate geometry changed")
    if parent:
        _verified_parent(parent)
        _validate_parent(parent, spec, policy)
        require(spec.intent.weather_sha256 == parent.execution.model.spec.intent.weather_sha256,
                "unapproved weather change")
    if parent or installed_reference is not None:
        fields = tuple(_decode_geometry(spec.ledger.cite(plane.geometry_fact_id, "geometry")) for plane in spec.planes)
        fields = _conductor_fields(spec.ledger, authority, identifier, spec.planes, fields)
        wiring, lineage, changes = _circuit(spec.ledger, spec.purpose, spec.wiring.topology, parent, authority,
                                            spec.planes, fields, spec.equipment, spec.intent, identifier, installed_reference)
        require((spec.wiring, spec.parent, policy.changes) == (wiring, lineage, changes), "revision terms changed")
    physical = domain.fingerprint("physical-request", model.model_id, execution.execution_id,
                                  policy.ledger.purpose, policy.scope, owner)
    return domain.StudyPlan(physical, policy, (domain.CandidatePlan(candidate, execution),), owner, parent)


def _physical_option(spec):
    ledger = spec.ledger
    cited = [ledger.cite(plane.geometry_fact_id, "geometry") for plane in spec.planes]
    cited.extend(ledger.cite(item.fact_id, "equipment") for item in spec.equipment)
    cited.append(ledger.cite(spec.intent.quantity_fact_id, "total_quantity"))
    options = {_option(item) for item in cited} - {None}
    require(len(options) <= 1, "mixed physical candidates")
    return next(iter(options), None)


def _origins(spec):
    ledger = spec.ledger
    candidate = _physical_option(spec)
    origins = []
    for plane in spec.planes:
        origin = fact(ledger, "plane_origin", candidate_id=candidate, applicability=plane.plane_id, optional=True)
        if not origin:
            require(len(spec.planes) == 1, "missing plane_origin: supply a common site datum for every plane")
            require(not any(item.field == "plane_origin" and item.applicability == plane.plane_id
                            for item in ledger.facts) or candidate, "ambiguous plane_origin")
            origins.append((0., 0.))
            continue
        ledger.cite(origin.fact_id, "plane_origin")
        point = json.loads(origin.normalized)
        require(type(point) is list and len(point) == 2, "expected plane_origin [x,y] in metres")
        origins.append(tuple(map(finite_number, point)))
    return tuple(origins)


def _local_tables(plane, field):
    boundary = ((0., 0.), (field.width_m, 0.), (field.width_m, field.depth_m), (0., field.depth_m))
    quantity = field.columns * field.rows
    if field.family == "ci_roof":
        if plane.module_capacity > quantity:
            return _roof_tables(plane, field, boundary, quantity)
        options = RoofOptions(field.module_width_m, field.module_length_m, 0, 0, 0, 0, field.elevation_m, "flush")
        panels = plan_roof_layout(boundary, (), plane=replace(plane, azimuth_deg=0), options=options)
        require(len(panels) == quantity == plane.module_capacity, "hard_infeasible: roof capacity mismatch")
        starts = [panel[0] for panel in panels]
        require(len({round(point[0], 6) for point in starts}) == field.columns, "hard_infeasible: roof columns mismatch")
        return (min(starts, key=lambda point: (point[1], point[0])),)
    options = GroundOptions(plane.tilt_deg, 0, field.pitch_m, field.module_width_m, field.module_length_m,
                            field.rows, field.elevation_m, max_table_columns=field.columns)
    tables = plan_ground_layout(boundary, (), options=options)
    require(len(tables) * quantity == plane.module_capacity, "hard_infeasible: ground capacity mismatch")
    require(all(math.isclose(max(point[0] for point in table) - min(point[0] for point in table),
                             field.columns * field.module_width_m) for table in tables), "partial ground table")
    return tuple((min(point[0] for point in table), -max(point[1] for point in table), field.elevation_m)
                 for table in tables)


def _roof_tables(plane, field, boundary, quantity):
    count, remainder = divmod(plane.module_capacity, quantity)
    require(not remainder, "hard_infeasible: partial roof table")
    length = field.rows * field.module_length_m
    gap = field.pitch_m - length * math.cos(math.radians(field.tilt_deg))
    require(gap > 0, "hard_infeasible: roof pitch must exceed projected table depth")
    options = RoofOptions(field.columns * field.module_width_m, length, 0, gap, 0, 0, field.elevation_m, "raised")
    tables = plan_roof_layout(boundary, (), plane=replace(plane, azimuth_deg=0, module_capacity=count), options=options)
    require(len(tables) == count, "hard_infeasible: roof capacity mismatch")
    return tuple(table[0] for table in tables)


def placement(model, field):
    planes = model.spec.planes
    fields = (field,) if len(planes) == 1 else field
    originals = tuple(_decode_geometry(model.spec.ledger.cite(plane.geometry_fact_id, "geometry")) for plane in planes)
    require(fields == originals, "survey changed after solving")
    _check_survey_losses(model, originals)
    groups = []
    for plane, survey, origin in zip(planes, fields, _origins(model.spec), strict=True):
        angle = math.radians(plane.azimuth_deg)
        cosine, sine = math.cos(angle), math.sin(angle)
        points = _local_tables(plane, survey)
        groups.append(tuple((origin[0] + across * cosine + uphill * sine,
                             origin[1] - across * sine + uphill * cosine, height)
                            for across, uphill, height in points))
    require(len({point for group in groups for point in group}) == sum(map(len, groups)),
            "overlapping table origins: check survey coordinates")
    return groups[0] if len(groups) == 1 else tuple(groups)
