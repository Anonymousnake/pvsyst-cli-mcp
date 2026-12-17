"""Resolve, bind and verify the component references owned by house subarrays."""
from __future__ import annotations

import re

from pvsyst_auto.contracts.house_assets import (
    HOUSE_ASSET_MANIFEST_VERSION, HouseAssetInventory, HouseComponentAsset, normalize_asset_key,
)
from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.pvobject import objects
from pvsyst_auto.results import fingerprint


FIELDS = {"PAN": "PVModule", "OND": "GInverter"}
LEGACY_WARNING = "Historical house run lacks fingerprints for all component references; retrospective evidence is incomplete."


def component_references(model):
    """Return distinct references in subarray encounter order, with zero-based positions."""
    refs = {}
    for index, block in enumerate(block for block in model if block.object_type == "pvSubArray"):
        for kind, field in FIELDS.items():
            name = safe_filename(block.one(field)[1], "." + kind)
            key = normalize_asset_key(kind, name)[:2]
            refs.setdefault(key, (name, []))[1].append(index)
    if not refs:
        raise ValueError("House variant does not identify any component references")
    return refs


def model_references(data):
    return component_references(objects(data.decode("utf-8-sig")))


def _candidate(components, kind, name, library, folders):
    path = components._path(kind, name, library)
    if path.parent not in folders:
        try:
            children = path.parent.iterdir()
            by_name = {}
            for entry in children:
                by_name.setdefault(entry.name.casefold(), []).append(entry.name)
        except FileNotFoundError:
            by_name = {}
        folders[path.parent] = by_name
    names = folders[path.parent].get(name.casefold(), ())
    if len(names) > 1:
        raise ValueError(f"Ambiguous case-insensitive {kind} component: {name}")
    if not names:
        return None
    selected = components._path(kind, names[0], library)
    if not selected.is_file():
        raise ValueError(f"Expected a regular loose {kind} component: {name}")
    return selected


def _resolve(components, kind, name, folders):
    libraries = ("workspace", "builtin") if components.builtin is not None else ("workspace",)
    for library in libraries:
        if (path := _candidate(components, kind, name, library, folders)) is not None:
            return library, path
    # PAN/OND internal database content is opaque to ComponentStore. A native
    # variant reference with no loose file is a database dependency, not a hash claim.
    return "database", None


def build_inventory(components, refs):
    assets, database, folders = [], [], {}
    for (kind, _), (name, indices) in refs.items():
        library, path = _resolve(components, kind, name, folders)
        asset = HouseComponentAsset(kind, path.name if path else name, library,
                                    fingerprint(path) if path else None, str(path) if path else None,
                                    tuple(indices), path is None)
        (assets if path else database).append(asset)
    return HouseAssetInventory(assets=tuple(assets), database_dependencies=tuple(database))


def parse_inventory(raw):
    """Fail closed on malformed evidence rather than silently dropping contract rows."""
    if (not isinstance(raw, dict) or raw.get("manifest_version") != HOUSE_ASSET_MANIFEST_VERSION
            or any(not isinstance(raw.get(key), list) for key in ("assets", "database_dependencies"))
            or any(type(raw.get(key, False)) is not bool
                   for key in ("legacy_single_asset_compat", "retrospective_evidence_incomplete"))):
        raise ValueError("Invalid house component inventory")
    seen = set()
    for is_database, key in ((False, "assets"), (True, "database_dependencies")):
        for row in raw[key]:
            if (not isinstance(row, dict) or row.get("kind") not in FIELDS
                    or row.get("database_dependency") is not is_database
                    or row.get("library") not in (("database",) if is_database else ("workspace", "builtin"))
                    or not isinstance(row.get("subarray_indices"), list) or not row["subarray_indices"]
                    or any(type(idx) is not int or idx < 0 for idx in row["subarray_indices"])
                    or (is_database and (row.get("sha256") is not None or row.get("source_path") is not None))
                    or (not is_database and (not isinstance(row.get("sha256"), str)
                                             or not re.fullmatch(r"[0-9a-fA-F]{64}", row["sha256"])))):
                raise ValueError("Invalid house component inventory entry")
            name = safe_filename(row.get("filename"), "." + row["kind"])
            identity = normalize_asset_key(row["kind"], name)[:2]
            if identity in seen:
                raise ValueError(f"Duplicate house component inventory entry: {name}")
            seen.add(identity)
    return HouseAssetInventory.from_manifest_dict(raw)


def verify_inventory(components, inventory, refs):
    """Verify completeness and hashes using only trusted component library roots."""
    bound, folders = {}, {}
    for asset in (*inventory.assets, *inventory.database_dependencies):
        identity = asset.key()[:2]
        if identity not in refs or tuple(refs[identity][1]) != asset.subarray_indices or identity in bound:
            raise ValueError(f"House component inventory does not match the saved variant: {asset.filename}")
        library, path = _resolve(components, asset.kind, asset.filename, folders)
        if asset.database_dependency:
            if path is not None:
                raise ValueError(f"A loose component now shadows a house database dependency: {asset.filename}")
        elif (path is None or library != asset.library or fingerprint(path) != asset.sha256.lower()):
            raise ValueError(f"A bound house {asset.kind} component changed or is missing: {asset.filename}")
        bound[identity] = path
    if not inventory.retrospective_evidence_incomplete and set(bound) != set(refs):
        raise ValueError("House component inventory omits references from the saved variant")
    return bound


def inventory_for_record(components, record, refs):
    """Read current-format evidence or project only historical singular bindings."""
    if "component_inventory" in record:
        return parse_inventory(record["component_inventory"])

    assets, database, folders = [], [], {}
    guards = record.get("guards") or {}
    input_assets = record.get("input_assets") or {}
    old_db = {(row["kind"], str(row["name"]).casefold()) for row in record.get("database_references", ())}
    heterogeneous = any(sum(key[0] == kind for key in refs) > 1 for kind in FIELDS)
    for kind in FIELDS:
        entries = [(key, payload) for key, payload in refs.items() if key[0] == kind]
        if not entries:
            continue
        meta = input_assets.get(kind, {})
        name = meta.get("name", entries[0][1][0])
        key = normalize_asset_key(kind, name)[:2]
        if key not in refs:
            raise ValueError(f"Legacy house component contradicts the saved variant: {name}")
        _, indices = refs[key]
        sha = guards.get(kind.lower(), meta.get("sha256"))
        if sha:
            library, path = _resolve(components, kind, name, folders)
            saved_lib = meta.get("library") or (record.get("plan") or {}).get("component_libraries", {}).get(kind)
            asset = HouseComponentAsset(kind, path.name if path else name, saved_lib or library, sha,
                                        str(path) if path else None, tuple(indices))
            assets.append(asset)
        elif not heterogeneous and key in old_db:
            database.append(HouseComponentAsset(kind, name, "database", subarray_indices=tuple(indices),
                                                database_dependency=True))
    complete = not heterogeneous and len(assets) + len(database) == len(refs)
    return HouseAssetInventory(assets=tuple(assets), database_dependencies=tuple(database),
                               legacy_single_asset_compat=not heterogeneous,
                               retrospective_evidence_incomplete=not complete,
                               warnings=() if complete else (LEGACY_WARNING,))


def compatibility_fields(inventory):
    """Only expose singular entries for unambiguous, fully identified component kinds."""
    if inventory.retrospective_evidence_incomplete:
        return {}
    all_assets = (*inventory.assets, *inventory.database_dependencies)
    return {kind.lower(): rows[0].to_dict() for kind in FIELDS
            if len(rows := [asset for asset in all_assets if asset.kind == kind]) == 1}
