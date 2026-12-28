"""Shared high-signal key ordering and default response compaction helpers.

All MCP tools pass through ``order_response_keys`` so truncated host previews
always expose status, issues, warnings, metrics, and artifact paths first, while
heavy nested payloads (preview, diff, inherited fields/curves, large candidate
grids, 8,760-step telemetry, 49-point horizon profiles) sit at the tail and are
folded by default unless ``verbose=True`` is requested.
"""
from __future__ import annotations

import json
import math
from typing import Any

_FRONT_KEYS: tuple[str, ...] = (
    "status",
    "phase",
    "stage",
    "dry_run",
    "native_started",
    "safe_to_correct",
    "run_identity",
    "component_created",
    "prepared",
    "native_consumption_verified",
    "design_digest",
    "issues",
    "cli_error_diagnosis",
    "modeling_diagnostics",
    "warnings",
    "notes",
    "next_step",
    "requires_acknowledgement",
    "resumed_candidates",
    "executive_summary",
    "design_summary",
    "intent_status",
    "decision_flipping_questions",
    "ranged_options",
    "sharding_summary",
    "engineering_diff",
    "shading_outcome",
    "calibration_summary",
    "selection_band",
    "scene_summary",
    "coordinate_frame",
    "geometry_audit",
    "wiring_fidelity",
    "wiring_summary",
    "advisory_wiring",
    "projection_reports",
    "backend_plan",
    "recommended",
    "best",
    "metrics",
    "battery_bank",
    "battery_auto_sizing",
    "orientations",
    "physical_inverters",
    "utility_summary",
    "physical_diagnostics",
    "defaulted_fields",
    "recommended_web_queries",
    "artifacts",
)

_TAIL_KEYS: tuple[str, ...] = (
    "selected",
    "horizon",
    "preview",
    "scene_preflight",
    "runs",
    "diff_lines",
    "diff_truncated",
    "diff",
    "inherited_fields_summary",
    "inherited_fields",
    "inherited_curves_summary",
    "inherited_curves",
    "provenance",
    "tou_schedule_plan",
    "heatmap",
    "pareto_frontier",
    "pareto_front",
    "pareto_optimization",
    "candidates_total",
    "candidates_truncated",
    "all_candidates",
    "candidates",
    "spot_dispatch_telemetry_summary",
    "spot_dispatch_telemetry",
)

_FRONT_SET = frozenset(_FRONT_KEYS)
_TAIL_SET = frozenset(_TAIL_KEYS)


def native_receipt(request: dict, result: dict) -> dict:
    """Describe one attempt. An error or queued job alone cannot prove a launch."""
    status = result.get("status")
    job = result.get("job_status")
    job_id = result.get("job_id") or request.get("job_id")
    if isinstance(job_id, str) and job_id:
        identity = {"job_id": job_id}
    else:
        identity = {key: request[key] for key in ("project", "variant", "csv_name", "pdf_name", "batch_params_name", "replay_zip",
                                                   "new_project", "new_variant")
                    if isinstance(request.get(key), str) and request[key]}
        if type(request.get("year")) is int:
            identity["year"] = request["year"]
    preflight = job_id is None and not job and result.get("stage") == "preflight" and status in ("blocked", "ready", "intact")
    outcome = result.get("result", {}) if job == "completed" else result
    started = outcome.get("native_started")
    if "native_started" not in outcome:
        if outcome.get("status") in ("completed", "needs_review", "matched", "different") or any(
            outcome.get(key) for key in ("report_error", "csv", "pdf", "batch_summary", "native_consumption_verified")
        ):
            started = True
        elif preflight and not result.get("native_dispatched"):
            started = False
    safe = (preflight and status == "blocked" and started is False and not result.get("native_dispatched")
            and result.get("safe_to_correct", True) is True)
    return {"native_started": started, "run_identity": identity or None, "safe_to_correct": safe}


def order_response_keys(payload: Any) -> Any:
    """Return a shallow dict copy with high-signal keys first and bulky detail keys last."""
    if not isinstance(payload, dict):
        return payload
    ordered: dict[str, Any] = {}
    for k in _FRONT_KEYS:
        if k in payload:
            ordered[k] = payload[k]
    for k, v in payload.items():
        if k not in _FRONT_SET and k not in _TAIL_SET:
            ordered[k] = v
    for k in _TAIL_KEYS:
        if k in payload:
            ordered[k] = payload[k]
    return ordered


def summarize_horizon(horizon: Any) -> Any:
    """Fold bulky 49-point horizon point arrays into compact elevation statistics."""
    if not isinstance(horizon, dict):
        return horizon
    out = dict(horizon)
    pts = out.get("points")
    if isinstance(pts, list):
        elevs: list[float] = []
        for pt in pts:
            val: Any = None
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                val = pt[1]
            elif isinstance(pt, dict):
                val = pt.get("elevation_deg", pt.get("elevation", pt.get("height_deg")))
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                elevs.append(float(val))
        out.pop("points", None)
        out["point_count"] = len(pts)
        if elevs:
            out["min_elev_deg"] = round(min(elevs), 2)
            out["max_elev_deg"] = round(max(elevs), 2)
        out["points_omitted"] = True
    for nested_key in ("before", "after"):
        if isinstance(out.get(nested_key), dict):
            out[nested_key] = summarize_horizon(out[nested_key])
    return out


def _compact_citation(item):
    if not isinstance(item, dict):
        return item
    keys = ("field", "sourceID", "source_id", "model", "model_column", "page", "value", "unit",
            "value_span", "unit_span", "derived")
    compact = {key: item[key] for key in keys if item.get(key) is not None}
    contextual = item.get("unit_binding") != "suffix"
    if contextual:
        compact.update({key: item[key] for key in ("unit_binding", "reference_match") if key in item})
    for key in ("value", "unit"):
        literal = "source_" + key + "_text"
        if item.get(literal) is not None and (contextual or item[literal] != str(item.get(key))):
            compact[literal] = item[literal]
    return compact


def compact_component_response(
    result: dict[str, Any],
    *,
    dry_run: bool,
    verbose: bool = False,
) -> dict[str, Any]:
    """Compact build_sourced_component outputs (full audit data already persists to .sources.json)."""
    if verbose or not isinstance(result, dict):
        return order_response_keys(result)
    out = dict(result)
    if isinstance(inf := out.pop("inherited_fields", None), dict):
        field_count = sum(len(v) for v in inf.values() if isinstance(v, dict))
        out["inherited_fields_summary"] = {"blocks": len(inf), "fields": field_count}
    if isinstance(ic := out.pop("inherited_curves", None), dict):
        items = ic.get("items") or []
        curves = {
            str(it["path"]): int(it.get("point_count", len(it.get("points") or [])))
            for it in items
            if isinstance(it, dict) and it.get("path")
        }
        summary: dict[str, Any] = {"count": len(items), "curves": curves}
        if ic.get("errors"):
            summary["errors"] = list(ic["errors"])
        out["inherited_curves_summary"] = summary
    if isinstance(prov := out.get("provenance"), list):
        out["provenance"] = [_compact_citation(item) for item in prov]
    if isinstance(queries := out.get("recommended_web_queries"), list):
        out["recommended_web_queries"] = [{"query": item["query"]} for item in queries]
    if isinstance(diff := out.get("diff"), str):
        if type(out.get("diff_lines")) is not int:
            out["diff_lines"] = len(diff.splitlines())
        if dry_run:
            was_trunc = bool(out.get("diff_truncated")) or len(diff) > 1200
            out["diff"] = diff[:1200]
            out["diff_truncated"] = was_trunc
        else:
            out.pop("diff", None)
            out.pop("diff_truncated", None)
    return order_response_keys(out)


def _finite_list(values: Any) -> list[float]:
    if not isinstance(values, list):
        return []
    return [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)]


def compact_bess_response(payload: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Keep Top-10 + baseline + Pareto candidates and fold 8,760-step spot telemetry by default."""
    if verbose or not isinstance(payload, dict):
        return order_response_keys(payload)
    out = dict(payload)
    if isinstance(cands := out.get("candidates"), list):
        out["candidates_total"] = len(cands)
        pareto_labels = {
            str(p.get("label"))
            for p in (out.get("pareto_frontier") or [])
            if isinstance(p, dict) and p.get("label")
        }
        kept: list[Any] = []
        for idx, cand in enumerate(cands):
            is_top = idx < 10
            raw_kwh = cand.get("bess_kwh") if isinstance(cand, dict) else None
            is_base = (
                isinstance(raw_kwh, (int, float))
                and not isinstance(raw_kwh, bool)
                and math.isfinite(raw_kwh)
                and raw_kwh <= 0.0
            )
            is_pareto = isinstance(cand, dict) and str(cand.get("label") or "") in pareto_labels
            if is_top or is_base or is_pareto:
                kept.append(cand)
        out["candidates"] = kept
        out["candidates_truncated"] = len(kept) < len(cands)

    if isinstance(tel := out.pop("spot_dispatch_telemetry", None), dict):
        raw_steps = max(
            (len(tel[k]) for k in ("bess_power_kw", "imp_rates", "exp_rates", "soc_pct", "curtailed_kw") if isinstance(tel.get(k), list)),
            default=0,
        )
        imp = _finite_list(tel.get("imp_rates"))
        pwr = _finite_list(tel.get("bess_power_kw"))
        soc = _finite_list(tel.get("soc_pct"))
        curt = _finite_list(tel.get("curtailed_kw"))
        summary: dict[str, Any] = {
            "label": tel.get("label"),
            "strategy": tel.get("strategy"),
            "dt_hours": tel.get("dt_hours"),
            "steps": raw_steps,
            "series_omitted": True,
            "hint": "Pass verbose=true to pvsyst_optimize_bess_sizing to include full hourly spot_dispatch_telemetry arrays.",
        }
        if imp:
            summary["min_import_rate"] = round(min(imp), 5)
            summary["max_import_rate"] = round(max(imp), 5)
        if pwr:
            summary["peak_discharge_kw"] = round(max(0.0, max(pwr)), 3)
            summary["peak_charge_kw"] = round(max(0.0, -min(pwr)), 3)
        if soc:
            summary["min_soc_pct"] = round(min(soc), 2)
            summary["max_soc_pct"] = round(max(soc), 2)
        if curt:
            summary["peak_curtailed_kw"] = round(max(curt), 3)
        out["spot_dispatch_telemetry_summary"] = summary

    return order_response_keys(out)


def bess_report_compaction_warnings(bess_optimization: Any) -> list[str]:
    """Return explicit report warnings when given a compacted BESS optimization payload."""
    if not isinstance(bess_optimization, dict):
        return []
    warnings: list[str] = []
    tel_sum = bess_optimization.get("spot_dispatch_telemetry_summary")
    if (
        isinstance(tel_sum, dict)
        and tel_sum.get("series_omitted")
        and not isinstance(bess_optimization.get("spot_dispatch_telemetry"), dict)
    ):
        warnings.append(
            "bess_optimization omits hourly spot_dispatch_telemetry series (default compact mode); "
            "re-run pvsyst_optimize_bess_sizing(verbose=true) to embed hourly spot dispatch charts/sheets."
        )
    if bess_optimization.get("candidates_truncated"):
        total = bess_optimization.get("candidates_total")
        kept = len(bess_optimization.get("candidates") or [])
        warnings.append(
            f"bess_optimization contains a compacted candidate subset ({kept} of {total} evaluated; "
            "Top-10 + baseline + Pareto); pass verbose=true to pvsyst_optimize_bess_sizing for the full table."
        )
    return warnings


# Leave room for the API's evidence_status and transport formatting.
_HOUSE_PREVIEW_BYTES = 7_000


def _house_audit_sample(audit: dict[str, Any], limit: int) -> dict[str, Any]:
    """Keep source order, exact coordinates and headings, never per-edge dumps."""
    result: dict[str, Any] = {}
    totals = {}
    for group in ("roof_meshes", "obstacles", "pv_tables"):
        rows = audit.get(group, [])
        totals[group] = audit.get("counts", {}).get(group, len(rows))
        samples = []
        for row in rows[:limit]:
            item = {k: v for k, v in row.items() if k != "edges"}
            headings = item.get("headings_true_north_deg", [])
            if len(headings) > 8:
                item.update(headings_true_north_deg=headings[:8], heading_count=len(headings))
            samples.append(item)
        result[group] = samples
    if any(total > limit for total in totals.values()):
        result.update(counts=totals, truncated=True)
    return result


def _house_summaries(out: dict[str, Any]) -> None:
    """Extract installed inventory before discarding any full-resolution records."""
    def record(value):
        return value if isinstance(value, dict) else {}

    def scalar(value):
        return (type(value) is int or (type(value) is float and math.isfinite(value))
                or (type(value) is str and len(value) <= 512))

    plan = record(out.get("plan"))
    source = record(plan.get("source"))
    roof = record(out.get("roof_evidence"))
    request = record(out.get("request_summary"))
    scene = record(out.get("scene_summary"))
    auto = record(out.get("auto_layout_summary"))
    alias = {
        "table_count": ("pv_tables",), "module_count": ("total_modules", "module_total", "total_cells"),
        "string_count": ("total_strings",), "installed_dc_kw": ("nominal_dc_kw", "nominal_dc_power_kw"),
        "installed_ac_kw": ("nominal_ac_kw",), "dc_ac_ratio": (), "orientation_count": (),
        "obstacle_count": (), "exclusion_zone_count": (), "geometry_basis": (),
        "modules_per_string": (), "inverter_count": ("physical_inverter_count",),
        "unplaced_reason": (), "target_dc_kw": (),
    }
    info = {}
    for row in (scene, record(plan.get("scene_summary")), record(out.get("capacity_summary")), auto,
                record(out.get("scene_preflight")), record(out.get("wiring_summary")), plan, source, roof,
                record(request.get("auto_layout")), record(out.get("metrics"))):
        for key, aliases in alias.items():
            if key in info:
                continue
            for name in (key, *aliases):
                value = row.get(name)
                if scalar(value):
                    info[key] = value
                    break
    for row in (source, request, plan, auto):
        orientations = row.get("orientations")
        if "orientation_count" not in info and isinstance(orientations, list) and orientations:
            ids = {o["id"] for o in orientations if isinstance(o, dict) and type(o.get("id")) is int}
            if ids:
                info["orientation_count"] = len(ids)
    for key, name in (("table_count", "tables"), ("obstacle_count", "obstacles"),
                      ("exclusion_zone_count", "exclusion_zones")):
        if key not in info and isinstance(plan.get(name), list):
            info[key] = len(plan[name])
    dc, ac = info.get("installed_dc_kw"), info.get("installed_ac_kw")
    if "dc_ac_ratio" not in info and type(dc) in (int, float) and type(ac) in (int, float) and ac > 0:
        try:
            ratio = dc / ac
        except OverflowError:
            ratio = math.inf
        if math.isfinite(ratio):
            info["dc_ac_ratio"] = round(ratio, 6)
    # Keep existing compact scalar labels (e.g. total_modules), not geometry or per-table arrays.
    scene_keys = ("table_count", "module_count", "string_count", "inverter_count", "installed_dc_kw", "installed_ac_kw",
                  "dc_ac_ratio", "orientation_count", "obstacle_count", "exclusion_zone_count", "geometry_basis")
    summary = {k: v for k, v in scene.items() if type(v) is bool or scalar(v)}
    summary.update((k, info[k]) for k in scene_keys if k in info)
    if summary or scene:
        out["scene_summary"] = summary
    capacity = {k: v for k, v in info.items()
                if k not in ("orientation_count", "obstacle_count", "exclusion_zone_count", "geometry_basis")}
    if capacity or record(out.get("capacity_summary")):
        out["capacity_summary"] = capacity


def _compact_audited_house(out: dict[str, Any]) -> None:
    """Fold the other copies of the same geometry, not just the new audit.

    The hydrated request, plan, scene and evidence can each contain one record
    per module or table. Only project the public response, never mutate these
    shared checkpoint values or round the reversible affine matrices.
    """
    def scalars(record):
        return {k: v for k, v in record.items() if not isinstance(v, (list, tuple, dict))}

    def fits():
        return len(json.dumps(out, ensure_ascii=True, default=str)) <= _HOUSE_PREVIEW_BYTES

    if isinstance(frame := out.get("coordinate_frame"), dict):
        out["coordinate_frame"] = {
            k: v for k, v in frame.items()
            if k not in ("input_frame", "scene_frame", "affine_scope", "azimuth_convention")
        }
        for direction in ("forward", "inverse"):
            if direction in frame:
                out["coordinate_frame"][direction] = {"matrix_2x3": frame[direction]["matrix_2x3"]}
    for section in ("request_summary", "geometry"):
        if isinstance(record := out.get(section), dict):
            out[section] = scalars(record)
    if isinstance(auto := out.get("auto_layout_summary"), dict):
        out["auto_layout_summary"] = scalars(auto)
        if isinstance(omissions := auto.get("slot_omissions"), dict):
            out["auto_layout_summary"]["slot_omissions"] = {
                **scalars(omissions),
                "events": [scalars(item) for item in (omissions.get("events") or [])[:4] if isinstance(item, dict)],
            }
    if isinstance(plan := out.get("plan"), dict):
        out["plan"] = {k: plan[k] for k in (
            "site", "met", "scene_name", "synthesized", "nominal_dc_kw", "shading_mode", "wiring_mode",
            "house_parts", "pv_tables", "obstacle_count", "source", "modules", "component_references",
        ) if k in plan}
    if isinstance(roof := out.get("roof_evidence"), dict):
        evidence = scalars(roof)
        if "geometry_checks" in roof:
            evidence["geometry_checks"] = scalars(roof["geometry_checks"])
        if "module_mapping" in roof:
            mapping = roof["module_mapping"]
            evidence["module_mapping"] = {k: mapping[k] for k in ("summary", "membership_basis") if k in mapping}
        if isinstance(export := roof.get("module_mapping_export"), dict):
            evidence["module_mapping_export"] = scalars(export)
        out["roof_evidence"] = evidence
    if isinstance(reports := out.get("projection_reports"), list):
        out["projection_reports"] = [scalars(report) for report in reports]
    if isinstance(wiring := out.get("wiring_summary"), dict) and "tables" in wiring:
        out["wiring_summary"] = {**scalars(wiring), "tables": wiring["tables"][:1], "table_count": len(wiring["tables"])}

    audit = out.get("geometry_audit")
    if isinstance(audit, dict):
        for limit in (4, 2, 1):
            out["geometry_audit"] = _house_audit_sample(audit, limit)
            if fits():
                return
    elif fits():
        return

    # A resumed preview may also carry a complete native run and its handoff.
    # Retain the decision, artifact paths and reconciliation information first.
    out["details_omitted"] = True
    for key in ("input_handoff", "changes", "native_import", "scene_creation", "runs",
                "working_files", "input_assets", "database_references", "output_guards"):
        out.pop(key, None)
    if isinstance(plan := out.get("plan"), dict) and isinstance(source := plan.get("source"), dict):
        slim = scalars(source)
        if isinstance(orientations := source.get("orientations"), list) and len(orientations) <= 8:
            slim["orientations"] = [{k: row[k] for k in (
                "id", "subarray_id", "module_total", "tilt_deg", "azimuth_deg", "field_azimuth_deg"
            ) if k in row} for row in orientations if isinstance(row, dict)]
        out["plan"] = {**plan, "source": slim}
    for key in ("geometry", "roof_evidence", "request_summary", "pan", "ond", "component_inventory",
                "engineering_diff", "wiring_summary", "plan"):
        if fits():
            return
        out.pop(key, None)


def compact_house_response(payload: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Trim redundant run diagnostics/stdout mirrors on house task responses when verbose=False."""
    if verbose or not isinstance(payload, dict):
        return order_response_keys(payload)
    out = dict(payload)
    if isinstance(runs := out.get("runs"), list):
        slim_runs: list[Any] = []
        for entry in runs:
            if not isinstance(entry, dict):
                slim_runs.append(entry)
                continue
            item = {k: v for k, v in entry.items() if k != "native"}
            if isinstance(nat := entry.get("native"), dict):
                item["native"] = {
                    k: nat[k]
                    for k in ("seconds", "warnings", "transient_retries", "csv", "pdf", "exit_code", "returncode", "duration_s")
                    if k in nat
                }
            slim_runs.append(item)
        out["runs"] = slim_runs
    _house_summaries(out)
    if isinstance(sp := out.get("scene_preflight"), dict):
        out["scene_preflight"] = {k: sp[k] for k in (
            "status", "issues", "warnings", "table_count", "module_count", "orientation_count"
        ) if k in sp}
    if isinstance(out.get("geometry_audit"), dict) or out.get("phase") == "completed" or out.get("dry_run"):
        _compact_audited_house(out)
    elif isinstance(roof := out.get("roof_evidence"), dict) and isinstance(mapping := roof.get("module_mapping"), dict):
        compact = {k: v for k, v in mapping.items() if k not in ("modules", "strings", "issues")}
        contact_modules = [module for module in mapping["modules"] if module["obstacle_contacts"]]
        compact["module_samples"] = (contact_modules or mapping["modules"])[:4]
        cross_table = [item for item in mapping["strings"] if item["cross_table"]]
        compact["string_samples"] = [{k: v for k, v in item.items() if k != "wiring"}
                                     for item in (cross_table or mapping["strings"])[:4]]
        compact["issues"] = [{**issue, **({"cells": issue["cells"][:8]} if "cells" in issue else {})}
                             for issue in mapping["issues"][:8]]
        out["roof_evidence"] = {**roof, "module_mapping": compact}
    ordered = order_response_keys(out)
    # A synthesized summary must not displace the completed run's native metrics in previews.
    if "metrics" in ordered and "scene_summary" in ordered:
        metrics = ordered.pop("metrics")
        keys = list(ordered)
        keys.insert(keys.index("scene_summary"), "metrics")
        ordered = {k: metrics if k == "metrics" else ordered[k] for k in keys}
    return ordered


def _item_key(entry: Any) -> tuple[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    for k in ("candidate_index", "label", "id"):
        if entry.get(k) is not None:
            return (k, entry[k])
    return None


def compact_feasibility_response(payload: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    """Compact nested BESS/Pareto payloads in feasibility study returns after reports are built."""
    if verbose or not isinstance(payload, dict):
        return order_response_keys(payload)
    out = dict(payload)
    if isinstance(out.get("bess_optimization"), dict):
        out["bess_optimization"] = compact_bess_response(out["bess_optimization"], verbose=False)
    if isinstance(po := out.get("pareto_optimization"), dict):
        list_key = "all_candidates" if isinstance(po.get("all_candidates"), list) else ("candidates" if isinstance(po.get("candidates"), list) else None)
        if list_key is not None and len(po_cands := po[list_key]) > 12:
            keep_keys: set[tuple[str, Any]] = set()
            for f in po.get("pareto_front") or ():
                if (k := _item_key(f)) is not None:
                    keep_keys.add(k)
            champs = po.get("champions")
            if isinstance(champs, dict):
                for ch in champs.values():
                    if (k := _item_key(ch)) is not None:
                        keep_keys.add(k)
            kept = [
                c for idx, c in enumerate(po_cands)
                if idx < 10 or ((ck := _item_key(c)) is not None and ck in keep_keys)
            ]
            po_copy = dict(po)
            po_copy["candidates_total"] = len(po_cands)
            po_copy["candidates_truncated"] = len(kept) < len(po_cands)
            po_copy[list_key] = kept
            out["pareto_optimization"] = po_copy
    return order_response_keys(out)
