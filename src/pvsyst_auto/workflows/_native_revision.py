"""Explicit native-only handover of a completed fixed-grid revision."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
import csv
import hashlib
import os
from pathlib import Path
import uuid
from zipfile import BadZipFile

from pvsyst_auto.project._workspace_layout import inspect_layout
from pvsyst_auto.project.variants import VariantStore

from ._handover_documents import encode
from ._handover_files import Workspace, delivery_filename, signature
from ._handover_inputs import Inventory, mapping
from ._handover_constraints import compact_decision
from ._handover_scope import add_handover_scope as _add_scope, verify_scope
from ._native_revision_inputs import bind_outputs, read_run, verify_run
from .engineering_delivery import _write_archive


FLAGS = {
    "schema": "pvsyst.native_revision_handover.v1",
    "package_kind": "native_revision_handover",
    "replay_cli_supported": False,
    "self_contained_native_replay": False,
    "engineering_approval": "not_assessed",
}


def _documents(inventory, identity, result, context):
    instructions = (
        "# Native PVsyst revision handover\n\n"
        f"Verify SHA256SUMS, extract into an empty workspace and open Projects/{identity['project']} "
        f"in PVsyst (CLI version {result['cli_version']}). Select {identity['variant']} for "
        f"simulation year {identity['year']}. Use the included Models SFI unchanged.\n\n"
        "For a checked native rerun, pass the Results ZIP as replay_zip to pvsyst_run_simulation, "
        "then add a fresh csv_name. This is not a replay.json revision bundle. Only archive copies of absolute native weather "
        "source references may be shortened to filenames. The original run manifest and raw "
        "weather source are not included. See manifest.json for the original hashes and changes.\n\n"
        f"Recorded run status: {result['status']}. Review engineering/handover_scope.json before use. "
        "Neither engineering approval nor owner acceptance has been assessed.\n"
    )
    documents = {"README.md": instructions.encode("utf-8")}
    inventory.document("instructions", "README.md")
    summary = _add_scope(inventory, identity, result, mapping(result.get("parameters")), context, documents)
    verify_scope(inventory, summary, documents)
    if inventory.missing_required():
        raise ValueError("Incomplete handover inventory")
    if summary.get("recommendation_withheld"):
        documents["README.md"] += (b"\nPhysical review required. Recommendation, quotation and construction are withheld. "
                                   b"Sensitivity-only results are not for construction. See engineering/handover_scope.json.\n")
    return documents, summary


def _members(inventory, documents):
    entries = []
    for snap, archived in inventory.snapshots.values():
        if not archived:
            continue
        checksum, size = inventory.delivered[snap.relative]
        projected = snap.relative in inventory.projections
        entries.append({"relative": snap.relative, "sha256": checksum, "bytes": size,
                        "original_sha256": snap.sha256, "original_bytes": snap.size,
                        "transformation": "absolute_weather_NomFSource_basename" if projected else "unchanged"})
    for relative, data in documents.items():
        if relative not in ("README.md", "engineering/handover_scope.json", "engineering/monthly_ac.csv",
                            "engineering/hourly_ac.csv", "engineering/owner_settlement.csv", "engineering/design_basis.json",
                            "engineering/owner_settlement_monthly.csv", "engineering/owner_settlement_annual.csv"):
            raise ValueError("Unexpected handover document")
        entries.append({"relative": relative, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                        "original_sha256": None, "transformation": "generated"})
    if len({entry["relative"].casefold() for entry in entries}) != len(entries):
        raise ValueError("Ambiguous archive members")
    return sorted(entries, key=lambda item: item["relative"].casefold())


def _revalidate(inventory, handles, project):
    workspace = inventory.workspace
    directories = {}
    for snap, _ in inventory.snapshots.values():
        folder, name = snap.relative.rsplit("/", 1)
        if folder not in directories:
            with workspace.directory(folder) as (parent, directory):
                directories[folder] = os.listdir(parent if directory is None else directory)
        if [item for item in directories[folder] if item.casefold() == name.casefold()] != [name]:
            raise ValueError("Missing, renamed or ambiguous input")
        stream = handles.enter_context(workspace.read(snap.relative))
        if signature(os.fstat(stream.fileno())) != snap.stamp:
            raise ValueError("Input replaced before publication")
        workspace.scan(snap.relative, expected=snap)
    for name in directories["Projects"]:
        if (VariantStore._belongs_to_project(Path(name), project)
                and ("Projects/" + name).casefold() not in inventory.snapshots):
            raise ValueError("Working set changed during handover")


@contextmanager
def _owned_stage(parent, directory):
    """Clean up our staging file only, never an input substituted under its name."""
    stage = f".delivery-{uuid.uuid4().hex}.tmp"
    target = parent / stage if directory is None else stage
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(target, flags, 0o600, dir_fd=directory)
    original = os.fstat(descriptor)
    try:
        with os.fdopen(descriptor, "w+b") as stream:
            yield stage, stream
    finally:
        try:
            current = os.stat(target, dir_fd=directory, follow_symlinks=False)
            if os.path.samestat(original, current):
                os.unlink(target, dir_fd=directory)
        except FileNotFoundError:
            pass


class _PendingArchive:
    """Keep final publication outside the writer until its staged digest is checked."""

    def __init__(self, workspace, stage, stream):
        self.scan = workspace.scan
        self.stage = stage
        self.stream = stream
        self.identity = signature(os.fstat(stream.fileno()))[:2]

    def staging(self, parent, directory):
        return nullcontext((self.stage, self.stream))

    def publish(self, parent, directory, stage, name):
        if stage != self.stage or not self.stream.closed:
            raise ValueError("Incomplete staged archive")


def _publish(workspace, inventory, parent, directory, name, documents, manifest):
    with _owned_stage(parent, directory) as (stage, stream):
        pending = _PendingArchive(workspace, stage, stream)
        checksum, size = _write_archive(pending, inventory, parent, directory, name, documents, manifest)
        with ExitStack() as handles:
            _revalidate(inventory, handles, manifest["project"])
            staged, _ = workspace.scan("Results/" + stage)
            if staged.stamp[:2] != pending.identity or (staged.sha256, staged.size) != (checksum, size):
                raise ValueError("Staged archive changed")
            workspace.publish(parent, directory, stage, name)
    return checksum, size


def export_native_revision(store, *, manifest_name, output_name, dry_run, load_run):
    response = {**FLAGS, "status": "blocked", "dry_run": dry_run, "artifact": None, "issues": [],
                "native_consumption_verified": False, "package_complete": False, "missing_required": []}
    inventory = None
    issue = "Use strict booleans and plain Results .json and new .zip filenames"
    try:
        if type(dry_run) is not bool:
            raise ValueError("Invalid dry_run")
        delivery_filename(manifest_name, ".json")
        delivery_filename(output_name, ".zip")
        workspace = Workspace(store.workspace)
        inventory = Inventory(workspace)
        response["planned_artifact"] = "Results/" + output_name
        with workspace.directory("Results") as (parent, directory):
            inspect_layout(workspace.root)
            workspace.require_new(parent, directory, output_name)
            issue = "Require one completed, verified engineering revision with a bound native year and local dependencies"
            run, identity = read_run(inventory, manifest_name)
            issue = "Verify the recorded SFI, PDF and complete hourly CSV, including project, variant, weather and year"
            context, definition = bind_outputs(inventory, run, identity)
            issue = ("Check the saved fixed-grid inputs, all working variants, workspace PAN/OND, SIT/MET and unique "
                     "weather NomFSource; unbound dependencies, scenes and loads are unsupported")
            result = verify_run(store, inventory, manifest_name, run, identity, load_run)
            issue = "The handover scope or bound document inventory could not be verified"
            documents, scope = _documents(inventory, identity, result, context)
            manifest = {
                **FLAGS, **identity, "source_manifest": manifest_name, "cli_version": result["cli_version"],
                "requested_year": result["year"], "run_status": result["status"],
                "review_required": "needs_review" in (result["status"], result["input_handoff"]["status"]),
                **compact_decision(scope),
                "native_consumption_verified": True, "package_complete": True, "missing_required": [],
                "native_csv_context": context, "output_definition": definition,
                "handover_scope": scope, "coverage": inventory.coverage,
                "files": _members(inventory, documents), "checksum_file": "SHA256SUMS",
                "checksum_scope": "All files including manifest.json except SHA256SUMS; directory entries excluded.",
            }
            issue = "A bound file changed or the archive could not be published exclusively; verify files and retry"
            if dry_run:
                encode(manifest)
                with ExitStack() as handles:
                    _revalidate(inventory, handles, identity["project"])
                    workspace.require_new(parent, directory, output_name)
                return {**response, **manifest, "status": "ready"}
            checksum, size = _publish(workspace, inventory, parent, directory, output_name, documents, manifest)
            return {**response, **manifest, "status": "created", "artifact": response["planned_artifact"],
                    "sha256": checksum, "bytes": size}
    except FileExistsError:
        issue = "Delivery already exists; choose a new Results .zip filename"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, StopIteration, RuntimeError,
            ArithmeticError, csv.Error, BadZipFile, ImportError):
        if inventory is not None:
            response["missing_required"] = [entry["role"] for entry in inventory.missing_required()]
    response["issues"].append(issue)
    return response
