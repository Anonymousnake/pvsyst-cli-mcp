"""Project scoped workflow evidence into delivery documents without source payloads."""
from __future__ import annotations

from collections import deque
import json
import math
from pathlib import Path
import re

from pvsyst_auto.pvobject import ObjectBlock

from ._design_quantity_scope import quantity_identifiers
from ._handover_files import digest
from ._handover_inputs import get, mapping, recorded_hash


_PRIVATE_KEYS = {
    "request", "request_summary", "spec", "source_report", "source_text", "datasheet_text", "source_data",
    "text", "excerpt", "raw", "raw_data", "raw_source", "raw_text", "document", "contents", "content",
    "description", "descriptions", "free_text", "raw_payload", "source_payload",
    "manifest", "source_files", "source_file", "csv_name", "csv", "pdf", "path", "file", "filename",
    "output_path", "input_path", "locator", "url", "uri", "license", "license_key", "host_id", "customer_id",
    "token", "password", "apikey", "api_key", "secret", "access_token", "credentials", "authorization", "auth",
    "load_profile", "hourly_load", "hourly_profiles", "raw_weather", "measurements", "scada", "cache_key",
    "sensitivity_authorization", "originals_authorization", "quote", "original_text", "source_quote",
}
_PRIVATE_ALIASES = {key.replace("_", "") for key in _PRIVATE_KEYS}
_SOURCE_MARKER = re.compile(
    r"(?i)(?<![a-z0-9])(?:raw[_-]?(?:source|payload|data|text)|source[_-]?(?:text|payload)|"
    r"(?:omit|redact)[_-][a-z0-9]+|customer[_. -]?id(?=\s*[:=])|raw source(?=\s*[:=]))(?![a-z0-9])"
)
_LOCATION = re.compile(r"(?i)(?:(?<![a-z0-9_])[a-z]:[\\/]|\\\\|(?<![\w.])/(?:[\w.~%-]+/)+|\bfile:|(?:https?|s3|gs)://|(?:^|[\s'\"])\.\.[\\/])")
_DECLARATION_LOCATION = re.compile(
    r"""(?:://|(?:^|[\s'"(（:=：])/(?=\S)|(?<=[^\x00-\x7f])/[^\s/]+(?:/|\.\w+))"""
)
_SOURCE_FIELDS = (
    "component_type", "name", "new_name", "manufacturer", "model", "source_library", "cell_technology",
    "engineering_grade_eligible", "classification", "artifact_origin", "defaulted_fields", "inherited_fields",
    "source_evidence", "declared_values", "assumptions", "limitations", "synthesized", "model_refitted",
    "provenance", "sources", "declarations", "source_ids", "source_type", "source_sha256",
)
_METRIC_FIELDS = (
    "year", "requested_year", "rows", "first", "last", "step_minutes", "complete_year", "sha256",
    "nominal_dc_power_kw", "array_energy_kwh", "grid_energy_kwh", "inverter_energy_kwh", "clipping_loss_kwh",
    "incident_irradiation_kwh_m2", "pr_percent", "pr_ratio", "ac_cable_loss_kwh", "inverter_minus_grid_kwh",
    "diagnostic_flags", "native_pr_irradiance_weighted_ratio", "performance_ratio", "specific_yield_kwh_kwp",
)
_DESIGN_FIELDS = (
    "declared", "temperature_sources", "temperature_basis", "weather", "components", "reconstructed_components",
    "engineering_grade_eligible", "limitations", "loss_decisions", "design_input_sha256", "purpose", "review_required",
    "electrical_checks", "modeled_geometry", "unavailability", "saved_readback", "spatial_observations", "ac_balance",
    "grid_export_limit",
)
_PHYSICAL_FIELDS = ("physical_layout", "placement", "routed_network", "device_check")
_WIRING_FIELDS = ("wiring_fidelity", "wiring_summary", "electrical_bom", "bom", "cabling_summary", "dc_routes", "ac_routes", "mv_collection", "network_routes",
                  "string_layout", "string_mapping", "mppt_allocation", "dc_combiner_schedule", "wire_schedule")
_DESIGN_FACT_ASSUMPTION_FIELDS = (
    "issues", "warnings", "questions", "conflict_impacts",
    "top_decision_question", "decision_summary", "binding_sha256", "review_required",
)
_DESIGN_FACT_SOURCE_FIELDS = ("id", "kind", "format", "sha256", "bytes")
_MAX_FACTS = 1000
_FACT_ID = re.compile(r"\w[\w.-]{0,79}")
_SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _fact_id(value):
    return isinstance(value, str) and _FACT_ID.fullmatch(value) is not None and not _private_key(value)


def _fact_ids(values):
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(value for value in values[:_MAX_FACTS] if _fact_id(value)))


def _fact_label(value):
    if (isinstance(value, str) and len(value) <= 160 and value.isprintable()
            and not _LOCATION.search(value) and not _SOURCE_MARKER.search(value) and "\\" not in value and "/" not in value):
        return value
    return None


def _fact_entry(fact, dependencies):
    field = fact["field"]
    value = fact.get("canonical_value", fact.get("value"))
    if isinstance(value, str):
        value = None if field.endswith((".file_name", ".csv_name", ".sit_name", ".met_name")) else _fact_label(value)
    elif type(value) not in (int, float, bool) or (isinstance(value, float) and not math.isfinite(value)):
        value = None
    unit = fact.get("canonical_unit", fact.get("unit"))
    entry = {"field": field, "value": value, "unit": _fact_label(unit) or "", "depends_on": dependencies}
    source = mapping(fact.get("source"))
    source_id = source.get("source_id")
    if isinstance(source_id, str) and _SOURCE_ID.fullmatch(source_id) and not _SOURCE_MARKER.search(source_id):
        entry["source_id"] = source_id
    if identifiers := quantity_identifiers(fact):
        if "group" in fact["scope"]:
            identifiers["group"] = fact["scope"]["group"]
        entry["scope"] = {key: _fact_label(label) for key, label in identifiers.items()}
        checksum = source.get("sha256")
        if isinstance(checksum, str) and re.fullmatch(r"[0-9a-f]{64}", checksum):
            entry["sha256"] = checksum
    for key in ("page", "line", "column"):
        position = source.get(key)
        if (type(position) is int and position > 0) or (key == "column" and _fact_label(position)):
            entry[key] = position
    return entry


def _decision_references(report, ledger):
    decisions = {}
    pending = deque()
    for field, decision in mapping(report.get("decisions")).items():
        if not _fact_id(field):
            continue
        if isinstance(decision, str) and _fact_id(decision):
            decisions[field] = decision
            if decision not in ("A", "B", "C", "D", "E"):
                pending.append(decision)
        elif isinstance(decision, dict):
            entry = {key: decision[key] for key in ("fact", "level") if _fact_id(decision.get(key))}
            decisions[field] = entry
            if "fact" in entry:
                pending.append(entry["fact"])
    if "decisions" in report:
        ledger["decisions"] = decisions
    pending.extend(ref for ref in mapping(report.get("resolved")).values() if _fact_id(ref))
    conflicts = report.get("conflicts")
    if isinstance(conflicts, list):
        ledger["conflicts"] = []
        for conflict in conflicts:
            if not isinstance(conflict, dict):
                continue
            row = safe_evidence({key: conflict[key] for key in ("field", "message", "priority")
                                 if isinstance(conflict.get(key), str)})
            if _fact_id(conflict.get("selected")):
                row["selected"] = conflict["selected"]
                pending.append(row["selected"])
            if "facts" in conflict:
                row["facts"] = _fact_ids(conflict["facts"])
                pending.extend(row["facts"])
            ledger["conflicts"].append(row)
    return pending


def _index_design_facts(report, ledger):
    """Index decisions, conflicts, their dependencies and unapplied local quantities."""
    pending = _decision_references(report, ledger)
    records = report.get("facts")
    if not pending and not isinstance(records, list):
        return
    by_id = {}
    if isinstance(records, list):
        if len(records) > _MAX_FACTS:
            ledger["fact_index_incomplete"] = True
        for fact in records[:_MAX_FACTS]:
            if isinstance(fact, dict) and _fact_id(fact.get("id")):
                ref = fact["id"]
                by_id[ref] = fact if ref not in by_id else None
                if _fact_id(fact.get("field")) and quantity_identifiers(fact):
                    pending.append(ref)
    index = ledger["fact_index"] = {}
    seen = set()
    remaining_edges = 4 * _MAX_FACTS
    while pending:
        ref = pending.popleft()
        if ref in seen:
            continue
        seen.add(ref)
        fact = by_id.get(ref)
        if not fact or not _fact_id(fact.get("field")):
            ledger["fact_index_incomplete"] = True
            continue
        dependencies = _fact_ids(fact.get("depends_on"))
        if len(dependencies) > remaining_edges:
            ledger["fact_index_incomplete"] = True
            dependencies = dependencies[:remaining_edges]
        remaining_edges -= len(dependencies)
        index[ref] = _fact_entry(fact, dependencies)
        pending.extend(dependencies)


def _project_design_facts(raw_facts, *, include_groups=True):
    """Build redacted assumption ledger and compact summary for design_facts when present."""
    facts = mapping(raw_facts)
    if not facts:
        return {}, None
    assumptions_df = selected(facts, _DESIGN_FACT_ASSUMPTION_FIELDS)
    _index_design_facts(facts, assumptions_df)
    raw_sources = facts.get("sources")
    if isinstance(raw_sources, list):
        assumptions_df["sources"] = [
            {key: src[key] for key in _DESIGN_FACT_SOURCE_FIELDS
             if _fact_label(src.get(key)) is not None or (key == "bytes" and type(src.get(key)) is int)}
            for src in raw_sources if isinstance(src, dict)
        ]
    summary_df = {
        "source_count": facts["source_count"] if isinstance(facts.get("source_count"), int) else (
            len(raw_sources) if isinstance(raw_sources, list) else 0
        ),
        "fact_count": facts["fact_count"] if isinstance(facts.get("fact_count"), int) else (
            len(facts["facts"]) if isinstance(facts.get("facts"), list) else 0
        ),
        "conflict_count": facts["conflict_count"] if isinstance(facts.get("conflict_count"), int) else (
            len(facts["conflicts"]) if isinstance(facts.get("conflicts"), list) else 0
        ),
        "review_required": bool(facts.get("review_required", False)),
        **selected(facts, ("decision_summary", "top_decision_question", "binding_sha256")),
    }
    local_count = sum("scope" in entry for entry in assumptions_df.get("fact_index", {}).values())
    if local_count:
        summary_df["local_quantity_count"] = local_count
    groups = facts.get("group_briefs")
    if include_groups and isinstance(groups, list):
        for brief in groups[:16]:
            if not isinstance(brief, dict) or not brief:
                continue
            ledger, summary = _project_design_facts(brief, include_groups=False)
            group = _fact_label(brief.get("group"))
            assumptions_df.setdefault("group_briefs", []).append({"group": group, **ledger})
            summary_df.setdefault("group_briefs", []).append({"group": group, **summary})
    return assumptions_df, safe_evidence(summary_df)


def _private_key(key):
    """Return whether a field is source material or a sensitive locator/credential."""
    folded = key.casefold()
    if (re.sub(r"[\W_]+", "", folded) in _PRIVATE_ALIASES or _LOCATION.search(key) or _SOURCE_MARKER.search(key)
            or folded.endswith(("_path", "_paths", "_text", "_token", "_secret", "_password"))):
        return True
    # Also cover compound/camel-case forms such as sourcePath and rawPayload
    # without maintaining an ever-growing allowlist.
    parts = {part.casefold() for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+|[0-9]+", key)}
    return bool(parts & {"path", "paths", "token", "secret", "raw", "password"})


def safe_evidence(value):
    """Preserve deliverable data while dropping source material and host path references."""
    if isinstance(value, dict):
        return {key: safe_evidence(item) for key, item in value.items()
                if isinstance(key, str) and not _private_key(key)
                and not (key == "source" and ("max_active_kw" in value or "slope_length" in value))}
    if isinstance(value, (list, tuple)):
        return [safe_evidence(item) for item in value]
    if isinstance(value, str) and _SOURCE_MARKER.search(value):
        return "[source material omitted]"
    if isinstance(value, str) and _LOCATION.search(value):
        return "[location omitted]"
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("Delivery evidence must contain JSON-compatible values")


def selected(data, keys):
    return safe_evidence({key: data[key] for key in keys if key in data})


def _handoff_projection(handoff):
    projected = selected(handoff, ("status", "declarations", "missing_items", "review_items", "external_dependencies"))
    # Free-text sources can include a root-level file or a path immediately after a CJK label.
    for key, value in mapping(projected.get("declarations")).items():
        if isinstance(value, str) and _DECLARATION_LOCATION.search(value):
            projected["declarations"][key] = "[location omitted]"
    return projected


def _first_present(*values):
    """Return the first explicitly supplied non-None projection value."""
    for value in values:
        if value is not None:
            return value
    return None


def _layout_projection(result, key):
    layout = mapping(result.get("auto_layout_summary"))
    return _first_present(result.get(key), layout.get(key))


def _primary_econ_financials(result):
    economics = mapping(result.get("economics"))
    scenarios = economics.get("scenarios") or []
    if not isinstance(scenarios, list):
        return {}
    for label in (result.get("selected_scenario"), economics.get("selected_scenario"), economics.get("best_scenario")):
        if isinstance(label, str):
            for row in scenarios:
                if isinstance(row, dict) and row.get("label") == label:
                    return mapping(row.get("financials"))
    return mapping(mapping(scenarios[0]).get("financials")) if len(scenarios) == 1 else {}


def _headline_blocked(result):
    for gate in (result, mapping(result.get("verification_gate"))):
        if (str(gate.get("gate_status", "")).lower() == "red" or gate.get("status") == "red"
                or gate.get("eligible_for_headline") is False or gate.get("traffic_light") == "red"
                or gate.get("allow_investment_conclusion") is False or gate.get("suppress_financial_headlines") is True
                or gate.get("suppress_headline_economics") is True or gate.get("confidence_tier") == "blocked_diagnostic_only"):
            return True
    return False


def _calendar_projection(result, key):
    if key == "demand_charge_summary" and _headline_blocked(result):
        return None
    calendar = mapping(result.get("calendar_summary"))
    financial_calendar = mapping(get(result, "financials", "calendar_summary"))
    econ_calendar = mapping(_primary_econ_financials(result).get("calendar_summary"))
    return _first_present(result.get(key), calendar.get(key), financial_calendar.get(key), econ_calendar.get(key))


def _financial_projection(result, key):
    if _headline_blocked(result):
        return None
    financial = mapping(result.get("financials"))
    economics = mapping(result.get("economics"))
    econ_fin = _primary_econ_financials(result)
    for source in (
        result, financial, economics, econ_fin,
        mapping(financial.get("calendar_summary")), mapping(econ_fin.get("calendar_summary")),
    ):
        value = source.get(key)
        if isinstance(value, dict):
            return safe_evidence(value)
    return None


_GREENFIELD_REPLAY_NOTE = "Greenfield delivery archive (manifest.json + native project/weather/result files); not a python -m pvsyst_auto.replay revision bundle."


def encode(value):
    # Identify the archive format on the root manifest only, not on scoped evidence.
    if isinstance(value, dict) and value.get("schema") == "pvsyst.engineering_delivery.v1":
        value = {**value, "package_kind": "greenfield_engineering_delivery",
                 "replay_mode": "inspect_and_open_native_files", "replay_cli_supported": False,
                 "replay_note": _GREENFIELD_REPLAY_NOTE}
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def scoped(identity, key, payload):
    return encode({"design_identity": identity, key: payload})


def _saved_arrays(blocks: list[ObjectBlock]):
    native_keys = ("SubArrayId", "PVModule", "GInverter", "NoOrientation", "NoOrientation2", "NModSerie", "NStringCh",
                   "NInverter", "NInvMPPT", "PowerSharingInverterId", "RSCablagePC", "RSCablageCh", "ACWireLength", "ACWireNoSect")
    rows = []
    for block in blocks:
        if block.object_type != "pvSubArray":
            continue
        row = {key: block.fields[key][0][1] for key in native_keys if len(block.fields.get(key, [])) == 1}
        for key in ("SubArrayId", "NoOrientation", "NoOrientation2", "NModSerie", "NStringCh", "NInverter", "NInvMPPT", "PowerSharingInverterId"):
            if key in row and re.fullmatch(r"-?[0-9]+", row[key]):
                row[key] = int(row[key])
        rows.append(row)
    return rows


def _bom_estimate(rows):
    modules = {}
    ordinary_inverters = {}
    seen = set()
    for row in rows:
        if isinstance(row.get("NModSerie"), int) and isinstance(row.get("NStringCh"), int) and row.get("PVModule"):
            name = row["PVModule"]
            modules[name] = modules.get(name, 0) + row["NModSerie"] * row["NStringCh"]
        if isinstance(row.get("NInverter"), int) and row.get("GInverter"):
            name = row["GInverter"]
            group = row.get("PowerSharingInverterId", -1)
            if isinstance(group, int) and group >= 0:
                if group in seen:
                    continue
                seen.add(group)
            ordinary_inverters[name] = ordinary_inverters.get(name, 0) + row["NInverter"]
    return {"basis": "saved_subarrays", "modules_by_filename": modules, "inverters_by_filename": ordinary_inverters}


def engineering_documents(inventory, identity, result, spec, blocks, sidecars, *, prefix=""):
    docs = {}

    def write(role, member, value):
        member = prefix + member
        docs[member] = scoped(identity, role, value)
        inventory.document(role, member)

    evidence = mapping(result.get("design_evidence"))
    design = selected(evidence, _DESIGN_FIELDS)
    if result.get("grid_export_limit"):
        design["grid_export_limit"] = safe_evidence(result["grid_export_limit"])
    for relative in mapping(getattr(inventory, "projections", None)):
        checksum, size = inventory.delivered[relative]
        original = inventory.snapshots[relative.casefold()][0].sha256
        for section, key in ((design.get("design_input_sha256"), "met_name"), (design.get("weather"), "met_sha256"),
                             (design.get("weather"), "meteo_sha256"), (design.get("weather"), "sha256"),
                             (get(design, "grid_export_limit", "applied"), "variant_sha256")):
            if isinstance(section, dict) and section.get(key) == original:
                section[key] = checksum
                if key.endswith("sha256") and (size_key := key.removesuffix("sha256") + "bytes") in section:
                    section[size_key] = size
    metrics = selected(mapping(result.get("metrics")), _METRIC_FIELDS)
    summary = {"replay_note": _GREENFIELD_REPLAY_NOTE, "run_status": result.get("status"), "native_consumption_verified": result.get("native_consumption_verified") is True,
               "metrics": metrics, "design_evidence": design, **selected(result, ("design_summary", "utility_summary", "scene_summary",
                   "coordinate_frame", "geometry_audit", "diagnostics", "loss_baseline_disclosure", "electrical_shading_output", "native_roof_hourly_outputs"))}
    if result.get("wind_thermal_check") or get(result, "loss_baseline_disclosure", "thermal"):
        from ._pv_thermal import thermal_scope
        summary["thermal_scope"] = thermal_scope()
    # These are optional audit-ledger projections.  Keep precedence deterministic
    # and avoid manufacturing null fields for legacy runs.
    for key in ("cad_coverage", "gable_ridge", "zone_breakdown", "orientations", "orientation_summary",
                "orientation_count", "multi_orientation", "orientation_module_counts", "electrical_bom"):
        value = _layout_projection(result, key)
        if value is not None:
            summary[key] = safe_evidence(value)
    for key in ("load_profile_summary", "demand_charge_summary"):
        value = _calendar_projection(result, key)
        if value is not None:
            summary[key] = value
    for key in ("financing_summary", "tax_summary"):
        value = _financial_projection(result, key)
        if value is not None:
            summary[key] = value
    supplied = mapping(result.get("meter_validation"))
    comparison = result.get("meter_comparison", supplied.get("comparison"))
    settlement = result.get("meter_settlement", supplied.get("settlement"))
    if comparison is None and settlement is None and supplied:
        if any(key in supplied for key in ("cycles", "monthly_rows", "tariff_version", "period_totals")):
            settlement = supplied
        elif any(key in supplied for key in ("meter_scope", "meter_boundary", "matched_intervals", "paired_intervals")):
            comparison = supplied
    if comparison is not None or settlement is not None or supplied:
        from ._report_meter import build_meter_report_bundle
        bundle = build_meter_report_bundle(meter_comparison=comparison, meter_settlement=settlement).to_dict()
        if supplied.get("overall_status", supplied.get("status")) == "blocked":
            bundle["overall_status"] = "blocked"
        if _headline_blocked(result) and isinstance(bundle.get("settlement"), dict):
            settlement = bundle["settlement"]
            for key in ("annual_savings", "baseline_bill_total", "solar_bill_total", "storage_bill_total"):
                settlement.pop(key, None)
            for row in settlement.get("monthly_rows") or ():
                for key in ("total_savings", "baseline_bill", "solar_bill", "storage_bill"):
                    row.pop(key, None)
        summary["meter_validation"] = safe_evidence(bundle)
        write("meter_validation", "engineering/meter_validation.json", summary["meter_validation"])
    else:
        # Record absence in the summary without changing legacy inventory coverage.
        summary["meter_validation"] = {"status": "not_provided"}
    facts = mapping(result.get("design_facts"))
    bound = mapping(evidence.get("source_report"))
    if isinstance(bound.get("facts"), list) and not isinstance(facts.get("facts"), list):
        recorded_hash(facts.get("binding_sha256"), bound.get("binding_sha256"))
        facts = {**facts, **bound}
    design_facts_doc, design_facts_summary = _project_design_facts(facts)
    if design_facts_summary is not None:
        summary["design_facts_summary"] = design_facts_summary
    write("engineering_summary", "engineering/summary.json", safe_evidence(summary))
    issues = selected(result, ("warnings", "issues", "recovery"))
    declared = selected(spec, ("scope", "purpose", "year", "target_dc_kw", "tilt", "azimuth", "auto_sizing", "monthly_albedo",
                               "losses", "loss_model", "capacity", "electrical_design", "subarrays", "input_provenance", "shading_mode"))
    assumptions = {"declared": declared, **issues,
                   "design_limitations": design.get("limitations", []),
                   "roof": selected(mapping(result.get("roof_evidence")), ("geometry_basis", "input_geometry_level", "modeled_geometry_level",
                                                                         "missing_geometry", "approximations")),
                   "input_handoff": _handoff_projection(mapping(result.get("input_handoff"))),
                   "design_facts": design_facts_doc}
    write("assumptions_and_gaps", "engineering/assumptions.json", assumptions)

    physical = selected(result, ("physical_effects", "scene_summary", "projection_reports", "coordinate_frame", "geometry_audit"))
    # Keep the same layout audit ledgers in the physical projection as in the
    # engineering summary, but do not duplicate calendar/financial summaries.
    for key in ("cad_coverage", "gable_ridge", "orientations", "orientation_summary",
                "orientation_count", "multi_orientation", "orientation_module_counts", "electrical_bom"):
        value = _layout_projection(result, key)
        if value is not None:
            physical[key] = safe_evidence(value)
    if physical:
        write("physical_inventory", "engineering/physical.json", physical)
    else:
        inventory.note("physical_inventory", False, "not_provided")
    for key in _PHYSICAL_FIELDS:
        if key in result and result[key] is not None:
            write(key, f"engineering/{key}.json", safe_evidence(result[key]))
        else:
            inventory.note(key, False, "not_provided")

    saved = _saved_arrays(blocks)
    engineering = selected(result, _WIRING_FIELDS)
    engineering.update(selected(mapping(result.get("cabling_feedback")), (*_WIRING_FIELDS, "status", "resimulation", "final_variant")))
    for key, value in selected(mapping(result.get("cabling")), _WIRING_FIELDS).items():
        engineering.setdefault(key, value)
    if isinstance(get(result, "utility_summary", "subarray_allocations"), list):
        engineering["modeled_allocations"] = safe_evidence(result["utility_summary"]["subarray_allocations"])
    if spec.get("string_layout"):
        engineering["declared_string_layout"] = safe_evidence(spec["string_layout"])
    if saved:
        engineering["saved_subarrays"] = safe_evidence(saved)
        engineering["saved_equipment_counts"] = safe_evidence(_bom_estimate(saved))
    for role, keys in (("string_schedule", ("string_layout", "string_mapping", "declared_string_layout", "modeled_allocations")),
                       ("electrical_bom", ("electrical_bom", "bom")),
                       ("routed_wiring", ("wiring_summary", "wire_schedule", "cabling_summary"))):
        if any(engineering.get(key) for key in keys) or (role == "routed_wiring" and result.get("routed_network")):
            inventory.note(role, False, "included", relative=prefix + ("engineering/routed_network.json" if role == "routed_wiring"
                           and result.get("routed_network") else "engineering/strings_bom_wiring.json"))
        else:
            inventory.note(role, False, "not_provided", reason="No such delivered engineering schedule was reported")
    if engineering:
        write("electrical_inventory", "engineering/strings_bom_wiring.json", engineering)

    for member, (sidecar, source) in sidecars.items():
        projected = {"original_sha256": source.sha256, "component_sha256": digest(sidecar.get("sha256") or
                     get(sidecar, "artifacts", "component", "sha256")), "evidence": selected(sidecar, _SOURCE_FIELDS)}
        write("component_provenance", member, projected)
    return docs


def _same_run(row, identity):
    return isinstance(row, dict) and all(
        isinstance(row.get(key), str) and isinstance(identity.get(key), str)
        and row[key].casefold() == identity[key].casefold() for key in ("project", "variant")
    )


def _comparison_digest(record):
    return recorded_hash(record.get("design_digest"), get(record, "design_identity", "design_digest"))


def _scenario_matches(row, identity, csv_name):
    if not (_same_run(row, identity) and isinstance(csv_name, str) and csv_name.casefold().endswith(".csv")
            and isinstance(row.get("csv_name"), str) and row["csv_name"].casefold() == csv_name.casefold()):
        return False
    try:
        claimed = _comparison_digest(row)
        return claimed is None or claimed == digest(identity.get("design_digest"))
    except ValueError:
        return False


def comparison_documents(inventory, identity, comparison):
    if comparison is None:
        inventory.note("comparison", False, "not_provided")
        return {}
    raw_digest = _comparison_digest(comparison)
    if raw_digest is not None and raw_digest != digest(identity.get("design_digest")):
        raise ValueError("Comparison design digest does not match the delivery design")
    scenarios = comparison.get("scenarios")
    is_native = comparison.get("operation") == "engineering_scenario_comparison"
    binding = "design_digest" if raw_digest else "caller_supplied"
    if is_native:
        available = {item.get("project", identity["project"]): Path(item["relative"]).name for item in inventory.coverage
                     if item["role"] == "csv" and item["state"] == "included"}
        candidates = identity.get("shards", [identity])
        matched = False
        for row in scenarios if isinstance(scenarios, list) else ():
            for child in candidates:
                if not _same_run(row, child):
                    continue
                if not _scenario_matches(row, child, available.get(child["project"])):
                    raise ValueError("Comparison scenario CSV or design digest does not match the delivered native run")
                matched = True
        if not matched:
            raise ValueError("Comparison does not reference the delivered native run")
        binding = "scenario_project_variant_csv"
        if comparison.get("historical_input_binding_verified") is True:
            files = mapping(comparison.get("report_files"))
            artifacts = mapping(comparison.get("artifacts"))
            json_path = artifacts.get("json")
            verified_stem = Path(inventory.workspace.bind("Results", json_path, ".json")).stem if json_path else None
            for key, extension in (("csv", ".csv"), ("markdown", ".md")):
                value, checksum = artifacts.get(key), files.get(key)
                if value and checksum and verified_stem:
                    location = inventory.workspace.bind("Results", value, extension)
                    if Path(location).stem.casefold() != verified_stem.casefold():
                        raise ValueError("Comparison report files do not share their recorded report name")
                    inventory.add("comparison_" + key, "Results", value, extension, required=False, expected=digest(checksum))
    output = selected(comparison, ("operation", "status", "historical_input_binding_verified", "summary", "metrics", "review_items",
                                  "changes", "differences", "delta", "deltas", "comparison_table", "annual_kpis", "warnings", "issues"))
    if isinstance(scenarios, list):
        output["scenarios"] = [selected(row, ("project", "variant", "label", "design_digest", "status", "summary"))
                               for row in scenarios if isinstance(row, dict)]
    output["binding"] = binding
    path = "engineering/comparison.json"
    inventory.document("comparison", path)
    return {path: scoped(identity, "comparison", output)}
