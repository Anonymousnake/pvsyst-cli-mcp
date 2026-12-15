"""Single-project planning, weather preparation and native design execution."""
from __future__ import annotations
import re
import subprocess
from pathlib import Path
from pvsyst_auto.validation import (append_issue as _issue, is_finite_number as _is_number, is_printable_text as _is_text,
    is_strict_int as _is_int)
from pvsyst_auto.native.cli import PVsystError, validate_report_pages
from pvsyst_auto.native.profile import EXPECTED_WORKSPACE_BASENAME, resolve_profile
from pvsyst_auto.engineering.review import discover_design_inputs
from pvsyst_auto.engineering.sizing import NUMBERS as CAPACITY_NUMBERS, REQUEST_KEYS, prepare_design_envelope, suggest_sizing
from pvsyst_auto.project.paths import project_name, variant_id
from pvsyst_auto.workflows._design_evidence import RECONSTRUCTION_WARNING, design_evidence, validate_input_provenance
from pvsyst_auto.workflows._simulation_weather import check_existing_weather
from pvsyst_auto.workflows._design_outputs import REMOTE_WEATHER_MODES, _output_targets, _seed_conflicts
from pvsyst_auto.project.temperatures import design_limits
from pvsyst_auto.workflows.simulation import simulate_template, prepare_template
from pvsyst_auto.project.template import SEED_VARIANT, prepare_standard_template
from pvsyst_auto.weather.acquisition import download_weather
from pvsyst_auto.weather.preparation import prepare_weather
from pvsyst_auto.project.standalone import STANDALONE_SCOPE, run_standalone_design
from pvsyst_auto.contracts.outcomes import DesignFlowResult
from pvsyst_auto.workflows.design_helpers import (
    LAYOUT_COMPOSPV_FOLDERS,
    LAYOUT_ROOT_FOLDERS,
    SUBARRAY_ENV_KEYS,
    compact_design_response,
    compact_discovery as _compact_discovery,
    init_layout as _init_layout,
    readonly_layout as _readonly_layout,
)
from pvsyst_auto.workflows.utility import UTILITY_SCOPES, plan_utility_capacity, preflight_utility_synthesis, run_utility_design, validate_utility_spec
SCOPE = "fixed_unshaded_grid"
SUPPORTED_SCOPES = (SCOPE, *UTILITY_SCOPES, STANDALONE_SCOPE)
TIME_BASIS = "local_standard_interval_start"
TEMPERATURE_METHOD = "endpoint_mean"   # the only method verified inside pvsyst_weather_acquisition
CREATE_SITE_MAX_OFFSET_HOURS = 12
SIMULATION_OPTIONS = ("input-sfi-file", "start-date", "end-date", "time-step")
SITE_OPTIONS = ("site-name", "altitude", "timezone", "country-code")
LOCATION_FIELDS = ("latitude", "longitude", "site_label", "altitude", "timezone_name")
ISO_COUNTRY = re.compile(r"[A-Z]{2}")
DIGEST_HEX = re.compile(r"[0-9a-fA-F]{64}")
SPEC_KEYS = frozenset(("loss_model", "fixed_planes", "purpose", "monthly_albedo", "scope", "sizing_mode", "auto_sizing", "new_project", "year", "target_dc_kw", "tilt", "azimuth",
    "input_provenance", "module", "inverter", "template_project", "variant", "capacity", "electrical_design", "losses",
    "weather", "report_pages", "report_language", "ground_layout", "bifacial", "transformers", "standalone",
    "p50_p90", "horizon", "subarrays", "shade_aware_mppt", "shade_mppt_groups", "expected_design_digest", "edit", "variant_policy", "zones"))
SIZING_MODES = ("strict", "auto_from_components")
AUTO_SIZING_KEYS = frozenset(("voltage_standard", "min_ambient_c", "min_operating_c", "max_operating_c",
    "min_dc_ac_ratio", "max_dc_ac_ratio", "capacity_tolerance_pct", "beta_voc_pct_per_c", "beta_vmp_pct_per_c", "alpha_isc_pct_per_c",
    "allow_asymmetric_mppt", "slot_policy"))
EQUIPMENT_KEYS = frozenset(("file_name", "manufacturer", "model"))
WEATHER_KEYS = frozenset(("mode", "sit_name", "met_name", "csv_name", "country_code", "time_basis", "location_id",
    "latitude", "longitude", "site_label", "altitude", "timezone_name", "temperature_method", "weather_manifest_name",
    "strict_dhi", "fetch_horizon"))
WEATHER_MODES = ("existing", "synthetic_from_site", "csv", *REMOTE_WEATHER_MODES)
_PROVIDER_FOR_MODE = {"open_meteo": "open_meteo_era5", "pvgis_tmy": "pvgis_tmy", "nasa_power": "nasa_power"}
from pvsyst_auto.workflows._design_losses import DESIGN_LOSS_KEYS as LOSS_KEYS, EXTENDED_LOSS_KEYS, normalize_design_losses
CAPACITY_KEYS = frozenset((*CAPACITY_NUMBERS, "min_dc_ac_ratio", "capacity_tolerance_pct", "voltage_standard", "design_basis", "allow_asymmetric_mppt"))
ENVELOPE_NESTED = ("temperatures", "envelope", "coefficients", "module_limits", "mppt_limits", "effective_irradiance")
ACQUIRE_SUCCESS = ("prepared",)
PREPARE_SUCCESS = ("prepared", "needs_review")
SIMULATE_SUCCESS = ("completed", "needs_review")
RETAINED_NOTE = ("Produced provider JSON, CSV, preparation artifacts, the working project and the "
    "recovery steps are retained; no automatic cleanup, overwrite or rollback was "
    "performed and a documented recovery is never reported as success")
_PHASE_ERRORS = (ValueError, OSError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired)
def _prune_empty(value):
    """Drop unset optionals - None and blank strings - the shape a typed server sends by default."""
    if isinstance(value, dict):
        return {key: item for key, raw in value.items()
            if (item := _prune_empty(raw)) is not None and not (isinstance(item, str) and not item.strip())}
    if isinstance(value, list): return [_prune_empty(item) for item in value]
    return value
def _inherit(result: dict, source: dict, field: str) -> None:
    """Carry one phase's issues/warnings/review_required/error up, normalizing plain strings."""
    for item in source.get("issues") or []:
        result["issues"].append(item if isinstance(item, dict) else {"field": field, "message": str(item)})
    error = source.get("error")
    if isinstance(error, str) and error.strip():
        reported = {item.get("message") for item in result["issues"] if isinstance(item, dict)}
        if error not in reported: result["issues"].append({"field": field, "message": error})
    for item in source.get("warnings") or []:
        message = f"{item.get('field')}: {item.get('message')}" if isinstance(item, dict) else str(item)
        if message not in result["warnings"]:
            result["warnings"].append(message)
    for item in source.get("review_required") or []: result["warnings"].append(f"{field}.review_required: {item}")
def _stop(result: dict, stage: str, status: str = "blocked") -> dict:
    result.update(status=status, stage=stage)
    if status == "failed" and "cli_error_diagnosis" not in result and (diag := __import__("pvsyst_auto.native.error_diagnosis", fromlist=["diagnose_pvsyst_cli_error"]).diagnose_pvsyst_cli_error("\n".join(str(x.get("message", x)) if isinstance(x, dict) else str(x) for x in (result.get("issues") or ())))): result["cli_error_diagnosis"] = diag
    return result
def _phase(result: dict, stage: str, call):
    """Run one phase call; a raised error becomes a failed stage with the artifacts kept."""
    try:
        return call(), None
    except _PHASE_ERRORS as exc:
        _issue(result, stage, getattr(exc, "diagnostics", None) or str(exc))
        if (diag := getattr(exc, "diagnosis", None) or __import__("pvsyst_auto.native.error_diagnosis", fromlist=["diagnose_pvsyst_cli_error"]).diagnose_pvsyst_cli_error(str(exc), getattr(exc, "diagnostics", None))): result["cli_error_diagnosis"] = diag
        return None, _stop(result, stage, "failed")
def _bad(spec_issues: list[dict], field: str, message) -> None:
    spec_issues.append({"field": field, "message": str(message)})
def _check_equipment(selector, kind, spec_issues):
    field = kind.lower()
    if not isinstance(selector, dict):
        _bad(spec_issues, field, f"Provide the {field} component selector object")
        return
    for key in sorted(set(selector) - EQUIPMENT_KEYS): _bad(spec_issues, f"{field}.{key}", "Unknown component selector input")
    file_name, manufacturer, model = selector.get("file_name"), selector.get("manufacturer"), selector.get("model")
    if file_name is not None:
        if not _is_text(file_name): _bad(spec_issues, f"{field}.file_name", "Use one loose filename without directories")
        elif Path(file_name).name != file_name or file_name != file_name.strip():
            _bad(spec_issues, f"{field}.file_name", "Pass a plain filename; the workspace resolves the library path")
    for key, value in (("manufacturer", manufacturer), ("model", model)):
        if value is not None and not _is_text(value): _bad(spec_issues, f"{field}.{key}", "Use printable text")
    if not _is_text(file_name) and not (_is_text(manufacturer) and _is_text(model)):
        _bad(spec_issues, f"{field}.name", f"Provide one exact manufacturer+model pair or an explicit {field} filename")
def _check_capacity(capacity, target, spec_issues):
    if not isinstance(capacity, dict):
        _bad(spec_issues, "capacity", "Provide the direct capacity object")
        return
    for key in sorted(set(capacity) - CAPACITY_KEYS): _bad(spec_issues, f"capacity.{key}", "Unknown capacity input")
    for name in CAPACITY_NUMBERS:
        value = capacity.get(name)
        if value is None: _bad(spec_issues, f"capacity.{name}", "Required design input is missing; no value is inferred")
        elif not _is_number(value): _bad(spec_issues, f"capacity.{name}", "Use a finite strict numeric value")
        elif not name.startswith("design_") and value <= 0: _bad(spec_issues, f"capacity.{name}", "Design magnitudes must be positive")
    if _is_number(capacity.get("target_dc_kw")) and float(capacity["target_dc_kw"]) != target:
        _bad(spec_issues, "capacity.target_dc_kw", f"capacity.target_dc_kw {capacity['target_dc_kw']} must equal spec.target_dc_kw {target}")
    tolerance = capacity.get("capacity_tolerance_pct")
    if tolerance is not None and (not _is_number(tolerance) or not 0 <= tolerance <= 20):
        _bad(spec_issues, "capacity.capacity_tolerance_pct", "Use 0..20 percent")
    if capacity.get("voltage_standard") not in ("IEC", "UL"):
        _bad(spec_issues, "capacity.voltage_standard", "Explicitly choose IEC or UL")
    if "allow_asymmetric_mppt" in capacity and capacity["allow_asymmetric_mppt"] is not None and type(capacity["allow_asymmetric_mppt"]) is not bool:
        _bad(spec_issues, "capacity.allow_asymmetric_mppt", "Use a strict boolean for allow_asymmetric_mppt")
    basis = capacity.get("design_basis")
    if not _is_text(basis) or len(basis) > 2000:
        _bad(spec_issues, "capacity.design_basis", "Provide a printable design basis up to 2000 characters")
def _check_design(design, target, spec_issues):
    if not isinstance(design, dict):
        _bad(spec_issues, "electrical_design", "Provide the declared manufacturer design object")
        return
    for key in sorted(set(design) - REQUEST_KEYS): _bad(spec_issues, f"electrical_design.{key}", "Unknown design-envelope input")
    declared = design.get("target_dc_kw")
    if declared is not None:
        if not _is_number(declared): _bad(spec_issues, "electrical_design.target_dc_kw", "Use a finite strict numeric target")
        elif float(declared) != target:
            _bad(spec_issues, "electrical_design.target_dc_kw",
                 f"The declared target {declared} contradicts spec.target_dc_kw {target}; the unified entry injects one target and never reconciles two")
    for name in ENVELOPE_NESTED:
        if (value := design.get(name)) is not None and not isinstance(value, dict):
            _bad(spec_issues, f"electrical_design.{name}", "Provide this design-envelope input as an object")
    if (label := design.get("manufacturer_model")) is not None and not _is_text(label):
        _bad(spec_issues, "electrical_design.manufacturer_model", "Use printable text")
def _check_weather(weather, spec_issues):
    if not isinstance(weather, dict):
        _bad(spec_issues, "weather", "Provide the weather request object")
        return
    for key in sorted(set(weather) - WEATHER_KEYS): _bad(spec_issues, f"weather.{key}", "Unknown weather input")
    mode = weather.get("mode")
    if mode not in WEATHER_MODES:
        _bad(spec_issues, "weather.mode", "Choose existing, synthetic_from_site, csv, open_meteo, pvgis_tmy or nasa_power")
        return
    if "strict_dhi" in weather and type(weather["strict_dhi"]) is not bool:
        _bad(spec_issues, "weather.strict_dhi", "Use a strict boolean for strict_dhi")
    if "fetch_horizon" in weather and type(weather["fetch_horizon"]) is not bool:
        _bad(spec_issues, "weather.fetch_horizon", "Use a strict boolean for fetch_horizon")
    country_code = weather.get("country_code")
    if country_code is not None and (not _is_text(country_code) or not ISO_COUNTRY.fullmatch(country_code)):
        _bad(spec_issues, "weather.country_code", "Use an explicit uppercase ISO alpha-2 country code")
    if weather.get("time_basis") is not None and weather.get("time_basis") != TIME_BASIS:
        _bad(spec_issues, "weather.time_basis", "Declare " + TIME_BASIS)
    for key in ("sit_name", "met_name", "csv_name"):
        if (value := weather.get(key)) is not None and not _is_text(value):
            _bad(spec_issues, f"weather.{key}", "Use one filename without directories")
    if mode == "existing":
        for key in ("sit_name", "met_name"):
            if not _is_text(weather.get(key)):
                _bad(spec_issues, f"weather.{key}", "Existing weather requires an explicit workspace SIT and MET filename")
        return
    if mode == "synthetic_from_site":
        if not _is_text(weather.get("sit_name")):
            _bad(spec_issues, "weather.sit_name", "synthetic_from_site requires an explicit workspace SIT filename")
        if weather.get("met_name") is not None:
            _bad(spec_issues, "weather.met_name", "synthetic_from_site generates hourly meteo from sit_name; omit met_name or use mode='existing'")
        return
    if mode == "csv":
        if not _is_text(weather.get("csv_name")):
            _bad(spec_issues, "weather.csv_name", "Provide the staged workspace weather CSV filename")
        if not _is_text(weather.get("country_code")):
            _bad(spec_issues, "weather.country_code", "A staged CSV requires the explicit uppercase ISO alpha-2 code")
        if weather.get("time_basis") != TIME_BASIS: _bad(spec_issues, "weather.time_basis", "A staged CSV requires " + TIME_BASIS)
    if mode in REMOTE_WEATHER_MODES:
        location_id = weather.get("location_id")
        if location_id is not None and any(weather.get(name) is not None for name in ("latitude", "longitude")):
            _bad(spec_issues, "weather.location_id", "Pass either location_id or explicit coordinates, not both")
        if location_id is None:
            missing = [name for name in LOCATION_FIELDS if weather.get(name) is None]
            if missing:
                _bad(spec_issues, "weather.location_id", "Provide location_id from search_locations, or the complete explicit place; missing: " + ", ".join(missing))
        elif not _is_int(location_id) or location_id <= 0:
            _bad(spec_issues, "weather.location_id", "Use a positive integer location_id from search_locations")
        for name in ("latitude", "longitude", "altitude"):
            if (value := weather.get(name)) is not None and not _is_number(value):
                _bad(spec_issues, f"weather.{name}", "Use a finite strict number")
        if _is_number(weather.get("latitude")) and not -90 <= weather["latitude"] <= 90:
            _bad(spec_issues, "weather.latitude", "Latitude must lie in -90..90")
        if _is_number(weather.get("longitude")) and not -180 <= weather["longitude"] <= 180:
            _bad(spec_issues, "weather.longitude", "Longitude must lie in -180..180")
        if (method := weather.get("temperature_method")) is not None and method != TEMPERATURE_METHOD:
            _bad(spec_issues, "weather.temperature_method", "Only " + TEMPERATURE_METHOD + " is verified")
def _validate_spec(spec) -> list[dict]:
    issues: list[dict] = []
    if not isinstance(spec, dict):
        _bad(issues, "spec", "Provide the design-flow spec object")
        return issues
    for key in sorted(set(spec) - SPEC_KEYS): _bad(issues, str(key), "Unknown design-flow spec input")
    if spec.get("input_provenance") is not None:
        try:
            validate_input_provenance(spec["input_provenance"])
        except ValueError as exc:
            _bad(issues, "input_provenance", str(exc))
    try:
        validate_report_pages(spec.get("report_pages"))
    except ValueError as exc: _bad(issues, "report_pages", exc)
    if spec.get("report_language", "en") not in ("en", "zh"): _bad(issues, "report_language", "Choose 'en' or 'zh' for report_language")
    scope = spec.get("scope", SCOPE)
    if scope not in SUPPORTED_SCOPES:
        _bad(issues, "scope", "Only fixed_unshaded_grid, ground_sheds, ground_tracker, ground_dome, and stand_alone are supported")
    new_project = spec.get("new_project")
    if not _is_text(new_project): _bad(issues, "new_project", "Provide the new project filename")
    else:
        try:
            project_name(new_project)
        except ValueError as exc: _bad(issues, "new_project", exc)
    if not _is_int(year := spec.get("year")) or not 1969 <= year <= 2068:
        _bad(issues, "year", "Use an integer year in 1969..2068; native dates carry two-digit years")
    target = spec.get("target_dc_kw")
    gl_raw = spec.get("ground_layout")
    allow_omitted_target = (
        spec.get("subarrays") is not None
        or (
            spec.get("sizing_mode") == "auto_from_components"
            and isinstance(gl_raw, dict)
            and (
                gl_raw.get("pvc_name") is not None
                or (
                    scope == "ground_sheds"
                    and all(gl_raw.get(k) is not None for k in ("shed_count", "module_rows", "module_columns"))
                )
            )
        )
    )
    if target is None:
        if not allow_omitted_target:
            _bad(issues, "target_dc_kw", "Provide a finite positive DC target in kW; no target is inferred")
    elif not _is_number(target) or target <= 0:
        _bad(issues, "target_dc_kw", "Provide a finite positive DC target in kW; no target is inferred")
    else:
        target = float(target)
    if (exp_dg := spec.get("expected_design_digest")) is not None:
        if scope not in (*UTILITY_SCOPES, SCOPE):
            _bad(issues, "expected_design_digest", "Use a grid-connected fixed or utility design")
        elif not _is_text(exp_dg) or not DIGEST_HEX.fullmatch(exp_dg.strip()):
            _bad(issues, "expected_design_digest", "expected_design_digest must be a 64-character SHA-256 hex string")
    if scope in UTILITY_SCOPES: validate_utility_spec(spec, scope, issues)
    else:
        if spec.get("ground_layout") is not None:
            _bad(issues, "ground_layout", "ground_layout requires scope='ground_sheds', 'ground_tracker', or 'ground_dome'")
        if spec.get("bifacial") is not None: _bad(issues, "bifacial", "bifacial requires scope='ground_sheds' or 'ground_tracker'")
        for name, low, high in (("tilt", 0, 90), ("azimuth", -180, 180)):
            value = spec.get(name)
            note = "Use a finite tilt in 0..90 degrees" if name == "tilt" else "Use finite PVsyst azimuth in -180..180 degrees, zero facing the equator (south in the Northern Hemisphere, north in the Southern Hemisphere), west positive"
            if value is None or not _is_number(value) or not low <= value <= high: _bad(issues, name, note)
        for field_name, validator, msg in (("template_project", project_name, "Use one workspace PRJ filename"),
            ("variant", variant_id, "Use one VC identifier or omit it")):
            if (raw_v := spec.get(field_name)) is not None:
                if not _is_text(raw_v): _bad(issues, field_name, msg)
                else:
                    try:
                        validator(raw_v)
                    except ValueError as exc: _bad(issues, field_name, exc)
    _check_equipment(spec.get("module"), "module", issues)
    _check_equipment(spec.get("inverter"), "inverter", issues)
    sizing_mode = spec.get("sizing_mode", "strict")
    if sizing_mode not in SIZING_MODES: _bad(issues, "sizing_mode", "Choose 'strict' or 'auto_from_components'")
    auto_sizing, raw_subarrays = spec.get("auto_sizing"), spec.get("subarrays")
    if auto_sizing is not None:
        if sizing_mode != "auto_from_components" and raw_subarrays is None:
            _bad(issues, "auto_sizing", "auto_sizing options require sizing_mode='auto_from_components' (or site-envelope keys with spec.subarrays)")
        elif not isinstance(auto_sizing, dict): _bad(issues, "auto_sizing", "Provide auto_sizing as an object")
        else:
            allowed_as = AUTO_SIZING_KEYS if sizing_mode == "auto_from_components" else SUBARRAY_ENV_KEYS
            for key in sorted(set(auto_sizing) - allowed_as):
                _bad(issues, f"auto_sizing.{key}", "Unknown auto_sizing option" if key not in AUTO_SIZING_KEYS else "Only site temperature, voltage_standard, and coefficient keys in auto_sizing are supported with spec.subarrays")
            if "allow_asymmetric_mppt" in auto_sizing and auto_sizing["allow_asymmetric_mppt"] is not None and type(auto_sizing["allow_asymmetric_mppt"]) is not bool:
                _bad(issues, "auto_sizing.allow_asymmetric_mppt", "Use a strict boolean for allow_asymmetric_mppt")
            if "slot_policy" in auto_sizing and auto_sizing["slot_policy"] is not None and auto_sizing["slot_policy"] not in ("auto", "locked", "allow_empty_slots"):
                _bad(issues, "auto_sizing.slot_policy", "Choose 'auto', 'locked', or 'allow_empty_slots' for slot_policy")
    capacity, design = spec.get("capacity"), spec.get("electrical_design")
    gl = spec.get("ground_layout")
    asym_supported = scope in ("ground_sheds", "ground_tracker") and not (
        isinstance(gl, dict) and (gl.get("sub_orientations") or gl.get("pvc_orientation_tolerance_deg") is not None)
    )
    if isinstance(auto_sizing, dict) and auto_sizing.get("allow_asymmetric_mppt") is True and not asym_supported:
        _bad(issues, "auto_sizing.allow_asymmetric_mppt", "allow_asymmetric_mppt is only supported for single-orientation ground_sheds and ground_tracker")
    if isinstance(capacity, dict) and capacity.get("allow_asymmetric_mppt") is True and not asym_supported:
        _bad(issues, "capacity.allow_asymmetric_mppt", "allow_asymmetric_mppt is only supported for single-orientation ground_sheds and ground_tracker")
    if raw_subarrays is not None:
        if scope not in (SCOPE, "ground_sheds", "ground_tracker"):
            _bad(issues, "subarrays", "Explicit subarrays require a fixed plane, ground_sheds or ground_tracker")
        elif not isinstance(raw_subarrays, list) or not 1 <= len(raw_subarrays) <= 32:
            _bad(issues, "subarrays", "spec.subarrays must contain 1..32 subarray entries")
    if raw_subarrays is not None:
        if capacity is not None and scope == SCOPE and spec.get("purpose") == "as_built" and sizing_mode == "strict" and design is None:
            _check_capacity(capacity, target, issues)
            if auto_sizing is not None or not _is_number(target):
                _bad(issues, "capacity", "Locked envelope requires target_dc_kw and no auto_sizing estimates")
        elif sizing_mode == "auto_from_components" or capacity is not None or design is not None:
            _bad(issues, "subarrays", "spec.subarrays cannot be combined with capacity, electrical_design, or sizing_mode='auto_from_components'")
    elif sizing_mode == "auto_from_components":
        if capacity is not None or design is not None:
            _bad(issues, "sizing_mode", "sizing_mode='auto_from_components' cannot be combined with explicit capacity or electrical_design")
    else:
        if capacity is None and design is None:
            _bad(issues, "capacity", "Provide exactly one of capacity (direct design envelope) or electrical_design (declared manufacturer inputs), or set sizing_mode='auto_from_components'; a template count is never used instead")
        elif capacity is not None and design is not None:
            _bad(issues, "electrical_design", "Provide exactly one of capacity or electrical_design; they are mutually exclusive")
        if capacity is not None and _is_number(target): _check_capacity(capacity, target, issues)
        if design is not None and _is_number(target): _check_design(design, target, issues)
    if (losses := spec.get("losses")) is not None:
        _, loss_issues = normalize_design_losses(losses, allow_extended=True)
        for field, msg in loss_issues:
            _bad(issues, field, msg)
    if (raw_p50 := spec.get("p50_p90")) is not None:
        from pvsyst_auto.energy.p50_p90 import normalize_p50_spec
        try: normalize_p50_spec(raw_p50)
        except ValueError as exc: _bad(issues, "p50_p90", exc)
    hz_norm = None
    if (raw_hz := spec.get("horizon")) is not None:
        from pvsyst_auto.weather.horizon import normalize_horizon_spec
        try: hz_norm = normalize_horizon_spec(raw_hz)
        except ValueError as exc: _bad(issues, "horizon", exc)
    _check_weather(spec.get("weather"), issues)
    w_obj = spec.get("weather")
    fetch_hz = isinstance(w_obj, dict) and w_obj.get("fetch_horizon") is True
    if fetch_hz and hz_norm is not None and hz_norm["mode"] != "pvgis":
        _bad(issues, "weather.fetch_horizon", "weather.fetch_horizon=true contradicts explicit non-PVGIS horizon")
    if (fetch_hz or (hz_norm is not None and hz_norm["mode"] == "pvgis")) and isinstance(w_obj, dict):
        has_hz_coords = hz_norm is not None and hz_norm.get("latitude") is not None
        has_w_coords = ((w_obj.get("latitude") is not None and w_obj.get("longitude") is not None)
                        or w_obj.get("location_id") is not None or _is_text(w_obj.get("sit_name")) or _is_text(w_obj.get("csv_name")))
        if not has_hz_coords and not has_w_coords:
            _bad(issues, "horizon", "PVGIS horizon fetch requires horizon.latitude/longitude, weather coordinates/location_id, or weather.sit_name/csv_name")
    return issues
def _acquired_place(acquire):
    for key in ("location", "site"):
        if isinstance(value := acquire.get(key), dict): return value
    return {}
def _identity_drift(previous, current):
    """Detect components that changed between two discovery passes of one call."""
    for kind in ("PAN", "OND"):
        first, second = previous[kind], current[kind]
        if (Path(first["name"]).name, first.get("library"), first.get("manufacturer"), first.get("model")) != (
                Path(second["name"]).name, second.get("library"), second.get("manufacturer"), second.get("model")):
            return f"The selected {kind} changed between the first discovery and the capacity confirmation; the accepted envelope is never applied to a different component"
        if first.get("sha256") != second.get("sha256") or first.get("electrical") != second.get("electrical"):
            return f"The declared {kind} electrical values or file bytes changed between the first discovery and the capacity confirmation; the accepted envelope is never applied to changed data"
    return None
def _native_preflight(cli, mode, *, prepare_only=False, allow_window_creation=None):
    """Read-only capability/licence check run before any weather download."""
    state = {}
    try:
        if not prepare_only:
            for option in SIMULATION_OPTIONS: cli._require("run-simulation", option, allow_window_creation=allow_window_creation)
            if mode == "synthetic_from_site":
                cli._require("run-simulation", "synthetic-weatherdata-generation", allow_window_creation=allow_window_creation)
        if mode not in ("existing", "synthetic_from_site"):
            for option in SITE_OPTIONS: cli._require("create-site", option, allow_window_creation=allow_window_creation)
            cli.command_help("convert-meteo", allow_window_creation=allow_window_creation)
        state["version"] = cli.version(allow_window_creation=allow_window_creation)
        cli_profile, cli_warn = resolve_profile(state["version"])
        state["profile_family"] = cli_profile.family
        state["profile_verified"] = cli_profile.verified
        state["profile_scope"] = "version_family"
        state["tracking_build_verified"] = state["version"] in cli_profile.cli_tracking_builds
        state["known_native_text_releases"] = list(cli_profile.native_text)
        if cli_warn:
            state["profile_warning"] = cli_warn
        licence = cli.license_info(allow_window_creation=allow_window_creation)
        state["license"] = licence
        if not prepare_only and licence.get("status") == "TRIAL" and licence.get("remaining_executions") == 0:
            raise ValueError("PVsystCLI reports no remaining trial executions")
    except (ValueError, OSError, PVsystError, subprocess.TimeoutExpired) as exc:
        return state or None, cli._redact(str(exc))
    return state, None
def _identity(selected):
    pan, ond = selected["PAN"], selected["OND"]
    for kind, item in (("PAN", pan), ("OND", ond)):
        if not _is_text(item.get("manufacturer")) or not _is_text(item.get("model")):
            return None, f"The selected {kind} declares no manufacturer/model; the unified entry binds one explicit identity label or nothing"
    return f"{pan['manufacturer']} {pan['model']} / {ond['manufacturer']} {ond['model']}", None
def _design_flow(cli, store, spec, dry_run, *, prepare_only=False, source_context=None, allow_window_creation=None, verbose=False, preview_scene_out=None, input_report=None) -> DesignFlowResult:
    result = {"status": "blocked", "stage": "spec", "dry_run": dry_run,
        "execution_preflight_complete": False, "issues": [], "warnings": [], "selected": None,
        "preview": {"discovery": None, "envelope": None, "weather": None, "prepare": None,
                    "simulation": None, "template_seed": None, "seed_confirmed": None, "workspace": None},
        "metrics": None, "artifacts": {"acquire": {}, "prepare": {}, "simulate": {}, "seed": {}}, "recovery": []}
    if prepare_only: result.update(operation="prepare_project", prepared=False, simulated=False, native_consumption_verified=False)
    if type(dry_run) is not bool:
        _issue(result, "dry_run", "Use a strict boolean")
        return result
    if type(verbose) is not bool:
        _issue(result, "verbose", "Use a strict boolean")
        return result
    if (isinstance(spec, dict) and isinstance(spec.get("capacity"), dict) and _is_number(spec.get("target_dc_kw"))
            and "target_dc_kw" not in spec["capacity"]):
        spec = {**spec, "capacity": {**spec["capacity"], "target_dc_kw": spec["target_dc_kw"]}}
    if isinstance(spec, dict):
        raw_edit = spec.get("edit") if "edit" in spec else None
        spec = _prune_empty(spec)
        if raw_edit is not None: spec["edit"] = raw_edit
    if isinstance(spec, dict) and spec.get("edit") is not None and spec.get("scope", SCOPE) not in UTILITY_SCOPES:
        _issue(result, "edit", "edit is supported only on ground_sheds, ground_tracker, and ground_dome scopes")
        return result
    if isinstance(spec, dict) and spec.get("scope") == STANDALONE_SCOPE:
        if any(spec.get(k) is not None for k in ("purpose", "monthly_albedo", "subarrays", "expected_design_digest")):
            _issue(result, "scope", "Grid wiring, design locks and monthly albedo require a grid-connected design")
            return result
        if prepare_only:
            _issue(result, "scope", "Stand-Alone designs require pvsyst_simulate_design")
            return result
        if isinstance(spec.get("losses"), dict) and (bad_ext := sorted(set(spec["losses"]) & EXTENDED_LOSS_KEYS)):
            _issue(result, "losses", f"Stand-Alone scope does not support {', '.join(bad_ext)}")
            return result
        try:
            return run_standalone_design(cli, store, store.components, spec, dry_run=dry_run, allow_window_creation=allow_window_creation)
        except (ValueError, FileNotFoundError, FileExistsError, PVsystError) as exc:
            _issue(result, "standalone", str(exc))
            return result
    if isinstance(spec, dict) and (
        spec.get("zones") is not None
        or spec.get("variant_policy", "single") != "single"
        or len((spec.get("ground_layout") or {}).get("sub_orientations") or ()) > 8
    ):
        if isinstance(spec.get("losses"), dict) and spec["losses"].get("dc_wiring") is not None:
            _issue(result, "losses.dc_wiring", "Assign equivalent resistance within each zone. A root resistance cannot be duplicated across projects")
            return result
        from pvsyst_auto.modeling.partition import run_sharded_design
        return run_sharded_design(cli, store, spec, dry_run=dry_run, prepare_only=prepare_only, runner=_design_flow, allow_window_creation=allow_window_creation, verbose=verbose)
    if isinstance(spec, dict):
        from pvsyst_auto.workflows._fixed_design import normalize_fixed
        try:
            spec = normalize_fixed(spec)
        except ValueError as exc:
            _issue(result, "subarrays", exc)
            return result
    if issues := _validate_spec(spec):
        result["issues"] = issues
        return result
    scope = spec.get("scope", SCOPE)
    if scope in UTILITY_SCOPES and input_report:
        spec = {**spec, '_source_binding':input_report['binding_sha256']}
    fixed_wiring = scope == SCOPE and spec.get("subarrays") is not None
    is_utility, year = scope in UTILITY_SCOPES or fixed_wiring, spec["year"]
    tilt = float(spec["tilt"]) if spec.get("tilt") is not None else None
    azimuth = float(spec["azimuth"]) if spec.get("azimuth") is not None else None
    target = float(spec["target_dc_kw"]) if spec.get("target_dc_kw") is not None else None
    losses, new_project = spec.get("losses"), spec["new_project"]
    module, inverter, weather = spec["module"], spec["inverter"], spec["weather"]
    design, direct, mode = spec.get("electrical_design"), spec.get("capacity"), weather["mode"]
    synthetic_weather, stem = (mode == "synthetic_from_site"), Path(new_project).stem
    sit_name = weather.get("sit_name") or f"{stem}.SIT"
    met_name = "" if synthetic_weather else (weather.get("met_name") or f"{stem}.MET")
    csv_suffix = "openmeteo" if mode == "open_meteo" else mode
    csv_name = weather.get("csv_name") or (f"{stem}_{csv_suffix}.csv" if mode in REMOTE_WEATHER_MODES else "")
    country_code = weather.get("country_code") or ""
    layout_issues, layout = _readonly_layout(cli)
    result["preview"]["workspace"] = layout
    if layout_issues:
        result["issues"].extend(layout_issues)
        return _stop(result, "workspace")
    for w in layout.get("profile_warnings") or ():
        result["warnings"].append(w)
    issues, targets = _output_targets(cli, store, spec, weather, sit_name, met_name, csv_name, prepare_only=prepare_only)
    result["artifacts"]["planned"] = {key: str(path) for key, path in targets.items()}
    if issues:
        result["issues"] = issues
        return _stop(result, "outputs")
    def discover(flat_capacity, project="", member=""):
        return discover_design_inputs(store, pan_name=module.get("file_name") or "", ond_name=inverter.get("file_name") or "",
            module_manufacturer=module.get("manufacturer") or "", module_model=module.get("model") or "",
            inverter_manufacturer=inverter.get("manufacturer") or "", inverter_model=inverter.get("model") or "",
            template_project=spec.get("template_project") or project, variant=spec.get("variant") or member,
            capacity=flat_capacity, tilt=tilt if tilt is not None else 20.0)
    pre_res = None
    if scope in UTILITY_SCOPES:
        from pvsyst_auto.modeling._ground_design import preflight_digest_guard
        dg_blk, pre_res = preflight_digest_guard(store, spec=spec, discover_fn=discover, result=result, preview_scene_out=preview_scene_out, verbose=verbose, compact_fn=_compact_discovery)
        if dg_blk: return _stop(result, "design_envelope")
    native, error = _native_preflight(cli, mode, prepare_only=prepare_only, allow_window_creation=allow_window_creation)
    if isinstance(native, dict):
        result["preview"]["native"] = native
        if native.get("profile_warning"): result["warnings"].append(native["profile_warning"])
    if error is not None: _issue(result, "native_preflight", error); return _stop(result, "native_preflight")
    result["warnings"].append("Native capability and licence were checked read-only before any weather request; the measured design itself stays a declared-envelope plan")
    if pre_res is not None:
        basic, components, spec, utility_plan, auto_sizing_review = pre_res["basic"], pre_res["components"], pre_res["spec"], pre_res["utility_plan"], pre_res["auto_sizing_review"]
        fallback = False
    else:
        basic, stopped = _phase(result, "discovery", lambda: discover(None))
        if stopped is not None: return stopped
        result["preview"]["discovery"] = basic if verbose else _compact_discovery(basic)
        resolved = basic.get("resolved_components") or {}
        if is_utility:
            fallback = False
            if basic.get("selected") and {"PAN", "OND"} <= set(basic["selected"]): components = {"PAN": basic["selected"]["PAN"], "OND": basic["selected"]["OND"]}; result["selected"] = components
            elif {"PAN", "OND"} <= set(resolved): components = {"PAN": resolved["PAN"], "OND": resolved["OND"]}; result["selected"] = components
            else: _inherit(result, basic, "discovery"); return _stop(result, "discovery")
        else:
            fallback = basic.get("status") != "ready" and {"PAN", "OND"} <= set(resolved) and not (spec.get("template_project") or spec.get("variant"))
            if fallback:
                for item in basic.get("issues") or []: result["warnings"].append("Rejected template candidate (no seed decision is taken from it): " + str(item.get("message") if isinstance(item, dict) else item))
                result["warnings"].extend(str(item) for item in basic.get("warnings") or [])
                result["warnings"].append(f"No eligible workspace template was found. The flow synthesizes a new seed as {stem}_template.PRJ/{SEED_VARIANT} with the accepted capacity")
            else:
                _inherit(result, basic, "discovery")
                if basic.get("status") != "ready" or not basic.get("selected"): return _stop(result, "discovery")
            components = basic.get("selected") or resolved
            result["selected"] = basic.get("selected")
        utility_plan = None
    seed_project = f"{stem}_template.PRJ"
    label, label_issue = _identity(components)
    if label_issue is not None:
        _issue(result, "module.inverter", label_issue)
        return _stop(result, "discovery")
    sizing_mode, explicit_subarrays = spec.get("sizing_mode", "strict"), spec.get("subarrays")
    if pre_res is None:
        auto_sizing_review = False
        if fixed_wiring:
            from pvsyst_auto.workflows._fixed_design import fixed_capacity
            try:
                utility_plan = fixed_capacity(store, spec, components, target, input_report)
            except (ValueError, KeyError, OSError) as exc:
                _issue(result, "subarrays", exc)
                return _stop(result, "design_envelope")
            auto_sizing_review = True
            result["warnings"].append("Verify MPPT limits, coefficients and field connections for the declared fixed array")
        elif is_utility:
            from pvsyst_auto.modeling.resolve import apply_ground_resolution
            res_out, stopped = _phase(result, "design_envelope", lambda: apply_ground_resolution(
                store, spec=spec, components=components, result=result, preview_scene_out=preview_scene_out))
            if stopped is not None: return stopped
            spec, utility_plan, auto_sizing_review, res_blocked = res_out
            if res_blocked: return _stop(result, "design_envelope")
    if spec.get("target_dc_kw") is not None: target = float(spec["target_dc_kw"])
    if utility_plan is not None:
        flat_capacity = None
    elif explicit_subarrays is not None:
        flat_capacity = None
        result["preview"]["envelope"] = {"status": "explicit_subarrays", "subarray_count": len(explicit_subarrays)}
    elif sizing_mode == "auto_from_components":
        auto_opts = {k: v for k, v in (spec.get("auto_sizing") or {}).items() if k != "slot_policy"}
        gl_flow = spec.get("ground_layout")
        asym_supported = scope in ("ground_sheds", "ground_tracker") and not (
            isinstance(gl_flow, dict) and (gl_flow.get("sub_orientations") or gl_flow.get("pvc_orientation_tolerance_deg") is not None)
        )
        if auto_opts.get("allow_asymmetric_mppt") is None:
            auto_opts["allow_asymmetric_mppt"] = asym_supported
        suggested, stopped = _phase(result, "design_envelope", lambda: suggest_sizing(
            store, pan_name=Path(components["PAN"]["name"]).name, ond_name=Path(components["OND"]["name"]).name,
            target_dc_kw=target, require_even_strings=(scope == "ground_dome"), **auto_opts))
        if stopped is not None: return stopped
        result["preview"]["envelope"] = suggested
        _inherit(result, suggested, "auto_sizing")
        if suggested.get("status") != "ready" or suggested.get("capacity") is None: return _stop(result, "design_envelope")
        flat_capacity = suggested["capacity"]
        auto_sizing_review = True
        result["sizing_assumptions"] = list(suggested.get("assumptions") or [])
        result["warnings"].append("Electrical capacity envelope was auto-estimated from PAN/OND files (sizing_mode='auto_from_components'); review sizing_assumptions before engineering signoff")
    elif design is not None:
        request = dict(design)
        declared = request.get("manufacturer_model")
        if declared is not None and declared != label:
            _issue(result, "electrical_design.manufacturer_model", f"The declared label {declared!r} does not equal the selected identity label {label!r}")
            return _stop(result, "design_envelope")
        request["manufacturer_model"] = declared or label
        request["target_dc_kw"] = target
        envelope, stopped = _phase(result, "design_envelope", lambda: prepare_design_envelope(components["PAN"]["electrical"], components["OND"]["electrical"], request))
        if stopped is not None: return stopped
        result["preview"]["envelope"] = envelope
        _inherit(result, envelope, "electrical_design")
        if envelope["status"] != "ready" or envelope.get("capacity") is None: return _stop(result, "design_envelope")
        flat_capacity = envelope["capacity"]
    else:
        flat_capacity = direct
        result["preview"]["envelope"] = {"status": "supplied", "capacity": dict(direct)}
    if is_utility:
        if utility_plan is not None:
            stopped = None
        elif explicit_subarrays is not None:
            from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan
            gl_sub = (spec.get("ground_layout") or {}).get("sub_orientations")
            env_opts = {k: v for k, v in (spec.get("auto_sizing") or {}).items() if k in SUBARRAY_ENV_KEYS and v is not None}
            utility_plan, stopped = _phase(result, "template_capacity", lambda: build_explicit_subarrays_plan(
                store, components["PAN"], components["OND"], explicit_subarrays, target_dc_kw=target,
                orientations_count=(len(gl_sub) if isinstance(gl_sub, list) else None),
                sub_orientations=(gl_sub if isinstance(gl_sub, list) else None), **env_opts))
        else:
            utility_plan, stopped = _phase(result, "template_capacity", lambda: plan_utility_capacity(
                store, components["PAN"], components["OND"], flat_capacity, require_even_strings=(scope == "ground_dome")))
        if stopped is not None: return stopped
        result["preview"]["utility_capacity"] = utility_plan
        _inherit(result, utility_plan, "template_capacity")
        if utility_plan.get("status") != "ready": return _stop(result, "template_capacity")
        if mode in ("csv", *REMOTE_WEATHER_MODES):
            upreflight, up_issues, up_warnings = preflight_utility_synthesis(
                store, spec=spec, pan_info=components["PAN"], ond_info=components["OND"],
                capacity_plan=utility_plan, sit_name=sit_name, met_name=met_name,
                allow_missing_site=True, allow_missing_met=True, horizon=None, dry_run=dry_run,
            )
            if up_issues:
                result["issues"].extend(up_issues)
                return _stop(result, "utility_preflight")
            if upreflight is not None:
                result["preview"]["utility_preflight"] = upreflight["utility_summary"]
                for w in up_warnings:
                    if w not in result["warnings"]:
                        result["warnings"].append(w)
    else:
        confirm, stopped = _phase(result, "template_capacity", lambda: discover(flat_capacity))
        if stopped is not None: return stopped
        result["preview"]["discovery_confirmed"] = confirm if verbose else _compact_discovery(confirm)
        if confirm.get("status") == "ready" and confirm.get("selected"):
            if (drift := _identity_drift(components, confirm["selected"])) is not None:
                _issue(result, "discovery", drift)
                return _stop(result, "discovery")
            components = confirm["selected"]
            result["selected"] = confirm["selected"]
            if fallback:
                fallback = False
                result["warnings"].append("The capacity-confirmed discovery selected an eligible workspace template; the standard-template seed fallback is not used")
            if confirm.get("warnings") != basic.get("warnings"):
                result["warnings"].extend(item for item in (confirm.get("warnings") or []) if item not in (basic.get("warnings") or []))
        elif fallback:
            if conflicts := _seed_conflicts(cli, store, seed_project, targets, stem):
                result["issues"] = conflicts
                return _stop(result, "outputs")
            seed_preview, stopped = _phase(result, "template_seed", lambda: prepare_standard_template(
                cli, store, ond_electrical=components["OND"]["electrical"],
                pan_name=Path(components["PAN"]["name"]).name, ond_name=Path(components["OND"]["name"]).name,
                new_project=seed_project, dry_run=True, capacity=flat_capacity,
                allow_window_creation=allow_window_creation, allow_synthesize=True))
            if stopped is not None: return stopped
            result["preview"]["template_seed"] = seed_preview
            _inherit(result, seed_preview, "template_seed")
            if seed_preview.get("status") != "ready":
                return _stop(result, "template_seed", "failed" if seed_preview.get("status") == "failed" else "blocked")
            result["warnings"].append("The seed preview synthesizes PRJ/VC0 in memory with the selected components and the accepted capacity; it retains every unlisted default and loss mode and writes nothing yet")
        else:
            _inherit(result, confirm, "template_capacity")
            return _stop(result, "template_capacity")
    try:
        result["design_temperatures_c"] = design_limits(utility_plan["design"] if is_utility else flat_capacity)
    except (KeyError, ValueError) as exc:
        _issue(result, "design_temperatures_c", exc)
        return _stop(result, "design_envelope")
    template = components.get("template") or {}
    template_project = spec.get("template_project") or template.get("project") or seed_project
    variant = spec.get("variant") or template.get("variant") or SEED_VARIANT
    pan_name, ond_name = Path(components["PAN"]["name"]).name, Path(components["OND"]["name"]).name
    hz_spec = spec.get("horizon")
    if (not is_utility and not fallback and isinstance(hz_spec, dict)
            and hz_spec.get("mode", "points") != "none"
            and isinstance(pname := hz_spec.get("profile_name"), str) and not pname.isascii()):
        tpl_bytes = store._read(store._path(template_project, variant))
        if not tpl_bytes.startswith(b"\xef\xbb\xbf"):
            _issue(result, "horizon.profile_name", "Non-ASCII horizon.profile_name requires a template variant with an explicit UTF-8 BOM")
            return _stop(result, "horizon")
    try:
        evidence = result["design_evidence"] = design_evidence(store, spec, components)
        if spec.get('loss_model'):
            evidence['loss_decisions'] = (input_report or {}).get('loss_decisions',{})
        if input_report is not None:
            from pvsyst_auto.workflows._input_resolution import bind_source_evidence
            bind_source_evidence(input_report, spec, components)
            evidence["source_report"] = input_report
            _inherit(result, {"warnings": input_report["warnings"]}, "design_sources")
        if scope == SCOPE:
            from pvsyst_auto.workflows._fixed_design import bind_fixed_design
            bind_fixed_design(cli.workspace, spec, utility_plan or flat_capacity, template, evidence, result)
    except (ValueError, OSError) as exc:
        mismatch = str(exc).startswith("Design digest mismatch")
        _issue(result, "expected_design_digest" if mismatch else "design_evidence", exc)
        return _stop(result, "design_envelope" if mismatch else "discovery")
    rebuilt = bool(evidence["reconstructed_components"])
    if rebuilt:
        result["warnings"].append(RECONSTRUCTION_WARNING)
    manifest_name, inherited_review = weather.get("weather_manifest_name") or "", auto_sizing_review or rebuilt or bool(input_report and input_report["review_required"])
    acquired_loc = None
    def _resolve_hz(acq_loc=None):
        if spec.get("horizon") is None and weather.get("fetch_horizon") is not True:
            return None, None
        from pvsyst_auto.weather.horizon import resolve_design_horizon
        gl_t = (spec.get("ground_layout") or {}).get("terrain")
        gl_tpts = gl_t.get("points") if isinstance(gl_t, dict) and gl_t.get("coordinate_system", "local_xy") != "lonlat" else None
        pair, stopped_hz = _phase(result, "horizon", lambda: resolve_design_horizon(
            workspace=cli.workspace, horizon_spec=spec.get("horizon"), weather_spec=weather,
            sit_name=sit_name, acquired_location=acq_loc, dry_run=dry_run, terrain_points=gl_tpts))
        if stopped_hz is not None: return None, stopped_hz
        hz_val, hz_info = pair
        if hz_info is not None:
            result["preview"]["horizon"] = hz_info
            if not dry_run:
                result["horizon"] = hz_info
                result["warnings"].extend(hz_info.get("warnings") or ())
        return hz_val, None
    if mode in ("csv", *REMOTE_WEATHER_MODES):
        if mode in REMOTE_WEATHER_MODES:
            def request_weather(run):
                kwargs = dict(csv_name=csv_name, year=year, location_id=weather.get("location_id"),
                    latitude=weather.get("latitude"), longitude=weather.get("longitude"),
                    site_name=weather.get("site_label") or "", altitude=weather.get("altitude"),
                    country_code=country_code, timezone_name=weather.get("timezone_name") or "",
                    temperature_method=weather.get("temperature_method") or TEMPERATURE_METHOD,
                    strict_dhi=bool(weather.get("strict_dhi", False)), dry_run=run)
                if mode != "open_meteo": kwargs["provider"] = _PROVIDER_FOR_MODE[mode]
                return download_weather(cli.workspace, **kwargs)
            plan, stopped = _phase(result, "acquisition", lambda: request_weather(True))
            if stopped is not None: return stopped
            result["preview"]["weather_plan"] = plan
            result["artifacts"]["acquire"] = dict(plan.get("artifacts") or {})
            if plan.get("status") != "ready":
                result["preview"]["weather"] = plan
                _inherit(result, plan, "acquisition")
                return _stop(result, "acquisition", "failed" if plan.get("status") == "failed" else "blocked")
            offset = plan.get("standard_utc_offset_hours")
            if _is_number(offset) and offset > CREATE_SITE_MAX_OFFSET_HOURS:
                _issue(result, "weather.location", f"The resolved place uses a standard UTC offset of {offset:+g} h while create-site accepts at most +{CREATE_SITE_MAX_OFFSET_HOURS} h; nothing was downloaded or written")
                return _stop(result, "acquisition")
            if dry_run:
                _, stopped_hz = _resolve_hz(_acquired_place(plan))
                if stopped_hz is not None: return stopped_hz
                result["preview"]["weather"] = plan
                _inherit(result, plan, "acquisition")
                result["warnings"].append("The acquisition plan is complete but no CSV/SIT/MET exists yet, so the native weather preflight and the annual simulation are planned, not performed")
                result["pending_stage"] = "acquisition"
                return _stop(result, "planned", "ready_for_weather")
            acquire, stopped = _phase(result, "acquisition", lambda: request_weather(False))
            if stopped is not None: return stopped
            result["preview"]["weather"] = acquire
            result["artifacts"]["acquire"] = dict(acquire.get("artifacts") or {})
            _inherit(result, acquire, "acquisition")
            if acquire.get("review_required"): inherited_review = True
            if acquire.get("status") not in ACQUIRE_SUCCESS:
                return _stop(result, "acquisition", "failed" if acquire.get("status") == "failed" else "blocked")
            acquired_loc = _acquired_place(acquire)
            csv_name = (acquire.get("created_files", {}).get("csv") or {}).get("name") or csv_name
            if not country_code and _is_text(place_country := acquired_loc.get("country_code")):
                country_code = place_country
                result["warnings"].append(f"weather.country_code was not supplied; the prepared SIT/MET use the ISO code {country_code} of the acquired place")
        prepare, stopped = _phase(result, "weather_prepare", lambda: prepare_weather(
            cli, csv_name=csv_name, year=year, sit_name=sit_name, met_name=met_name,
            country_code=country_code, time_basis=TIME_BASIS, dry_run=dry_run, allow_window_creation=allow_window_creation))
        if stopped is not None: return stopped
        result["preview"]["prepare"] = prepare
        result["artifacts"]["prepare"] = {key: str(path) for key, path in (prepare.get("artifacts") or {}).items()}
        _inherit(result, prepare, "weather_prepare")
        if prepare.get("status") not in (("ready",) if dry_run else PREPARE_SUCCESS):
            return _stop(result, "weather_prepare", "failed" if prepare.get("status") == "failed" else "blocked")
        if prepare.get("status") == "needs_review": inherited_review = True
        if dry_run:
            _, stopped_hz = _resolve_hz(acquired_loc)
            if stopped_hz is not None: return stopped_hz
            result["pending_stage"] = "weather_prepare"
            return _stop(result, "planned", "ready_for_weather")
        manifest_name = Path((prepare.get("artifacts") or {}).get("manifest", "")).name or manifest_name
    elif synthetic_weather:
        result["warnings"].append(f"weather.mode='synthetic_from_site' runs PVsystCLI with --synthetic-weather from the monthly site file {sit_name} without a pre-built hourly .MET file.")
    elif not manifest_name:
        result["warnings"].append("No prepared weather manifest was supplied for the existing weather inputs; the native source-weather comparison is skipped and the source time series remains unverified")
    if mode == "existing":
        try:
            check_existing_weather(cli.workspace, year, sit_name, met_name, manifest_name, check_manifest=fallback)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            _issue(result, "weather_manifest_name", exc)
            return _stop(result, "weather_prepare")
    if not dry_run:
        created, error = _init_layout(cli, store)
        result["preview"]["workspace"]["created_directories"] = created
        if error is not None:
            _issue(result, "workspace_init", error)
            return _stop(result, "workspace_init", "failed")
    resolved_horizon, stopped_hz = _resolve_hz(acquired_loc)
    if stopped_hz is not None: return stopped_hz
    if fallback:
        if dry_run:
            result["pending_stage"] = "template_seed"
            return _stop(result, "planned", "ready_for_weather")
        seed, stopped = _phase(result, "template_seed", lambda: prepare_standard_template(
            cli, store, ond_electrical=components["OND"]["electrical"], pan_name=pan_name, ond_name=ond_name,
            new_project=seed_project, dry_run=False, capacity=flat_capacity, allow_window_creation=allow_window_creation, allow_synthesize=True,
        ))
        if stopped is not None: return stopped
        result["preview"]["template_seed_write"] = seed
        result["artifacts"]["seed"] = {"project": seed_project, "variant": SEED_VARIANT, "files": seed.get("files")}
        _inherit(result, seed, "template_seed")
        if seed.get("status") != "created":
            result["warnings"].append(RETAINED_NOTE)
            return _stop(result, "template_seed", "failed" if seed.get("status") == "failed" else "blocked")
        confirmed, stopped = _phase(result, "template_seed", lambda: discover(flat_capacity, seed_project, SEED_VARIANT))
        if stopped is not None:
            result["warnings"].append(RETAINED_NOTE)
            return stopped
        result["preview"]["seed_confirmed"] = confirmed if verbose else _compact_discovery(confirmed)
        if confirmed.get("status") != "ready" or not confirmed.get("selected"):
            _inherit(result, confirmed, "template_seed")
            result["warnings"].append(RETAINED_NOTE)
            return _stop(result, "template_seed")
        if (drift := _identity_drift(components, confirmed["selected"])) is not None:
            _issue(result, "discovery", drift)
            result["warnings"].append(RETAINED_NOTE)
            return _stop(result, "discovery")
        components = confirmed["selected"]
        result["selected"] = confirmed["selected"]
        result["warnings"].append(f"The written seed {seed_project}/{SEED_VARIANT} reads back the requested components and counts; the annual simulation runs on the working copy named by new_project")
    evidence["review_required"] = bool(inherited_review)
    if result.get("design_digest"):
        evidence["design_digest"] = result["design_digest"]
    phase_name = "project_preparation" if prepare_only else "simulation"
    context = {"preparation_context": {"request": spec, "selected": result["selected"], "envelope": result["preview"]["envelope"], "review_required": inherited_review, "warnings": list(result["warnings"])}} if prepare_only else {}
    if prepare_only and source_context is not None:
        context["preparation_context"]["source_binding"] = source_context
        context["preparation_context"]["review_required"] |= bool(source_context.get("needs_review"))
    report_language = spec.get("report_language", "en")
    if is_utility:
        simulation, stopped = _phase(result, phase_name, lambda: run_utility_design(
            cli, store, spec=spec, pan_info=components["PAN"], ond_info=components["OND"],
            capacity_plan=utility_plan, sit_name=sit_name, met_name=met_name, design_evidence=evidence,
            weather_manifest_name=manifest_name, dry_run=dry_run, prepare_only=prepare_only,
            preparation_context=context.get("preparation_context"), allow_window_creation=allow_window_creation,
            synthetic_weather=synthetic_weather, report_language=report_language, horizon=resolved_horizon))
    else:
        runner = prepare_template if prepare_only else simulate_template
        runner_kwargs = {"allow_window_creation": allow_window_creation} if prepare_only else {}
        simulation, stopped = _phase(result, phase_name, lambda: runner(
            cli, store, template_project=template_project, variant=variant, new_project=new_project,
            pan_name=pan_name, ond_name=ond_name, site_name=sit_name, met_name=met_name, tilt=tilt,
            year=year, dry_run=dry_run, capacity=flat_capacity, weather_manifest_name=manifest_name, design_evidence=evidence,
            azimuth=azimuth, losses=losses or None, report_pages=spec.get("report_pages"),
            synthetic_weather=synthetic_weather, report_language=report_language,
            p50_p90=spec.get("p50_p90"), horizon=resolved_horizon, **context, **runner_kwargs))
    if stopped is not None:
        result["warnings"].append(RETAINED_NOTE)
        return stopped
    result["preview"][phase_name] = simulation
    result["artifacts"]["project_preparation" if prepare_only else "simulate"] = dict(simulation.get("artifacts") or {})
    result["metrics"] = simulation.get("metrics")
    for k in ("design_temperatures_c", "project_temperatures_c", "weather_comparison", "weather_provenance",
              "physical_effects", "native_meter_coverage", "report_status", "simulation_status", "preserved_csv",
              "diagnostics", "bifacial_metrics", "electrical_shading_metrics", "utility_summary", "shading_outcome", "p50_p90",
              "generated_meteo", "generated_meteo_sha256", "synthetic_rebind_verified", "loss_baseline_disclosure"):
        if simulation.get(k) is not None: result[k] = simulation[k]
    result["recovery"] = list(simulation.get("recovery") or [])
    _inherit(result, simulation, phase_name)
    accepted = ("prepared", "needs_review") if prepare_only else SIMULATE_SUCCESS
    if simulation.get("status") not in (("ready",) if dry_run else accepted):
        if simulation.get("status") == "failed": result["warnings"].append(RETAINED_NOTE)
        return _stop(result, simulation.get("stage") or phase_name, "failed" if simulation.get("status") == "failed" else "blocked")
    result["execution_preflight_complete"] = True
    if dry_run: return _stop(result, simulation.get("stage") or "preflight", "ready")
    if prepare_only:
        result["prepared"] = simulation.get("prepared", False)
        result["prepared_project"] = {"project": new_project, "variant": variant, "year": year, "site": sit_name, "met": met_name, "manifest": simulation["artifacts"].get("manifest"),
            **({"synthetic_weather": True, "bootstrap_met": (simulation.get("request") or {}).get("met_name") or ""} if synthetic_weather else {})}
        if synthetic_weather:
            result["warnings"].append(f"Prepared project holds a bootstrap .MET until synthetic weather runs; invoke pvsyst_run_simulation with site_name='{sit_name}' and synthetic_weather=True (omit start_date/end_date).")
    elif is_utility or "native_consumption_verified" in simulation:
        result["native_consumption_verified"] = bool(simulation.get("native_consumption_verified", False))
    result["status"] = "needs_review" if inherited_review or simulation["status"] == "needs_review" else ("prepared" if prepare_only else "completed")
    result["stage"] = simulation.get("stage") or ("prepared" if prepare_only else "completed")
    return result
def simulate_design(cli, store, *, spec: dict, dry_run=True, allow_window_creation=None, verbose=False, preview_scene_out=None, input_report=None) -> DesignFlowResult:
    """Run the unified single-project design flow for one workspace."""
    with store.lock:
        if isinstance(spec, dict) and spec.get("sensitivity") is not None:
            from pvsyst_auto.workflows._sensitivity import run_sensitivity
            result = run_sensitivity(_design_flow, cli, store, spec, dry_run, allow_window_creation=allow_window_creation,
                                     verbose=verbose, preview_scene_out=preview_scene_out, input_report=input_report)
        else:
            result = _design_flow(cli, store, spec, dry_run, allow_window_creation=allow_window_creation, verbose=verbose,
                                  preview_scene_out=preview_scene_out, input_report=input_report)
        return compact_design_response(result, verbose=verbose)
def prepare_design_project(cli, store, *, spec: dict, dry_run=True, source_context=None, allow_window_creation=None, verbose=False) -> DesignFlowResult:
    """Prepare without an annual run; optional already-bound source provenance stays metadata."""
    with store.lock:
        return compact_design_response(_design_flow(cli, store, spec, dry_run, prepare_only=True, source_context=source_context,
                            allow_window_creation=allow_window_creation, verbose=verbose), verbose=verbose)
