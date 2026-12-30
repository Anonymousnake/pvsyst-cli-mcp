"""Canonical handover documents. The sealed study is the only recovery root."""

from bisect import bisect_left
from decimal import Decimal
from hashlib import sha256
import re
import unicodedata

from ..domain import Asset, NativeReceipt, StudyArtifact, canonical_bytes, encode_record, require
from ..domain.values import logical_name_key
from .render import render_csv, render_views
from .views import ReportViews, build_views


STUDY = "evidence/study.json"
_UNSAFE_ASCII = re.compile(r'[\x00-\x1f\x7f<>"|?*]')
_DEVICE = re.compile(r"(?:aux|con|conin\$|conout\$|nul|prn|(?:com|lpt)[0-9¹²³])", re.I)


def _member_key(name: str) -> str:
    require(type(name) is str and len(name.encode("utf-8")) <= 65535, "unsafe member name")
    key = logical_name_key(name)
    require(not _UNSAFE_ASCII.search(name), "unsafe member character")
    if not name.isascii():
        require(not any(unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") for char in name),
                "unsafe member character")
    for part in name.split("/"):
        stem = part.partition(".")[0].rstrip()
        require(not _DEVICE.fullmatch(stem) and len(part.encode("utf-16-le")) <= 510,
                "unsafe member component")
    return key


def check_names(names) -> None:
    keys = sorted(_member_key(name) for name in names)
    require(len(keys) == len(set(keys)), "duplicate handover member")
    for key in keys:
        prefix = key + "/"
        index = bisect_left(keys, prefix)
        require(index == len(keys) or not keys[index].startswith(prefix), "handover file shadows directory")


def _check_assets(artifact: StudyArtifact, views: ReportViews) -> None:
    runs = {run.run_id: run.receipt for run in views.runs}
    require(len(runs) == len(views.runs), "duplicate handover run")
    sources = {source.sha256 for source in views.evidence.sources}
    for receipt in runs.values():
        sources.update(source.sha256 for source in receipt.execution.model.spec.ledger.sources)
    native = {run_id: {} for run_id in runs}
    restricted = {dep.sha256 for receipt in runs.values() for dep in receipt.execution.dependencies
                  if not dep.redistributable}
    for asset in artifact.assets:
        require(asset.sha256 not in restricted, "restricted redistribution: remove the dependency")
        if asset.name.startswith("evidence/"):
            require(asset.role in ("evidence", "report", "settlement"), "wrong evidence role")
            if asset.role == "evidence":
                sources.discard(asset.sha256)
            continue
        parts = asset.name.split("/", 3)
        require(len(parts) == 4 and parts[0] == "runs" and parts[1] in runs and parts[2] == "native",
                "unbound asset: use evidence/ or a recorded run's native/ directory")
        require(asset.role in ("native", "report"), "wrong native asset role")
        native[parts[1]][parts[3]] = asset
    for run_id, receipt in runs.items():
        _check_native(receipt, native[run_id])
    require(not sources, "missing evidence: include the original ledger sources")


def _check_native(receipt: NativeReceipt, members: dict[str, Asset]) -> None:
    names = {logical_name_key(name) for name in members}
    for dependency in receipt.execution.dependencies:
        if not dependency.redistributable:
            require(logical_name_key(dependency.name) not in names, "restricted native dependency name")
            continue
        asset = members.get(dependency.name)
        require(asset is not None, "missing native dependency: include each redistributable input per run")
        require(asset.role == "native" and asset.sha256 == dependency.sha256, "native dependency mismatch")
    require(any(asset.role == "native" and asset.sha256 == receipt.result_sha256 for asset in members.values()),
            "missing native result: include each recorded run's output")


def _projection(views: ReportViews) -> dict:
    decision = views.decision
    return {
        "schema_version": 1, "study_id": decision.study_id, "plan_sha256": decision.plan_sha256,
        "evidence_id": views.evidence.evidence_id, "scope": decision.scope, "purpose": decision.purpose,
        **decision.metrics(), **decision.disclosure(), "required_evidence": decision.required_evidence,
        "outcome": decision.outcome, "holds": decision.holds, "study": STUDY,
        "candidates": [dict(candidate_id=item.candidate_id, model_id=item.model_id, feasible=item.feasible,
                            run_id=item.run_id, holds=item.holds) for item in views.candidates],
        "runs": [dict(candidate_id=run.candidate_id, run_id=run.run_id, grid_kwh=run.grid_kwh,
                      grid_delta_kwh=run.grid_delta_kwh, settlement=run.settlement,
                      amount_delta_minor=run.amount_delta_minor, incremental_npv_delta_minor=run.incremental_npv_delta_minor,
                      holds=run.receipt.holds, loss_totals=run.receipt.readback.loss_totals,
                      receipt=f"runs/{run.run_id}/receipt.json") for run in views.runs],
    }


def _projection_bytes(value) -> bytes:
    """Extend canonical domain JSON with ordered report rows and exact decimal totals."""
    if isinstance(value, Decimal):
        require(value.is_finite(), "non-finite reported quantity")
        return str(value).encode("ascii")
    if isinstance(value, dict):
        items = (canonical_bytes(key) + b":" + _projection_bytes(value[key]) for key in sorted(value))
        return b"{" + b",".join(items) + b"}"
    if isinstance(value, list):
        return b"[" + b",".join(map(_projection_bytes, value)) + b"]"
    return canonical_bytes(value)


def documents(artifact: StudyArtifact) -> dict[str, bytes]:
    views = build_views(artifact)
    _check_assets(artifact, views)
    projection = _projection(views)
    members = {
        STUDY: encode_record(artifact),
        "decision.json": _projection_bytes({**projection, "adjudication": artifact.adjudication}),
        "decision.md": render_views(views).encode("utf-8"),
        "decision.csv": render_csv(views),
    }
    for run in views.runs:
        members[f"runs/{run.run_id}/receipt.json"] = encode_record(run.receipt)
    digests = {asset.name: asset.sha256 for asset in artifact.assets}
    check_names((*members, "package.json", "SHA256SUMS", *digests))
    digests.update((name, sha256(data).hexdigest()) for name, data in members.items())
    members["package.json"] = _projection_bytes({**projection, "files": digests})
    digests["package.json"] = sha256(members["package.json"]).hexdigest()
    members["SHA256SUMS"] = "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())).encode()
    return members


def build_manifest(artifact: StudyArtifact) -> bytes:
    return documents(artifact)["package.json"]
