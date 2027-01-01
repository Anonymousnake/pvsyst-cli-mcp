"""Canonical handover documents. The sealed study is the only recovery root."""

from bisect import bisect_left
from hashlib import sha256
import json
import re
import unicodedata

from .. import domain
from ..domain import Asset, NativeReceipt, StudyArtifact, encode_record, require
from ..domain.values import logical_name_key
from .render import render_csv, render_report
from .views import build_views, specific_yield_from_energy


STUDY = "study.json"
RUN = "evidence/run.json"
DESIGN = "evidence/design.json"
_DIGEST = re.compile("[0-9a-fA-F]{64}")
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


def _runs(artifact):
    decision = artifact.adjudication
    receipts = [binding.receipt for binding in decision.receipts]
    if decision.plan.baseline:
        receipts.append(decision.plan.baseline)
    runs = {receipt.run_id: receipt for receipt in receipts}
    require(len(runs) == len(receipts), "duplicate handover run")
    return runs


def asset_paths(artifact):
    """Keep sealed logical identifiers internal and use stable directory numbers in the ZIP."""
    directories = {key: f"{index:02d}" for index, key in enumerate(_runs(artifact), 1)}
    paths = {}
    check_names(asset.name for asset in artifact.assets)
    for index, asset in enumerate(artifact.assets, 1):
        name = asset.name
        if name.startswith("runs/"):
            parts = name.split("/", 2)
            require(len(parts) == 3 and parts[1] in directories, "unbound run asset")
            name = f"runs/{directories[parts[1]]}/{parts[2]}"
        paths[asset.name] = _DIGEST.sub(f"asset-{index:04d}", name)
    check_names(paths.values())
    return paths


def _check_assets(artifact: StudyArtifact, runs) -> None:
    sources = {source.sha256 for source in artifact.adjudication.plan.policy.ledger.sources}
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


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2).encode("utf-8")


def _unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "duplicate report input")
    return fields


def _report_inputs(artifact, assets):
    """Use only metadata identified by the sealed inventory."""
    inputs = {}
    for asset in artifact.assets:
        if asset.name not in (DESIGN, RUN):
            continue
        require(assets is not None and asset.name in assets, "missing report input")
        data = assets[asset.name]
        require(sha256(data).hexdigest() == asset.sha256, "changed report input")
        inputs[asset.name] = json.loads(data, object_pairs_hook=_unique_fields)
    return inputs


def _report_views(artifact, assets):
    inputs = _report_inputs(artifact, assets)
    if not inputs:
        return build_views(artifact)
    provenance = ()
    unverified = ()
    if DESIGN in inputs:
        data = inputs[DESIGN]
        require(type(data) is list and len(data) == 4 and data[:3] == ["pvsyst_auto", "direct-input", "design"],
                "invalid direct design evidence")
        spec = data[3]
        require(type(spec) is dict, "invalid design record")
        detailed = spec.get("type") == "DetailedDesignSpec"
        design = domain.decode_value(domain.DetailedDesignSpec if detailed else domain.DirectDesignSpec, spec)
        provenance = design.provenance
        unverified = design.unverified_items
    run = inputs.get(RUN, {})
    require(type(run) is dict, "invalid run evidence")
    if run.get("provenance"):
        origins = run["provenance"]
        if isinstance(origins, dict):
            origins = [item for group in origins.values() for item in group]
        provenance = tuple(domain.InputProvenance(**item) for item in origins)
    views = build_views(artifact, study_id=run.get("study_id", "study"), provenance=provenance,
                        warnings=tuple(run.get("warnings", ())),
                        unverified_items=(*unverified, *run.get("unverified_items", ())),
                        economics=run.get("economics"))
    if run:
        row, = views["runs"]
        require(run["run_id"] == row["candidate_id"], "run identity mismatch")
        observed = run.get("diagnostics") or {}
        require(observed.get("grid_kwh", row["grid_kwh"]) == row["grid_kwh"], "grid energy mismatch")
        row["name"] = run.get("name") or row["candidate_id"]
        row["findings"] = observed.get("findings", ())
        row["dc_kwp"] = run.get("dc_kwp", row["dc_kwp"])
        row["ac_kw"] = run.get("ac_kw")
        row["useful_yield_kwh"] = observed.get("useful_yield_kwh", row.get("useful_yield_kwh"))
        row["specific_yield"] = observed.get("specific_yield")
        if row["specific_yield"] is None:
            row["specific_yield"] = specific_yield_from_energy(row)
        row["pr"] = observed.get("pr", row["pr"])
    return views


def documents(artifact: StudyArtifact, *, assets=None) -> dict[str, bytes]:
    views = _report_views(artifact, assets)
    runs = _runs(artifact)
    paths = asset_paths(artifact)
    _check_assets(artifact, runs)
    inputs = {key: views[key] for key in ("provenance", "unverified_items", "warnings")}
    members = {
        STUDY: encode_record(artifact),
        "report.md": render_report(views).encode("utf-8"),
        "summary.csv": render_csv(views),
        "monthly.csv": render_csv(views, table="monthly"),
        "assumptions.json": _json(inputs),
    }
    if any(row["cashflows"] for row in views["runs"]):
        members["cashflow.csv"] = render_csv(views, table="cashflow")
    for index, receipt in enumerate(runs.values(), 1):
        members[f"runs/{index:02d}/receipt.json"] = encode_record(receipt)
    digests = {paths[asset.name]: asset.sha256 for asset in artifact.assets}
    check_names((*members, "manifest.json", *digests))
    digests.update((name, sha256(data).hexdigest()) for name, data in members.items())
    members["manifest.json"] = _json(dict(schema_version=2, files=digests))
    return members


def build_manifest(artifact: StudyArtifact, *, assets=None) -> bytes:
    return documents(artifact, assets=assets)["manifest.json"]
