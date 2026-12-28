"""Recipient-facing scope of the bound artifacts, separate from native completeness."""
from __future__ import annotations

import hashlib
import json
import math

from ._handover_constraints import compact_decision, physical_decision
from ._handover_documents import encode, safe_evidence, selected
from ._handover_evidence import readiness_summary, review_documents
from ._handover_inputs import get, mapping, recorded_hash
from ._handover_monthly import ac_schedules
from ._owner_settlement import handover_settlement, settlement_periods


_SCOPE = "engineering/handover_scope.json"
_MONTHLY = "engineering/monthly_ac.csv"
_HOURLY = "engineering/hourly_ac.csv"
_SETTLEMENT = "engineering/owner_settlement.csv"
_SUMMARY = "engineering/summary.json"
_REVIEW = {"design_basis": "engineering/design_basis.json", "terminal_schedule": "engineering/terminal_schedule.json"}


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
        return {**_role("missing", f"Resolve inconsistent or invalid {label} hashes and supply authorized originals separately."),
                "binding_conflict": True}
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
    same_run = csv_sha and get(preview, "metrics", "sha256") == csv_sha and all(
        preview[key] == result[key] for key in ("working_project", "working_variant", "design_digest", "year")
        if key in preview and key in result)
    if get(preview, "metrics", "year") not in (None, get(result, "metrics", "year")):
        same_run = False
    run_inputs = mapping(preview.get("inputs")) if same_run else {}

    def original(assets):
        station = get(assets, "weather_station_original", "sha256")
        return station if station is not None else get(assets, "weather_source", "sha256")

    return {
        "original_weather": _reference("weather source", inputs.get("csv_name"),
                                       original(result.get("input_assets")), original(result.get("inputs")), original(run_inputs)),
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
        ("hourly_results", "csv", "Target CSV only; see hourly_ac and monthly_ac for annual coverage.", "Supply a run-bound result CSV."),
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
    monthly, hourly = ac_schedules(inventory, identity, result, spec, context)
    bound = not identity.get("historical_binding_missing") and identity.get("historical_binding_status") in (None, "verified_run_hashes")
    decision = physical_decision(result, spec, hourly[1] if bound else {})
    schedules = [("monthly_ac", _MONTHLY, monthly), ("hourly_ac", _HOURLY, hourly)]
    settlement = handover_settlement(result, spec, hourly, bound)
    if settlement is not None:
        schedules.append(('owner_settlement', _SETTLEMENT, settlement))
        data, details = settlement
        if data is not None:
            source = {key: details[key] for key in ('source_csv', 'source_sha256')}
            for role, table in settlement_periods(details):
                schedules.append((role, f'engineering/{role}.csv', (table, source)))
        decision.setdefault('physical_checks', {})['owner_settlement_check'] = {
            key: value for key, value in details.items() if key != 'source_csv'}
        decision.update(review_required=True, recommendation_withheld=True, recommendation='withheld',
                        quote='withheld', construction='withheld')
    compact = compact_decision(decision)
    if compact and _SUMMARY in documents:
        envelope = json.loads(documents[_SUMMARY])
        if envelope.get("design_identity") != identity or not isinstance(envelope.get("engineering_summary"), dict):
            raise ValueError("Engineering summary belongs to another run")
        envelope["engineering_summary"].update(compact)
        documents[_SUMMARY] = encode(envelope)
    roles = _roles(inventory, result, spec, documents)
    for name, path, (data, details) in schedules:
        if data is not None:
            documents[path] = data
            inventory.document(name, path)
            roles[name] = {"state": "included", "evidence": _members(inventory, documents, name), **details}
        else:
            roles[name] = {"state": "missing", **details}
    public = _public_identity(identity)
    roles["design_basis"] = _role("missing", "Supply parameters or source facts bound to the recorded run and design.")
    projections = review_documents(public, result, roles) if bound else {}
    for name, projection in projections.items():
        path = _REVIEW[name]
        documents[path] = encode(projection)
        inventory.document(name, path)
        roles[name] = _role("reference_only", projection["limitations"], _members(inventory, documents, name))
    missing = [name for name, role in roles.items() if role["state"] == "missing"]
    definitions = _members(inventory, documents, "sfi")
    snapshots = definitions or _members(inventory, documents, "sfi", binding="workspace_snapshot")
    readiness = readiness_summary(public, result, roles, compact, snapshots, bound and bool(definitions))
    summary = {"owner_acceptance": "not_assessed", "document": _SCOPE, "missing": missing, "run_status": result.get("status"),
               "readiness": readiness,
               **{name: roles[name]['state'] for name, path, schedule in schedules},
               "details": {name: roles[name]["reason"] for name in missing}, **compact}
    document = {
        "schema": "pvsyst.handover_scope.v1", "owner_acceptance": "not_assessed", "engineering_approval": "not_assessed",
        "identity": public, "readiness": readiness, **decision,
        "run_status": result.get("status"), "roles": roles, "missing": missing,
        "parameters": _parameters(result, spec, roles["monthly_ac"]),
        "material_scope": {
            "originals_transferred": False, "redistribution_permission": "not_assessed",
            "references_only": [name for name in ("original_weather", "weather_provenance", "sources")
                                if roles[name]["state"] == "reference_only"],
            "limitations": "Manifest entries identify packaged run files and derived evidence, not rights to redistribute. "
                           "Obtain authorized originals separately and compare recorded hashes. Sidecars do not establish PDF content.",
        },
        "scope": "Native package completeness does not establish owner acceptance, hard inverter enforcement "
                 "or settlement. E_Grid is signed native injection, not a verified owner account.",
    }
    documents[_SCOPE] = encode(document)
    inventory.document("handover_scope", _SCOPE)
    return summary


def verify_scope(inventory, summary, documents):
    """Verify the same scope and evidence references for a preview and a written ZIP."""
    if summary.get("document") != _SCOPE or _SCOPE not in documents:
        raise ValueError("Missing handover scope")
    scope = json.loads(documents[_SCOPE])
    if (scope.get("schema") != "pvsyst.handover_scope.v1" or scope.get("owner_acceptance") != "not_assessed"
            or scope.get("engineering_approval") != "not_assessed" or compact_decision(scope) != compact_decision(summary)
            or any(scope.get(key) != summary.get(key) for key in ("run_status", "owner_acceptance", "missing", "readiness"))):
        raise ValueError("Conflicting handover decisions")
    roles = scope["roles"]
    if _SUMMARY in documents and "physical_checks" in summary:
        engineering = json.loads(documents[_SUMMARY]).get("engineering_summary")
        if not isinstance(engineering, dict) or compact_decision(engineering) != compact_decision(summary):
            raise ValueError("Conflicting engineering summary decisions")
    if summary.get("hourly_ac") != summary.get("monthly_ac"):
        raise ValueError("Hourly and monthly AC schedules must share a verified source")
    sources = _members(inventory, documents, "csv")
    paths = {"monthly_ac": _MONTHLY, "hourly_ac": _HOURLY, **_REVIEW}
    check = get(summary, 'physical_checks', 'owner_settlement_check')
    if check is not None or 'owner_settlement' in roles or 'owner_settlement' in summary or _SETTLEMENT in documents:
        paths['owner_settlement'] = _SETTLEMENT
        role = roles.get('owner_settlement', {})
        if (not check or check.get('native_settlement_verified') is not False or not summary.get('recommendation_withheld')
                or check != {key: value for key, value in role.items() if key not in ('state', 'evidence', 'source_csv')}):
            raise ValueError('Conflicting owner settlement evidence')
        if _SETTLEMENT in documents:
            if (check.get('status') != 'comparison_only' or check.get('csv_sha256') != role.get('source_sha256')
                    or check.get('schedule_sha256') != hashlib.sha256(documents[_SETTLEMENT]).hexdigest()):
                raise ValueError('Conflicting owner settlement digest')
            for name, expected in settlement_periods(check):
                paths[name] = f'engineering/{name}.csv'
                if documents.get(paths[name]) != expected:
                    raise ValueError('Conflicting owner settlement totals')
        elif check.get('status') != 'unverified':
            raise ValueError('Missing owner settlement schedule')
    for role, path in paths.items():
        state = roles[role]["state"]
        if role not in _REVIEW and state != summary.get(role):
            raise ValueError("Conflicting AC schedule status")
        expected = "reference_only" if role in _REVIEW else "included"
        present = path in documents
        included = [(row["role"], row.get("relative")) for row in inventory.coverage
                    if row["state"] == "included" and (row["role"] == role or row.get("relative") == path)]
        if state != (expected if present else "missing") or included != ([(role, path)] if present else []):
            raise ValueError("Missing or unexpected handover evidence")
        if present:
            if role not in _REVIEW and sources != [{"relative": roles[role]["source_csv"], "sha256": roles[role]["source_sha256"]}]:
                raise ValueError("Disconnected AC source reference")
            member = [{"relative": path, "sha256": hashlib.sha256(documents[path]).hexdigest()}]
            if roles[role].get("evidence") != member:
                raise ValueError("Incorrect handover evidence digest")
    for role in roles.values():
        for entry in role.get("evidence", ()):
            path = entry.get("relative")
            if path is None:
                continue
            checksum = hashlib.sha256(documents[path]).hexdigest() if path in documents else inventory.delivered.get(path, (None,))[0]
            if not checksum or checksum != entry.get("sha256"):
                raise ValueError("Handover evidence does not match package bytes")
