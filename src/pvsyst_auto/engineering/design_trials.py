"""Shared input constraints for a bounded single-variable experiment."""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator


class DesignTrial(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    parameter: Literal["u_factor", "soiling_pct", "tilt", "ground_albedo", "backtracking"]
    value: StrictInt | StrictFloat | StrictBool
    basis: Annotated[StrictStr, Field(min_length=1, max_length=300)]

    @model_validator(mode="after")
    def _validate_trial(self):
        if not self.basis.strip() or not self.basis.isprintable():
            raise ValueError("Supply a printable source or engineering basis for each alternative")
        if self.parameter == "backtracking":
            if type(self.value) is not bool:
                raise ValueError("backtracking requires a boolean")
        else:
            lo, hi, digits = {"u_factor": (0.1, 100, 1), "soiling_pct": (0, 100, 1),
                              "tilt": (0, 90, 1), "ground_albedo": (0.001, 1, 3)}[self.parameter]
            if type(self.value) is bool or not lo <= self.value <= hi or round(self.value, digits) != self.value:
                raise ValueError(f"{self.parameter} requires {lo}..{hi} with at most {digits} decimal places")
        return self


class DesignSensitivity(BaseModel):
    """One-at-a-time trials with an explicit maximum of four additional annual simulations."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    budget: Annotated[StrictInt, Field(ge=0, le=4)]
    trials: Annotated[list[DesignTrial], Field(min_length=1, max_length=24)]
