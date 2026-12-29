"""Workspace-relative sources and content-bound continuations shared by CLI and MCP."""

from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import re
import stat

from .. import domain
from ..service import Document, StudyService
from .schemas import decode_object


KINDS = {".pan": "PAN", ".ond": "OND", ".pdf": "pdf", ".txt": "text", ".csv": "csv", ".tsv": "csv", ".dxf": "dxf"}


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

    def path(self, name, *, internal=False):
        domain.require(type(name) is str and name and not PureWindowsPath(name).anchor,
                       "use a workspace-relative reference")
        parts = name.replace("\\", "/").split("/")
        domain.require(internal or parts[0].casefold() != ".pvsyst", "reserved workspace directory")
        path = self.root
        for part in parts:
            domain.require(part and part == part.rstrip(" .") and ":" not in part
                           and not PureWindowsPath(part).is_reserved(), "invalid workspace reference")
            path /= part
            if path.exists() or path.is_symlink():
                info = path.lstat()
                domain.require(not path.is_symlink() and not getattr(info, "st_file_attributes", 0) & 1024
                               and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                               "linked or special workspace file")
        domain.require(path.resolve().is_relative_to(self.root), "outside workspace")
        return path

    def read(self, name):
        return self.path(name).read_bytes()

    def output(self, name, data):
        domain.require(name.lower().endswith(".zip"), "specify a ZIP destination")
        _write_once(self.path(name), data)

    def state(self, group, identity):
        domain.require(re.fullmatch("[0-9a-f]{64}", identity), "expected a SHA-256 identifier")
        return self.path(f".pvsyst/{group}/{identity}", internal=True)

    def put(self, group, identity, data):
        _write_once(self.state(group, identity), data)

    def get(self, group, identity):
        path = self.state(group, identity)
        domain.require(path.is_file(), f"unknown {group} reference in this workspace")
        return path.read_bytes()

    def bind(self, group, identity, **values):
        self.put(group, identity, json.dumps(values, separators=(",", ":"), sort_keys=True).encode())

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

    def inspect(self, *, sources=None, evidence_id=None, scope=None):
        domain.require((sources is None) != (evidence_id is None), "supply exactly one of sources or evidence_id")
        if evidence_id is not None:
            prior = decode_object(self.get("evidence", evidence_id))
            domain.require(scope is None or scope == prior["scope"], "evidence scope mismatch")
            sources, scope = prior["sources"], prior["scope"]
        sources = tuple(sorted(name.replace("\\", "/") for name in sources))
        scope, documents, manifest = self._documents(sources, scope)
        domain.require(len({item.name.casefold() for item in documents}) == len(documents),
                       "duplicate document basename; supply unambiguous originals")
        if evidence_id is not None:
            domain.require(manifest == prior["manifest"], "stale packet manifest; inspect the original sources again")
        packet = self.service.inspect(scope, documents, evidence_id=evidence_id)
        self.bind("evidence", packet.evidence_id, sources=sources, scope=scope, manifest=manifest)
        return packet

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
        plan = domain.decode_value(domain.StudyPlan, json.loads(data))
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
