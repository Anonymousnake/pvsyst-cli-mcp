"""Quarantined AC/DC BESS extension over the retained native kernels."""

from dataclasses import dataclass
import math
from typing import Literal

from ..decision.settlement import TariffSchedule, settle_columnar_year1
from ..domain import HoldSet, LoadSeries, NativeReceipt, Settlement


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


__all__ = (
    "BessInputs", "BessDispatchResult", "BessSweepResult", "dispatch_tou_peak_shaving",
    "dispatch_dc_coupled", "sweep_bess_batch", "settle_bess_year1",
)
