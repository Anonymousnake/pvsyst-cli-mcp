"""Size an AC-coupled bank from native battery ratings and resolve dispatch controls."""

from collections import defaultdict
import math

from .. import domain
from ..domain import NativeComponentSnapshot, require
from .electrical import _number


_MODES = {
    "self_consumption": ("SelfConsumption", ("PVAvailable",), ("Immediate",)),
    "weak_grid": ("WeakGrid", ("PVAvailable",), ("Immediate",)),
    "peak_shaving": ("PeakShaving", ("PVToGridMin", "PVaboveThresh"), ("Immediate", "AfterSunset", "MinMaxHour")),
    "power_shift": ("PowerShift", ("PVProdFraction", "SpecChargPower", "PVToGridMin"),
                    ("Night", "MinMaxHour", "SpecifiedHours")),
}
_CHARGE = {"pv_available": "PVAvailable", "pv_to_grid_min": "PVToGridMin", "pv_above_thresh": "PVaboveThresh",
           "pv_prod_fraction": "PVProdFraction", "spec_charg_power": "SpecChargPower"}
_DISCHARGE = {"immediate": "Immediate", "after_sunset": "AfterSunset", "hour_window": "MinMaxHour",
              "night": "Night", "specified_hours": "SpecifiedHours"}


def btr_electrical(snapshot: NativeComponentSnapshot) -> dict[str, float]:
    """BTR capacity and current are per block. Parallel blocks multiply both."""
    require(snapshot.kind == "BTR", "expected BTR battery")
    fields = defaultdict(list)
    for field in snapshot.fields:
        fields[field.key.casefold()].append(field.raw.strip())

    def count(key, optional=False):
        value = _number(fields, key, optional=optional)
        if value is None:
            return 1
        require(value.is_integer() and value > 0, f"invalid battery {key}")
        return int(value)

    voltage = _number(fields, "VNomCell") * count("NCellSerie") * count("NBlockSerie", True)
    parallel = count("NBlockParall", True)
    capacity = _number(fields, "CapNomC10" if "capnomc10" in fields else "CapaRef")
    factor = voltage * parallel / 1000
    ratings = dict(module_voltage_v=voltage, module_energy_kwh=capacity * factor,
                   max_charge_kw_per_module=_number(fields, "IMaxCharge") * factor,
                   max_discharge_kw_per_module=_number(fields, "IMaxDischarge") * factor)
    require(all(math.isfinite(x) and x > 0 for x in ratings.values()), "invalid BTR electrical rating")
    return ratings


def _bank_counts(spec, ratings):
    series, parallel = spec.series_count, spec.parallel_count
    if series is None or parallel is None:
        require(spec.energy_kwh is not None, "supply energy_kwh or both series_count and parallel_count")
        target = spec.energy_kwh / ratings["module_energy_kwh"]
        require(math.isfinite(target), "battery energy out of range")
        if series is None:
            voltage = ratings["module_voltage_v"]
            preferred = max(1, math.ceil(400 / voltage), round(500 / voltage))
            series = max(1, round(target / parallel)) if parallel else min(preferred, max(1, round(target)))
        if parallel is None:
            parallel = max(1, round(target / series))
    require(max(series, parallel) <= 10000, "battery pack counts exceed the native maximum of 10000")
    return series, parallel


def _power(requested, ceiling, energy, label):
    if requested is None:
        return min(0.5 * energy, ceiling)
    require(requested <= ceiling * 1.05, f"{label} exceeds battery pack power ceiling {ceiling:g} kW")
    return requested


def _modes(spec, load, limit):
    strategy, chargers, dischargers = _MODES[spec.strategy]
    if strategy in ("SelfConsumption", "WeakGrid"):
        require(load is not None, "SelfConsumption/WeakGrid native storage requires an 8760h load profile")
    if strategy == "WeakGrid":
        require(bool(spec.unavailability_periods),
                "weak_grid native storage requires non-empty storage.unavailability_periods")
        outage_hours = {hour for period in spec.unavailability_periods
                        for hour in range(period.start_hour, period.start_hour + period.duration_hours)}
        require(len(outage_hours) >= 18,
                "weak_grid native storage requires at least 18 outage hours per year (~0.2%) for PVsyst 8.1.7; "
                "use self_consumption for shorter or zero outages")
        require(len(outage_hours) < 8760, "weak_grid storage unavailability cannot cover all 8760 hours")
    else:
        require(not spec.unavailability_periods,
                "unavailability_periods is only supported for weak_grid storage")
    if strategy == "PeakShaving":
        require(load is None, "PVsyst 8.1.7 cannot run PeakShaving storage with an embedded pvLoad; "
                              "omit load or use self_consumption/power_shift")
        require(limit is not None, "PeakShaving requires grid_limit_kw or export_limit_kw for PLimGrid")
    if load is not None:
        require(load.cadence_seconds == 3600 and len(load.load_kw) == 8760, "expected an 8760h load profile")
    window = spec.discharge_start_hour is not None
    charge = spec.charging_strategy or chargers[0]
    discharge = spec.discharging_strategy or ("MinMaxHour" if window else dischargers[0])
    charge = _CHARGE.get(charge, charge)
    discharge = _DISCHARGE.get(discharge, discharge)
    require(charge in chargers and discharge in dischargers, f"unsupported {strategy} pair {charge}/{discharge}")
    require((discharge == "MinMaxHour") == window, "MinMaxHour requires a matching discharge window")
    return strategy, charge, discharge


def _dispatch(spec, mode, max_charge, max_discharge):
    fraction, power = spec.charging_pv_fraction, spec.charging_power_kw
    if spec.strategy != "power_shift":
        require(fraction is None and power is None and spec.discharging_power_kw is None,
                "charging fraction and scheduled powers require PowerShift")
        return None, None, None
    if mode == "PVProdFraction":
        require(power is None, "PVProdFraction cannot use charging_power_kw")
        fraction = fraction or 0.5
    else:
        require(fraction is None and power is not None, f"{mode} requires charging_power_kw only")
        if mode == "SpecChargPower":
            require(0 < power <= max_charge, "SpecChargPower must be positive and within max_charge_kw")
    discharge = spec.discharging_power_kw or max_discharge
    require(discharge <= max_discharge, "discharging_power_kw exceeds max_discharge_kw")
    return fraction, power, discharge


def battery_matches(ref, snapshot, filename):
    if ref is None:
        return True
    return (ref.source_id in (snapshot.model, snapshot.sha256)
            or ref.source_id.casefold() in (f"{snapshot.model}.BTR".casefold(), filename.casefold()))


def resolve_storage(spec: domain.StorageSpec, btr: NativeComponentSnapshot, *,
                    load: domain.LoadSeries | None, battery_file: str,
                    export_limit_kw: float | None = None) -> domain.ResolvedStorage:
    require(export_limit_kw is None or spec.grid_limit_kw in (None, export_limit_kw),
            "conflicting export_limit_kw and storage.grid_limit_kw")
    limit = spec.grid_limit_kw if spec.grid_limit_kw is not None else export_limit_kw
    strategy, charge, discharge = _modes(spec, load, limit)
    require(btr.model and battery_matches(spec.battery, btr, battery_file), "BTR battery identity mismatch")
    require(not any(c in battery_file for c in ("/", "\\", "\n", "\r")), "expected plain BTR filename")
    ratings = btr_electrical(btr)
    series, parallel = _bank_counts(spec, ratings)
    modules = series * parallel
    energy = modules * ratings["module_energy_kwh"]
    max_charge = _power(spec.max_charge_kw, modules * ratings["max_charge_kw_per_module"], energy, "max_charge_kw")
    max_discharge = _power(spec.max_discharge_kw, modules * ratings["max_discharge_kw_per_module"],
                           energy, "max_discharge_kw")
    fraction, charging, discharging = _dispatch(spec, charge, max_charge, max_discharge)
    return domain.ResolvedStorage(
        battery_model=btr.model, battery_file=battery_file, series_count=series, parallel_count=parallel,
        nominal_voltage_v=series * ratings["module_voltage_v"], nominal_energy_kwh=energy,
        usable_energy_kwh=energy * (spec.soc_max - spec.soc_min), strategy=strategy,
        charging_strategy=charge, discharging_strategy=discharge, has_load=load is not None,
        max_charge_kw=max_charge, max_discharge_kw=max_discharge, grid_limit_kw=limit,
        soc_min=spec.soc_min, soc_max=spec.soc_max, soc_init=spec.soc_init, reserve_soc=spec.reserve_soc,
        charger_max_efficiency_pct=spec.charger_max_efficiency_pct,
        charger_euro_efficiency_pct=spec.charger_euro_efficiency_pct,
        inverter_max_efficiency_pct=spec.inverter_max_efficiency_pct,
        inverter_euro_efficiency_pct=spec.inverter_euro_efficiency_pct, temperature_c=spec.temperature_c,
        discharge_start_hour=spec.discharge_start_hour, discharge_end_hour=spec.discharge_end_hour,
        charging_power_kw=charging, discharging_power_kw=discharging, charging_pv_fraction=fraction,
        unavailability_periods=spec.unavailability_periods)
