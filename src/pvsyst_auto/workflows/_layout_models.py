"""Wire request models for physical rooftop planning."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

Num = StrictFloat | StrictInt
Pos = Annotated[Num, Field(gt=0)]
Nonnegative = Annotated[Num, Field(ge=0)]
Key = Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,47}$")]
Name = Annotated[StrictStr, Field(min_length=1, max_length=100)]
Point = Annotated[list[Num], Field(min_length=3, max_length=3)]
Size = Annotated[list[Pos], Field(min_length=3, max_length=3)]
XY = Annotated[list[Num], Field(min_length=2, max_length=2)]
Polygon = Annotated[list[XY], Field(min_length=3, max_length=64)]
StringCount = Annotated[StrictInt, Field(ge=1, le=1024)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PhysicalRoof(_Request):
    building_id: Key
    roof_mesh: Name
    mount: Literal["flush", "flat_tilted"] = "flush"
    orientation: Literal["portrait", "landscape"] = "portrait"
    tilt_deg: Annotated[Num, Field(gt=0, le=60)] | None = None
    azimuth_deg: Annotated[Num, Field(ge=-180, le=180)] | None = None
    pitch_m: Pos | None = None
    setback_m: Nonnegative | None = None
    obstacle_clearance_m: Nonnegative | None = None
    mounting_clearance_m: Pos = 0.15
    row_spacing_m: Annotated[Num, Field(ge=0, le=5)] = 0.02
    column_spacing_m: Annotated[Num, Field(ge=0, le=5)] = 0.02
    max_table_columns: Annotated[StrictInt, Field(ge=1, le=512)] | None = None
    access_corridors: Annotated[list[Polygon], Field(max_length=128)] = Field(default_factory=list)
    exclusion_zones: Annotated[list[Polygon], Field(max_length=128)] = Field(default_factory=list)


class InverterLocation(_Request):
    id: Key
    position_enu_m: Point
    available_size_m: Size | None = None


class PhysicalPort(_Request):
    id: Key
    max_strings: StringCount
    exact_strings: Annotated[StrictInt, Field(ge=0, le=1024)] | None = None
    building_ids: Annotated[list[Key], Field(min_length=1, max_length=64)] | None = None
    negative_offset_enu_m: Point | None = None
    positive_offset_enu_m: Point | None = None


class PhysicalInverter(_Request):
    id: Key
    ond_name: Name | None = None
    nominal_ac_kw: Pos | None = None
    ports: Annotated[list[PhysicalPort], Field(min_length=1, max_length=64)]
    max_strings: StringCount | None = None
    max_dc_kw: Pos | None = None
    body_size_m: Size | None = None
    candidates: Annotated[list[InverterLocation], Field(max_length=64)] = Field(default_factory=list)
    locked_location_id: Key | None = None


class PhysicalLockedString(_Request):
    id: Key
    module_ids: Annotated[list[Key], Field(min_length=1, max_length=100)]
    inverter_id: Key | None = None
    port_id: Key | None = None
    series_links: dict[int, Annotated[list[Point], Field(max_length=64)]] = Field(default_factory=dict)
    negative_via_enu_m: Annotated[list[Point], Field(max_length=64)] | None = None
    positive_via_enu_m: Annotated[list[Point], Field(max_length=64)] | None = None


class PhysicalLayout(_Request):
    """Multi-roof layout and physical wiring constraints in one site ENU datum."""

    roofs: Annotated[list[PhysicalRoof], Field(min_length=1, max_length=64)]
    modules_per_string: Annotated[StrictInt, Field(ge=1, le=100)]
    inverters: Annotated[list[PhysicalInverter], Field(max_length=64)] = Field(default_factory=list)
    locked_strings: Annotated[list[PhysicalLockedString], Field(max_length=1024)] = Field(default_factory=list)
    target_strings: StringCount | None = None
    max_strings: StringCount | None = None
    max_dc_kw: Pos | None = None
    max_ac_kw: Pos | None = None
    allow_cross_table: StrictBool = True
    allow_cross_building: StrictBool = False
    max_series_link_m: Pos | None = None
    max_home_run_estimate_m: Pos | None = None
