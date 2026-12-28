"""Projects, Variants, Components, and Setup/License MCP operations."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Annotated, Any, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator
from pvsyst_auto.api.schemas import (
    BifacialUpdates, SourceDeclarationRequest, SourceTextRequest, StrictNum, _StrictModel,
)
from pvsyst_auto.api.context import (
    categorized_tool, cli, component_call, components,
    resolve_lazy_attr, variant_call,
)
from pvsyst_auto.project.paths import VARIANT_ID_RE

_PREFIXED_VARIANT_RE = re.compile(r"\.(V[C-Z][0-9A-Za-z])$", re.IGNORECASE | re.ASCII)


def _reject_prefixed_variant(variant: str) -> None:
    if isinstance(variant, str) and not VARIANT_ID_RE.fullmatch(variant):
        if match := _PREFIXED_VARIANT_RE.search(variant.strip()):
            bare = match.group(1).upper()
            raise ValueError(
                f"Variant must be a VC0-VZZ identifier without directories; "
                f"pass bare variant ID {bare!r} without project prefix or extension"
            )

_LAZY_EXPORTS = {
    "build_sourced_component": "pvsyst_auto.components.builder",
}


def __getattr__(name: str):
    if mod_path := _LAZY_EXPORTS.get(name):
        return resolve_lazy_attr(globals(), name, mod_path)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class GeneratorUpdates(_StrictModel):
    enabled: StrictBool | None = None
    filename: str | None = None
    operating_power_kw: StrictNum | None = None
    thresholds: dict[str, dict[str, StrictNum]] | None = None


class SoilingUpdates(_StrictModel):
    """Explicit native soiling mode and GUI-precision percentage values."""
    mode: Literal["none", "constant", "monthly"]
    yearly_loss_pct: StrictNum | None = None
    monthly_loss_pct: list[StrictNum] | None = None


class UnavailabilityPeriod(_StrictModel):
    """Explicit PVsyst planned outage start timestamp (DD/MM/YY HH:MM) and duration in hours."""
    date_beg: StrictStr
    duration_hours: StrictNum


class SpectralUpdates(_StrictModel):
    """Enable, configure, or disable native PVsyst spectral correction (First Solar / precipitable water)."""
    enabled: StrictBool
    coeff_set: Literal["SiMono", "SiPoly", "CdTe", "CIS", "aSi", "Custom"] = "SiMono"
    use_default_coeffs: StrictBool | None = None
    use_rel_hum: StrictBool = True
    coefficients: Annotated[list[StrictNum], Field(min_length=6, max_length=6)] | None = None


class NativeEconomicsUpdates(_StrictModel):
    """Write or remove native EconomicEval=TEcoEvaluation so PVsyst PDF reports include financial pages."""
    mode: Literal["set", "none"] = "set"
    project_life_years: Annotated[StrictInt, Field(ge=1, le=60)] = 25
    currency: StrictStr = "USD"
    capex_total: StrictNum | None = None
    annual_opex: StrictNum = 0.0
    subsidies: StrictNum = 0.0
    discount_rate_pct: StrictNum = 5.0
    inflation_rate_pct: StrictNum = 2.0
    sale_tariff: StrictNum = 0.08
    consumption_tariff: StrictNum = 0.15
    tariff_escalation_pct: StrictNum = 0.0
    inverter_lifetime_years: StrictNum = 12.0
    battery_lifetime_years: StrictNum = 10.0
    fuel_price_per_liter: StrictNum = 1.50

    @model_validator(mode="after")
    def _validate_mode(self):
        if self.mode == "none" and (self.model_fields_set - {"mode"}):
            raise ValueError("native_economics_updates with mode='none' accepts no additional keys")
        return self


class SystemUnavailabilityUpdates(_StrictModel):
    """Configure explicit outage periods, random outage settings, or remove existing native PV-system outages."""
    mode: Literal["none", "periods", "random"]
    periods: Annotated[list[UnavailabilityPeriod], Field(min_length=1, max_length=1000)] | None = None
    time_fraction_pct: Annotated[StrictNum, Field(gt=0.0, le=100.0)] | None = None
    period_count: Annotated[StrictInt, Field(ge=1, le=1000)] | None = None
    min_duration_hours: Annotated[StrictInt, Field(ge=1, le=8760)] | None = None
    max_duration_hours: Annotated[StrictInt, Field(ge=1, le=8760)] | None = None
    random_seed: Annotated[StrictInt, Field(ge=0, le=999999)] | None = None


class GridLimitUpdates(_StrictModel):
    """Native constant active-power limit at the grid injection point."""
    mode: Literal["none", "constant"]
    limit_kw: StrictNum | None = None


class AuxiliaryUpdates(_StrictModel):
    """Explicit native whole-system operating/night auxiliary powers in kW."""
    mode: Literal["none", "constant", "profile"]
    operating_kw: StrictNum | None = None
    night_kw: StrictNum | None = None
    operating_threshold_kw: StrictNum | None = None
    proportional_w_per_kw: StrictNum | None = None
    proportional_threshold_kw: StrictNum | None = None


class SeasonalUpdates(_StrictModel):
    """Explicit native summer/winter angles and winter-month selection."""
    summer_tilt: StrictNum
    winter_tilt: StrictNum
    winter_months: list[StrictInt]
    orientation_name: StrictStr | None = None


class HorizonUpdates(_StrictModel):
    """Native far-horizon points in PVsyst azimuth/elevation degrees."""
    mode: Literal["none", "profile"]
    points: list[list[StrictNum]] | None = None
    profile_name: StrictStr | None = None


class InverterTemperatureUpdates(_StrictModel):
    """Explicit native temperature mode and both saved temperature values in degC."""
    mode: Literal["ambient", "offset", "fixed"]
    offset_c: StrictNum | None = None
    fixed_c: StrictNum | None = None


class AgeingUpdates(_StrictModel):
    """Mount or update zero-template pvAgeing degradation settings inside pvMainArray."""
    simulation_year: StrictInt
    annual_module_degradation_percent: StrictNum
    imp_degrad_sharing_percent: StrictNum | None = None
    keep_mc_values: StrictBool | None = None
    modules_rms_year_isc_percent: StrictNum | None = None
    modules_rms_year_voc_percent: StrictNum | None = None


class IamUpdates(_StrictModel):
    """Component IAM bit or the ASHRAE model; PAN curve data is never written."""
    mode: Literal["component", "ashrae"]
    ashrae_b0: StrictNum | None = None


class StringMismatchUpdates(_StrictModel):
    """Native string-voltage-mismatch default bit or one explicit manual percentage."""
    mode: Literal["default", "constant"]
    loss_percent: StrictNum | None = None


class PowerFactorUpdates(_StrictModel):
    """Explicit native signed tangent values; no cosine or reactive-power calculation."""
    mode: Literal["none", "constant", "monthly"]
    pnom_limit: Literal["native", "active", "apparent"]
    tan_phi: StrictNum | None = None
    monthly_tan_phi: list[StrictNum] | None = None


class PowerControlLimitUpdates(_StrictModel):
    """Explicit native limit quantity, application point and loss classification."""
    mode: Literal["none", "constant"]
    quantity: Literal["active", "apparent"]
    point: Literal["injection", "inverter"]
    limit: StrictNum | None = None
    separate_loss: StrictBool | None = None


class PowerControlsUpdates(_StrictModel):
    """Combined power factor and grid limit transaction."""
    power_factor: PowerFactorUpdates
    grid_limit: PowerControlLimitUpdates


class P50P90Updates(_StrictModel):
    """Zero-template P50/P90 probabilistic parameters (mount, update, or remove via mode='none')."""
    mode: Literal["set", "none"] | None = None
    MeteoKind: Literal["SpecYear", "TMY", "MonthAverage"] = "TMY"
    P90Custom: StrictInt = 90
    PxxCustom: StrictInt = 95
    PxxReport: StrictBool = True
    PxxMainResults: StrictBool = False
    PlotKind: StrictInt = 1
    YearDevFromAver: StrictNum = 0.0
    MeteoAnnualVariab: StrictNum = 4.0
    PVModelVariab: StrictNum = 1.0
    InverterVariab: StrictNum = 0.5
    SoilingVariab: StrictNum = 1.0
    DegradVariab: StrictNum = 1.0
    CustomVariab: StrictNum = 0.0
    CustomVarLabel: StrictStr = "Custom variability"

    @model_validator(mode="after")
    def _validate_mode(self):
        if self.mode == "none" and (self.model_fields_set - {"mode"}):
            raise ValueError("p50_p90_updates with mode='none' accepts no additional keys")
        return self


@categorized_tool()
def pvsyst_list_projects() -> list[str]:
    """List PRJ filenames in the configured workspace."""
    return cli().list_projects()


@categorized_tool()
def pvsyst_get_variant_parameters(
    project: str,
    variant: str,
    include_saved_results: StrictBool = False,
    include_economics: StrictBool = False,
    include_topology: StrictBool = False,
) -> dict:
    """Inspect stored variant state (orientations, subarrays, inverter_state, main_array, losses,
    energy management, transformers, cabling, storage, shading_scene) plus optional saved_results,
    economics, pvCircuit topology. Pass bare variant VC0-VZZ (e.g. 'VC0', not 'Project.VC0')."""
    _reject_prefixed_variant(variant)
    return variant_call(
        "inspect_parameters", project, variant,
        include_saved_results=include_saved_results,
        include_economics=include_economics,
        include_topology=include_topology,
    )


@categorized_tool()
def pvsyst_update_variant_parameters(
    project: str, variant: str,
    expected_sha256: str | None = None, subarray_id: StrictInt = 1,
    orientation_id: StrictInt = 1,
    subarray_updates: dict[str, StrictNum] | None = None,
    orientation_updates: dict[str, StrictNum] | None = None,
    generator_updates: GeneratorUpdates | None = None,
    dry_run: StrictBool = False,
    power_sharing_enabled: StrictBool | None = None,
    independent_mppt_enabled: StrictBool | None = None,
    main_array_updates: dict[str, StrictNum] | None = None,
    variant_name: StrictStr | None = None,
    add_utf8_bom: StrictBool = False,
    soiling_updates: SoilingUpdates | None = None,
    grid_limit_updates: GridLimitUpdates | None = None,
    auxiliary_updates: AuxiliaryUpdates | None = None,
    seasonal_updates: SeasonalUpdates | None = None,
    horizon_updates: HorizonUpdates | None = None,
    inverter_temperature_updates: InverterTemperatureUpdates | None = None,
    power_factor_updates: PowerFactorUpdates | None = None,
    p50_p90_updates: P50P90Updates | None = None,
    power_controls_updates: PowerControlsUpdates | None = None,
    string_mismatch_updates: StringMismatchUpdates | None = None,
    ageing_updates: AgeingUpdates | None = None,
    iam_updates: IamUpdates | None = None,
    ageing_enabled: StrictBool | None = None,
    system_unavailability_updates: SystemUnavailabilityUpdates | None = None,
    bifacial_updates: BifacialUpdates | None = None,
    spectral_updates: SpectralUpdates | None = None,
    native_economics_updates: NativeEconomicsUpdates | None = None,
) -> dict:
    """Update variant parameters (subarray/orientation/main_array scalars, generator, power sharing,
    independent MPPT, display name, soiling, grid limit, auxiliaries, seasonal tilt, horizon,
    inverter temperature, power factor, power controls, P50/P90, string mismatch, ageing, IAM,
    system unavailability periods/random/removal, bifacial pvBiFacial, spectral correction, or
    native TEcoEvaluation for PDF financial pages) with SHA-256 optimistic locking and rollback backup."""
    def _dump(model, *, exclude_none: bool = True):
        return model.model_dump(exclude_none=exclude_none) if model is not None else None

    def _dump_removable(model):
        return {"mode": "none"} if model is not None and model.mode == "none" else _dump(model)

    return variant_call(
        "update_parameters", project, variant, expected_sha256,
        subarray_id, orientation_id, subarray_updates, orientation_updates,
        _dump(generator_updates),
        dry_run, power_sharing_enabled, independent_mppt_enabled, main_array_updates, variant_name, add_utf8_bom,
        _dump(soiling_updates), _dump(grid_limit_updates), _dump(auxiliary_updates),
        _dump(seasonal_updates), _dump(horizon_updates), _dump(inverter_temperature_updates),
        _dump(power_factor_updates), _dump_removable(p50_p90_updates),
        _dump(power_controls_updates), _dump(string_mismatch_updates),
        _dump(ageing_updates), _dump(iam_updates), ageing_enabled,
        _dump(system_unavailability_updates), _dump(bifacial_updates),
        _dump(spectral_updates), _dump_removable(native_economics_updates),
    )


_ComponentTypeAll = Literal["PAN", "OND", "BTR", "GEN", "REV"]
_ListComponentLibrary = Literal["workspace", "builtin"]


@categorized_tool()
def pvsyst_list_components(
    component_type: _ComponentTypeAll,
    library: _ListComponentLibrary = "workspace",
    query: str = "",
    offset: StrictInt = 0,
    limit: StrictInt = 100,
    min_power_w: StrictNum | None = None,
    max_power_w: StrictNum | None = None,
    bifacial: StrictBool | None = None,
    min_system_voltage_v: StrictNum | None = None,
    voltage_standard: Literal["IEC", "UL"] | None = None,
    min_mppt: StrictInt | None = None,
    manufacturer: StrictStr | None = None,
) -> dict:
    """List PAN, OND, BTR, GEN or REV loose files in workspace or DataRO builtin libraries with electrical filtering."""
    return components().list(
        component_type, library, query, offset, limit,
        min_power_w=min_power_w, max_power_w=max_power_w,
        bifacial=bifacial, min_system_voltage_v=min_system_voltage_v,
        min_mppt=min_mppt, manufacturer=manufacturer,
        **({"voltage_standard": voltage_standard} if voltage_standard is not None else {}),
    )


@categorized_tool()
def pvsyst_update_component(
    component_type: _ComponentTypeAll,
    filename: str,
    updates: dict[str, str],
    expected_sha256: str | None = None,
    dry_run: StrictBool = False,
    curve_updates: dict[str, list[list[StrictNum]]] | None = None,
    use_file_curve: StrictBool = False,
    commercial_updates: dict[str, str] | None = None,
    remarks: list[str] | None = None,
    curve_csv: dict[str, str] | None = None,
    refit_single_diode: StrictBool = False,
) -> dict:
    """Update allowlisted scalar fields, commercial metadata, remarks (up to 5 lines),
    or Mode 1 OND (single- or 3-voltage ProfilPIOV1..3) / BTR curve tables (4..256 points
    via curve_updates or curve_csv) in a workspace component with SHA-256 optimistic locking
    and automatic backup. Set refit_single_diode=true on PAN STC edits to refit single-diode params."""
    return component_call(
        "update", component_type, filename, updates,
        expected_sha256, dry_run, curve_updates, use_file_curve,
        commercial_updates, remarks, curve_csv, refit_single_diode,
    )


def _extraction_conflicts(draft, declarations, sources, dry_run):
    from pvsyst_auto.components.source_binding import _normalize_unit

    conflicts = []
    preview_warnings = []
    metadata = draft.get("metadata", {})
    topology = metadata.get("topology") or {}
    if draft["status"] == "ambiguous_model":
        conflicts.append({"field": "model", "message": "Select an unambiguous datasheet model"})
    if topology.get("status") == "ambiguous":
        conflicts.append({"field": "NbInputs", "message": "; ".join(topology["issues"])})
    for field in metadata.get("ambiguous_fields", []):
        conflicts.append({"field": field, "message": "Resolve conflicting or ambiguous datasheet evidence before synthesis"})
    ratings = {**metadata.get("derived_fields", {}), **draft.get("extracted_fields", {})}
    for item in declarations:
        field = item["field"]
        rating = ratings.get(field)
        if not rating or (item["value"] == rating["value"] and _normalize_unit(item["unit"]) == _normalize_unit(rating["unit"])):
            continue
        source = sources.get(item["source_id"], {})
        issue = {"field": field, "message": f"Declaration conflicts with the extracted {field} rating "
                 f"({rating['value']} {rating['unit']}); reconcile the sources before building"}
        if (dry_run and source.get("kind") == "manufacturer" and field == "NbMPPT"
                and not topology and metadata.get("inferred_total_idc_max_a") is not None):
            preview_warnings.append(issue)
        else:
            conflicts.append(issue)
    return conflicts, preview_warnings


@categorized_tool()
def pvsyst_build_sourced_component(
    component_type: Literal["PAN", "OND", "BTR"], new_name: StrictStr,
    manufacturer: StrictStr, model: StrictStr,
    sources: Annotated[dict[str, SourceTextRequest], Field(min_length=1, max_length=16)] | None = None,
    declarations: Annotated[list[SourceDeclarationRequest], Field(min_length=1, max_length=32)] | None = None,
    template_name: StrictStr | None = None,
    chemistry: Literal["LFP", "NMC"] | None = None,
    source_library: Literal["workspace", "builtin"] = "workspace", dry_run: StrictBool = True,
    acknowledge_inherited_model: StrictBool = False,
    cell_technology: Literal["auto", "perc", "topcon", "hjt", "ibc", "cdte"] = "auto",
    iam_preset: Literal["auto", "fresnel_ar", "ashrae_ar", "fresnel_normal", "ashrae_std", "none"] = "auto",
    advanced_physics: dict[str, Any] | None = None,
    datasheet_text: StrictStr | None = None,
    datasheet_name: StrictStr | None = None,
    verbose: StrictBool = False,
) -> dict:
    """Build PAN, OND or Li-ion BTR from citations, datasheet_text or UserData datasheet_name (.pdf/.txt/.md; PAN also accepts supplier text .PAN).
    Canonical fields: PAN (PNom, Vmp, Imp, Voc, ISC, MuISC, muVocSpec, muPmpReq), OND (PNomConv, VOutConv, VMppMin, VMPPMax, VAbsMax, VNomEff1..3), BTR (CapNomC10, EnergyKWh, VNom).
    If user inputs are incomplete or defaulted_fields/recommended_web_queries are returned, proactively search the official manufacturer datasheet before finalizing.
    Optional advanced_physics (zero-template only) accepts PAN (iam_profile_points,
    low_light_200_rel_eff_pct, calibrate_mu_gamma), OND (thermal_derating), and BTR
    (capa_courant_points, capa_temper_points, nb_cycle_max_points, soc_min/max, temp_min_charge/disch_c,
    peukert_coeff, activ_e_res_int)."""
    from pvsyst_auto.components.builder import _component_preflight, build_sourced_component
    src_dump = {key: entry.model_dump(exclude_none=True) for key, entry in sources.items()} if sources else {}
    decl_dump = [entry.model_dump(exclude_none=True) for entry in declarations] if declarations else []
    extract_meta: dict[str, Any] | None = None
    derived_idc_max: tuple[float, str] | None = None
    if datasheet_text is not None or datasheet_name is not None:
        from pvsyst_auto.components.datasheet_extract import _REQUIRED_FIELDS, extract_datasheet_draft
        from pvsyst_auto.project.paths import workspace_file
        ds_path = None
        if datasheet_name is not None:
            ext = Path(datasheet_name).suffix.lower()
            if ext not in (".pdf", ".txt", ".md") and not (ext == ".pan" and component_type == "PAN"):
                raise ValueError("Use .pdf, .txt or .md in UserData, or supplier text .PAN for modules only")
            workspace = cli().workspace
            ds_path = workspace_file(workspace, "UserData", datasheet_name, ext)
            if ext == ".pan" and ds_path != workspace.resolve() / "UserData" / datasheet_name:
                raise ValueError("Supplier PAN must be a direct UserData file")
        draft = extract_datasheet_draft(
            component_type=component_type, datasheet_text=datasheet_text, datasheet_path=ds_path,
            manufacturer=manufacturer, model=model,
        )
        extract_meta = {
            "status": draft["status"], "extracted_count": draft.get("extracted_count", 0),
            "missing_required_fields": draft.get("missing_required_fields", []),
            "physics_issues": draft.get("physics_issues", []),
            **({k: draft[k] for k in ("selected_model_column", "ambiguities", "missing_bindable_fields") if k in draft}),
        }
        if draft["status"] == "needs_ocr_or_vision" and not decl_dump:
            return draft
        conflicts, preview_warnings = _extraction_conflicts(draft, decl_dump, src_dump, dry_run)
        for sk, sv in (draft.get("sources") or {}).items():
            if sk in src_dump and src_dump[sk] != sv:
                conflicts.append({"field": "sources." + sk, "message": "Use a separate ID for explicit sources; "
                                  "the extracted source cannot be replaced."})
            src_dump[sk] = sv
        if component_type == "PAN":
            from pvsyst_auto.components._citation_spans import pan_header_declarations

            draft["declarations"].extend(pan_header_declarations(draft))
        existing_fields = {d["field"] for d in decl_dump}
        for d in draft.get("declarations") or []:
            if d["field"] not in existing_fields:
                decl_dump.append(d)
        declared = {entry["field"] for entry in decl_dump}
        if conflicts or draft.get("missing_required_fields") or existing_fields or advanced_physics:
            binding, details = _component_preflight(
                component_type, template_name, manufacturer, model, src_dump, decl_dump, advanced_physics,
                required=(*_REQUIRED_FIELDS[component_type], *draft.get("missing_required_fields", [])),
                conflicts=conflicts,
            )
            if details:
                issues = binding["issues"]
                missing = details.get("missing_required_fields", [])
                if missing and len(issues) == 1:
                    issues = [issues[0]["message"]]
                return {
                    "status": "blocked", "stage": "preflight", "component_created": False, "dry_run": dry_run,
                    "issues": issues, "warnings": binding["warnings"], "provenance": binding["provenance"],
                    "datasheet_extraction": extract_meta, "extracted_fields": draft.get("extracted_fields", {}),
                    **details,
                }
            if draft.get("missing_required_fields"):
                extract_meta["resolved_by_declarations"] = draft["missing_required_fields"]
        detected_tech = (draft.get("metadata") or {}).get("cell_technology")
        if cell_technology == "auto" and detected_tech in ("perc", "topcon", "hjt", "ibc", "cdte"):
            cell_technology = detected_tech
        if chemistry is None and (draft.get("metadata") or {}).get("chemistry") in ("LFP", "NMC"):
            chemistry = draft["metadata"]["chemistry"]
        if component_type == "OND" and not template_name and "IDCMax" not in declared and "NbMPPT" not in existing_fields:
            meta = draft.get("metadata") or {}
            inferred = meta.get("inferred_total_idc_max_a")
            per_mppt = meta.get("max_input_current_per_mppt_a")
            nb_mppt = next((entry.get("value") for entry in decl_dump if entry["field"] == "NbMPPT"), None)
            if (
                type(inferred) in (int, float) and inferred > 0
                and type(per_mppt) in (int, float) and per_mppt > 0
                and type(nb_mppt) in (int, float) and nb_mppt >= 1 and float(nb_mppt).is_integer()
                and abs(float(inferred) - float(per_mppt) * float(nb_mppt)) <= 0.05
            ):
                reason = (
                    f"derived from cited NbMPPT ({int(nb_mppt)}) x datasheet max input current per MPPT "
                    f"({per_mppt:g} A); review per-MPPT limits separately"
                )
                derived_idc_max = (round(float(inferred), 2), reason)
    eff_chemistry = chemistry or "LFP"
    if not src_dump or not decl_dump:
        binding, details = _component_preflight(component_type, template_name, manufacturer, model, src_dump,
                                               decl_dump, advanced_physics)
        return {"status": "blocked", "stage": "preflight", "component_created": False, "dry_run": dry_run,
                "issues": binding["issues"], "warnings": binding["warnings"], **details}
    res = build_sourced_component(
        components(),
        component_type=component_type,
        new_name=new_name,
        manufacturer=manufacturer,
        model=model,
        sources=src_dump,
        declarations=decl_dump,
        template_name=template_name,
        chemistry=eff_chemistry,
        source_library=source_library,
        dry_run=dry_run,
        acknowledge_inherited_model=acknowledge_inherited_model,
        cell_technology=cell_technology,
        iam_preset=iam_preset,
        advanced_physics=advanced_physics,
        verbose=verbose,
        **({"derived_idc_max": derived_idc_max} if derived_idc_max is not None else {}),
    )
    if extract_meta is not None:
        res["datasheet_extraction"] = extract_meta
        res["warnings"].extend(preview_warnings)
    return res


@categorized_tool()
def pvsyst_capabilities(command: StrictStr | None = None) -> dict:
    """List commands and option names actually available in the installed CLI (or one named command)."""
    cmd: str | None = None
    if command is not None:
        cmd = command.strip()
        if cmd == "simulate":
            raise ValueError("Use the PVsystCLI command name 'run-simulation' for simulation capabilities")
        if not cmd or not re.fullmatch(r"[a-z][a-z-]+", cmd):
            raise ValueError("command must be a valid PVsystCLI subcommand name (e.g. 'run-simulation')")
    current = cli()
    commands = current.capabilities() if cmd is None else current.capabilities(cmd)
    return {
        "version": current.version(),
        "commands": commands,
        "workspace_protection": current.queue.protection,
        "queue_timeout_s": current.queue.timeout,
        "last_queue_wait_s": round(current.queue.wait_seconds, 3),
        "storage_coupling_support": {
            "native_pvGridStorage": "AC-coupled (BattRect/BattInv) verified on PVsystCLI 8.1.7 rev49382",
            "dc_coupled_hybrid_bess": "Use pvsyst_optimize_bess_sizing(bess_params={'coupling': 'analytical_dc_coupled'}) for DC-bus clipping recovery",
        },
    }


@categorized_tool()
def pvsyst_license_info() -> dict:
    """Read CLI license state and quota without returning keys or Host ID."""
    return cli().license_info()


@categorized_tool()
def pvsyst_license_activate(key: str, confirm: StrictBool = False) -> dict:
    """Activate a CLI license using a supplied key (requires confirm=true)."""
    return cli().license_activate(key, confirm=confirm)


@categorized_tool()
def pvsyst_license_deactivate(customer_id: str, confirm: StrictBool = False) -> dict:
    """Deactivate this computer's CLI license (requires confirm=true)."""
    return cli().license_deactivate(customer_id, confirm=confirm)


@categorized_tool()
def pvsyst_license_sync(confirm: StrictBool = False) -> dict:
    """Synchronize CLI license information with its server (requires confirm=true)."""
    return cli().license_sync(confirm=confirm)


@categorized_tool()
def pvsyst_export_logs() -> dict:
    """Export CLI diagnostic logs to a ZIP archive under workspace/Results."""
    root = cli().workspace.resolve(strict=True)
    folder = (root / "Results").resolve()
    if root not in folder.parents:
        raise ValueError("Results folder resolves outside the workspace")
    return {"zip": str(cli().export_logs(folder))}
