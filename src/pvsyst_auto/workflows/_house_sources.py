"""Bridge multi-source design_sources bundles into 3D rooftop HouseTaskRequest workflows."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from pvsyst_auto.workflows._conflict_impact import scoped_dxf_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs, summarize_sources
from pvsyst_auto.workflows._project_intake import decision_brief
from pvsyst_auto.workflows.design_facts import _same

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


def _has_issue_for(report: dict[str, Any], *fields: str) -> bool:
    wanted = set(fields)
    return any(isinstance(item, dict) and item.get("field") in wanted for item in report.get("issues") or ())


def _num_equal(first: Any, second: Any, *, tol: float = 1e-6) -> bool:
    if isinstance(first, bool) or isinstance(second, bool):
        return False
    return abs(float(first) - float(second)) <= tol


def _build_bridge_spec(out: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    norm_raw = deepcopy(raw)
    if isinstance(norm_raw, dict) and isinstance(norm_raw.get("sources"), list):
        for entry in norm_raw["sources"]:
            if isinstance(entry, dict) and entry.get("kind") is None:
                entry["kind"] = "design"
    bridge: dict[str, Any] = {
        "purpose": out.get("purpose") or "new_design",
        "scope": "roof_house",
        "design_sources": norm_raw,
    }
    if isinstance(out.get("new_project"), str) and out["new_project"].strip():
        bridge["new_project"] = out["new_project"]
    if out.get("year") is not None:
        bridge["year"] = out["year"]
    weather: dict[str, Any] = {}
    if isinstance(out.get("site_name"), str) and out["site_name"].strip():
        weather["sit_name"] = out["site_name"]
    if isinstance(out.get("met_name"), str) and out["met_name"].strip():
        weather["met_name"] = out["met_name"]
    if weather:
        bridge["weather"] = weather
    if isinstance(out.get("pan_name"), str) and out["pan_name"].strip():
        bridge["module"] = {"file_name": out["pan_name"]}
    if isinstance(out.get("ond_name"), str) and out["ond_name"].strip():
        bridge["inverter"] = {"file_name": out["ond_name"]}
    if out.get("electrical_basis") is not None:
        bridge["electrical_basis"] = deepcopy(out["electrical_basis"])
    auto = out.get("auto_layout")
    if isinstance(auto, dict):
        bridge["auto_layout"] = deepcopy(auto)
        if auto.get("tilt_deg") is not None:
            bridge["tilt"] = auto["tilt_deg"]
        if auto.get("azimuth_deg") is not None:
            bridge["azimuth"] = auto["azimuth_deg"]
        if auto.get("target_dc_kw") is not None:
            bridge["target_dc_kw"] = auto["target_dc_kw"]
    return bridge


def _resolved_values(report: dict[str, Any]) -> dict[str, Any]:
    facts_by_id = {
        f["id"]: f for f in (report.get("facts") or ()) if isinstance(f, dict) and isinstance(f.get("id"), str)
    }
    values: dict[str, Any] = {}
    for field, fid in (report.get("resolved") or {}).items():
        fact = facts_by_id.get(fid)
        if fact is not None and fact.get("value") is not None:
            values[field] = fact["value"]
    return values


def _check_subarrays(out: dict[str, Any], report: dict[str, Any], values: dict[str, Any]) -> bool:
    """Verify explicit rooftop subarrays against source topology without mutating them."""
    added_issue = False
    topology = report.get("topology") or {}
    subarrays = out.get("subarrays")
    if isinstance(subarrays, list) and subarrays:
        units: dict[tuple[str, int], int] = {}
        total_modules = 0
        total_strings = 0
        total_mppts: int | None = 0
        for idx, row in enumerate(subarrays):
            if not isinstance(row, dict):
                continue
            n_mod = int(row["n_mod_serie"])
            n_str = int(row["n_string_ch"])
            n_inv = int(row.get("n_inverter", 1))
            gid = int(row.get("power_sharing_inverter_id", -1))
            key = ("shared", gid) if gid >= 0 else ("dedicated", idx)
            if units.setdefault(key, n_inv) != n_inv:
                _add_issue(report, "subarrays", "Conflicting physical inverter count within the same sharing group")
                added_issue = True
            total_modules += n_mod * n_str
            total_strings += n_str
            if row.get("n_inv_mppt") is None:
                total_mppts = None
            elif total_mppts is not None:
                total_mppts += int(row["n_inv_mppt"])
        total_inverters = sum(units.values())
        verified = {"module_count": total_modules, "string_count": total_strings, "inverter_count": total_inverters}
        if total_mppts is not None:
            verified["used_mppt_count"] = total_mppts
        report["verified_totals"] = verified
        for label, actual, src_val in (
            ("module_count", total_modules, topology.get("module_count", values.get("module_count"))),
            ("string_count", total_strings, topology.get("string_count", values.get("string_count"))),
            ("inverter_count", total_inverters, topology.get("inverter_count", values.get("inverter_count"))),
        ):
            if src_val is not None and actual != int(src_val):
                _add_issue(report, "subarrays", f"Explicit subarrays {label} ({actual}) disagrees with source {label} ({int(src_val)})")
                added_issue = True
        src_mps = topology.get("modules_per_string", values.get("modules_per_string"))
        if src_mps is not None and any(int(r["n_mod_serie"]) != int(src_mps) for r in subarrays if isinstance(r, dict)):
            _add_issue(report, "subarrays", f"Explicit subarray n_mod_serie disagrees with source modules_per_string ({int(src_mps)})")
            added_issue = True
        src_mppt = topology.get("used_mppt_count", values.get("used_mppt_count"))
        if src_mppt is not None and total_mppts != int(src_mppt):
            _add_issue(report, "subarrays", f"Explicit subarrays used_mppt_count ({total_mppts}) disagrees with source ({int(src_mppt)})")
            added_issue = True
        loading = topology.get("strings_per_mppt")
        if loading is not None and any(row.get("n_inv_mppt", 0) * loading != row["n_string_ch"] for row in subarrays):
            _add_issue(report, "subarrays", "Explicit subarray loading disagrees with source strings_per_mppt")
            added_issue = True
    return added_issue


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


def _map_auto_layout(out: dict[str, Any], report: dict[str, Any], values: dict[str, Any], raw: dict[str, Any]) -> bool:
    """Populate missing auto_layout parameters from resolved facts and block on explicit mismatches."""
    has_auto = isinstance(out.get("auto_layout"), dict)
    has_explicit_geom = any(out.get(k) is not None for k in ("house", "layout", "physical_layout", "string_layout"))
    drawing = None if has_explicit_geom else _userdata_dxf(report, raw)
    has_dims = "roof_length_m" in values and "roof_width_m" in values
    if not has_auto and (has_explicit_geom or not (has_dims or drawing)):
        return False

    purpose = out.get("purpose") or "new_design"
    auto_cfg = deepcopy(out["auto_layout"]) if has_auto else {}
    applied = report.setdefault("applied", {})
    before_issues = len(report.get("issues") or ())

    has_roof_facts = any(key in values for key in ("roof_length_m", "roof_width_m", "parapet_height_m"))
    if auto_cfg.get("planes") is None and (drawing or has_roof_facts):
        roof_cfg = dict(auto_cfg["roof"]) if isinstance(auto_cfg.get("roof"), dict) else {}
        has_alt_boundary = has_explicit_geom or any(
            roof_cfg.get(key) is not None for key in ("roof_polygon", "dxf_name", "roof_mesh")
        )
        if drawing and not has_alt_boundary and roof_cfg.get("length_m") is None and roof_cfg.get("width_m") is None:
            for key, value in drawing.items():
                if roof_cfg.get(key) is None:
                    roof_cfg[key] = value
                    applied[f"auto_layout.roof.{key}"] = value
            has_alt_boundary = True
        for src_key, dst_key in (("roof_length_m", "length_m"), ("roof_width_m", "width_m")):
            if src_key not in values:
                continue
            val = float(values[src_key])
            if not (0.5 < val <= 2000.0):
                _add_issue(report, f"auto_layout.roof.{dst_key}", f"Source {src_key} ({val} m) is outside rooftop range (0.5, 2000]")
                continue
            existing = roof_cfg.get(dst_key)
            if existing is not None:
                if not _num_equal(existing, val):
                    _add_issue(report, f"auto_layout.roof.{dst_key}", f"Explicit auto_layout.roof.{dst_key} ({existing}) disagrees with source {src_key} ({val})")
            elif not has_alt_boundary:
                roof_cfg[dst_key] = val
                applied[f"auto_layout.roof.{dst_key}"] = val
        if "parapet_height_m" in values:
            val = float(values["parapet_height_m"])
            if not (0.0 <= val <= 20.0):
                _add_issue(report, "auto_layout.roof.parapet_height_m", f"Source parapet_height_m ({val} m) is outside rooftop range [0, 20]")
            else:
                existing = roof_cfg.get("parapet_height_m")
                if existing is None:
                    roof_cfg["parapet_height_m"] = val
                    applied["auto_layout.roof.parapet_height_m"] = val
                elif not _num_equal(existing, val):
                    _add_issue(report, "auto_layout.roof.parapet_height_m", f"Explicit auto_layout.roof.parapet_height_m ({existing}) disagrees with source parapet_height_m ({val})")
        if roof_cfg:
            auto_cfg["roof"] = roof_cfg

    if "tilt" in values:
        val = float(values["tilt"])
        existing = auto_cfg.get("tilt_deg")
        if existing is not None:
            if not _num_equal(existing, val) and not _has_issue_for(report, "tilt", "auto_layout.tilt_deg"):
                _add_issue(report, "auto_layout.tilt_deg", f"Explicit auto_layout.tilt_deg ({existing}) disagrees with source tilt ({val})")
        elif 0.0 < val <= 60.0:
            auto_cfg["tilt_deg"] = val
            applied["auto_layout.tilt_deg"] = val
        elif not (val == 0.0 and auto_cfg.get("mode") == "roof_flush"):
            _add_issue(report, "auto_layout.tilt_deg", f"Source tilt ({val}°) is outside rooftop auto_layout.tilt_deg range (0, 60]")

    if "azimuth" in values:
        val = float(values["azimuth"])
        existing = auto_cfg.get("azimuth_deg")
        if existing is not None:
            same_180 = abs(float(existing)) == 180.0 and abs(val) == 180.0
            if not same_180 and not _num_equal(existing, val) and not _has_issue_for(report, "azimuth", "auto_layout.azimuth_deg"):
                _add_issue(report, "auto_layout.azimuth_deg", f"Explicit auto_layout.azimuth_deg ({existing}) disagrees with source azimuth ({val})")
        elif -180.0 <= val <= 180.0:
            auto_cfg["azimuth_deg"] = val
            applied["auto_layout.azimuth_deg"] = val

    mps = (report.get("topology") or {}).get("modules_per_string", values.get("modules_per_string"))
    if mps is not None:
        val_mps = int(mps)
        existing = auto_cfg.get("modules_per_string")
        if existing is not None:
            if int(existing) != val_mps:
                _add_issue(report, "auto_layout.modules_per_string", f"Explicit auto_layout.modules_per_string ({existing}) disagrees with source modules_per_string ({val_mps})")
        elif 1 <= val_mps <= 100:
            auto_cfg["modules_per_string"] = val_mps
            applied["auto_layout.modules_per_string"] = val_mps
        else:
            _add_issue(report, "auto_layout.modules_per_string", f"Source modules_per_string ({val_mps}) is outside rooftop auto_layout range (1..100)")

    if "target_dc_kw" in values:
        val_dc = float(values["target_dc_kw"])
        existing = auto_cfg.get("target_dc_kw")
        if existing is not None:
            if not _num_equal(existing, val_dc, tol=1e-3) and not _has_issue_for(report, "target_dc_kw", "auto_layout.target_dc_kw"):
                _add_issue(report, "auto_layout.target_dc_kw", f"Explicit auto_layout.target_dc_kw ({existing}) disagrees with source target_dc_kw ({val_dc})")
        elif val_dc > 0.0:
            if purpose == "new_design":
                auto_cfg["target_dc_kw"] = val_dc
                applied["auto_layout.target_dc_kw"] = val_dc

    if len(report.get("issues") or ()) == before_issues:
        out["auto_layout"] = auto_cfg
        return False
    return True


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


def _build_roof_evidence(report: dict[str, Any]) -> dict[str, Any] | None:
    """Build minimal non-assumption roof_evidence citations referencing verified source IDs and SHA-256 prefixes."""
    sources_by_id = {
        s["id"]: s for s in (report.get("sources") or ()) if isinstance(s, dict) and isinstance(s.get("id"), str)
    }
    facts_by_id = {
        f["id"]: f for f in (report.get("facts") or ()) if isinstance(f, dict) and isinstance(f.get("id"), str)
    }
    citations: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _record(subject: str, reference: str) -> None:
        pair = (subject, reference)
        if pair not in seen:
            seen.add(pair)
            citations.append(pair)

    for field, fid in sorted((report.get("resolved") or {}).items()):
        subject = _field_subject(field)
        if subject is None:
            continue
        pending = [fid]
        visited: set[str] = set()
        while pending:
            cur_id = pending.pop()
            if cur_id in visited or cur_id not in facts_by_id:
                continue
            visited.add(cur_id)
            fact = facts_by_id[cur_id]
            if fact.get("status") in {"assumption", "unknown", "invalid"}:
                continue
            src = fact.get("source")
            if isinstance(src, dict):
                if src.get("kind") == "assumption":
                    continue
                sid = src.get("source_id")
                if isinstance(sid, str) and sid in sources_by_id:
                    meta = sources_by_id[sid]
                    if meta.get("kind") == "assumption":
                        continue
                    sha = str(src.get("sha256") or meta.get("sha256") or "")[:16]
                    ref = f"design_source:{sid} (sha256:{sha})" if sha else f"design_source:{sid}"
                    _record(subject, ref)
                elif src.get("kind") == "workspace_component" and src.get("path"):
                    comp = Path(str(src["path"])).name
                    sha = str(src.get("sha256") or "")[:16]
                    ref = f"workspace_component:{comp} (sha256:{sha})" if sha else f"workspace_component:{comp}"
                    _record(subject, ref)
            for dep in fact.get("depends_on") or ():
                if isinstance(dep, str):
                    pending.append(dep)

    if not any(subj in {"roof_geometry", "equipment"} for subj, _ in citations):
        return None
    return {
        "geometry_basis": "design",
        "sources": [{"subject": subj, "basis": "design", "reference": ref} for subj, ref in citations[:128]],
    }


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
        if not _has_issue_for(report, FIELD):
            _add_issue(report, FIELD, str(exc))
    has_weather_manifest = bool((out.get("weather_manifest_name") or "").strip())
    if report.get("issues") or report.get("group_briefs"):
        if has_weather_manifest:
            _refresh_house_questions(resolved, report, has_weather_manifest=True)
            for brief in report.get("group_briefs", ()):
                _refresh_house_questions(brief["project_input"], brief, has_weather_manifest=True)
        return out, report

    values = _resolved_values(report)
    applied = report.setdefault("applied", {})
    has_source_project = bool(out.get("source_project") or out.get("source_variant"))
    inspect_only = bool(raw.get("inspect_only"))
    mutated_report = False

    if "design_min_temp_c" in values:
        if has_source_project:
            applied.pop("electrical_basis.min_ambient_temp_c", None)
            _add_issue(report, "design_min_temp_c", "Verify the source project cold Voc limit before using a different design temperature")
            mutated_report = True
        else:
            out["electrical_basis"] = deepcopy(resolved["electrical_basis"])

    src_year = resolved.get("year") if resolved.get("year") is not None else values.get("year")
    if src_year is not None:
        if out.get("year") is not None:
            if int(out["year"]) != int(src_year) and not _has_issue_for(report, "year"):
                _add_issue(report, "year", f"Explicit year ({out['year']}) disagrees with source year ({int(src_year)})")
                mutated_report = True
        else:
            out["year"] = int(src_year)
            applied["year"] = int(src_year)

    weather = resolved.get("weather") if isinstance(resolved.get("weather"), dict) else {}
    for req_key, w_key, val_key in (
        ("site_name", "sit_name", "weather.sit_name"),
        ("met_name", "met_name", "weather.met_name"),
    ):
        src_val = weather.get(w_key) or values.get(val_key)
        if not src_val:
            continue
        if out.get(req_key):
            if not _same(out[req_key], src_val) and not _has_issue_for(report, req_key, val_key):
                _add_issue(report, req_key, f"Explicit {req_key} ({out[req_key]}) disagrees with source {val_key} ({src_val})")
                mutated_report = True
        elif not has_weather_manifest and not has_source_project:
            out[req_key] = src_val
            applied[req_key] = src_val

    for req_key, role in (("pan_name", "module"), ("ond_name", "inverter")):
        src_file = (resolved.get(role) or {}).get("file_name") or values.get(f"{role}.file_name")
        if not src_file:
            continue
        if out.get(req_key):
            if not _same(out[req_key], src_file) and not _has_issue_for(report, req_key, role, f"{role}.file_name"):
                _add_issue(report, req_key, f"Explicit {req_key} ({out[req_key]}) disagrees with source {role}.file_name ({src_file})")
                mutated_report = True
        elif not has_source_project:
            out[req_key] = src_file
            applied[req_key] = src_file

    if _check_subarrays(out, report, values):
        mutated_report = True
    if _map_auto_layout(out, report, values, raw):
        mutated_report = True
    if not inspect_only:
        _lock_as_built(out, report)
        mutated_report |= bool(report["issues"])

    if not report.get("issues") and out.get("roof_evidence") is None:
        evidence = _build_roof_evidence(report)
        if evidence is not None:
            out["roof_evidence"] = evidence

    _refresh_house_questions(
        resolved, report, has_weather_manifest=has_weather_manifest, changed=mutated_report,
        has_layout=any(out.get(key) is not None for key in ("auto_layout", "layout", "physical_layout")),
    )
    return out, report


def attach_house_design_facts(result: dict[str, Any], report: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Attach full or compacted design_facts to a house task response without mutating checkpoints."""
    if report:
        result["design_facts"] = deepcopy(report) if verbose else summarize_sources(report)
    return result
