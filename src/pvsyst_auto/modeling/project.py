"""Freeze cited physical options and solve fixed-plane sites in survey-local axes."""

from collections import Counter, defaultdict
from dataclasses import dataclass, fields as members_of, replace
from datetime import date
import json
import math
from typing import Literal, get_args

from .. import domain
from ..domain.evidence import ISOLATED, equivalent, has_incompatible_units
from ..domain.physical import ChangeField
from ..domain.values import Value, finite_number, require
from .electrical import _fields, _number, validate_electrical
from .ground import GroundOptions, plan_ground_layout
from .reconcile import ReconciliationIntent, _ledger_extras, _policy, _typed_holds, reconcile
from .roof import RoofFitError, RoofOptions, plan_roof_layout, validate_roof_revision
from .wiring import propose_wiring

__all__ = ("Field", "field_geometry", "evidence_holds", "validate_conductor_register", "signed_topology",
           "solve", "approval", "placement", "refresh_plan_with_review")
_Source = domain.ExtractionBatch | domain.EvidenceLedger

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
    column = item.model_column
    if column.startswith("candidate="):
        name = column.removeprefix("candidate=")
        require(name and name == name.strip(), "invalid candidate column")
        return name

def _facts(batch, name, candidate_id, applicability=None):
    return [item for item in batch.facts if item.field == name and _option(item) in (None, candidate_id)
            and (applicability is None or item.applicability == applicability)]

def _fact(source, name, candidate=None, subject=None, *, scope=None, optional=False, revision=None):
    items = [f for f in _facts(source, name, candidate, subject) if scope is None or f.scope == scope]
    if candidate is not None and name in ("geometry", "equipment", "total_quantity", "roof_section", "roof_footprint"):
        items = [f for f in items if _option(f) == candidate] or items
    if not items and optional:
        return None
    require(items and equivalent(items), "missing or ambiguous source field: " + name)
    return min(items, key=lambda f: (f.revision != revision, f.fact_id))

def _decode_geometry(citation):
    field = domain.decode_value(Field, json.loads(citation.normalized))
    require(domain.canonical_bytes(field).decode() == citation.normalized, "ambiguous survey geometry")
    return field

def _geometries(source, candidate):
    ids = sorted({f.applicability for f in _facts(source, "geometry", candidate)})
    require(ids, "missing or ambiguous source field: geometry")
    return tuple(_fact(source, "geometry", candidate, key) for key in ids)


def field_geometry(source: _Source, *, model=None) -> Field | tuple[Field, ...]:
    if model is None:
        require(not any(_option(f) for f in source.facts if f.field == "geometry"),
                "select the compiled model for option-specific geometry")
        fields = tuple(map(_decode_geometry, _geometries(source, None)))
    else:
        ledger = model.spec.ledger
        citations = tuple(ledger.cite(p.geometry_fact_id, "geometry") for p in model.spec.planes)
        require(source.sources == ledger.sources and set(citations) <= set(source.facts), "stale geometry citation")
        fields = tuple(map(_decode_geometry, citations))
        require(all(_losses(f) == model.losses for f in fields), "uncited survey loss change")
    return fields[0] if len(fields) == 1 else fields

def _losses(field):
    return domain.Loss("dc_wiring", field.wiring_loss), domain.Loss("mismatch", field.mismatch)

def _requirements(source, scope, loss_channel=None):
    goals = {f.normalized for f in _facts(source, "objective", None, scope)}
    channels = {loss_channel} - {None}
    if isinstance(source, domain.EvidenceLedger):
        for grant in source.active_grants:
            if grant.project_id == scope and grant.purpose == source.purpose and grant.disposition == "grant":
                goals.add(grant.objective)
                if grant.loss_channel:
                    channels.add(grant.loss_channel)
    required = ("native_readback", *sorted(channels))
    if goals & {"year1_revenue", "incremental_npv"}:
        required += ("settlement",)
    return required + ("incremental_npv",) if "incremental_npv" in goals else required

def _offer_gap(terms, reference, retained):
    if retained and terms.get("incremental_cost") == terms.get("incremental_opex") == {0}:
        return False
    if terms.keys() & {"incremental_cost", "incremental_opex"} and len(reference) != 1:
        return True
    try:
        start, day, end = (date.fromisoformat(next(iter(terms[k]))) for k in
                           ("issue_date", "valuation_date", "valid_until"))
    except (KeyError, ValueError):
        return True
    return not (start <= day <= end and terms.get("offer_status") == {"firm"} and "currency" in terms
                and all(len(v) == 1 for v in terms.values()) and terms.keys() & {"capital_cost", "incremental_cost"}
                and terms.keys() & {"annual_opex", "incremental_opex"})

def _commercial(source, scope):
    required = _requirements(source, scope)
    uses = ("compare", "recommend", "quote") if "settlement" in required else ("quote",)
    ids = tuple(s.source_id for s in source.sources)
    if isinstance(source, domain.EvidenceLedger) and not source.tariffs and not _facts(source, "tariff", None, scope):
        yield domain.Hold("commercial_gap", "tariff", "commercial", uses, ids, "Supply a scoped tariff.")
    names = {f.normalized for f in source.facts if f.field == "candidate" and f.applicability == scope}
    refs = {f.normalized for f in _facts(source, "reference_candidate", None, scope)}
    for name in sorted(names) or [None]:
        evidence = _missing_offer(source, scope, name, refs, required)
        if evidence is not None:
            yield domain.Hold("commercial_gap", name or scope, "commercial", uses, evidence or ids,
                              "Supply a firm offer with currency, valid dates, upfront and annual costs.")

def _missing_offer(source, scope, name, refs, required):
    terms, cited = {}, [f.fact_id for f in _facts(source, "candidate", name, scope)]
    for key in ("offer_status", "currency", "valuation_date", "issue_date", "valid_until",
                "capital_cost", "annual_opex", "incremental_cost", "incremental_opex"):
        for f in _facts(source, key, name, scope):
            terms.setdefault(key, set()).add(f.normalized)
            cited.append(f.fact_id)
    needed = "incremental_npv" in required or terms.keys() & {"offer_status", "capital_cost", "incremental_cost"}
    if needed and _offer_gap(terms, refs, refs == {name}):
        return tuple(cited)


def evidence_holds(source: _Source, scope) -> domain.HoldSet:
    holds = list(_commercial(source, scope))
    if isinstance(source, domain.EvidenceLedger):
        holds.extend(source.holds.holds)
        holds.extend(_typed_holds(source, source.sources))
        for gap in source.extraction_gaps:
            if gap.code == "commercial_gap" and not gap.blocks_launch:
                holds.append(domain.Hold("commercial_gap", gap.locator, "commercial", ("quote",),
                                         (gap.source_id,), gap.detail))
    elif has_incompatible_units(source.diagnostics):
        holds.append(domain.Hold("incompatible_units", scope, "project", get_args(domain.Use),
                                 tuple(s.source_id for s in source.sources), "Correct incompatible units."))
    for permit in source.facts:
        if permit.field != "study_only_authority":
            continue
        key = permit.applicability
        ids = tuple(f.fact_id for f in _facts(source, "geometry", _option(permit), key)
                    if f.revision == permit.revision)
        holds.append(domain.Hold("sensitivity_only", key, "project" if key == scope else "plane",
                                 ("recommend", "construct", "quote"), (*ids, permit.fact_id),
                                 f"Document roof section {key} at geometry revision {permit.revision}"))
    return domain.HoldSet(tuple(holds))

def _grants(source, scope, purpose, candidate):
    issued = {i.instrument_id for i in source.instruments if i.project_id == scope and i.signed and i.state == "issued"}
    return tuple(g for g in source.active_grants if g.project_id == scope and g.purpose == purpose
                 and g.disposition == "grant" and g.instrument_id in issued
                 and (not g.candidates or (candidate or "field") in g.candidates))

def _mandate(source, scope, purpose, candidate, authority, budget):
    names = [f for f in source.facts if f.field == "candidate" and f.applicability == scope]
    require(all(_option(f) == f.normalized for f in names), "candidate name and column mismatch")
    grants = _grants(source, scope, purpose, candidate) if isinstance(source, domain.EvidenceLedger) else ()
    if purpose == "as_built":
        require(candidate is None, "reconstruct installed wiring without a proposed option")
    elif candidate or names:
        require(candidate in {f.normalized for f in names} or any(candidate in g.candidates for g in grants),
                "select an explicitly authorized candidate")
    limits = [g.start_limit for g in grants if g.start_limit is not None]
    limits.extend(f.normalized for f in _facts(source, "start_limit", candidate, scope))
    require(budget <= min(limits, default=budget), "budget exceeds signed start limit")
    return _authority(source, scope, candidate, authority, grants)

def _authority(source, scope, candidate, authority, grants):
    if isinstance(source, domain.EvidenceLedger):
        require(not source.grants or grants, "missing applicable signed issued grant")
    owners = _facts(source, "authorization", candidate, scope)
    selected = [f for f in owners if authority in (None, f.fact_id)]
    if selected:
        require(equivalent(selected), "ambiguous scoped owner authorization")
        return min(selected, key=lambda f: f.fact_id)
    applicable = [g for g in grants if authority in (None, g.claim_id)]
    require(not owners and len(applicable) == 1, "missing or ambiguous scoped owner authorization")
    grant, = applicable
    # ProposedWiring and StudyPlan cite a fact ID. Bind that citation to the grant's own anchor.
    anchor = grant.anchors[0]
    block = next(b for b in source.blocks if b.block_id == anchor.block_id)
    return domain.CandidateFact(grant.claim_id, block.locator, block.source_id, block.revision, "authorization",
                                grant.claim_id, grant.claim_id, "id", "project", "approved", scope, "project")


class _Rules:
    """Check the compiled values against the selected option and its immutable base."""

    def __init__(self, source, authority, candidate):
        self.ops, self.used, self.locks = (), set(), set()
        self.base = None
        if not isinstance(source, domain.EvidenceLedger):
            return
        self.locks.update(c.locked_field for c in source.active_restrictions
                          if c.locked_field and c.candidate_id in (None, candidate))
        deltas = [d for d in source.deltas if d.candidate_id == (candidate or "field")]
        grants = _grants(source, source.scope, source.purpose, candidate)
        eligible = {authority, *(g.claim_id for g in grants), *(g.instrument_id for g in grants)}
        for delta in deltas:
            require(delta.authority_id in eligible, "wrong option authority")
            base = delta.base_type, delta.base_ref
            require(self.base in (None, base), "conflicting option bases")
            self.base = base
            self.ops += delta.operations
            self.locks.update(delta.locked_fields)
        self.locks.update(op.field for op in self.ops if op.op == "lock")
        registers = {op.register_source_id for op in self.ops if op.op == "register"}
        require(registers <= {s.source_id for s in source.sources}, "uncited register source")

    def reference(self, source, parent):
        kind, ref = self.base or (None, None)
        if kind == "run":
            require(parent and parent.run_id == ref, "wrong delta parent")
        if kind == "option":
            require(any(_option(f) == ref for f in source.facts), "unknown base option")
            return ref
        if kind == "survey":
            require(any(ref in (f.source_id, f.fact_id, f.applicability) for f in _facts(source, "geometry", None)),
                    "unknown base survey")
        return None

    def remaining(self):
        return (op for op in set(self.ops) - self.used if op.op not in ("keep", "register", "lock"))

    def register(self, target):
        return any(op.op == "register" and op.target in ("wiring", target) for op in self.ops)

    def unlocked(self, *keys):
        require(self.locks.isdisjoint(keys), "locked physical input changed")
        require(not any(op.op == "keep" and op.target in keys for op in self.ops), "retained input changed")

    def value(self, target, group, key, before, after, unit, *, retained=True, registered=False):
        matches = [op for op in self.ops if op.field == key and op.target in (target, group)
                   and op.op in ("set", "adjust", "resize")]
        for op in matches:
            require(op.after_value == after and op.unit in (None, unit), "wrong delta target or unit: " + key)
            require(before is None or op.before_value in (None, before), "wrong delta base: " + key)
            require(key != "module_count" or op.op == "resize", "require a string resize")
        self.used.update(matches)
        if retained and before != after:
            self.unlocked(target, group, key)
            require(registered or matches, "unauthorized change: " + key)
            return True
        return False

    def component(self, target, model, digest=None, *, same_model=False, register=False):
        self.unlocked("equipment", target)
        matches = [op for op in self.ops if op.target == target and op.op in ("add", "replace")]
        require(matches or register, "unauthorized component: " + target)
        for op in matches:
            require(model is None or op.component_model == model, "wrong model: " + target)
            if digest and (same_model or op.component_sha256):
                require(op.component_sha256 == digest, "wrong or missing component digest")
        self.used.update(matches)


_CONDUCTOR = {"area_mm2": "mm2", "length_m": "m", "metal": "id"}


def validate_conductor_register(source: _Source, owner, candidate_id, members, original):
    rules = _Rules(source, owner, candidate_id)
    prior = {m.endpoint[0]: m.conductor for m in original}
    registered = rules.register("conductor")
    for member in members:
        run = member.endpoint[0]
        cable, old = member.conductor, prior.get(run)
        if cable is None:
            require(old is None, "missing retained conductor")
            continue
        require(cable.metal in ("Cu", "Al") and min(finite_number(cable.area_mm2), finite_number(cable.length_m)) > 0,
                "invalid conductor material, area or length")
        for key, unit in _CONDUCTOR.items():
            if rules.value(run, "conductor", key, getattr(old, key, None), getattr(cable, key), unit,
                           retained=run in prior, registered=registered):
                rules.unlocked("wiring")
    require(not any(op.field in _CONDUCTOR for op in rules.remaining()), "unmatched conductor constraint")

def _sockets(topology, endpoints):
    runs = {s.string_id: s for s in topology.strings}
    result = {}
    for key, value in endpoints.items():
        socket = value if isinstance(value, domain.Socket) else domain.Socket(value[0], int(value[1]), value[2])
        require(key in runs and (socket.inverter_id, socket.mppt) == (runs[key].inverter_id, runs[key].mppt),
                "endpoint differs from string assignment")
        result[key] = socket
    require(len(set(result.values())) == len(result), "double-booked socket")
    return result

def _compare_runs(rules, base, topology, original, endpoints, inverter):
    before, after = ({s.string_id: s for s in t.strings} for t in (base, topology))
    if (before, original) != (after, endpoints):
        rules.unlocked("wiring")
    require((original.keys() & after.keys()) <= endpoints.keys(), "missing retained endpoints")
    register = rules.register(topology.name)
    changed = _inventory_changes(rules, base, topology, register, inverter)
    for key in before.keys() - after.keys():
        rules.unlocked(key)
        ops = [op for op in rules.ops if op.op == "disconnect" and op.target == key]
        require(ops and all(op.source_socket in (None, original.get(key)) for op in ops), "unauthorized disconnect")
        rules.used.update(ops)
    for key, run in after.items():
        _check_string(rules, before.get(key), run, original.get(key), endpoints.get(key), register)
    require(not any(op.op in ("transfer", "disconnect") or op.field == "module_count" for op in rules.remaining()),
            "unapplied wiring change")
    return changed

def _inventory_changes(rules, base, topology, register, inverter):
    previous, devices = ({s.inverter_id for s in t.strings} for t in (base, topology))
    changed = set()
    if previous != devices:
        changed.add("equipment")
    prior, proposed = _counts(base), _counts(topology)
    if prior != proposed:
        changed.add("geometry")
    if prior.total() != proposed.total():
        changed.add("capacity")
    rules.unlocked(*changed)
    for key in devices - previous:
        rules.component(key, *inverter, register=register)
    return changed

def _check_string(rules, prior, run, start, end, register):
    key = run.string_id
    if not prior or prior.plane_id != run.plane_id:
        rules.unlocked("geometry")
        rules.component(key, run.module_model, register=register)
        if not prior:
            return
    elif prior.module_model != run.module_model:
        target = key if any(op.target == key and op.op == "replace" for op in rules.ops) else "module"
        rules.component(target, run.module_model, register=register)
    rules.value(key, "capacity", "module_count", prior.module_count, run.module_count, "count")
    if (prior.inverter_id, prior.mppt, start) != (run.inverter_id, run.mppt, end):
        rules.unlocked(key)
        moves = [op for op in rules.ops if op.op == "transfer" and op.target == key]
        require((register or moves) and all((op.source_socket, op.destination_socket) == (start, end) for op in moves),
                "unsigned terminal transfer: " + key)
        rules.used.update(moves)

def _installed_sockets(spec):
    return {f.endpoint[0]: f.endpoint[1:] for f in spec.ledger.facts
            if f.fact_id in spec.ledger.resolved_ids and f.endpoint and f.condition not in ISOLATED}


def signed_topology(source: _Source, topology, endpoints, authority, candidate_id, parent, *,
                    specific=False, reference=None) -> domain.Topology:
    rules = _Rules(source, authority, candidate_id)
    if parent:
        spec = parent.execution.model.spec
        reference = spec.wiring.topology, _installed_sockets(spec)
        if not specific and not endpoints and topology.strings == reference[0].strings:
            endpoints = reference[1]
    if reference:
        base, original = reference
        device = _fact(source, "equipment", candidate_id, scope="inverter", optional=True)
        _compare_runs(rules, base, topology, _sockets(base, original), _sockets(topology, endpoints),
                      (device.normalized if device else None, None))
    return topology

def _verified_parent(parent):
    require(type(parent) is domain.NativeReceipt, "require a verified parent receipt")
    variant, = (item for item in parent.execution.dependencies if item.role == "variant")
    proofs = {"saved_model": variant.sha256, "dependencies": domain.fingerprint("native-inventory", parent.execution.dependencies),
              "intervals": domain.fingerprint("native-intervals", parent.result_sha256, parent.readback)}
    require(parent.saved_model.saved_sha256 == variant.sha256 and not parent.holds.prohibits("compare")
            and all(item.status == "verified" and item.evidence_sha256 == proofs[item.check] for item in parent.findings),
            "require a verified parent receipt")
    return parent.execution.model.spec

def _counts(topology):
    counts = Counter()
    for run in topology.strings:
        counts[run.plane_id] += run.module_count
    return counts

def _inventory(source, topology, name, prior):
    counts, trackers = _counts(topology), defaultdict(set)
    for run in topology.strings:
        trackers[run.inverter_id].add(run.mppt)
    for ports in trackers.values():
        require(sorted(ports) == list(range(1, len(ports) + 1)), "cannot renumber sparse physical MPPTs")
    geometry = _geometries(source, name)
    omitted = {f.applicability for f in geometry} - counts.keys()
    require(omitted <= {r.plane_id for r in prior.strings} if prior else not omitted,
            "survey and register plane mismatch")
    planes, fields = [], []
    for item in geometry:
        key = item.applicability
        if key in omitted:
            continue
        field = _decode_geometry(item)
        fields.append(field)
        section = _fact(source, "roof_section", name, key, optional=True, revision=item.revision)
        if field.family == "ci_roof":
            section = section or _fact(source, "study_only_authority", name, key, optional=True, revision=item.revision)
        else:
            require(not section, "unexpected roof authority")
        planes.append(domain.Plane(key, field.tilt_deg, field.azimuth_deg, counts[key], item.fact_id,
                                   section.fact_id if section else None))
    require(counts.keys() == {p.plane_id for p in planes}, "survey and register plane mismatch")
    require(len({f.family for f in fields}) == 1, "mixed site families")
    require(len({(f.wiring_loss, f.mismatch) for f in fields}) == 1, "heterogeneous loss fractions")
    return tuple(planes), tuple(fields)

def _survey_changes(source, rules, old, base, planes, fields):
    previous = {p.plane_id: old.ledger.cite(p.geometry_fact_id, "geometry") for p in old.planes} if old else {}
    if not old and _facts(source, "geometry", base):
        previous = {f.applicability: f for f in _geometries(source, base)}
    changes = {"geometry"} if old and old.planes != planes else set()
    for plane, field in zip(planes, fields, strict=True):
        key = plane.plane_id
        citation = previous.get(key)
        if not citation:
            require(not previous, "unapproved plane membership change")
            changes.add("geometry")
            continue
        before = _decode_geometry(citation)
        require(before.family == field.family, "unapproved site family")
        for member in members_of(Field):
            attr = member.name
            group = "losses" if attr in ("wiring_loss", "mismatch") else "geometry"
            unit = domain.FIELD_SPECS[attr].unit if attr in domain.FIELD_SPECS else "m" if attr.endswith("_m") else "count"
            if rules.value(key, group, attr, getattr(before, attr), getattr(field, attr), unit):
                changes.add(group)
                if attr == "pitch_m":
                    require(plane.module_capacity > field.columns * field.rows, "pitch change requires multiple tables")
    return changes

def _equipment(source, rules, old, base, name, components, changed):
    entries = []
    for kind, snapshot in zip(("module", "inverter"), components, strict=True):
        fact = _fact(source, "equipment", name, scope=kind)
        require(fact.normalized == snapshot.model, "equipment document does not match native identity")
        entries.append(domain.Equipment(kind, snapshot.model, snapshot.sha256, fact.fact_id))
        common = _fact(source, "equipment", base, scope=kind, optional=True)
        original = next((e for e in old.equipment if e.kind == kind), None) if old else None
        model = original.model if original else common.normalized if common else None
        replacement = any(op.target == kind and op.op in ("add", "replace") for op in rules.ops)
        if replacement or model != snapshot.model or original and original.sha256 != snapshot.sha256:
            changed.add("equipment")
            if model or replacement:
                rules.component(kind, snapshot.model, snapshot.sha256, same_model=model == snapshot.model)
    return tuple(entries)

def _wiring(source, rules, purpose, name, owner, old, prior, topology, equipment, changed):
    claims = _facts(source, "installed_wiring", name, owner.applicability)
    runs = {s.string_id for s in topology.strings}
    require(not any(f.normalized == "disconnected" and f.applicability in runs
                    for f in _facts(source, "string_state", name)), "do not energize disconnected strings")
    if purpose == "as_built":
        return domain.InstalledWiring(topology, tuple(sorted(f.fact_id for f in claims))), None
    require(not claims or prior, "do not reinterpret an installed register as a proposal")
    if prior:
        _check_register(rules, prior, topology, claims, old, equipment[1], changed)
        if not old:
            require(claims and name and topology != prior, "cite a distinct installed register")
            total = _fact(source, "total_quantity", subject=owner.applicability)
            require(total.normalized == sum(r.module_count for r in prior.strings), "installed register quantity mismatch")
    lineage = None
    if old:
        lineage = domain.ParentLineage(old.spec_id, prior.topology_id)
        if prior == topology:
            topology = domain.Topology(domain.fingerprint("child-register", old.spec_id, owner.fact_id), topology.strings)
    return propose_wiring(topology, authorization_ids=(owner.fact_id,), parent=old.wiring if old else None), lineage

def _check_register(rules, prior, topology, claims, old, inverter, changed):
    sockets = _installed_sockets(old) if old else {}
    for f in claims:
        if not f.endpoint:
            require(f.normalized == prior.topology_id, "installed topology changed")
        elif f.condition in ISOLATED:
            require(f.endpoint[0] not in {r.string_id for r in prior.strings}, "installed string disconnected")
        else:
            require(sockets.setdefault(f.endpoint[0], f.endpoint[1:]) == f.endpoint[1:], "installed terminal changed")
    current = {s.string_id: sockets[s.string_id] for s in topology.strings if s.string_id in sockets}
    current.update((op.target, op.destination_socket) for op in rules.ops if op.op == "transfer")
    changed.update(_compare_runs(rules, prior, topology, _sockets(prior, sockets), _sockets(topology, current),
                                 (inverter.model, inverter.sha256)))

def _changes(topology, planes, fields, equipment, physical, changed, owner):
    geometry_key = "roof-geometry" if fields[0].family == "ci_roof" else "geometry"
    digests = {"wiring": topology.topology_id, "geometry": domain.fingerprint(geometry_key, planes),
               "equipment": domain.fingerprint("equipment", equipment, tuple(sorted({s.inverter_id for s in topology.strings}))),
               "capacity": domain.fingerprint("capacity", physical.module_count),
               "losses": domain.fingerprint("losses", fields[0].wiring_loss, fields[0].mismatch)}
    return tuple(domain.AuthorizedChange(key, owner, digest) for key, digest in digests.items()
                 if key == "wiring" or key in changed)

def _compile(source, owner, purpose, name, components, topology, weather, wind, parent, installed):
    scope = owner.applicability
    rules = _Rules(source, owner.fact_id, name)
    old = _verified_parent(parent) if parent else None
    prior = old.wiring.topology if old else installed
    base = rules.reference(source, parent)
    planes, fields = _inventory(source, topology, name, prior)
    changed = _survey_changes(source, rules, old, base, planes, fields)
    equipment = _equipment(source, rules, old, base, name, components, changed)
    site = _fact(source, "site", name, scope)
    total = _fact(source, "total_quantity", name, scope)
    limit = _fact(source, "export_limit", name, scope, optional=True)
    physical = domain.PhysicalIntent(site.normalized, site.fact_id, weather, total.normalized, total.fact_id,
                                     wind, limit.normalized if limit else None, limit.fact_id if limit else None)
    wiring, lineage = _wiring(source, rules, purpose, name, owner, old, prior, topology, equipment, changed)
    common = _fact(source, "total_quantity", base, scope, optional=True)
    if not prior and (not common or rules.value(scope, "capacity", "total_quantity", common.normalized,
                                                total.normalized, "count")):
        changed.add("capacity")
    require(all(op.field in _CONDUCTOR for op in rules.remaining()), "unapplied option change")
    changes = _changes(wiring.topology, planes, fields, equipment, physical, changed, owner.fact_id) if parent or name else ()
    locked = set(get_args(ChangeField)) if parent else rules.locks.intersection(get_args(ChangeField))
    locked.difference_update(c.key for c in changes)
    return (physical, planes, equipment, wiring, lineage), fields, changes, tuple(sorted(locked))


def _resolve_inputs(source, batch, intent, choices, owner, parent):
    # A review covers the exact intake claims. Discover planning gaps without rebinding that review.
    preserve = isinstance(source, domain.EvidenceLedger) and owner.fact_id in source.authority_ids
    discovery = replace(intent, reviews=(), assurance_level="operator_interpreted") if preserve and intent.reviews else intent
    ledger, spec, policy = reconcile(batch, discovery, choices)
    holds = policy.holds | evidence_holds(source, intent.scope)
    if parent:
        holds = holds | parent.holds
    require(spec and not holds.prohibits("launch"), "; ".join(h.code + ": " + h.remedy for h in holds.holds))
    ledger = source if preserve else replace(ledger, holds=holds)
    # ProjectSpec rechecks every physical citation against the original resolutions.
    spec = replace(spec, ledger=ledger, holds=holds)
    return spec, _policy(ledger, intent, holds)


def solve(source: _Source, *, scope, purpose, components, topology, weather_digest, mapped_wind, budget,
          parent=None, loss_channel=None, basis=None, candidate_id=None, authority_id=None, comparison=False,
          installed_reference=None, granted_uses=None, disclosure_sha256=None):
    require((purpose == "revision") == (parent is not None), "provide a baseline only for a revision")
    batch, extras, choices = source, {}, ()
    if isinstance(source, domain.EvidenceLedger):
        require((source.scope, source.purpose) == (scope, purpose), "wrong source scope or purpose")
        batch = domain.ExtractionBatch(source.sources, source.facts, source.diagnostics)
        extras, choices = _ledger_extras(source), source.choices
    owner = _mandate(source, scope, purpose, candidate_id, authority_id, budget)
    if owner not in batch.facts:
        batch = replace(batch, facts=(*batch.facts, owner))
    inputs, fields, changes, locked = _compile(source, owner, purpose, candidate_id, components, topology,
                                               weather_digest, mapped_wind, parent, installed_reference)
    authorities = tuple(sorted(f.fact_id for f in batch.facts if f.field == "study_only_authority" or
                               f.applicability == scope and f.field in ("authorization", "zero_loss_comparison_basis")))
    intent = ReconciliationIntent(purpose, scope, fields[0].family, tuple((s.source_id, s.revision) for s in batch.sources),
                                  budget, (candidate_id or "field",), *inputs, authorities, locked, changes,
                                  _requirements(source, scope, loss_channel), basis, **extras,
                                  granted_uses=granted_uses or (), disclosure_sha256=disclosure_sha256)
    spec, policy = _resolve_inputs(source, batch, intent, choices, owner, parent)
    if parent:
        _validate_parent(parent, spec, policy)
    model = _model(spec, components, fields, candidate_id)
    field = fields[0] if len(fields) == 1 else fields
    model = _verify_fit(model, components[0], fields, field, parent, comparison and candidate_id)
    return policy, model, field, owner.fact_id

def _verify_fit(model, panel, fields, field, parent, comparison):
    spec = model.spec
    try:
        if model.feasible:
            _check_module_dimensions(panel, fields, parent)
            placement(model, field)
    except _HardInfeasible as error:
        ids = tuple(p.geometry_fact_id for p in spec.planes)
        finding = domain.Finding("hard_infeasible", spec.ledger.scope, ids, str(error))
        model = replace(model, findings=model.findings + (finding,), holds=_restrictions(spec, (finding,)))
    if not model.feasible and not comparison:
        reasons = (item.detail for item in model.findings if item.status == "hard_infeasible")
        raise _HardInfeasible("hard_infeasible: " + "; ".join(reasons))
    return model


class _HardInfeasible(ValueError):
    """A documented physical limit rules out the candidate."""

def _fits(condition, detail):
    if not condition:
        raise _HardInfeasible(detail)

def _restrictions(spec, findings):
    exclusions = tuple(domain.Hold("hard_infeasible", item.subject, "project", ("launch",), item.evidence_ids,
                                   "Revise the design: " + item.detail)
                       for item in findings if item.status == "hard_infeasible")
    return spec.holds | domain.HoldSet(exclusions)

def _check_module_dimensions(panel, fields, parent):
    replacement = parent and any(item.kind == "module" and item.sha256 != panel.sha256
                                 for item in parent.execution.model.spec.equipment)
    for key, attr in (("LargApp", "module_width_m"), ("LongApp", "module_length_m")):
        value = _number(_fields(panel), key, optional=True)
        if value is not None or replacement:
            _fits(value is not None and all(math.isclose(getattr(f, attr), value) for f in fields),
                  "survey and PAN dimensions disagree")

def _allocation_findings(spec, findings, permit, rating, ids, inverter):
    claims, overloaded = (spec.equipment[1].fact_id,), {}
    if permit and rating * len(ids) > permit.normalized:
        detail = f"grid_authority: inverter capacity exceeds permit: {len(ids)} × {rating:g} kW > {permit.normalized:g} kW"
        findings.append(domain.Finding("hard_infeasible", spec.ledger.scope, (*claims, permit.fact_id), detail))
    ports = defaultdict(list)
    for run in spec.wiring.topology.strings:
        ports[f"{run.inverter_id}:MPPT:{run.mppt}"].append(run)
    for subject, runs in sorted(ports.items()):
        if len({(r.plane_id, r.module_model, r.module_count) for r in runs}) > 1:
            geometry = tuple(plane.geometry_fact_id for plane in spec.planes)
            findings.append(domain.Finding("hard_infeasible", subject, (*claims, *geometry),
                                           "different planes or string lengths require independent MPPTs"))
        if len(runs) > inverter.terminals_per_mppt:
            names = ", ".join(r.string_id for r in runs)
            overloaded[subject] = f"{len(runs)} strings ({names}) > {inverter.terminals_per_mppt} inputs per MPPT"
    for index, finding in enumerate(findings):
        if finding.status == "hard_infeasible" and finding.subject in overloaded:
            findings[index] = replace(finding, detail=f"{finding.detail}: {overloaded.pop(finding.subject)}")

def _model(spec, components, fields, candidate_id):
    inverter = components[1]
    ids = sorted({s.inverter_id for s in spec.wiring.topology.strings})
    permit = _fact(spec.ledger, "approved_capacity", candidate_id, spec.ledger.scope, optional=True)
    require(permit or spec.intent.export_limit_kw is not None,
            "grid_authority: missing grid permit (approved_capacity or export_limit)")
    rating = _number(_fields(inverter, converter=True), "PMaxOUT")
    require(rating > 0 and ids, "grid_authority: supply a unique positive AC inverter rating")
    devices = tuple(domain.Inverter(name, inverter.model, inverter.mppt_count) for name in ids)
    findings = list(validate_electrical(spec, devices, components=components))
    _allocation_findings(spec, findings, permit, rating, ids, inverter)
    variables = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc")
    if spec.intent.mapped_wind:
        variables += ("WindVel",)
    return domain.ModelPlan(spec, devices, _losses(fields[0]), variables, tuple(findings), _restrictions(spec, findings))

def _validate_parent(parent, spec, policy):
    original = parent.execution.model.spec
    require(spec.parent == domain.ParentLineage(original.spec_id, original.wiring.topology.topology_id),
            "wrong revision parent")
    origins = {p.plane_id: point for p, point in zip(original.planes, _origins(original), strict=True)}
    require(original.family == spec.family and tuple(origins.get(p.plane_id) for p in spec.planes) == _origins(spec),
            "unapproved plane relocation")
    require(original.ledger.scope == spec.ledger.scope == policy.scope, "unrelated parent scope")
    for key in ("site", "weather_sha256", "mapped_wind", "export_limit_kw"):
        require(getattr(original.intent, key) == getattr(spec.intent, key), "unapproved change: " + key)
    permits = [_fact(s.ledger, "approved_capacity", _physical_option(s), policy.scope, optional=True)
               for s in (original, spec)]
    require(len({p.normalized if p else None for p in permits}) == 1, "unapproved AC permit change")
    if spec.family == "ci_roof":
        validate_roof_revision(original, spec, policy=policy)
        if not any(change.key == "geometry" for change in policy.changes):
            old_fp = {p.plane_id: _footprint(original.ledger, _physical_option(original), p.plane_id)
                      for p in original.planes}
            new_fp = {p.plane_id: _footprint(spec.ledger, _physical_option(spec), p.plane_id)
                      for p in spec.planes}
            require(old_fp == new_fp, "unapproved roof footprint change")


def approval(model, policy, owner, execution, parent, *, installed_reference=None):
    require(model == execution.model, "model changed after compilation")
    spec = model.spec
    require((spec.purpose == "revision") == (parent is not None), "revision requires its verified parent")
    candidate, = policy.allowed_candidates
    name = None if candidate == "field" and _physical_option(spec) is None else candidate
    authority = _mandate(spec.ledger, policy.scope, spec.purpose, name, owner, policy.budget)
    if parent:
        _validate_parent(parent, spec, policy)
    inputs, _, changes, locked = _compile(spec.ledger, authority, spec.purpose, name, spec.equipment,
                                         spec.wiring.topology, spec.intent.weather_sha256, spec.intent.mapped_wind,
                                         parent, installed_reference)
    require(inputs == (spec.intent, spec.planes, spec.equipment, spec.wiring, spec.parent), "candidate inputs changed")
    require((policy.changes, policy.locked_fields) == (changes, locked), "revision terms changed")
    require(set(_requirements(spec.ledger, policy.scope, None)) <= set(policy.required_evidence),
            "missing objective evidence")
    field_geometry(spec.ledger, model=model)
    physical = domain.fingerprint("physical-request", model.model_id, execution.execution_id,
                                  policy.ledger.purpose, policy.scope, owner)
    return domain.StudyPlan(physical, policy, (domain.CandidatePlan(candidate, execution),), owner, parent)


def refresh_plan_with_review(original_plan: domain.StudyPlan, reviewed_ledger: domain.EvidenceLedger, *,
                             reviewed_uses: tuple[domain.Use, ...],
                             accountable_uses: tuple[domain.Use, ...]) -> domain.StudyPlan:
    policy = replace(original_plan.policy, ledger=reviewed_ledger, reviewed_uses=reviewed_uses,
                     accountable_uses=accountable_uses)
    candidates = []
    for candidate in original_plan.candidates:
        model = replace(candidate.model, spec=replace(candidate.model.spec, ledger=reviewed_ledger))
        plan = replace(candidate.plan, model=model) if isinstance(candidate.plan, domain.NativeExecutionPlan) else model
        candidates.append(replace(candidate, plan=plan))
    refreshed = replace(original_plan, policy=policy, candidates=tuple(candidates))
    require(domain.review_lineage_compatible(original_plan, refreshed), "incompatible review lineage")
    return refreshed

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
        origin = _fact(ledger, "plane_origin", candidate, plane.plane_id, optional=True)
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

def _ring_key(points):
    if points and points[-1] == points[0]:
        points = points[:-1]
    forward = tuple((round(float(x), 6), round(float(y), 6)) for x, y in points)
    variants = []
    for seq in (forward, tuple(reversed(forward))):
        variants.extend(seq[i:] + seq[:i] for i in range(len(seq)))
    return min(variants)


def _polygon(raw):
    require(type(raw) is list and len(raw) >= 3, "invalid roof polygon")
    points = []
    for point in raw:
        require(type(point) is list and len(point) == 2, "expected polygon [x,y] pairs in metres")
        points.append((finite_number(point[0]), finite_number(point[1])))
    if points[-1] == points[0]:
        points.pop()
    require(len(points) >= 3, "invalid roof polygon")
    return tuple(points)


def _footprint(ledger, candidate, plane_id):
    citation = _fact(ledger, "roof_footprint", candidate, plane_id, optional=True)
    if citation is None:
        return None
    ledger.cite(citation.fact_id, "roof_footprint")
    data = json.loads(citation.normalized)
    require(type(data) is dict and "boundary" in data
            and set(data) <= {"unit", "boundary", "cutouts", "setback_m", "cutout_clearance_m"},
            "invalid roof_footprint payload")
    require(data.get("unit", "m") == "m", "roof_footprint requires metre units")
    boundary = _polygon(data["boundary"])
    cutouts_raw = data.get("cutouts", [])
    require(type(cutouts_raw) is list, "invalid roof cutouts")
    cutouts = tuple(_polygon(item) for item in cutouts_raw)
    setback = finite_number(data.get("setback_m", 0.0))
    clearance = finite_number(data.get("cutout_clearance_m", 0.0))
    require(setback >= 0 and clearance >= 0, "negative roof setback or clearance")
    dxf_rings = [f for f in ledger.facts if f.field == "dxf_ring"]
    if dxf_rings:
        allowed = {_ring_key(_polygon(json.loads(item.normalized)["vertices"])) for item in dxf_rings}
        require(_ring_key(boundary) in allowed and all(_ring_key(hole) in allowed for hole in cutouts),
                "roof_footprint polygon does not match cited DXF rings")
    return boundary, cutouts, setback, clearance


def _pack_roof(boundary, cutouts, plane, options):
    try:
        return plan_roof_layout(boundary, cutouts, plane=plane, options=options)
    except RoofFitError as error:
        raise _HardInfeasible(str(error)) from error


def _local_tables(plane, field, footprint=None):
    boundary = ((0., 0.), (field.width_m, 0.), (field.width_m, field.depth_m), (0., field.depth_m))
    cutouts, setback, clearance = (), 0.0, 0.0
    if footprint is not None:
        boundary, cutouts, setback, clearance = footprint
    quantity = field.columns * field.rows
    if field.family == "ci_roof":
        if plane.module_capacity > quantity:
            return _roof_tables(plane, field, boundary, quantity, cutouts, setback, clearance)
        if footprint is not None:
            options = RoofOptions(field.columns * field.module_width_m, field.rows * field.module_length_m,
                                  0, 0, setback, clearance, field.elevation_m, "flush")
            tables = _pack_roof(boundary, cutouts, replace(plane, azimuth_deg=0, module_capacity=1), options)
            _fits(len(tables) == 1 and quantity == plane.module_capacity, "roof capacity mismatch")
            return (tables[0][0],)
        options = RoofOptions(field.module_width_m, field.module_length_m, 0, 0, 0, 0, field.elevation_m, "flush")
        panels = _pack_roof(boundary, (), replace(plane, azimuth_deg=0), options)
        _fits(len(panels) == quantity == plane.module_capacity, "roof capacity mismatch")
        starts = [panel[0] for panel in panels]
        _fits(len({round(point[0], 6) for point in starts}) == field.columns, "roof columns mismatch")
        return (min(starts, key=lambda point: (point[1], point[0])),)
    options = GroundOptions(plane.tilt_deg, 0, field.pitch_m, field.module_width_m, field.module_length_m,
                            field.rows, field.elevation_m, max_table_columns=field.columns)
    tables = plan_ground_layout(boundary, (), options=options)
    _fits(len(tables) * quantity == plane.module_capacity, "ground capacity mismatch")
    _fits(all(math.isclose(max(p[0] for p in table) - min(p[0] for p in table), field.columns * field.module_width_m)
              for table in tables), "partial ground table")
    return tuple((min(point[0] for point in table), -max(point[1] for point in table), field.elevation_m)
                 for table in tables)


def _roof_tables(plane, field, boundary, quantity, cutouts=(), setback=0.0, clearance=0.0):
    count, remainder = divmod(plane.module_capacity, quantity)
    _fits(not remainder, "partial roof table")
    length = field.rows * field.module_length_m
    gap = field.pitch_m - length * math.cos(math.radians(field.tilt_deg))
    _fits(gap > 0, "roof pitch must exceed projected table depth")
    options = RoofOptions(field.columns * field.module_width_m, length, 0, gap, setback, clearance,
                          field.elevation_m, "raised")
    tables = _pack_roof(boundary, cutouts, replace(plane, azimuth_deg=0, module_capacity=count), options)
    _fits(len(tables) == count, "roof capacity mismatch")
    return tuple(table[0] for table in tables)


def placement(model, field):
    planes = model.spec.planes
    fields = (field,) if len(planes) == 1 else field
    require(field_geometry(model.spec.ledger, model=model) == field, "survey changed after solving")
    candidate = _physical_option(model.spec)
    groups = []
    for plane, survey, origin in zip(planes, fields, _origins(model.spec), strict=True):
        angle = math.radians(plane.azimuth_deg)
        cosine, sine = math.cos(angle), math.sin(angle)
        footprint = _footprint(model.spec.ledger, candidate, plane.plane_id) if survey.family == "ci_roof" else None
        points = _local_tables(plane, survey, footprint)
        groups.append(tuple((origin[0] + across * cosine + uphill * sine,
                             origin[1] - across * sine + uphill * cosine, height)
                            for across, uphill, height in points))
    require(len({point for group in groups for point in group}) == sum(map(len, groups)),
            "overlapping table origins: check survey coordinates")
    return groups[0] if len(groups) == 1 else tuple(groups)
