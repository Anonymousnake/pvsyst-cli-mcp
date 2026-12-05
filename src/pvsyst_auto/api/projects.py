"""Projects & Variants MCP operations; native and domain behavior stays in the existing modules."""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator
from pvsyst_auto.api.schemas import (
    BifacialUpdates, HvTransformerSpec, MeshHouseSpec, ModuleGeometry, MvTransformerSpec,
    NamedPVTablesLayout, ObstacleSpec, PlacedPVTableLayout, SingleDesignRequest,
    SourceDeclarationRequest, SourceTextRequest, StrictNum, StringLayoutBinding,
    TrackingControls, _StrictModel, RoofSpec,
)
from pvsyst_auto.api.schemas_repower import ACCablingUpdates, DCCablingUpdates
from pvsyst_auto.api.context import _maybe_autoload_active_tools, categorized_tool, cli, component_call, components, resolve_lazy_attr, variant_call, variant_store

_LAZY_EXPORTS = {
    "build_sourced_component": "pvsyst_auto.components.builder",
    "prepare_design_project": "pvsyst_auto.workflows.design",
    "create_tracking_variant": "pvsyst_auto.project.tracking",
    "create_house_pv_scene": "pvsyst_auto.scene.author",
    "read_house_pv_scene": "pvsyst_auto.scene.reader",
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
class OrientationConvertParams(_StrictModel):
    """Target orientation geometry parameters for pvsyst_convert_orientation."""
    tilt_deg: StrictNum | None = None
    azimuth_deg: StrictNum | None = None
    base_slope_deg: StrictNum | None = None
    summer_tilt_deg: StrictNum | None = None
    winter_tilt_deg: StrictNum | None = None
    winter_months: list[StrictInt] | None = None
    pitch_m: StrictNum | None = None
    collector_width_m: StrictNum | None = None
    shed_count: StrictInt | None = None
    axis_azimuth_deg: StrictNum | None = None
    min_phi_deg: StrictNum | None = None
    max_phi_deg: StrictNum | None = None
    min_tilt_deg: StrictNum | None = None
    max_tilt_deg: StrictNum | None = None
    backtracking: StrictBool | None = None
    module_width_m: Annotated[StrictNum, Field(ge=0.1, le=100.0)] | None = None
    module_length_m: Annotated[StrictNum, Field(ge=0.1, le=100.0)] | None = None
    module_rows: Annotated[StrictInt, Field(ge=1)] | None = None
    module_columns: Annotated[StrictInt, Field(ge=1)] | None = None
    top_spacing_m: Annotated[StrictNum, Field(ge=0.0, le=100.0)] | None = None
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
class ShedGeometryUpdates(_StrictModel):
    """Explicit native Sheds/SunShields inputs; omitted values stay inherited."""
    field_tilt_deg: StrictNum | None = None
    field_azimuth_deg: StrictNum | None = None
    pitch_m: StrictNum | None = None
    collector_width_m: StrictNum | None = None
    inactive_band_width_1_m: StrictNum | None = None
    inactive_band_width_2_m: StrictNum | None = None
    shed_count: StrictInt | None = None
    module_columns: StrictInt | None = None
    cell_width_m: StrictNum | None = None
    shading_factor: StrictNum | None = None
    electrical_effect: StrictBool | None = None
class HouseSpec(_StrictModel):
    """Rectangular footprint with an explicit eave height; no other shapes are supported."""
    length_m: StrictNum
    width_m: StrictNum
    eave_height_m: StrictNum
    roof: RoofSpec
class PVTableLayout(_StrictModel):
    """One fixed table; tilt and azimuth always come from the source variant."""
    module_rows: StrictInt
    module_columns: StrictInt
    orientation: Literal["portrait", "landscape"]
    row_spacing_m: StrictNum
    column_spacing_m: StrictNum
    clearance_m: StrictNum
    edge_margin_m: StrictNum


@categorized_tool()
def pvsyst_list_projects() -> list[str]:
    """List PRJ filenames in the configured workspace."""
    return cli().list_projects()

@categorized_tool()
def pvsyst_list_variants(project: str) -> list[str]:
    """List variant IDs belonging to an existing project."""
    return cli().list_variants(project)

@categorized_tool()
def pvsyst_inspect_project(project: str) -> dict:
    """List PRJ/VC SHA-256 hashes, embedded SIT/MET references, missing workspace files, and source mismatches."""
    return variant_call("inspect_project", project)

@categorized_tool()
def pvsyst_create_project(project: str, project_content: str, variants: dict[str, str]) -> dict:
    """Create a new PRJ/VC set (1..127 variants) from complete UTF-8 text."""
    return variant_call("create_project", project, project_content, variants)

@categorized_tool()
def pvsyst_update_project_parameters(project: str, project_name: StrictStr,
                                     expected_files: dict[str, str] | None = None,
                                     dry_run: StrictBool = False,
                                     add_utf8_bom: StrictBool = False) -> dict:
    """Update a project's display title (Comment, 1..80 UTF-8 bytes) with backup and optional file hash checks."""
    return variant_call("update_project_parameters", project, expected_files, project_name, dry_run, add_utf8_bom)

@categorized_tool()
def pvsyst_update_project_sources(project: str, site_name: str, met_name: str,
                                  expected_files: dict[str, str] | None = None) -> dict:
    """Bind a workspace SIT/MET pair across PRJ and all its VC variants with backup and optional file hash checks."""
    return variant_call("update_project_sources", project, site_name, met_name, expected_files)

@categorized_tool()
def pvsyst_get_variant_components(project: str, variant: str) -> dict:
    """Read component references in a variant and its current SHA-256."""
    return variant_call("inspect", project, variant)

@categorized_tool()
def pvsyst_clone_variant(project: str, source_variant: str, new_variant: str,
                         updates: dict[str, str] | None = None, subarray_id: StrictInt = 1,
                         source_project: str | None = None) -> dict:
    """Clone a variant into a new VC (optionally from source_project) with optional component updates."""
    return variant_call("clone", project, source_variant, new_variant, updates, subarray_id, source_project)

@categorized_tool()
def pvsyst_update_variant_components(project: str, variant: str,
                                     updates: dict[str, str],
                                     expected_sha256: str | None = None,
                                     subarray_id: StrictInt = 1) -> dict:
    """Replace PAN/OND/BTR/GEN references in a variant with backup and optional SHA-256 check."""
    return variant_call("update", project, variant, updates, expected_sha256, subarray_id)

@categorized_tool()
def pvsyst_validate_variant_structure(project: str, variant: str) -> dict:
    """Validate orientation IDs, TOrientGroup counts, grid circuit references, and serialized inverter/string counts."""
    return variant_call("validate_structure", project, variant)

@categorized_tool()
def pvsyst_clone_subarray(project: str, variant: str, source_subarray_id: StrictInt,
                          expected_sha256: str | None = None,
                          clone_orientation: StrictBool = False,
                          share_inverter: StrictBool = False) -> dict:
    """Duplicate a grid subarray and its owned inverter groups (optionally cloning its fixed plane or sharing its inverter)."""
    return variant_call("clone_subarray", project, variant, source_subarray_id, expected_sha256, clone_orientation, share_inverter)

@categorized_tool()
def pvsyst_remove_subarray(project: str, variant: str, subarray_id: StrictInt,
                           expected_sha256: str | None = None,
                           remove_orientation: StrictBool = False,
                           shared_member: StrictBool = False) -> dict:
    """Remove a grid subarray and its owned inverter groups (optionally pruning an unused fixed plane or shared MPPT member)."""
    return variant_call("remove_subarray", project, variant, subarray_id, expected_sha256, remove_orientation, shared_member)

@categorized_tool()
def pvsyst_get_variant_parameters(project: str, variant: str,
                                  include_saved_results: StrictBool = False,
                                  include_economics: StrictBool = False,
                                  include_topology: StrictBool = False) -> dict:
    """Inspect stored variant state (orientations, subarrays, inverter_state, main_array, losses,
    energy management, transformers, cabling, storage, and shading_scene), optionally including
    saved_results, economics, and raw pvCircuit topology."""
    return variant_call("inspect_parameters", project, variant,
                        include_saved_results=include_saved_results,
                        include_economics=include_economics,
                        include_topology=include_topology)

@categorized_tool()
def pvsyst_review_project_inputs(project: StrictStr, variant: StrictStr,
                                  preparation_manifest_name: StrictStr) -> dict:
    """Compare a preparation manifest from pvsyst_prepare_design_project against saved project/variant fields."""
    from pvsyst_auto.engineering.review import review_project_inputs
    return review_project_inputs(variant_store(), project=project, variant=variant,
                                 preparation_manifest_name=preparation_manifest_name)

@categorized_tool()
def pvsyst_update_variant_parameters(project: str, variant: str,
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
                                      native_economics_updates: NativeEconomicsUpdates | None = None) -> dict:
    """Update variant parameters (subarray/orientation/main_array scalars, generator, power sharing,
    independent MPPT, display name, soiling, grid limit, auxiliaries, seasonal tilt, horizon,
    inverter temperature, power factor, power controls, P50/P90, string mismatch, ageing, IAM,
    system unavailability periods/random/removal, bifacial pvBiFacial, spectral correction, or
    native TEcoEvaluation for PDF financial pages) with SHA-256 optimistic locking and rollback backup."""
    def _dump(model, *, exclude_none: bool = True):
        return model.model_dump(exclude_none=exclude_none) if model is not None else None

    p50_payload = (
        None if p50_p90_updates is None
        else ({"mode": "none"} if p50_p90_updates.mode == "none" else _dump(p50_p90_updates, exclude_none=True))
    )
    return variant_call("update_parameters", project, variant, expected_sha256,
                        subarray_id, orientation_id, subarray_updates, orientation_updates,
                        _dump(generator_updates),
                        dry_run, power_sharing_enabled, independent_mppt_enabled, main_array_updates, variant_name, add_utf8_bom,
                        _dump(soiling_updates), _dump(grid_limit_updates), _dump(auxiliary_updates),
                        _dump(seasonal_updates), _dump(horizon_updates), _dump(inverter_temperature_updates),
                        _dump(power_factor_updates), p50_payload,
                        _dump(power_controls_updates), _dump(string_mismatch_updates),
                        _dump(ageing_updates), _dump(iam_updates), ageing_enabled,
                        _dump(system_unavailability_updates), _dump(bifacial_updates),
                        _dump(spectral_updates), _dump(native_economics_updates))

@categorized_tool()
def pvsyst_convert_orientation(
    project: StrictStr,
    source_variant: StrictStr,
    new_variant: StrictStr,
    target_type: Literal["fixed", "seasonal", "sheds", "tracker_ns", "tracker_2axis", "dome"],
    params: OrientationConvertParams | None = None,
    dry_run: StrictBool = True,
    variant_name: StrictStr | None = None,
    add_utf8_bom: StrictBool = False,
) -> dict:
    """Create a new variant converting an existing variant's orientation type in-place
    (fixed <-> seasonal <-> sheds <-> tracker_ns <-> tracker_2axis <-> dome), automatically stripping
    incompatible 3D shading and stale simulation caches. Defaults to dry_run=true."""
    from pvsyst_auto.project.tracking import convert_orientation
    return convert_orientation(
        variant_store(),
        project=project,
        source_variant=source_variant,
        new_variant=new_variant,
        target_type=target_type,
        params=params.model_dump(exclude_none=True) if params is not None else None,
        dry_run=dry_run,
        variant_name=variant_name,
        add_utf8_bom=add_utf8_bom,
    )

@categorized_tool()
def pvsyst_create_tracking_variant(project: StrictStr, source_variant: StrictStr,
                                   new_variant: StrictStr, tracking: TrackingControls,
                                   dry_run: StrictBool = True,
                                   variant_name: StrictStr | None = None,
                                   add_utf8_bom: StrictBool = False) -> dict:
    """Create a new variant updating tracking parameters (UnlimTracking, TrackHorizNSAxis,
    TrackTiltedAxis, TrackVertAxis, TrackSunShield, TrackHorizAxis, TrackTwoAxis, TrackFrameNS,
    or TrackFrameEW) on an existing tracking template."""
    fn = resolve_lazy_attr(globals(), "create_tracking_variant", "pvsyst_auto.project.tracking")
    return fn(variant_store(), project=project, source_variant=source_variant,
                                   new_variant=new_variant, tracking=tracking.model_dump(exclude_none=True),
                                   dry_run=dry_run, variant_name=variant_name,
                                   add_utf8_bom=add_utf8_bom)

@categorized_tool()
def pvsyst_create_ac_cabling_variant(project: StrictStr, source_variant: StrictStr,
                                     new_variant: StrictStr, ac: ACCablingUpdates,
                                     dry_run: StrictBool = True, variant_name: StrictStr | None = None,
                                     add_utf8_bom: StrictBool = False) -> dict:
    """Create a new variant configuring uniform per-inverter AC cable length (0.1 m precision)
    and optional conductor/section."""
    from pvsyst_auto.energy.system import create_ac_cabling_variant
    return create_ac_cabling_variant(variant_store(), project=project, source_variant=source_variant,
        new_variant=new_variant, ac=ac.model_dump(exclude_none=True), dry_run=dry_run,
        variant_name=variant_name, add_utf8_bom=add_utf8_bom)

@categorized_tool()
def pvsyst_create_dc_cabling_variant(project: StrictStr, source_variant: StrictStr,
                                     new_variant: StrictStr, dc: DCCablingUpdates,
                                     dry_run: StrictBool = True,
                                     variant_name: StrictStr | None = None,
                                     add_utf8_bom: StrictBool = False) -> dict:
    """Create a new variant configuring DC cabling resistance (mOhm) or STC loss (%) headlessly;
    built-in encrypted .PAN modules support mode='resistance' and reject mode='percent'."""
    from pvsyst_auto.energy.dc import create_dc_cabling_variant
    return create_dc_cabling_variant(variant_store(), project=project, source_variant=source_variant,
        new_variant=new_variant, dc=dc.model_dump(exclude_none=True), dry_run=dry_run,
        variant_name=variant_name, add_utf8_bom=add_utf8_bom)

@categorized_tool()
def pvsyst_configure_transformers(
    project: StrictStr,
    source_variant: StrictStr,
    new_variant: StrictStr,
    mv: MvTransformerSpec | None = None,
    hv: HvTransformerSpec | None = None,
    remove_transformers: StrictBool = False,
    dry_run: StrictBool = True,
    variant_name: StrictStr | None = None,
    add_utf8_bom: StrictBool = False,
) -> dict:
    """Create a new variant configuring single/parallel MV transformers, optional cascaded HV substation
    transformer, custom iron/copper losses, MV/HV AC collection cables, and night disconnect (or strip all
    transformers with remove_transformers=true). Enforces PVsyst 8.1.7 native rating (80%-200% PNomInvAC),
    voltage ordering, and loss bounds (<=1% iron, <=5% copper). Defaults to dry_run=true."""
    from pvsyst_auto.energy.transformers import configure_transformers
    mv_payload = (
        {"night_disconnect": mv.night_disconnect}
        if (mv is not None and mv.model_fields_set == {"night_disconnect"})
        else (mv.model_dump(exclude_none=True) if mv is not None else None)
    )
    return configure_transformers(
        variant_store(),
        project=project,
        source_variant=source_variant,
        new_variant=new_variant,
        mv=mv_payload,
        hv=hv.model_dump(exclude_none=True) if hv is not None else None,
        remove_transformers=remove_transformers,
        dry_run=dry_run,
        variant_name=variant_name,
        add_utf8_bom=add_utf8_bom,
    )

@categorized_tool()
def pvsyst_create_shed_geometry_variant(project: StrictStr, source_variant: StrictStr,
                                        new_variant: StrictStr, geometry: ShedGeometryUpdates,
                                        dry_run: StrictBool = True,
                                        variant_name: StrictStr | None = None,
                                        add_utf8_bom: StrictBool = False) -> dict:
    """Create a new variant updating Sheds or SunShields pitch, tilt, count, width,
    inactive bands, shading factor, or electrical shading flag."""
    from pvsyst_auto.project.bifacial import create_shed_variant
    return create_shed_variant(variant_store(), project=project, source_variant=source_variant,
        new_variant=new_variant, geometry=geometry.model_dump(exclude_none=True),
        dry_run=dry_run, variant_name=variant_name, add_utf8_bom=add_utf8_bom)

@categorized_tool()
def pvsyst_create_house_pv_scene(project: StrictStr, variant: StrictStr, output_name: StrictStr,
                                 house: MeshHouseSpec | HouseSpec,
                                 layout: NamedPVTablesLayout | PlacedPVTableLayout | PVTableLayout,
                                 dry_run: StrictBool = True,
                                 module_geometry: ModuleGeometry | None = None,
                                 string_layout: StringLayoutBinding | None = None,
                                 obstacles: list[ObstacleSpec] | None = None) -> dict:
    """Serialize named architectural meshes, rooftop PV tables, optional per-cell string_layout,
    and optional environment obstacles (building, tree, wall, mesh) into a PVCollada 2.0 (.pvc2)
    scene in workspace/UserData."""
    store = variant_store()
    fn = resolve_lazy_attr(globals(), "create_house_pv_scene", "pvsyst_auto.scene.author")
    return fn(store, store.components, project=project, variant=variant,
                                 output_name=output_name, house=house.model_dump(),
                                 layout=layout.model_dump(exclude_none=True), dry_run=dry_run,
                                 module_geometry=(module_geometry.model_dump()
                                                  if module_geometry is not None else None),
                                 string_layout=(string_layout.model_dump(exclude_none=True)
                                                if string_layout is not None else None),
                                 obstacles=([obs.model_dump(exclude_none=True) for obs in obstacles]
                                            if obstacles is not None else None))

@categorized_tool()
def pvsyst_read_house_pv_scene(scene_name: StrictStr) -> dict:
    """Parse a UserData/*.pvc2 scene or external CAD (.pvc 1.4.1 / ASCII .dxf) into structured geometry and design arguments."""
    fn = resolve_lazy_attr(globals(), "read_house_pv_scene", "pvsyst_auto.scene.reader")
    return fn(components(), scene_name)

@categorized_tool()
def pvsyst_import_house_pv_scene(scene_name: StrictStr, variant_name: StrictStr,
                                   dry_run: StrictBool = True, confirm: StrictBool = False,
                                   shading_mode: Literal["linear", "module_layout"] = "linear",
                                   method: Literal["native"] = "native") -> dict:
    """Import a .pvc2 house/PV scene into a new variant via the headless native builder,
    supporting linear and module_layout shading."""
    if method != "native":
        raise ValueError("Legacy Win32 GUI scene import ('gui') was removed in v0.6.0; use method='native'")
    if isinstance(scene_name, str) and scene_name.lower().endswith((".pvc", ".dxf")):
        return {
            "status": "blocked", "stage": "preflight", "method": method,
            "scene_name": scene_name, "dry_run": dry_run, "native_consumption_verified": False,
            "issues": ["External .pvc (1.4.1) and .dxf CAD scenes are imported for utility ground plants via "
                       "pvsyst_simulate_design / pvsyst_prepare_design_project (ground_layout.pvc_name or dxf_name), not pvsyst_import_house_pv_scene."],
        }
    store = variant_store()
    with store.lock:
        if shading_mode != "module_layout":
            # A scene whose recipe carries an explicit binding must not be fed to the linear
            # importer, which would silently ignore per-cell wiring. Detect it on the recipe and
            # stop before any write.
            fn = resolve_lazy_attr(globals(), "read_house_pv_scene", "pvsyst_auto.scene.reader")
            recovered = fn(store.components, scene_name)
            binding = (recovered.get("create_arguments") or {}).get("string_layout")
            if binding is not None:
                return {"status": "blocked", "stage": "preflight", "method": method,
                        "scene_name": scene_name, "dry_run": dry_run,
                        "native_consumption_verified": False,
                        "issues": ["This scene declares an explicit string_layout; it can only be "
                                   "imported with method='native' and shading_mode='module_layout'. "
                                   "The linear importer auto-allocates strings and will not drop "
                                   "declared per-cell wiring silently."]}
        from pvsyst_auto.native.headless import import_house_pv_scene_native
        return import_house_pv_scene_native(store, store.components, scene_name, variant_name,
                                            dry_run=dry_run, confirm=confirm, shading_mode=shading_mode)

@categorized_tool(meta={"ui": {"resourceUri": "ui://pvsyst/preview/latest"}})
def pvsyst_prepare_design_project(spec: SingleDesignRequest, dry_run: StrictBool = True,
                                  verbose: StrictBool = False,
                                  preview_html_name: StrictStr | None = None,
                                  dxf_output_name: StrictStr | None = None,
                                  sld_output_name: StrictStr | None = None,
                                  apply_cabling_feedback: StrictBool = False,
                                  cabling_options: dict[StrictStr, Any] | None = None) -> dict:
    """Run component lookup, weather preparation, and project configuration (fixed_unshaded_grid,
    ground_sheds, or ground_tracker with optional ground_layout/bifacial/gis_name/auto_dem) without launching an annual simulation.
    Optionally emit a 3D HTML preview (preview_html_name), AutoCAD DXF general arrangement (dxf_output_name),
    vector SLD (sld_output_name .svg/.dxf), and apply 3D cable-routing DC/AC loss feedback (apply_cabling_feedback=true)."""
    fn = resolve_lazy_attr(globals(), "prepare_design_project", "pvsyst_auto.workflows.design")
    spec_dict = spec.model_dump(exclude_none=True)
    ws = cli().workspace
    if preview_html_name is not None:
        from pvsyst_auto.project.paths import safe_filename, workspace_file
        prev_target = workspace_file(ws, "Results", safe_filename(preview_html_name, ".html"), ".html")
        if not dry_run and prev_target.exists():
            raise FileExistsError(f"Preview HTML already exists: {prev_target.name}; choose a new preview_html_name")
    if dxf_output_name is not None or sld_output_name is not None:
        from pvsyst_auto.workflows._cabling_feedback import preflight_design_cad_targets
        preflight_design_cad_targets(workspace=ws, dxf_output_name=dxf_output_name, sld_output_name=sld_output_name, dry_run=dry_run)
    res = fn(cli(), variant_store(), spec=spec_dict, dry_run=dry_run, verbose=verbose)
    if res.get("status") not in ("blocked", "error", "failed"):
        want_bom = bool(
            dxf_output_name or sld_output_name or apply_cabling_feedback
            or (preview_html_name is not None and isinstance(cabling_options, dict) and any(
                cabling_options.get(k) for k in ("mv_collection", "grading_piles", "n_mv_transformers", "mv_transformer_ac_kw")
            ))
        )
        if want_bom:
            from pvsyst_auto.workflows._cabling_feedback import maybe_run_design_cad_and_cabling
            res.update(maybe_run_design_cad_and_cabling(
                cli=cli(), store=variant_store(), spec=spec_dict, result=res,
                dxf_output_name=dxf_output_name, sld_output_name=sld_output_name,
                apply_cabling_feedback=apply_cabling_feedback, cabling_options=cabling_options,
                resimulate=False, dry_run=dry_run,
            ))
        if preview_html_name is not None and not dry_run:
            from pvsyst_auto.workflows.preview_html import maybe_write_design_preview_html
            res.update(maybe_write_design_preview_html(
                preview_html_name=preview_html_name, workspace=ws, spec=spec_dict, prep_result=res, overwrite=False,
            ))
    return res


_ComponentTypeAll = Literal["PAN", "OND", "BTR", "GEN", "REV"]
_ComponentLibrary = Literal["workspace", "builtin"]
_ListComponentLibrary = Literal["workspace", "builtin", "catalog"]


@categorized_tool()
def pvsyst_list_components(component_type: _ComponentTypeAll, library: _ListComponentLibrary = "workspace",
                           query: str = "", offset: StrictInt = 0, limit: StrictInt = 100,
                           min_power_w: StrictNum | None = None,
                           max_power_w: StrictNum | None = None,
                           bifacial: StrictBool | None = None,
                           min_system_voltage_v: StrictNum | None = None,
                           min_mppt: StrictInt | None = None,
                           manufacturer: StrictStr | None = None,
                           catalog_dir: StrictStr | None = None) -> dict:
    """List PAN, OND, BTR, GEN or REV loose files in workspace, DataRO, or the server-approved
    independent component catalog (library='catalog' or catalog_dir set) with electrical filtering."""
    if library == "catalog" or catalog_dir is not None:
        from pvsyst_auto.catalog.mcp_bridge import list_mcp_catalog_components
        return list_mcp_catalog_components(
            components().workspace,
            component_type=component_type,
            query=query,
            offset=offset,
            limit=limit,
            min_power_w=min_power_w,
            max_power_w=max_power_w,
            bifacial=bifacial,
            min_system_voltage_v=min_system_voltage_v,
            min_mppt=min_mppt,
            manufacturer=manufacturer,
            catalog_dir=catalog_dir,
        )
    return components().list(
        component_type, library, query, offset, limit,
        min_power_w=min_power_w, max_power_w=max_power_w,
        bifacial=bifacial, min_system_voltage_v=min_system_voltage_v,
        min_mppt=min_mppt, manufacturer=manufacturer,
    )

@categorized_tool()
def pvsyst_get_component(component_type: _ComponentTypeAll, filename: str,
                         library: _ComponentLibrary = "workspace", offset: StrictInt = 0,
                         limit: StrictInt = 100, include_curve_csv: StrictBool = False) -> dict:
    """Read paged UTF-8 text, editable scalar allowlist, SHA-256, OND/BTR curves,
    commercial fields, and remarks for a PAN, OND, BTR, GEN, or REV component."""
    return component_call("inspect", component_type, filename, library, offset, limit, include_curve_csv)

@categorized_tool()
def pvsyst_validate_component(component_type: _ComponentTypeAll, filename: str,
                              library: _ComponentLibrary = "workspace") -> dict:
    """Validate structure, required fields, and numeric bounds of a PAN, OND, BTR, GEN, or REV file."""
    return component_call("validate", component_type, filename, library)

@categorized_tool()
def pvsyst_create_component(component_type: _ComponentTypeAll, filename: str, content: str) -> dict:
    """Create a new PAN, OND, BTR, GEN, or REV file in the workspace from UTF-8 PVObject_ text."""
    return component_call("create", component_type, filename, content)

@categorized_tool()
def pvsyst_update_component(component_type: _ComponentTypeAll, filename: str,
                           updates: dict[str, str],
                           expected_sha256: str | None = None, dry_run: StrictBool = False,
                           curve_updates: dict[str, list[list[StrictNum]]] | None = None,
                           use_file_curve: StrictBool = False,
                           commercial_updates: dict[str, str] | None = None,
                           remarks: list[str] | None = None,
                           curve_csv: dict[str, str] | None = None,
                           refit_single_diode: StrictBool = False) -> dict:
    """Update allowlisted scalar fields, commercial metadata, remarks (up to 5 lines),
    or Mode 1 OND (single- or 3-voltage ProfilPIOV1..3) / BTR curve tables (4..256 points
    via curve_updates or curve_csv) in a workspace component with SHA-256 optimistic locking
    and automatic backup. Set refit_single_diode=true on PAN STC edits to refit single-diode params."""
    return component_call("update", component_type, filename, updates,
                          expected_sha256, dry_run, curve_updates, use_file_curve,
                          commercial_updates, remarks, curve_csv, refit_single_diode)

@categorized_tool()
def pvsyst_compare_components(component_type: _ComponentTypeAll, first: str, second: str,
                              second_library: _ComponentLibrary = "workspace") -> dict:
    """Compare two same-type components by text diff or binary SHA-256."""
    return component_call("compare", component_type, first, second, second_library)

@categorized_tool()
def pvsyst_project_components(project: str, variant: str) -> dict:
    """List PAN, OND, BTR, and GEN references used by a project variant."""
    return component_call("dependencies", project, variant)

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
        strict_audit: StrictBool = False,
        accepted_assumptions: list[StrictStr] | None = None,
        catalog_dir: StrictStr | None = None,
        catalog_attributes: dict[StrictStr, StrictStr | StrictBool] | None = None,
        cell_technology: Literal["auto", "perc", "topcon", "hjt", "ibc", "cdte"] = "auto",
        iam_preset: Literal["auto", "fresnel_ar", "ashrae_ar", "fresnel_normal", "ashrae_std", "none"] = "auto",
        advanced_physics: dict[str, Any] | None = None,
        datasheet_text: StrictStr | None = None,
        datasheet_name: StrictStr | None = None) -> dict:
    """Build a user-defined PAN, OND, or Li-ion BTR from cited datasheet values or raw datasheet_text / workspace UserData datasheet_name (.pdf/.txt/.md).
    Canonical fields: PAN (PNom, Vmp, Imp, Voc, ISC, MuISC, muVocSpec, muPmpReq), OND (PNomConv, VOutConv, VMppMin, VMPPMax, VAbsMax, VNomEff1..3), BTR (CapNomC10, EnergyKWh, VNom).
    If user inputs are incomplete or defaulted_fields/recommended_web_queries are returned, proactively search the web for the official manufacturer datasheet before finalizing.
    Set strict_audit=true for tiered missing-field gates and accepted_assumptions confirmation.
    Optional advanced_physics (zero-template only) accepts PAN (iam_profile_points,
    low_light_200_rel_eff_pct, calibrate_mu_gamma), OND (thermal_derating), and BTR
    (capa_courant_points, capa_temper_points, nb_cycle_max_points, soc_min/max, temp_min_charge/disch_c,
    peukert_coeff, activ_e_res_int)."""
    from pvsyst_auto.catalog.mcp_bridge import build_mcp_sourced_component
    src_dump = {key: entry.model_dump(exclude_none=True) for key, entry in sources.items()} if sources else {}
    decl_dump = [entry.model_dump(exclude_none=True) for entry in declarations] if declarations else []
    extract_meta: dict[str, Any] | None = None
    if datasheet_text is not None or datasheet_name is not None:
        from pvsyst_auto.catalog.datasheet_extract import extract_datasheet_draft
        from pvsyst_auto.project.paths import safe_filename, workspace_file
        ds_path = None
        if datasheet_name is not None:
            ext = Path(datasheet_name).suffix.lower()
            if ext not in (".pdf", ".txt", ".md"):
                raise ValueError("datasheet_name must end with .pdf, .txt, or .md under workspace UserData")
            ds_path = workspace_file(cli().workspace, "UserData", safe_filename(datasheet_name, ext), ext)
        draft = extract_datasheet_draft(
            component_type=component_type, datasheet_text=datasheet_text, datasheet_path=ds_path,
            manufacturer=manufacturer, model=model,
        )
        extract_meta = {
            "status": draft["status"], "extracted_count": draft.get("extracted_count", 0),
            "missing_required_fields": draft.get("missing_required_fields", []),
            "physics_issues": draft.get("physics_issues", []),
        }
        if draft["status"] == "needs_ocr_or_vision" and not decl_dump:
            return draft
        for sk, sv in (draft.get("sources") or {}).items():
            src_dump.setdefault(sk, sv)
        existing_fields = {d["field"] for d in decl_dump}
        for d in draft.get("declarations") or []:
            if d["field"] not in existing_fields:
                decl_dump.append(d)
        if cell_technology == "auto" and (draft.get("metadata") or {}).get("cell_technology"):
            cell_technology = draft["metadata"]["cell_technology"]
        if chemistry is None and (draft.get("metadata") or {}).get("chemistry") in ("LFP", "NMC"):
            chemistry = draft["metadata"]["chemistry"]
    eff_chemistry = chemistry or "LFP"
    if not src_dump or not decl_dump:
        raise ValueError("Provide sources + declarations, or pass datasheet_text / datasheet_name to extract them")
    res = build_mcp_sourced_component(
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
        strict_audit=strict_audit,
        accepted_assumptions=accepted_assumptions,
        catalog_dir=catalog_dir,
        catalog_attributes=catalog_attributes,
        cell_technology=cell_technology,
        iam_preset=iam_preset,
        advanced_physics=advanced_physics,
    )
    if extract_meta is not None:
        res["datasheet_extraction"] = extract_meta
    return res


@categorized_tool()
def pvsyst_capabilities(command: StrictStr | None = None) -> dict:
    """List commands and option names actually available in the installed CLI (or one named command)."""
    cmd: str | None = None
    if command is not None:
        cmd = command.strip()
        if not cmd or not re.fullmatch(r"[a-z][a-z-]+", cmd):
            raise ValueError("command must be a valid PVsystCLI subcommand name (e.g. 'run-simulation')")
    current = cli()
    commands = current.capabilities() if cmd is None else current.capabilities(cmd)
    return {
        "version": current.version(),
        "commands": commands,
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


_TOOLS_READY = True
_maybe_autoload_active_tools()
