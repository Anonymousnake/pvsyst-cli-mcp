"""Recipient-facing scope of the bound artifacts, separate from native completeness."""
from __future__ import annotations

import hashlib
import math

from ._handover_documents import encode, safe_evidence, selected
from ._handover_inputs import get, mapping, recorded_hash
from ._handover_monthly import monthly_ac


_SCOPE = "engineering/handover_scope.json"
_MONTHLY = "engineering/monthly_ac.csv"


def eligible_greenfield(identity, result, spec):
    scopes = [record["scope"] for record in (spec, result, mapping(get(result, "preview", "simulation"))) if "scope" in record]
    if any(scope not in ("fixed_unshaded_grid", "ground_sheds", "ground_dome") for scope in scopes):
        return False
    if identity["kind"] == "house":
        return result.get("operation") in (None, "engineering_house", "house_task")
    return identity["kind"] == "design" and result.get("operation") in (None, "engineering_run", "simulate_design")


def _role(state, reason, evidence=()):
    return {"state": state, "reason": reason, **({"evidence": evidence} if evidence else {})}


def _members(inventory, documents, *roles, binding="recorded_sha256"):
    evidence = []
    for row in inventory.coverage:
        if row["role"] not in roles or row["state"] != "included" or not row.get("relative"):
            continue
        relative = row["relative"]
        if relative in documents:
            sha = hashlib.sha256(documents[relative]).hexdigest()
        else:
            if row.get("binding") != binding or relative not in inventory.delivered:
                continue
            sha, size = inventory.delivered[relative]
            snap, archived = inventory.snapshots.get(relative.casefold(), (None, False))
            if not archived or snap.relative != relative or (sha, size) != (row.get("sha256"), row.get("bytes")):
                continue
        member = {"relative": relative, "sha256": sha}
        if member not in evidence:
            evidence.append(member)
    return evidence


def _reference(label, *digests):
    try:
        checksum = recorded_hash(*digests)
    except ValueError:
        return _role("missing", f"Resolve inconsistent or invalid {label} hashes and supply authorized originals separately.")
    if not checksum:
        return _role("missing", f"No bound {label}. Obtain permission and transfer originals with checksums separately.")
    return _role("reference_only", f"Only a recorded {label} digest. Transfer authorized originals separately and verify it.",
                 [{"sha256": checksum}])


def _public_identity(identity):
    public = selected(identity, ("kind", "project", "variant", "year"))
    key = "run_manifest_sha256" if identity.get("kind") == "engineering_revision" else "design_digest"
    try:
        checksum = recorded_hash(identity.get(key))
    except ValueError:
        checksum = None
    if checksum:
        public[key] = checksum
    return public


def _sources(result, csv_sha):
    inputs = mapping(get(result, "design_evidence", "design_input_sha256"))
    preview = mapping(get(result, "preview", "simulation"))
    run_inputs = mapping(preview.get("inputs")) if csv_sha and get(preview, "metrics", "sha256") == csv_sha else {}
    return {
        "original_weather": _reference("weather source", inputs.get("csv_name"),
                                       get(result, "input_assets", "weather_source", "sha256"),
                                       get(result, "inputs", "weather_source", "sha256"),
                                       get(run_inputs, "weather_source", "sha256")),
        "weather_provenance": _reference("weather manifest", inputs.get("weather_manifest_name"),
                                         get(result, "input_assets", "weather_manifest", "sha256"),
                                         get(result, "inputs", "weather_manifest", "sha256"),
                                         get(run_inputs, "weather_manifest", "sha256"),
                                         get(result, "guards", "weather_manifest")),
        "sources": _reference("design source set", inputs.get("design_sources"),
                              get(result, "design_evidence", "source_report", "binding_sha256"),
                              get(result, "design_facts", "binding_sha256")),
    }


def _parameters(result, spec, monthly):
    basis = {
        "stc": "STC wiring loss settings are design-point percentages, not annual losses.",
        "rated_ac": "Rated AC cable loss is a separate design point, not an STC setting or annual energy.",
        "annual": "Annual modeled AC cable loss requires its own loss channel, not the boundary difference.",
        "geometry": "Cable lengths are model inputs, not surveyed routes. Geometry and shading remain unverified.",
    }
    bom = mapping(get(result, "electrical_bom", "summary"))
    saved = mapping(get(result, "loss_baseline_disclosure", "dc_wiring"))
    metrics = mapping(result.get("metrics"))
    values = {
        "declared_dc_wiring_loss_stc_pct": get(spec, "losses", "dc_wiring_loss_pct"),
        "saved_dc_wiring_loss_stc_pct": saved.get("loss_pct") if saved.get("saved_mode") == "percent" else None,
        "declared_ac_cable_length_m": get(spec, "ac_cabling", "length_m"),
        "bom_dc_loss_stc_pct": bom.get("dc_loss_stc_pct"),
        "bom_rated_ac_loss_pct": bom.get("ac_loss_pct"),
    }
    if monthly.get("verified_loss_channel") == "EACOhmL" and monthly["source_sha256"] == metrics.get("sha256"):
        values["recorded_annual_ac_cable_loss_kwh"] = metrics.get("ac_cable_loss_kwh")
    return {"basis": basis, "recorded_values": {key: value for key, value in values.items()
                                                  if type(value) is int or type(value) is float and math.isfinite(value)}}


def _has_records(value):
    if isinstance(value, dict):
        return bool(value) and value.get("status") not in ("missing", "not_assessed", "not_provided", "unavailable")
    return isinstance(value, list) and bool(value)


def _roles(inventory, result, spec, documents):
    def evidence(*roles):
        return _members(inventory, documents, *roles)

    csv_members = evidence("csv")
    roles = _sources(result, csv_members[0]["sha256"] if len(csv_members) == 1 else None)
    for role, source, supplied, absent in (
        ("native_report", "pdf", "Native PDF only; its contents have not been assessed.", "Supply the run-bound native PDF."),
        ("hourly_results", "csv", "Target CSV only; presence does not verify annual coverage. See monthly_ac.", "Supply a run-bound result CSV."),
        ("native_weather", "meteo", "Native MET input, not the original weather observations.", "Verify and supply the run MET."),
        ("assumptions", "assumptions_and_gaps", "Recorded assumptions and gaps only.", "Supply a reviewed assumptions register."),
    ):
        members = evidence(source)
        if members:
            roles[role] = _role("included", supplied, members)
        elif copies := _members(inventory, documents, source, binding="workspace_snapshot"):
            roles[role] = _role("not_assessed", "Packaged copy lacks a recorded run digest. " + absent, copies)
        else:
            roles[role] = _role("missing", absent)

    variant = evidence("native_variant")
    modules, inverters = evidence("PAN"), evidence("OND")
    equipment = modules + inverters
    component_rows = [row for row in inventory.coverage if row["role"] in ("PAN", "OND")]
    if modules and inverters and len(equipment) == len(component_rows):
        roles["equipment"] = _role("included", "Native component models, not a procurement or quantity approval.", equipment)
    else:
        roles["equipment"] = _role("reference_only" if equipment or variant else "missing",
                                   "Verify all component references and supply the procurement schedule.", equipment + variant)
    equipment_list = evidence("electrical_bom")
    roles["procurement"] = _role("reference_only" if equipment_list else "missing",
                                 "Obtain a checked procurement schedule; modeled quantities are not an order.", equipment_list)
    schedules = (result, mapping(result.get("cabling")), mapping(result.get("cabling_feedback")))
    has_schedule = _has_records(spec.get("string_layout")) or any(
        _has_records(record.get(key)) for record in schedules for key in ("string_layout", "string_mapping", "wire_schedule"))
    wiring = evidence("string_schedule", "routed_wiring") if has_schedule else []
    circuit_model = evidence("electrical_inventory") or variant
    roles["wiring"] = _role("included" if wiring else "reference_only" if circuit_model else "missing",
                            "Check modeled circuits against a field wiring schedule. No terminal assignment is certified.",
                            wiring or circuit_model)
    layout = evidence("scene")
    for role in ("physical_layout", "placement"):
        if _has_records(result.get(role)):
            layout += evidence(role)
    roles["physical_layout"] = _role("reference_only" if layout else "missing",
                                     "Obtain surveyed layout and shading evidence; aggregate circuits do not establish geometry.", layout)
    checks = evidence("device_check") if _has_records(safe_evidence(result.get("device_check"))) else []
    if _has_records(safe_evidence(get(result, "design_evidence", "electrical_checks"))):
        checks += evidence("engineering_summary")
    roles["electrical_checks"] = _role("included" if checks else "missing",
                                       "Obtain independent electrical and protection review; model checks are not approval.", checks)
    roles.update({
        "terminal_schedule": _role("missing", "Supply verified string-to-terminal assignments and field terminations."),
        "owner_pdf": _role("missing", "Check owner-required PDF contents separately; sidecars are not embedded in the native PDF."),
        "originals_authorization": _role("missing", "Obtain permissions before transferring weather and owner originals."),
        "structural_signoff": _role("missing", "Obtain signed structural checks for the actual supports and site."),
        "geometry_and_shading": _role("not_assessed", "Verify support heights, row spacing, obstructions and shading on site."),
    })
    return roles


def add_handover_scope(inventory, identity, result, spec, context, documents) -> dict:
    """Add optional, indexed evidence without changing the native package requirements."""
    roles = _roles(inventory, result, spec, documents)
    data, details = monthly_ac(inventory, identity, result, spec, context)
    if data is not None:
        documents[_MONTHLY] = data
        inventory.document("monthly_ac", _MONTHLY)
        roles["monthly_ac"] = {"state": "included", "evidence": _members(inventory, documents, "monthly_ac"), **details}
    else:
        roles["monthly_ac"] = {"state": "missing", **details}
    missing = [name for name, role in roles.items() if role["state"] == "missing"]
    summary = {"owner_acceptance": "not_assessed", "document": _SCOPE, "missing": missing, "run_status": result.get("status"),
               "monthly_ac": roles["monthly_ac"]["state"], "details": {name: roles[name]["reason"] for name in missing}}
    document = {
        "schema": "pvsyst.handover_scope.v1", "owner_acceptance": "not_assessed", "engineering_approval": "not_assessed",
        "identity": _public_identity(identity),
        "run_status": result.get("status"), "roles": roles, "missing": missing,
        "parameters": _parameters(result, spec, details),
        "scope": "Native package completeness does not establish owner acceptance or close outstanding review items.",
    }
    documents[_SCOPE] = encode(document)
    inventory.document("handover_scope", _SCOPE)
    return summary
