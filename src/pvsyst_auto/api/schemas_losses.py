"""Loss evidence and bounded alternatives for a single, repeatable engineering model."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictInt, StrictStr, model_validator

from pvsyst_auto.api.schemas_scene import _StrictModel, StrictNum
from pvsyst_auto.contracts.trials import DesignTrial

Reference = Annotated[StrictStr, Field(min_length=1,max_length=300)]
Percentage = Annotated[StrictNum, Field(ge=0,le=100)]
Coordinate = Annotated[StrictNum, Field(ge=-1e7,le=1e7)]
Point = tuple[Coordinate, Coordinate, Coordinate]


class ACCablingUpdates(_StrictModel):
    """Explicit native cable geometry; omitted conductor/section inherit active source."""
    length_m: StrictNum
    metal: Literal["Copper", "Aluminium"] | None = None
    section: Literal["ISO60228_10", "ISO60228_16", "ISO60228_25", "ISO60228_35", "ISO60228_50", "ISO60228_70", "ISO60228_95", "ISO60228_120"] | None = None


class StringRoute(_StrictModel):
    """One group of identical runs, with lengths per conductor or both polarities combined."""
    subarray_id: Annotated[StrictInt, Field(ge=1,le=32)]
    string_count: Annotated[StrictInt, Field(ge=1,le=100000)]
    metal: Literal['Copper','Aluminium']
    section_mm2: Annotated[StrictNum, Field(gt=0,le=10000)]
    conductor_c: Annotated[StrictNum, Field(ge=-60,le=150)]
    one_way_m: Annotated[StrictNum, Field(gt=0,le=100000)] | None = None
    loop_m: Annotated[StrictNum, Field(gt=0,le=200000)] | None = None
    one_way_enu_m: Annotated[list[Point], Field(min_length=2,max_length=256)] | None = None
    reference: Reference

    @model_validator(mode='after')
    def _one_distance(self):
        if sum(x is not None for x in (self.one_way_m,self.loop_m,self.one_way_enu_m))!=1:
            raise ValueError('Provide exactly one of one_way_m, loop_m or one_way_enu_m')
        if not self.reference.strip():
            raise ValueError('Provide a reference for route and material')
        return self


class LossModel(_StrictModel):
    """Evidence for engineering inputs. Optional scenarios consume only the declared budget."""
    reference: Reference
    mounting: Literal['open_rack','semi_integrated','insulated_back'] | None = None
    u_factor: Annotated[StrictNum, Field(gt=0,le=100)] | None = None
    wind_factor: Annotated[StrictNum, Field(ge=0, le=50)] | None = None
    soiling_pct: Percentage | Annotated[list[Percentage], Field(min_length=12,max_length=12)] | None = None
    mismatch_pct: Percentage | None = None
    module_quality_pct: Annotated[StrictNum, Field(ge=-20,le=20)] | None = None
    lid_pct: Percentage | None = None
    iam: Literal['component','ashrae'] | None = None
    ashrae_b0: Annotated[StrictNum, Field(ge=0,le=1)] | None = None
    string_routes: Annotated[list[StringRoute], Field(min_length=1,max_length=1000)] | None = None
    ac_cabling: ACCablingUpdates | None = None
    ground_albedo: Annotated[StrictNum, Field(ge=.001,le=1)] | None = None
    alternatives: Annotated[list[DesignTrial], Field(min_length=1,max_length=24)] | None = None
    budget: Annotated[StrictInt, Field(ge=0,le=4)] = 0

    @model_validator(mode='after')
    def _check_basis(self):
        if not self.reference.strip():
            raise ValueError('Provide a loss model basis')
        if (self.iam=='ashrae') != (self.ashrae_b0 is not None):
            raise ValueError('Only ASHRAE requires an explicit optical coefficient')
        if self.ac_cabling and (not self.ac_cabling.metal or not self.ac_cabling.section or self.ac_cabling.length_m<=0):
            raise ValueError('Declare the AC length, conductor and standard section')
        if self.budget and not self.alternatives and (self.mounting is None or self.u_factor is not None):
            raise ValueError('Supply documented alternatives or a mounting-based thermal estimate for the trial budget')
        return self


class EffectReview(_StrictModel):
    """Explicit expectations for an existing native export. A control must be a separate workspace CSV."""
    effects: Annotated[list[Literal['lv_cable','mv_cable','hv_cable','mv_transformer','hv_transformer',
        'near_shading','electrical_shading','bifacial','tracking','backtracking','soiling','grid_limit']],Field(min_length=1,max_length=12)]
    monofacial_nameplate_kw: Annotated[StrictNum, Field(gt=0,le=1e9)] | None = None
    control_csv: StrictStr | None = None
    control_basis: Reference | None = None
    grid_limit_point: Literal['inverter','injection'] | None = None
    grid_limit_kw: Annotated[StrictNum, Field(gt=0)] | None = None
    soiling_pct: Percentage | Annotated[list[Percentage],Field(min_length=12,max_length=12)] | None = None
