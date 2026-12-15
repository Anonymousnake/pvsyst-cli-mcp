"""Physical DC network inputs for the design workflow."""
from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


StrictNum = StrictInt | StrictFloat


def _printable_id(value: str) -> str:
    if value != value.strip() or not value.isprintable():
        raise ValueError('IDs must be printable and have no leading or trailing whitespace')
    return value


NetworkId = Annotated[StrictStr, Field(min_length=1, max_length=100), AfterValidator(_printable_id)]
MpptIndex = Annotated[StrictInt, Field(ge=1, le=256)]
SeriesCount = Annotated[StrictInt, Field(ge=1, le=200)]
ModuleCount = Annotated[StrictInt, Field(ge=1, le=10_000_000)]
StringCount = Annotated[StrictInt, Field(ge=1, le=100_000)]
Rating = Annotated[StrictNum, Field(ge=0.001, le=1_000_000)]


class NetworkString(_StrictModel):
    id: NetworkId
    modules_per_string: SeriesCount | None = None
    inverter_id: NetworkId | None = None
    mppt: MpptIndex | None = None
    combiner_id: NetworkId | None = None

    @model_validator(mode='after')
    def _endpoint(self):
        if (self.inverter_id is None) != (self.mppt is None):
            raise ValueError('A direct endpoint requires both inverter_id and mppt')
        if self.combiner_id is not None and self.inverter_id is not None:
            raise ValueError('A string has one endpoint, either a combiner or a direct MPPT')
        return self


class NetworkZone(_StrictModel):
    id: NetworkId
    orientation_id: Annotated[StrictInt, Field(ge=1, le=16)] = 1
    module_count: ModuleCount | None = None
    available_slots: ModuleCount | None = None
    string_count: StringCount | None = None
    allowed_string_lengths: Annotated[list[SeriesCount], Field(min_length=1, max_length=200)] | None = None
    allowed_inverter_ids: Annotated[list[NetworkId], Field(min_length=1, max_length=10_000)] | None = None
    strings: Annotated[list[NetworkString], Field(max_length=100_000)] = Field(default_factory=list)

    @model_validator(mode='after')
    def _inventory(self):
        if self.module_count is not None and self.available_slots is not None and self.module_count > self.available_slots:
            raise ValueError('module_count exceeds available_slots')
        if self.string_count is not None and len(self.strings) > self.string_count:
            raise ValueError('Named strings exceed string_count')
        return self


class NetworkPort(_StrictModel):
    mppt: MpptIndex
    enabled: StrictBool = True
    zone_ids: Annotated[list[NetworkId], Field(min_length=1, max_length=1000)] | None = None
    max_inputs: Annotated[StrictInt, Field(ge=1, le=256)] | None = None
    max_operating_current_a: Rating | None = None
    max_short_circuit_current_a: Rating | None = None
    max_dc_kw: Rating | None = None


class NetworkInverter(_StrictModel):
    id: NetworkId
    ac_meter_id: NetworkId | None = None
    required: StrictBool = False
    max_inputs: Annotated[StrictInt, Field(ge=1, le=65_536)] | None = None
    max_operating_current_a: Rating | None = None
    max_short_circuit_current_a: Rating | None = None
    max_dc_kw: Rating | None = None
    ports: Annotated[list[NetworkPort], Field(max_length=256)] = Field(default_factory=list)


class NetworkCombiner(_StrictModel):
    id: NetworkId
    inverter_id: NetworkId
    mppt: MpptIndex
    max_inputs: Annotated[StrictInt, Field(ge=1, le=256)]
    max_voltage_v: Rating
    max_operating_current_a: Rating
    max_short_circuit_current_a: Rating

    @model_validator(mode='after')
    def _ratings(self):
        if self.max_short_circuit_current_a < self.max_operating_current_a:
            raise ValueError('The short-circuit rating must cover the operating current rating')
        return self


class NetworkRequest(_StrictModel):
    """Inventory and partial or complete wiring for one selected PAN and one OND."""

    zones: Annotated[list[NetworkZone], Field(min_length=1, max_length=1000)]
    inverters: Annotated[list[NetworkInverter], Field(min_length=1, max_length=10_000)]
    combiners: Annotated[list[NetworkCombiner], Field(max_length=65_536)] = Field(default_factory=list)
    mppt_max_operating_current_a: Rating
    mppt_max_short_circuit_current_a: Rating
    rating_reference: Annotated[StrictStr, Field(min_length=1, max_length=500), AfterValidator(_printable_id)]
