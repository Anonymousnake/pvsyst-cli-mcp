"""Quarantined AC/DC BESS extension over the retained native kernels."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from fractions import Fraction
import math
from typing import Literal

from ..decision.commercial import pricing_schedule, site_offset
from ..decision.economics import (
    _Estimate, _exact, _flows, _investment, _project_irr, _round_minor, calculate_economics,
)
from ..decision.settlement import TariffSchedule, _rate_table, settle_columnar_year1, year_one_minor
from ..domain import HoldSet, InputProvenance, LoadSeries, NativeReceipt, PricingSpec, Settlement


_WINDOW_BYTES = 13 * 48
_STRATEGIES = {0: "self_consumption", 3: "tou_peak_shaving"}


def _finite(value, label, *, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if minimum is not None and number < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return number


def _series(values, label, *, integer=False):
    if type(values) is not tuple or not values:
        raise ValueError(f"{label} must be a nonempty tuple")
    for value in values:
        if integer:
            if isinstance(value, bool) or type(value) is not int:
                raise ValueError(f"{label} must contain integers")
        else:
            _finite(value, label, minimum=0.0)
    return values


def _aligned(inputs):
    lengths = {len(getattr(inputs, name)) for name in
               ("day_keys", "weekends", "months", "hours", "pv_kw", "load_kw")}
    if len(lengths) != 1:
        raise ValueError("BESS series must have identical lengths")


def _validate_series(inputs):
    names = ("day_keys", "weekends", "months", "hours", "pv_kw", "load_kw")
    for name in names:
        integer = name in ("day_keys", "weekends", "months", "hours")
        _series(getattr(inputs, name), name, integer=integer)
    _aligned(inputs)
    if any(value not in (0, 1) for value in inputs.weekends):
        raise ValueError("weekends must contain only 0 or 1")
    if any(value < 1 or value > 12 for value in inputs.months):
        raise ValueError("months must contain values from 1 through 12")
    if any(value < 0 or value > 23 for value in inputs.hours):
        raise ValueError("hours must contain values from 0 through 23")


def _validate_soc(inputs):
    for name in ("soc_min_f", "soc_max_f", "soc_init_f", "reserve_f"):
        _finite(getattr(inputs, name), name, minimum=0.0, maximum=1.0)
    if inputs.soc_min_f > inputs.soc_max_f or not inputs.soc_min_f <= inputs.soc_init_f <= inputs.soc_max_f:
        raise ValueError("SOC bounds do not contain soc_init_f")
    if not inputs.soc_min_f <= inputs.reserve_f <= inputs.soc_max_f:
        raise ValueError("SOC bounds do not contain reserve_f")
    _finite(inputs.rte, "rte", minimum=0.0, maximum=1.0)
    if inputs.rte == 0:
        raise ValueError("rte must be greater than zero")


def _validate_controls(inputs):
    if inputs.peak_limit_cfg is not None:
        _finite(inputs.peak_limit_cfg, "peak_limit_cfg", minimum=0.0)
    if inputs.max_daily_cycles is not None:
        _finite(inputs.max_daily_cycles, "max_daily_cycles", minimum=0.0)
        if inputs.max_daily_cycles == 0:
            raise ValueError("max_daily_cycles must be greater than zero")
    _finite(inputs.margin, "margin", minimum=0.0)
    if inputs.margin == 0:
        raise ValueError("margin must be greater than zero")
    _finite(inputs.sc_ratio_no_load, "sc_ratio_no_load", minimum=0.0, maximum=1.0)
    if type(inputs.win_flags) is not bytes or len(inputs.win_flags) != _WINDOW_BYTES:
        raise ValueError("win_flags must be exactly 624 bytes")
    if any(flag > 3 for flag in inputs.win_flags):
        raise ValueError("win_flags values must be in 0 through 3")
    _series(inputs.base_month_peaks, "base_month_peaks")
    if len(inputs.base_month_peaks) != 13:
        raise ValueError("base_month_peaks must contain 13 values")
    _finite(inputs.max_load, "max_load", minimum=0.0)


def _validate_flags(inputs):
    if not isinstance(inputs.has_load, bool) or not isinstance(inputs.allow_grid_ch, bool):
        raise ValueError("has_load and allow_grid_ch must be booleans")
    if not isinstance(inputs.has_dc, bool):
        raise ValueError("has_dc must be a boolean")
    _finite(inputs.dt, "dt", minimum=0.0)
    if inputs.dt == 0:
        raise ValueError("dt must be greater than zero")


@dataclass(frozen=True, slots=True)
class BessInputs:
    """Immutable native inputs shared by AC dispatch, DC dispatch and sweeps."""

    dt: float
    day_keys: tuple[int, ...]
    weekends: tuple[int, ...]
    months: tuple[int, ...]
    hours: tuple[int, ...]
    pv_kw: tuple[float, ...]
    load_kw: tuple[float, ...]
    has_load: bool
    soc_min_f: float = 0.0
    soc_max_f: float = 1.0
    soc_init_f: float = 0.0
    reserve_f: float = 0.0
    rte: float = 1.0
    allow_grid_ch: bool = False
    peak_limit_cfg: float | None = None
    max_daily_cycles: float | None = None
    margin: float = 1.0
    has_dc: bool = False
    sc_ratio_no_load: float = 0.0
    win_flags: bytes = bytes(_WINDOW_BYTES)
    base_month_peaks: tuple[float, ...] = (0.0,) * 13
    max_load: float = 0.0

    def __post_init__(self):
        _validate_flags(self)
        _validate_series(self)
        _validate_soc(self)
        _validate_controls(self)


@dataclass(frozen=True, slots=True)
class BessDispatchResult:
    """Native energy accounting; it is not a verified recommendation."""

    energy: tuple[float, ...]
    monthly_peaks: tuple[float, ...]
    coupling: Literal["ac", "dc"]
    strategy_code: int
    bess_kwh: float
    pcs_kw: float

    @property
    def strategy(self) -> str:
        return _STRATEGIES[self.strategy_code]


@dataclass(frozen=True, slots=True)
class BessSweepResult:
    """Ordered native sweep output explicitly marked as screening only."""

    candidates: tuple[tuple[float, float, int, bool], ...]
    results: tuple[BessDispatchResult, ...]
    screening: bool = True
    verified: bool = False
    selected_id: None = None
    holds: HoldSet = HoldSet(())


def _hardware(bess_kwh, pcs_kw):
    if bess_kwh is None:
        if pcs_kw not in (None, 0, 0.0):
            raise ValueError("pcs_kw requires a positive bess_kwh")
        return 0.0, 0.0
    capacity = _finite(bess_kwh, "bess_kwh", minimum=0.0)
    if capacity == 0.0:
        return 0.0, 0.0
    if pcs_kw is None:
        raise ValueError("pcs_kw is required for positive bess_kwh")
    return capacity, _finite(pcs_kw, "pcs_kw", minimum=0.0)


def _strategy(strategy_code):
    if type(strategy_code) is not int or strategy_code not in _STRATEGIES:
        raise ValueError("strategy_code must be 0 (self-consumption) or 3 (TOU peak shaving)")
    return strategy_code


def _result(raw, coupling, strategy_code, bess_kwh, pcs_kw):
    energy, peaks = raw
    if type(energy) is not list or type(peaks) is not list:
        raise ValueError("native BESS kernel returned an invalid result")
    return BessDispatchResult(tuple(energy), tuple(peaks), coupling, strategy_code, bess_kwh, pcs_kw)


def _tou_kernel(*args):
    from pvsyst_auto.native.kernel import dispatch_tou_peak_shaving_rs
    return dispatch_tou_peak_shaving_rs(*args)


def _dc_kernel(*args):
    from pvsyst_auto.native.kernel import dispatch_dc_coupled_rs
    return dispatch_dc_coupled_rs(*args)


def _sweep_kernel(*args):
    from pvsyst_auto.native.kernel import sweep_bess_batch_rs
    return sweep_bess_batch_rs(*args)


def _call_tou(inputs, capacity, power):
    return _tou_kernel(inputs.dt, inputs.day_keys, inputs.weekends, inputs.months, inputs.hours,
                       inputs.pv_kw, inputs.load_kw, inputs.has_load, capacity, power,
                       inputs.soc_min_f, inputs.soc_max_f, inputs.soc_init_f, inputs.reserve_f,
                       inputs.rte, inputs.allow_grid_ch, inputs.peak_limit_cfg,
                       inputs.max_daily_cycles, inputs.margin, inputs.has_dc,
                       inputs.sc_ratio_no_load, inputs.win_flags, inputs.base_month_peaks,
                       inputs.max_load)


def _call_dc(inputs, clipped_kw, capacity, power, dc_dc_eff, inv_eff, ac_limit_kw, strategy):
    return _dc_kernel(inputs.dt, inputs.day_keys, inputs.weekends, inputs.months, inputs.hours,
                      inputs.pv_kw, clipped_kw, inputs.load_kw, inputs.has_load, capacity, power,
                      inputs.soc_min_f, inputs.soc_max_f, inputs.soc_init_f, inputs.reserve_f,
                      inputs.rte, dc_dc_eff, inv_eff, ac_limit_kw, inputs.allow_grid_ch,
                      inputs.peak_limit_cfg, inputs.max_daily_cycles, inputs.margin, inputs.has_dc,
                      inputs.sc_ratio_no_load, inputs.win_flags, inputs.base_month_peaks,
                      inputs.max_load, strategy)


def _call_sweep(inputs, candidates):
    return _sweep_kernel(inputs.dt, inputs.day_keys, inputs.weekends, inputs.months, inputs.hours,
                         inputs.pv_kw, inputs.load_kw, inputs.has_load, inputs.soc_min_f,
                         inputs.soc_max_f, inputs.soc_init_f, inputs.reserve_f, inputs.rte,
                         inputs.peak_limit_cfg, inputs.max_daily_cycles, inputs.margin,
                         inputs.has_dc, inputs.sc_ratio_no_load, inputs.win_flags,
                         inputs.base_month_peaks, inputs.max_load, candidates)


def _call_self_consumption(inputs, capacity, power):
    return _call_sweep(inputs, ((capacity, power, 0, False),))[0]


def dispatch_tou_peak_shaving(inputs: BessInputs, *, bess_kwh=None, pcs_kw=None,
                              strategy_code: int = 3) -> BessDispatchResult:
    """Run the retained AC-coupled self-consumption/TOU kernel."""
    if type(inputs) is not BessInputs:
        raise ValueError("inputs must be BessInputs")
    strategy = _strategy(strategy_code)
    capacity, power = _hardware(bess_kwh, pcs_kw)
    raw = _call_self_consumption(inputs, capacity, power) if strategy == 0 else _call_tou(inputs, capacity, power)
    return _result(raw, "ac", strategy, capacity, power)


def dispatch_dc_coupled(inputs: BessInputs, clipped_kw: tuple[float, ...], *, bess_kwh=None,
                        pcs_kw=None, dc_dc_eff: float = 1.0, inv_eff: float = 1.0,
                        ac_limit_kw: float = 0.0, strategy_code: int = 3) -> BessDispatchResult:
    """Run the retained DC-coupled clipping-recovery kernel."""
    if type(inputs) is not BessInputs:
        raise ValueError("inputs must be BessInputs")
    _series(clipped_kw, "clipped_kw")
    if len(clipped_kw) != len(inputs.pv_kw):
        raise ValueError("clipped_kw must align with the BESS series")
    strategy = _strategy(strategy_code)
    capacity, power = _hardware(bess_kwh, pcs_kw)
    dc_eff = _finite(dc_dc_eff, "dc_dc_eff", minimum=0.5, maximum=1.0)
    inverter_eff = _finite(inv_eff, "inv_eff", minimum=0.5, maximum=1.0)
    ac_limit = _finite(ac_limit_kw, "ac_limit_kw", minimum=0.0)
    raw = _call_dc(inputs, clipped_kw, capacity, power, dc_eff, inverter_eff, ac_limit, strategy)
    return _result(raw, "dc", strategy, capacity, power)


def sweep_bess_batch(inputs: BessInputs, candidates: tuple[tuple[float, float, int, bool], ...]) -> BessSweepResult:
    """Run an ordered native capacity sweep; output remains screening evidence."""
    if type(inputs) is not BessInputs or type(candidates) is not tuple or not candidates:
        raise ValueError("inputs and candidates must be nonempty immutable values")
    normalized = []
    for candidate in candidates:
        if type(candidate) is not tuple or len(candidate) != 4:
            raise ValueError("each BESS candidate must be (kWh, kW, strategy_code, grid_charge)")
        capacity, power = _hardware(candidate[0], candidate[1])
        strategy = _strategy(candidate[2])
        if type(candidate[3]) is not bool:
            raise ValueError("candidate grid_charge must be a boolean")
        normalized.append((capacity, power, strategy, candidate[3]))
    raw = _call_sweep(inputs, tuple(normalized))
    results = tuple(_result(item, "ac", candidate[2], candidate[0], candidate[1])
                    for item, candidate in zip(raw, normalized))
    if len(results) != len(normalized):
        raise ValueError("native BESS sweep returned the wrong candidate count")
    return BessSweepResult(tuple(normalized), results)


def settle_bess_year1(receipt: NativeReceipt, *, schedule: TariffSchedule,
                      load: LoadSeries | None) -> Settlement:
    """Delegate all BESS financial valuation to the authoritative settlement engine."""
    if type(receipt) is not NativeReceipt:
        raise ValueError("receipt must be NativeReceipt")
    if type(schedule) is not TariffSchedule:
        raise ValueError("schedule must be TariffSchedule")
    if load is not None and type(load) is not LoadSeries:
        raise ValueError("load must be LoadSeries or None")
    return settle_columnar_year1(receipt, schedule=schedule, load=load)


_DEFAULTS = dict(coupling="ac", rte=0.88, soc_min=0.10, soc_max=0.95, soc_init=0.50, reserve=0.10,
                 allow_grid_charge=False, peak_limit_kw=None, max_daily_cycles=None, dc_dc_eff=0.98, inv_eff=0.98)
_COST_KEYS = {"capex", "cost_per_kwh", "cost_per_kw", "annual_opex"}
_SIZES = {"energy_kwh", "bess_kwh", "power_kw", "pcs_kw"}
_CODES = {name: code for code, name in _STRATEGIES.items()}
_ENERGY = ("exported_kwh", "imported_kwh", "self_consumed_kwh", "charged_kwh", "discharged_kwh",
           "total_draw_kwh", "pv_charge_kwh")
_CLIPPING = ("clipping_recovered_kwh", "baseline_clipped_kwh")


def _origin(parameter, value, supplied, *, note=None):
    kind = "user_assumption" if supplied else "system_default"
    source = "user_input" if supplied else "BESS dispatch"
    return asdict(InputProvenance("bess." + parameter, str(value), kind, source, note))


def _options(spec, schedule, origins):
    keys = _DEFAULTS.keys() | _COST_KEYS | {"strategy", "ac_limit_kw"}
    keys.update({"candidates"} if "candidates" in spec else _SIZES)
    if spec.keys() - keys:
        raise ValueError("unknown BESS parameter or sizes supplied outside candidates")
    tou = (schedule is not None and schedule.periods) or spec.get("peak_limit_kw") is not None
    defaults = dict(_DEFAULTS, strategy="tou_peak_shaving" if tou else "self_consumption")
    options = {key: spec.get(key, default) for key, default in defaults.items()}
    if options["coupling"] not in ("ac", "dc") or options["strategy"] not in _STRATEGIES.values():
        raise ValueError("unsupported BESS coupling or strategy")
    for key in ("dc_dc_eff", "inv_eff"):
        _finite(options[key], key, minimum=0.5, maximum=1.0)
    if "ac_limit_kw" in spec and spec["ac_limit_kw"] is not None:
        _finite(spec["ac_limit_kw"], "ac_limit_kw", minimum=0.0)
    for key in sorted(_COST_KEYS.intersection(spec)):
        options[key] = _finite(spec[key], key, minimum=0.0)
    origins.extend(_origin(key, value, key in spec) for key, value in options.items())
    return options


def _size(case, name, alias, prefix, origins):
    if (name in case) == (alias in case):
        raise ValueError(f"supply exactly one of {name} or {alias}")
    key = name if name in case else alias
    value = _finite(case[key], key, minimum=0.0)
    origins.append(_origin(prefix + name, value, True, note=alias if key == alias else None))
    return value


def _candidate(case, options, origins, prefix=""):
    if prefix:
        if not isinstance(case, Mapping) or case.keys() - _SIZES - {"strategy", "allow_grid_charge"}:
            raise ValueError("expected BESS candidate sizes and optional strategy and allow_grid_charge")
        origins.extend(_origin(prefix + key, case[key], True)
                       for key in ("strategy", "allow_grid_charge") if key in case)
    strategy = case.get("strategy", options["strategy"])
    if strategy not in _STRATEGIES.values():
        raise ValueError("unsupported BESS strategy")
    capacity = _size(case, "energy_kwh", "bess_kwh", prefix, origins)
    power = _size(case, "power_kw", "pcs_kw", prefix, origins)
    return capacity, power, _CODES[strategy], case.get("allow_grid_charge", options["allow_grid_charge"])


def _windows(schedule):
    flags = bytearray(_WINDOW_BYTES)
    if schedule is not None and schedule.periods:
        table = _rate_table(schedule.import_rate, schedule.export_rate, schedule.periods)
        rates = {buy for buy, _ in table if buy is not None}
        if len(rates) > 1:
            windows = {min(rates): 1, max(rates): 2}
            # Settlement starts at January slot 0. The kernel reserves month 0.
            for slot, (buy, _) in enumerate(table, 48):
                flags[slot] = windows.get(buy, 0)
    return bytes(flags)


def _month_peaks(months, powers):
    peaks = [0.0] * 13
    for month, kw in zip(months, powers, strict=True):
        peaks[month] = max(peaks[month], kw)
    return tuple(peaks)


def _inputs(series, cadence, offset, load, options, schedule):
    pv = series.get("EOutInv") if options["coupling"] == "dc" else None
    pv = pv or series.get("E_Grid")
    if pv is None:
        raise ValueError("required_channel_missing: E_Grid")
    if load is not None and (load.cadence_seconds != cadence or load.timestamps_utc != pv.timestamps_utc):
        raise ValueError("unaligned load")
    epoch = datetime(1970, 1, 1) + timedelta(minutes=offset)
    stamps = [epoch + timedelta(seconds=stamp) for stamp in pv.timestamps_utc]
    months = tuple(s.month for s in stamps)
    demand = load.load_kw if load is not None else (0.0,) * len(stamps)
    dt = cadence / 3600.0
    return BessInputs(
        dt=dt, day_keys=tuple(s.year * 10000 + s.month * 100 + s.day for s in stamps),
        weekends=tuple(int(s.weekday() >= 5) for s in stamps), months=months, hours=tuple(s.hour for s in stamps),
        pv_kw=tuple(max(0.0, sample) / dt for sample in pv.samples), load_kw=demand, has_load=load is not None,
        soc_min_f=options["soc_min"], soc_max_f=options["soc_max"], soc_init_f=options["soc_init"],
        reserve_f=options["reserve"], rte=options["rte"], allow_grid_ch=options["allow_grid_charge"],
        peak_limit_cfg=options["peak_limit_kw"], max_daily_cycles=options["max_daily_cycles"],
        has_dc=schedule is not None and schedule.demand_rate_per_kw is not None,
        win_flags=_windows(schedule), base_month_peaks=_month_peaks(months, demand), max_load=max(demand),
    )


def _single(inputs, series, options, spec, origins):
    capacity, power, strategy, _ = _candidate(spec, options, origins)
    if options["coupling"] == "ac":
        return dispatch_tou_peak_shaving(inputs, bess_kwh=capacity, pcs_kw=power, strategy_code=strategy)
    if "IL_Pmax" not in series:
        raise ValueError("required_channel_missing: IL_Pmax for DC clipping recovery")
    clipped = tuple(sample / inputs.dt for sample in series["IL_Pmax"].samples)
    limit = spec.get("ac_limit_kw") or max(inputs.pv_kw, default=0.0)
    origins.append(_origin("ac_limit_kw", limit, bool(spec.get("ac_limit_kw"))))
    return dispatch_dc_coupled(inputs, clipped, bess_kwh=capacity, pcs_kw=power, strategy_code=strategy,
                               dc_dc_eff=options["dc_dc_eff"], inv_eff=options["inv_eff"], ac_limit_kw=limit)


def _summary(result):
    names = _ENERGY + (_CLIPPING if result.coupling == "dc" else ()) + ("grid_charge_kwh", "max_day_draw_kwh")
    energy = {key: _finite(value, key) for key, value in zip(names, result.energy, strict=True)}
    if len(result.monthly_peaks) != 13:
        raise ValueError("expected thirteen BESS monthly peak slots")
    peaks = [_finite(value, "monthly_peak_kw", minimum=0.0) for value in result.monthly_peaks[1:]]
    if result.bess_kwh > 0:
        energy["equivalent_full_cycles"] = energy["discharged_kwh"] / result.bess_kwh
    return dict(coupling=result.coupling, strategy=result.strategy, energy_kwh=result.bess_kwh,
                power_kw=result.pcs_kw, energy_accounting=energy, monthly_peaks_kw=peaks)


@dataclass(frozen=True, slots=True)
class _PVReference:
    revenue_minor: Fraction
    generation: float
    exported: float
    imported: float
    peak_sum: float
    sell: float
    buy: float
    grid_charge_rate: float

    def change(self, row, demand_rate):
        energy = row["energy_accounting"]
        extra_export = energy["exported_kwh"] - self.exported
        avoided_import = self.imported - energy["imported_kwh"]
        # Grid charging is already included in the kernel's imported energy.
        charge = energy["grid_charge_kwh"]
        reduction = self.peak_sum - math.fsum(row["monthly_peaks_kw"])
        benefit = (_exact(extra_export) * _exact(self.sell)
                   + _exact(avoided_import) * _exact(self.buy)
                   + _exact(charge) * (_exact(self.buy) - _exact(self.grid_charge_rate))
                   + _exact(reduction) * _exact(demand_rate or 0))
        return benefit, self.generation + extra_export + avoided_import


def _weighted_rate(rates, powers):
    total = math.fsum(powers)
    if not total:
        return math.fsum(rates) / len(rates)
    return math.fsum(rate * kw for rate, kw in zip(rates, powers, strict=True)) / total


def _pv_reference(receipt, schedule, load, inputs):
    """Anchor the estimate to signed PV settlement. Dispatch sees only nonnegative PV."""
    grid = next(series for series in receipt.readback.series if series.variable == "E_Grid")
    table = _rate_table(schedule.import_rate, schedule.export_rate, schedule.periods)
    slots = [(month - 1) * 48 + weekend * 24 + hour for month, weekend, hour
             in zip(inputs.months, inputs.weekends, inputs.hours, strict=True)]
    sell = [table[slot][1] for slot in slots]
    buy = [table[slot][0] if table[slot][0] is not None else table[slot][1] for slot in slots]
    net = [kw - max(0.0, sample) / inputs.dt for kw, sample in zip(inputs.load_kw, grid.samples, strict=True)]
    exports = [max(0.0, -kw) for kw in net]
    imports = [max(0.0, kw) for kw in net]
    return _PVReference(
        Fraction(year_one_minor(receipt, schedule, load)), math.fsum(grid.samples),
        math.fsum(exports) * inputs.dt, math.fsum(imports) * inputs.dt,
        math.fsum(_month_peaks(inputs.months, imports)), _weighted_rate(sell, exports),
        _weighted_rate(buy, imports), min(buy),
    )


def _storage_cost(row, options, scale):
    if "capex" in options:
        capital = _exact(options["capex"])
    else:
        capital = (_exact(options.get("cost_per_kwh", 0)) * _exact(row["energy_kwh"])
                   + _exact(options.get("cost_per_kw", 0)) * _exact(row["power_kw"]))
    annual = _exact(options["annual_opex"]) if "annual_opex" in options else capital * _exact(0.015)
    return capital * scale, annual * scale


def _combined(metrics, pricing, scale, capital, annual, revenue, delivered):
    """Use the PV cash-flow convention and net energy delivered after storage losses."""
    flows = list(_flows(capital, annual, revenue, pricing))
    metrics.update(capex=_round_minor(capital) / scale, annual_opex=_round_minor(annual) / scale,
                   year1_net_cashflow=_round_minor(revenue - annual) / scale,
                   npv=_round_minor(sum(flow[4] for flow in flows)) / scale)
    try:
        metrics["irr_pct"] = _project_irr([flow[3] for flow in flows], metrics["warnings"])
    except ArithmeticError:
        metrics["warnings"].append("IRR 超出可计算范围")
    if delivered > 0:
        discount = 1 + _exact(pricing.discount_rate)
        decline = 1 - _exact(pricing.degradation)
        kwh = sum(_exact(delivered) * decline ** (year - 1) / discount ** year for year, *_ in flows[1:])
        costs = capital + sum(cost / discount ** year for year, _, cost, *_ in flows[1:])
        metrics["lcoe"] = float(costs / scale / kwh)


def _value_cases(rows, receipt, pricing, dc_kwp, load, schedule, inputs, options, origins):
    pv = calculate_economics(receipt, pricing, dc_kwp=dc_kwp or 0.0, load=load)
    scale = 10 ** schedule.minor_digits
    baseline = {key: pv[key] for key in ("year1_revenue", "npv", "irr_pct", "lcoe")}
    warnings = list(pv["warnings"])
    has_cost = bool({"capex", "cost_per_kwh", "cost_per_kw"}.intersection(options))
    if has_cost and "annual_opex" not in options:
        origins.append(_origin("annual_opex", "1.5% of BESS capex", False))
    if schedule.periods:
        warnings.append("储能调度仅返回总量。购售电价按光伏基准购售电量加权，电网充电按低谷价估算。")
    template = dict(currency=pricing.currency, baseline=baseline, year1_revenue=None,
                    incremental_year1_revenue=None, npv=None, irr_pct=None, lcoe=None, incremental_npv=None)
    if pv["year1_revenue"] is None or (load is not None and not pv["assumptions"].get("self_consumption")):
        warnings.append("储能收益缺少适用的购售电价或负荷曲线。")
        for row in rows:
            row["economics"] = dict(template, warnings=warnings.copy())
        return
    reference = _pv_reference(receipt, schedule, load, inputs)
    if pv["capex"] is not None:
        # Retain sub-minor precision for both the original investment and the incremental flows.
        pv_capital, pv_annual = _investment(_Estimate(pricing.currency, {}), pricing, dc_kwp, scale)
    for row in rows:
        change, delivered = reference.change(row, pricing.demand_rate_per_kw)
        delta = change * scale
        revenue = reference.revenue_minor + delta
        metrics = dict(template, year1_revenue=_round_minor(revenue) / scale,
                       incremental_year1_revenue=_round_minor(delta) / scale, warnings=warnings.copy())
        row["economics"] = metrics
        if not has_cost:
            continue
        capital, annual = _storage_cost(row, options, scale)
        present = sum(flow[4] for flow in _flows(capital, annual, delta, pricing))
        metrics.update(bess_capex=_round_minor(capital) / scale, bess_annual_opex=_round_minor(annual) / scale,
                       incremental_npv=_round_minor(present) / scale)
        if pv["capex"] is not None:
            _combined(metrics, pricing, scale, pv_capital + capital, pv_annual + annual, revenue, delivered)


def evaluate_bess(receipt: NativeReceipt, spec: Mapping[str, object], *, pricing: PricingSpec | None = None,
                  dc_kwp: float | None = None, load: LoadSeries | None = None) -> dict[str, object]:
    """Dispatch against measured PV intervals or screen an ordered batch of AC sizes.

    The kernel returns annual energy and monthly peaks. The economic estimate
    weights TOU rates by PV-only imports and exports, with grid charging at the
    lowest rate. Incremental NPV needs storage costs. Combined metrics also
    require PV investment terms.
    """
    if not isinstance(spec, Mapping):
        raise ValueError("expected a BESS specification")
    offset = site_offset(receipt.execution.model.spec.ledger)
    schedule = pricing_schedule(pricing, offset) if pricing is not None else None
    origins = []
    options = _options(spec, schedule, origins)
    series = {item.variable: item for item in receipt.readback.series}
    inputs = _inputs(series, receipt.execution.output.cadence_seconds, offset, load, options, schedule)
    risks = ["Verify battery degradation and augmentation requirements.",
             "Check the PCS efficiency curve against the assumed constant round-trip efficiency.",
             "Confirm tariff eligibility for grid charging."]
    if "candidates" in spec:
        candidates = spec["candidates"]
        if options["coupling"] != "ac":
            raise ValueError("BESS batch screening supports AC coupling only")
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("expected a nonempty list of BESS candidates")
        cases = tuple(_candidate(item, options, origins, f"candidates[{i}].") for i, item in enumerate(candidates))
        sweep = sweep_bess_batch(inputs, cases)
        rows = [dict(_summary(result), allow_grid_charge=case[3])
                for result, case in zip(sweep.results, sweep.candidates, strict=True)]
        summary = dict(mode="sweep", screening=sweep.screening, verified=sweep.verified,
                       selected_id=sweep.selected_id, candidates=rows)
        risks.append("Screening only. Native PVsyst storage verification remains outstanding.")
    else:
        summary = dict(mode="single", **_summary(_single(inputs, series, options, spec, origins)))
        rows = [summary]
    if pricing is not None:
        _value_cases(rows, receipt, pricing, dc_kwp, load, schedule, inputs, options, origins)
    return dict(summary, provenance=origins, unverified_items=risks)


__all__ = (
    "BessInputs", "BessDispatchResult", "BessSweepResult", "dispatch_tou_peak_shaving",
    "dispatch_dc_coupled", "sweep_bess_batch", "settle_bess_year1", "evaluate_bess",
)
