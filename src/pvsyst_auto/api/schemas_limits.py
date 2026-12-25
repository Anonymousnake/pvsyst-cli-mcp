"""Documented physical constraints for a fixed array and its inverter boundary."""
from typing import Annotated, Literal

from pydantic import Field, StrictStr, StringConstraints

from pvsyst_auto.api._schema_base import StrictNum, _StrictModel

Reference = Annotated[StrictStr, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Positive = Annotated[StrictNum, Field(gt=0)]
Nonnegative = Annotated[StrictNum, Field(ge=0)]


class InverterLimit(_StrictModel):
    """Documented total hard active-power limit at EOutInv, not nameplate or export power."""

    max_active_kw: Positive
    source: Reference


class OwnerSettlement(_StrictModel):
    """Signed hourly comparison from EOutInv, separate from native E_Grid."""

    source: Reference
    loss_basis: Literal['forward_linear', 'forward_squared', 'signed_squared']
    loss_fraction: Annotated[StrictNum, Field(ge=0, lt=1)]
    service_kw: Nonnegative
    reference_kw: Positive | None = None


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
