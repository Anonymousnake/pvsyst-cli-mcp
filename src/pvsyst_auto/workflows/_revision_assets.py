"""Bind a revision's complete working set, never a directory of candidate assets."""
from __future__ import annotations

from pathlib import Path

from pvsyst_auto.project.paths import variant_id
from pvsyst_auto.pvobject import objects

from ._handover_files import delivery_filename, digest
from ._handover_inputs import COMPONENTS, recorded_hash
from ._house_assets import component_references
from ._revision_weather import WeatherBinding


def required(inventory, role, folder, name, suffix, checksum, **options):
    snap, data = inventory.add(role, folder, name, suffix, expected=digest(checksum), **options)
    if snap is None or not snap.size:
        raise ValueError("Required native asset is absent or empty")
    return snap, data


def _only(blocks, kind, path):
    block, = [item for item in blocks if item.object_type == kind and item.path == path]
    return block


def _reference(block, key, expected):
    matches = [field for field in block.fields if field.casefold() == key.casefold()]
    if matches != [key] or block.one(key)[1].casefold() != expected.casefold():
        raise ValueError("Native reference does not match the recorded asset")


def _grid_references(store, data, blocks, weather, snap):
    _only(blocks, "pvVCalcul", "")
    _reference(_only(blocks, "pvSystem", "PVObject_System"), "SystemType", "Grid")
    _reference(_only(blocks, "pvSite", "PVObject_SiteSimul"), "NomF", weather.site)
    meteo = _only(blocks, "pvMeteo", "PVObject_MeteoSimul")
    _reference(meteo, "NomF", weather.meteo)
    embedded = [item for item in blocks if item.path == "PVObject_MeteoSimul/PVObject_SiteMet"]
    if embedded:
        site, = embedded
        if site.object_type != "pvSite":
            raise ValueError("Invalid embedded weather site")
        if "NomF" in site.fields:
            _reference(site, "NomF", weather.site)
    weather.variant(snap, data, meteo)
    orientations = [block for block in blocks if block.object_type in ("pvOrient", "pvDomeOrient")]
    if not orientations or any(block.one("FieldType")[1] != "FixedPlane" for block in orientations):
        raise ValueError("Expected fixed-plane orientations")
    store._require_no_geometry(data.decode("utf-8-sig").splitlines(keepends=True))
    if any(block.object_type.casefold() in ("pvload", "pvgridstorage", "thourlyparams", "pvmodulelayout")
           or (block.object_type == "pvShading" and block.path != "PVObject_Ombrage")
           or any(key.casefold() in ("hourlyload", "batteryfile", "pathname") for key in block.fields)
           for block in blocks):
        raise ValueError("Unsupported native scene, storage or load")
    return set(component_references(blocks))


def _working_set(store, inventory, run, identity, weather):
    project, variant = identity["project"], identity["variant"]
    stem = project[:-4]
    target = f"{stem}.{variant}"
    files = run["working_files"]
    if project not in files or target not in files or len({name.casefold() for name in files}) != len(files):
        raise ValueError("Incomplete or ambiguous working set")
    revision = run["revision"]
    if revision["project"] != project or revision["variant"] != variant:
        raise ValueError("Wrong recorded revision target")
    source = variant_id(run["source_variant"])
    if (source == variant or f"{stem}.{source}" not in files
            or revision.get("source_variant", source) != source or revision.get("dry_run", False) is not False):
        raise ValueError("Wrong recorded revision source")
    recorded_hash(files[f"{stem}.{source}"], revision.get("before_sha256"))
    snapshot = run["input_handoff"]["input_snapshot"]
    if snapshot["project_file"] != project or snapshot["variant_file"] != target:
        raise ValueError("Wrong handoff model")
    recorded_hash(files[project], snapshot.get("project_sha256"))
    recorded_hash(files[target], digest(snapshot["variant_sha256"]), digest(revision["sha256"]))
    references = set()
    for name, checksum in files.items():
        suffix = Path(name).suffix
        role = "project" if name == project else "native_variant" if name == target else "source_variant"
        if role != "project" and name != f"{stem}.{variant_id(suffix[1:])}":
            raise ValueError("Unrelated working variant")
        delivery_filename(name, suffix)
        snap, data = required(inventory, role, "Projects", name, suffix, checksum, capture=True)
        blocks = objects(data.decode("utf-8-sig"), include_private=True)
        if role == "project":
            _reference(_only(blocks, "pvProject", ""), "MeteoFileName", weather.meteo)
            _reference(_only(blocks, "pvSite", "PVObject_SitePrj"), "NomF", weather.site)
        else:
            references.update(_grid_references(store, data, blocks, weather, snap))
    return references


def bind_assets(store, inventory, run, identity):
    assets = run["input_assets"]
    weather = WeatherBinding(inventory, assets["site"]["name"], assets["meteo"]["name"])
    references = _working_set(store, inventory, run, identity, weather)
    components = set()
    meteo = None
    for label, asset in assets.items():
        role, separator, declared = label.partition(":")
        name = asset["name"]
        if asset["library"] != "workspace":
            raise ValueError("Only workspace assets can be exported")
        if label == "site":
            folder, suffix = "Sites", ".SIT"
        elif label == "meteo":
            folder, suffix = "Meteo", ".MET"
        elif role in COMPONENTS:
            folder, suffix = COMPONENTS[role][1], "." + role
            key = (role, name.casefold())
            if key in components or (separator and declared.casefold() != key[1]):
                raise ValueError("Ambiguous component binding")
            components.add(key)
        else:
            raise ValueError("Unexpected native dependency")
        if asset["folder"] != folder or name != name.strip():
            raise ValueError("Conflicting workspace dependency")
        delivery_filename(name, suffix)
        snap, data = required(inventory, role, folder, name, suffix, asset["sha256"])
        if role == "meteo":
            meteo = snap, data
    if meteo is None or references != components:
        raise ValueError("Component bindings must cover exactly the working variants")
    weather.header(*meteo, run["year"], identity["year"])
