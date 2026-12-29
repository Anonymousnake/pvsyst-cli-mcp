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
from .intake.packet import Document, Inspection, Station, inspect_documents
from .intake.weather import extract_load
from .modeling.project import approval, field_geometry, placement, solve
from .native.session import NativeProvider, compile_native_plan, decode_component
from .verify import verify_study as audit_study


class StudyService:
    """Coordinate source-bound studies without importing product surfaces."""

    def __init__(self, provider: NativeProvider, sessions, *, extensions=None):
        domain.require(provider is not None and callable(sessions), "provider and session factory required")
        self.provider = provider
        self.sessions = sessions
        self.extensions = MappingProxyType(dict(extensions or {}))
        self._inspections = {}
        self._components = {}
        self._stations = {}
        self._inputs = {}
        self._plans = {}
        self._receipts = {}
        self._adjudications = {}
        self._assets = {}
        self._jobs = {}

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

    def prepare_component(self, data: bytes | Document, *, kind: str | None = None):
        payload, component_kind = self._component_input(data, kind)
        snapshot = decode_component(payload, kind=component_kind)
        self._components[snapshot.sha256] = payload
        return snapshot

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
        native_candidates = tuple(item for plan in plans for item in plan.candidates)
        renamed = tuple(domain.CandidatePlan(f"candidate-{index}", item.plan)
                        for index, item in enumerate(native_candidates, 1))
        policy = replace(base.policy, allowed_candidates=tuple(item.candidate_id for item in renamed),
                         budget=base.policy.budget if budget is None else budget)
        selected_baseline = self._receipt_from(baseline) if baseline is not None else base.baseline
        physical = domain.fingerprint("comparison-request", base.physical_request_sha256,
                                      tuple(item.plan.execution_id if type(item.plan) is domain.NativeExecutionPlan
                                            else item.plan.model_id for item in renamed))
        result = domain.StudyPlan(physical, policy, renamed, base.authority_id, selected_baseline)
        self._remember_plan(result)
        return result

    def run_variant(self, plan, *, plan_sha256: str | None = None, approved_plan_sha256: str | None = None):
        return self.execute_plan(plan, plan_sha256=approved_plan_sha256 or plan_sha256)

    def unchanged_plan(self, study, *, request_id):
        prior = study.adjudication
        domain.require(prior.plan.baseline is None and len(prior.plan.candidates) == len(prior.receipts) == 1,
                       "only a single saved variant may run directly")
        domain.require(prior.receipts[0].receipt.execution == prior.plan.candidates[0].plan,
                       "saved execution differs from the approved variant")
        identity = domain.fingerprint("unchanged-variant", study.study_id, request_id)
        return replace(prior.plan, physical_request_sha256=identity, policy=replace(prior.plan.policy, budget=1))

    def execute_plan(self, plan, *, plan_sha256: str | None = None,
                     approved_plan_sha256: str | None = None, uncertainty: float = 0.0):
        self._approve(plan, approved_plan_sha256 or plan_sha256)
        prior = self._adjudications.get(plan.plan_sha256)
        if prior is not None:
            return prior
        pending = decision.next_candidates(plan, (), scores=())
        bindings = tuple(self._execute_candidate(plan, candidate)
                         for candidate in plan.candidates if candidate.candidate_id in pending)
        result = decision.adjudicate(plan, bindings, settlement=(), uncertainty=uncertainty)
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

    def restore_inputs(self, execution, inputs):
        expected = {item.name: item.sha256 for item in execution.dependencies}
        domain.require({name: sha256(data).hexdigest() for name, data in inputs.items()} == expected,
                       "changed native inputs; preview the study again")
        self._inputs[execution.execution_id] = dict(inputs)

    @staticmethod
    def read_archive(archive):
        return verify_archive(archive)

    def reprice_archive(self, archive, tariff, load=None):
        study = verify_archive(archive)
        self.verify_study(archive, replay=False)
        schedule = domain.decode_value(decision.TariffSchedule, tariff)
        updated = self.reprice(study, schedule, load)
        with ZipFile(BytesIO(archive)) as package:
            assets = {item.name: package.read(item.name) for item in study.assets}
        return updated, self.export_study(updated, assets=assets)

    def reprice(self, reference, schedule, load=None):
        adjudication = self._adjudication(reference)
        settlements = tuple(decision.settle_columnar_year1(binding.receipt, schedule=schedule, load=load)
                            for binding in adjudication.receipts)
        repriced = decision.adjudicate(adjudication.plan, adjudication.receipts,
                                       settlement=settlements, uncertainty=adjudication.uncertainty)
        artifact = reference if type(reference) is domain.StudyArtifact else None
        if artifact is None:
            self._adjudications[repriced.plan.plan_sha256] = repriced
            return repriced
        request = replace(artifact.request, tariff_sha256=schedule.terms_sha256(load),
                          load_sha256=load.source_sha256 if load is not None else artifact.request.load_sha256)
        updated = domain.StudyArtifact(request, repriced.plan.plan_sha256, repriced, artifact.assets)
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
            return audit_study(reference, assets=assets, provider=self.provider, sessions=self.sessions,
                               replay=replay)
        artifact = self._artifact(reference)
        bundle = self._asset_bytes(artifact, assets)
        return audit_study(artifact, assets=bundle, provider=self.provider, sessions=self.sessions,
                           replay=replay)

    def _build_plan(self, inspection, components, weather, *, purpose, budget, mapped_wind,
                    loss_channel, basis, parent):
        inspected = self._inspection(inspection)
        snapshots = tuple(components)
        domain.require(len(snapshots) == 2 and all(type(item) is domain.NativeComponentSnapshot
                                                   for item in snapshots),
                       "provide module and inverter snapshots")
        series = weather or inspected.weather()
        wind = series.wind_m_s is not None if mapped_wind is None else mapped_wind
        topology = inspected.topology(purpose == "as_built")
        station = inspected.site()
        station_key = (station, series)
        if station_key not in self._stations:
            self._stations[station_key] = self.provider.convert(station, series)
        met, sit = self._stations[station_key]
        policy, model, field, owner = solve(
            inspected.batch, scope=inspected.scope, purpose=purpose, components=snapshots,
            topology=topology, weather_digest=sha256(met).hexdigest(), mapped_wind=wind, budget=budget,
            parent=parent, loss_channel=loss_channel, basis=self._basis(basis),
        )
        origins = placement(model, field)
        execution, inputs = self._compile(model, field, origins, station, series, met, sit, snapshots,
                                          parent)
        plan = approval(model, policy, owner, execution, parent)
        self._inputs[execution.execution_id] = inputs
        self._remember_plan(plan)
        return plan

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
        key = (plan.physical_request_sha256, execution.execution_id)
        prior = self._receipts.get(key)
        if prior is not None:
            return domain.ReceiptBinding(candidate.candidate_id, prior)
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "compiled native inputs unavailable")
        request_id = self._request_id(plan, candidate.candidate_id)
        case_id = domain.fingerprint("native-case", plan.policy.scope, plan.physical_request_sha256)
        self._jobs[request_id] = "running"
        session = self.sessions(inputs, case_id=case_id, budget=plan.policy.budget, replay=False)
        receipt = session.run(execution, request_id=request_id,
                              original_request_sha256=plan.physical_request_sha256,
                              effective_request_sha256=plan.physical_request_sha256)
        inspection = self._inspection(plan.policy.ledger.evidence_id)
        field = field_geometry(inspection.batch)
        self.provider.validate(receipt, inputs, self.provider.results(receipt, replay=False),
                               inspection.weather(), placement(execution.model, field))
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
        request = domain.SealedRequest(adjudication.plan.physical_request_sha256,
                                       adjudication.plan.policy.ledger.evidence_id, tariff, load_sha)
        return domain.StudyArtifact(request, adjudication.plan.plan_sha256, adjudication,
                                    self._asset_records(adjudication))

    def _evidence_bytes(self, adjudication):
        plan = adjudication.plan
        files = self._inspection(plan.policy.ledger.evidence_id).assets()
        if plan.baseline:
            parent = self._inspection(plan.baseline.execution.model.spec.ledger.evidence_id)
            files.update((name.replace("evidence/", "evidence/parent/", 1), content)
                         for name, content in parent.assets().items())
        return files

    def _asset_records(self, adjudication):
        records = [domain.Asset(name, sha256(content).hexdigest(), "evidence")
                   for name, content in self._evidence_bytes(adjudication).items()]
        for receipt in self.get_results(adjudication):
            inputs = self._inputs.get(receipt.execution.execution_id, {})
            for dependency in receipt.execution.dependencies:
                if dependency.redistributable and dependency.name in inputs:
                    records.append(domain.Asset(f"runs/{receipt.run_id}/native/{dependency.name}",
                                                dependency.sha256, "native"))
            result = self.provider.results(receipt, replay=False)
            records.append(domain.Asset(f"runs/{receipt.run_id}/native/UserHourly/Intervals.csv",
                                        sha256(result).hexdigest(), "native"))
        return tuple(records)

    def _asset_bytes(self, artifact, supplied):
        if supplied is not None:
            return dict(supplied)
        bundle = self._evidence_bytes(artifact.adjudication)
        for receipt in self.get_results(artifact):
            inputs = self._inputs.get(receipt.execution.execution_id, {})
            for dependency in receipt.execution.dependencies:
                if dependency.redistributable and dependency.name in inputs:
                    bundle[f"runs/{receipt.run_id}/native/{dependency.name}"] = inputs[dependency.name]
            bundle[f"runs/{receipt.run_id}/native/UserHourly/Intervals.csv"] = self.provider.results(
                receipt, replay=False)
        return bundle

    def _component_input(self, data, kind):
        if isinstance(data, Document):
            return data.data, kind or data.kind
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
            domain.require(known is None or known.documents == value.documents,
                           "unregistered inspection changed")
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
        value = f"job-{plan.plan_sha256[:48]}-{candidate_id}"
        domain.require(len(value) <= 128, "request ID too long")
        return value

    @staticmethod
    def _basis(value):
        if value is None or type(value) is domain.ZeroLossBasis:
            return value
        if type(value) is str:
            return domain.ZeroLossBasis(value, "explicit independent comparison basis")
        raise ValueError("zero-loss basis must be a ZeroLossBasis or authority ID")
