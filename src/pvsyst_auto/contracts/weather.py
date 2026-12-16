"""Column mapping and quality metadata of imported weather data."""
from __future__ import annotations
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator


Number = StrictFloat | StrictInt
Offset = Annotated[StrictInt, Field(ge=-720, le=720)]
Column = Annotated[StrictStr, Field(min_length=1, max_length=200)]
QUALITY_LEDGER_COLUMNS = ("local_interval_start", "source_file", "source_line", "source_label",
                          "quality_state", "source_quality", "source_reason")


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CalendarColumns(_Spec):
    year: Column | None = None
    month: Column
    day: Column
    hour: Column
    minute: Column | None = None


class IrradianceColumn(_Spec):
    column: Column
    unit: Literal["W/m2", "MJ/m2"]


class TemperatureColumn(_Spec):
    column: Column
    unit: Literal["deg.C", "degC"]


class WeatherColumns(_Spec):
    ghi: IrradianceColumn
    dhi: IrradianceColumn
    temperature: TemperatureColumn
    dni: IrradianceColumn | None = None
    poa: IrradianceColumn | None = None


class QualityColumns(_Spec):
    column: Column
    valid_values: Annotated[list[StrictStr], Field(min_length=1, max_length=32)]
    reason_column: Column | None = None


class WeatherSite(_Spec):
    name: Column
    country: Column
    data_source: Column
    latitude: Annotated[Number, Field(ge=-90, le=90)]
    longitude: Annotated[Number, Field(ge=-180, le=180)]
    altitude_m: Number
    utc_offset_minutes: Offset


class MonthlyGhiTarget(_Spec):
    """Explicit 12-month target GHI totals (kWh/m2, Jan..Dec) for proportional GHI/DHI calibration."""
    kwh_m2: Annotated[list[Annotated[Number, Field(gt=0.0, le=450.0)]], Field(min_length=12, max_length=12)]
    source: Annotated[StrictStr, Field(min_length=1, max_length=200)]
    max_factor_warning: Annotated[Number, Field(gt=1.0, le=3.0)] = 1.35


class WeatherSourceFormat(_Spec):
    """Explicit dictionary for a UTF-8 station CSV with a header and one record per interval."""

    site: WeatherSite
    columns: WeatherColumns
    source_utc_offset_minutes: Offset
    interval_label: Literal["start", "end"]
    dst: StrictBool = False
    delimiter: Literal[",", ";", "\t"] = ","
    timestamp_column: Column | None = None
    timestamp_format: Column | None = None
    calendar: CalendarColumns | None = None
    quality: QualityColumns | None = None
    feb29_csv_name: Column | None = None

    @model_validator(mode="after")
    def validate_mapping(self):
        if self.dst:
            raise ValueError("Apply a fixed standard UTC offset to the source; DST is unsupported")
        if (self.timestamp_column is None) == (self.calendar is None):
            raise ValueError("Supply exactly one of timestamp_column or calendar")
        if self.timestamp_format is not None and self.timestamp_column is None:
            raise ValueError("timestamp_format requires timestamp_column")
        if self.quality and len(set(self.quality.valid_values)) != len(self.quality.valid_values):
            raise ValueError("quality.valid_values must be distinct")
        names = [field.column for field in self.measures.values()]
        names.extend((self.timestamp_column,) if self.calendar is None else self.calendar.model_dump(exclude_none=True).values())
        if self.quality:
            names.extend(name for name in (self.quality.column, self.quality.reason_column) if name is not None)
        if len(names) != len(set(names)):
            raise ValueError("Each weather role, date field and quality field must use a distinct column")
        return self

    @property
    def measures(self):
        return {role: field for role, field in (("GHI", self.columns.ghi), ("DHI", self.columns.dhi),
                ("Tamb", self.columns.temperature), ("DNI", self.columns.dni), ("POA", self.columns.poa)) if field is not None}
