"""Build a local, checksummed handover archive from a completed high-level run."""
from __future__ import annotations

from contextlib import nullcontext
from pvsyst_auto.contracts.evidence import describe_run
from pvsyst_auto.project._workspace_layout import NATIVE_FOLDERS, inspect_layout
import hashlib
import os
from zipfile import ZIP_DEFLATED, ZipFile

from ._handover_constraints import compact_decision
from ._handover_documents import comparison_documents, encode, engineering_documents, safe_evidence
from ._shard_delivery import build_shard_delivery_documents
from ._handover_files import AssetChanged, Workspace, delivery_filename
from ._handover_inputs import Inventory, collect_run, collect_shards
from ._handover_scope import add_handover_scope, eligible_greenfield, verify_scope
from ._owner_settlement import contractual_manifest, settlement_export


GREENFIELD_PACKAGE_FLAGS = {"package_kind": "greenfield_engineering_delivery", "replay_cli_supported": False}


def from_receipt(store, workspace, record, filename, dry_run):
    import json
    from ._run_receipt import paths_by_role

    receipt = record['receipt']
    paths = paths_by_role(receipt)
    _, data = workspace.scan(paths['manifest'], keep_bytes=True)
    result = json.loads(data)
    result.update(working_project=receipt['project'], working_variant=receipt['variant'],
                  design_digest=receipt['design_digest'], _bound_assets=receipt['files'])
    return build_delivery(store, result=result, spec=record['effective_request'], filename=filename, dry_run=dry_run)


def _manifest(inventory, identity, external, context, result, members):
    missing = inventory.missing_required()
    return {
        "schema": "pvsyst.engineering_delivery.v1",
        **GREENFIELD_PACKAGE_FLAGS,
        "design_identity": identity,
        "run_status": result.get("status"),
        "native_consumption_verified": result.get("native_consumption_verified") is True,
        "evidence_status": describe_run({**result, "delivery": {"artifact": True, "package_complete": not missing}}),
        "coverage_state": "partial" if missing else "complete",
        "package_complete": not missing,
        "self_contained_native_replay": False,
        "engineering_approval": "not_assessed",
        "external_device_references": safe_evidence(external),
        "native_csv_context": context,
        "coverage": inventory.coverage,
        "missing_required": missing,
        "files": members,
        "checksum_file": "SHA256SUMS",
        "checksum_scope": "All files except SHA256SUMS; directory entries are excluded. The archive SHA-256 covers the ZIP.",
    }


def settlement_inventory(manifest):
    check = manifest.get('physical_checks', {}).get('owner_settlement_check')
    sums = {entry['relative']: entry['sha256'] for entry in manifest['files']}
    return contractual_manifest(check, sums)


def _write_archive(workspace, inventory, parent, directory, name, documents, manifest):
    manifest.update(settlement_inventory(manifest))
    assets = [snap for snap, archive in inventory.snapshots.values() if archive]
    with workspace.staging(parent, directory) as (stage, stream):
        with ZipFile(stream, "w", compression=ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            for folder in NATIVE_FOLDERS:
                if not any(snap.relative.casefold().startswith(folder.casefold() + "/") for snap in assets):
                    archive.writestr(folder + "/", b"")
            for snap in sorted(assets, key=lambda item: item.relative.casefold()):
                with archive.open(snap.relative, "w", force_zip64=snap.size >= 2**31) as member:
                    if inventory.stream(snap, member) != inventory.delivered[snap.relative]:
                        raise AssetChanged(f"Delivered asset changed: {snap.relative}")
            sums = {entry["relative"]: entry["sha256"] for entry in manifest["files"]}
            for member, data in sorted(documents.items()):
                if sums.get(member) != hashlib.sha256(data).hexdigest():
                    raise AssetChanged("Generated document differs from the handover inventory")
                archive.writestr(member, data)
            manifest_bytes = encode(manifest)
            archive.writestr("manifest.json", manifest_bytes)
            sums["manifest.json"] = hashlib.sha256(manifest_bytes).hexdigest()
            checksums = "".join(f"{sha}  {member}\n" for member, sha in sorted(sums.items()))
            archive.writestr("SHA256SUMS", checksums.encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        hasher = hashlib.sha256()
        while chunk := stream.read(65536):
            hasher.update(chunk)
        checksum = hasher.hexdigest()
        size = os.fstat(stream.fileno()).st_size
        stream.close()
        # Revalidate both archived files and the inputs used to generate projections.
        for snap, _ in inventory.snapshots.values():
            workspace.scan(snap.relative, expected=snap)
        workspace.publish(parent, directory, stage, name)
    return checksum, size


def _collect(inventory, result, spec):
    if "sharding_summary" not in result:
        identity, external, context, sidecars, blocks = collect_run(inventory, result, spec)
        return identity, external, context, engineering_documents(inventory, identity, result, spec, blocks, sidecars), None
    project, rows = collect_shards(inventory, result, spec)
    identities = [item[0] for item in rows]
    design_digest = None
    if all(item["design_digest"] for item in identities):
        design_digest = hashlib.sha256(encode(sorted(identities, key=lambda item: item["project"].casefold()))).hexdigest()
    identity = {"kind": "sharded_design", "project": project, "variant": None,
                "design_digest": design_digest, "digest_basis": "ordered_child_design_identities_v1", "shards": identities}
    external, contexts = [], {}
    docs = engineering_documents(inventory, identity, result, spec, [], {})
    for child, run, references, context, sidecars, blocks in rows:
        project_name = child["project"]
        external.extend({**entry, "project": project_name} for entry in references)
        if run is not None:
            contexts[project_name] = context
            docs.update(engineering_documents(inventory, identity, run, {}, blocks, sidecars,
                                              prefix=f"shards/{project_name}/"))
    index, shard_docs = build_shard_delivery_documents(project, result, spec, rows, inventory)
    docs.update(shard_docs)
    return identity, external, contexts, docs, index


def build_delivery(store, *, result: dict, spec: dict, filename: str, dry_run: bool = False,
                   comparison: dict | None = None) -> dict:
    """Package explicit result artifacts, saved model dependencies and scoped evidence.

    Missing mandatory assets produce a marked partial archive. A conflicting digest,
    unsafe locator, source mutation or existing destination blocks publication.
    Dry runs return the same read-only inventory without staging a ZIP.
    """
    if not isinstance(result, dict) or not isinstance(spec, dict) or (comparison is not None and not isinstance(comparison, dict)):
        raise TypeError("result, spec and the optional comparison must be dictionaries")
    if type(dry_run) is not bool:
        raise TypeError("dry_run must be a boolean")
    filename = delivery_filename(filename, ".zip")
    output = f"Results/{filename}"
    response = {**GREENFIELD_PACKAGE_FLAGS, "status": "blocked", "dry_run": dry_run, "artifact": None, "planned_artifact": output,
                "package_complete": False, "contractual_complete": False, "issues": []}
    if (result.get("dry_run") is True or result.get("status") not in ("completed", "needs_review")
            or (result.get("stage") or result.get("phase")) not in (None, "completed")):
        response["issues"].append("A completed high-level execution result is required")
        return response
    workspace = Workspace(store.workspace)
    inventory = Inventory(workspace)
    try:
        with (getattr(store, "lock", nullcontext()), workspace.directory("Results") as (parent, directory),
              settlement_export(workspace.root) as bind_pricing):
            inspect_layout(workspace.root)
            workspace.require_new(parent, directory, filename)
            bind_pricing(result, spec)
            identity, external, context, docs, shard_index = _collect(inventory, result, spec)
            if bound := result.get('_bound_assets'):
                expected = {item['relative']: item['sha256'] for item in bound}
                if any(expected.get(snap.relative) != snap.sha256 for snap, _ in inventory.snapshots.values()):
                    raise AssetChanged('Standalone inventory differs from the original run')
                for item in bound:
                    if item['role'] == 'manifest':
                        inventory.add('run_manifest', 'Results', item['relative'].split('/')[-1], '.json',
                                      expected=item['sha256'], archive=False)
            docs.update(comparison_documents(inventory, identity, comparison))
            handover_scope = None
            if eligible_greenfield(identity, result, spec):
                handover_scope = add_handover_scope(inventory, identity, result, spec, context, docs)
                verify_scope(inventory, handover_scope, docs)
            members = [{"relative": snap.relative, "sha256": checksum, "bytes": size}
                       for snap, archived in inventory.snapshots.values() if archived
                       for checksum, size in (inventory.delivered[snap.relative],)]
            members.extend({"relative": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                           for path, data in docs.items())
            members.sort(key=lambda entry: entry["relative"].casefold())
            for entry in members:
                if any(part in ("", ".", "..") or ":" in part or "\\" in part for part in entry["relative"].split("/")):
                    raise ValueError("Delivery produced an unsafe archive member")
            if len({entry["relative"].casefold() for entry in members}) != len(members):
                raise ValueError("Case-insensitive archive member collision")
            manifest = _manifest(inventory, identity, external, context, result, members)
            if handover_scope is not None:
                manifest["handover_scope"] = handover_scope
                manifest.update(compact_decision(handover_scope))
            if shard_index is not None:
                manifest["shard_index"] = shard_index.to_dict()
            if dry_run:
                manifest.update(settlement_inventory(manifest))
                encode(manifest)
                for snap, _ in inventory.snapshots.values():
                    workspace.scan(snap.relative, expected=snap)
                workspace.require_new(parent, directory, filename)
                return {**response, **manifest, "status": "planned" if manifest["package_complete"] else "partial_plan"}
            checksum, size = _write_archive(workspace, inventory, parent, directory, filename, docs, manifest)
            return {**response, **manifest, "status": "created" if manifest["package_complete"] else "partial",
                    "artifact": output, "sha256": checksum, "bytes": size}
    except ValueError as exc:
        response["issues"].append(str(exc))
    except FileExistsError:
        response["issues"].append("The Results delivery filename already exists")
    except OSError as exc:
        # System exceptions may include absolute workspace or device paths.
        response["issues"].append(f"A confined delivery file operation failed ({type(exc).__name__}, errno={exc.errno})")
    return {**response, "coverage": inventory.coverage}
