"""Translate the shared operation requests into source-bound StudyService calls."""

from dataclasses import asdict
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import re
from threading import RLock

from .. import domain
from ..service import (
    StudyService, approved_options, approved_owner, cited_restrictions, collect_missing_inputs,
    document_only, document_review, evidence_policy, grid_energy, parent_charges,
)
from . import schemas
from .registry import REGISTRY
from .schemas import decode_object
from .workspace import Workspace, digest


def _reply(status="ok", *, holds=domain.HoldSet(()), conflicts=(), **fields):
    return dict(status=status, holds=holds, conflicts=conflicts, **fields)


def _objective(policy):
    if "incremental_npv" in policy.required_evidence:
        return "incremental_npv"
    return "year1_revenue" if "settlement" in policy.required_evidence else "E_Grid"


def _accounting(plan, used):
    return dict(parent_charges=parent_charges(plan.baseline), budget_used=used,
                remaining_budget=plan.policy.budget - used)


def _page_start(cursor, prefix, total):
    if cursor is None:
        return 0
    offset = cursor.removeprefix(prefix)
    domain.require(offset != cursor and offset.isascii() and offset.isdecimal(), "stale cursor")
    start = int(offset)
    domain.require(0 < start < total, "invalid cursor")
    return start


def _block_page(packet, cursor):
    start = _page_start(cursor, packet.evidence_id + ".", len(packet.blocks))
    try:
        return packet.paged_blocks(cursor=cursor)
    except ValueError:
        # Only the first block can overflow an empty page. Keep it indivisible
        # and bound the retry to that block, allowing for JSON escaping.
        block = packet.blocks[start]
        byte_limit = 6 * (block.end_utf8 - block.start_utf8) + 4096
        if byte_limit <= 12288:
            raise
        return packet.paged_blocks(cursor=cursor, limit=1, max_bytes=byte_limit)


def _inspection_page(packet, view, cursor, detail):
    selected = view or "blocks"
    facts = packet.ledger.facts
    fields = dict(intake_state=packet.intake_state, assurance_level=packet.assurance_level,
                  coverage=packet.coverage_summary(), disclosure=packet.disclosure_summary())
    if selected == "facts":
        prefix = packet.evidence_id + ".facts."
        total = len(facts)
        start = _page_start(cursor, prefix, total)
        end = start + 32
        fields["facts"] = facts[start:end]
        following = prefix + str(end) if end < total else None
    elif selected == "disclosure":
        domain.require(cursor is None, "disclosure view is not paginated")
        total, following = len(packet.dispositions), None
    else:
        fields["blocks"], following = _block_page(packet, cursor)
        total = len(packet.blocks)
    if detail == "full" and selected != "facts":
        fields["facts"] = facts
    fields["page"] = dict(view=selected, total=total, next_cursor=following)
    return fields


def _document_disposition(packet, holds, problem, review):
    reasons = [hold.code + ": " + hold.remedy for hold in holds.holds]
    if problem:
        reasons.append(problem)
    status = "blocked" if problem or packet.intake_state == "blocked" or holds.prohibits("launch") else "ok"
    if packet.intake_state == "needs_binding" and not problem:
        status = "ok"
        reasons.append("Bind documentary evidence before planning.")
    elif review and status == "ok":
        status = "withheld"
    elif not review and not problem and document_only(packet):
        review = document_review(packet, approved_owner(packet), 0)
        if status == "ok":
            status = "withheld"
    if review:
        reasons.extend(review.required_evidence[1:])
    return status, review, "; ".join(dict.fromkeys(reasons)) or None


def _documents(packet, *, review=None, problem=None, view=None, cursor=None, detail="compact", **context):
    names, policy = evidence_policy(packet)
    holds = cited_restrictions(packet)
    details = _inspection_page(packet, view, cursor, detail)
    status, review, remedy = _document_disposition(packet, holds, problem, review)
    if review:
        details.update(outcome=review, required_evidence=review.required_evidence, permitted_uses=(),
                       message="Document-only review; no launch approval issued.",
                       required_starts=0, budget_used=0, remaining_budget=0, parent_charges=0)
    objectives = {item.normalized for item in packet.ledger.facts if item.field == "objective"}
    return _reply(status, scope=packet.scope, evidence_id=packet.evidence_id, authority_id=approved_owner(packet),
                  candidate_ids=names, policy_id=policy, holds=holds, conflicts=packet.conflicts,
                  objective=next(iter(objectives)) if len(objectives) == 1 else None,
                  remedy=remedy, missing_inputs=collect_missing_inputs(packet, **context), **details)


def _validation_error(error, packet=None, **request):
    problem = str(error) or "Check the supplied evidence."
    if packet is None:
        return _reply("blocked", remedy=problem)
    # Keep the original validation remedy separate from the packet's holds.
    return dict(_documents(packet, problem=problem, **request), remedy=problem)


def _preview_candidates(plan):
    restrictions = plan.policy.holds | (plan.baseline.holds if plan.baseline else domain.HoldSet(()))
    feasible, exclusions = [], []
    for item in plan.candidates:
        if item.model.feasible:
            feasible.append(item.candidate_id)
            restrictions = restrictions | item.model.holds
        else:
            exclusions.extend(f"{item.candidate_id}: hard_infeasible: {reason.detail}" for reason in item.model.findings
                              if reason.status == "hard_infeasible")
    return restrictions, feasible, "; ".join(exclusions) or None


def _sealed_disclosure(policy):
    """Project the sealed ledger for integrity-only checks without running the readers."""
    ledger = policy.ledger
    status = "unreviewed"
    if any(item.trusted and item.verdict != "agree" for item in ledger.reviews):
        status = "disputed"
    elif policy.reviewed_uses:
        status = "independently_reviewed"
    elif ledger.reviews:
        status = "untrusted"
    return dict(bundle_id=ledger.bundle_id, claim_set_sha256=ledger.claim_set_sha256,
                disposition_sha256=ledger.disposition_sha256, disclosure_sha256=policy.disclosure_sha256,
                claim_count=len({ref for span in ledger.dispositions for ref in span.ref_ids}),
                background_count=sum(span.kind == "background" for span in ledger.dispositions),
                unresolved_count=sum(span.kind == "unresolved" for span in ledger.dispositions),
                review_status=status, granted_uses=policy.granted_uses, reviewed_uses=policy.reviewed_uses,
                accountable_uses=policy.accountable_uses)


def _summary(study):
    result = study.adjudication
    plan = result.plan
    baseline = (plan.baseline.run_id,) if plan.baseline else ()
    replay = dict(scope=result.scope, authority_id=plan.authority_id,
                  run_ids=baseline + tuple(item.receipt.run_id for item in result.receipts))
    quantities = tuple(dict(candidate_id=item.candidate_id, run_id=item.receipt.run_id,
                            grid_kwh=grid_energy(item.receipt)) for item in result.receipts)
    return dict(study_id=study.study_id, plan_sha256=study.plan_sha256, **replay,
                evidence_id=study.request.evidence_id, holds=result.holds, candidate_ids=plan.policy.allowed_candidates,
                conflicts=plan.policy.ledger.conflicts, permitted_uses=result.permitted_uses,
                required_evidence=result.required_evidence, **_accounting(plan, result.budget_used),
                settlement=result.settlement, objective=_objective(plan.policy), uncertainty=result.uncertainty,
                quantities=quantities)


def _decision(study, *, run_id=None, job_id=None):
    result = study.adjudication
    if run_id is None and len(result.receipts) == 1:
        run_id = result.receipts[0].receipt.run_id
    status = "withheld" if isinstance(result.outcome, domain.Withheld) else "ok"
    verified = {item.candidate_id for item in result.receipts}
    missing = [item.candidate_id for item in result.plan.candidates
               if item.model.feasible and item.candidate_id not in verified]
    remedy = "Authorize verification of: " + ", ".join(missing) if missing else None
    return _reply(status, outcome=result.outcome, run_id=run_id, job_id=job_id, remedy=remedy, **_summary(study))


def _variant(receipt, offset):
    execution = receipt.execution
    names = {item.role: item.name for item in execution.dependencies}
    stamp = datetime.fromtimestamp(execution.output.start_utc + offset * 60, timezone.utc)
    return names["PRJ"], names["variant"], stamp.year


class StudyOperations:
    def __init__(self, service: StudyService, root, *, reviewer_auth=None):
        domain.require(reviewer_auth is None or callable(reviewer_auth), "invalid reviewer authentication")
        self.reviewer_auth = reviewer_auth
        self.service = service
        self.workspace = Workspace(root, service)
        self.lock = RLock()

    def invoke(self, operation, /, **arguments):
        domain.require(operation in REGISTRY, "unknown study operation")
        with self.lock:
            try:
                return getattr(self, operation)(**arguments)
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                return _reply("blocked", remedy="Check the workspace references and installed native runtime.")
            except TimeoutError:
                return _reply("blocked", remedy="Timed out. Reconcile the native attempt journal before retrying.")
            except (KeyError, TypeError, UnicodeError):
                return _reply("blocked", remedy="Check the input format and required document fields.")
            except ValueError as error:
                return _validation_error(error)

    def pv_status(self, action="capabilities"):
        domain.require(action in ("capabilities", "license"), "Manage the license in the installed PVsyst application.")
        return _reply(runtime="PVsystCLI 8.1.7.49382 required for native runs", license_status="not checked",
                      capabilities=("workspace inspection", "fixed_ground", "ci_roof", "study audit",
                                    *self.service.extensions))

    def pv_catalog(self, kind, project=None, query=None):
        category, suffixes = {"projects": ("project", (".prj",)), "variants": ("variant", (".vc?",)),
                              "components": ("component", (".pan", ".ond")), "sites": ("site", (".sit",))}[kind]
        entries = []
        for path in sorted(self.workspace.root.iterdir()):
            if not any(fnmatchcase(path.name.casefold(), "*" + suffix) for suffix in suffixes):
                continue
            if project and path.stem.casefold() != project.removesuffix(".PRJ").casefold():
                continue
            if query and query.casefold() not in path.name.casefold():
                continue
            if self.workspace.path(path.name).is_file():
                entries.append(dict(kind=category, identifier=path.name, name=path.name))
        return _reply(entries=tuple(entries))

    def pv_inspect(self, **arguments):
        request = schemas.Inspect.model_validate(arguments)
        domain.require(request.variant is None, "Use an exported study to inspect a saved variant.")
        if request.action == "checklist":
            return _reply(required_starts=0, missing_inputs=collect_missing_inputs(None))
        if request.action == "read":
            packet = self.workspace.inspect(sources=request.sources, evidence_id=request.evidence_id,
                                            scope=request.project)
        else:
            identity = request.evidence_id
            submission = request.submission
            if request.submission_file is not None:
                raw = self.workspace.submission(request.submission_file, identity)
                expected = schemas.BindSubmission if request.action == "bind" else schemas.ReviewSubmission
                submission = expected.model_validate(raw)
            payload = submission.model_dump(exclude_none=True)
            if request.action == "bind":
                packet = self.workspace.bind_evidence(identity, payload)
            else:
                trusted, reviewer_id = False, "untrusted-caller"
                if self.reviewer_auth is not None:
                    prior = self.workspace.inspect(evidence_id=identity)
                    trusted, reviewer_id = self.reviewer_auth(payload, prior)
                    domain.require(type(trusted) is bool, "invalid host review decision")
                packet = self.workspace.review_evidence(identity, payload, trusted=trusted, reviewer_id=reviewer_id)
        return _documents(packet, view=request.view, cursor=request.cursor, detail=request.detail)

    def pv_component(self, action, kind, model, **binding):
        domain.require(action == "qualify", "Supply an existing PAN or OND for qualification.")
        packet = self.workspace.inspect(**binding)
        component = self.service.prepare_component(packet.document(kind))
        domain.require(component.model == model, "component model does not match the document")
        return _reply(component_id=component.sha256, evidence_id=packet.evidence_id)

    def pv_weather(self, action, site, source, year=None):
        domain.require(action in ("bind", "validate"), "Supply a local station and weather series.")
        weather, offset = self.service.prepare_weather(self.workspace.read(site), self.workspace.read(source))
        local = datetime.fromtimestamp(weather.timestamps_utc[0] + offset * 60, timezone.utc)
        domain.require(year is None or year == local.year, "weather year mismatch")
        identity = domain.fingerprint("weather-series", weather, offset)
        self.workspace.bind("weather", identity, site=site, source=source)
        return _reply(weather_id=identity)

    def pv_load(self, source, weather_id):
        files = decode_object(self.workspace.get("weather", weather_id))
        weather, offset = self.service.prepare_weather(self.workspace.read(files["site"]),
                                                       self.workspace.read(files["source"]))
        domain.require(domain.fingerprint("weather-series", weather, offset) == weather_id, "stale weather")
        load = self.service.prepare_load(self.workspace.read(source), weather, utc_offset_minutes=offset)
        identity = domain.fingerprint("load-series", load)
        self.workspace.put("loads", identity, domain.canonical_bytes(load))
        return _reply(load_id=identity, weather_id=weather_id)

    def _inputs(self, case_id, authority_id, sources=None, evidence_id=None, choice_ids=None):
        domain.require(not choice_ids, "Resolve evidence choices in a new source revision before planning.")
        return self.workspace.inspect(sources=sources, evidence_id=evidence_id, scope=case_id)

    @staticmethod
    def _stop(packet, **context):
        authority_id = context["authority_id"]
        if packet.intake_state == "needs_binding":
            return _documents(packet, problem="bind documentary evidence before planning", **context)
        if review := document_review(packet, authority_id, context["budget"]):
            return _documents(packet, review=review, **context)
        owners = {item.fact_id for item in packet.ledger.facts if item.field == "authorization"
                  and item.applicability == packet.scope and item.condition == "approved"}
        if authority_id not in owners:
            return _documents(packet, problem="cite the exact approved owner authorization fact ID for this case",
                              **context)
        if cited_restrictions(packet).prohibits("launch"):
            return _documents(packet, **context)
        return None

    def _preview(self, plan, packet, *, prior_study=None, **context):
        policy = plan.policy
        prior = parent_charges(plan.baseline)
        remaining = policy.budget - prior
        domain.require(remaining >= 0, "baseline exceeds the authorized budget")
        domain.require(policy.ledger.evidence_id == packet.evidence_id, "incomplete evidence binding")
        self.workspace.save_plan(plan)
        if not prior_study and (source := self.workspace.promotion_source(plan)):
            prior_study, _ = self.workspace.study(study_id=source)
        used = prior_study.adjudication.budget_used if prior_study else prior
        if prior_study:
            self.workspace.put("promotions", plan.plan_sha256, prior_study.study_id.encode())
        model = plan.candidates[0].model if len(plan.candidates) == 1 else None
        restrictions, feasible, message = _preview_candidates(plan)
        missing = feasible[remaining:]
        remedy = "Increase signed start allowance to verify: " + ", ".join(missing) if missing else None
        _, named_policy = evidence_policy(packet)
        return _reply("planned", plan_sha256=plan.plan_sha256, scope=policy.scope, holds=restrictions,
                      required_starts=0 if prior_study else min(remaining, len(feasible)),
                      **_accounting(plan, used),
                      objective=_objective(policy), facts=policy.ledger.facts,
                      message=message, remedy=remedy,
                      changes=tuple(asdict(change) for change in policy.changes),
                      model_id=model.model_id if model else None, candidate_ids=policy.allowed_candidates,
                      policy_id=named_policy or domain.fingerprint("constraint-policy", policy),
                      conflicts=policy.ledger.conflicts,
                      evidence_id=policy.ledger.evidence_id, ledger_id=policy.ledger.ledger_id,
                      required_evidence=policy.required_evidence,
                      missing_inputs=collect_missing_inputs(packet, feasible_count=len(feasible), **context))

    def _prior_study(self, packet, authority_id, purpose, budget, parent=None, comparison=False,
                     family=None, changes=None):
        names = approved_options(packet, purpose=purpose) or ("field",)
        domain.require(comparison == (len(names) > 1), "preview the complete signed candidate set")
        prior = self.workspace.prior_study(packet.evidence_id, authority_id=authority_id, purpose=purpose, parent=parent,
                                           budget=budget + (parent_charges(parent) if comparison else 0),
                                           candidates=names)
        if prior:
            plan = prior.adjudication.plan
            domain.require(not family or all(item.model.spec.family == family for item in plan.candidates),
                           "plant family differs from survey")
            if changes is not None:
                domain.require(len(changes) == len(plan.policy.changes) and set(changes) == set(plan.policy.changes),
                               "changes differ from the authorized revision")
        return prior

    def _plan_evidence(self, packet, *, candidate_ids=(), changes=None, **request):
        context = dict(request, candidate_ids=candidate_ids)
        if changes is not None:
            request["changes"] = changes
        try:
            if packet.assurance_level == "independently_reviewed" and (prior := self._prior_study(packet, **request)):
                original = self.workspace.plan(prior.plan_sha256)
                domain.require(original == prior.adjudication.plan, "prior approval differs from executed study")
                return self._preview(self.service.reviewed_plan(original, packet), packet, prior_study=prior, **context)
            plan = self.service.plan_evidence(packet, **request)
        except ValueError as error:
            return _documents(packet, problem=str(error), **context)
        if isinstance(plan, domain.Withheld):
            return _documents(packet, review=plan, **context)
        return self._preview(plan, packet, **context)

    def _design_checklist(self, family, purpose, case_id=None, sources=None, evidence_id=None):
        packet = None
        if sources is not None or evidence_id is not None:
            packet = self.workspace.inspect(sources=sources, evidence_id=evidence_id, scope=case_id)
        return _reply(scope=packet.scope if packet else case_id, evidence_id=packet.evidence_id if packet else None,
                      required_starts=0, holds=cited_restrictions(packet) if packet else domain.HoldSet(()),
                      conflicts=packet.conflicts if packet else (),
                      missing_inputs=collect_missing_inputs(packet, family=family, purpose=purpose))

    def pv_plan_design(self, family, purpose, budget=None, weather_id=None, load_id=None, *, action="preview", **binding):
        if action == "checklist":
            return self._design_checklist(family, purpose, **binding)
        domain.require(action == "preview", "unknown design action")
        packet = self._inputs(**binding)
        request = dict(authority_id=binding["authority_id"], purpose=purpose, budget=budget, family=family)
        if stop := self._stop(packet, **request):
            return stop
        try:
            domain.require(load_id is None, "apply demand to the physical receipt with price")
            if weather_id:
                expected = domain.fingerprint("weather-series", packet.weather(), packet.site().offset)
                domain.require(weather_id == expected, "weather differs from source packet")
        except ValueError as error:
            return _validation_error(error, packet, **request)
        return self._plan_evidence(packet, **request)

    def pv_plan_revision(self, project, variant, year, budget, changes=None, baseline_run_id=None, **binding):
        packet = self._inputs(**binding)
        request = dict(authority_id=binding["authority_id"], purpose="revision", budget=budget)
        if stop := self._stop(packet, **request):
            return stop
        if not baseline_run_id:
            return _documents(packet, problem="supply a verified parent run ID", **request)
        try:
            parent = self.workspace.parent(baseline_run_id)
            request["parent"] = parent
            domain.require(budget > parent_charges(parent), "supply an inclusive budget for parent and child")
            domain.require((project, variant, year) == _variant(parent, self.service.station_offset(parent)),
                           "project, variant or year differs from the receipt")
            supplied = tuple(domain.AuthorizedChange(**item) for item in changes) if changes is not None else None
        except ValueError as error:
            return _validation_error(error, packet, **request)
        return self._plan_evidence(packet, changes=supplied, **request)

    def pv_plan_comparison(self, candidate_ids, policy_id, budget, baseline_run_id=None, **binding):
        packet = self._inputs(**binding)
        names, signed_policy = evidence_policy(packet)
        authority = binding["authority_id"]
        request = dict(authority_id=authority, purpose="revision" if baseline_run_id else "design",
                       comparison=True, candidate_ids=candidate_ids, budget=budget)
        plan_ids = not names and all(re.fullmatch("[0-9a-f]{64}", name) for name in candidate_ids)
        if not (plan_ids and baseline_run_id) or budget:
            if stop := self._stop(packet, **request):
                return stop
        if names:
            if tuple(sorted(candidate_ids)) != names:
                return _documents(packet, problem="compare the complete signed option set", **request)
            if signed_policy != policy_id:
                return _documents(packet, problem="stale signed comparison policy", **request)
            try:
                parent = self.workspace.parent(baseline_run_id) if baseline_run_id else None
            except ValueError as error:
                return _validation_error(error, packet, **request)
            return self._plan_evidence(packet, parent=parent, **request)
        try:
            domain.require(plan_ids and len(candidate_ids) >= 2,
                           "supply signed option names or distinct approved plan hashes, never a mixture")
            plans = self._comparison_plans(packet, candidate_ids, policy_id, authority, baseline_run_id)
            plan = self.service.plan_comparison(plans, budget=budget)
        except ValueError as error:
            return _validation_error(error, packet, **request)
        request.update(purpose=plan.policy.ledger.purpose, parent=plan.baseline)
        return self._preview(plan, packet, **request)

    def _comparison_plans(self, packet, candidate_ids, policy_id, authority, baseline_run_id):
        plans = tuple(self.workspace.plan(identity) for identity in candidate_ids)
        domain.require(all(plan.policy.ledger.evidence_id == packet.evidence_id and plan.authority_id == authority
                           for plan in plans), "comparison evidence or authority differs")
        if baseline_run_id:
            domain.require(all(plan.baseline and plan.baseline.run_id == baseline_run_id for plan in plans),
                           "comparison parent differs from the verified plans")
        domain.require(domain.fingerprint("constraint-policy", plans[0].policy) == policy_id, "stale comparison policy")
        return plans

    def pv_run(self, project, variant, year, evidence_id, request_id, allow_single_launch):
        domain.require(allow_single_launch is True, "explicit single-run approval required")
        target = (project, variant, year)
        key = domain.fingerprint("saved-variant", evidence_id, target)
        study, archive = self.workspace.study(study_id=self.workspace.get("variants", key).decode())
        receipt, = self.service.get_results(study)
        self.workspace.restore_execution(receipt.execution)
        domain.require(study.request.evidence_id == evidence_id
                       and _variant(receipt, self.service.station_offset(receipt)) == target,
                       "requested variant differs from the saved study")
        self.service.verify_study(archive, replay=False)
        plan = self.service.unchanged_plan(study, request_id=request_id)
        return self._execute(plan, request_id, unchanged=True)

    def pv_execute(self, plan_sha256, request_id=None):
        if self.workspace.state("replays", plan_sha256).exists():
            return self._execute_replay(plan_sha256, request_id or plan_sha256)
        return self._execute(self.workspace.plan(plan_sha256), request_id or plan_sha256, unchanged=False)

    def _execute(self, plan, job, *, unchanged):
        plan_sha256 = plan.plan_sha256
        self.workspace.put("requests", digest(job.encode()), plan_sha256.encode())
        if self.workspace.state("completed", plan_sha256).exists():
            study, _ = self.workspace.study(study_id=self.workspace.get("completed", plan_sha256).decode())
            domain.require(study.plan_sha256 == plan_sha256, "changed completed plan")
        else:
            identity = None if unchanged else self.workspace.promotion_source(plan)
            if identity:
                _, archive = self.workspace.study(study_id=identity)
                study = self.workspace.store(self.service.promote_archive(archive, plan), index_runs=False)
            else:
                execute = self.service.run_variant if unchanged else self.service.execute_plan
                result = execute(plan, plan_sha256=plan_sha256)
                study = self.workspace.store(self.service.export_study(result))
            if not unchanged:
                self.workspace.index_execution(study)
            self.workspace.put("completed", plan_sha256, study.study_id.encode())
        if not unchanged and not plan.baseline and len(plan.candidates) == len(study.adjudication.receipts) == 1:
            receipt = study.adjudication.receipts[0].receipt
            variant = _variant(receipt, self.service.station_offset(receipt))
            key = domain.fingerprint("saved-variant", study.request.evidence_id, variant)
            if not self.workspace.state("variants", key).exists():
                self.workspace.put("variants", key, study.study_id.encode())
        return _decision(study, job_id=job)

    def pv_job(self, job_id, action="progress"):
        domain.require(action == "progress", "synchronous jobs cannot be cancelled after dispatch")
        identity = self.workspace.get("requests", digest(job_id.encode())).decode()
        domain.require(self.workspace.state("completed", identity).exists(), "no sealed result; reconcile the launch")
        study, _ = self.workspace.study(study_id=self.workspace.get("completed", identity).decode())
        domain.require(study.plan_sha256 == identity or self.workspace.state("replays", identity).exists(),
                       "job and completed plan differ")
        return _decision(study, job_id=job_id)

    def pv_results(self, **target):
        study, _ = self.workspace.study(**target)
        return _decision(study, run_id=target.get("run_id"))

    def pv_price(self, run_id, tariff_id, load_id=None):
        study, archive = self.workspace.study(run_id=run_id)
        domain.require(len(study.adjudication.receipts) == 1, "select a single physical receipt for pricing")
        raw = self.workspace.read(f"tariffs/{tariff_id}.json")
        domain.require(digest(raw) == tariff_id, "changed tariff terms")
        load = None
        if load_id:
            load = domain.decode_value(domain.LoadSeries, decode_object(self.workspace.get("loads", load_id)))
            domain.require(domain.fingerprint("load-series", load) == load_id, "changed load")
        updated, bundle = self.service.reprice_archive(archive, decode_object(raw), load)
        self.workspace.store(bundle, index_runs=False)
        return _decision(updated, run_id=run_id)

    def pv_export(self, study_id, destination):
        study, archive = self.workspace.study(study_id=study_id)
        self.workspace.output(destination, archive)
        return _reply(artifact=destination, **_summary(study))

    def pv_verify(self, artifact, mode, **options):
        archive = self.workspace.read(artifact)
        study = self.service.read_archive(archive)
        if mode == "integrity":
            dimensions = dict(archive_integrity="passed", source_anchors="not_checked",
                              machine_reconstruction="not_checked", documentary_review="not_checked",
                              engineering_recomputation="not_checked", native_replay="not_requested")
            return _reply(message="ZIP integrity verified", verification=dimensions,
                          disclosure=_sealed_disclosure(study.adjudication.plan.policy), **_summary(study))
        if mode in ("replay", "plan_replay"):
            return self._plan_replay(study, artifact, archive, mode, options)
        report = self.service.verify_study(archive, replay=False)
        if mode == "reference":
            other = self.workspace.read(options["reference"])
            self.service.verify_study(other, replay=False)
            expected = self.service.get_results(self.service.read_archive(other))
            actual = self.service.get_results(study)
            domain.require(tuple(item.readback for item in actual) == tuple(item.readback for item in expected),
                           "reference interval observations differ")
        return dict(_decision(study), message="Independent evidence audit passed",
                    verification=report["verification"], disclosure=report["disclosure"])

    def _plan_replay(self, study, artifact, archive, mode, options):
        runs = tuple(item.run_id for item in self.service.get_results(study))
        domain.require(runs, "nothing to replay")
        if mode == "replay":
            domain.require(runs == (options["run_id"],) and options["allow_single_launch"] is True,
                           "use plan_replay for a multi-run study")
        else:
            domain.require(runs == options["run_ids"] and len(runs) <= options["budget"], "replay set or budget mismatch")
            domain.require(study.adjudication.scope == options["case_id"]
                           and study.adjudication.plan.authority_id == options["authority_id"], "replay authority mismatch")
        budget = options.get("budget", 1)
        request = options.get("request_id")
        identity = domain.fingerprint("replay-plan", digest(archive), runs, budget, request)
        self.workspace.bind("replays", identity, artifact=artifact, sha256=digest(archive), budget=budget, request=request)
        if mode == "replay":
            return self._execute_replay(identity, options["request_id"])
        return _reply("planned", plan_sha256=identity, required_starts=len(runs), holds=study.adjudication.holds)

    def _execute_replay(self, identity, job):
        bound = decode_object(self.workspace.get("replays", identity))
        archive = self.workspace.read(bound["artifact"])
        domain.require(digest(archive) == bound["sha256"], "changed replay archive")
        study = self.service.read_archive(archive)
        runs = tuple(item.run_id for item in self.service.get_results(study))
        domain.require(domain.fingerprint("replay-plan", digest(archive), runs, bound["budget"], bound["request"]) == identity,
                       "stale replay approval")
        domain.require(bound["request"] in (None, job), "single replay request ID mismatch")
        key = digest(job.encode())
        self.workspace.put("requests", key, identity.encode())
        reservation = self.workspace.state("replay-starts", identity)
        if not self.workspace.state("completed", identity).exists():
            domain.require(not reservation.exists(), "reconcile the previous replay before retrying")
            reservation.parent.mkdir(parents=True, exist_ok=True)
            with reservation.open("xb") as handle:
                handle.write(identity.encode())
            report = self.service.verify_study(archive, replay=True)
            self.workspace.store(archive, index_runs=False)
            self.workspace.bind("replay-reports", identity, study_id=study.study_id,
                                verification=report["verification"], disclosure=report["disclosure"])
            self.workspace.put("completed", identity, study.study_id.encode())
        else:
            domain.require(self.workspace.get("completed", identity) == study.study_id.encode(), "replay request mismatch")
            report = decode_object(self.workspace.get("replay-reports", identity))
            domain.require(report["study_id"] == study.study_id, "replay report mismatch")
            for key in ("granted_uses", "reviewed_uses", "accountable_uses"):
                report["disclosure"][key] = tuple(report["disclosure"][key])
        return dict(_decision(study, job_id=job), message="Exact hourly replay verified",
                    verification=report["verification"], disclosure=report["disclosure"])
