"""Bridge multi-source design_sources bundles into 3D rooftop HouseTaskRequest workflows."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from pvsyst_auto.workflows._conflict_impact import scoped_dxf_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs, summarize_sources
from pvsyst_auto.workflows._project_intake import decision_brief
from pvsyst_auto.workflows._source_totals import subarray_totals

_MANUAL_WIRING_MSG = "Map the extracted wiring manually for this design scope."
_GEOMETRY_FIELDS = frozenset({
    "roof_length_m", "roof_width_m", "parapet_height_m",
    "available_area_m2", "gross_area_m2", "exclusion_area_m2",
    "tilt", "azimuth", "azimuth_bearing",
})
_ELECTRICAL_FIELDS = frozenset({
    "target_dc_kw", "module_count", "modules_per_string", "string_count",
    "inverter_count", "used_mppt_count", "strings_per_mppt", "mppt_allocation",
    "ac_capacity_kw", "grid_export_limit_kw", "design_min_temp_c",
})


def _add_issue(report: dict[str, Any], field: str, message: str) -> None:
    report.setdefault("issues", []).append({"field": field, "message": message})


def _build_bridge_spec(out, raw):
    for entry in raw.get("sources", ()):
        entry.setdefault("kind", "design")
    bridge = {"scope": "roof_house", "design_sources": raw}
    for key in ("purpose", "new_project", "year", "electrical_basis", "auto_layout"):
        if out.get(key) is not None:
            bridge[key] = out[key]
    for key, field in (("site_name", "sit_name"), ("met_name", "met_name")):
        if out.get(key):
            bridge.setdefault("weather", {})[field] = out[key]
    for key, role in (("pan_name", "module"), ("ond_name", "inverter")):
        if out.get(key):
            bridge[role] = {"file_name": out[key]}
    auto = out.get("auto_layout") or {}
    for key, field in (("tilt_deg", "tilt"), ("azimuth_deg", "azimuth"), ("target_dc_kw", "target_dc_kw")):
        if auto.get(key) is not None:
            bridge[field] = auto[key]
    return bridge


def _check_subarrays(rows, report):
    layout = report["topology"]
    try:
        totals = subarray_totals(rows, layout, allow_missing_mppt=True)
    except ValueError as exc:
        _add_issue(report, "subarrays", str(exc))
        return
    report["verified_totals"] = totals
    for key in ("module_count", "string_count", "inverter_count", "used_mppt_count"):
        if key in layout and totals.get(key) != layout[key]:
            _add_issue(report, "subarrays", f"Explicit subarrays {key} ({totals.get(key)}) disagrees with source ({layout[key]})")


def _bind_house_wiring(out, resolved, report, has_source_project):
    from ._fixed_design import _shared_port_rows

    rows = report['applied'].get('subarrays')
    if not rows:
        return
    manual = has_source_project or out.get('subarrays') is not None
    if manual or any(plane.get('id') != 1 for plane in out.get('orientations') or ()) or (out.get('auto_layout') or {}).get('planes'):
        for target in (resolved, report['project_input'], report['applied']):
            target.pop('subarrays', None)
        if not manual:
            report['questions'].append({'field': 'physical_endpoints', 'message':
                'Map the documented MPPT groups to explicit roof orientations before binding subarrays.'})
            report['review_required'] = True
        return
    fields = ('n_mod_serie', 'n_string_ch', 'n_inverter', 'n_inv_mppt', 'independent_mppt', 'power_sharing_inverter_id')
    out['subarrays'] = report['applied']['subarrays'] = [
        dict(subarray_id=index, orientation_id=1, comment=row['label'], **{key: row[key] for key in fields})
        for index, row in enumerate(_shared_port_rows(rows), 1)]


def _lock_as_built(out: dict[str, Any], report: dict[str, Any]) -> None:
    """Do not let rooftop defaults select devices, optimize strings or trim installed circuits."""
    if out.get("purpose") != "as_built":
        return
    if out.get("wiring_mode") == "shade_aware_native":
        _add_issue(report, "wiring_mode", "As-built projects must preserve existing string connections")
    if out.get("source_project") and out.get("source_variant"):
        return
    rows = out.get("subarrays") or []
    for key in ("pan_name", "ond_name"):
        names = {row[key] for row in rows if (row.get(key) or "").strip()}
        if not (out.get(key) or "").strip():
            if len(names) == 1 and all((row.get(key) or "").strip() for row in rows):
                out[key] = names.pop()
            else:
                _add_issue(report, key, f"Lock the installed {key} for as-built synthesis; no default equipment is allowed")
        elif any(name.casefold() != out[key].casefold() for name in names):
            _add_issue(report, key, f"As-built subarray equipment conflicts with the locked {key}")
    if not rows:
        _add_issue(report, "subarrays", "As-built synthesis requires explicit installed subarrays; do not infer or trim strings")
        return
    auto = out.get("auto_layout")
    if auto is not None:
        lengths = {row["n_mod_serie"] for row in rows}
        if len(lengths) != 1 or (auto.get("modules_per_string") is not None and auto["modules_per_string"] not in lengths):
            _add_issue(report, "auto_layout.modules_per_string", "Auto-layout cannot change locked as-built string lengths")
        elif auto.get("modules_per_string") is None:
            auto["modules_per_string"] = lengths.pop()


def _userdata_dxf(report: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any] | None:
    """Bind only a single parsed, in-scope drawing directly under workspace/UserData."""
    drawings = scoped_dxf_sources(report)
    if len(drawings) != 1:
        return None
    drawing = drawings[0]
    parts = drawing["path"].replace("\\", "/").split("/")
    if len(parts) != 2 or Path(parts[0]) != Path("UserData") or not parts[1].lower().endswith(".dxf"):
        return None
    entry = next(item for item in raw["sources"] if item["id"] == drawing["id"])
    options = {key: deepcopy(entry[key]) for key in ("dxf_layers", "dxf_unit_scale") if entry.get(key) is not None}
    return {"dxf_name": parts[1], **options}


def _map_auto_layout(out, report, values, raw):
    explicit = any(out.get(key) is not None for key in ("house", "layout", "physical_layout", "string_layout"))
    drawing = None if explicit else _userdata_dxf(report, raw)
    if out.get("auto_layout") is None and (explicit or not (drawing or {"roof_length_m", "roof_width_m"} <= values.keys())):
        return
    auto = deepcopy(out.get("auto_layout") or {})
    applied = {}

    def assign(target, key, value, *, prefix="auto_layout", fill=True):
        path = f"{prefix}.{key}"
        existing = target.get(key)
        if existing is None:
            if fill:
                target[key] = applied[path] = value
        elif isinstance(existing, bool) or abs(existing - value) > 1e-6:
            _add_issue(report, path, f"Explicit {path} ({existing}) disagrees with source ({value})")

    if auto.get("planes") is None:
        roof = auto.get("roof") or {}
        boundary = explicit or any(roof.get(key) is not None for key in ("roof_polygon", "dxf_name", "roof_mesh"))
        if drawing and not boundary and roof.get("length_m") is None and roof.get("width_m") is None:
            for key, value in drawing.items():
                if roof.get(key) is None:
                    roof[key] = applied[f"auto_layout.roof.{key}"] = value
            boundary = True
        for field in ("roof_length_m", "roof_width_m", "parapet_height_m"):
            if field not in values:
                continue
            key = field.removeprefix("roof_")
            value = values[field]
            if field != "parapet_height_m" and value <= 0.5:
                _add_issue(report, f"auto_layout.roof.{key}", f"Source {field} ({value} m) is outside rooftop range (0.5, 2000]")
            else:
                assign(roof, key, value, prefix="auto_layout.roof", fill=not boundary or field == "parapet_height_m")
        if roof:
            auto["roof"] = roof

    if "modules_per_string" in values:
        length = values["modules_per_string"]
        if length > 100:
            _add_issue(report, "auto_layout.modules_per_string", f"Source modules_per_string ({length}) is outside rooftop range (1..100)")
        else:
            assign(auto, "modules_per_string", length)
    if "tilt" in values and auto.get("tilt_deg") is None:
        tilt = values["tilt"]
        if 0 < tilt <= 60:
            assign(auto, "tilt_deg", tilt)
        elif tilt or auto.get("mode") != "roof_flush":
            _add_issue(report, "auto_layout.tilt_deg", f"Source tilt ({tilt}°) is outside rooftop auto_layout.tilt_deg range (0, 60]")
    if "azimuth" in values and auto.get("azimuth_deg") is None:
        assign(auto, "azimuth_deg", values["azimuth"])
    if "target_dc_kw" in values and auto.get("target_dc_kw") is None and out.get("purpose") != "as_built":
        assign(auto, "target_dc_kw", values["target_dc_kw"])
    if not report["issues"]:
        out["auto_layout"] = auto
        report["applied"].update(applied)


def _field_subject(field: str) -> str | None:
    if field in _GEOMETRY_FIELDS:
        return "roof_geometry"
    if field == "obstacle_count":
        return "obstacles"
    if field.startswith(("module.", "inverter.")):
        return "equipment"
    if field in _ELECTRICAL_FIELDS:
        return "electrical"
    if field == "year" or field.startswith("weather."):
        return "weather"
    if field.startswith("losses.") or field in {"dc_wire_length_m", "dc_wiring_equivalent_mohm"}:
        return "losses"
    return None


def _build_roof_evidence(report, facts):
    """Trace non-assumption evidence through the validated fact ledger."""
    sources = {source["id"]: source for source in report["sources"]}
    citations = {}
    for field, reference in sorted(report["resolved"].items()):
        subject = _field_subject(field)
        if not subject:
            continue
        pending = [reference]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            fact = facts[current]
            source = fact["source"] or {}
            if fact["status"] in {"assumption", "unknown", "invalid"} or source.get("kind") == "assumption":
                continue
            pending.extend(fact["depends_on"])
            source_id = source.get("source_id")
            if source_id in sources and sources[source_id]["kind"] != "assumption":
                label = f"design_source:{source_id}"
            elif source.get("kind") == "workspace_component" and source.get("path"):
                label = f"workspace_component:{Path(source['path']).name}"
            else:
                continue
            if digest := source.get("sha256") or sources.get(source_id, {}).get("sha256"):
                label += f" (sha256:{digest[:16]})"
            citations[subject, label] = {"subject": subject, "basis": "design", "reference": label}
    if any(subject in {"roof_geometry", "equipment"} for subject, _ in citations):
        return {"geometry_basis": "design", "sources": list(citations.values())[:128]}


def _refresh_house_questions(
    resolved: dict[str, Any], report: dict[str, Any], *, has_weather_manifest: bool,
    has_layout: bool = False, changed: bool = False,
) -> None:
    questions = report["questions"]
    remaining = []
    for question in questions:
        if question.get("priority") != "blocker":
            if has_weather_manifest and question["field"] in {"weather.sit_name", "weather.met_name"}:
                continue
            if has_layout and question["field"] == "subarrays" and question["message"] == _MANUAL_WIRING_MSG:
                continue
        remaining.append(question)
    if changed or len(remaining) != len(questions):
        report["questions"] = remaining
        report["review_required"] = bool(report["issues"] or report["warnings"] or any(
            fact["status"] in {"transcribed", "assumption", "native_component"} for fact in report["facts"]
        ))
        decision_brief(resolved, report)


def resolve_house_design_sources(
    store,
    request: dict[str, Any],
    *,
    manifest: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve and cross-check multi-source design_sources bundles for a rooftop house task."""
    out = deepcopy(request)
    raw = out.pop("design_sources", None)
    if raw is None:
        report = {}
        _lock_as_built(out, report)
        return out, report

    bridge_spec = _build_bridge_spec(out, raw)
    resolved, report = resolve_project_inputs(store, bridge_spec, manifest=manifest)
    from ._design_grid_limit import FIELD, resolve_limit
    try:
        if resolve_limit(report):
            _add_issue(report, FIELD, "Roof native import cannot apply and verify a grid export limit")
    except ValueError as exc:
        if not any(issue["field"] == FIELD for issue in report["issues"]):
            _add_issue(report, FIELD, str(exc))
    has_weather_manifest = bool((out.get("weather_manifest_name") or "").strip())
    if report.get("issues") or report.get("group_briefs"):
        if has_weather_manifest:
            _refresh_house_questions(resolved, report, has_weather_manifest=True)
            for brief in report.get("group_briefs", ()):
                _refresh_house_questions(brief["project_input"], brief, has_weather_manifest=True)
        return out, report

    facts = {fact["id"]: fact for fact in report["facts"]}
    values = {key: facts[ref]["value"] for key, ref in report["resolved"].items()}
    applied = report["applied"]
    has_source_project = bool(out.get("source_project") or out.get("source_variant"))
    if "design_min_temp_c" in values:
        if has_source_project:
            applied.pop("electrical_basis.min_ambient_temp_c", None)
            _add_issue(report, "design_min_temp_c", "Verify the source project cold Voc limit before using a different design temperature")
        else:
            out["electrical_basis"] = resolved["electrical_basis"]

    for key in ('purpose', 'year'):
        if key in applied:
            out[key] = applied[key]
    if not has_source_project:
        for key, section, name in (("site_name", "weather", "sit_name"), ("met_name", "weather", "met_name"),
                                   ("pan_name", "module", "file_name"), ("ond_name", "inverter", "file_name")):
            if out.get(key) or (section == "weather" and has_weather_manifest):
                continue
            if value := (resolved.get(section) or {}).get(name):
                out[key] = applied[key] = value
    _bind_house_wiring(out, resolved, report, has_source_project)
    if out.get("subarrays"):
        _check_subarrays(out["subarrays"], report)
    _map_auto_layout(out, report, values, raw)
    if not raw.get("inspect_only"):
        _lock_as_built(out, report)
    if not report["issues"] and out.get("roof_evidence") is None:
        if evidence := _build_roof_evidence(report, facts):
            out["roof_evidence"] = evidence

    _refresh_house_questions(
        resolved, report, has_weather_manifest=has_weather_manifest, changed=bool(report["issues"]),
        has_layout=any(out.get(key) is not None for key in ("auto_layout", "layout", "physical_layout")),
    )
    return out, report


def attach_house_design_facts(result: dict[str, Any], report: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Attach full or compacted design_facts to a house task response without mutating checkpoints."""
    if report:
        result["design_facts"] = deepcopy(report) if verbose else summarize_sources(report)
    return result
