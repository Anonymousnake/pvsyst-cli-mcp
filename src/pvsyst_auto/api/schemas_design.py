"""Strict wire request models for greenfield multi-architecture design selection."""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from pvsyst_auto.api._schema_base import StrictNum, _StrictModel
from pvsyst_auto.api.schemas import (
    AutoSizingOptions,
    EquipmentRequest,
    LossRequest,
    TerrainSpec,
    TransformersConfig,
    WeatherRequest,
)
from pvsyst_auto.api.schemas_economics import (
    EconomicsCalendarConfig,
    EconomicsFinancialConfig,
    EconomicsTariffConfig,
    FeasibilityReportConfig,
)
from pvsyst_auto.api.schemas_scene import BifacialUpdates, ObstacleSpec, RoofDeclarations, RoofPlaneSpec

ArchitectureType = Literal["ground_sheds", "ground_tracker", "ground_dome", "roof_flat_tilted", "roof_flat_dome", "roof_flush"]
RankMetricType = Literal["npv", "irr", "lcoe", "annual_yield_kwh", "specific_yield", "simple_payback_years"]


class DesignDimensionsSpec(_StrictModel):
    """Rectangular parcel dimensions in meters."""

    length_m: Annotated[StrictNum, Field(gt=5.0, le=50000.0)]
    width_m: Annotated[StrictNum, Field(gt=5.0, le=50000.0)]


class DesignSelectorSiteSpec(_StrictModel):
    """Site geometry input: exactly one of site_polygon, dxf_name, gis_name, site_dimensions_m, or site_area_m2."""

    site_polygon: Annotated[list[list[StrictNum]], Field(min_length=3, max_length=64)] | None = None
    dxf_name: StrictStr | None = None
    dxf_layers: dict[StrictStr, StrictStr | list[StrictStr]] | None = None
    dxf_unit_scale: Annotated[StrictNum, Field(gt=0.0, le=10000.0)] | None = None
    gis_name: StrictStr | None = None
    gis_exclusion_keywords: list[StrictStr] | None = None
    auto_dem: StrictBool = False
    dem_grid_dim: Annotated[StrictInt, Field(ge=3, le=15)] = 9
    offline_dem: StrictBool = False
    site_dimensions_m: DesignDimensionsSpec | None = None
    site_area_m2: Annotated[StrictNum, Field(gt=25.0, le=1_000_000_000.0)] | None = None
    planes: Annotated[list[RoofPlaneSpec], Field(min_length=2, max_length=8)] | None = None
    gable_ridge_axis: Literal["x", "y"] | None = None
    setback_m: Annotated[StrictNum, Field(ge=0.0, le=500.0)] = 2.0
    exclusion_zones: Annotated[
        list[Annotated[list[list[StrictNum]], Field(min_length=3, max_length=64)]],
        Field(max_length=128),
    ] | None = None
    obstacles: Annotated[list[ObstacleSpec], Field(min_length=1, max_length=64)] | None = None
    terrain: TerrainSpec | None = None
    base_slope_deg: Annotated[StrictNum, Field(ge=-45.0, le=45.0)] = 0.0
    latitude_deg: Annotated[StrictNum, Field(ge=-85.0, le=85.0)] | None = None
    eave_height_m: Annotated[StrictNum, Field(gt=0.1, le=500.0)] | None = None
    parapet_height_m: Annotated[StrictNum, Field(ge=0.0, le=20.0)] | None = None
    roof_tilt_deg: Annotated[StrictNum, Field(ge=0.0, le=60.0)] | None = None
    roof_azimuth_deg: Annotated[StrictNum, Field(ge=-180.0, le=180.0)] | None = None

    @model_validator(mode="after")
    def _require_one_site_source(self):
        provided = [
            name
            for name in ("site_polygon", "dxf_name", "gis_name", "site_dimensions_m", "site_area_m2", "planes")
            if getattr(self, name) is not None
        ]
        # Allow site.planes + site.dxf_name batch layer binding as one combined rooftop source.
        if set(provided) == {"dxf_name", "planes"}:
            if not any(p.dxf_layer is not None for p in (self.planes or ())):
                raise ValueError("site.dxf_name with site.planes requires at least one plane with dxf_layer")
        elif len(provided) != 1:
            raise ValueError(
                "site requires exactly one of: site_polygon, dxf_name, gis_name, site_dimensions_m, site_area_m2, or planes "
                f"(got {provided or 'none'})"
            )
        if self.planes is not None and any(p.dxf_layer is not None for p in self.planes) and self.dxf_name is None:
            raise ValueError("site.planes[].dxf_layer requires site.dxf_name")
        if self.dxf_name is None and (self.dxf_layers is not None or self.dxf_unit_scale is not None):
            raise ValueError("dxf_layers and dxf_unit_scale require site.dxf_name")
        if self.gis_name is None and (self.gis_exclusion_keywords is not None or self.auto_dem or self.offline_dem):
            raise ValueError("gis_exclusion_keywords, auto_dem, and offline_dem require site.gis_name")
        if self.gable_ridge_axis is not None and (self.planes is None or len(self.planes) != 2):
            raise ValueError("gable_ridge_axis requires site.planes with exactly 2 planes")
        return self


class DesignArchitectureCost(_StrictModel):
    """Architecture-specific CAPEX and OPEX unit assumptions for fair apples-to-apples comparison."""

    capex_per_kw_dc: Annotated[StrictNum, Field(gt=0.0)]
    opex_per_kw_year: Annotated[StrictNum, Field(ge=0.0)] = 0.0
    opex_pct_capex: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 0.0
    fixed_capex: Annotated[StrictNum, Field(ge=0.0)] = 0.0
    region: StrictStr | None = None
    basis_date: StrictStr | None = None
    confirmed_by: StrictStr | None = None


class DesignCandidateOverride(_StrictModel):
    """Explicit candidate layout preset when overriding default architecture sweep."""

    label: Annotated[StrictStr, Field(min_length=1, max_length=64)]
    architecture: ArchitectureType
    tilt_deg: Annotated[StrictNum, Field(ge=0.0, le=85.0)] | None = None
    azimuth_deg: Annotated[StrictNum, Field(ge=-180.0, le=180.0)] | None = None
    gcr: Annotated[StrictNum, Field(gt=0.1, lt=0.95)] | None = None
    pitch_m: Annotated[StrictNum, Field(gt=0.5, le=100.0)] | None = None
    module_rows: Annotated[StrictInt, Field(ge=1, le=20)] | None = None
    module_orientation: Literal["portrait", "landscape"] | None = None
    backtracking: StrictBool | None = None
    top_spacing_m: Annotated[StrictNum, Field(ge=0.0, le=5.0)] | None = None
    max_table_columns: Annotated[StrictInt, Field(ge=1, le=500)] | None = None

    @model_validator(mode="after")
    def _normalize_label(self):
        stripped = self.label.strip()
        if not stripped:
            raise ValueError("custom_candidates.label must not be blank")
        self.label = stripped
        return self


class DesignIntentAssumption(_StrictModel):
    """Range assumption for low-information preliminary option screening and formal simulation gating."""

    field: Annotated[StrictStr, Field(min_length=1, max_length=64)]
    low: StrictNum
    high: StrictNum
    base: StrictNum | None = None
    unit: StrictStr | None = None
    impact: Literal["auto", "high", "medium", "low"] = "auto"
    confirmed: StrictBool = False
    question: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_bounds(self):
        if float(self.low) > float(self.high):
            raise ValueError(f"intent_assumptions.{self.field}: low ({self.low}) must be <= high ({self.high})")
        if self.base is not None and not (float(self.low) <= float(self.base) <= float(self.high)):
            raise ValueError(f"intent_assumptions.{self.field}: base ({self.base}) must lie in [{self.low}, {self.high}]")
        return self


class DesignOptionsRequest(_StrictModel):
    """Multi-architecture greenfield design selector bounded to <= 12 candidates under shared weather & constraints."""

    project_prefix: Annotated[StrictStr, Field(min_length=1, max_length=48)]
    year: Annotated[StrictInt, Field(ge=1969, le=2068)]
    site: DesignSelectorSiteSpec
    declarations: RoofDeclarations | None = Field(default=None, description="Shared roof handoff inputs.")
    module: EquipmentRequest
    inverter: EquipmentRequest
    weather: WeatherRequest
    architectures: Annotated[list[ArchitectureType], Field(min_length=1, max_length=6)] = [
        "ground_sheds",
        "ground_tracker",
        "ground_dome",
    ]
    include_density_variants: StrictBool = True
    custom_candidates: Annotated[list[DesignCandidateOverride], Field(min_length=1, max_length=12)] | None = None
    grid_ac_limit_kw: Annotated[StrictNum, Field(gt=0.0)] | None = None
    max_budget: Annotated[StrictNum, Field(gt=0.0)] | None = None
    overflow_policy: Literal["cap", "reject"] = "cap"
    architecture_costs: dict[ArchitectureType, DesignArchitectureCost] | None = None
    financial: EconomicsFinancialConfig
    tariff: EconomicsTariffConfig
    calendar: EconomicsCalendarConfig | None = None
    rank_by: RankMetricType = "npv"
    bifacial: BifacialUpdates | None = None
    transformers: TransformersConfig | None = None
    losses: LossRequest | None = None
    auto_sizing: AutoSizingOptions | None = None
    report: FeasibilityReportConfig | None = None
    report_language: Literal["en", "zh"] = "en"
    allow_window_creation: StrictBool | None = None
    shade_aware_mppt: StrictBool = False
    shade_mppt_groups: Annotated[StrictInt, Field(ge=2, le=12)] | None = None
    verify_top_k: Annotated[StrictInt, Field(ge=1, le=12)] | None = None
    intent_assumptions: Annotated[list[DesignIntentAssumption], Field(min_length=1, max_length=16)] | None = None

    @model_validator(mode="after")
    def _validate_candidates_and_costs(self):
        if len(set(self.architectures)) != len(self.architectures):
            raise ValueError("architectures list must not contain duplicate entries")
        if self.custom_candidates is not None:
            labels = [c.label.casefold() for c in self.custom_candidates]
            if len(set(labels)) != len(labels):
                raise ValueError("custom_candidates labels must be unique")
        if any(ch in self.project_prefix for ch in "\\/:*?\"<>| "):
            raise ValueError("project_prefix must be a clean filename stem without spaces or path characters")
        return self
