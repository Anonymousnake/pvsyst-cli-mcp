"""Strict wire request models for economics, reports, BESS sizing, and feasibility studies."""
from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

_YYYY_MM_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _parse_yyyy_mm(val: str, field_name: str) -> tuple[int, int]:
    if not _YYYY_MM_RE.match(val):
        raise ValueError(f"{field_name} must use YYYY-MM format (e.g. '2027-07'), got {val!r}")
    return int(val[:4]), int(val[5:7])

from pvsyst_auto.api.schemas_scene import (
    ConstantNativeLoad,
    DailyNativeLoad,
    StrictNum,
    _StrictModel,
)
from pvsyst_auto.energy.p50_p90 import normalize_p50_spec


class P50P90Spec(_StrictModel):
    """Probabilistic P50/P90 uncertainty specification (snake_case or native PVsyst keys)."""
    enabled: StrictBool | None = None
    evaluation_years: Annotated[StrictInt, Field(ge=1, le=50)] | None = None
    meteo_kind: Literal["SpecYear", "TMY", "MonthAverage"] | None = None
    p90_custom: Annotated[StrictInt, Field(ge=51, le=98)] | None = None
    pxx_custom: Annotated[StrictInt, Field(ge=52, le=99)] | None = None
    pxx_report: StrictBool | None = None
    pxx_main_results: StrictBool | None = None
    plot_kind: Literal[1] | None = None
    year_dev_from_aver_pct: StrictNum | None = None
    meteo_annual_variab_pct: StrictNum | None = None
    pv_model_variab_pct: StrictNum | None = None
    inverter_variab_pct: StrictNum | None = None
    soiling_variab_pct: StrictNum | None = None
    degrad_variab_pct: StrictNum | None = None
    custom_variab_pct: StrictNum | None = None
    custom_var_label: StrictStr | None = None
    MeteoKind: Literal["SpecYear", "TMY", "MonthAverage"] | None = None
    P90Custom: Annotated[StrictInt, Field(ge=51, le=98)] | None = None
    PxxCustom: Annotated[StrictInt, Field(ge=52, le=99)] | None = None
    PxxReport: StrictBool | None = None
    PxxMainResults: StrictBool | None = None
    PlotKind: Literal[1] | None = None
    YearDevFromAver: StrictNum | None = None
    MeteoAnnualVariab: StrictNum | None = None
    PVModelVariab: StrictNum | None = None
    InverterVariab: StrictNum | None = None
    SoilingVariab: StrictNum | None = None
    DegradVariab: StrictNum | None = None
    CustomVariab: StrictNum | None = None
    CustomVarLabel: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_p50_spec(self):
        normalize_p50_spec(self.model_dump(exclude_none=True))
        return self


class EconomicsReplacementEvent(_StrictModel):
    year: Annotated[StrictInt, Field(ge=1, le=50)]
    cost: StrictNum
    label: StrictStr | None = None
    replaces_battery: StrictBool = False
class EconomicsTouPeriod(_StrictModel):
    name: StrictStr
    hours: Annotated[list[StrictInt], Field(min_length=1, max_length=24)]
    import_rate: StrictNum | None = None
    export_rate: StrictNum | None = None
    months: list[StrictInt] | None = None
    day_type: Literal["all", "weekday", "weekend"] = "all"
class EconomicsDemandChargeConfig(_StrictModel):
    billing_mode: Literal["demand", "capacity", "compare"] = "demand"
    demand_rate_per_kw_month: StrictNum = 0.0
    capacity_rate_per_kva_month: StrictNum | None = None
    contract_capacity_kva: StrictNum | None = None
    power_factor: StrictNum = 0.95
    months: list[StrictInt] | None = None

class MeterDispatchPlan(_StrictModel):
    """AC strategy. Use load_kw and either pv_kw or a separate PV-only SFI file."""
    usable_kwh: Annotated[StrictNum, Field(gt=0)]
    power_kw: Annotated[StrictNum, Field(gt=0)]
    round_trip_efficiency: Annotated[StrictNum, Field(gt=0, le=1)] = 0.9
    grid_charge_hours: Annotated[list[StrictInt], Field(min_length=1, max_length=23)]
    discharge_hours: Annotated[list[StrictInt], Field(min_length=1, max_length=23)]
    discharge_target_kw: Annotated[StrictNum, Field(ge=0)] = 0
    max_grid_import_kw: Annotated[StrictNum, Field(ge=0)] | None = None
    pv_csv: StrictStr | None = None


class MeterContract(_StrictModel):
    minimum_demand_kw: Annotated[StrictNum, Field(ge=0)] = 0
    contract_demand_kw: Annotated[StrictNum, Field(gt=0)] | None = None
    excess_rate_multiplier: Annotated[StrictNum, Field(ge=1)] = 1
    fixed_monthly_fee: Annotated[StrictNum, Field(ge=0)] = 0
    tax_pct: Annotated[StrictNum, Field(ge=0, le=100)] = 0


class MeterSettlement(_StrictModel):
    """Aligned interval-start import powers and optional bills in Results/."""
    meter_csv: StrictStr
    meter_id: StrictStr
    tariff_version: StrictStr
    step_minutes: Literal[5, 10, 15, 30, 60] = 15
    demand_window_minutes: Literal[15, 30, 60] = 15
    window_mode: Literal["block", "rolling"] = "block"
    cycle_start_day: Annotated[StrictInt, Field(ge=1, le=31)] = 1
    dispatch: MeterDispatchPlan | None = None
    contract: MeterContract | None = None
    bills_csv: StrictStr | None = None


class EconomicsSensitivityConfig(_StrictModel):
    enabled: StrictBool = True
    factors: list[Literal["tariff", "capex", "yield", "degradation"]] | None = None
    variation_pct: StrictNum = 15.0
class EconomicsMonteCarloConfig(_StrictModel):
    """Probabilistic multi-factor Monte-Carlo & Tornado financial risk analysis."""
    enabled: StrictBool = True
    trials: Annotated[StrictInt, Field(ge=100, le=50000)] = 2000
    seed: Annotated[StrictInt, Field(ge=0, le=2147483647)] = 42
    distribution: Literal["normal", "triangular"] = "normal"
    yield_std_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 5.0
    capex_std_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 8.0
    tariff_std_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 6.0
    opex_std_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 10.0
    degradation_std_pp: Annotated[StrictNum, Field(ge=0.0, le=5.0)] = 0.15
    discount_rate_std_pp: Annotated[StrictNum, Field(ge=0.0, le=10.0)] = 0.5
    hurdle_irr_pct: Annotated[StrictNum, Field(ge=-50.0, le=100.0)] | None = None
    min_dscr_threshold: Annotated[StrictNum, Field(ge=0.5, le=5.0)] = 1.2
class EconomicsTariffConfig(_StrictModel):
    mode: Literal["feed_in", "self_consumption_flat", "tou", "spot"] = "feed_in"
    feed_in_tariff: StrictNum = 0.0
    import_tariff: StrictNum = 0.0
    self_consumption_ratio: StrictNum | None = None
    tou_schedule: list[EconomicsTouPeriod] | None = None
    spot_price: dict[StrictStr, Any] | None = None
    demand_charge: EconomicsDemandChargeConfig | None = None

    @model_validator(mode="after")
    def _validate_spot(self):
        if self.spot_price is not None:
            from pvsyst_auto.engineering.revenue import validate_spot_price_config
            validate_spot_price_config(self.spot_price, allow_csv_path=False)
        if self.mode == "spot" and self.spot_price is None:
            raise ValueError("tariff.spot_price is required when tariff.mode='spot'")
        return self
class EconomicsVatConfig(_StrictModel):
    """Optional region-neutral value-added tax (VAT) and fixed-asset input VAT credit rules."""
    rate_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 0.0
    tariff_includes_vat: StrictBool = True
    input_vat_credit: StrictNum | None = None
    deductible_capex_share: Annotated[StrictNum, Field(ge=0.0, le=1.0)] | None = None
    surtax_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 0.0
    opex_input_vat_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 0.0
class EconomicsCitConfig(_StrictModel):
    """Optional region-neutral corporate income tax (CIT), depreciation, and tax-holiday rules."""
    rate_pct: Annotated[StrictNum, Field(ge=0.0, le=60.0)] = 0.0
    exempt_years: Annotated[StrictInt, Field(ge=0, le=30)] = 0
    half_rate_years: Annotated[StrictInt, Field(ge=0, le=30)] = 0
    depreciation_years: Annotated[StrictInt, Field(ge=1, le=50)] | None = None
    residual_value_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 0.0
    loss_carryforward_years: Annotated[StrictInt, Field(ge=0, le=50)] = 5
class EconomicsFinancingConfig(_StrictModel):
    """Optional project-finance debt & equity structure for Equity IRR and DSCR."""
    equity_ratio_pct: Annotated[StrictNum, Field(ge=1.0, le=100.0)] = 100.0
    loan_tenor_years: Annotated[StrictInt, Field(ge=1, le=50)] = 15
    loan_grace_years: Annotated[StrictInt, Field(ge=0, le=10)] = 0
    loan_interest_rate_pct: Annotated[StrictNum, Field(ge=0.0, le=30.0)] = 0.0
    repayment_method: Literal["equal_principal", "equal_payment"] = "equal_principal"
    equity_discount_rate_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] | None = None
class EconomicsOpexTier(_StrictModel):
    """Optional year-band OPEX override or additive schedule (e.g. staged O&M or land lease)."""
    start_year: Annotated[StrictInt, Field(ge=1, le=50)]
    end_year: Annotated[StrictInt, Field(ge=1, le=50)]
    annual_opex: StrictNum | None = None
    opex_per_kw_year: StrictNum | None = None
    opex_pct_capex: StrictNum | None = None
    extra_annual_opex: StrictNum | None = None
    escalate: StrictBool = False
    label: StrictStr | None = None
class EconomicsBessAugmentationConfig(_StrictModel):
    """Optional 25-year BESS SOH degradation, capacity augmentation tranches, and LCOS schedule."""
    enabled: StrictBool = True
    calendar_fade_pct_per_year: Annotated[StrictNum, Field(ge=0.0, le=15.0)] = 2.0
    cycle_fade_pct_per_1000_efc: Annotated[StrictNum, Field(ge=0.0, le=25.0)] = 3.0
    min_soh_threshold: Annotated[StrictNum, Field(ge=0.50, le=0.98)] = 0.80
    target_soh: Annotated[StrictNum, Field(ge=0.60, le=1.05)] = 1.00
    augmentation_cost_per_kwh: Annotated[StrictNum, Field(ge=0.0)] | None = None
    annual_cost_decline_pct: Annotated[StrictNum, Field(ge=-10.0, le=25.0)] = 4.0
    augmentation_years: list[Annotated[StrictInt, Field(ge=1, le=50)]] | None = None
    annual_efc: Annotated[StrictNum, Field(ge=0.0, le=1500.0)] | None = None
    bess_opex_pct_capex: Annotated[StrictNum, Field(ge=0.0, le=20.0)] = 1.5
    charging_cost_per_kwh: Annotated[StrictNum, Field(ge=0.0)] = 0.0
class EconomicsFinancialConfig(_StrictModel):
    currency: StrictStr = "CNY"
    project_life_years: Annotated[StrictInt, Field(ge=1, le=50)] = 25
    discount_rate_pct: StrictNum = 6.0
    first_year_degradation_pct: StrictNum = 1.0
    annual_degradation_pct: StrictNum = 0.4
    opex_escalation_pct: StrictNum = Field(default=2.0, description="Annual OPEX escalation % (default 2.0; pass 0 for flat OPEX).")
    tariff_escalation_pct: StrictNum = 0.0
    capex_per_kw: StrictNum | None = None
    capex_per_kw_dc: Annotated[StrictNum, Field(ge=0)] | None = None
    battery_capex_per_kwh: StrictNum | None = None
    fixed_capex: StrictNum = 0.0
    opex_per_kw_year: StrictNum = 0.0
    opex_pct_capex: StrictNum = 0.0
    salvage_value_pct: StrictNum = 0.0
    upfront_opex: StrictNum = 0.0
    opex_tiers: list[EconomicsOpexTier] | None = None
    vat: EconomicsVatConfig | None = None
    cit: EconomicsCitConfig | None = None
    financing: EconomicsFinancingConfig | None = None
    battery_replacement_year: Annotated[StrictInt, Field(ge=1, le=50)] | None = None
    battery_replacement_cost_ratio: StrictNum | None = None
    battery_replacement_cost: StrictNum | None = None
    replacement_events: list[EconomicsReplacementEvent] | None = None
    bess_augmentation: EconomicsBessAugmentationConfig | None = None
    revenue_stacking: dict[StrictStr, Any] | None = None
    p50_p90: P50P90Spec | None = None
    uncertainty: P50P90Spec | None = None

    @model_validator(mode="after")
    def _validate_financial_p50(self):
        if self.p50_p90 is not None and self.uncertainty is not None:
            raise ValueError("Specify either p50_p90 or uncertainty, not both")
        if self.revenue_stacking is not None:
            from pvsyst_auto.engineering.revenue import validate_revenue_stacking_config
            validate_revenue_stacking_config(self.revenue_stacking, self.project_life_years)
        return self
class EconomicsTariffPhase(_StrictModel):
    """One calendar-bounded tariff phase for monthly cashflow evaluation."""
    through: StrictStr | None = None
    mode: Literal["feed_in", "self_consumption_flat", "tou"] = "feed_in"
    feed_in_tariff: Annotated[StrictNum, Field(ge=0.0)] = 0.0
    import_tariff: Annotated[StrictNum, Field(ge=0.0)] = 0.0
    self_consumption_ratio: Annotated[StrictNum, Field(ge=0.0, le=1.0)] | None = None
    tou_periods: Annotated[list[EconomicsTouPeriod], Field(min_length=1, max_length=24)] | None = None
    tariff_escalation_pct: StrictNum | None = None
    label: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_phase(self):
        if self.through is not None:
            _parse_yyyy_mm(self.through, "calendar.phases[].through")
        if self.mode == "tou" and not self.tou_periods:
            raise ValueError("calendar.phases[].tou_periods is required when mode='tou'")
        if self.mode != "tou" and self.tou_periods is not None:
            raise ValueError("calendar.phases[].tou_periods is only valid when mode='tou'")
        return self


class EconomicsCalendarConfig(_StrictModel):
    """Explicit monthly calendar timeline with optional phased tariffs and month-end discounting."""
    commissioning_month: StrictStr
    phases: Annotated[list[EconomicsTariffPhase], Field(min_length=1, max_length=12)]
    end_month: StrictStr | None = None
    discounting: Literal["month_end"] = "month_end"
    allow_annual_uniform_split: StrictBool = False
    revenue_deduction_pct: Annotated[StrictNum, Field(ge=0.0, le=50.0)] = 0.0
    load_profile_csv: StrictStr | None = None
    demand_charge: EconomicsDemandChargeConfig | None = None

    @model_validator(mode="after")
    def _validate_calendar(self):
        if self.demand_charge is not None and self.load_profile_csv is None:
            raise ValueError("calendar.demand_charge requires calendar.load_profile_csv")
        start_ym = _parse_yyyy_mm(self.commissioning_month, "calendar.commissioning_month")
        if self.end_month is not None:
            end_ym = _parse_yyyy_mm(self.end_month, "calendar.end_month")
            if end_ym < start_ym:
                raise ValueError("calendar.end_month must be on or after calendar.commissioning_month")
        prev_ym: tuple[int, int] | None = None
        for idx, phase in enumerate(self.phases):
            if self.load_profile_csv is not None:
                if phase.self_consumption_ratio is not None:
                    raise ValueError(
                        f"calendar.phases[{idx}].self_consumption_ratio cannot be combined with calendar.load_profile_csv"
                    )
            elif phase.mode == "self_consumption_flat" and phase.self_consumption_ratio is None:
                raise ValueError(
                    "calendar.phases[].self_consumption_ratio is required when mode='self_consumption_flat'"
                )
            is_last = idx == len(self.phases) - 1
            if phase.through is None:
                if not is_last:
                    raise ValueError(
                        f"calendar.phases[{idx}].through is required for all phases except the final phase"
                    )
            else:
                cur_ym = _parse_yyyy_mm(phase.through, f"calendar.phases[{idx}].through")
                if cur_ym < start_ym:
                    raise ValueError(
                        f"calendar.phases[{idx}].through ({phase.through}) precedes commissioning_month ({self.commissioning_month})"
                    )
                if prev_ym is not None and cur_ym <= prev_ym:
                    raise ValueError(
                        f"calendar.phases[{idx}].through ({phase.through}) must be strictly later than previous phase"
                    )
                prev_ym = cur_ym
        return self


class EconomicsScenarioInput(_StrictModel):
    label: StrictStr
    csv_name: StrictStr | None = None
    csv_names: Annotated[list[StrictStr], Field(min_length=1, max_length=20)] | None = None
    csv_weights: list[StrictNum] | None = None
    annual_yield_kwh: StrictNum | None = None
    yearly_energy_kwh: dict[StrictStr | StrictInt, StrictNum] | None = None
    ageing_batch_csv: StrictStr | None = None
    installed_dc_kw: StrictNum | None = None
    battery_kwh: StrictNum | None = None
    pcs_kw: StrictNum | None = None
    capex_total: StrictNum | None = None
    annual_opex: StrictNum | None = None
    replacement_events: list[EconomicsReplacementEvent] | None = None
    p50_p90: P50P90Spec | None = None
    uncertainty: P50P90Spec | None = None
    compare_to: StrictStr | None = None
    reference_ghi_kwh_m2: Annotated[StrictNum, Field(gt=0.0)] | None = None

    @model_validator(mode="after")
    def _validate_scenario_p50(self):
        if self.p50_p90 is not None and self.uncertainty is not None:
            raise ValueError("Specify either p50_p90 or uncertainty, not both")
        return self
class ReportScenarioInput(_StrictModel):
    label: StrictStr
    csv_name: StrictStr | None = None
    csv_names: Annotated[list[StrictStr], Field(min_length=1, max_length=20)] | None = None
    csv_weights: list[StrictNum] | None = None
    project: StrictStr | None = None
    variant: StrictStr | None = None
    installed_dc_kw: StrictNum | None = None
    battery_kwh: StrictNum | None = None
    pcs_kw: StrictNum | None = None
    capex_total: StrictNum | None = None
    annual_opex: StrictNum | None = None
    replacement_events: list[EconomicsReplacementEvent] | None = None
    p50_p90: P50P90Spec | dict[StrictStr, Any] | None = None
    uncertainty: P50P90Spec | None = None
    compare_to: StrictStr | None = None
    reference_ghi_kwh_m2: Annotated[StrictNum, Field(gt=0.0)] | None = None
    layout_preview: dict[StrictStr, Any] | None = None
    include_3d_layout: StrictBool = False
    house_run_manifest: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_report_scenario_p50(self):
        if self.p50_p90 is not None and self.uncertainty is not None:
            raise ValueError("Specify either p50_p90 or uncertainty, not both")
        if isinstance(self.p50_p90, dict) and not ("yields_kwh" in self.p50_p90 and "exceedance_curve" in self.p50_p90):
            normalize_p50_spec(self.p50_p90)
        return self
class HourlyCsvBessLoad(_StrictModel):
    """External 8760/8784 hourly load CSV or prepared load manifest for BESS sizing."""
    mode: Literal["hourly_csv"]
    csv_name: StrictStr | None = None
    load_manifest_name: StrictStr | None = None
class BessSizingParams(_StrictModel):
    soc_min: StrictNum = 0.10
    soc_max: StrictNum = 0.95
    initial_soc: StrictNum = 0.20
    round_trip_efficiency: StrictNum = 0.88
    allow_grid_charging: StrictBool = True
    cycles_per_day: Annotated[StrictInt, Field(ge=1, le=2)] = 2
    min_spread: StrictNum = 0.05
    peak_shaving_limit_kw: StrictNum | None = None
    demand_reserve_soc: Annotated[StrictNum, Field(ge=0.0, le=1.0)] | None = None
    max_daily_cycles: Annotated[StrictNum, Field(gt=0.0, le=4.0)] | None = None
    monthly_charge_hours: dict[StrictStr, Annotated[list[StrictInt], Field(max_length=24)]] | None = None
    monthly_discharge_hours: dict[StrictStr, Annotated[list[StrictInt], Field(max_length=24)]] | None = None
    grid_charge_peak_margin: Annotated[StrictNum, Field(gt=0.5, le=1.0)] = 0.98
    coupling: Literal["ac_coupled", "analytical_dc_coupled"] = "ac_coupled"
    dc_dc_efficiency: Annotated[StrictNum, Field(ge=0.5, le=1.0)] = 0.98
    inverter_efficiency: Annotated[StrictNum, Field(ge=0.5, le=1.0)] = 0.98
    inverter_ac_limit_kw: Annotated[StrictNum, Field(ge=0.0)] | None = None
    degradation_cost_per_kwh: Annotated[StrictNum, Field(ge=0.0)] = 0.0
    dp_soc_steps: Annotated[StrictInt, Field(ge=11, le=201)] = 51
    rolling_horizon_hours: Annotated[StrictInt, Field(ge=4, le=168)] = 24
    rolling_step_hours: Annotated[StrictInt, Field(ge=1, le=24)] = 6
    transformer_limit_kw: Annotated[StrictNum, Field(ge=0.0)] | None = None
class BessVerifyConfig(_StrictModel):
    project: StrictStr
    source_variant: StrictStr
    battery_file_name: StrictStr
    battery_library: Literal["workspace", "builtin"] = "workspace"
    battery_unit_kwh: StrictNum
    series_count: Annotated[StrictInt, Field(ge=1, le=100)] = 1
    monthly_temperature_c: Annotated[list[StrictNum], Field(min_length=12, max_length=12)] | None = None
    cycle_sow: StrictNum = 0.8
    static_sow: StrictNum = 0.8
    load_manifest_name: StrictStr | None = None
    variant_prefix: StrictStr | None = None
class FeasibilityInlineComponent(_StrictModel):
    component_type: Literal["PAN", "OND", "BTR"]
    new_name: StrictStr
    manufacturer: StrictStr
    model: StrictStr
    params: dict[StrictStr, Any]
class FeasibilityBessSizingConfig(_StrictModel):
    bess_kwh_values: Annotated[list[StrictNum], Field(min_length=1, max_length=20)]
    pcs_kw_values: Annotated[list[StrictNum], Field(min_length=1, max_length=15)]
    strategies: list[Literal["self_consumption", "tou_arbitrage", "peak_shaving", "tou_peak_shaving", "spot_dp", "spot_rolling", "multi_constraint", "spot_demand_coupled"]] | None = None
    load_profile: ConstantNativeLoad | DailyNativeLoad | HourlyCsvBessLoad | None = None
    bess_params: BessSizingParams | None = None
    pcs_capex_per_kw: StrictNum = 0.0
    rank_by: Literal["npv", "irr", "lcoe", "simple_payback_years", "discounted_payback_years"] = "npv"
    verify_top_k: Annotated[StrictInt, Field(ge=0, le=5)] = 0
    verify_config: BessVerifyConfig | None = None
    catalog_bess: dict[StrictStr, Any] | None = None
class FeasibilityReportConfig(_StrictModel):
    title: StrictStr | None = None
    output_name: StrictStr | None = None
    excel_output_name: StrictStr | None = None
    interactive_3d_name: StrictStr | None = None
    language: Literal["zh", "en"] = "zh"
    plotlyjs: Literal["cdn", "embed"] = "cdn"
    overwrite: StrictBool = False
