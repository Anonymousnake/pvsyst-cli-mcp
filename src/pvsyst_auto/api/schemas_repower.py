"""Strict wire request models for brownfield repowering inside pvsyst_run_engineering_task."""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator

from pvsyst_auto.api.schemas_economics import EconomicsFinancialConfig, EconomicsTariffConfig
from pvsyst_auto.api.schemas_scene import BifacialUpdates
from pvsyst_auto.api.schemas import AgeingLossSpec, TransformersConfig

StrictNum = StrictInt | StrictFloat
_STRICT_CONFIG = ConfigDict(extra="forbid", allow_inf_nan=False)


class _StrictModel(BaseModel):
    model_config = _STRICT_CONFIG


class ACCablingUpdates(_StrictModel):
    """Explicit native cable geometry; omitted conductor/section inherit active source."""
    length_m: StrictNum
    metal: Literal["Copper", "Aluminium"] | None = None
    section: Literal["ISO60228_10", "ISO60228_16", "ISO60228_25", "ISO60228_35", "ISO60228_50", "ISO60228_70", "ISO60228_95", "ISO60228_120"] | None = None


class DCCablingUpdates(_StrictModel):
    """DC wiring target: resistance (mOhm) or STC loss percentage, optionally scoped to one subarray_id."""
    mode: Literal["resistance", "percent"]
    value: StrictNum
    subarray_id: Annotated[StrictInt, Field(ge=1)] | None = None


class SubarrayComponentOverride(_StrictModel):
    """Per-subarray module (.PAN) and/or inverter (.OND) replacement target."""

    subarray_id: Annotated[StrictInt, Field(ge=1)]
    pan_name: StrictStr | None = None
    ond_name: StrictStr | None = None

    @model_validator(mode="after")
    def _require_component(self):
        if self.pan_name is None and self.ond_name is None:
            raise ValueError("SubarrayComponentOverride requires pan_name and/or ond_name")
        return self


class ComponentSwapSpec(_StrictModel):
    """Module (.PAN) and/or inverter (.OND) swap targets applied globally or per subarray."""

    pan_name: StrictStr | None = None
    ond_name: StrictStr | None = None
    by_subarray: Annotated[list[SubarrayComponentOverride], Field(min_length=1, max_length=64)] | None = None

    @model_validator(mode="after")
    def _require_any(self):
        if self.pan_name is None and self.ond_name is None and self.by_subarray is None:
            raise ValueError("ComponentSwapSpec requires pan_name, ond_name, or by_subarray")
        if self.by_subarray is not None:
            seen = set()
            for item in self.by_subarray:
                if item.subarray_id in seen:
                    raise ValueError(f"Duplicate subarray_id {item.subarray_id} in components.by_subarray")
                seen.add(item.subarray_id)
        return self


class SubarraySizingOverride(_StrictModel):
    """Explicit electrical stringing and inverter counts for one existing subarray."""

    subarray_id: Annotated[StrictInt, Field(ge=1)] = 1
    n_mod_serie: Annotated[StrictInt, Field(ge=1, le=200)] | None = None
    n_string_ch: Annotated[StrictInt, Field(ge=1, le=100000)] | None = None
    n_inverter: Annotated[StrictInt, Field(ge=1, le=20000)] | None = None
    n_inv_mppt: Annotated[StrictInt, Field(ge=1, le=100000)] | None = None

    @model_validator(mode="after")
    def _require_any_field(self):
        if all(
            getattr(self, field) is None
            for field in ("n_mod_serie", "n_string_ch", "n_inverter", "n_inv_mppt")
        ):
            raise ValueError("SubarraySizingOverride requires at least one electrical count field")
        return self


class AutoResizeSpec(_StrictModel):
    """Automatic electrical re-sizing using suggest_sizing after equipment swap."""

    target_dc_kw: Annotated[StrictNum, Field(gt=0, le=10000000)] | None = None
    fit_3d_area: StrictBool = False
    subarray_ids: Annotated[list[Annotated[StrictInt, Field(ge=1)]], Field(min_length=1, max_length=64)] | None = None
    allow_asymmetric_mppt: StrictBool = True
    target_dc_ac_ratio: Annotated[StrictNum, Field(gt=0.3, le=3.0)] | None = None
    design_min_temperature_c: Annotated[StrictNum, Field(ge=-60.0, le=40.0)] = -10.0
    design_max_operating_temperature_c: Annotated[StrictNum, Field(ge=20.0, le=110.0)] = 65.0
    voltage_standard: Literal["IEC", "UL"] = "IEC"


class RepowerEconomicsSpec(_StrictModel):
    """Optional brownfield repowering A/B financial evaluation configuration."""

    financial: EconomicsFinancialConfig
    tariff: EconomicsTariffConfig | None = None
    repower_capex_total: Annotated[StrictNum, Field(ge=0)] | None = None
    baseline_remaining_capex: Annotated[StrictNum, Field(ge=0)] = 0.0
    baseline_annual_opex: Annotated[StrictNum, Field(ge=0)] | None = None
    revised_annual_opex: Annotated[StrictNum, Field(ge=0)] | None = None
    capex_per_kw_dc: Annotated[StrictNum, Field(ge=0)] | None = None
