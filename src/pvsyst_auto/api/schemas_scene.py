"""Strict wire request models for 3D scenes, native loads, and grid storage."""
from __future__ import annotations

from typing import Annotated, Any, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from pvsyst_auto.api._schema_base import StrictNum, _StrictModel, _STRICT_CONFIG as _STRICT_CONFIG
from pvsyst_auto.api.schemas_facts import DesignSources
from pvsyst_auto.api.schemas_limits import InverterLimit, OwnerSettlement, RoofSection
from pvsyst_auto.contracts.layout import PhysicalLayout


class BifacialUpdates(_StrictModel):
    """Mount, update, or remove PVObject_Bifacial=pvBiFacial on an orientation."""
    enabled: StrictBool = True
    model: Literal["Sheds2D", "Trackers2D"] | None = None
    param_origin: Literal["UnlimSheds", "RegularSheds"] | None = None
    ground_albedo: StrictNum | None = None
    bifaciality_factor: StrictNum | None = None
    rear_shading_factor: StrictNum | None = None
    mismatch_loss_factor: StrictNum | None = None
    height_above_ground_m: StrictNum | None = None
    pitch_user_m: StrictNum | None = None
    n_sheds_user: StrictInt | None = None
    shed_pitch_from_user: StrictBool | None = None
class TrackingControls(_StrictModel):
    """Explicit controls of the source native tracking type; absent fields remain inherited."""
    axis_azimuth_deg: StrictNum | None = None
    min_rotation_deg: StrictNum | None = None
    max_rotation_deg: StrictNum | None = None
    backtracking: StrictBool | None = None
    irradiance_optimization: StrictBool | None = None
    axis_tilt_deg: StrictNum | None = None
    field_tilt_deg: StrictNum | None = None
    min_azimuth_deg: StrictNum | None = None
    max_azimuth_deg: StrictNum | None = None
    min_tilt_deg: StrictNum | None = None
    max_tilt_deg: StrictNum | None = None
    frame_min_rotation_deg: StrictNum | None = None
    frame_max_rotation_deg: StrictNum | None = None
    frame_min_tilt_deg: StrictNum | None = None
    frame_max_tilt_deg: StrictNum | None = None
    central_gap_m: StrictNum | None = None
    pitch_slope_deg: StrictNum | None = None
    wind_stow_position_deg: StrictNum | None = None
    wind_stow_speed_mps: StrictNum | None = None
    wind_stow: StrictBool | None = None
    electrical_effect: StrictBool | None = None
class FlatRoof(_StrictModel):
    """Flat roof: the plate sits at the eave height."""
    kind: Literal["flat"]
class GableRoof(_StrictModel):
    """Symmetric gable roof with the ridge parallel to the house local X axis."""
    kind: Literal["gable"]
    pitch_deg: StrictNum
RoofSpec = Annotated[FlatRoof | GableRoof, Field(discriminator="kind")]
class HouseMesh(_StrictModel):
    """AI-authored named architectural geometry; indices are explicit, zero-based triangles."""
    name: StrictStr
    vertices: list[Annotated[list[StrictNum], Field(min_length=3, max_length=3)]]
    triangles: list[Annotated[list[StrictInt], Field(min_length=3, max_length=3)]]
class MeshHouseSpec(_StrictModel):
    """One house composed by the caller, not selected from a roof-template catalogue."""
    kind: Literal["mesh"]
    meshes: list[HouseMesh]
class BuildingObstacle(_StrictModel):
    """Surrounding flat- or gable-roofed building obstacle in the house local frame."""
    kind: Literal["building"]
    name: StrictStr
    origin_m: Annotated[list[StrictNum], Field(min_length=3, max_length=3)]
    length_m: StrictNum
    width_m: StrictNum
    height_m: StrictNum
    rotation_deg: StrictNum = 0.0
    roof: FlatRoof | GableRoof | None = None
class WallObstacle(_StrictModel):
    """Vertical barrier/parapet wall extruded along an XY line segment."""
    kind: Literal["wall"]
    name: StrictStr
    start_m: Annotated[list[StrictNum], Field(min_length=3, max_length=3)]
    end_m: Annotated[list[StrictNum], Field(min_length=3, max_length=3)]
    height_m: StrictNum
    thickness_m: StrictNum = 0.2
class MeshObstacle(_StrictModel):
    """Arbitrary custom 3D obstacle mesh (vertices + triangles) in the house local frame."""
    kind: Literal["mesh"]
    name: StrictStr
    vertices: list[Annotated[list[StrictNum], Field(min_length=3, max_length=3)]]
    triangles: list[Annotated[list[StrictInt], Field(min_length=3, max_length=3)]]
class TreeObstacle(_StrictModel):
    """Native PVsyst parametric tree obstacle (ObjetElemType=oeTree)."""
    kind: Literal["tree"]
    name: StrictStr
    origin_m: Annotated[list[StrictNum], Field(min_length=3, max_length=3)]
    top_height_m: StrictNum
    middle_height_m: StrictNum
    bottom_height_m: StrictNum
    trunk_height_m: StrictNum
    crown_diameter_m: StrictNum
    trunk_diameter_m: StrictNum
    rotation_deg: StrictNum = 0.0
ObstacleSpec = Annotated[BuildingObstacle | WallObstacle | MeshObstacle | TreeObstacle, Field(discriminator="kind")]
class ModuleGeometry(_StrictModel):
    """Explicit geometric metadata, checked against a readable loose PAN when present."""
    model_name: StrictStr
    nom_power_wp: StrictNum
    width_m: StrictNum
    length_m: StrictNum
    geometry_depth_m: StrictNum
class PlacedPVTableLayout(_StrictModel):
    """Explicit local placement over one named, planar, upward-facing roof surface mesh."""
    module_rows: StrictInt
    module_columns: StrictInt
    orientation: Literal["portrait", "landscape"]
    row_spacing_m: StrictNum
    column_spacing_m: StrictNum
    origin_m: Annotated[list[StrictNum], Field(min_length=3, max_length=3)]
    roof_mesh: StrictStr
class NamedPVTableLayout(PlacedPVTableLayout):
    """Named PV region; grouped authoring selects orientation_id, optional source_subarray_id, and optional module_geometry."""
    name: StrictStr
    orientation_id: StrictInt | None = None
    source_subarray_id: StrictInt | None = None  # explicit source SubArray owner when several share one NoOrientation
    module_geometry: ModuleGeometry | None = None
class NamedPVTablesLayout(_StrictModel):
    """List of 1..64 named PV table regions."""
    tables: Annotated[list[NamedPVTableLayout], Field(min_length=1, max_length=64)]
class ModuleCellBinding(_StrictModel):
    """One module cell (1-based row/col and global_string; 0 marks an unassigned draft cell)."""
    row: Annotated[StrictInt, Field(ge=1)]
    col: Annotated[StrictInt, Field(ge=1)]
    global_string: Annotated[StrictInt, Field(ge=0)]
class TableStringBinding(_StrictModel):
    """Per-table cell wiring keyed by table name and source subarray_id."""
    name: StrictStr
    subarray_id: Annotated[StrictInt, Field(ge=1)]
    cells: list[ModuleCellBinding]
class StringLayoutBinding(_StrictModel):
    """Explicit per-module string wiring across named PV tables."""
    tables: Annotated[list[TableStringBinding], Field(min_length=1, max_length=64)]
class SynthesisOrientationSpec(_StrictModel):
    """Optional fixed-plane orientation for zero-template house synthesis."""
    id: Annotated[StrictInt, Field(ge=1)]
    tilt_deg: StrictNum
    azimuth_deg: StrictNum
    base_slope_deg: StrictNum = 0.0
    comment: StrictStr | None = None
class SynthesisSubArraySpec(_StrictModel):
    """Optional subarray electrical declaration for zero-template house synthesis."""
    subarray_id: Annotated[StrictInt, Field(ge=1)]
    orientation_id: Annotated[StrictInt, Field(ge=1)]
    comment: StrictStr | None = None
    pan_name: StrictStr | None = None
    ond_name: StrictStr | None = None
    n_mod_serie: Annotated[StrictInt, Field(ge=1)]
    n_string_ch: Annotated[StrictInt, Field(ge=1)]
    n_inverter: Annotated[StrictInt, Field(ge=1)] = 1
    n_inv_mppt: Annotated[StrictInt, Field(ge=1)] | None = None
    independent_mppt: StrictBool | None = None
    power_sharing_inverter_id: StrictInt = -1
    pnom_ac_in_mppt: StrictNum | None = Field(default=None, description="AC kW/MPPT; omit to derive from OND.")
    lid_loss: StrictNum = 0.0
    pmism_mpp: StrictNum | None = None
    module_quality_loss: StrictNum | None = None
    dc_wiring_loss_pct: StrictNum = 1.5
    dc_wiring_resistance_mohm: StrictNum = 0.0
class RoofParametricSpec(_StrictModel):
    """Rooftop boundary geometry: rectangle, polygon, DXF plan, or existing roof_mesh name."""
    length_m: Annotated[StrictNum, Field(gt=0.5, le=2000.0)] | None = None
    width_m: Annotated[StrictNum, Field(gt=0.5, le=2000.0)] | None = None
    roof_polygon: Annotated[list[list[StrictNum]], Field(min_length=3, max_length=64)] | None = None
    dxf_name: StrictStr | None = None
    dxf_layers: dict[StrictStr, StrictStr | list[StrictStr]] | None = None
    dxf_unit_scale: Annotated[StrictNum, Field(gt=0.0, le=10000.0)] | None = None
    roof_mesh: StrictStr | None = None
    eave_height_m: Annotated[StrictNum, Field(gt=0.1, le=500.0)] = 4.0
    parapet_height_m: Annotated[StrictNum, Field(ge=0.0, le=20.0)] | None = None
    parapet_thickness_m: Annotated[StrictNum, Field(gt=0.01, le=5.0)] = 0.25
    roof_tilt_deg: Annotated[StrictNum, Field(ge=0.0, le=60.0)] = 0.0
    roof_azimuth_deg: Annotated[StrictNum, Field(ge=-180.0, le=180.0)] = 0.0
    setback_m: Annotated[StrictNum, Field(ge=0.0, le=50.0)] | None = None
    exclusion_zones: Annotated[list[Annotated[list[list[StrictNum]], Field(min_length=3, max_length=64)]], Field(max_length=128)] | None = None
class RoofPlaneSpec(_StrictModel):
    """One named elevation plane in a bounded multi-plane rooftop auto-layout."""
    name: Annotated[StrictStr, Field(min_length=1, max_length=64)]
    length_m: Annotated[StrictNum, Field(gt=0.5, le=2000.0)] | None = None
    width_m: Annotated[StrictNum, Field(gt=0.5, le=2000.0)] | None = None
    origin_xy_m: Annotated[list[StrictNum], Field(min_length=2, max_length=2)] | None = None
    roof_polygon: Annotated[list[list[StrictNum]], Field(min_length=3, max_length=64)] | None = None
    roof_mesh: StrictStr | None = None
    dxf_layer: StrictStr | None = None
    eave_height_m: Annotated[StrictNum, Field(gt=0.1, le=500.0)] = 4.0
    parapet_height_m: Annotated[StrictNum, Field(ge=0.0, le=20.0)] = 0.0
    parapet_thickness_m: Annotated[StrictNum, Field(gt=0.01, le=5.0)] = 0.25
    roof_tilt_deg: Annotated[StrictNum, Field(ge=0.0, le=60.0)] = 0.0
    roof_azimuth_deg: Annotated[StrictNum, Field(ge=-180.0, le=180.0)] = 0.0
    setback_m: Annotated[StrictNum, Field(ge=0.0, le=50.0)] | None = None
    exclusion_zones: Annotated[list[Annotated[list[list[StrictNum]], Field(min_length=3, max_length=64)]], Field(max_length=128)] | None = None
    max_tables: Annotated[StrictInt, Field(ge=1, le=64)] | None = None


class RoofAutoLayoutSpec(_StrictModel):
    """Automatic rooftop obstacle-aware PV layout, string trimming, and string_layout wiring."""
    mode: Literal["roof_flush", "roof_flat_tilted", "roof_flat_dome"] = "roof_flat_tilted"
    roof: RoofParametricSpec | None = None
    planes: Annotated[list[RoofPlaneSpec], Field(min_length=2, max_length=8)] | None = None
    orientation: Literal["portrait", "landscape"] = "portrait"
    tilt_deg: Annotated[StrictNum, Field(gt=0.0, le=60.0)] | None = None
    azimuth_deg: Annotated[StrictNum, Field(ge=-180.0, le=180.0)] | None = None
    pitch_m: Annotated[StrictNum, Field(gt=0.3, le=50.0)] | None = None
    gcr: Annotated[StrictNum, Field(gt=0.1, le=0.95)] | None = None
    top_spacing_m: Annotated[StrictNum, Field(gt=0.01, le=2.0)] = 0.20
    row_spacing_m: Annotated[StrictNum, Field(ge=0.0, le=5.0)] = 0.02
    column_spacing_m: Annotated[StrictNum, Field(ge=0.0, le=5.0)] = 0.02
    clearance_m: Annotated[StrictNum, Field(ge=0.0, le=5.0)] = 0.15
    modules_per_string: Annotated[StrictInt, Field(ge=1, le=100)] | None = None
    max_tables: Annotated[StrictInt, Field(ge=1, le=64)] = 64
    max_table_columns: Annotated[StrictInt, Field(ge=1, le=200)] | None = None
    string_aligned_tables: StrictBool = False
    target_dc_kw: Annotated[StrictNum, Field(gt=0.0)] | None = None
    latitude_deg: Annotated[StrictNum, Field(ge=-85.0, le=85.0)] | None = None
    auto_optimize_azimuth: StrictBool = False
    offset_search_steps: Annotated[StrictInt, Field(ge=1, le=6)] = 3
    gable_ridge_axis: Literal["x", "y"] | None = None
    dxf_name: StrictStr | None = None
    dxf_layers: dict[StrictStr, StrictStr | list[StrictStr]] | None = None
    dxf_unit_scale: Annotated[StrictNum, Field(gt=0.0, le=10000.0)] | None = None

    @model_validator(mode="after")
    def _validate_single_or_multi_plane(self):
        if self.roof is not None and self.planes is not None:
            raise ValueError("Provide either auto_layout.roof or auto_layout.planes, not both")
        if self.gable_ridge_axis is not None:
            if self.planes is None or len(self.planes) != 2 or self.mode != "roof_flush":
                raise ValueError("gable_ridge_axis requires mode='roof_flush' with exactly 2 planes")
        if (self.dxf_unit_scale is not None or self.dxf_layers is not None) and self.dxf_name is None:
            raise ValueError("auto_layout.dxf_unit_scale and dxf_layers require auto_layout.dxf_name")
        if self.dxf_name is not None and self.planes is None:
            raise ValueError("auto_layout.dxf_name requires auto_layout.planes (for single roof use roof.dxf_name)")
        if self.planes is not None and any(p.dxf_layer is not None for p in self.planes) and self.dxf_name is None:
            raise ValueError("planes[].dxf_layer requires auto_layout.dxf_name")
        return self
class RoofEvidenceSource(_StrictModel):
    """Caller-supplied provenance. Reference is a citation label, never an input path to open."""
    subject: Literal["roof_geometry", "layout", "electrical", "obstacles", "equipment", "weather", "losses"]
    basis: Literal["surveyed", "design", "equivalent", "synthetic", "unknown"]
    reference: Annotated[StrictStr, Field(min_length=1, max_length=500)]
    feature: Annotated[StrictStr, Field(min_length=1, max_length=100)] | None = None

class RoofUnusedPositions(_StrictModel):
    positions: Annotated[StrictInt, Field(ge=1)]
    reason: Annotated[StrictStr, Field(min_length=1, max_length=250)]

class RoofZoneEvidence(_StrictModel):
    roof_mesh: Annotated[StrictStr, Field(min_length=1, max_length=100)]
    available_positions: Annotated[StrictInt, Field(ge=0)]
    coverage: Literal["modeled_layout", "design_envelope", "surveyed_roof"] = "modeled_layout"
    unused_positions: Annotated[list[RoofUnusedPositions], Field(max_length=32)] = Field(default_factory=list)

class RoofCombinerBoundary(_StrictModel):
    reported_count: Annotated[StrictInt, Field(ge=1)]
    common_dc_bus: StrictBool | None = None
    reference: Annotated[StrictStr, Field(min_length=1, max_length=500)]

RoofPointENU = Annotated[list[StrictNum], Field(min_length=3, max_length=3)]


class RoofRouteModule(_StrictModel):
    table: Annotated[StrictStr, Field(min_length=1, max_length=100)]
    row: Annotated[StrictInt, Field(ge=1)]
    col: Annotated[StrictInt, Field(ge=1)]


class RoofSeriesLink(_StrictModel):
    """Waypoints between the given 1-based series-order position and the next module."""
    after_module: Annotated[StrictInt, Field(ge=1)]
    via_enu_m: Annotated[list[RoofPointENU], Field(max_length=64)]


class RoofTerminalRun(_StrictModel):
    terminal: Annotated[StrictStr, Field(min_length=1, max_length=100)] | None = None
    terminal_enu_m: RoofPointENU | None = None
    via_enu_m: Annotated[list[RoofPointENU], Field(max_length=64)] | None = None


class RoofStringRoute(_StrictModel):
    """Declared wiring between module centres and terminals in the authored local ENU datum."""
    global_string: Annotated[StrictInt, Field(ge=1)]
    reference: Annotated[StrictStr, Field(min_length=1, max_length=500)]
    series_order: Annotated[list[RoofRouteModule], Field(min_length=1, max_length=100)] | None = Field(
        default=None, description="Module sequence from negative to positive. Must cover exactly this string's cells.")
    series_links: Annotated[list[RoofSeriesLink], Field(max_length=99)] | None = None
    negative: RoofTerminalRun | None = None
    positive: RoofTerminalRun | None = None


class RoofConductor(_StrictModel):
    """Apply series links and both terminal runs once, at a single temperature."""
    reference: Annotated[StrictStr, Field(min_length=1, max_length=300)]
    metal: Literal['Copper','Aluminium']
    section_mm2: Annotated[StrictNum, Field(gt=0, le=1000)]
    conductor_c: Annotated[StrictNum, Field(ge=-60, le=150)]
    include_series_links: StrictBool


class RoofEvidence(_StrictModel):
    """Source-backed roof geometry/obstacle survey basis; native run alone is not survey proof."""
    geometry_basis: Literal["unspecified", "equivalent", "design", "surveyed", "synthetic"] = "unspecified"
    geometry_level: Literal["unknown", "plane_only", "equivalent_rows", "finite_3d", "module_coordinates_and_strings"] = Field(
        default="unknown", description="equivalent: unknown, plane_only or equivalent_rows. Surveyed finite_3d or module_coordinates_and_strings requires source evidence.")
    sources: Annotated[list[RoofEvidenceSource], Field(max_length=128)] = Field(default_factory=list)
    local_elevation_datum: Annotated[StrictStr, Field(min_length=1, max_length=250)] | None = None
    obstacle_inventory: Literal["unknown", "partial", "complete"] = "unknown"
    missing_geometry: Annotated[list[Annotated[StrictStr, Field(min_length=1, max_length=250)]], Field(max_length=64)] = Field(default_factory=list)
    approximations: Annotated[list[Annotated[StrictStr, Field(min_length=1, max_length=250)]], Field(max_length=64)] = Field(default_factory=list)
    zones: Annotated[list[RoofZoneEvidence], Field(max_length=64)] = Field(default_factory=list)
    dc_combiners: RoofCombinerBoundary | None = None
    conductor: RoofConductor | None = None
    string_routes: Annotated[list[RoofStringRoute], Field(min_length=1, max_length=1024)] | None = None

class HouseElectricalBasis(_StrictModel):
    """Checked electrical basis (voltage standard and whole-degree design temperatures) for house synthesis."""
    voltage_standard: Literal["IEC", "UL"] = "IEC"
    min_ambient_temp_c: Annotated[StrictNum, Field(ge=-60.0, le=50.0)] = -10.0
    winter_oper_temp_c: Annotated[StrictNum, Field(ge=-50.0, le=60.0)] = 0.0
    summer_oper_temp_c: Annotated[StrictNum, Field(ge=0.0, le=100.0)] = 65.0
    max_dc_ac_ratio: Annotated[StrictNum, Field(gt=0.5, le=2.5)] | None = None


class RoofDeclarations(_StrictModel):
    """Caller-provided equipment and weather sources and site design conditions."""
    equipment: StrictStr | None = None
    weather: StrictStr | None = None
    site: StrictStr | None = None


class HouseTaskRequest(_StrictModel):
    """3D roof layout and simulation inputs."""
    purpose: Literal["new_design", "as_built"] = "new_design"
    declarations: RoofDeclarations | None = None
    weather_manifest_name: StrictStr | None = Field(default=None, description="Prepared *_weather.json.")
    source_project: StrictStr | None = None
    source_variant: StrictStr | None = None
    site_name: StrictStr | None = None
    met_name: StrictStr | None = None
    pan_name: StrictStr | None = None
    ond_name: StrictStr | None = None
    anchor_azimuth_deg: StrictNum | None = None
    orientations: Annotated[list[SynthesisOrientationSpec], Field(min_length=1, max_length=64)] | None = None
    subarrays: Annotated[list[SynthesisSubArraySpec], Field(min_length=1, max_length=64)] | None = None
    new_project: StrictStr = ""
    variant_name: StrictStr = "VC0"
    year: StrictInt | None = None
    design_sources: DesignSources | None = None
    inverter_limit: InverterLimit | None = None
    owner_settlement: OwnerSettlement | None = None
    roof_section: RoofSection | None = None
    house: MeshHouseSpec | None = None
    layout: NamedPVTablesLayout | PlacedPVTableLayout | None = None
    auto_layout: RoofAutoLayoutSpec | None = None
    physical_layout: PhysicalLayout | None = None
    delivery_zip: StrictStr | None = Field(
        default=None, description="Fresh bare .zip for inline greenfield handover; check delivery.package_complete.")
    obstacles: Annotated[list[ObstacleSpec], Field(min_length=1, max_length=64)] | None = None
    string_layout: StringLayoutBinding | None = None
    module_geometry: ModuleGeometry | None = None
    report_pages: list[StrictStr] | None = None
    report_pdf: StrictBool | None = None
    shading_mode: Literal["linear", "module_layout"] | None = None
    roof_evidence: RoofEvidence | None = Field(
        default=None, description="Source-backed obstacle survey; native run is not survey proof.")
    soiling: StrictNum | Annotated[list[StrictNum], Field(min_length=12, max_length=12)] | None = Field(
        default=None, description="Soiling loss (%), scalar or 12 monthly.")
    electrical_basis: HouseElectricalBasis | None = None
    wiring_mode: Literal["existing", "shade_aware_native"] | None = Field(
        default=None, description="shade_aware_native: NModSerie whole-string; existing: cross-table.")
    edit: dict[str, Any] | None = None
    scene_import_method: Literal["native"] | None = None
    allow_window_creation: StrictBool | None = None

    @model_validator(mode="after")
    def _validate_source_or_zero_template(self):
        if self.design_sources is not None and self.design_sources.inspect_only:
            return self
        defer_to_sources = self.design_sources is not None
        if not defer_to_sources:
            if not self.new_project.strip():
                raise ValueError("new_project is required")
            if self.year is None:
                raise ValueError("year is required")
        has_proj, has_var = self.source_project is not None, self.source_variant is not None
        synth_fields = [name for name in ("site_name", "met_name", "pan_name", "ond_name", "anchor_azimuth_deg", "orientations", "subarrays", "electrical_basis") if getattr(self, name) is not None]
        if has_proj != has_var:
            raise ValueError("Provide both source_project and source_variant, or omit both for zero-template synthesis")
        if has_proj and synth_fields:
            raise ValueError("Zero-template synthesis fields cannot be combined with source_project/source_variant: " + ", ".join(synth_fields))
        has_weather_manifest = bool((self.weather_manifest_name or "").strip())
        if not defer_to_sources and not has_proj and not has_weather_manifest and (not (self.site_name or "").strip() or not (self.met_name or "").strip()):
            raise ValueError("Zero-template house task requires non-empty site_name (.SIT) and met_name (.MET) or weather_manifest_name when source_project/source_variant are omitted")
        if self.physical_layout is not None:
            if has_proj or self.house is None or any(x is not None for x in (self.layout, self.string_layout, self.auto_layout,
                    self.subarrays, self.orientations, self.anchor_azimuth_deg, self.edit)):
                raise ValueError('physical_layout requires one authored mesh and exclusive control over tables and strings')
        elif self.auto_layout is not None:
            if self.layout is not None or self.string_layout is not None:
                raise ValueError("auto_layout cannot be combined with explicit layout or string_layout")
        elif not defer_to_sources and (self.house is None or self.layout is None):
            raise ValueError("Provide either auto_layout or both house and layout")
        return self
class ConstantNativeLoad(_StrictModel):
    """Native fixed constant consumption in kW; unknown fields stop at the boundary."""
    mode: Literal["constant"]
    constant_kw: StrictNum
class MonthlyNativeLoad(_StrictModel):
    """Native monthly loads as twelve declared kWh values; never derived from monthly power."""
    mode: Literal["monthly"]
    monthly_energy_kwh: list[StrictNum] = Field(min_length=12, max_length=12)
class DailyNativeLoad(_StrictModel):
    """Native daily profile as 24 hourly powers; the trailing slot is native format only."""
    mode: Literal["daily"]
    daily_power_kw: list[StrictNum] = Field(min_length=24, max_length=24)
class HourlyNativeLoad(_StrictModel):
    """Prepared 8760/8784 hourly load manifest bound as an embedded MJ base62 snapshot."""
    mode: Literal["hourly"]
    load_manifest_name: StrictStr
class HouseholdApplianceSpec(_StrictModel):
    """One household appliance entry for LoadType=HouseHold."""
    name: StrictStr
    count: Annotated[StrictInt, Field(ge=1, le=10000)] = 1
    power_w: StrictNum
    hours: list[StrictInt] | None = None
    half_hours: list[StrictInt] | None = None
    slot_index: Annotated[StrictInt, Field(ge=1, le=10)] | None = None
class HouseholdNativeLoad(_StrictModel):
    """Native household appliance schedule (LoadType=HouseHold, yearly or seasonal)."""
    mode: Literal["household"]
    modulation: Literal["yearly", "seasonal"] = "yearly"
    appliances: Annotated[list[HouseholdApplianceSpec], Field(min_length=1, max_length=10)] | None = None
    seasons: dict[Literal["Summer", "Autumn", "Winter", "Spring"], Annotated[list[HouseholdApplianceSpec], Field(min_length=1, max_length=10)]] | None = None
class ProbabilityNativeLoad(_StrictModel):
    """Hourly probability distribution load (deterministically sampled into native embedded hourly snapshot)."""
    mode: Literal["probability"]
    power_step_kw: StrictNum
    probabilities_pct: Annotated[list[StrictNum], Field(min_length=2, max_length=24)]
    seed: Annotated[StrictInt, Field(ge=0)] = 42
    year: Annotated[StrictInt, Field(ge=1969, le=2068)] = 1990
NativeLoadRequest = Annotated[ConstantNativeLoad | MonthlyNativeLoad | DailyNativeLoad | HourlyNativeLoad | HouseholdNativeLoad | ProbabilityNativeLoad, Field(discriminator="mode")]
class _GridStorageScheduleBase(_StrictModel):
    coupling: Literal["ac_coupled"] = "ac_coupled"
    charging_strategy: Literal["pv_available", "pv_above_thresh", "pv_to_grid_min", "pv_prod_fraction", "spec_charg_power"] | None = None
    discharging_strategy: Literal["immediate", "after_sunset", "night", "hour_window", "specified_hours"] | None = None
    grid_limit_kw: StrictNum | None = None
    charging_pv_fraction: StrictNum | None = None
    charging_power_kw: StrictNum | None = None
    charging_schedule_48: Annotated[list[StrictNum], Field(min_length=48, max_length=48)] | None = None
    discharging_power_kw: StrictNum | None = None
    discharging_schedule_48: Annotated[list[StrictNum], Field(min_length=48, max_length=48)] | None = None
    discharge_start_hour: StrictInt | None = None
    discharge_end_hour: StrictInt | None = None
class GridStorageUpdates(_GridStorageScheduleBase):
    """Native existing AC-coupled storage controls and schedules; unknown fields stop at the boundary."""
    strategy: Literal["self_consumption", "weak_grid", "peak_shaving", "power_shift"] | None = None
    soc_min: StrictNum | None = None
    soc_max: StrictNum | None = None
    initial_soc: StrictNum | None = None
    reserve_soc: StrictNum | None = None
    max_charge_ac_kw: StrictNum | None = None
    max_discharge_ac_kw: StrictNum | None = None
    charger_max_efficiency_pct: StrictNum | None = None
    charger_euro_efficiency_pct: StrictNum | None = None
    battery_inverter_max_efficiency_pct: StrictNum | None = None
    battery_inverter_euro_efficiency_pct: StrictNum | None = None
class GridAvailabilityProfile(_StrictModel):
    """Explicit 8760/8784-hour CSV or deterministically generated WeakGrid outage schedule."""
    mode: Literal["csv", "generated"] | None = None
    csv_name: StrictStr | None = None
    year: StrictInt
    utc_offset_hours: Annotated[StrictInt, Field(ge=-12, le=14)] | None = None
    time_basis: Literal["local_standard_interval_start"] | None = None
    outage_count: Annotated[StrictInt, Field(ge=1, le=365)] | None = None
    min_duration_hours: Annotated[StrictInt, Field(ge=1, le=168)] | None = None
    max_duration_hours: Annotated[StrictInt, Field(ge=1, le=168)] | None = None
    peak_hours: list[StrictInt] | None = None
    seed: Annotated[StrictInt, Field(ge=0)] | None = None
class BatteryPackDesign(_StrictModel):
    file_name: StrictStr
    library: Literal["workspace", "builtin"] = "workspace"
    series_count: StrictInt | None = None
    parallel_count: StrictInt | None = None
    target_usable_kwh: StrictNum | None = None
    target_nominal_kwh: StrictNum | None = None
    target_pack_voltage_v: StrictNum | None = None
    monthly_temperature_c: list[StrictNum]
    cycle_sow: StrictNum
    static_sow: StrictNum

    @model_validator(mode="after")
    def _validate_counts_or_target(self):
        has_counts = self.series_count is not None or self.parallel_count is not None
        has_target = self.target_usable_kwh is not None or self.target_nominal_kwh is not None
        if has_counts and has_target:
            raise ValueError("Provide either explicit series_count/parallel_count or target_usable_kwh/target_nominal_kwh, not both")
        if has_counts:
            if self.series_count is None or self.parallel_count is None:
                raise ValueError("Provide both series_count and parallel_count when sizing explicitly")
            if self.target_pack_voltage_v is not None:
                raise ValueError("target_pack_voltage_v can only be used with target_usable_kwh or target_nominal_kwh")
        elif not has_target:
            raise ValueError("Provide either series_count+parallel_count or target_usable_kwh/target_nominal_kwh")
        elif self.target_usable_kwh is not None and self.target_nominal_kwh is not None:
            raise ValueError("Provide only one of target_usable_kwh or target_nominal_kwh")
        return self
class GridStorageDesign(_GridStorageScheduleBase):
    strategy: Literal["self_consumption", "weak_grid", "peak_shaving", "power_shift"]
    soc_min: StrictNum
    soc_max: StrictNum
    initial_soc: StrictNum
    reserve_soc: StrictNum
    max_charge_ac_kw: StrictNum
    max_discharge_ac_kw: StrictNum
    charger_max_efficiency_pct: StrictNum
    charger_euro_efficiency_pct: StrictNum
    battery_inverter_max_efficiency_pct: StrictNum
    battery_inverter_euro_efficiency_pct: StrictNum
class ElectricalShadingSpec(_StrictModel):
    """3D ground partition-based electrical shading options (PVsyst 8.1 pvShading Flags=$000A0300)."""
    mode: Literal["linear", "partition"] = "partition"
    partitions_x: Annotated[StrictInt, Field(ge=1, le=1000)] | None = None
    partitions_y: Annotated[StrictInt, Field(ge=1, le=1000)] | None = None
    electrical_effect_fraction: Annotated[StrictNum, Field(ge=0.0, le=1.0)] | None = None
    auto_half_cut: StrictBool | None = None

    @model_validator(mode="after")
    def _validate_linear_rejects_partition_opts(self):
        if self.mode == "linear":
            disallowed = [
                k for k in ("partitions_x", "partitions_y", "electrical_effect_fraction", "auto_half_cut")
                if getattr(self, k) is not None
            ]
            if disallowed:
                raise ValueError(
                    "electrical_shading mode='linear' cannot set partition-only option(s): " + ", ".join(disallowed)
                )
        return self
