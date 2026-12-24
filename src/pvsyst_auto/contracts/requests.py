"""Typed inputs shared by workflow adapters and project compilers."""
from __future__ import annotations
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any
from pvsyst_auto.validation import SYNTH_VERSION


@dataclass(frozen=True, kw_only=True)
class PlantFiles:
    project_comment: str = 'Utility PV Project'
    variant_comment: str = 'Utility Variant'
    limits: dict | None = None
    site_name: str
    met_name: str
    allow_missing_met: bool = False
    allow_missing_site: bool = False
    version: str = SYNTH_VERSION
    with_bom: bool = True


@dataclass(frozen=True, kw_only=True)
class PlantElectrical:
    pan_name: str = 'Generic_Mono_440W_Half_Bifacial.PAN'
    ond_name: str = 'Generic_50kW.OND'
    n_mod_serie: int = 20
    n_string_ch: int = 6
    n_inverter: int = 1
    n_inv_mppt: int = 1
    independent_mppt: bool = False
    pnom_ac_in_mppt: float = 50.0
    u_factor: float = 29.0
    lid_loss: float = 0.0
    pmism_mpp: float | None = None
    module_quality_loss: float | None = None
    ageing: dict | None = None
    dc_wiring_loss_pct: float = 1.5
    dc_wiring_resistance_mohm: float = 0.0
    sub_orientations: list[dict] | None = None
    subarray_allocations: list[dict] | None = None
    dome_wiring: str = 'auto'
    electrical_shading: str | dict | None = None


@dataclass(frozen=True, kw_only=True)
class PlantGeometry:
    field_type: str = 'Sheds'
    tilt_deg: float = 20.0
    azimuth_deg: float = 0.0
    axis_azimuth_deg: float = 0.0
    min_phi_deg: float = -60.0
    max_phi_deg: float = 60.0
    backtracking: bool = True
    irrad_optimiz: bool = False
    central_gap_m: float = 0.0
    pitch_slope_deg: float = 0.0
    wind_stow: bool = False
    wind_stow_speed_ms: float = 12.0
    wind_stow_position_deg: float = 0.0
    pitch_m: float = 10.0
    collector_width_m: float | None = None
    shed_count: int = 4
    inactive_band_width_1_m: float | None = None
    inactive_band_width_2_m: float | None = None
    electrical_effect: bool | None = None
    shading_factor: float | None = None
    top_spacing_m: float = 0.2
    tilt_explicit: bool = True
    azimuth_explicit: bool = True


@dataclass(frozen=True, kw_only=True)
class PlantModules:
    cell_width_m: float | None = None
    module_rows: int = 2
    module_columns: int = 15
    module_orient: str = 'moPortrait'
    spacing_x_m: float = 0.02
    spacing_y_m: float = 0.02
    module_width_m: float | None = None
    module_length_m: float | None = None
    module_name: str | None = None
    bifacial: dict | None = None


@dataclass(frozen=True, kw_only=True)
class PlantSite:
    include_3d_scene: bool | None = None
    site_polygon: list[list[float]] | None = None
    exclusion_zones: list[list[list[float]]] | None = None
    setback_m: float = 0.0
    ground_clearance_m: float = 0.5
    max_table_columns: int | None = None
    obstacles: list[dict] | None = None
    base_slope_deg: float = 0.0
    terrain: dict | None = None
    pvc_name: str | None = None
    pvc_subset: str | None = None
    pvc_orientation_tolerance_deg: float | None = None
    pvc_coordinate_system: str | None = None
    site_latitude: float | None = None
    dxf_name: str | None = None
    dxf_layers: dict | None = None
    dxf_unit_scale: float | None = None
    p50_p90: dict | None = None
    horizon: dict | None = None


@dataclass(frozen=True)
class UtilityProject:
    files: PlantFiles
    electrical: PlantElectrical
    geometry: PlantGeometry
    modules: PlantModules
    site: PlantSite

    @classmethod
    def from_options(cls, **options) -> UtilityProject:
        def group(model):
            return model(**{f.name: options.pop(f.name) for f in fields(model) if f.name in options})

        result = cls(group(PlantFiles), group(PlantElectrical), group(PlantGeometry),
                     group(PlantModules), group(PlantSite))
        if options:
            raise TypeError(f"Unknown utility project fields: {sorted(options)}")
        return result


@dataclass(frozen=True, kw_only=True)
class StandaloneProject:
    project_comment: str = 'Stand-Alone Off-Grid PV System'
    variant_comment: str = 'Stand-Alone PV+BESS'
    site_name: str
    met_name: str
    pan_name: str
    battery_file: str
    n_mod_serie: int = 2
    n_string_ch: int = 4
    n_batt_serie: int = 4
    n_batt_parall: int = 2
    tilt_deg: float = 20.0
    azimuth_deg: float = 0.0
    controller_type: str = 'mppt'
    controller_file: str | None = None
    mppt_effic_max_pct: float = 96.0
    mppt_effic_euro_pct: float = 94.0
    v_ch_decl: float = 0.9
    v_ch_encl: float = 0.75
    v_dech_decl: float = 0.2
    v_dech_encl: float = 0.45
    v_bkup_encl: float = 0.25
    v_bkup_decl: float = 0.55
    batt_voltage_v: float = 48.0
    autonomy_days: float = 3.0
    target_lol_pct: float = 5.0
    batt_temp_c: float | list[float] = 20.0
    genset_file: str | None = None
    backup_operating_power_kw: float | None = None
    load: dict[str, Any] | None = None
    daily_load_kwh: float | None = None
    u_factor: float = 20.0
    dc_wiring_loss_pct: float = 1.5
    lid_loss: float = 0.0
    pmism_mpp: float = 1.0
    module_quality_loss: float = 0.8
    version: str = SYNTH_VERSION
    with_bom: bool = True


@dataclass(frozen=True, kw_only=True)
class ReportRequest:
    workspace: Path | None = None
    store: Any = None
    title: str
    output_name: str
    scenarios: list[dict[str, Any]]
    financial: dict[str, Any] | None = None
    tariff: dict[str, Any] | None = None
    sensitivity: dict[str, Any] | None = None
    monte_carlo: dict[str, Any] | None = None
    p50_p90: dict[str, Any] | None = None
    uncertainty: dict[str, Any] | None = None
    bess_optimization: dict[str, Any] | None = None
    batch_summary_csv: str | None = None
    ageing_batch_csv: str | None = None
    layout_preview: dict[str, Any] | None = None
    include_3d_layout: bool = False
    language: str = 'zh'
    plotlyjs: str = 'cdn'
    thresholds: dict[str, float] | None = None
    rank_by: str = 'npv'
    overwrite: bool = False
    dry_run: bool = False
    excel_output_name: str | None = None
    interactive_3d_name: str | None = None
    provenance: dict[str, Any] | None = None
    verification_gate: dict[str, Any] | None = None
    closed_loop_verification: dict[str, Any] | None = None
    electrical_bom: dict[str, Any] | None = None
    sld_output_name: str | None = None
    calendar: dict[str, Any] | None = None
    house_run_manifest: str | None = None
    meter_comparison: dict[str, Any] | None = None
    meter_settlement: dict[str, Any] | None = None
    sharding_summary: dict[str, Any] | None = None
    design_facts: dict[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class TemplateRun:
    template_project: str = ''
    variant: str = ''
    new_project: str = ''
    pan_name: str = ''
    ond_name: str = ''
    site_name: str = ''
    met_name: str = ''
    tilt: float | None = None
    year: int | None = None
    dry_run: bool = True
    capacity: dict | None = None
    weather_manifest_name: str = ''
    azimuth: float | None = None
    losses: dict | None = None
    report_pages: list[str] | None = None
    report_language: str = 'en'
    prepare_only: bool = False
    preparation_context: dict | None = None
    tracking: dict | None = None
    tracking_variant: str = ''
    nominal_dc_power_kw: float | None = None
    tracking_power_source: str = ''
    allow_window_creation: bool | None = None
    synthetic_weather: bool = False
    p50_p90: dict | None = None
    horizon: dict | None = None
    design_evidence: dict | None = None
