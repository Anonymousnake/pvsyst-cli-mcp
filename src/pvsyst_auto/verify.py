"""Independent evidence reconstruction and native replay boundary."""

import json
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

from . import decision, domain
from .delivery.integrity import verify_archive
from .intake.packet import Document, inspect_documents
from .modeling.project import field_geometry, placement
from .modeling.reconcile import ReconciliationIntent, reconcile
from .modeling.roof import roof_holds


def verify_study(artifact, *, assets=None, provider=None, sessions=None, replay=True):
    """Verify a sealed study using source and native bytes, not stored verdict text."""
    if type(artifact) is bytes:
        domain.require(assets is None, "ZIP verification uses only packaged assets")
        package = artifact
        artifact = verify_archive(package)
        with ZipFile(BytesIO(package)) as archive:
            assets = {item.name: archive.read(item.name) for item in artifact.assets}
    domain.require(type(artifact) is domain.StudyArtifact, "expected sealed StudyArtifact")
    files = _files(artifact, assets)
    inspection = _inspection(artifact.adjudication.plan.policy.ledger, files, "evidence/")
    fresh_policy = _rebuild_policy(artifact, inspection)
    _check_restrictions(artifact, fresh_policy)
    domain.require(callable(getattr(provider, "validate", None)), "native evidence validator required")
    native = _native_evidence(artifact, files, inspection, provider)
    recomputed = _recompute(artifact, fresh_policy)
    domain.require(recomputed == artifact.adjudication, "independent adjudication mismatch")
    replayed = _replay(artifact, native, provider, sessions) if replay else False
    return {"verified": True, "study_id": artifact.study_id,
            "evidence_id": artifact.request.evidence_id, "replayed": replayed,
            "replay_parity": "0.0000%" if replayed else None,
            "selected_id": getattr(recomputed.outcome, "selected_id", None),
            "holds": tuple(hold.code for hold in fresh_policy.holds.holds)}


def _files(artifact, assets):
    domain.require(assets is not None, "packaged evidence assets required")
    files = dict(assets)
    expected = {item.name: item.sha256 for item in artifact.assets}
    domain.require(set(files) == set(expected), "missing or unbound verification asset")
    for name, content in files.items():
        domain.require(type(content) is bytes and sha256(content).hexdigest() == expected[name],
                       "changed verification asset")
    return files


def _inspection(ledger, files, prefix):
    manifest = json.loads(files[prefix + "inputs.json"].decode("utf-8"))
    documents = tuple(Document(name, kind, revision, files[f"{prefix}source/{name}"])
                      for name, kind, revision in manifest)
    inspection = inspect_documents(ledger.scope, documents)
    domain.require(inspection.evidence_id == ledger.evidence_id, "stale packaged evidence")
    return inspection


def _rebuild_policy(artifact, inspection):
    plan = artifact.adjudication.plan
    model = plan.candidates[0].model
    policy = plan.policy
    spec = model.spec
    intent = ReconciliationIntent(
        spec.purpose, policy.scope,
        spec.family, tuple((source.source_id, source.revision) for source in inspection.batch.sources),
        policy.budget, policy.allowed_candidates, spec.intent, spec.planes, spec.equipment,
        spec.wiring, spec.parent, policy.ledger.authority_ids, policy.locked_fields, policy.changes,
        policy.required_evidence, policy.zero_loss_comparison_basis,
    )
    ledger, resolved, rebuilt = reconcile(inspection.batch, intent, plan.policy.ledger.choices)
    domain.require(resolved is not None, "independent reconciliation failed")
    if spec.family == "ci_roof":
        rebuilt = replace(rebuilt, holds=roof_holds(ledger, resolved.planes))
        resolved = replace(resolved, holds=rebuilt.holds)
    domain.require(ledger == policy.ledger and rebuilt == policy and resolved == spec,
                   "independent restriction reconstruction mismatch")
    return rebuilt


def _check_restrictions(artifact, policy):
    adjudication = artifact.adjudication
    domain.require(adjudication.holds == policy.holds, "stripped or altered adjudication hold")
    domain.require(adjudication.plan.policy.holds == policy.holds, "stripped or altered policy hold")
    for candidate in adjudication.plan.candidates:
        domain.require(candidate.model.holds == policy.holds, "stripped or altered model hold")
    if adjudication.plan.baseline:
        adjudication.plan.baseline.holds.includes(policy.holds)
    for binding in adjudication.receipts:
        binding.receipt.holds.includes(policy.holds)


def _native_evidence(artifact, files, inspection, provider):
    results = []
    for binding in artifact.adjudication.receipts:
        results.append(_receipt_evidence(binding.receipt, files, inspection, provider))
    if artifact.adjudication.plan.baseline:
        receipt = artifact.adjudication.plan.baseline
        parent = _inspection(receipt.execution.model.spec.ledger, files, "evidence/parent/")
        results.append(_receipt_evidence(receipt, files, parent, provider))
    return tuple(results)


def _receipt_evidence(receipt, files, inspection, provider):
    plan = receipt.execution
    prefix = f"runs/{receipt.run_id}/native/"
    inputs = {}
    for dependency in plan.dependencies:
        name = prefix + dependency.name
        if name in files:
            inputs[dependency.name] = files[name]
    domain.require(len(inputs) == len(plan.dependencies), "missing native replay input")
    result = files.get(prefix + "UserHourly/Intervals.csv")
    domain.require(result is not None and sha256(result).hexdigest() == receipt.result_sha256,
                   "independent interval result mismatch")
    origins = placement(plan.model, field_geometry(inspection.batch))
    weather = inspection.weather()
    provider.validate(receipt, inputs, result, weather, origins)
    return receipt, inputs, weather, origins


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
        domain.require(fresh.saved_model == receipt.saved_model, "replay saved model mismatch")
        domain.require(fresh.readback == receipt.readback, "hourly replay mismatch")
    return bool(native)


def _recompute(artifact, policy):
    adjudication = artifact.adjudication
    plan = adjudication.plan
    rebuilt = domain.StudyPlan(plan.physical_request_sha256, policy, plan.candidates,
                               plan.authority_id, plan.baseline)
    return decision.adjudicate(rebuilt, adjudication.receipts,
                               settlement=adjudication.settlement, uncertainty=adjudication.uncertainty)
