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
from .roof import RoofOptions, plan_roof_layout, validate_roof_revision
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
    study = fact(batch, "study_only_authority", optional=True, candidate_id=candidate_id,
                 applicability=plane_id, revision=geometry.revision)
    require(not (study and section), "conflicting roof authority for " + plane_id)
    authority = study or section
    return domain.Plane(plane_id, field.tilt_deg, field.azimuth_deg, quantity, geometry.fact_id,
                        authority.fact_id if authority else None)


def _inventory(batch, topology, candidate_id):
    counts = Counter()
    trackers = defaultdict(dict)
    for string in topology.strings:
        counts[string.plane_id] += string.module_count
        ports = trackers[string.inverter_id]
        circuit = (string.plane_id, string.module_model, string.module_count)
        require(ports.setdefault(string.mppt, circuit) == circuit,
                "hard_infeasible: different planes or string lengths require independent MPPTs")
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
               "revision": r"revis\w*|change\w*|replace\w*|swap\w*|retrofit|repower|amend\w*"}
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


def _unlocked(text, subject):
    key = rf"\b(?:{subject})\b"
    lock = (rf"\b{_LOCK}\b.*?{key}|{key}\s+(?:(?:is|are)\s+|must (?:remain|be)\s+)?{_LOCK}\b|"
            rf"\bno\s+(?:dc\s+)?{key}\s+(?:changes?|swaps?|replacements?|adjustments?)\b|"
            rf"{key}\s+(?:changes?\s+)?(?:prohibited|forbidden|not allowed)\b")
    for clause in re.split(r"[;\n]|\.(?=\s)|\b(?:but|except|then)\b|(?:,|\band)\s*(?=change|set|swap|replace|adjust)",
                           text, flags=re.I):
        require(not re.search(lock, clause, re.I), "locked or retained field: " + subject)


def _signed_target(clauses, key, target, unit):
    pattern = (rf"{key}(?:\s+from\s+[+-]?[\d.]+(?:\s*(?:deg(?:rees)?|°|m|%))?)?"
               r"\s*(?:to|=|:|at|of)?\s*([+-]?\d+(?:\.\d+)?)(?![\d.])\s*([a-zA-Z]+|°|%)?")
    values = [match for clause in clauses for match in re.findall(pattern, clause, re.I)]
    units = {"deg": ("deg", "degree", "degrees", "°"), "m": ("m", "metres", "meters"),
             "fraction": ("%", "fraction"), "count": ()}
    for value, suffix in values:
        require(not suffix or suffix.lower() in units[unit], "wrong signed target unit")
        require(math.isclose(float(value), target * (100 if suffix == "%" else 1), rel_tol=1e-12),
                "missing exact signed target for " + key)
    require(values, "missing exact signed target for " + key)


def _authorize(owner, subject, *, target=None, name=None, plane=None, planes=(), unit="deg", locks=None):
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
            _signed_target(applicable, key, target, unit)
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
                _authorize(owner, subject, target=target, plane=plane.plane_id, planes=planes,
                           unit="m" if key == "pitch_m" else "deg", locks=subject + "|geometry|orientation|survey")
                if key == "pitch_m":
                    require(plane.module_capacity > field.columns * field.rows, "pitch change requires multiple tables")
                changed.add("geometry")
        if field.wiring_loss != before.wiring_loss:
            _authorize(owner, r"(?:dc[ -])?(?:wiring|conductors?|cables?|cabling)[ -]loss(?:es)?|dc loss(?:es)?",
                       target=field.wiring_loss, unit="fraction", locks="conductors?|cables?|wiring|cabling|loss(?:es)?")
            changed.add("losses")
        if field.mismatch != before.mismatch:
            _authorize(owner, "mismatch(?: loss)?", target=field.mismatch, unit="fraction", locks="mismatch|losses")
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
    label = r"\b(project(?:[ _-]+(?:code|id|scope))?|scope)\b(\s*[:=#]\s*|\s+)"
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


def _parent_reference(text, parent, topology, equipment):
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
    require(scoped or references.intersection(ids.values()), "missing scoped project or parent reference")


def _revision(parent, owner, topology, planes, fields, equipment, physical):
    prior = parent.execution.model
    original = prior.spec
    require(original.ledger.scope == owner.applicability and original.intent.mapped_wind == physical.mapped_wind,
            "unrelated parent scope or weather mapping")
    require(original.intent.site == physical.site and original.intent.module_count == physical.module_count,
            "unapproved site or quantity change")
    for text in dict.fromkeys((owner.raw, owner.normalized)):
        _parent_reference(text, parent, topology, equipment)
    replacements = set()
    for before, after in zip(original.equipment, equipment, strict=True):
        require(before.kind == after.kind, "equipment role changed")
        if (before.model, before.sha256) != (after.model, after.sha256):
            _replacement(owner, before, after)
            replacements.add(after.kind)
    changed = _geometry_changes(owner, prior, planes, fields, "module" in replacements)
    if replacements:
        changed.add("equipment")
    if _circuits(original.wiring.topology) != _circuits(topology):
        _authorize(owner, r"rewir\w*|circuits?|strings?|register|topology", name=topology.topology_id,
                   locks=r"wir(?:ing|es)|circuits?|strings?|register|topology|mppts?|assignments?|terminals?")
        require({item.inverter_id for item in topology.strings} == {item.inverter_id for item in prior.inverters},
                "unapproved physical inverter inventory change")
        changed.add("wiring")
    require(changed, "revision must change a specifically authorized physical input")
    if original.planes != planes and (original.family == "ci_roof" or any(
            old.module_capacity != new.module_capacity for old, new in zip(original.planes, planes, strict=True))):
        changed.add("geometry")
    return changed


def _circuits(topology):
    return {item.string_id: (item.inverter_id, item.mppt, item.plane_id, item.module_count)
            for item in topology.strings}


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
    if not original:
        changes = ()
        if candidate_id:
            changes = (domain.AuthorizedChange("wiring", owner.fact_id, wiring.topology.topology_id),)
        return wiring, None, changes
    changed = _revision(parent, owner, topology, planes, fields, equipment, physical)
    lineage = domain.ParentLineage(original.spec_id, original.wiring.topology.topology_id)
    geometry_key = "roof-geometry" if original.family == "ci_roof" else "geometry"
    digests = {"wiring": topology.topology_id, "geometry": domain.fingerprint(geometry_key, planes),
               "equipment": domain.fingerprint("equipment", equipment),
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
            require(run in assignments and assignments[run][:2] == (inverter, int(mppt))
                    and sockets.get(run, claim.endpoint) == claim.endpoint
                    and claim.condition not in ("disconnected", "locked_open"), "installed endpoint changed")


def _requirements(batch, scope, loss_channel):
    objective = fact(batch, "objective", optional=True, applicability=scope)
    required = ("native_readback", loss_channel) if loss_channel else ("native_readback",)
    if objective and objective.normalized in ("year1_revenue", "incremental_npv"):
        required += ("settlement",)
        if objective.normalized == "incremental_npv":
            required += ("incremental_npv",)
    return required


def _intent(batch, scope, candidate_id, weather_digest, mapped_wind):
    site = fact(batch, "site", candidate_id=candidate_id, applicability=scope)
    total = fact(batch, "total_quantity", candidate_id=candidate_id, applicability=scope)
    limit = fact(batch, "export_limit", optional=True, candidate_id=candidate_id, applicability=scope)
    return domain.PhysicalIntent(site.normalized, site.fact_id, weather_digest, total.normalized, total.fact_id,
                                 mapped_wind, limit.normalized if limit else None, limit.fact_id if limit else None)


def _authorities(batch, scope, owner, planes, basis):
    selected = {plane.roof_authority_id for plane in planes}
    named = any(item.field == "candidate" and item.applicability == scope for item in batch.facts)
    citations = {owner.fact_id}
    for item in batch.facts:
        if item.field == "study_only_authority" and (named or item.fact_id in selected):
            citations.add(item.fact_id)
        if item.applicability == scope and item.field in ("authorization", "zero_loss_comparison_basis"):
            citations.add(item.fact_id)
    if basis:
        require(basis.authority_id in citations, "missing independent zero-loss authority")
    return tuple(sorted(citations))


def _option_evidence(batch, candidate_id, owner):
    if not candidate_id or not any(item.field == "candidate" and item.normalized == candidate_id
                                   and (item.source_id, item.revision) == (owner.source_id, owner.revision)
                                   and item.applicability == owner.applicability for item in batch.facts):
        return batch
    replacement = re.compile(r"(?:(?:authori[sz]ed|permitted|approved) changes\s*[:=]\s*)?"
                             r"([\w.-]+) replaces common (geometry|equipment)\.?", re.I)
    replaced_fields = {match[2].lower() for line in owner.normalized.splitlines()
                       if (match := replacement.fullmatch(line)) and match[1] == candidate_id}
    if not replaced_fields:
        return batch
    for name in replaced_fields:
        subject = "geometry|tilt|azimuth|pitch|losses|mismatch" if name == "geometry" else "equipment|modules?|inverters?"
        _authorize(owner, name, name=candidate_id, locks=subject)
    specific = {(item.field, item.scope, item.applicability) for item in batch.facts
                if item.field in replaced_fields and _option(item) == candidate_id and item.condition == "declared"}
    facts = tuple(item for item in batch.facts if item.model_column != "project" or item.condition != "declared"
                  or (item.field, item.scope, item.applicability) not in specific)
    return domain.ExtractionBatch(batch.sources, facts)


def solve(batch, *, scope, purpose, components, topology, weather_digest, mapped_wind, budget,
          parent=None, loss_channel=None, basis=None, candidate_id=None, authority_id=None, comparison=False):
    require(not batch.diagnostics, "resolve extraction diagnostics before planning: " + "; ".join(batch.diagnostics))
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


def _model(spec, components, fields, candidate_id, parent):
    panel, inverter = components
    ids = sorted({item.inverter_id for item in spec.wiring.topology.strings})
    ratings = [float(item.raw) for item in inverter.fields if item.key == "PMaxOUT"]
    capacity = _capacity(spec, candidate_id)
    require(capacity is not None or spec.intent.export_limit_kw is not None,
            "grid_authority: missing grid permit (approved_capacity or export_limit)")
    require(len(ratings) == 1 and math.isfinite(ratings[0]) and ratings[0] > 0 and ids
            and (capacity is None or ratings[0] * len(ids) <= capacity),
            "grid_authority: inverter capacity exceeds permit or lacks a unique AC rating")
    _check_module_dimensions(panel, fields, parent)
    devices = tuple(domain.Inverter(name, inverter.model, inverter.mppt_count) for name in ids)
    findings = validate_electrical(spec, devices, components=components)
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
        validate_roof_revision(original, spec, policy=policy)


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
