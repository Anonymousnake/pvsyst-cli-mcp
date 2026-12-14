"""Evidence and execution controls for a paired PAN/OND qualification."""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from pvsyst_auto.api.schemas_scene import StrictNum, _StrictModel

_Label = Annotated[StrictStr, Field(min_length=1, max_length=300)]
_Hash = Annotated[StrictStr, Field(pattern=r'^[0-9a-f]{64}$')]


class DeviceCandidate(_StrictModel):
    filename: _Label
    origin: Literal['manufacturer', 'public_manufacturer', 'datasheet', 'series_proxy', 'generic']
    reference: _Label
    sha256: _Hash
    revision: _Label | None = None
    width_m: Annotated[StrictNum, Field(gt=0)] | None = None
    height_m: Annotated[StrictNum, Field(gt=0)] | None = None
    power_w: Annotated[StrictNum, Field(gt=0)] | None = None
    efficiency_pct: Annotated[StrictNum, Field(gt=0, le=100)] | None = None


class DeviceCheck(_StrictModel):
    """Inspect only, qualify an isolated pair, or require passing evidence before project simulation."""
    mode: Literal['inspect', 'probe', 'require']
    candidates: Annotated[list[DeviceCandidate], Field(max_length=32)] = Field(default_factory=list)
    allow_proxy: StrictBool = False
    cache: StrictBool = True
    stc_tolerance_pct: Annotated[StrictNum, Field(gt=0, le=1)] = 1.0
    series_modules: Annotated[StrictInt, Field(ge=1, le=200)] | None = None
    strings_per_mppt: Annotated[StrictInt, Field(ge=1, le=100000)] | None = None
    expected_key: _Hash | None = None
    refit_pan_name: _Label | None = None
    refit_basis: _Label | None = None

    @model_validator(mode='after')
    def _check(self):
        if (self.refit_basis is None) != (self.refit_pan_name is None) or (self.refit_basis and not self.refit_basis.strip()):
            raise ValueError('Provide a separate PAN filename and its original datasheet basis together')
        if self.refit_pan_name and self.mode != 'probe':
            raise ValueError('A repair candidate needs an independent probe before use')
        if any(not c.reference.strip() for c in self.candidates):
            raise ValueError('Each source needs a nonblank reference')
        return self
