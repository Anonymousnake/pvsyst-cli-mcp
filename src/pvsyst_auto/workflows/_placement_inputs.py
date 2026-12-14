"""Strict inputs for a single surveyed or declared ground parcel."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from pvsyst_auto.engineering.network_inputs import NetworkId, Rating, StrictNum, _printable_id


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)


Reference = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_printable_id)]
Coordinate = Annotated[StrictNum, Field(ge=-100_000, le=100_000)]
Point2 = Annotated[list[Coordinate], Field(min_length=2, max_length=2)]
Point3 = Annotated[list[Coordinate], Field(min_length=3, max_length=3)]
Polygon = Annotated[list[Point2], Field(min_length=3, max_length=64)]
Distance = Annotated[StrictNum, Field(ge=0, le=1000)]
Azimuth = Annotated[StrictNum, Field(ge=-180, le=180)]


class RectangularSite(_Model):
    width_m: Annotated[StrictNum, Field(ge=1, le=10_000)]
    length_m: Annotated[StrictNum, Field(ge=1, le=10_000)]
    origin_m: Point2 = Field(default_factory=lambda: [0, 0])


class PlacementTerrain(_Model):
    name: NetworkId = 'Placement_Terrain'
    points: Annotated[list[Point3], Field(min_length=3, max_length=2500)]
    follow_slope: bool = True
    max_base_slope_deg: Annotated[StrictNum, Field(ge=0, le=45)] = 20
    max_axis_tilt_deg: Annotated[StrictNum, Field(ge=0, le=30)] = 15


class PlacementCandidate(_Model):
    id: NetworkId
    kind: Literal['fixed', 'tracker']
    pitch_m: Annotated[StrictNum, Field(ge=0.1, le=1000)] | None = None
    gcr: Annotated[StrictNum, Field(ge=0.02, le=0.95)] | None = None
    tilt_deg: Annotated[StrictNum, Field(ge=0, le=80)] | None = None
    azimuth_deg: Azimuth | None = None
    axis_azimuth_deg: Azimuth | None = None
    min_phi_deg: Annotated[StrictNum, Field(ge=-90, le=0)] = -60
    max_phi_deg: Annotated[StrictNum, Field(ge=0, le=90)] = 60
    backtracking: bool = True
    module_rows: Annotated[int, Field(ge=1, le=20)]
    module_orientation: Literal['portrait', 'landscape'] = 'portrait'
    max_table_columns: Annotated[int, Field(ge=1, le=500)] = 100
    ground_clearance_m: Annotated[StrictNum, Field(ge=0.05, le=20)]

    @model_validator(mode='after')
    def _geometry(self):
        if (self.pitch_m is None) == (self.gcr is None):
            raise ValueError('Declare exactly one pitch_m or gcr')
        if self.kind == 'fixed':
            if self.tilt_deg is None or self.azimuth_deg is None or self.axis_azimuth_deg is not None:
                raise ValueError('Fixed candidates require tilt_deg and azimuth_deg')
            if {'min_phi_deg', 'max_phi_deg', 'backtracking'} & self.model_fields_set:
                if (self.min_phi_deg, self.max_phi_deg, self.backtracking) != (-60, 60, True):
                    raise ValueError('Tracker rotation settings cannot configure a fixed candidate')
        elif (self.axis_azimuth_deg is None or self.tilt_deg is not None or self.azimuth_deg is not None
              or self.min_phi_deg >= self.max_phi_deg):
            raise ValueError('Tracker candidates require axis_azimuth_deg and ordered rotation limits')
        return self


class PlacementElectrical(_Model):
    modules_per_string: Annotated[list[Annotated[int, Field(ge=1, le=100)]], Field(min_length=1, max_length=8)]
    inverter_count: Annotated[int, Field(ge=1, le=128)] | None = None
    max_strings_per_mppt: Annotated[int, Field(ge=1, le=64)]
    mppt_max_operating_current_a: Rating
    mppt_max_short_circuit_current_a: Rating
    voltage_standard: Literal['IEC', 'UL']
    min_ambient_c: Annotated[int, Field(ge=-60, le=40)]
    min_operating_c: Annotated[int, Field(ge=-60, le=50)]
    max_operating_c: Annotated[int, Field(ge=10, le=100)]
    min_dc_ac_ratio: Annotated[StrictNum, Field(gt=0, le=4)]
    max_dc_ac_ratio: Annotated[StrictNum, Field(gt=0, le=4)]
    beta_voc_pct_per_c: Annotated[StrictNum, Field(ge=-1, le=-0.05)] | None = None
    beta_vmp_pct_per_c: Annotated[StrictNum, Field(ge=-1, le=-0.05)]
    alpha_isc_pct_per_c: Annotated[StrictNum, Field(ge=0, le=0.3)]
    rating_reference: Reference

    @model_validator(mode='after')
    def _limits(self):
        if len(set(self.modules_per_string)) != len(self.modules_per_string):
            raise ValueError('modules_per_string candidates must be unique')
        if not self.min_ambient_c <= self.min_operating_c <= self.max_operating_c:
            raise ValueError('Order the temperature envelope from minimum ambient to maximum operating')
        if self.min_dc_ac_ratio > self.max_dc_ac_ratio or self.mppt_max_operating_current_a > self.mppt_max_short_circuit_current_a:
            raise ValueError('Order the DC/AC ratio and the MPPT current limits')
        return self


class PlacementDCRouting(_Model):
    reference: Reference
    inverter_terminals: Annotated[list[Point3], Field(min_length=1, max_length=128)]
    metal: Literal['Copper', 'Aluminium']
    section_mm2: Annotated[StrictNum, Field(ge=0.001, le=10_000)]
    conductor_c: Annotated[StrictNum, Field(ge=-60, le=150)]
    max_run_m: Annotated[StrictNum, Field(ge=0.1, le=100_000)]
    terminal_lead_m: Annotated[StrictNum, Field(ge=0.001, le=100)]
    resistance_ohm_per_km_20: Annotated[StrictNum, Field(ge=1e-6, le=1000)] | None = None


class GroundPlacement(_Model):
    """Deterministic new-design search over declared ground geometry and electrical limits."""

    reference: Reference
    site_polygon: Polygon | None = None
    rectangle: RectangularSite | None = None
    setback_m: Distance
    exclusion_zones: Annotated[list[Polygon], Field(max_length=128)] = Field(default_factory=list)
    roads: Annotated[list[Polygon], Field(max_length=128)] = Field(default_factory=list)
    terrain: PlacementTerrain | None = None
    spacing_x_m: Annotated[StrictNum, Field(ge=0.001, le=1)] = 0.02
    spacing_y_m: Annotated[StrictNum, Field(ge=0, le=1)] = 0.02
    min_aisle_m: Distance = 0
    candidates: Annotated[list[PlacementCandidate], Field(min_length=1, max_length=12)]
    electrical: PlacementElectrical
    target_tolerance_pct: Annotated[StrictNum, Field(ge=0, le=100)] = 8
    dc_routing: PlacementDCRouting | None = None

    @model_validator(mode='after')
    def _one_site(self):
        if (self.site_polygon is None) == (self.rectangle is None):
            raise ValueError('Declare one site_polygon or rectangle')
        if len(self.exclusion_zones) + len(self.roads) > 128:
            raise ValueError('Site has more than 128 road and exclusion polygons')
        ids = [candidate.id.casefold() for candidate in self.candidates]
        if len(set(ids)) != len(ids):
            raise ValueError('Placement candidate IDs must be unique')
        if len(self.candidates) * len(self.electrical.modules_per_string) > 32:
            raise ValueError('Declare at most 32 geometry and series combinations')
        if self.dc_routing and self.electrical.inverter_count not in (None, len(self.dc_routing.inverter_terminals)):
            raise ValueError('Declared inverter_count conflicts with the routing terminal inventory')
        return self
