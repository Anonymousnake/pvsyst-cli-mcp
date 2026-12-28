"""Documented physical constraints for a fixed array and its inverter boundary."""
from typing import Annotated, Literal

from pydantic import Field, StrictInt, StrictStr, StringConstraints, model_validator

from pvsyst_auto.api._schema_base import StrictNum, _StrictModel

Reference = Annotated[StrictStr, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Positive = Annotated[StrictNum, Field(gt=0)]
Nonnegative = Annotated[StrictNum, Field(ge=0)]


class InverterLimit(_StrictModel):
    """Documented total hard active-power limit at EOutInv, not nameplate or export power."""

    max_active_kw: Positive
    source: Reference


Rate = StrictNum | StrictStr


class TariffPeriod(_StrictModel):
    start_hour: StrictInt
    end_hour: StrictInt
    rate_per_kwh: Rate


class TariffTier(_StrictModel):
    up_to_kwh: Rate | None = None
    rate_per_kwh: Rate


class TariffMonth(_StrictModel):
    month: StrictInt
    rate_per_kwh: Rate | None = None
    periods: list[TariffPeriod] | None = None
    tiers: list[TariffTier] | None = None


class OwnerTariff(_StrictModel):
    """12 local months: flat rate, [start,end) hours covering 0–24, or progressive export tiers ending uncapped. Imports use tier one."""

    account: StrictStr
    year: StrictInt
    currency: StrictStr
    months: Annotated[list[TariffMonth], Field(min_length=12, max_length=12)]

    @model_validator(mode='after')
    def check_rates(self):
        from pvsyst_auto.workflows._owner_settlement import normalize_tariff

        normalize_tariff(self.model_dump(exclude_none=True))
        return self


class OwnerSettlement(_StrictModel):
    """Signed EOutInv comparison. Price with tariff or Invoice.txt and Bands.csv in design_sources."""

    source: Reference
    loss_basis: Literal['forward_linear', 'forward_squared', 'signed_squared']
    loss_fraction: Annotated[StrictNum, Field(ge=0, lt=1)]
    service_kw: Nonnegative
    reference_kw: Positive | None = None
    tariff: OwnerTariff | None = None


class RoofSection(_StrictModel):
    """One fixed section. The slope length is along the collector, not its projection."""

    source: Reference
    unit: Literal['m', 'mm']
    low_edge: Nonnegative
    slope_length: Positive
    max_high_edge: Positive
    pitch: Positive
    min_clearance: Nonnegative
    tilt_deg: Annotated[StrictNum, Field(ge=0, le=90)]
