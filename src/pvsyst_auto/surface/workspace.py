"""Workspace-relative sources and content-bound continuations shared by CLI and MCP."""

from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import re
import stat

from .. import domain
from ..service import Document, StudyService
from .schemas import BindSubmission, ReviewSubmission, decode_object


KINDS = {
    ".pan": "PAN", ".ond": "OND", ".pdf": "pdf", ".txt": "text", ".md": "text",
    ".eml": "email", ".json": "json", ".csv": "csv", ".tsv": "csv", ".dxf": "dxf", ".xlsx": "xlsx",
}


def digest(data):
    return sha256(data).hexdigest()


def _write_once(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as output:
            output.write(data)
    except FileExistsError:
        domain.require(path.read_bytes() == data, "workspace reference already bound to different content")


class Workspace:
    def __init__(self, root: Path, service: StudyService):
        domain.require(root.is_dir(), "select a workspace directory")
        self.root = root.resolve(strict=True)
        self.service = service
        self.path(".pvsyst/native", internal=True)
        self._predecessors = {}
        self._restore_trust()

    def path(self, name, *, internal=False):
        domain.require(type(name) is str and name and not PureWindowsPath(name).anchor,
                       "use a workspace-relative reference")
        parts = name.replace("\\", "/").split("/")
        domain.require(internal or parts[0].casefold() != ".pvsyst", "reserved workspace directory")
        path = self.root
        for part in parts:
            domain.require(part and part == part.rstrip(" .") and ":" not in part
                           and not re.search(r'[\x00-\x1f\x7f<>"|?*]', part)
                           and not PureWindowsPath(part).is_reserved(), "invalid workspace reference")
            path /= part
            if path.exists() or path.is_symlink():
                info = path.lstat()
                domain.require(not path.is_symlink() and not getattr(info, "st_file_attributes", 0) & 1024
                               and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                               "linked or special workspace file")
        resolved = path.resolve()
        domain.require(resolved.is_relative_to(self.root), "outside workspace")
        domain.require(internal or not resolved.is_relative_to(self.root / ".pvsyst"), "reserved workspace directory")
        return path

    def read(self, name):
        return self.path(name).read_bytes()

    def submission(self, path, evidence_id):
        content = decode_object(self.read(path))
        if "submission" in content or "evidence_id" in content:
            domain.require(set(content) == {"evidence_id", "submission"} and content["evidence_id"] == evidence_id,
                           "submission envelope evidence_id mismatch")
            return content["submission"]
        return content

    def output(self, name, data):
        domain.require(name.lower().endswith(".zip"), "specify a ZIP destination")
        _write_once(self.path(name), data)

    def state(self, group, identity):
        domain.require(type(identity) is str and re.fullmatch("[0-9a-f]{64}", identity), "expected a SHA-256 identifier")
        return self.path(f".pvsyst/{group}/{identity}", internal=True)

    def put(self, group, identity, data):
        _write_once(self.state(group, identity), data)

    def get(self, group, identity):
        path = self.state(group, identity)
        domain.require(path.is_file(), f"unknown {group} reference in this workspace")
        return path.read_bytes()

    def bind(self, group, identity, **values):
        data = json.dumps(values, separators=(",", ":"), sort_keys=True, default=dict, allow_nan=False)
        self.put(group, identity, data.encode())

    def _documents(self, sources, scope):
        if len(sources) == 1 and sources[0].lower().endswith(".packet.json"):
            content = self.read(sources[0])
            manifest = decode_object(content)
            domain.require(set(manifest) == {"scope", "documents"} and manifest["documents"],
                           "expected packet scope and documents")
            domain.require(scope is None or scope == manifest["scope"], "packet scope mismatch")
            entries = manifest["documents"]
            domain.require(all(isinstance(item, dict) and set(item) == {"path", "kind", "revision"}
                               for item in entries), "each source needs path, kind and revision")
            documents = tuple(Document(self.path(item["path"]).name, item["kind"], item["revision"],
                                       self.read(item["path"])) for item in entries)
            return manifest["scope"], documents, digest(content)
        documents = []
        for name in sources:
            path = self.path(name)
            kind = KINDS.get(path.suffix.casefold())
            domain.require(kind, "use a typed .packet.json for this source format")
            documents.append(Document(path.name, kind, "unversioned", path.read_bytes()))
        return scope or "project", tuple(documents), None

    def _restore_trust(self):
        # Only host-authorized attestations enter this reserved store. Evidence and ZIP
        # records must match an entire stored attestation before they can carry trust.
        folder = self.path(".pvsyst/trusted-reviews", internal=True)
        if folder.is_dir():
            for entry in sorted(folder.iterdir()):
                data = self.get("trusted-reviews", entry.name)
                domain.require(digest(data) == entry.name, "changed host review record")
                fields = decode_object(data)
                fields["reviewed_uses"] = tuple(fields["reviewed_uses"])
                fields["findings"] = tuple(fields["findings"])
                self.service.register_trusted_review(domain.ReviewAttestation(trusted=True, **fields))

    def _save_evidence(self, packet, sources, manifest):
        records = []
        for item in packet.review_records:
            if item["trusted"]:
                records.append(dict(item))
            else:
                records.append(dict(after=item["after"], review=item["review"]))
        self.bind("evidence", packet.evidence_id, sources=sources, scope=packet.scope, manifest=manifest,
                  submission_records=packet.submission_records, review_records=records)

    def _replay_evidence(self, packet, prior):
        submissions = prior["submission_records"]
        pending = iter(prior["review_records"])
        entry = next(pending, None)
        for index in range(len(submissions) + 1):
            if index:
                body = BindSubmission.model_validate(submissions[index - 1]).model_dump(exclude_none=True)
                packet = self.service.bind_inspection(packet, body)
            while entry is not None and entry["after"] == index:
                trusted = entry.get("trusted") is True
                keys = {"after", "review", "trusted", "reviewer_id"} if trusted else {"after", "review"}
                domain.require(set(entry) == keys, "invalid workspace review metadata")
                body = ReviewSubmission.model_validate(entry["review"]).model_dump(exclude_none=True)
                packet = self.service.restore_review(packet, body, reviewer_id=entry.get("reviewer_id"))
                self._predecessors[packet.evidence_id] = packet.parent_evidence_id
                entry = next(pending, None)
        domain.require(entry is None, "stale workspace review history")
        return packet

    def inspect(self, *, sources=None, evidence_id=None, scope=None):
        domain.require((sources is None) != (evidence_id is None), "supply exactly one of sources or evidence_id")
        if evidence_id is not None:
            prior = decode_object(self.get("evidence", evidence_id))
            domain.require(scope is None or scope == prior["scope"], "evidence scope mismatch")
            sources, scope = prior["sources"], prior["scope"]
        sources = tuple(sorted(name.replace("\\", "/") for name in sources))
        scope, documents, manifest = self._documents(sources, scope)
        packet = self.service.inspect(scope, documents)
        if evidence_id is not None:
            domain.require(manifest == prior["manifest"], "stale packet manifest; inspect the original sources again")
            packet = self._replay_evidence(packet, prior)
            domain.require(packet.evidence_id == evidence_id, "stale source evidence")
        self._save_evidence(packet, sources, manifest)
        return packet

    def bind_evidence(self, evidence_id, payload):
        packet = self.service.bind_inspection(self.inspect(evidence_id=evidence_id), payload)
        prior = decode_object(self.get("evidence", evidence_id))
        self._save_evidence(packet, prior["sources"], prior["manifest"])
        return packet

    def review_evidence(self, evidence_id, payload, *, trusted=False, reviewer_id="untrusted-caller"):
        prior = self.inspect(evidence_id=evidence_id)
        packet = self.service.review_inspection(prior, payload, trusted=trusted,
                                                reviewer_id=reviewer_id if trusted else "untrusted-caller")
        if trusted:
            fields = asdict(packet.reviews[-1])
            del fields["trusted"]
            data = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
            self.put("trusted-reviews", digest(data), data)
        self._predecessors[packet.evidence_id] = evidence_id
        source = decode_object(self.get("evidence", evidence_id))
        self._save_evidence(packet, source["sources"], source["manifest"])
        return packet

    @staticmethod
    def _execution_key(evidence_id, authority_id, purpose, budget, parent, candidates):
        return domain.fingerprint("study-approval", evidence_id, authority_id, purpose, budget,
                                  parent.run_id if parent else None, candidates)

    def index_execution(self, study):
        plan = study.adjudication.plan
        policy = plan.policy
        key = self._execution_key(study.request.evidence_id, plan.authority_id, policy.ledger.purpose,
                                  policy.budget, plan.baseline, policy.allowed_candidates)
        self.put("executed", key, study.study_id.encode())

    def prior_study(self, evidence_id, *, authority_id, purpose, budget, parent, candidates):
        evidence_id = self._predecessors.get(evidence_id)
        while evidence_id:
            key = self._execution_key(evidence_id, authority_id, purpose, budget, parent, candidates)
            if self.state("executed", key).exists():
                study, _ = self.study(study_id=self.get("executed", key).decode())
                plan = study.adjudication.plan
                domain.require(study.request.evidence_id == evidence_id and plan.authority_id == authority_id
                               and plan.policy.ledger.purpose == purpose and plan.policy.budget == budget
                               and plan.baseline == parent and plan.policy.allowed_candidates == candidates,
                               "changed prior approval")
                return study
            evidence_id = self._predecessors.get(evidence_id)
        return None

    def promotion_source(self, plan):
        policy = plan.policy
        if policy.ledger.assurance_level != "independently_reviewed":
            return None
        if self.state("promotions", plan.plan_sha256).exists():
            return self.get("promotions", plan.plan_sha256).decode()
        # The prior study can complete after the reviewed preview was saved.
        study = self.prior_study(policy.ledger.evidence_id, authority_id=plan.authority_id,
                                 purpose=policy.ledger.purpose, budget=policy.budget,
                                 parent=plan.baseline, candidates=policy.allowed_candidates)
        if study:
            domain.require(domain.review_lineage_compatible(study.adjudication.plan, plan),
                           "review changed the approved physical request")
            return study.study_id
        return None

    def save_plan(self, plan):
        for candidate in plan.candidates:
            if type(candidate.plan) is domain.NativeExecutionPlan:
                for data in self.service.compiled_inputs(candidate.plan).values():
                    self.put("inputs", digest(data), data)
        self.put("terms", plan.plan_sha256, self.service.commercial_binding(plan))
        self.put("plans", plan.plan_sha256, domain.canonical_bytes(plan))

    def restore_execution(self, execution):
        self.inspect(evidence_id=execution.model.spec.ledger.evidence_id)
        inputs = {item.name: self.get("inputs", item.sha256) for item in execution.dependencies}
        self.service.restore_inputs(execution, inputs)

    def parent(self, run_id):
        _, archive = self.study(run_id=run_id)
        parent = self.service.verified_parent(archive, run_id)
        self.restore_execution(parent.execution)
        return parent

    def plan(self, identity):
        data = self.get("plans", identity)
        plan = domain.decode_value(domain.StudyPlan, decode_object(data), authenticated=self.service.trusted_reviews)
        domain.require(plan.plan_sha256 == identity and domain.canonical_bytes(plan) == data, "stale approval")
        self.inspect(evidence_id=plan.policy.ledger.evidence_id, scope=plan.policy.scope)
        domain.require(self.get("terms", identity) == self.service.commercial_binding(plan),
                       "changed commercial binding; preview the study again")
        if plan.baseline:
            domain.require(self.parent(plan.baseline.run_id) == plan.baseline, "verified parent lineage changed")
        for candidate in plan.candidates:
            if type(candidate.plan) is domain.NativeExecutionPlan:
                inputs = {item.name: self.get("inputs", item.sha256) for item in candidate.plan.dependencies}
                self.service.restore_inputs(candidate.plan, inputs)
        return plan

    def store(self, archive, *, index_runs=True):
        study = self.service.read_archive(archive)
        self.put("studies", study.study_id, archive)
        if index_runs:
            for binding in study.adjudication.receipts:
                self.put("runs", binding.receipt.run_id, study.study_id.encode())
        return study

    def study(self, *, study_id=None, run_id=None):
        if run_id:
            study_id = self.get("runs", run_id).decode()
        archive = self.get("studies", study_id)
        study = self.service.read_archive(archive)
        domain.require(study.study_id == study_id, "changed study binding")
        if run_id:
            domain.require(any(item.run_id == run_id for item in self.service.get_results(study)),
                           "changed run binding")
        return study, archive
