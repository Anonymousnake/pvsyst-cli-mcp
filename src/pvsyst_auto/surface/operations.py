"""Translate the shared operation requests into source-bound StudyService calls."""

from dataclasses import asdict
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from threading import RLock

from .. import domain
from ..service import StudyService
from .registry import REGISTRY
from .schemas import decode_object
from .workspace import Workspace, digest


def _reply(status="ok", *, holds=domain.HoldSet(()), conflicts=(), **fields):
    return dict(status=status, holds=holds, conflicts=conflicts, **fields)


def _decision(study, *, run_id=None, job_id=None):
    result = study.adjudication
    if run_id is None and len(result.receipts) == 1:
        run_id = result.receipts[0].receipt.run_id
    status = "withheld" if isinstance(result.outcome, domain.Withheld) else "ok"
    return _reply(status, study_id=study.study_id, plan_sha256=study.plan_sha256, scope=result.scope,
                  evidence_id=study.request.evidence_id, holds=result.holds, outcome=result.outcome,
                  conflicts=result.plan.policy.ledger.conflicts, permitted_uses=result.permitted_uses,
                  budget_used=result.budget_used, settlement=result.settlement, run_id=run_id, job_id=job_id,
                  required_evidence=result.required_evidence)


def _variant(receipt):
    execution = receipt.execution
    names = {item.role: item.name for item in execution.dependencies}
    stamp = datetime.fromtimestamp(execution.output.start_utc, timezone.utc)
    return names["PRJ"], names["variant"], stamp.year


class StudyOperations:
    def __init__(self, service: StudyService, root):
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
            except (KeyError, TypeError, UnicodeError):
                return _reply("blocked", remedy="Check the input format and required document fields.")
            except ValueError as error:
                return _reply("blocked", remedy=str(error) or "Check the supplied evidence.")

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

    def pv_inspect(self, project=None, variant=None, **binding):
        domain.require(variant is None, "Use an exported study to inspect a saved variant.")
        packet = self.workspace.inspect(scope=project, **binding)
        issues = packet.batch.diagnostics
        return _reply("blocked" if issues else "ok", scope=packet.scope, evidence_id=packet.evidence_id,
                      facts=packet.batch.facts, remedy="; ".join(issues) or None)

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
        packet = self.workspace.inspect(sources=sources, evidence_id=evidence_id, scope=case_id)
        owners = [item.fact_id for item in packet.batch.facts if item.field == "authorization"]
        domain.require(owners == [authority_id], "cite the packet's exact authorization fact ID")
        return packet

    def _preview(self, plan):
        policy = plan.policy
        remaining = policy.budget - (sum(item.charged for item in plan.baseline.attempts) if plan.baseline else 0)
        domain.require(remaining >= 0, "baseline exceeds the authorized budget")
        self.workspace.save_plan(plan)
        model = plan.candidates[0].model if len(plan.candidates) == 1 else None
        restrictions = policy.holds | (plan.baseline.holds if plan.baseline else domain.HoldSet(()))
        for item in plan.candidates:
            if item.model.feasible:
                restrictions = restrictions | item.model.holds
        return _reply("planned", plan_sha256=plan.plan_sha256, scope=policy.scope, holds=restrictions,
                      required_starts=min(remaining, sum(item.model.feasible for item in plan.candidates)),
                      changes=tuple(asdict(change) for change in policy.changes),
                      model_id=model.model_id if model else None, candidate_ids=policy.allowed_candidates,
                      policy_id=domain.fingerprint("constraint-policy", policy), conflicts=policy.ledger.conflicts,
                      evidence_id=policy.ledger.evidence_id, ledger_id=policy.ledger.ledger_id,
                      required_evidence=policy.required_evidence)

    def _components(self, packet):
        return tuple(self.service.prepare_component(packet.document(kind)) for kind in ("PAN", "OND"))

    def pv_plan_design(self, family, purpose, budget, weather_id=None, load_id=None, **binding):
        domain.require(budget > 0, "one launch is required for a design")
        domain.require(load_id is None, "apply demand to the physical receipt with price")
        packet = self._inputs(**binding)
        if weather_id:
            domain.require(weather_id == domain.fingerprint("weather-series", packet.weather(), packet.site().offset),
                           "weather differs from source packet")
        plan = self.service.plan_design(packet, self._components(packet), purpose=purpose, budget=budget)
        domain.require(plan.candidates[0].model.spec.family == family, "plant family differs from survey")
        return self._preview(plan)

    def pv_plan_revision(self, project, variant, year, changes, budget, baseline_run_id=None, **binding):
        domain.require(baseline_run_id and budget >= 2, "supply a verified parent and budget for parent and child")
        packet = self._inputs(**binding)
        parent_study, archive = self.workspace.study(run_id=baseline_run_id)
        self.service.verify_study(archive, replay=False)
        parent, = [item for item in self.service.get_results(parent_study) if item.run_id == baseline_run_id]
        domain.require((project, variant, year) == _variant(parent), "project, variant or year differs from the receipt")
        self.workspace.restore_execution(parent.execution)
        plan = self.service.plan_revision(packet, self._components(packet), parent=parent, budget=budget)
        domain.require(set(plan.policy.changes) == {domain.AuthorizedChange(**item) for item in changes},
                       "changes differ from the authorized revision")
        return self._preview(plan)

    def pv_plan_comparison(self, candidate_ids, policy_id, budget, **binding):
        packet = self._inputs(**binding)
        plans = tuple(self.workspace.plan(identity) for identity in candidate_ids)
        domain.require(all(plan.policy.ledger.evidence_id == packet.evidence_id for plan in plans),
                       "comparison evidence differs")
        domain.require(domain.fingerprint("constraint-policy", plans[0].policy) == policy_id, "stale comparison policy")
        return self._preview(self.service.plan_comparison(plans, budget=budget))

    def pv_run(self, project, variant, year, evidence_id, request_id, allow_single_launch):
        domain.require(allow_single_launch is True, "explicit single-run approval required")
        target = (project, variant, year)
        key = domain.fingerprint("saved-variant", evidence_id, target)
        study, archive = self.workspace.study(study_id=self.workspace.get("variants", key).decode())
        receipt, = self.service.get_results(study)
        domain.require(study.request.evidence_id == evidence_id and _variant(receipt) == target,
                       "requested variant differs from the saved study")
        self.service.verify_study(archive, replay=False)
        self.workspace.restore_execution(receipt.execution)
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
            execute = self.service.run_variant if unchanged else self.service.execute_plan
            result = execute(plan, plan_sha256=plan_sha256)
            study = self.workspace.store(self.service.export_study(result))
            self.workspace.put("completed", plan_sha256, study.study_id.encode())
        if not unchanged and not plan.baseline and len(study.adjudication.receipts) == 1:
            receipt = study.adjudication.receipts[0].receipt
            key = domain.fingerprint("saved-variant", study.request.evidence_id, _variant(receipt))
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
        return _reply(study_id=study_id, artifact=destination, holds=study.adjudication.holds,
                      conflicts=study.adjudication.plan.policy.ledger.conflicts)

    def pv_verify(self, artifact, mode, **options):
        archive = self.workspace.read(artifact)
        study = self.service.read_archive(archive)
        if mode == "integrity":
            return _reply(study_id=study.study_id, holds=study.adjudication.holds, message="ZIP integrity verified")
        if mode in ("replay", "plan_replay"):
            return self._plan_replay(study, artifact, archive, mode, options)
        self.service.verify_study(archive, replay=False)
        if mode == "reference":
            other = self.workspace.read(options["reference"])
            self.service.verify_study(other, replay=False)
            expected = self.service.get_results(self.service.read_archive(other))
            actual = self.service.get_results(study)
            domain.require(tuple(item.readback for item in actual) == tuple(item.readback for item in expected),
                           "reference interval observations differ")
        return dict(_decision(study), message="Independent evidence audit passed")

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
            self.service.verify_study(archive, replay=True)
            self.workspace.store(archive, index_runs=False)
            self.workspace.put("completed", identity, study.study_id.encode())
        domain.require(self.workspace.get("completed", identity) == study.study_id.encode(), "replay request mismatch")
        return dict(_decision(study, job_id=job), message="Exact hourly replay verified")
