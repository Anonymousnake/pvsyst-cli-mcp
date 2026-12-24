"""Bind report inputs to a local house run, never trusting manifest paths as capabilities."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from decimal import Decimal, InvalidOperation

from pvsyst_auto.results import fingerprint
from pvsyst_auto.project.paths import project_name, project_path, variant_id, workspace_file
from pvsyst_auto.workflows._preview_scene import audit_for, wiring_for


def _bound(root, folder, name, suffix):
    target = workspace_file(root, folder, name, suffix)
    parent = root / folder
    if parent.is_symlink() or (parent / name).is_symlink() or target != root.resolve() / folder / name:
        raise ValueError(f"Linked {folder} artifact not allowed")
    return target


def _artifact(root, folder, value, suffix):
    candidate = Path(value)
    target = _bound(root, folder, candidate.name, suffix)
    if str(value) == candidate.name or candidate == target or candidate == Path(root) / folder / candidate.name:
        return target
    if (candidate.is_absolute() and ".." not in candidate.parts
            and not candidate.is_symlink() and not candidate.parent.is_symlink()
            and candidate.resolve() == target):
        return target
    raise ValueError(f"House artifact must be in {folder}")


def _record(workspace, name):
    if workspace is None or not isinstance(name, str) or not name.lower().endswith("_house_task.json"):
        raise ValueError("Expected a Results/*_house_task.json manifest")
    path = _bound(workspace, "Results", name, ".json")
    record = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(record, dict):
        raise ValueError("Invalid house run manifest")
    return record


def _identity(record):
    request = record.get("request_summary") or record.get("request") or {}
    project = (request.get("new_project") or record.get("new_project") or record.get("working_project")
               or record.get("project") or request.get("project"))
    variant = record.get("variant") or record.get("working_variant")
    if not project or not variant:
        raise ValueError("House record lacks project or variant")
    return project_name(project), variant_id(variant)


def _verify_hashes(workspace: Path, record: dict, project: str, variant: str, csv_name: str) -> dict:
    """Hash only canonical workspace files, never a path supplied by a guard."""
    guards = record.get("output_guards", {})
    if not isinstance(guards, dict):
        raise ValueError("Invalid house run output guards")
    native_guards = record.get("guards")
    variant_name = f"{Path(project).stem}.{variant}"
    verified = {}
    for kind, folder, filename, aliases, message in (
        ("csv", "Results", csv_name, {"csv", "csv_sha256"},
         "Stale house run CSV: file content changed since simulation; re-run PVsystCLI.exe"),
        ("variant", "Projects", variant_name, {"variant", "native_variant", "vci", "variant_sha256"},
         "Stale house run variant: .VCi changed since simulation; re-run PVsystCLI.exe"),
    ):
        aliases = aliases | {filename.casefold(), f"{folder}/{filename}".casefold()}
        expected = []
        for key, value in guards.items():
            if str(key).replace("\\", "/").removeprefix("./").casefold() in aliases:
                expected.append(value)
        if record.get(kind + "_sha256") is not None:
            expected.append(record[kind + "_sha256"])
        # Native house manifests keep the saved simulation variant under guards.
        if kind == "variant" and isinstance(native_guards, dict) and "native_variant" in native_guards:
            expected.append(native_guards["native_variant"])
        if expected:
            path = (_bound(workspace, "Results", csv_name, ".csv") if kind == "csv"
                    else project_path(workspace, project, variant))
            actual = fingerprint(path)
            for value in expected:
                digest = value.get("sha256") if isinstance(value, dict) else value
                if not isinstance(digest, str) or digest.lower() != actual:
                    raise ValueError(message)
            verified[kind + "_sha256"] = actual
    if "csv_sha256" in verified and "variant_sha256" in verified:
        status = "verified_run_hashes"
    else:
        status = "historical_binding_unavailable" if verified else "unverified_legacy_manifest"
    return {**verified, "historical_binding_status": status}


def _power_conflict(value: Any, power: Any) -> bool:
    try:
        delta = abs(Decimal(str(value)) - Decimal(str(power)))
    except InvalidOperation as exc:
        raise ValueError("House run installed_dc_kw must be numeric and finite") from exc
    return not delta.is_finite() or delta > Decimal("0.05")


def resolve_scenario_house_run(workspace: Path | None, scenario: dict[str, Any], *, default_manifest: str | None = None) -> dict[str, Any]:
    out = dict(scenario)
    name = out.get("house_run_manifest") or default_manifest
    if not name:
        return out
    record = _record(workspace, name)
    project, variant = _identity(record)
    artifact = (record.get("artifacts") or {}).get("csv")
    run = next((r.get("csv") for r in reversed(record.get("runs") or [])
                if r.get("status") in (None, "returned") and r.get("csv")), None)
    csv = _artifact(workspace, "Results", artifact or run, ".csv").name if artifact or run else None
    if not csv or (run and csv.casefold() != _bound(workspace, "Results", run, ".csv").name.casefold()):
        raise ValueError("Missing or inconsistent house CSV")
    if out.get("csv_names"):
        raise ValueError("Multiple CSVs cannot be bound to one house run")
    for key, value in (("csv_name", csv), ("project", project), ("variant", variant)):
        if out.get(key) and str(out[key]).casefold() != value.casefold():
            raise ValueError(f"House run {key} mismatch")
        out[key] = value
    # Never accept caller-supplied hash evidence as a substitute for the manifest.
    for key in ("csv_sha256", "variant_sha256"):
        out.pop(key, None)
    out.update(_verify_hashes(workspace, record, project, variant, csv))
    out["house_run_manifest"] = name
    power = ((record.get("metrics") or {}).get("installed_dc_kw") or (record.get("plan") or {}).get("nominal_dc_kw")
             or (record.get("metrics") or {}).get("nominal_dc_power_kw") or record.get("nominal_dc_power_kw") or record.get("installed_dc_kw"))
    if out.get("installed_dc_kw") is None and power is not None:
        out["installed_dc_kw"] = power
    elif power is not None and _power_conflict(out["installed_dc_kw"], power):
        raise ValueError(f"Scenario installed_dc_kw ({out['installed_dc_kw']}) conflicts with bound house run manifest ({power})")
    return out


def load_house_run_layout(workspace: Path, manifest_name: str, *, store=None) -> dict[str, Any]:
    from pvsyst_auto.workflows.report_layout import extract_vc_layout_preview
    from pvsyst_auto.scene.reader import MAX_BYTES, _parts
    from xml.etree import ElementTree

    rec = _record(workspace, manifest_name)
    project, variant = _identity(rec)
    try:
        vc = store._read(store._path(project, variant)) if store else project_path(workspace, project, variant).read_bytes()
    except FileNotFoundError:
        vc = None
    layout = (extract_vc_layout_preview(vc.decode("utf-8-sig")) if vc else {}) or {}
    req = rec.get("request") or rec.get("request_summary") or {}
    for source in (rec.get("geometry"), req.get("layout"), rec.get("layout_preview"), rec):
        if isinstance(source, dict):
            for k in ("tables", "obstacles", "roof_meshes", "site_polygon", "exclusion_zones", "collisions", "string_assignments"):
                if source.get(k) and isinstance(source[k], list) and not layout.get(k):
                    layout[k] = source[k]
    layout.setdefault("obstacles", req.get("obstacles") or [])
    layout.setdefault("roof_meshes", (req.get("house") or {}).get("meshes") or [])
    scene = (rec.get("artifacts") or {}).get("scene")
    if scene:
        path = _artifact(workspace, "UserData", scene, ".pvc2")
        if path.exists():
            with path.open("rb") as stream:
                data = stream.read(MAX_BYTES+1)
            text = data.decode("utf-8-sig")
            if len(data) > MAX_BYTES or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                raise ValueError("Invalid house scene XML")
            root = ElementTree.fromstring(text)
            roofs, obstacles, racks = _parts(root)
            layout["roof_meshes"] = roofs
            recipe = {r["name"]: r for r in req.get("obstacles", []) if isinstance(r, dict) and r.get("name")}
            layout["obstacles"] = [{**recipe.get(o["name"], {}), **o} for o in obstacles]
            parent = root.find(".//{*}visual_scene/{*}node[@id='SceneRoot']")
            tables = []
            for i, rack in enumerate(racks, 1):
                node = parent.find(f"{{*}}node[@id='PVTable{i}']") if parent is not None else None
                if node is None:
                    continue
                origin = list(map(float, (node.findtext("{*}translate") or "").split()))
                vertices = list(map(float, (rack.findtext("{*}mesh/{*}source/{*}float_array") or "").split()))
                if len(origin) != 3 or len(vertices) != 12:
                    raise ValueError("Invalid house rack geometry")
                angle = math.radians(float((node.findtext("{*}rotate") or "0 0 1 0").split()[-1]))
                cs, sn = math.cos(angle), math.sin(angle)
                footprint = [[origin[0]+cs*x-sn*y, origin[1]+sn*x+cs*y, origin[2]+z]
                             for x,y,z in zip(vertices[::3], vertices[1::3], vertices[2::3])]
                tables.append({"name": node.get("name"), "footprint": footprint})
            if tables:
                layout["tables"] = tables
            if parent is not None and not rec.get("coordinate_frame") and parent.findtext("{*}rotate"):
                turn = float(parent.findtext("{*}rotate").split()[-1])
                layout["coordinate_audit"] = audit_for({"coordinate_frame": dict(input_frame="authored scene",
                    scene_frame="COLLADA scene", turn_enu_deg=turn, source="pvc2_scene_root")}).to_dict()
    layout["tables"] = [{**t, **({"footprint":t["corners_m"]} if t.get("corners_m") else {})}
                        for t in layout.get("tables", []) if isinstance(t, dict)
                        and any(t.get(key) for key in ("corners_m","footprint","polygon","origin_m"))]
    audit = audit_for(rec) or audit_for(rec.get("geometry_audit") or {})
    if audit:
        layout["coordinate_audit"] = audit.to_dict()
    if rec.get("geometry_audit"):
        layout["geometry_audit"] = rec["geometry_audit"]
    wiring, collisions = wiring_for({**layout, "roof_evidence": rec.get("roof_evidence")})
    if not wiring:
        from pvsyst_auto.contracts.preview import PreviewStringAssignment
        declared = (req.get("string_layout") or rec.get("string_layout") or {})
        wiring = [PreviewStringAssignment(t["name"], t["subarray_id"],
                  tuple(sorted({c["global_string"] for c in t.get("cells", []) if c.get("global_string")})),
                  len(t.get("cells", []))) for t in declared.get("tables", [])]
    layout.update(string_assignments=[r.to_dict() for r in wiring], collisions=collisions, house_run_manifest=manifest_name)
    return layout
