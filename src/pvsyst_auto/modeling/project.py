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


def _inventory(batch, topology, candidate_id):
    counts = Counter()
    trackers = defaultdict(set)
    for string in topology.strings:
        counts[string.plane_id] += string.module_count
        trackers[string.inverter_id].add(string.mppt)
    for ports in trackers.values():
        require(sorted(ports) == list(range(1, len(ports) + 1)), "cannot renumber sparse physical MPPTs")
    geometry = _geometries(batch, candidate_id)
    require(counts.keys() == {item.applicability for item in geometry}, "survey and register plane mismatch")
    fields = tuple(map(_decode_geometry, geometry))
    require(len({field.family for field in fields}) == 1, "mixed site families")
    require(len({(field.wiring_loss, field.mismatch) for field in fields}) == 1,
            "heterogeneous loss fractions require separate evidence and readback")
    planes = tuple(_plane(batch, item, field, counts[item.applicability], candidate_id)
                   for item, field in zip(geometry, fields, strict=True))
    return planes, fields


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
               "revision": r"revis\w*|change\w*|replace\w*|swap\w*|retrofit|repower|amend\w*|transfer|rewire|upgrade"}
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
        clauses = re.split(r"[;\n]|\.(?=\s)", text)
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
            _signed_target(applicable, key, target, unit, before)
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


def _geometry_changes(owner, prior, planes, fields, module_replaced):
    old = prior.spec
    require(tuple(plane.plane_id for plane in planes) == tuple(plane.plane_id for plane in old.planes),
            "unapproved plane membership change")
    changed = set()
    for plane, field in zip(old.planes, fields, strict=True):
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
        if field.wiring_loss != before.wiring_loss:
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
_TRANSFER = re.compile(rf"\b(?:move|transfer|reassign|reroute)\s+(?:(?:string|circuit|home[ -]?run)\s+)?"
                       rf"({_TAG})(?:\s+from\s+{_SOCKET})?\s+(?:to|onto)\s+{_SOCKET}", re.I)
_ADDITION = re.compile(rf"\b(?:add|install (?:an? )?additional)\s+(?:(?:one|1|an?|new|additional)\s+)*"
                       rf"inverter\s+({_TAG})(?![\w-])", re.I)
_DISCONNECT = re.compile(rf"\b(?:disconnect|isolate)\s+(?:string|circuit|home[ -]?run)\s+({_TAG})(?![\w-])", re.I)
_CONDUCTOR_ONLY = re.compile(r"\b(?:(?:dc[ -])?(?:conductors?|cables?|cabling)[ -]only|only (?:the )?(?:dc )?"
                             r"(?:conductors?|cables?|cabling))\b", re.I)


def _routing_actions(text):
    moves, additions, isolated = {}, set(), set()
    delimiter = r"[;\n]|\.(?=\s)|(?:,|\band\b|\bbut\b)\s*(?=no\b|do not|never|must not|transfer|move|add|disconnect)"
    for sentence in re.split(delimiter, text, flags=re.I):
        if re.search(r"\b(?:never|do not|must not|cannot|no|prohibit\w*|forbid\w*)\b", sentence, re.I):
            continue
        matches = tuple(_TRANSFER.finditer(sentence))
        verbs = re.findall(r"\b(?:move|transfer|reassign|reroute)\s+(?:string|circuit|home[ -]?run)\b", sentence, re.I)
        require(len(matches) >= len(verbs), "identify the exact transfer string, inverter, MPPT and terminal")
        for match in matches:
            run, *sockets = match.groups()
            start, end = tuple(sockets[:3]), tuple(sockets[3:])
            require(moves.setdefault(run, (start, end)) == (start, end), "conflicting transfers for " + run)
        additions.update(_ADDITION.findall(sentence))
        isolated.update(_DISCONNECT.findall(sentence))
    require(not moves.keys() & isolated, "a terminal transfer cannot disconnect the same string")
    return moves, additions, isolated


def _routes(owner):
    actions = _routing_actions(owner.normalized)
    require(_routing_actions(owner.raw) == actions, "original and normalized routing instructions differ")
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


def _apply_routes(topology, endpoints, actions):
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
        require(not source[0] or routes[run] == source, "wrong signed source terminal for " + run)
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
    actions = _routes(instruction)
    if parent:
        basis = parent.execution.model.spec.wiring.topology
        original = _parent_sockets(parent)
        if not any(actions):
            if original and endpoints:
                require(original == endpoints, "unsigned terminal transfer or disconnect")
            if original and topology != basis and not endpoints:
                require(_circuits(topology) == _circuits(basis), "supply exact terminal assignments for changed wiring")
            return topology if specific else _retained_wiring(batch, owner, basis, name, parent)
    else:
        if not any(actions):
            return topology
        require(not specific or reference, "supply the signed reference register to verify terminal changes")
        basis, original = reference or (topology, endpoints)
    child, destinations = _apply_routes(basis, original, actions)
    if specific:
        require(child.strings == tuple(sorted(topology.strings, key=lambda run: run.string_id)) and endpoints == destinations,
                "proposed register differs from the signed transfers or untouched endpoints")
    return child


def _wiring_changes(parent, owner, topology):
    before = parent.execution.model.spec.wiring.topology
    actions = _routes(owner)
    changed = set()
    if any(actions):
        expected, _ = _apply_routes(before, _parent_sockets(parent), actions)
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


def _revision(parent, owner, topology, planes, fields, equipment, physical):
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
    changed = _geometry_changes(owner, prior, planes, fields, "module" in replacements)
    changed.update(changes)
    if replacements:
        changed.add("equipment")
    if _CONDUCTOR_ONLY.search(owner.normalized):
        require(changed == {"losses"} and all(field.mismatch == _decode_geometry(original.ledger.cite(
                plane.geometry_fact_id, "geometry")).mismatch for plane, field in zip(original.planes, fields, strict=True)),
                "conductor-only work requires a cited DC wiring loss change and no other physical change")
    require(changed, "revision must change a specifically authorized physical input")
    if original.planes != planes and (original.family == "ci_roof" or any(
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
    if _routes(_option_instruction(batch, owner, candidate_id))[1]:
        changed.add("equipment")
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


def _circuit(batch, purpose, topology, parent, owner, planes, fields, equipment, physical, candidate_id):
    claims = [item for item in batch.facts if item.field == "installed_wiring" and item.applicability == owner.applicability]
    runs = {item.string_id for item in topology.strings}
    require(not any(item.normalized == "disconnected" and item.applicability in runs
                    for item in _facts(batch, "string_state", candidate_id)), "do not energize disconnected strings")
    if purpose == "as_built":
        wiring = domain.InstalledWiring(topology, tuple(sorted(item.fact_id for item in claims)))
        return wiring, None, ()
    original = parent.execution.model.spec if parent else None
    if claims:
        require(original and all(item.endpoint or item.normalized == original.wiring.topology.topology_id
                                 for item in claims), "do not reinterpret an installed register as a proposal")
        _check_endpoints(original, claims)
    if original and original.wiring.topology == topology:
        topology = domain.Topology(domain.fingerprint("child-register", original.spec_id, owner.fact_id),
                                   topology.strings)
    wiring = propose_wiring(topology, authorization_ids=(owner.fact_id,), parent=original.wiring if original else None)
    lineage = None
    if original:
        instruction = _option_instruction(batch, owner, candidate_id)
        changed = _revision(parent, instruction, topology, planes, fields, equipment, physical)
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


def _quote_gaps(batch, scope, objectives):
    facts = tuple(item for item in batch.facts if item.applicability == scope)
    if "incremental_npv" not in objectives:
        return
    candidates = {item.normalized for item in facts if item.field == "candidate"}
    reference = {item.normalized for item in facts if item.field == "reference_candidate"}
    common = [item for item in facts if item.scope == "commercial" and _option(item) is None]
    for name in sorted(candidates) or [None]:
        terms = [item for item in facts if item.scope == "commercial" and _option(item) == name]
        missing = tuple(_quote_requirements(terms, common, reference))
        if missing:
            evidence = tuple(item.fact_id for item in facts if item.field == "objective" or
                             (_option(item) == name and item.field in ("candidate", "offer_status", "quote_id")))
            subject = name or scope
            remedy = f"Supply a matching firm quote for {subject}: " + ", ".join(missing) + "."
            yield domain.Hold("commercial_gap", subject, "commercial", ("compare", "recommend", "quote"), evidence, remedy)


def _commercial_holds(batch, scope, objectives):
    gaps = {hold.subject: hold for hold in _quote_gaps(batch, scope, objectives)}
    financial = bool(objectives & {"year1_revenue", "incremental_npv"})
    uses = ("compare", "recommend", "quote") if financial else ("quote",)
    issues = defaultdict(list)
    citations = defaultdict(set)
    for issue in batch.diagnostics:
        if not issue.startswith("commercial:"):
            continue
        sources = {source.source_id for source in batch.sources if source.source_id in issue}
        subject = _quote_subject(batch, issue, sources, gaps) or scope
        citations[subject].update(sources or (source.source_id for source in batch.sources))
        detail = issue.removeprefix("commercial:").strip().partition(" | ")[0]
        missing = sorted(source for source in sources if source not in detail)
        issues[subject].append(detail + (" [" + ", ".join(missing) + "]" if missing else ""))
    if not financial:
        for item in batch.facts:
            if item.field != "offer_status" or item.applicability != scope or item.normalized == "firm":
                continue
            citations[scope].add(item.fact_id)
            anchor = item.locator.partition(" | ")[0]
            if not any(anchor in message and item.source_id in message for message in issues[scope]):
                issues[scope].append(f"Supply a firm quote instead of {item.normalized} at {item.source_id}:{anchor}")
    for subject, messages in issues.items():
        remedy = "Correct the commercial evidence: " + "; ".join(dict.fromkeys(messages))
        if subject in gaps:
            citations[subject].update(gaps[subject].evidence_ids)
            remedy = gaps[subject].remedy + " " + remedy
        gaps[subject] = domain.Hold("commercial_gap", subject, "commercial", uses, tuple(citations[subject]), remedy)
    return tuple(gaps.values())


def _quote_subject(batch, issue, sources, gaps):
    if not gaps:
        return None
    option = re.search(r"\bcandidate=([\w.-]+)", issue)
    if option and option[1] in gaps:
        return option[1]
    row = re.search(r"\bline:\d+(?=:column:)", issue)
    if row:
        names = {_option(item) for item in batch.facts if item.source_id in sources and item.scope == "commercial"
                 and item.locator.startswith(row[0] + ":column:") and _option(item) in gaps}
        if len(names) == 1:
            return next(iter(names))
    return None


def evidence_holds(batch, scope):
    objectives = {item.normalized for item in batch.facts if item.field == "objective" and item.applicability == scope}
    return domain.HoldSet((*_study_restrictions(batch, scope), *_commercial_holds(batch, scope, objectives)))


def _intent(batch, scope, candidate_id, weather_digest, mapped_wind):
    site = fact(batch, "site", candidate_id=candidate_id, applicability=scope)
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
          parent=None, loss_channel=None, basis=None, candidate_id=None, authority_id=None, comparison=False):
    issues = [issue for issue in batch.diagnostics if not issue.startswith("commercial:")]
    require(not issues, "resolve extraction diagnostics before planning: " + "; ".join(issues))
    require((purpose == "revision") == (parent is not None), "provide a baseline only for a revision")
    if parent is not None:
        _verified_parent(parent)
    owner = _mandate(batch, scope, purpose, candidate_id, authority_id)
    maximum = fact(batch, "start_limit", optional=True, applicability=scope)
    require(not maximum or budget <= maximum.normalized, "budget exceeds signed start limit")
    selected = _option_evidence(batch, candidate_id, owner)
    planes, fields = _inventory(selected, topology, candidate_id)
    equipment = _equipment(selected, components, candidate_id)
    physical = _intent(batch, scope, candidate_id, weather_digest, mapped_wind)
    wiring, lineage, changes = _circuit(batch, purpose, topology, parent, owner, planes, fields, equipment,
                                        physical, candidate_id)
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
    field = fields[0] if len(fields) == 1 else fields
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
    require(original.family == spec.family and _origins(original) == _origins(spec), "unapproved plane relocation")
    require(original.ledger.scope == spec.ledger.scope == policy.scope, "unrelated parent scope")
    require(original.intent.export_limit_kw == spec.intent.export_limit_kw, "unapproved grid change: export limit")
    candidate, = policy.allowed_candidates
    require(_capacity(original, _physical_option(original)) == _capacity(spec, candidate),
            "unapproved AC permit change")
    if spec.family == "ci_roof":
        sections = roof_holds(spec.ledger, spec.planes)
        spec.holds.includes(_common_holds(sections, spec.holds))
        validate_roof_revision(original, replace(spec, holds=spec.holds | sections), policy=policy)


def approval(model, policy, owner, execution, parent):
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
                                   spec.intent.mapped_wind), "candidate physical intent changed")
    require(all(item.fact_id == fact(selected, "equipment", scope=item.kind, candidate_id=identifier).fact_id
                for item in spec.equipment), "candidate equipment changed")
    require(set(_requirements(spec.ledger, policy.scope, None)) <= set(policy.required_evidence),
            "missing objective evidence")
    require(_geometries(selected, identifier) == tuple(spec.ledger.cite(plane.geometry_fact_id, "geometry")
            for plane in spec.planes), "candidate geometry changed")
    if parent:
        _verified_parent(parent)
        _validate_parent(parent, spec, policy)
        require(spec.intent.weather_sha256 == parent.execution.model.spec.intent.weather_sha256,
                "unapproved weather change")
        fields = tuple(_decode_geometry(spec.ledger.cite(plane.geometry_fact_id, "geometry")) for plane in spec.planes)
        wiring, lineage, changes = _circuit(spec.ledger, spec.purpose, spec.wiring.topology, parent, authority,
                                            spec.planes, fields, spec.equipment, spec.intent, identifier)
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
    groups = []
    for plane, survey, origin in zip(planes, fields, _origins(model.spec), strict=True):
        require(survey == _decode_geometry(model.spec.ledger.cite(plane.geometry_fact_id, "geometry")),
                "survey changed after solving")
        angle = math.radians(plane.azimuth_deg)
        cosine, sine = math.cos(angle), math.sin(angle)
        points = _local_tables(plane, survey)
        groups.append(tuple((origin[0] + across * cosine + uphill * sine,
                             origin[1] - across * sine + uphill * cosine, height)
                            for across, uphill, height in points))
    require(len({point for group in groups for point in group}) == sum(map(len, groups)),
            "overlapping table origins: check survey coordinates")
    return groups[0] if len(groups) == 1 else tuple(groups)
