"""The typed study orchestration boundary."""

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from types import MappingProxyType
from zipfile import ZipFile

from . import decision, domain
from .delivery.archive import build_archive
from .delivery.integrity import verify_archive
from .intake.packet import (
    Document, Inspection, Station, apply_review, bind_submission, inspect_documents, reconstruct_inspection,
)
from .intake.weather import extract_load
from .modeling.project import _HardInfeasible, approval, placement, refresh_plan_with_review, solve
from .native.session import NativeProvider, compile_native_plan, decode_component
from .verify import (
    approved_options, check_approval, check_budget, check_documents, check_grid_authority, combined_policy,
    component_kind, component_pair, document_holds as cited_restrictions, grid_energy, inspection_policy,
    loss_terms, model_geometry, project_context, schedule_for,
    verify_study as audit_study,
)


def parent_charges(parent):
    return sum(item.charged for item in parent.attempts) if parent else 0


def evidence_policy(packet):
    names = approved_options(packet)
    owner = approved_owner(packet)
    return names, domain.fingerprint("evidence-policy", packet.evidence_id, names) if names and owner else None


def approved_owner(packet):
    owners = [item for item in packet.ledger.facts if item.field == "authorization" and item.condition == "approved"
              and item.applicability == packet.scope]
    if len({item.normalized for item in owners}) == 1:
        return min(item.fact_id for item in owners)
    return None


def document_only(packet):
    if any(grant.start_limit == 0 for grant in packet.ledger.active_grants):
        return True
    return any(item.field == "start_limit" and item.normalized == 0 and item.applicability == packet.scope
               for item in packet.ledger.facts)


def document_review(packet, authority_id, budget):
    domain.require(type(budget) is int and budget >= 0, "supply a nonnegative integer start budget")
    if budget and not document_only(packet):
        return None
    holds = cited_restrictions(packet)
    reasons = ["document_only"]
    reasons.extend(hold.code + ": " + hold.remedy for hold in holds.holds)
    if not any(item.fact_id == authority_id and item.field == "authorization" and item.condition == "approved"
               and item.applicability == packet.scope
               for item in packet.ledger.facts):
        reasons.append("Cite a signed owner instruction for this project.")
    return domain.Withheld(tuple(dict.fromkeys(reasons)))


class StudyService:
    """Coordinate source-bound studies without importing product surfaces."""

    def __init__(self, provider: NativeProvider, sessions, *, extensions=None):
        domain.require(provider is not None and callable(sessions), "provider and session factory required")
        self.provider = provider
        self.sessions = sessions
        self.extensions = MappingProxyType(dict(extensions or {}))
        self._inspections = {}
        self._trusted_reviews: dict[str, domain.ReviewAttestation] = {}
        self._components = {}
        self._stations = {}
        self._inputs = {}
        self._plans = {}
        self._receipts = {}
        self._adjudications = {}
        self._assets = {}
        self._repricing = {}
        self._verified_results = {}
        self._jobs = {}
        self._unchanged = set()

    def inspect(self, scope: str, documents: tuple[Document, ...], *, evidence_id: str | None = None):
        inspection = inspect_documents(scope, documents)
        if evidence_id is not None:
            domain.require(inspection.evidence_id == evidence_id, "stale source evidence")
        prior = self._inspections.get(inspection.evidence_id)
        if prior is not None:
            domain.require(prior.documents == inspection.documents, "evidence ID payload mismatch")
            return prior
        self._inspections[inspection.evidence_id] = inspection
        return inspection

    @property
    def trusted_reviews(self) -> tuple[domain.ReviewAttestation, ...]:
        return tuple(self._trusted_reviews.values())

    def bind_inspection(self, inspection, submission, *, provenance="operator_interpreted") -> Inspection:
        prior = self._inspection(inspection)
        updated = bind_submission(prior, submission, provenance=provenance)
        self._inspections[updated.evidence_id] = updated
        return updated

    def review_inspection(self, inspection, review, *, trusted=False, reviewer_id="untrusted-caller") -> Inspection:
        prior = self._inspection(inspection)
        updated = apply_review(prior, review, trusted=trusted, reviewer_id=reviewer_id)
        self._inspections[updated.evidence_id] = updated
        if trusted:
            self.register_trusted_review(updated.reviews[-1])
        return updated

    def register_trusted_review(self, attestation):
        domain.require(type(attestation) is domain.ReviewAttestation and attestation.trusted,
                       "expected a host-authenticated attestation")
        prior = self._trusted_reviews.setdefault(attestation.review_id, attestation)
        domain.require(prior == attestation, "conflicting trusted review")

    def restore_review(self, inspection, review, *, reviewer_id=None):
        if reviewer_id is None:
            return self.review_inspection(inspection, review)
        updated = apply_review(inspection, review, trusted=True, reviewer_id=reviewer_id)
        domain.require(updated.reviews[-1] in self.trusted_reviews, "review_untrusted")
        self._inspections[updated.evidence_id] = updated
        return updated

    def reviewed_plan(self, plan, reviewed_inspection):
        reviewed = self._inspection(reviewed_inspection)
        return refresh_plan_with_review(plan, reviewed.ledger, reviewed_uses=reviewed.reviewed_uses,
                                        accountable_uses=reviewed.accountable_uses)

    def re_adjudicate_after_review(self, reference, reviewed_inspection) -> domain.Adjudication | domain.StudyArtifact:
        prior = self._adjudication(reference)
        reviewed = self._inspection(reviewed_inspection)
        plan = self.reviewed_plan(prior.plan, reviewed)
        packet_load = None if prior in self._repricing else reviewed.optional_load()
        upgraded = decision.re_adjudicate_with_review(prior, plan, load=packet_load)
        self._remember_plan(plan)
        self._adjudications[plan.plan_sha256] = upgraded
        if prior in self._repricing:
            self._repricing[upgraded] = self._repricing[prior]
        if not isinstance(reference, domain.StudyArtifact):
            return upgraded
        request = replace(reference.request, evidence_id=reviewed.evidence_id)
        evidence = reviewed.assets()
        assets = tuple(replace(item, sha256=sha256(evidence[item.name]).hexdigest())
                       if item.name in evidence else item for item in reference.assets)
        result = domain.StudyArtifact(request, plan.plan_sha256, upgraded, assets)
        if reference.study_id in self._assets:
            self._assets[result.study_id] = self._assets[reference.study_id] | evidence
        return result

    def prepare_component(self, data: bytes | Document, *, kind: str | None = None):
        payload, selected_kind = self._component_input(data, kind)
        snapshot = decode_component(payload, kind=selected_kind)
        self._components[snapshot.sha256] = payload
        return snapshot

    def component_inventory(self, packet):
        snapshots = (self.prepare_component(item) for item in packet.documents if component_kind(item))
        return tuple({item.sha256: item for item in snapshots}.values())

    _pair = staticmethod(component_pair)

    def plan_evidence(self, packet, *, authority_id, purpose, budget, parent=None, comparison=False, family=None,
                      changes=None):
        packet = self._inspection(packet)
        if review := document_review(packet, authority_id, budget):
            return review
        check_documents(packet)
        names = approved_options(packet, purpose=purpose)
        domain.require(comparison or len(names) <= 1, "preview the full signed set with plan-comparison")
        domain.require(not comparison or len(names) >= 2, "provide all signed comparison options")
        inclusive = budget + parent_charges(parent) if comparison else budget
        check_budget(packet, inclusive)
        loss, basis = loss_terms(packet, authority_id, parent, purpose=purpose)
        inventory = self.component_inventory(packet)
        choices = tuple((name, self._pair(packet, inventory, name, purpose=purpose)) for name in names or (None,))
        plans = self._build_plans(packet, choices, None, purpose=purpose, budget=inclusive, mapped_wind=None,
                                  loss_channel=loss, basis=basis, parent=parent, authority_id=authority_id,
                                  family=family, changes=changes)
        if comparison:
            return self.plan_comparison(plans, baseline=parent, budget=budget)
        return plans[0]

    def prepare_weather(self, station, data):
        site = domain.decode_value(Station, json.loads(station))
        return self.prepare_series(data, utc_offset_minutes=site.offset), site.offset

    def prepare_load(self, data, weather, *, utc_offset_minutes):
        load = extract_load(data, utc_offset_minutes=utc_offset_minutes, cadence_seconds=weather.cadence_seconds)
        domain.require(load.timestamps_utc == weather.timestamps_utc, "load and weather intervals differ")
        return load

    def prepare_series(self, data, *, utc_offset_minutes: int | None = None, cadence_seconds: int = 3600):
        if type(data) is domain.WeatherSeries:
            return data
        payload = data.data if isinstance(data, Document) else data
        domain.require(type(payload) is bytes and payload, "weather bytes required")
        domain.require(utc_offset_minutes is not None, "weather UTC offset required")
        from .intake.weather import extract_weather
        return extract_weather(payload, utc_offset_minutes=utc_offset_minutes,
                               cadence_seconds=cadence_seconds)

    def plan_design(self, inspection, components, weather=None, *, purpose: str = "design",
                    budget: int = 1, mapped_wind: bool | None = None,
                    loss_channel: str | None = None, zero_loss_comparison_basis=None):
        return self._build_plan(inspection, components, weather, purpose=purpose, budget=budget,
                                mapped_wind=mapped_wind, loss_channel=loss_channel,
                                basis=zero_loss_comparison_basis, parent=None)

    def plan_revision(self, inspection, components, weather=None, *, parent, budget: int = 1,
                      mapped_wind: bool | None = None, loss_channel: str | None = None,
                      zero_loss_comparison_basis=None):
        packet = self._inspection(inspection)
        if review := document_review(packet, approved_owner(packet), budget):
            return review
        baseline = self._receipt_from(parent)
        if loss_channel and baseline.observed_loss(loss_channel).observed_zero and zero_loss_comparison_basis is None:
            return domain.Withheld(("baseline_loss_not_observed",))
        return self._build_plan(inspection, components, weather, purpose="revision", budget=budget,
                                mapped_wind=mapped_wind, loss_channel=loss_channel,
                                basis=zero_loss_comparison_basis, parent=baseline)

    def plan_comparison(self, candidates, *, baseline=None, budget: int | None = None):
        plans = tuple(candidates)
        domain.require(plans and all(type(item) is domain.StudyPlan for item in plans),
                       "comparison requires planned candidates")
        base = plans[0]
        selected_baseline = self._receipt_from(baseline) if baseline is not None else base.baseline
        domain.require(len(plans) >= 2 and all(len(plan.candidates) == 1 and plan.baseline == selected_baseline
                       and plan.authority_id == base.authority_id for plan in plans),
                       "compare distinct single plans with the same authority and verified parent")
        domain.require(len({plan.plan_sha256 for plan in plans}) == len(plans), "duplicate comparison plan")
        packet = self._inspection(base.policy.ledger.evidence_id)
        check_documents(packet)
        names = approved_options(packet)
        if names:
            domain.require(tuple(plan.candidates[0].candidate_id for plan in plans) == names,
                           "compare every signed candidate exactly once")
        else:
            names = tuple(f"candidate-{index}" for index in range(1, len(plans) + 1))
        combined = tuple(domain.CandidatePlan(name, plan.candidates[0].plan)
                         for name, plan in zip(names, plans, strict=True))
        inclusive = base.policy.budget if budget is None else budget + parent_charges(selected_baseline)
        check_budget(packet, inclusive)
        policy = combined_policy(tuple(plan.policy for plan in plans), names, inclusive)
        policy = inspection_policy(policy, packet)
        physical = domain.fingerprint("comparison-request", tuple((item.candidate_id, item.model.model_id)
                                                                   for item in combined), base.authority_id,
                                      selected_baseline.run_id if selected_baseline else None)
        result = decision.prepare_study_plan(physical, policy, combined, base.authority_id, selected_baseline)
        self._remember_plan(result)
        return result

    def run_variant(self, plan, *, plan_sha256: str | None = None, approved_plan_sha256: str | None = None):
        return self.execute_plan(plan, plan_sha256=approved_plan_sha256 or plan_sha256)

    def unchanged_plan(self, study, *, request_id):
        prior = study.adjudication
        domain.require(prior.plan.policy.budget == 1 and not any(
            item.field in ("start_limit", "candidate", "objective") for item in prior.plan.policy.ledger.facts),
                       "budgeted or named work requires a new preview")
        domain.require(prior.plan.baseline is None and len(prior.plan.candidates) == len(prior.receipts) == 1,
                       "only a single saved variant may run directly")
        domain.require(prior.receipts[0].receipt.execution == prior.plan.candidates[0].plan,
                       "saved execution differs from the approved variant")
        identity = domain.fingerprint("unchanged-variant", study.study_id, request_id)
        self._unchanged.add(identity)
        return replace(prior.plan, physical_request_sha256=identity, policy=replace(prior.plan.policy, budget=1))

    def execute_plan(self, plan, *, plan_sha256: str | None = None,
                     approved_plan_sha256: str | None = None, uncertainty: float = 0.0):
        self._approve(plan, approved_plan_sha256 or plan_sha256)
        prior = self._adjudications.get(plan.plan_sha256)
        if prior is not None:
            return prior
        packet = self._inspection(plan.policy.ledger.evidence_id)
        check_approval(packet, plan)
        schedule = schedule_for(plan.policy, packet)
        packet_load = packet.optional_load() if schedule else None
        bindings = ()
        candidates = {item.candidate_id: item for item in plan.candidates}
        while pending := decision.next_candidates(plan, bindings, scores=()):
            bindings += (self._execute_candidate(plan, candidates[pending[0]]),)
        settlement = tuple(decision.settle_columnar_year1(item.receipt, schedule=schedule, load=packet_load)
                           for item in bindings) if schedule else ()
        result = decision.adjudicate(plan, bindings, settlement=settlement, uncertainty=uncertainty, load=packet_load)
        self._adjudications[plan.plan_sha256] = result
        return result

    def get_results(self, reference):
        adjudication = self._adjudication(reference)
        receipts = ([adjudication.plan.baseline] if adjudication.plan.baseline else [])
        receipts.extend(item.receipt for item in adjudication.receipts)
        return tuple(receipt for receipt in receipts if receipt is not None)

    def compiled_inputs(self, execution):
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "compiled inputs unavailable")
        return dict(inputs)

    def commercial_binding(self, plan):
        packet = self._inspection(plan.policy.ledger.evidence_id)
        schedule = schedule_for(plan.policy, packet)
        return domain.fingerprint("approved-commercial-terms", plan.policy.ledger.ledger_id, schedule).encode()

    def station_offset(self, receipt):
        packet = self._inspection(receipt.execution.model.spec.ledger.evidence_id)
        return packet.site().offset

    def restore_inputs(self, execution, inputs):
        expected = {item.name: item.sha256 for item in execution.dependencies}
        domain.require({name: sha256(data).hexdigest() for name, data in inputs.items()} == expected,
                       "changed native inputs; preview the study again")
        self._inputs[execution.execution_id] = dict(inputs)

    def read_archive(self, archive):
        return verify_archive(archive, trusted_reviews=self.trusted_reviews)

    def verified_parent(self, archive, run_id):
        study = self.read_archive(archive)
        self.verify_study(archive, replay=False)
        matches = [binding.receipt for binding in study.adjudication.receipts if binding.receipt.run_id == run_id]
        domain.require(len(matches) == 1, "select a verified parent receipt from this workspace")
        parent, = matches
        domain.require(parent.execution.model.spec.parent is None, "supply an original parent with complete lineage")
        with ZipFile(BytesIO(archive)) as package:
            self._verified_results[run_id] = package.read(f"runs/{run_id}/native/UserHourly/Intervals.csv")
        return parent

    def reprice_archive(self, archive, tariff, load=None):
        study = self.read_archive(archive)
        self.verify_study(archive, replay=False)
        schedule = domain.decode_value(decision.TariffSchedule, tariff)
        updated = self.reprice(study, schedule, load)
        with ZipFile(BytesIO(archive)) as package:
            assets = {item.name: package.read(item.name) for item in study.assets if item.role != "settlement"}
        assets.update(self._repricing[updated.adjudication])
        return updated, self.export_study(updated, assets=assets)

    def reprice(self, reference, schedule, load=None):
        adjudication = self._adjudication(reference)
        domain.require(len(adjudication.plan.candidates) == len(adjudication.receipts) == 1,
                       "select a single physical receipt for pricing")
        domain.require("settlement" not in adjudication.required_evidence,
                       "a signed commercial objective requires a new evidence preview, not tariff-only repricing")
        settlements = tuple(decision.settle_columnar_year1(binding.receipt, schedule=schedule, load=load)
                            for binding in adjudication.receipts)
        repriced = decision.adjudicate(adjudication.plan, adjudication.receipts,
                                       settlement=settlements, uncertainty=adjudication.uncertainty, load=load)
        terms = schedule.terms_sha256(load)
        files = {"evidence/reprice.json": domain.canonical_bytes(schedule)}
        if load is not None:
            files["evidence/load.json"] = domain.canonical_bytes(load)
        self._repricing[repriced] = files
        artifact = reference if type(reference) is domain.StudyArtifact else None
        if artifact is None:
            self._adjudications[repriced.plan.plan_sha256] = repriced
            return repriced
        request = replace(artifact.request, tariff_sha256=terms,
                          load_sha256=load.source_sha256 if load is not None else None)
        assets = tuple(item for item in artifact.assets if item.role != "settlement")
        assets += tuple(domain.Asset(name, sha256(data).hexdigest(), "settlement") for name, data in files.items())
        updated = domain.StudyArtifact(request, repriced.plan.plan_sha256, repriced, assets)
        self._adjudications[updated.plan_sha256] = repriced
        return updated

    def export_study(self, reference, *, schedule=None, load=None, assets=None):
        artifact = self._artifact(reference, schedule=schedule, load=load)
        bundle = self._asset_bytes(artifact, assets)
        archive = build_archive(artifact, assets=bundle)
        self._assets[artifact.study_id] = bundle
        return archive

    def verify_study(self, reference, *, assets=None, replay=True):
        if type(reference) is bytes:
            artifact, bundle = reference, assets
        else:
            artifact = self._artifact(reference)
            bundle = self._asset_bytes(artifact, assets)
        return audit_study(artifact, assets=bundle, provider=self.provider, sessions=self.sessions,
                           replay=replay, trusted_reviews=self.trusted_reviews)

    def promote_archive(self, archive, plan):
        """Audit the original runs, then reseal only the review-dependent evidence."""
        prior = self.read_archive(archive)
        domain.require(domain.review_lineage_compatible(prior.adjudication.plan, plan),
                       "incompatible review lineage")
        self.verify_study(archive, replay=False)
        upgraded = self.re_adjudicate_after_review(prior, plan.policy.ledger.evidence_id)
        domain.require(upgraded.adjudication.plan == plan, "reviewed approval changed")
        with ZipFile(BytesIO(archive)) as package:
            assets = {item.name: package.read(item.name) for item in prior.assets}
        assets.update(self._inspection(upgraded.request.evidence_id).assets())
        return self.export_study(upgraded, assets=assets)

    def _build_plan(self, inspection, components, weather, *, purpose, budget, mapped_wind,
                    loss_channel, basis, parent):
        inspected = self._inspection(inspection)
        if review := document_review(inspected, approved_owner(inspected), budget):
            return review
        snapshots = tuple(components)
        domain.require(len(snapshots) == 2 and all(type(item) is domain.NativeComponentSnapshot
                                                   for item in snapshots),
                       "provide module and inverter snapshots")
        for snapshot in snapshots:
            originals = [item for item in inspected.documents if component_kind(item) == snapshot.kind
                         and sha256(item.data).hexdigest() == snapshot.sha256]
            domain.require(originals and self.prepare_component(originals[0]) == snapshot,
                           "component differs from the original evidence")
        names = approved_options(inspected, purpose=purpose)
        domain.require(len(names) <= 1, "compare every signed candidate together")
        choices = ((names[0] if names else None, snapshots),)
        plans = self._build_plans(inspected, choices, weather, purpose=purpose, budget=budget,
                                  mapped_wind=mapped_wind, loss_channel=loss_channel, basis=self._basis(basis),
                                  parent=parent, authority_id=None, family=None)
        return plans[0]

    def _preflight(self, inspected, options, preliminary, authority_id, family, changes):
        name = options.get("candidate_id")
        try:
            policy, model, field, owner = solve(inspected.ledger, weather_digest=preliminary, **options)
            domain.require(policy.ledger == inspected.ledger, "planning changed the source ledger")
            domain.require(authority_id is None or authority_id == owner, "wrong owner authorization")
            domain.require(not family or model.spec.family == family, "plant family differs from survey")
            domain.require(inspected.site().site == model.spec.intent.site, "station differs from the approved site")
            if changes is not None:
                domain.require(len(changes) == len(policy.changes) and set(changes) == set(policy.changes),
                               "changes differ from the authorized revision")
            check_grid_authority(inspected, model, name)
            if model.feasible:
                schedule_for(policy, inspected)
                placement(model, field)
            return options, policy, model, owner
        except ValueError as error:
            if name is not None and isinstance(error, _HardInfeasible):
                raise ValueError(f"{name}: {error}; require a documented infeasible model before excluding this option") from error
            raise ValueError(f"{name or 'field'}: {error}") from error

    def _build_plans(self, inspected, choices, weather, *, purpose, budget, mapped_wind, loss_channel,
                     basis, parent, authority_id, family, changes=None):
        check_documents(inspected)
        check_budget(inspected, budget)
        domain.require(budget >= parent_charges(parent), "budget does not cover verified parent attempts")
        series = weather or inspected.weather()
        if weather is not None:
            domain.require(series == inspected.weather(), "weather differs from source packet")
        if (packet_load := inspected.optional_load()) is not None:
            domain.require(packet_load.timestamps_utc == series.timestamps_utc,
                           "load and weather intervals differ")
        wind = series.wind_m_s is not None if mapped_wind is None else mapped_wind
        domain.require(wind == (series.wind_m_s is not None), "wind mapping differs from source packet")
        station = inspected.site()
        if parent:
            original = self._inspection(parent.execution.model.spec.ledger.evidence_id)
            domain.require(parent.execution.model.spec.ledger.scope == inspected.scope
                           and original.site() == station and original.weather() == series,
                           "verified parent scope, site or weather differs")
            domain.require(not parent.holds.prohibits("compare"), "baseline comparison prohibited")
        preliminary = (parent.execution.model.spec.intent.weather_sha256 if parent else
                       domain.fingerprint("weather-series", series, station.offset))
        requests = []
        for name, snapshots in choices:
            options = dict(scope=inspected.scope, purpose=purpose, components=snapshots, mapped_wind=wind,
                           budget=budget, parent=parent, loss_channel=loss_channel, basis=basis,
                           granted_uses=inspected.granted_uses, disclosure_sha256=inspected.disclosure_sha256)
            options.update(project_context(inspected, purpose == "as_built", name, authority_id, parent=parent))
            requests.append(self._preflight(inspected, options, preliminary, authority_id, family, changes))
        if not any(model.feasible for _, _, model, _ in requests):
            reasons = tuple(f"{options.get('candidate_id', 'field')}: {finding.detail}"
                            for options, _, model, _ in requests for finding in model.findings
                            if finding.status == "hard_infeasible")
            raise ValueError("hard_infeasible: " + "; ".join(reasons))
        met, sit = self._station_inputs(station, series, parent)
        plans = []
        for options, initial_policy, initial_model, initial_owner in requests:
            policy, model, field, owner = solve(inspected.ledger, weather_digest=sha256(met).hexdigest(), **options)
            domain.require((policy, model.findings, owner) == (initial_policy, initial_model.findings, initial_owner),
                           "weather conversion changed the authorized policy or feasibility")
            if not options["comparison"]:
                policy = inspection_policy(policy, inspected)
            if model.feasible:
                execution, inputs = self._compile(model, field, placement(model, field), station, series, met, sit,
                                                  options["components"], parent)
                plan = approval(model, policy, owner, execution, parent,
                                installed_reference=options.get("installed_reference"))
                self._inputs[execution.execution_id] = inputs
            else:
                candidate = domain.CandidatePlan(options["candidate_id"], model)
                plan = domain.StudyPlan(domain.fingerprint("infeasible-model", model), policy, (candidate,), owner, parent)
            self._remember_plan(plan)
            plans.append(plan)
        return tuple(plans)

    def _station_inputs(self, station, series, parent):
        if parent:
            inputs = self.compiled_inputs(parent.execution)
            weather = {item.role: inputs[item.name] for item in parent.execution.dependencies
                       if item.role in ("MET", "SIT")}
            return weather["MET"], weather["SIT"]
        key = station, series
        if key not in self._stations:
            self._stations[key] = self.provider.convert(station, series)
        return self._stations[key]

    def _compile(self, model, field, origins, station, weather, met, sit, components, parent):
        panel = self._component_bytes(components[0])
        inverter = self._component_bytes(components[1])
        parent_variant = self._parent_variant(parent)
        compiled = self.provider.compile(model, field, origins, station, weather, met, sit, panel,
                                         inverter, parent_variant=parent_variant)
        execution = compile_native_plan(model, dependencies=compiled.dependencies,
                                        materialization_sha256=compiled.materialization_sha256,
                                        runtime=self.provider.runtime, output=compiled.output)
        inputs = dict(compiled.inputs)
        domain.require(set(inputs) == {item.name for item in execution.dependencies},
                       "compiled input inventory mismatch")
        return execution, inputs

    def _execute_candidate(self, plan, candidate):
        execution = candidate.plan
        domain.require(type(execution) is domain.NativeExecutionPlan, "candidate is not executable")
        key = (plan.plan_sha256, candidate.candidate_id)
        prior = self._receipts.get(key)
        if prior is not None:
            return domain.ReceiptBinding(candidate.candidate_id, prior)
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "compiled native inputs unavailable")
        request_id = self._request_id(plan, candidate.candidate_id)
        case_id = domain.fingerprint("native-case", plan.policy.scope,
                                     plan.baseline.run_id if plan.baseline else "acquisition")
        if plan.physical_request_sha256 in self._unchanged:
            case_id = domain.fingerprint("single-run", plan.physical_request_sha256)
        self._jobs[request_id] = "running"
        allowance = plan.policy.budget - parent_charges(plan.baseline)
        session = self.sessions(inputs, case_id=case_id, budget=allowance, replay=False)
        receipt = session.run(execution, request_id=request_id,
                              original_request_sha256=plan.physical_request_sha256,
                              effective_request_sha256=plan.physical_request_sha256)
        inspection = self._inspection(plan.policy.ledger.evidence_id)
        field = model_geometry(inspection, execution.model)
        self.provider.validate(receipt, inputs, self.provider.results(receipt, replay=False),
                               inspection.weather(), placement(execution.model, field))
        grid_energy(receipt)
        self._jobs[request_id] = "succeeded"
        self._receipts[key] = receipt
        return domain.ReceiptBinding(candidate.candidate_id, receipt)

    def _artifact(self, reference, *, schedule=None, load=None):
        if type(reference) is domain.StudyArtifact:
            return reference
        adjudication = self._adjudication(reference)
        tariff = schedule.terms_sha256(load) if schedule is not None else None
        if tariff is None and adjudication.settlement:
            tariff = adjudication.settlement[0].tariff_sha256
        load_sha = load.source_sha256 if load is not None else None
        if load_sha is None and "evidence/load.json" in self._repricing.get(adjudication, {}):
            load_sha = json.loads(self._repricing[adjudication]["evidence/load.json"])["source_sha256"]
        if load_sha is None and adjudication.settlement and adjudication not in self._repricing:
            packet_load = self._inspection(adjudication.plan.policy.ledger.evidence_id).optional_load()
            if packet_load is not None:
                load_sha = packet_load.source_sha256
        request = domain.SealedRequest(adjudication.plan.physical_request_sha256,
                                       adjudication.plan.policy.ledger.evidence_id, tariff, load_sha)
        return domain.StudyArtifact(request, adjudication.plan.plan_sha256, adjudication,
                                    self._asset_records(adjudication))

    def _evidence_bytes(self, adjudication):
        plan = adjudication.plan
        packet = self._inspection(plan.policy.ledger.evidence_id)
        files = packet.assets()
        if plan.baseline:
            parent = self._inspection(plan.baseline.execution.model.spec.ledger.evidence_id)
            files.update((name.replace("evidence/", "evidence/parent/", 1), content)
                         for name, content in parent.assets().items())
        executed = {binding.candidate_id for binding in adjudication.receipts}
        for candidate in plan.candidates:
            if candidate.candidate_id not in executed and isinstance(candidate.plan, domain.NativeExecutionPlan):
                prefix = f"evidence/planned/{candidate.plan.execution_id}/"
                inputs = self.compiled_inputs(candidate.plan)
                for dependency in candidate.plan.dependencies:
                    domain.require(dependency.redistributable, "restricted planned dependency: local replay only")
                    files[prefix + dependency.name] = inputs[dependency.name]
        if adjudication in self._repricing:
            files.update(self._repricing[adjudication])
        elif adjudication.settlement:
            schedule = schedule_for(plan.policy, packet)
            packet_load = packet.optional_load()
            domain.require(schedule is not None
                           and schedule.terms_sha256(packet_load) == adjudication.settlement[0].tariff_sha256,
                           "missing original commercial binding")
            files["evidence/approved-tariff.json"] = domain.canonical_bytes(schedule)
            if packet_load is not None:
                files["evidence/load.json"] = domain.canonical_bytes(packet_load)
        return files

    def _result_bytes(self, receipt):
        if receipt.run_id in self._verified_results:
            return self._verified_results[receipt.run_id]
        return self.provider.results(receipt, replay=False)

    def _asset_records(self, adjudication):
        commercial = ("evidence/reprice.json", "evidence/load.json", "evidence/approved-tariff.json")
        records = [domain.Asset(name, sha256(content).hexdigest(), "settlement" if name in commercial else "evidence")
                   for name, content in self._evidence_bytes(adjudication).items()]
        for receipt in self.get_results(adjudication):
            inputs = self._inputs.get(receipt.execution.execution_id, {})
            for dependency in receipt.execution.dependencies:
                if dependency.redistributable and dependency.name in inputs:
                    records.append(domain.Asset(f"runs/{receipt.run_id}/native/{dependency.name}",
                                                dependency.sha256, "native"))
            result = self._result_bytes(receipt)
            records.append(domain.Asset(f"runs/{receipt.run_id}/native/UserHourly/Intervals.csv",
                                        sha256(result).hexdigest(), "native"))
        return tuple(records)

    def _asset_bytes(self, artifact, supplied):
        if supplied is not None:
            return dict(supplied)
        if artifact.study_id in self._assets:
            return dict(self._assets[artifact.study_id])
        bundle = self._evidence_bytes(artifact.adjudication)
        for receipt in self.get_results(artifact):
            inputs = self._inputs.get(receipt.execution.execution_id, {})
            for dependency in receipt.execution.dependencies:
                if dependency.redistributable and dependency.name in inputs:
                    bundle[f"runs/{receipt.run_id}/native/{dependency.name}"] = inputs[dependency.name]
            bundle[f"runs/{receipt.run_id}/native/UserHourly/Intervals.csv"] = self._result_bytes(receipt)
        return bundle

    def _component_input(self, data, kind):
        if isinstance(data, Document):
            return data.data, kind or component_kind(data)
        return data, kind

    def _component_bytes(self, snapshot):
        domain.require(snapshot.sha256 in self._components, "component was not prepared by this service")
        return self._components[snapshot.sha256]

    def _parent_variant(self, parent):
        if parent is None:
            return None
        execution = parent.execution
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "parent native inputs unavailable")
        item = next(item for item in execution.dependencies if item.role == "variant")
        return inputs[item.name]

    def _inspection(self, value):
        if type(value) is Inspection:
            known = self._inspections.get(value.evidence_id)
            domain.require(known is None or known == value, "unregistered inspection changed")
            if known is None:
                rebuilt = reconstruct_inspection(value.scope, value.assets(), trusted_reviews=self.trusted_reviews)
                domain.require(rebuilt == value, "stale source evidence")
            self._inspections[value.evidence_id] = value
            return value
        domain.require(type(value) is str, "inspection or evidence ID required")
        result = self._inspections.get(value)
        domain.require(result is not None, "unknown evidence ID")
        return result

    def _receipt_from(self, value):
        if type(value) is domain.NativeReceipt:
            return value
        if type(value) is domain.Adjudication:
            domain.require(value.plan.baseline or value.receipts, "missing native baseline")
            return value.plan.baseline or value.receipts[0].receipt
        if type(value) is domain.StudyArtifact:
            return self._receipt_from(value.adjudication)
        raise ValueError("native receipt or study required")

    def _adjudication(self, value):
        if type(value) is domain.Adjudication:
            return value
        if type(value) is domain.StudyArtifact:
            return value.adjudication
        if type(value) is str and value in self._adjudications:
            return self._adjudications[value]
        if type(value) is domain.StudyPlan and value.plan_sha256 in self._adjudications:
            return self._adjudications[value.plan_sha256]
        raise ValueError("study results are not available")

    def _remember_plan(self, plan):
        self._plans[plan.plan_sha256] = plan

    def _approve(self, plan, approved):
        domain.require(type(plan) is domain.StudyPlan, "execute a StudyPlan")
        domain.require(type(approved) is str and approved == plan.plan_sha256, "stale approval")
        self._remember_plan(plan)

    @staticmethod
    def _request_id(plan, candidate_id):
        return domain.fingerprint("native-job", plan.plan_sha256, candidate_id)

    @staticmethod
    def _basis(value):
        if value is None or type(value) is domain.ZeroLossBasis:
            return value
        if type(value) is str:
            return domain.ZeroLossBasis(value, "explicit independent comparison basis")
        raise ValueError("zero-loss basis must be a ZeroLossBasis or authority ID")
