"""Bounded, opt-in exploration of independently declared design variables."""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator
from pvsyst_auto.api.schemas_scene import StrictNum, _StrictModel


class DesignAxes(_StrictModel):
    tilt: Annotated[list[Annotated[StrictNum,Field(ge=0,le=90)]],Field(min_length=1,max_length=24)] | None = None
    azimuth: Annotated[list[Annotated[StrictNum,Field(ge=-180,le=180)]],Field(min_length=1,max_length=24)] | None = None
    pitch_m: Annotated[list[Annotated[StrictNum,Field(gt=0,le=1000)]],Field(min_length=1,max_length=24)] | None = None
    backtracking: Annotated[list[StrictBool],Field(min_length=1,max_length=2)] | None = None
    modules_per_string: Annotated[list[Annotated[StrictInt,Field(ge=1,le=200)]],Field(min_length=1,max_length=24)] | None = None
    placement_id: Annotated[list[Annotated[StrictStr,Field(min_length=1,max_length=100)]],Field(min_length=1,max_length=12)] | None = None


class IterationRequest(_StrictModel):
    """A hard simulation launch budget including baseline, probes, repairs and retries."""
    budget: Annotated[StrictInt,Field(ge=1,le=12)]
    axes: DesignAxes
    basis: Annotated[StrictStr,Field(min_length=1,max_length=500)]
    objective: Literal['grid_kwh','specific_yield','min_clipping'] = 'grid_kwh'
    max_clipping_pct: Annotated[StrictNum,Field(ge=0,le=100)] | None = None
    max_shading_pct: Annotated[StrictNum,Field(ge=0,le=100)] | None = None
    allow_repairs: StrictBool = True
    expected_plan_sha256: Annotated[StrictStr,Field(pattern=r'^[0-9a-f]{64}$')] | None = None

    @model_validator(mode='after')
    def _bounded(self):
        grid = self.axes.model_dump(exclude_none=True)
        if not grid or not self.basis.strip():
            raise ValueError('Supply both a permitted change set and a decision basis')
        if 'placement_id' in grid and len(grid)>1:
            raise ValueError('Choose placement alternatives separately from fixed layout variables')
        n = 1
        for values in grid.values():
            n *= len(set(values))+1
        if n>256:
            raise ValueError('At most 256 combinations including baseline levels')
        return self
