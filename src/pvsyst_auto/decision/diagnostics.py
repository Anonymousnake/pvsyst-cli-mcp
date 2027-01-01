"""One-pass SFI diagnostics. A CSV alone is not proof of a native execution."""

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from math import fsum, isfinite
import re

from .. import domain
from ..domain import IntervalSeries, LossObservation, OutputContract, VARIABLE_UNITS
from ..domain.values import Digest, Value, distinct, require
from .commercial import site_offset


@dataclass(frozen=True, slots=True)
class Metric(Value):
    code: str
    value: float | None
    unit: str
    flagged: bool = False


@dataclass(frozen=True, slots=True)
class Stage(Value):
    name: str
    metrics: tuple[Metric, ...]


@dataclass(frozen=True, slots=True)
class Diagnostics(Value):
    csv_sha256: Digest
    contract: OutputContract
    rows: int
    loss_totals: tuple[LossObservation, ...]
    stages: tuple[Stage, ...]

    @property
    def findings(self) -> tuple[str, ...]:
        return tuple(metric.code for stage in self.stages for metric in stage.metrics if metric.flagged)


def _lines(data):
    for raw in BytesIO(data):
        try:
            yield raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            yield raw.decode("cp1252")


def _header(lines, contract):
    for line in lines:
        match = re.match(r'^\s*"?(?:date|timestamp)"?\s*([;,])', line, re.IGNORECASE)
        if match:
            break
    else:
        raise ValueError("required_channel_missing: SFI date header")
    delimiter = match.group(1)
    header = next(csv.reader([line], delimiter=delimiter, strict=True))
    names = tuple(name.strip() for name in header[1:])
    distinct(names, "SFI columns")
    require(all(names), "missing SFI column name")
    required = set(contract.required_variables)
    require(required <= set(names) and (contract.mapped_wind or "WindVel" not in names),
            "required_channel_missing: SFI contract mismatch")
    reader = csv.reader(lines, delimiter=delimiter, strict=True)
    units = tuple(unit.strip() for unit in next(reader, ()))
    require(len(units) == len(header) and units[0] in ("", "ISO8601") and all(units[1:]),
            "incompatible_units: supply the complete SFI units row")
    aliases = {"°C": "degC", "W/m²": "W/m2", "°": "deg"}
    for name, unit in zip(names, units[1:], strict=True):
        if name not in required:
            continue
        expected = VARIABLE_UNITS[name]
        actual = aliases.get(unit, unit)
        require(actual == expected or (expected == "frac" and actual in ("frac", "ratio", "%", "-")),
                f"incompatible_units: {name}")
    return reader, dict(zip(names, units[1:])), delimiter


def _timestamp(text, expected, calendar):
    try:
        if "/" in text:
            pattern = "%d/%m/%y %H:%M" if len(text.split()[0]) == 8 else "%d/%m/%Y %H:%M"
            stamp = datetime.strptime(text, pattern)
        else:
            require(re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d)?", text),
                    "expected ISO8601 timestamp")
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        stamp = stamp.astimezone(timezone.utc)
        seconds = (stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
    except (ValueError, OverflowError) as error:
        raise ValueError("invalid SFI timestamp") from error
    require(seconds == expected, "unaligned timestamps")
    require(calendar != "no_leap" or (stamp.month, stamp.day) != (2, 29), "calendar mismatch")


def _samples(cells, units, delimiter):
    require(len(cells) == len(units) + 1, "missing_coverage: SFI row width")
    values = {}
    for name, raw in zip(units, cells[1:]):
        text = raw.strip()
        if not text and name == "PR":
            continue
        if delimiter == ";":
            text = text.replace(",", ".")
        require(text and "_" not in text, f"missing_coverage: {name}")
        try:
            number = float(text)
        except ValueError as error:
            raise ValueError(f"inconsistent_results: nonnumeric {name}") from error
        require(isfinite(number), f"inconsistent_results: non-finite {name}")
        if number == 0 and re.search(r"[1-9]", text.lower().partition("e")[0]):
            raise ValueError(f"inconsistent_results: underflow in {name}")
        values[name] = number
    if "PR" in units and "PR" not in values:
        require(values.get("GlobInc") == 0, "missing_coverage: daytime PR")
    return values


def _optional_scales(units, hours):
    scales = {}
    for name, unit in units.items():
        if name in ("PR", "SOC", "SOC_End"):
            allowed = ("ratio", "%") if name == "PR" else ("frac", "ratio", "%", "-")
            require(unit in allowed, f"incompatible_units: {name}")
            scales[name] = 0.01 if unit == "%" else 1.0
        elif name in ("GlobHrz", "GlobShd", "GlobSlg", "SlgLoss", "GlobBak", "GlobInc"):
            require(unit == "W/m2", f"incompatible_units: {name}")
        elif name in ("E_Grid", "ShdElec", "EGrdLim", "EACOhmL", "EMVTrfL", "EHVTrfL", "EMVOhmL", "EHVOhmL",
                      "E_User", "E_Miss", "EFrGrid", "EDirUse", "EBatCh", "EBatDis", "CL_Chrg", "CL_InvB",
                      "EUnused", "IL_Vmax", "IL_Vmin", "IL_Pmin"):
            require(unit in ("kW", "kWh"), f"incompatible_units: {name}")
            scales[name] = hours if unit == "kW" else 1.0
    return scales


class _Sum:
    def __init__(self):
        self.total = 0.0
        self.correction = 0.0

    def add(self, sample):
        updated = self.total + sample
        if abs(self.total) >= abs(sample):
            self.correction += (self.total - updated) + sample
        else:
            self.correction += (sample - updated) + self.total
        self.total = updated

    def result(self):
        value = self.total + self.correction
        require(isfinite(value), "inconsistent_results: aggregate overflow")
        return value


class _Stream:
    def __init__(self, units, contract):
        self.units = units
        self.hours = contract.cadence_seconds / 3600
        self.scales = _optional_scales(units, self.hours)
        self.sums = {name: _Sum() for name in units}
        self.minima = {}
        self.peak_grid = None
        self.excess = 0
        self.night = _Sum()
        self.pr_weighted = _Sum()
        self.zero_output = 0
        self.solar_moment = _Sum()
        self.output_moment = _Sum()
        self.positive_output = _Sum()
        self.low_soc = 0
        self.high_soc = 0
        self.storage = not units.keys().isdisjoint(("EBatCh", "EBatDis", "SOC", "SOC_End"))
        self.local_use = self.storage or not units.keys().isdisjoint(("E_User", "E_Solar", "EFrGrid"))

    def observe(self, stamp, values):
        for name, scale in self.scales.items():
            if name in values:
                values[name] *= scale
        for name, sample in values.items():
            self.sums[name].add(sample)
            if name not in self.minima or sample < self.minima[name][1]:
                self.minima[name] = stamp, sample
        soc = values.get("SOC_End", values.get("SOC"))
        if soc is not None:
            require(0 <= soc <= 1, "inconsistent_results: SOC")
            self.low_soc += soc <= 0.05
            self.high_soc += soc >= 0.95
        if "E_Grid" in values:
            self._grid(values)
        if "GlobInc" in values:
            self._solar(stamp, values)

    def _grid(self, values):
        grid = values["E_Grid"]
        if self.peak_grid is None or grid > self.peak_grid:
            self.peak_grid = grid
        if self.storage and ("EBatDis" not in values or values["EBatDis"] > 1e-6):
            return
        if "EArray" in values and grid > values["EArray"] + 1e-3 and grid > 0.01:
            self.excess += 1
        if "GlobInc" in values and values["GlobInc"] <= 0.1 and grid > 1e-4:
            self.night.add(grid)

    def _solar(self, stamp, values):
        irradiance = values["GlobInc"]
        require(irradiance >= 0, "inconsistent_results: negative irradiance")
        hour = stamp % 86400 / 3600
        self.solar_moment.add(irradiance * hour)
        if "PR" in values:
            self.pr_weighted.add(irradiance * values["PR"])
        generation = values.get("EArray")
        if generation is None and not self.local_use:
            generation = values.get("E_Grid")
        if generation is not None:
            self.zero_output += irradiance >= 100 and generation <= 1e-6
            if generation > 0:
                self.output_moment.add(generation * hour)
                self.positive_output.add(generation)

    def totals(self, contract):
        for name in contract.required_variables:
            stamp, minimum = self.minima[name]
            IntervalSeries(name, self.units[name], (stamp,), (minimum,))
        for name in ("E_User", "E_Miss", "EBatDis", "IL_Vmax", "IL_Vmin", "IL_Pmin"):
            if name in self.minima:
                require(self.minima[name][1] >= 0, f"inconsistent_results: {name}")
        return {name: accumulator.result() for name, accumulator in self.sums.items()}


def _measure(data, contract):
    reader, units, delimiter = _header(_lines(data), contract)
    stream = _Stream(units, contract)
    count = 0
    for cells in reader:
        if not cells:
            continue
        require(count < contract.interval_count, "missing_coverage: extra SFI rows")
        stamp = contract.start_utc + count * contract.cadence_seconds
        _timestamp(cells[0].strip(), stamp, contract.calendar)
        stream.observe(stamp, _samples(cells, units, delimiter))
        count += 1
    require(count == contract.interval_count, "missing_coverage: incomplete SFI rows")
    return stream, stream.totals(contract)


def _limit(code, value, unit, maximum):
    return Metric(code, value, unit, value is not None and value > maximum)


def _share(code, numerator, denominator, maximum):
    value = None
    if numerator is not None and denominator is not None and denominator > 0:
        value = abs(numerator) / denominator * 100
    return _limit(code, value, "%", maximum)


_AC_CHANNELS = ("EACOhmL", "EMVOhmL", "EMVTrfL", "EHVOhmL", "EHVTrfL")


def _ac_tolerance(interval_count):
    return max(0.05, 0.0005 * interval_count)


def _integrity(stream, totals, interval_count):
    solar = totals.get("GlobInc")
    ratio = None
    if "PR" in totals and solar is not None and solar > 0:
        ratio = stream.pr_weighted.result() / solar
    check_grid = "E_Grid" in totals and (not stream.storage or "EBatDis" in totals)
    excess = stream.excess if check_grid and "EArray" in totals else None
    night = stream.night.result() if check_grid and solar is not None else None
    peak = stream.peak_grid / stream.hours if stream.peak_grid is not None else None
    balance = _ac_balance(totals)
    return Stage("energy_integrity", (
        Metric("E_Grid", totals.get("E_Grid"), "kWh"),
        Metric("EArray", totals.get("EArray"), "kWh"),
        Metric("peak_grid", peak, "kW"),
        Metric("weighted_pr", ratio, "ratio", ratio is not None and not 0.65 <= ratio <= 0.94),
        _limit("E_GRID_EXCEEDS_EARRAY", excess, "intervals", 0),
        _limit("NIGHTTIME_EXPORT", night, "kWh", 1),
        _limit("AC_ENERGY_BALANCE", abs(balance) if balance is not None else None, "kWh",
               _ac_tolerance(interval_count)),
    ))


def _ac_balance(totals):
    # Local loads and battery charging draw power upstream of the grid meter.
    if "EBatCh" in totals or "E_User" in totals:
        return None
    output = totals.get("EOutInv")
    grid = totals.get("E_Grid")
    if output is None or grid is None or not any(name in totals for name in (*_AC_CHANNELS, "EGrdLim")):
        return None
    losses = sum(totals.get(name, 0) for name in
                 (*_AC_CHANNELS, "EGrdLim"))
    return output - losses - grid


def _inverter(totals):
    array = totals.get("EArray")
    return Stage("inverter_limits", (
        _share("INVERTER_CURRENT_LIMIT", totals.get("IL_Imax"), array, 1),
        _share("INVERTER_CLIPPING_HIGH", totals.get("IL_Pmax"), array, 3),
        _share("INVERTER_UNDERVOLTAGE", totals.get("IL_Vmin"), array, 1.5),
        _share("INVERTER_THRESHOLD_LOSS", totals.get("IL_Pmin"), array, 2),
        _limit("INVERTER_OVERVOLTAGE", totals.get("IL_Vmax"), "kWh", 0),
    ))


def _site_losses(totals):
    before = totals.get("GlobHrz", totals.get("GlobInc"))
    shading = None
    if before is not None and "GlobShd" in totals:
        shading = max(0, before - totals["GlobShd"])
    curtailed = max((abs(totals[key]) for key in ("EGrdLim", "EUnused") if key in totals), default=None)
    return Stage("shading_soiling_curtailment", (
        _share("SHADING_LOSS_HIGH", shading, before, 12),
        _share("ELECTRICAL_SHADING_HIGH", totals.get("ShdElec"), totals.get("EArray"), 8),
        _share("SOILING_LOSS_HIGH", totals.get("SlgLoss"), totals.get("GlobInc"), 5),
        Metric("curtailed", curtailed, "kWh"),
        _share("GRID_CURTAILMENT_HIGH", curtailed, totals.get("EArray"), 5),
    ))


def _balance(stream, totals, rows):
    coverage = rows if "SOC" in totals or "SOC_End" in totals else None
    return Stage("storage_load", (
        _share("UNMET_LOAD_HIGH", totals.get("E_Miss"), totals.get("E_User"), 10),
        _share("SOC_PINNED_LOW", stream.low_soc, coverage, 35),
        _share("SOC_PINNED_HIGH", stream.high_soc, coverage, 35),
    ))


def _anomalies(stream, totals):
    solar = totals.get("GlobInc")
    generated = stream.positive_output.result()
    lag = None
    if solar is not None and solar > 0 and generated > 0:
        lag = abs(stream.solar_moment.result() / solar - stream.output_moment.result() / generated)
    known = "EArray" in totals or ("E_Grid" in totals and not stream.local_use)
    hours = stream.zero_output * stream.hours if known and solar is not None else None
    return Stage("time_series", (
        _limit("ZERO_OUTPUT_HIGH_IRRADIANCE", hours, "hours", 24),
        _limit("IRRADIANCE_OUTPUT_PHASE_MISMATCH", lag, "hours", 2),
    ))


def diagnose_simulation_csv(data: bytes, *, contract: OutputContract) -> Diagnostics:
    """Audit UTC intervals with bounded state, retaining explicit unevaluated metrics."""
    require(type(data) is bytes and type(contract) is OutputContract, "expected CSV bytes and output contract")
    try:
        stream, totals = _measure(data, contract)
    except (csv.Error, UnicodeError, OverflowError) as error:
        raise ValueError("inconsistent_results: invalid SFI data") from error
    losses = tuple(LossObservation(key, totals[key], totals["EArray"]) for key in contract.loss_channels)
    rows = contract.interval_count
    coverage = Stage("coverage", (
        Metric("intervals", rows, "intervals"), Metric("duration", rows * stream.hours, "hours"),
        Metric("minimum_wind", stream.minima["WindVel"][1] if contract.mapped_wind else None, "m/s"),
    ))
    stages = (coverage, _integrity(stream, totals, rows), _inverter(totals), _site_losses(totals),
              _balance(stream, totals, rows), _anomalies(stream, totals))
    return Diagnostics(sha256(data).hexdigest(), contract, rows, losses, stages)


def _receipt_findings(stream, totals, pr, interval_count):
    stages = (_integrity(stream, totals, interval_count), _inverter(totals), _site_losses(totals),
              _anomalies(stream, totals))
    findings = [dict(code=item.code, value=item.value, unit=item.unit)
                for stage in stages for item in stage.metrics if item.flagged]
    if pr is not None and not 0.65 <= pr <= 0.94:
        findings.append(dict(code="PR_OUT_OF_RANGE", value=pr, unit="ratio"))
    if "E_Grid" not in totals:
        findings.append(dict(code="MISSING_E_GRID"))
    balance = _ac_balance(totals)
    if balance is not None and abs(balance) > _ac_tolerance(interval_count):
        findings.append(dict(code="AC_ENERGY_BALANCE", value=balance, unit="kWh"))
    return findings


def _receipt_stream(receipt, channels):
    output = receipt.execution.output
    offset = site_offset(receipt.execution.model.spec.ledger) * 60
    stream = _Stream({key: series.unit for key, series in channels.items()}, output)
    months = [_Sum() for _ in range(12)]
    for index in range(output.interval_count):
        stamp = output.start_utc + index * output.cadence_seconds + offset
        values = {key: series.samples[index] for key, series in channels.items()}
        stream.observe(stamp, values)
        if "E_Grid" in values:
            months[datetime.fromtimestamp(stamp, timezone.utc).month - 1].add(values["E_Grid"])
    totals = stream.totals(output)
    if "E_Grid" in channels and channels["E_Grid"].unit == "kWh":
        # Match receipt verification exactly only for samples already expressed as energy.
        totals["E_Grid"] = fsum(channels["E_Grid"].samples)
    return stream, totals, months


def _useful_energy_kwh(totals):
    """Count export and on-site solar supply once, excluding unmet load (E_Miss)."""
    grid = totals.get("E_Grid")
    if grid is None:
        return None
    if "EDirUse" in totals or "EBatDis" in totals:
        return grid + totals.get("EDirUse", 0.0) + totals.get("EBatDis", 0.0) - totals.get("CL_InvB", 0.0)
    if "E_User" in totals and "EFrGrid" in totals:
        return grid + (totals["E_User"] - totals["EFrGrid"] - totals.get("E_Miss", 0.0))
    return grid


def summarize_diagnostics(receipt: domain.NativeReceipt, *, dc_kwp: float | None = None) -> dict[str, object]:
    """Aggregate native energy in local standard time and expose only engineering metrics."""
    output = receipt.execution.output
    channels = {series.variable: series for series in receipt.readback.series}
    stream, totals, months = _receipt_stream(receipt, channels)
    grid = totals.get("E_Grid")
    useful = _useful_energy_kwh(totals)
    specific = useful / dc_kwp if useful is not None and dc_kwp and dc_kwp > 0 else None
    irradiation = totals.get("GlobInc", 0) * stream.hours / 1000
    pr = specific / irradiation if specific is not None and irradiation > 0 else None
    loss = None
    if "EArray" in totals and "EOutInv" in totals:
        loss = totals["EArray"] - totals["EOutInv"]
    incident = totals.get("GlobInc")
    shaded = totals.get("GlobShd")
    shading = (max(0, incident - shaded) * stream.hours / 1000
               if incident is not None and shaded is not None else None)
    soiling = totals.get("SlgLoss")
    rear = totals.get("GlobBak")
    balance = _ac_balance(totals)
    return dict(grid_kwh=grid, useful_yield_kwh=useful,
                monthly_kwh=[month.result() if grid is not None else None for month in months],
                specific_yield=specific, pr=pr, clipping_kwh=totals.get("IL_Pmax"),
                current_limit_kwh=totals.get("IL_Imax"), curtailment_kwh=totals.get("EGrdLim"),
                inverter_loss_kwh=loss, shading_irradiance_kwh_m2=shading,
                electrical_shading_kwh=totals.get("ShdElec"),
                soiling_loss_kwh_m2=soiling * stream.hours / 1000 if soiling is not None else None,
                bifacial_rear_kwh_m2=rear * stream.hours / 1000 if rear is not None else None,
                ac_ohmic_loss_kwh=totals.get("EACOhmL"),
                mv_transformer_loss_kwh=totals.get("EMVTrfL"),
                hv_transformer_loss_kwh=totals.get("EHVTrfL"),
                mv_ohmic_loss_kwh=totals.get("EMVOhmL"), hv_ohmic_loss_kwh=totals.get("EHVOhmL"),
                ac_energy_balance_kwh=balance,
                ac_energy_balance_ok=balance is None or abs(balance) <= _ac_tolerance(output.interval_count),
                findings=_receipt_findings(stream, totals, pr, output.interval_count))
