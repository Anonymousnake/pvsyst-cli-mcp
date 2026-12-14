"""Input contract for a routed, radial PV plant electrical network."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from pvsyst_auto.engineering.network_inputs import MpptIndex, NetworkId, StrictNum, _printable_id


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False)


Reference = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_printable_id)]
Coordinate = Annotated[StrictNum, Field(ge=-1e7, le=1e7)]
Point = Annotated[list[Coordinate], Field(min_length=3, max_length=3)]
Voltage = Annotated[StrictNum, Field(ge=0.001, le=52_000)]
Length = Annotated[StrictNum, Field(gt=0, le=100_000)]
Current = Annotated[StrictNum, Field(ge=0.001, le=1e6)]
Power = Annotated[StrictNum, Field(ge=0, le=1e9)]
Metal = Literal['Copper', 'Aluminium']
TerminalKind = Literal['string', 'combiner', 'mppt', 'inverter_ac', 'lv_bus', 'tx_lv', 'tx_mv', 'mv_bus', 'grid']
CableKind = Literal['dc_string', 'dc_feeder', 'lv_ac', 'mv_ac']
TerminalKey = tuple[str, str, int | None]


class TerminalRef(_StrictModel):
    kind: TerminalKind
    id: NetworkId
    mppt: MpptIndex | None = None

    @model_validator(mode='after')
    def _port_address(self):
        if (self.kind == 'mppt') != (self.mppt is not None):
            raise ValueError('Only an mppt terminal requires a one-based mppt number')
        return self

    def key(self) -> TerminalKey:
        return self.kind, self.id.casefold(), self.mppt


class RoutedTerminal(TerminalRef):
    enu_m: Point


class RoutedCable(_StrictModel):
    id: NetworkId
    kind: CableKind
    source: TerminalRef
    target: TerminalRef
    metal: Metal
    section_mm2: Annotated[StrictNum, Field(ge=0.001, le=10_000)]
    conductor_c: Annotated[StrictNum, Field(ge=-60, le=150)]
    parallel: Annotated[int, Field(ge=1, le=64)] = 1
    resistance_ohm_per_km_20: Annotated[StrictNum, Field(ge=0.000001, le=1000)] | None = None
    one_way_m: Length | None = None
    one_way_enu_m: Annotated[list[Point], Field(min_length=2, max_length=2048)] | None = None
    estimate_straight: bool = False
    length_basis: Literal['declared', 'estimated'] = 'declared'
    reference: Reference | None = None
    dc_current_a: Current | None = None
    voltage_v: Voltage | None = None

    @model_validator(mode='after')
    def _cable_spec(self):
        options = (self.one_way_m is not None, self.one_way_enu_m is not None, self.estimate_straight)
        if sum(options) != 1:
            raise ValueError('Provide exactly one of one_way_m, one_way_enu_m or estimate_straight=true')
        if self.dc_current_a is not None and self.kind != 'dc_string':
            raise ValueError('Only a dc_string cable accepts a reference dc_current_a')
        if self.kind in ('lv_ac', 'mv_ac'):
            if self.voltage_v is None or (self.kind == 'lv_ac') != (self.voltage_v <= 1000):
                raise ValueError('Provide line-to-line voltage_v (LV up to 1000 V, MV above 1000 V)')
        elif self.voltage_v is not None:
            raise ValueError('voltage_v is only used on AC cables')
        return self


class RoutedTransformer(_StrictModel):
    id: NetworkId
    lv_voltage_v: Annotated[StrictNum, Field(ge=0.001, le=1000)]
    mv_voltage_v: Annotated[StrictNum, Field(gt=1000, le=52_000)]
    rating_kva: Annotated[StrictNum, Field(ge=0.001, le=1e9)]
    no_load_loss_w: Power | None = None
    rated_load_loss_w: Power | None = None
    reference: Reference | None = None

    @model_validator(mode='after')
    def _loss_pair(self):
        if (self.no_load_loss_w is None) != (self.rated_load_loss_w is None):
            raise ValueError('Supply both no_load_loss_w and rated_load_loss_w or omit both')
        return self


class RoutedACSource(_StrictModel):
    inverter_id: NetworkId
    active_kw: Power
    reactive_kvar: Annotated[StrictNum, Field(ge=-1e9, le=1e9)] = 0
    reference: Reference | None = None


class NativeACBasis(_StrictModel):
    """Actual native run settings required for loss-equivalent LV projection."""

    voltage_v: Annotated[StrictNum, Field(ge=0.001, le=1000)]
    rho_ohm_mm2_m: Annotated[StrictNum, Field(gt=0, le=1)]
    reference: Reference


class RoutedNetwork(_StrictModel):
    """Route declarations in a single local metric ENU coordinate system."""

    reference: Reference
    cables: Annotated[list[RoutedCable], Field(min_length=1, max_length=200_000)]
    terminals: Annotated[list[RoutedTerminal], Field(max_length=300_000)] = Field(default_factory=list)
    transformers: Annotated[list[RoutedTransformer], Field(max_length=10_000)] = Field(default_factory=list)
    ac_sources: Annotated[list[RoutedACSource], Field(max_length=10_000)] = Field(default_factory=list)
    native_ac_basis: NativeACBasis | None = None
    require_complete: bool = False
