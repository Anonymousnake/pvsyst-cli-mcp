"""Independent evidence reconstruction and native replay boundary."""

import json
import math
import re
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from typing import NamedTuple
from uuid import uuid4
from zipfile import ZipFile

from . import decision, domain
from .delivery.integrity import verify_archive
from .domain.study import _same_execution_inputs
from .intake.packet import reconstruct_inspection
from .intake.registers import Conductor
from .modeling.project import (
    approval, evidence_holds, field_geometry, placement, signed_topology, solve, validate_conductor_register,
)
from .native.session import compile_native_plan, decode_component


def parent_charges(parent):
    return sum(item.charged for item in parent.attempts) if parent else 0


def approved_options(inspection, *, purpose=None):
    names = set()
    for fact in inspection.ledger.facts:
        if fact.field != "candidate":
            continue
        name = fact.normalized
        domain.require(fact.applicability == inspection.scope and fact.model_column == f"candidate={name}",
                       "candidate is not signed for this project and option")
        domain.require(not re.fullmatch(r"[a-fA-F0-9]{64}", name), "option name collides with a plan reference")
        names.add(name)
    return () if purpose == "as_built" else tuple(sorted(names))


def document_holds(inspection):
    return inspection.holds | evidence_holds(inspection.ledger, inspection.scope)


def check_documents(inspection):
    manifest = {source.source_id: source for source in inspection.ledger.sources}
    domain.require(len(manifest) == len(inspection.documents) and all(
        manifest.get(document.logical_id) == document.source(inspection.scope) for document in inspection.documents),
        "stale original source or project binding")
    domain.require(inspection.intake_state != "needs_binding", "bind documentary evidence before planning")
    domain.require(all(item.applicability == inspection.scope for item in inspection.ledger.facts
                       if item.scope in ("project", "commercial")), "project_scope_mismatch: unrelated project evidence")
    holds = document_holds(inspection)
    if holds.prohibits("launch"):
        raise ValueError("; ".join(hold.code + ": " + hold.remedy for hold in holds.holds
                                   if "launch" in hold.prohibited_uses))


def validate_option_set(inspection, plan):
    identifiers = tuple(item.candidate_id for item in plan.candidates)
    names = approved_options(inspection)
    if names and plan.policy.ledger.purpose == "as_built":
        domain.require(identifiers == ("field",) and plan.baseline is None,
                       "acquire only the installed field before comparing retrofit options")
        return ()
    domain.require(not names or names == identifiers, "missing or unauthorized signed option")
    return names


def owner_grants(ledger, purpose):
    issued = {i.instrument_id for i in ledger.instruments if i.role == "owner" and i.signed
              and i.state == "issued" and i.project_id == ledger.scope}
    return tuple(g for g in ledger.active_grants if g.instrument_id in issued and g.disposition == "grant"
                 and g.project_id == ledger.scope and g.purpose == purpose)


def check_launch_authority(inspection, purpose, candidates, budget):
    """Require an effective owner grant for the complete set, before conversion or dispatch."""
    names = set(candidates)
    allowed = any("launch" in grant.granted_uses and (not grant.candidates or set(grant.candidates) == names)
                  and (grant.start_limit is None or budget <= grant.start_limit)
                  for grant in owner_grants(inspection.ledger, purpose))
    domain.require("launch" in inspection.granted_uses and allowed,
                   "Obtain a signed owner grant for launch covering this project, purpose and candidate set.")


def check_approval(inspection, plan, *, dispatch=True):
    policy = plan.policy
    domain.require(policy.ledger == inspection.ledger and policy.scope == inspection.scope,
                   "stale plan source binding")
    domain.require(policy.budget > 0, "document-only review has no executable approval")
    check_documents(inspection)
    check_budget(inspection, policy.budget)
    names = validate_option_set(inspection, plan)
    if dispatch and policy.budget > parent_charges(plan.baseline):
        domain.require("launch" in policy.granted_uses, "Plan has no launch authorization.")
        check_launch_authority(inspection, policy.ledger.purpose, policy.allowed_candidates, policy.budget)
    required = evidence_holds(inspection.ledger, inspection.scope)
    if plan.baseline:
        required = required | plan.baseline.holds
    policy.holds.includes(required | inspection.holds)
    channels = set(policy.required_evidence).intersection(("IL_Imax", "IL_Pmax"))
    domain.require(len(channels) <= 1, "ambiguous loss requirement")
    loss = next(iter(channels), None)
    mandated, basis = loss_terms(inspection, plan.authority_id, plan.baseline, purpose=policy.ledger.purpose)
    domain.require(not mandated or (loss, policy.zero_loss_comparison_basis) == (mandated, basis),
                   "changed loss mandate or independent comparison basis")
    for candidate in plan.candidates:
        candidate.model.holds.includes(required)
        check_grid_authority(inspection, candidate.model, candidate.candidate_id if names else None)
    return names, loss


def check_budget(inspection, budget):
    domain.require(type(budget) is int and budget >= 0, "supply a nonnegative integer start budget")
    limits = [item for item in inspection.ledger.facts if item.field == "start_limit"]
    domain.require(all(item.applicability == inspection.scope for item in limits)
                   and len({item.normalized for item in limits}) <= 1, "resolve the conflicting signed start limits")
    domain.require(not limits or budget <= limits[0].normalized, "inclusive budget exceeds the signed start limit")


def _loss_channels(ledger, purpose):
    issued = {item.instrument_id for item in ledger.instruments
              if item.project_id == ledger.scope and item.signed and item.state == "issued"}
    return {grant.loss_channel for grant in ledger.active_grants
            if grant.instrument_id in issued and grant.project_id == ledger.scope
            and grant.purpose == purpose and grant.disposition == "grant" and grant.loss_channel is not None}


def loss_terms(packet, authority_id, parent, *, purpose=None):
    authority = next((item for item in packet.ledger.facts if item.fact_id == authority_id
                      and item.field == "authorization" and item.applicability == packet.scope), None)
    domain.require(authority is not None, "cite an owner authorization for this project")
    channels = _loss_channels(packet.ledger, purpose or packet.ledger.purpose)
    domain.require(len(channels) <= 1, "specify one loss channel per comparison mandate")
    if not channels:
        return None, None
    domain.require(parent is not None, "required_channel_missing: provide the verified baseline")
    channel, = channels
    observation = parent.observed_loss(channel)
    bases = [item for item in packet.ledger.facts if item.field == "zero_loss_comparison_basis"
             and item.applicability == packet.scope]
    domain.require(len({item.normalized for item in bases}) <= 1, "resolve conflicting zero-loss authority")
    domain.require(not observation.observed_zero or bases,
                   "baseline_loss_not_observed: cite independent zero-loss comparison authority")
    basis = min(bases, key=lambda item: item.fact_id) if bases else None
    return channel, domain.ZeroLossBasis(basis.fact_id, basis.normalized) if basis else None


def schedule_for(policy, inspection):
    ledger = policy.ledger
    objectives = {item.normalized for item in ledger.facts if item.field == "objective"}
    domain.require(len(objectives) <= 1, "resolve conflicting owner objectives")
    if objectives.intersection(("year1_revenue", "incremental_npv")):
        domain.require("settlement" in policy.required_evidence, "commercial objective requires settlement")
    if "incremental_npv" in objectives:
        domain.require("incremental_npv" in policy.required_evidence, "investment evidence required for NPV")
    if objectives or "settlement" in policy.required_evidence or any(
            item.field == "settlement_boundary" for item in ledger.facts):
        return decision.bound_schedule(ledger, utc_offset_minutes=inspection.site().offset)
    return None


def check_grid_authority(inspection, model, name):
    check_documents(inspection)
    limits = [item for item in inspection.ledger.facts if item.field == "export_limit"
              and (not item.model_column.startswith("candidate=")
                   or name is not None and item.model_column == f"candidate={name}")]
    intent = model.spec.intent
    domain.require(all(item.applicability == inspection.scope for item in limits), "wrong export limit scope")
    if limits:
        domain.require(intent.export_fact_id in {item.fact_id for item in limits}
                       and all(item.normalized == intent.export_limit_kw for item in limits),
                       "grid_authority: resolve and bind the approved injection limit before launch")
    else:
        domain.require(intent.export_limit_kw is None, "uncited injection limit")


def grid_energy(receipt):
    grid = next((item for item in receipt.readback.series if item.variable == "E_Grid"), None)
    domain.require(grid is not None and grid.unit == "kWh", "required_channel_missing: signed E_Grid kWh")
    limit = receipt.execution.model.spec.intent.export_limit_kw
    if limit is not None:
        maximum = limit * receipt.execution.output.cadence_seconds / 3600
        domain.require(max(grid.samples) <= maximum + 1e-3,
                       "inconsistent_results: interval exceeds the approved export limit")
    return math.fsum(grid.samples)


def model_geometry(inspection, model):
    domain.require(inspection.scope == model.spec.ledger.scope, "survey and model project scopes differ")
    return field_geometry(inspection.ledger, model=model)


class _ConductorBinding(NamedTuple):
    endpoint: tuple[str, str, int]
    conductor: Conductor | None


def _conductors(rows):
    return tuple(_ConductorBinding((row.assignment.string_id, row.assignment.inverter_id, row.assignment.mppt),
                                   row.conductor) for row in rows)


def _active_endpoints(ledger, topology):
    # The six-column register does not identify a terminal. Only a cited socket can do so.
    active = {run.string_id for run in topology.strings}
    return {fact.endpoint[0]: fact.endpoint[1:] for fact in ledger.facts
            if fact.fact_id in ledger.resolved_ids and fact.endpoint and fact.endpoint[0] in active
            and fact.condition not in ("disconnected", "locked_open")}


def _reference_register(inspection, name, owner, members):
    references = {delta.base_ref for delta in inspection.ledger.deltas
                  if delta.candidate_id == name and delta.base_type == "option"}
    if not references:
        references = {item.normalized for item in inspection.ledger.facts if item.field == "reference_candidate"}
    if not references or references == {name}:
        return None
    domain.require(len(references) == 1, "identify the signed reference register")
    topology, original = inspection.register(False, candidate_id=references.pop())
    validate_conductor_register(inspection.ledger, owner, name, _conductors(members), _conductors(original))
    return topology, _active_endpoints(inspection.ledger, topology)


def _installed_reference(inspection, owner, name, members):
    installed, original = inspection.register(True)
    references = {item.normalized for item in inspection.ledger.facts if item.field == "reference_candidate"}
    domain.require(len(references) == 1, "identify the signed retained reference register")
    reference, = references
    retained, proposed = inspection.register(False, candidate_id=reference)
    endpoints = _active_endpoints(inspection.ledger, installed)
    domain.require(retained.strings == installed.strings, "retained reference differs from the installed register")
    domain.require({item.assignment.string_id: item.conductor for item in original} ==
                   {item.assignment.string_id: item.conductor for item in proposed}, "retained conductors differ from installation")
    validate_conductor_register(inspection.ledger, owner, name, _conductors(members), _conductors(original))
    return installed, endpoints


def _proposal_context(inspection, name, authority, parent, proposed, topology, members):
    endpoints = _active_endpoints(parent.execution.model.spec.ledger if parent else inspection.ledger, topology)
    operations = [op for delta in inspection.ledger.deltas if delta.candidate_id == (name or "field")
                  for op in delta.operations]
    endpoints.update((op.target, op.destination_socket) for op in operations if op.op == "transfer")
    installed = any(item.document.kind == "installed" and item.register for item in inspection.decoded)
    specific = proposed and (parent is not None or installed or any(op.op == "register" for op in operations))
    reference = None
    options = {}
    if specific and not parent and installed:
        reference = _installed_reference(inspection, authority, name, members)
        options["installed_reference"] = reference[0]
    elif specific and not parent:
        reference = _reference_register(inspection, name, authority, members)
    if specific and reference is None:
        validate_conductor_register(inspection.ledger, authority, name, _conductors(members), ())
    topology = signed_topology(inspection.ledger, topology, endpoints, authority, name, parent,
                               specific=specific, reference=reference)
    if "installed_reference" in options and topology.strings == reference[0].strings:
        domain.require(endpoints == reference[1], "unsigned terminal transfer on retained strings")
    return dict(options, topology=topology)


def project_context(inspection, installed, name, owner, *, parent=None):
    options = {} if name is None else {"candidate_id": name}
    options["comparison"] = name is not None and len(approved_options(inspection)) > 1
    mandates = [item for item in inspection.ledger.facts if item.field == "authorization"]
    if owner:
        options["authority_id"] = owner
    proposed = any(item.register and item.document.kind != "installed" for item in inspection.decoded)
    if parent and not proposed:
        topology, members = parent.execution.model.spec.wiring.topology, ()
    else:
        topology, members = inspection.register(installed, candidate_id=name)
    if not installed and (parent or name):
        authority = owner or (mandates[0].fact_id if len(mandates) == 1 else None)
        options.update(_proposal_context(inspection, name, authority, parent, proposed, topology, members))
    else:
        options["topology"] = topology
    return options


def inspection_policy(policy, inspection):
    """Attach permissions only once the exact authorized candidate set is assembled."""
    domain.require(policy.ledger == inspection.ledger, "planning changed the source ledger")
    return replace(policy, granted_uses=inspection.granted_uses, reviewed_uses=inspection.reviewed_uses,
                   accountable_uses=inspection.accountable_uses, holds=policy.holds | inspection.holds,
                   disclosure_sha256=inspection.disclosure_sha256)


def combined_policy(policies, names, budget):
    first = policies[0]
    locked = tuple(key for key in first.locked_fields if all(key in policy.locked_fields for policy in policies))
    changes = {}
    holds = first.holds
    for name, policy in zip(names, policies, strict=True):
        comparable = replace(policy, allowed_candidates=first.allowed_candidates, budget=first.budget,
                             locked_fields=first.locked_fields, changes=first.changes, holds=first.holds)
        domain.require(comparable == first, "candidate constraints, authorities or source ledgers differ")
        holds = holds | policy.holds
        for change in policy.changes:
            key = (change.key, change.change_sha256 if change.key == "wiring" else None)
            changes.setdefault(key, []).append((name, change))
    merged = []
    for group in changes.values():
        change = group[0][1]
        domain.require(all(item.authorization_id == change.authorization_id for _, item in group),
                       "candidate change authorities differ")
        if any(item != change for _, item in group):
            change = replace(change, change_sha256=domain.fingerprint("option-changes", tuple(group)))
        merged.append(change)
    return replace(first, allowed_candidates=names, budget=budget, locked_fields=locked,
                   changes=tuple(merged), holds=holds)


def _dimensions(inspection, replayed):
    review = "unreviewed"
    if any(item.trusted and item.verdict != "agree" for item in inspection.reviews):
        review = "failed"
    elif inspection.assurance_level == "machine_structured":
        review = "not_requested"
    elif inspection.assurance_level == "independently_reviewed" and inspection.reviewed_uses:
        review = "passed"
    return dict(archive_integrity="passed", source_anchors="passed", machine_reconstruction="passed",
                documentary_review=review, engineering_recomputation="passed",
                native_replay="passed" if replayed else "not_requested")


def verify_study(artifact, *, assets=None, provider=None, sessions=None, replay=True,
                 trusted_reviews: tuple[domain.ReviewAttestation, ...] = ()):
    """Verify a sealed study using source and native bytes, not stored verdict text."""
    if type(artifact) is bytes:
        domain.require(assets is None, "ZIP verification uses only packaged assets")
        package = artifact
        artifact = verify_archive(package, trusted_reviews=trusted_reviews)
        with ZipFile(BytesIO(package)) as archive:
            assets = {item.name: archive.read(item.name) for item in artifact.assets}
    domain.require(type(artifact) is domain.StudyArtifact, "expected sealed StudyArtifact")
    files = _files(artifact, assets)
    inspection = _inspection(artifact.adjudication.plan.policy.ledger, files, "evidence/",
                             trusted_reviews=trusted_reviews)
    domain.require(callable(getattr(provider, "validate", None)), "native evidence validator required")
    native = _reconstruct(artifact.adjudication, files, inspection, provider, trusted_reviews, replay=replay)
    recomputed = _recompute(artifact, inspection, files)
    domain.require(recomputed == artifact.adjudication, "independent adjudication mismatch")
    replayed = _replay(artifact, native, provider, sessions) if replay else False
    return {"verified": True, "study_id": artifact.study_id,
            "evidence_id": artifact.request.evidence_id, "replayed": replayed,
            "verification": _dimensions(inspection, replayed), "disclosure": inspection.disclosure_summary(),
            "replay_parity": "0.0000%" if replayed else None,
            "selected_id": getattr(recomputed.outcome, "selected_id", None),
            "holds": tuple(hold.code for hold in recomputed.holds.holds)}


def _files(artifact, assets):
    domain.require(assets is not None, "packaged evidence assets required")
    files = dict(assets)
    expected = {item.name: item.sha256 for item in artifact.assets}
    domain.require(set(files) == set(expected), "missing or unbound verification asset")
    for name, content in files.items():
        domain.require(type(content) is bytes and sha256(content).hexdigest() == expected[name],
                       "changed verification asset")
    return files


def _inspection(ledger, files, prefix, *, trusted_reviews=()):
    inspection = reconstruct_inspection(ledger.scope, files, prefix, trusted_reviews=trusted_reviews)
    domain.require(inspection.evidence_id == ledger.evidence_id, "stale packaged evidence")
    check_documents(inspection)
    return inspection


def component_kind(document):
    if document.kind in ("PAN", "OND"):
        return document.kind
    return document.extension.upper() if document.extension in ("pan", "ond") else None


def _component_changes(inspection, option, role, models):
    return tuple(op for delta in inspection.ledger.deltas if delta.candidate_id == (option or "field")
                 for op in delta.operations if op.op in ("replace", "add")
                 and (op.target == role or op.component_model in models and op.target not in ("module", "inverter")))


def _component_choice(inspection, option, role, purpose):
    citations = [item for item in inspection.ledger.facts if item.field == "equipment" and item.scope == role]
    common = [item for item in citations if not item.model_column.startswith("candidate=")]
    if purpose == "as_built":
        domain.require(option is None, "installed equipment cannot be selected from a proposed option")
        specific = [item for item in common if item.condition == "installed"]
    else:
        specific = [item for item in citations if option and item.model_column == f"candidate={option}"]
    models = {item.normalized for item in specific or common}
    changes = _component_changes(inspection, option, role, models) if purpose != "as_built" else ()
    if changes:
        models = {op.component_model for op in changes}
    digests = {op.component_sha256 for op in changes if op.component_sha256 is not None}
    domain.require(len(models) == 1 and len(digests) <= 1, f"ambiguous {role} selection")
    return models.pop(), digests


def component_matches(packet, inventory, option, kind, role, purpose):
    model, digests = _component_choice(packet, option, role, purpose)
    return {item.sha256: item for item in inventory if item.kind == kind and item.model == model
            and (not digests or item.sha256 in digests)}


def component_pair(packet, inventory, option, *, purpose):
    selected = []
    for kind, role in (("PAN", "module"), ("OND", "inverter")):
        matches = component_matches(packet, inventory, option, kind, role, purpose)
        domain.require(len(matches) == 1,
                       f"{option or 'field'}: supply one unambiguous {kind} matching the cited {role} model")
        selected.append(next(iter(matches.values())))
    return tuple(selected)


def _components(inspection, model, name):
    inventory = tuple(decode_component(doc.data, kind=kind) for doc in inspection.documents
                      if (kind := component_kind(doc)))
    return component_pair(inspection, inventory, name, purpose=model.spec.purpose)


def _solve(inspection, model, owner, name, budget, parent=None, loss=None, basis=None):
    options = project_context(inspection, model.spec.purpose == "as_built", name, owner, parent=parent)
    policy, rebuilt, field, authority = solve(
        inspection.ledger, scope=inspection.scope, purpose=model.spec.purpose, components=_components(inspection, model, name),
        granted_uses=inspection.granted_uses, disclosure_sha256=inspection.disclosure_sha256,
        weather_digest=model.spec.intent.weather_sha256, mapped_wind=model.spec.intent.mapped_wind,
        budget=budget, parent=parent, loss_channel=loss, basis=basis, **options,
    )
    domain.require(rebuilt == model and authority == owner, "independent model or authority reconstruction mismatch")
    check_grid_authority(inspection, rebuilt, name)
    domain.require(field == model_geometry(inspection, rebuilt), "independent geometry mismatch")
    if not options["comparison"]:
        policy = inspection_policy(policy, inspection)
    return policy, field, options.get("installed_reference")


def _native(execution, receipt, inspection, field, files, provider, parent_variant=None):
    prefix = f"runs/{receipt.run_id}/native/" if receipt else f"evidence/planned/{execution.execution_id}/"
    inputs = {}
    roles = {}
    for dependency in execution.dependencies:
        data = files.get(prefix + dependency.name)
        domain.require(data is not None and sha256(data).hexdigest() == dependency.sha256,
                       "missing or stale native replay input: " + dependency.name)
        inputs[dependency.name] = data
        roles[dependency.role] = data
    origins = placement(execution.model, field)
    weather = inspection.weather()
    compiled = provider.compile(execution.model, field, origins, inspection.site(), weather, roles["MET"],
                                roles["SIT"], roles["PAN"], roles["OND"], parent_variant=parent_variant)
    fresh = compile_native_plan(execution.model, dependencies=compiled.dependencies,
                                materialization_sha256=compiled.materialization_sha256,
                                runtime=execution.runtime, output=compiled.output)
    domain.require(fresh == execution and dict(compiled.inputs) == inputs, "independent native compilation mismatch")
    if receipt is None:
        return None
    domain.require(_same_execution_inputs(receipt.execution, execution) and receipt.holds == execution.model.holds,
                   "receipt differs from reconstructed model or restrictions")
    result = files.get(prefix + "UserHourly/Intervals.csv")
    domain.require(result is not None and sha256(result).hexdigest() == receipt.result_sha256,
                   "independent interval result mismatch")
    provider.validate(receipt, inputs, result, weather, origins)
    grid_energy(receipt)
    return receipt, inputs, weather, origins


def _parent(receipt, files, provider, inspection, trusted_reviews):
    model = receipt.execution.model
    domain.require(model.spec.parent is None, "incomplete parent lineage; require an original verified baseline")
    ledger = model.spec.ledger
    parent = _inspection(ledger, files, "evidence/parent/", trusted_reviews=trusted_reviews)
    check_budget(parent, sum(item.charged for item in receipt.attempts))
    domain.require(parent.site() == inspection.site() and parent.weather() == inspection.weather(),
                   "verified parent site or weather mismatch")
    owners = [fact.fact_id for fact in ledger.facts if fact.field == "authorization"
              and fact.fact_id in ledger.authority_ids]
    names = approved_options(parent, purpose=model.spec.purpose) or (None,)
    for name in names:
        for owner in owners:
            try:
                policy, field, _ = _solve(parent, model, owner, name, sum(item.charged for item in receipt.attempts))
            except ValueError:
                continue
            domain.require(policy.ledger == ledger, "independent parent restriction mismatch")
            return _native(receipt.execution, receipt, parent, field, files, provider)
    raise ValueError("cannot reconstruct verified parent from its signed evidence")


def _reconstruct(adjudication, files, inspection, provider, trusted_reviews, *, replay):
    plan = adjudication.plan
    policy = plan.policy
    names, loss = check_approval(inspection, plan, dispatch=replay)
    identifiers = tuple(item.candidate_id for item in plan.candidates)
    if not names:
        expected = ("field",) if len(identifiers) == 1 else tuple(
            f"candidate-{index}" for index in range(1, len(identifiers) + 1))
        domain.require(identifiers == expected, "invalid plan-reference candidate identity")
    native = []
    parent_variant = None
    if plan.baseline:
        parent = _parent(plan.baseline, files, provider, inspection, trusted_reviews)
        native.append(parent)
        variant, = [item.name for item in plan.baseline.execution.dependencies if item.role == "variant"]
        parent_variant = parent[1][variant]
    receipts = {item.candidate_id: item.receipt for item in adjudication.receipts}
    rebuilt = []
    for item in plan.candidates:
        name = item.candidate_id if names else None
        fresh, field, reference = _solve(inspection, item.model, plan.authority_id, name, policy.budget,
                                         plan.baseline, loss, policy.zero_loss_comparison_basis)
        rebuilt.append(fresh)
        if not item.model.feasible:
            domain.require(type(item.plan) is domain.ModelPlan, "infeasible option cannot be dispatched")
            continue
        domain.require(type(item.plan) is domain.NativeExecutionPlan, "missing feasible candidate execution")
        approved = approval(item.model, fresh, plan.authority_id, item.plan, plan.baseline,
                            installed_reference=reference)
        if len(identifiers) == 1 and (approved_options(inspection) or plan.baseline):
            domain.require(approved == plan, "changed signed or child approval")
        proof = _native(item.plan, receipts.get(item.candidate_id), inspection, field, files, provider, parent_variant)
        if proof:
            native.append(proof)
    expected = inspection_policy(combined_policy(tuple(rebuilt), identifiers, policy.budget), inspection)
    domain.require(policy == expected, "independent restriction reconstruction mismatch")
    if len(identifiers) > 1:
        physical = domain.fingerprint("comparison-request", tuple((item.candidate_id, item.model.model_id)
                                      for item in plan.candidates), plan.authority_id,
                                      plan.baseline.run_id if plan.baseline else None)
        domain.require(plan.physical_request_sha256 == physical, "changed comparison request")
    return tuple(native)


def _replay(artifact, native, provider, sessions):
    domain.require(provider is not None and sessions is not None, "native replay provider required")
    case_id = domain.fingerprint("isolated-replay", artifact.study_id, uuid4().hex)
    for index, (receipt, inputs, weather, origins) in enumerate(native):
        session = sessions(inputs, case_id=case_id, budget=len(native), replay=True)
        fresh = session.run(receipt.execution, request_id=f"replay-{case_id}-{index}",
                            original_request_sha256=receipt.original_request_sha256,
                            effective_request_sha256=receipt.effective_request_sha256)
        domain.require(fresh.attempts[-1].launch_id != receipt.attempts[-1].launch_id, "reused native launch")
        provider.validate(fresh, inputs, provider.results(fresh, replay=True), weather, origins)
        grid_energy(fresh)
        domain.require(fresh.saved_model == receipt.saved_model, "replay saved model mismatch")
        domain.require(fresh.readback == receipt.readback, "hourly replay mismatch")
    return bool(native)


def _recompute(artifact, inspection, files):
    adjudication = artifact.adjudication
    plan = adjudication.plan
    schedule = schedule_for(plan.policy, inspection)
    load = None
    approved = files.get("evidence/approved-tariff.json")
    if "evidence/reprice.json" in files:
        domain.require(approved is None and "settlement" not in plan.policy.required_evidence
                       and len(plan.candidates) == len(adjudication.receipts) == 1,
                       "cannot replace signed commercial terms or reprice a comparison")
        schedule = domain.decode_value(decision.TariffSchedule, json.loads(files["evidence/reprice.json"]))
        domain.require(domain.canonical_bytes(schedule) == files["evidence/reprice.json"], "ambiguous reprice terms")
        if "evidence/load.json" in files:
            load = domain.decode_value(domain.LoadSeries, json.loads(files["evidence/load.json"]))
            domain.require(domain.canonical_bytes(load) == files["evidence/load.json"], "ambiguous repriced load")
    else:
        expected = domain.canonical_bytes(schedule) if schedule and adjudication.receipts else None
        domain.require(approved == expected, "missing or altered approved tariff evidence")
        load = inspection.optional_load() if schedule and adjudication.receipts else None
        expected_load = domain.canonical_bytes(load) if load is not None else None
        domain.require(files.get("evidence/load.json") == expected_load, "unbound or altered load evidence")
    domain.require(artifact.request.load_sha256 == (load.source_sha256 if load else None), "stale load evidence")
    settlements = tuple(decision.settle_columnar_year1(item.receipt, schedule=schedule, load=load)
                        for item in adjudication.receipts) if schedule else ()
    terms = schedule.terms_sha256(load) if settlements else None
    domain.require(artifact.request.tariff_sha256 == terms, "stale or missing settlement terms")
    signed = any(fact.field in ("objective", "absolute_tolerance", "relative_tolerance")
                 for fact in inspection.ledger.facts)
    return decision.adjudicate(plan, adjudication.receipts, settlement=settlements,
                               uncertainty=0.0 if signed else adjudication.uncertainty, load=load)
