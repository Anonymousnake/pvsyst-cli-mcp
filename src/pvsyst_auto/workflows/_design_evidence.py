"""Separate declared site assumptions from the inputs actually bound to a design."""
from __future__ import annotations

from pathlib import Path

from pvsyst_auto.components.source_evidence import inspected_source_evidence
from pvsyst_auto.results import fingerprint
from ._design_grid_limit import terminal_request

RECONSTRUCTION_WARNING = "Reconstructed component models require review of source fields, defaults and site wiring."
_TEMPERATURE_OPTIONS = {"DesignTempMin": "min_ambient_c", "TempOperMin": "min_operating_c", "TempOperMax": "max_operating_c"}
_OND_FIELDS = ("phases", "NbMPPT", "NbInputs", "IDCMax", "IMaxDC", "IscMaxMain", "IscMaxSec", "PMaxOUT")


def validate_input_provenance(record):
    labels = {"measured", "inverse_transposition", "reanalysis", "gap_filled", "synthetic", "tmy"}
    allowed = {"weather_sources", "temperature_basis", "geometry_basis", "site_row_count", "site_plane_count", "notes"}
    if not isinstance(record, dict) or record.keys() - allowed:
        raise ValueError("Expected a design input provenance object with only documented declarations")
    sources = record.get("weather_sources", [])
    if not isinstance(sources, list) or len(sources) > len(labels) or any(not isinstance(s, str) or s not in labels for s in sources):
        raise ValueError("Invalid weather_sources. Choose from " + ", ".join(sorted(labels)))
    if record.get("geometry_basis", "unknown") not in ("as_built", "equivalent", "unknown"):
        raise ValueError("Unknown geometry_basis")
    for key in ("site_row_count", "site_plane_count"):
        if key in record and (type(record[key]) is not int or record[key] <= 0):
            raise ValueError(f"{key} must be a positive integer")
    for key, limit in (("temperature_basis", 500), ("notes", 1000)):
        if key in record and (not isinstance(record[key], str) or not record[key].isprintable() or len(record[key]) > limit):
            raise ValueError(f"{key} must be printable text of at most {limit} characters")


def _component(store, kind, selected):
    name, library = Path(selected["name"]).name, selected.get("library", "workspace")
    sha = selected.get("sha256")
    if not sha and selected.get("path"):
        sha = fingerprint(selected["path"])
    evidence = inspected_source_evidence(store.components, name, library, sha) if sha else {}
    fields = (selected.get("electrical") or {}).get("fields", {})
    keys = _OND_FIELDS if kind == "OND" else ("Technol",)
    statuses = evidence["field_status"] if isinstance(evidence.get("field_status"), dict) else {}
    limits = {}
    for key in keys:
        item = fields.get(key) or {}
        limits[key] = {"value": item.get("value"), "unit": item.get("unit"), "status": item.get("status", "unknown"),
                       "source": statuses.get(key, "unverified")}
    return {"name": name, "library": library, "sha256": sha,
            "classification": evidence.get("classification", "unverified"),
            "artifact_origin": evidence.get("artifact_origin", "unverified"),
            "defaulted_fields": sorted(k for k, v in statuses.items() if v == "defaulted"), "fields": limits}


def design_evidence(store, spec, components):
    """Use the requested source path, never infer measurements from a file name."""
    mode = spec["weather"]["mode"]
    declared = spec.get("input_provenance") or {}
    if spec.get("capacity") is not None:
        sources = dict.fromkeys(_TEMPERATURE_OPTIONS, "capacity")
        basis = spec["capacity"].get("design_basis")
    elif spec.get("electrical_design") is not None:
        sources = dict.fromkeys(_TEMPERATURE_OPTIONS, "electrical_design.temperatures")
        basis = (spec["electrical_design"].get("temperatures") or {}).get("min_ambient_basis")
    else:
        opts = spec.get("auto_sizing") or {}
        sources = {key: f"auto_sizing.{option}" if option in opts else "sizing_default"
                   for key, option in _TEMPERATURE_OPTIONS.items()}
        basis = declared.get("temperature_basis")
    equipment = {k: _component(store, k, components[k]) for k in ("PAN", "OND")}
    terminal = terminal_request(spec.get("inverter_limit"))
    return {
        **({"inverter_limit": dict(spec["inverter_limit"]), "inverter_terminal": terminal} if terminal else {}),
        "declared": declared,
        "temperature_sources": sources,
        "temperature_basis": basis,
        "weather": {"mode": mode, "source": {"open_meteo": "ERA5", "nasa_power": "NASA POWER",
                     "pvgis_tmy": "PVGIS TMY", "synthetic_from_site": "synthetic"}.get(mode, "unverified")},
        "components": equipment,
        "reconstructed_components": [k for k, item in equipment.items() if item["artifact_origin"] in ("synthesis", "template_reconstruction")],
        "engineering_grade_eligible": False,
        "limitations": ["Site applicability, MPPT current limits and field wiring require independent verification.",
                        "Geometry and downtime reflect the model. Actual shading and event coverage are unverified."],
    }


def bind_design_evidence(result: dict, evidence: dict | None, weather_report: dict | None) -> None:
    """Record effective equipment, weather, geometry and event coverage in the run manifest."""
    if not evidence:
        return
    result["design_evidence"] = evidence
    if evidence.get("reconstructed_components"):
        result["warnings"].append(RECONSTRUCTION_WARNING)
    if evidence.get("design_digest"):
        result["design_digest"] = evidence["design_digest"]
    for kind, component in evidence["components"].items():
        sha = component["sha256"]
        actual = (result.get("inputs") or {}).get(kind, {}).get("sha256")
        if sha and actual != sha:
            result["issues"].append({"field": kind, "message": "Component changed since design selection"})
    weather = evidence["weather"]
    if weather_report:
        weather["csv_data_source"] = (weather_report.get("metadata") or {}).get("#Data Source")
    weather["manifest_verified"] = weather_report is not None
    weather["native_met_load_status"] = "not_checked"
    weather["simulation_readback_status"] = "not_run"
    for key in ("site_name", "met_name"):
        if asset := (result.get("inputs") or {}).get(key):
            weather[key] = Path(asset["path"]).name
    plan = result.get("capacity_plan") or {}
    if plan.get("electrical_checks"):
        evidence["electrical_checks"] = plan["electrical_checks"]
    layout = result.get("utility_summary") or {}
    geometry = {k: plan[k] for k in ("module_count", "string_count", "inverter_count") if k in plan}
    if layout:
        from pvsyst_auto.workflows._spatial_evidence import spatial_coverage
        geometry.update(spatial_coverage(layout, plan, result.get("scope")))
        geometry["field_type"] = layout["field_type"]
        if layout.get('fixed_planes'):
            geometry['plane_count'] = geometry['orientation_count'] = len(layout['fixed_planes'])
        geometry["obstacle_count"] = layout.get("obstacle_count")
        if layout.get("dome") and layout.get("include_3d_scene"):
            geometry["row_count"] = layout["shed_count"]
            geometry["plane_count"] = 2 * layout["shed_count"]
        elif layout.get("include_3d_scene") and layout.get("ground_3d_layout"):
            geometry["table_count"] = layout["ground_3d_layout"].get("table_count")
    elif not result.get("scope"):
        geometry["field_type"] = "fixed_unshaded_grid"
        geometry["orientation_count"] = 1
        geometry.update(representation="fixed_plane", site_geometry_verified=False, native_module_layout=False,
                        unmodeled=["Near shading and site obstacle coverage unverified"])
    for key in ("row_count", "plane_count"):
        site = evidence["declared"].get("site_" + key)
        if site is not None and geometry.get(key) is not None:
            geometry[key + "_delta_vs_site"] = geometry[key] - site
    evidence["modeled_geometry"] = geometry
    evidence["unavailability"] = (result.get("loss_baseline_disclosure") or {}).get("unavailability")
