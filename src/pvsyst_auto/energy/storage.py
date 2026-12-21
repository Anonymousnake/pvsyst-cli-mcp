"""Native AC-coupled grid storage fields, PeakShaving state inspection, and TOU schedule planner."""
from __future__ import annotations

import csv
import math
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from pvsyst_auto.pvobject import ASSIGNMENT, direct_fields, finite, objects, one, replace_value
from pvsyst_auto.energy.profiles import PEAK_SHAVING_LOAD_ERROR, has_peak_shaving_storage, native_availability
from pvsyst_auto.native.builtin_btr import check_battery_power_limits, resolve_btr_electrical
from pvsyst_auto.native.variant_cache import strip_result_cache
from pvsyst_auto.project.transactions import run_new_variant_transaction
from pvsyst_auto.validation import pos_finite as _pos_finite
from pvsyst_auto.validation import NATIVE_TEXT_OR_SEED, SEED_LABEL

from pvsyst_auto.energy._storage_dispatch_helpers import (
    _apply_hour_window_bounds, _resolve_48_slot_schedule, _resolve_hourly_rates,
    _segment_day, _validate_48_slots, plan_tou_storage_schedule, resolve_storage_controls,
    validate_storage,
)

DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
SUBHOUR_TARGET_TOKEN = 90_000
# Conservative writer ceiling, verified by native consumption; not an asserted native limit.
SUBHOUR_SCALE_LIMIT = 1_000_000
SUBHOUR_TOKEN_LIMIT = 62**3
SUBHOUR_DECIMAL_PLACES = 6
ENABLED, APPARENT, INJECTION = 0x01000000, 0x02000000, 0x04000000

NUMERIC_FIELDS = {
    "soc_min": ("SOCDischDecl", 0, 1),
    "soc_max": ("SOCChDecl", 0, 1),
    "initial_soc": ("BattSoCInit", 0, 1),
    "reserve_soc": ("SOCDischSelf", 0, 1),
    "max_charge_ac_kw": ("PMaxCharge", 0, None),
    "max_discharge_ac_kw": ("PMaxDisch", 0, None),
    "charger_max_efficiency_pct": ("BattRectMaxEffic", 0, 100),
    "charger_euro_efficiency_pct": ("BattRectEuroEffic", 0, 100),
    "battery_inverter_max_efficiency_pct": ("BattInvMaxEffic", 0, 100),
    "battery_inverter_euro_efficiency_pct": ("BattInvEuroEffic", 0, 100),
}
STRATEGIES = {"self_consumption": "SelfConsumption", "weak_grid": "WeakGrid", "peak_shaving": "PeakShaving", "power_shift": "PowerShift"}
CHARGING_STRATEGIES = {
    "pv_available": "PVAvailable", "pv_above_thresh": "PVaboveThresh",
    "pv_to_grid_min": "PVToGridMin", "pv_prod_fraction": "PVProdFraction", "spec_charg_power": "SpecChargPower",
}
DISCHARGING_STRATEGIES = {
    "immediate": "Immediate", "after_sunset": "AfterSunset", "night": "Night",
    "hour_window": "MinMaxHour", "specified_hours": "SpecifiedHours",
}
KNOWN_PAIRS = frozenset({
    ("SelfConsumption", "PVAvailable", "Immediate"), ("WeakGrid", "PVAvailable", "Immediate"),
    ("PeakShaving", "PVToGridMin", "Immediate"), ("PeakShaving", "PVToGridMin", "AfterSunset"), ("PeakShaving", "PVToGridMin", "MinMaxHour"),
    ("PeakShaving", "PVaboveThresh", "Immediate"), ("PeakShaving", "PVaboveThresh", "AfterSunset"), ("PeakShaving", "PVaboveThresh", "MinMaxHour"),
    ("PowerShift", "PVProdFraction", "SpecifiedHours"), ("PowerShift", "PVProdFraction", "Night"), ("PowerShift", "PVProdFraction", "MinMaxHour"),
    ("PowerShift", "SpecChargPower", "SpecifiedHours"), ("PowerShift", "SpecChargPower", "Night"), ("PowerShift", "SpecChargPower", "MinMaxHour"),
    ("PowerShift", "PVToGridMin", "SpecifiedHours"), ("PowerShift", "PVToGridMin", "Night"), ("PowerShift", "PVToGridMin", "MinMaxHour"),
})
STRATEGY_KEYS = ("strategy", "charging_strategy", "discharging_strategy")
CONTROL_UPDATE_KEYS = frozenset({
    "strategy", "charging_strategy", "discharging_strategy", "grid_limit_kw",
    "charging_pv_fraction", "charging_power_kw", "charging_schedule_48",
    "discharging_power_kw", "discharging_schedule_48", "discharge_start_hour", "discharge_end_hour",
})
STORAGE_CHARGING = frozenset({"PVToGridMin", "PVaboveThresh"})
STORAGE_NUMBER = (
    "BattSoCInit", "SOCChDecl", "SOCDischDecl", "SOCDischSelf", "PMaxCharge", "PMaxDisch",
    "BattRectMaxEffic", "BattRectEuroEffic", "BattInvMaxEffic", "BattInvEuroEffic",
)
WINDOW = "MinMaxHour"
_HEX_FLAG = re.compile(r"\$[0-9a-fA-F]{1,8}")



def has_user_load(lines) -> bool:
    """Return True when the variant declares a self-consumption pvLoad object."""
    return any(re.fullmatch(r"\s*PVObject_\w*\s*=\s*pvLoad\s*", line) for line in lines)


def decimal_text(value):
    """Exact positional text of a float's shortest repr: 1e-05 is written 0.00001, never in E notation."""
    return format(Decimal(str(value)), "f")


def encode_subhour_schedule(slots: list[float], *, maximum: float = math.inf) -> str:
    """Encode 48 half-hour values (00:00..23:30) as native PVsyst TParSimulSeries ValSubHour."""
    if not isinstance(slots, list) or len(slots) != 48:
        raise ValueError("Sub-hour daily schedule must contain exactly 48 half-hour values")
    checked = [finite(value, "schedule slot", 0, maximum) for value in slots]
    normalized = [round(value, SUBHOUR_DECIMAL_PLACES) for value in checked]
    for index, (value, rounded) in enumerate(zip(checked, normalized), 1):
        if value > 0 and rounded == 0:
            raise ValueError(f"Sub-hour schedule slot {index} rounds to zero at six decimal places")
    peak = max(normalized)
    if peak == 0:
        return "48+1" + "+0" * 48
    default_scale = min(SUBHOUR_SCALE_LIMIT, max(1, round(SUBHOUR_TARGET_TOKEN / peak)))
    default_tokens = [round(value * default_scale) for value in normalized]
    if max(default_tokens) >= SUBHOUR_TOKEN_LIMIT:
        raise ValueError("Sub-hour schedule value exceeds the native base62 token limit")
    exact_scale = math.lcm(*(Fraction(str(value)).denominator for value in normalized))
    exact_peak = Fraction(str(peak))
    candidates = [default_scale]
    if exact_scale <= SUBHOUR_SCALE_LIMIT and exact_peak * exact_scale < SUBHOUR_TOKEN_LIMIT:
        candidates.append(exact_scale)
    candidates.append(min(SUBHOUR_SCALE_LIMIT, (SUBHOUR_TOKEN_LIMIT - 1) // exact_peak))
    for scale in dict.fromkeys(candidates):
        if scale < 1:
            continue
        tokens = default_tokens if scale == default_scale else [round(value * scale) for value in normalized]
        if max(tokens) < SUBHOUR_TOKEN_LIMIT and all(round(t / scale, SUBHOUR_DECIMAL_PLACES) == v for t, v in zip(tokens, normalized)):
            break
    else:
        scale, tokens = default_scale, default_tokens
        for index, (value, token) in enumerate(zip(normalized, tokens), 1):
            if value > 0 and token == 0:
                raise ValueError(f"Sub-hour schedule slot {index} would encode as zero at the native scale")
    parts = [f"48+{scale}"]
    for raw in tokens:
        if raw == 0:
            parts.append("+0")
        else:
            encoded, current = "", raw
            while current:
                current, rem = divmod(current, 62)
                encoded = DIGITS[rem] + encoded
            parts.append("+" + encoded)
    return "".join(parts)


def decode_subhour_schedule(raw: str) -> list[float]:
    """Decode PVsyst 48-slot TParSimulSeries ValSubHour text back into 48 float values."""
    match = re.fullmatch(r"48\+([0-9]+)((?:[+-][0-9A-Za-z]+){48})", raw.strip())
    if not match:
        raise ValueError("Expected 48-slot ValSubHour schedule with integer scale")
    scale = int(match[1])
    if scale <= 0:
        raise ValueError("ValSubHour scale factor must be positive")
    values = []
    for token in re.findall(r"[+-][0-9A-Za-z]+", match[2]):
        acc = 0
        for ch in token[1:]:
            idx = DIGITS.find(ch)
            if idx < 0:
                raise ValueError(f"Invalid base62 digit in ValSubHour: {ch!r}")
            acc = acc * 62 + idx
        values.append(round((-1 if token[0] == "-" else 1) * acc / scale, SUBHOUR_DECIMAL_PLACES))
    return values


def warn_schedule_quantization(requested, stored, warnings):
    """Report native encoding error relative to the six-decimal schedule input."""
    for key in ("charging_schedule_48", "discharging_schedule_48"):
        if key in requested and key in stored:
            error = max(abs(round(e, SUBHOUR_DECIMAL_PLACES) - a) for e, a in zip(requested[key], stored[key], strict=True))
            if error:
                warnings.append(f"Native encoding approximated {key} (max absolute error {error:.6g})")


def _parse_par_simul_series(lines, bounds) -> dict[str, dict]:
    """Extract named TParSimulSeries blocks directly inside pvGridStorage."""
    found, i = {}, bounds[0] + 1
    while i < bounds[1]:
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*TParSimulSeries", lines[i].strip())
        if not m:
            i += 1
            continue
        prop_name, end, varident, val_sub_hour, step_duration = m[1], None, None, None, None
        for j in range(i + 1, bounds[1]):
            line = lines[j].strip()
            if line == "End of TParSimulSeries":
                end = j
                break
            if line.startswith("Varident="):
                varident = line.split("=", 1)[1].strip()
            elif line.startswith("StepDuration="):
                step_duration = line.split("=", 1)[1].strip()
            elif line.startswith("ValSubHour="):
                val_sub_hour = line.split("=", 1)[1].strip()
        if end is None:
            raise ValueError(f"Unclosed TParSimulSeries block: {prop_name}")
        if step_duration != "1800" or val_sub_hour is None or not varident:
            raise ValueError(f"Unsupported TParSimulSeries payload in {prop_name}")
        found[prop_name] = {"span": (i, end), "varident": varident, "schedule_48": decode_subhour_schedule(val_sub_hour)}
        i = end + 1
    return found


def render_par_simul_series(prop_name: str, varident: str, var_type: str, scalar_key: str,
                            scalar_value: float, slots: list[float], *, maximum: float = math.inf) -> list[str]:
    """Build exact native PVsyst TParSimulSeries lines inside pvGridStorage."""
    encoded = encode_subhour_schedule(slots, maximum=maximum)
    return [
        f"    {scalar_key}={decimal_text(scalar_value)}", f"    {prop_name}=TParSimulSeries",
        "      fVarSimul=TVarSimul", f"        Varident={varident}", "        VarAcc=SubHour",
        f"        VarType={var_type}", "        VarStore=Simul", "        VarModeSS=Aver",
        "        DateBeg=01/01/90 00:00", "        DateEnd=01/01/90 23:30", "        StepDuration=1800",
        f"        ValSubHour={encoded}", "        WRFactor=0.000000", f"      End of VarSimul=vi{varident}",
        "    End of TParSimulSeries",
    ]


def set_grid_export(lines, system, allow_grid_export):
    """Toggle only native TSysteme.IsNoGridInjection (bit27), when declared."""
    if allow_grid_export is None:
        return
    if type(allow_grid_export) is not bool:
        raise ValueError("allow_grid_export must be a strict boolean")
    index, flags = one(direct_fields(lines, system), "Flags")
    if not _HEX_FLAG.fullmatch(flags):
        raise ValueError("Owning system flags must be unambiguous hexadecimal values")
    value = int(flags[1:], 16)
    lines[index] = replace_value(lines[index], f"${(value & ~0x08000000 if allow_grid_export else value | 0x08000000):08X}")


def set_system_grid_limit(lines, system, grid_limit_kw: float) -> float:
    """Update an enabled kW limit's value, or enable a new kW limit at injection."""
    limit = finite(grid_limit_kw, "grid_limit_kw", 0, math.inf, positive=True)
    if (Decimal(str(limit)) * 10) != (Decimal(str(limit)) * 10).to_integral_value():
        raise ValueError("Use 0.1 kW increments, matching native GUI save precision")
    fields = direct_fields(lines, system)
    flag_idx, raw_flags = one(fields, "Flags")
    if not _HEX_FLAG.fullmatch(raw_flags):
        raise ValueError("Owning system flags must be unambiguous hexadecimal values")
    flags = int(raw_flags[1:], 16)
    edits = {"PLimGrid": f"{limit:.1f}"}
    if flags & ENABLED:
        if flags & APPARENT:
            raise ValueError("Native apparent grid limits use kVA and cannot be set with grid_limit_kw")
    else:
        # Keep the legacy injection default: the 8.1.7 PeakShaving fixture does not charge at the inverter limit.
        flags = (flags & ~APPARENT) | ENABLED | INJECTION
        lines[flag_idx] = replace_value(lines[flag_idx], f"${flags:08X}")
        edits["LimGrSeparLoss"] = "False"
    newline = "\r\n" if any("\r\n" in line for line in lines) else "\n"
    insert = []
    for key, val in edits.items():
        existing = one(fields, key, False)
        if existing:
            lines[existing[0]] = replace_value(lines[existing[0]], val)
        else:
            insert.append(f"    {key}={val}{newline}")
    if insert:
        lines[system[1]:system[1]] = insert
    return limit


def _system_grid_limit(fields) -> dict[str, float]:
    raw_flags = one(fields, "Flags")[1]
    if not _HEX_FLAG.fullmatch(raw_flags):
        return {}
    flags = int(raw_flags[1:], 16)
    if not flags & ENABLED or (plim := one(fields, "PLimGrid", False)) is None:
        return {}
    return {("grid_limit_kva" if flags & APPARENT else "grid_limit_kw"): finite(float(Decimal(plim[1])), "PLimGrid", 0, math.inf, positive=True)}


def storage_state(lines, system):
    """Read owning declared storage fields (SelfConsumption, WeakGrid, PeakShaving, PowerShift)."""
    root_end = next((i for i, line in enumerate(lines[1:], 1) if line.strip().startswith("PVObject_")), len(lines) - 1)
    if one(direct_fields(lines, (0, root_end)), "Version")[1] not in NATIVE_TEXT_OR_SEED:
        raise ValueError(f"Grid storage requires a verified {SEED_LABEL} text variant")
    if system is None:
        raise ValueError("One grid pvSystem is required")
    fields = direct_fields(lines, system)
    if one(fields, "SystemType")[1] != "Grid":
        raise ValueError("Grid storage requires SystemType=Grid, not standalone backup")
    flags = one(fields, "Flags")[1]
    if not _HEX_FLAG.fullmatch(flags) or int(flags[1:], 16) & 0x10000040 != 0x10000040:
        raise ValueError("The template must already declare the checked grid-storage/battery enabling bits; dormant fields alone do not configure storage")
    battery = one(fields, "BatteryFile")[1]
    if not battery or any(char in battery for char in ("/", "\\")) or not battery.lower().endswith(".btr"):
        raise ValueError("Existing battery reference must be one plain BTR filename")
    counts = {}
    for key in ("NBattSerie", "NBattParall"):
        raw = one(fields, key)[1]
        if not raw.isdigit() or not 1 <= int(raw) <= 10000:
            raise ValueError("Battery pack counts must be positive bounded integers")
        counts[key] = int(raw)
    records = [block for block in objects("".join(lines)) if block.object_type == "pvGridStorage"]
    if len(records) != 1 or records[0].path != "PVObject_GridStorage" or not records[0].end_line:
        raise ValueError("An existing complete unique pvGridStorage template is required")
    bounds = (records[0].line - 1, records[0].end_line - 1)
    values = direct_fields(lines, bounds)
    if one(values, "Flags")[1] != "$00":
        raise ValueError("Only the checked flat grid storage Flags=$00 form is supported")
    state = {
        "battery_file": battery, "pack_counts": counts, "system_flags": flags,
        "allow_grid_export": not bool(int(flags[1:], 16) & 0x08000000),
        "strategy": one(values, "Strategy")[1], "charging_strategy": one(values, "ChargingStrategy")[1],
        "discharging_strategy": one(values, "DischStrategy")[1], "backend": "pvsyst_native_ac_coupled",
        **_system_grid_limit(fields),
    }
    for name, (key, low, high) in NUMERIC_FIELDS.items():
        try:
            raw = Decimal(one(values, key)[1])
            value = float(raw)
            if not raw.is_finite() or value == 0 and raw != 0:
                raise ValueError("Nonfinite or underflowed storage value")
        except (ValueError, InvalidOperation, OverflowError):
            raise ValueError("Invalid declared storage field: " + key) from None
        state[name] = finite(value, key, low, high if high is not None else float("inf"), positive=name.endswith(("kw", "pct")))
    if state["discharging_strategy"] == WINDOW:
        for name in ("HourBegDisch", "HourEndDisch"):
            raw = one(values, name)[1]
            if not re.fullmatch(r"[0-9]+", raw) or not 0 <= int(raw) <= 23:
                raise ValueError(name + " must be a native hour in 0..23")
            state[name] = int(raw)
        if state["HourBegDisch"] == state["HourEndDisch"]:
            raise ValueError("Native discharge window endpoints must differ")

    series = _parse_par_simul_series(lines, bounds)
    if state["strategy"] == "PowerShift":
        chg, dis = state["charging_strategy"], state["discharging_strategy"]
        if chg == "PVProdFraction":
            state["charging_pv_fraction"] = finite(float(Decimal(one(values, "ChargingPVFrac")[1])), "ChargingPVFrac", 0, 1, positive=True)
            if "ChargingPVFracParSim" in series:
                state["charging_schedule_48"] = series["ChargingPVFracParSim"]["schedule_48"]
        elif chg in ("SpecChargPower", "PVToGridMin"):
            state["charging_power_kw"] = finite(float(Decimal(one(values, "ChargingPower")[1])), "ChargingPower", 0, math.inf, positive=(chg == "SpecChargPower"))
            if "ChargingPowerParSim" in series:
                state["charging_schedule_48"] = series["ChargingPowerParSim"]["schedule_48"]
        if dis in ("SpecifiedHours", "Night", WINDOW):
            state["discharging_power_kw"] = finite(float(Decimal(one(values, "DischargingPower")[1])), "DischargingPower", 0, math.inf, positive=True)
            if dis == "SpecifiedHours" and "DischargingPowerParSim" in series:
                state["discharging_schedule_48"] = series["DischargingPowerParSim"]["schedule_48"]
    return state, bounds, values


def render_grid_storage_block(state: dict, unavail_lines: list[str] | None = None) -> list[str]:
    """Render a complete flat/TParSimulSeries pvGridStorage block in PVsyst 8.1.7 order."""
    lines = [
        "  PVObject_GridStorage=pvGridStorage", "    Flags=$00",
        "    Strategy=" + state["strategy"], "    ChargingStrategy=" + state["charging_strategy"],
        "    DischStrategy=" + state["discharging_strategy"],
    ]
    if state["strategy"] == "PowerShift":
        if state["charging_strategy"] == "PVProdFraction":
            lines.extend(render_par_simul_series("ChargingPVFracParSim", "FPVChMx", "Factor", "ChargingPVFrac", state["charging_pv_fraction"], state["charging_schedule_48"], maximum=1.0))
        else:
            lines.extend(render_par_simul_series("ChargingPowerParSim", "EChgMax", "Power", "ChargingPower", state["charging_power_kw"], state["charging_schedule_48"]))
        if state["discharging_strategy"] == "SpecifiedHours":
            lines.extend(render_par_simul_series("DischargingPowerParSim", "EDisMax", "Power", "DischargingPower", state["discharging_power_kw"], state["discharging_schedule_48"]))
        else:
            lines.append(f"    DischargingPower={decimal_text(state['discharging_power_kw'])}")
    if state["discharging_strategy"] == WINDOW:
        lines.extend([f"    HourBegDisch={state['HourBegDisch']}", f"    HourEndDisch={state['HourEndDisch']}"])
    lines.extend("    " + key + "=" + decimal_text(state[name]) for name, (key, _, _) in NUMERIC_FIELDS.items())
    if unavail_lines:
        lines.extend(unavail_lines)
    lines.append("  End of PVObject pvGridStorage")
    return lines


def grid_storage_state(lines, system):
    """Expose stored native scalars & schedules, without asserting availability or native consumption."""
    if not any(re.fullmatch(r"\s*PVObject_\w*\s*=\s*pvGridStorage\s*", line) for line in lines):
        return None
    try:
        state, _, _ = storage_state(lines, system)
        validate_storage(state, allow_weak=True, preserved=state)
        return dict(state, mode="stored")
    except (ValueError, KeyError, TypeError, StopIteration) as exc:
        return {"mode": "unsupported", "issues": [str(exc)]}


def create_grid_storage_variant(store, *, project, source_variant, new_variant, updates, dry_run=True,
                                availability=None, allow_grid_export=None):
    """Create a new variant updating scalar, strategy, schedule, grid limit, or export controls on AC storage."""
    allowed_keys = set(NUMERIC_FIELDS) | CONTROL_UPDATE_KEYS | {"coupling"}

    def preflight():
        if not isinstance(updates, dict):
            raise ValueError("Supply strict storage updates or explicit grid export control and boolean dry_run")
        coupling = updates.get("coupling")
        if coupling is not None and coupling != "ac_coupled":
            raise ValueError("PVsyst 8.1.7 only implements Common AC Bus grid storage (pvGridStorage); DC-coupled hybrid battery ports and DC clipping recovery are unsupported (use equivalent AC charger/inverter efficiencies with coupling='ac_coupled')")
        clean = {k: v for k, v in updates.items() if k != "coupling"}
        if (not clean and allow_grid_export is None) or (set(updates) - allowed_keys):
            raise ValueError("Supply strict storage updates or explicit grid export control and boolean dry_run" if not clean and allow_grid_export is None else "Unknown storage update fields")

    def build(*, text, lines, result, **_):
        _, system = store._sections(lines)
        before, bounds, fields = storage_state(lines, system)
        validate_storage(before, allow_weak=True, preserved=before)
        newline = "\r\n" if "\r\n" in text else "\n"
        scalar_edits, merged_state = {}, dict(before)
        clean_updates = {k: v for k, v in updates.items() if k != "coupling"}
        for name, value in clean_updates.items():
            if name in NUMERIC_FIELDS:
                key, low, high = NUMERIC_FIELDS[name]
                num = finite(value, name, low, high if high is not None else float("inf"), positive=name.endswith(("kw", "pct")))
                scalar_edits[key] = decimal_text(num)
                merged_state[name] = num

        structural = bool(CONTROL_UPDATE_KEYS & set(clean_updates))
        if clean_updates.get("strategy") == "peak_shaving" and has_user_load(lines):
            raise ValueError(PEAK_SHAVING_LOAD_ERROR)
        if not structural:
            for key, value in scalar_edits.items():
                lines[one(fields, key)[0]] = replace_value(lines[one(fields, key)[0]], value)
            set_grid_export(lines, system, allow_grid_export)
            after, _, _ = storage_state(lines, system)
            weak = after["strategy"] == "WeakGrid"
            validate_storage(after, allow_weak=availability is not None, preserved=before)
        else:
            controls = resolve_storage_controls(clean_updates, base=before)
            merged_state.update(controls)
            if "grid_limit_kw" in clean_updates:
                set_system_grid_limit(lines, system, controls["grid_limit_kw"])
                _, system = store._sections(lines)
            set_grid_export(lines, system, allow_grid_export)
            weak = merged_state["strategy"] == "WeakGrid"
            validate_storage(merged_state, allow_weak=weak and availability is not None)
            _, bounds, _ = storage_state(lines, store._sections(lines)[1])
            local_unavail = []
            if weak:
                in_unavail = False
                for line in lines[bounds[0]:bounds[1] + 1]:
                    s = line.strip()
                    if s == "PVObject_GridUnavail=pvUnavail":
                        in_unavail = True
                    if in_unavail:
                        local_unavail.append(line.rstrip("\r\n"))
                    if s == "End of PVObject pvUnavail":
                        in_unavail = False
            lines[bounds[0]:bounds[1] + 1] = [row + newline for row in render_grid_storage_block(merged_state, local_unavail)]
            after, bounds, _ = storage_state(lines, store._sections(lines)[1])
            validate_storage(after, allow_weak=weak and availability is not None)

        if after["strategy"] == "PeakShaving" and has_user_load(lines):
            raise ValueError(PEAK_SHAVING_LOAD_ERROR)
        from pvsyst_auto.native.builtin_btr import lookup_builtin_btr, parse_btr_electrical
        btr_info = None
        for b_lib in ("workspace", "builtin"):
            if b_lib == "builtin" and getattr(store.components, "builtin", None) is None:
                continue
            try:
                bp = store.components._path("BTR", after["battery_file"], b_lib)
                if bp.is_file():
                    btr_info = parse_btr_electrical(store.components._read(bp))
                    break
            except (ValueError, OSError):
                continue
        if btr_info is None:
            btr_info = lookup_builtin_btr(after["battery_file"])
        check_battery_power_limits(
            btr_info, battery_name=after["battery_file"],
            series_count=after["pack_counts"]["NBattSerie"], parallel_count=after["pack_counts"]["NBattParall"],
            max_charge_ac_kw=after.get("max_charge_ac_kw"), max_discharge_ac_kw=after.get("max_discharge_ac_kw"),
        )
        if (availability is not None) != weak:
            raise ValueError("Supply a fresh complete availability declaration exactly when configuring WeakGrid")

        strip_result_cache(lines)
        _, bounds, _ = storage_state(lines, store._sections(lines)[1])
        candidate_text = "".join(lines)
        if weak:
            first_child = next(i for i, line in enumerate(lines[1:], 1) if line.strip().startswith("PVObject_"))
            root_flags = one(direct_fields(lines, (0, first_child)), "Flags")[1]
            if not _HEX_FLAG.fullmatch(root_flags) or not int(root_flags[1:], 16) & 0x80000:
                raise ValueError("WeakGrid requires an already enabled native self-consumption load")
            profile, metadata = native_availability(store.workspace, availability, newline)
            load_starts = [i for i, line in enumerate(lines) if line.strip() == "PVObject_UserNeeds=pvLoad"]
            load_ends = [i for i, line in enumerate(lines) if line.strip() == "End of PVObject pvLoad"]
            if len(load_starts) != 1 or len(load_ends) != 1 or load_starts[0] >= load_ends[0]:
                raise ValueError("WeakGrid requires one complete native load snapshot")
            load_lines = lines[load_starts[0]:load_ends[0]]
            year = metadata["year"] % 100
            if (sum(line.strip() == f"DateBeg=01/01/{year:02d} 00:00" for line in load_lines) != 1
                    or sum(line.strip() == f"DateEnd=31/12/{year:02d} 23:00" for line in load_lines) != 1):
                raise ValueError("Availability must match the complete owning load snapshot year")
            local = "".join(lines[bounds[0]:bounds[1] + 1])
            starts = list(re.finditer(r"(?m)^[ \t]*PVObject_GridUnavail=pvUnavail[ \t]*\r?$", local))
            ends = list(re.finditer(r"(?m)^[ \t]*End of PVObject pvUnavail[ \t]*\r?$", local))
            if len(starts) > 1 or len(ends) > 1 or bool(starts) != bool(ends):
                raise ValueError("Ambiguous owning grid availability object")
            if starts:
                if starts[0].start() >= ends[0].end():
                    raise ValueError("Unmatched grid availability object")
                local = local[:starts[0].start()] + profile + local[ends[0].end() + local.startswith("\n", ends[0].end()):]
            else:
                line_start = local.rfind("\n", 0, local.rindex("End of PVObject pvGridStorage")) + 1
                local = local[:line_start] + profile + local[line_start:]
            candidate_text = "".join(lines[:bounds[0]]) + local + "".join(lines[bounds[1] + 1:])
            result["grid_availability"] = metadata

        def verify(checked, _, res):
            verified, _, _ = storage_state(checked, store._sections(checked)[1])
            validate_storage(verified, allow_weak=availability is not None, preserved=before if not structural else None)
            if verified != after:
                raise ValueError("Candidate did not retain the declared storage state")
            if structural:
                warn_schedule_quantization(merged_state, verified, res["warnings"])
            res.update(before=before, after=after)

        return {"candidate_text": candidate_text, "verify": verify}

    return run_new_variant_transaction(
        store, project=project, source_variant=source_variant, new_variant=new_variant, dry_run=dry_run,
        bom_display_target=new_variant, preflight=preflight, build=build,
        exists_prefix="Choose a new grid storage variant: ", source_changed_error="Storage template changed before creation",
        write_failure_warning="New variant may be a partial artifact; inspect the disclosed path. Original template is preserved.",
        extra_exceptions=(csv.Error, InvalidOperation), include_bom_added=False, uppercase_variant=False,
    )


def peak_shaving_state(lines):
    """Inspect the PeakShaving discharge state directly from pvGridStorage without throwing."""
    owner = [i for i, line in enumerate(lines)
             if (match := ASSIGNMENT.fullmatch(line.rstrip("\r\n"))) and (match[2], match[4]) == ("PVObject_GridStorage", "pvGridStorage")]
    if not owner:
        return {"mode": None, "reason": "no pvGridStorage section"}
    if len(owner) != 1:
        return {"mode": None, "issue": "Requires exactly one pvGridStorage record"}
    end = next((i for i in range(owner[0] + 1, len(lines)) if lines[i].strip() == "End of PVObject pvGridStorage"), None)
    if end is None:
        return {"mode": None, "issue": "pvGridStorage is not closed"}
    try:
        owned = direct_fields(lines, (owner[0], end))
    except ValueError as exc:
        return {"mode": None, "issue": str(exc)}
    for key, entries in owned.items():
        if len(entries) != 1:
            return {"mode": None, "issue": f"Duplicate {key} in pvGridStorage"}
    fields = {key: entries[0][1] for key, entries in owned.items()}
    if "Strategy" not in fields:
        return {"mode": None, "issue": "pvGridStorage carries no Strategy"}
    if fields["Strategy"] != "PeakShaving":
        return {"mode": "other", "strategy": fields["Strategy"], "reason": "the stored strategy is not peak shaving"}
    if fields.get("ChargingStrategy") not in STORAGE_CHARGING:
        return {"mode": "other", "charging_strategy": fields.get("ChargingStrategy"), "reason": "unsupported peak shaving charging strategy"}
    expected = {"Flags", "Strategy", "ChargingStrategy", "DischStrategy"} | set(STORAGE_NUMBER)
    strategy = fields.get("DischStrategy")
    if strategy == WINDOW:
        expected |= {"HourBegDisch", "HourEndDisch"}
    if set(fields) != expected:
        return {"mode": None, "issue": "pvGridStorage fields do not match the recorded native shape"}
    discharge_map = {
        "AfterSunset": {"mode": "after_sunset"},
        "Immediate": {"mode": "immediate"},
        WINDOW: {"mode": "hour_window", "start_hour": fields.get("HourBegDisch"), "end_hour": fields.get("HourEndDisch")},
    }
    if strategy not in discharge_map:
        return {"mode": "other", "discharge_strategy": strategy, "reason": "unrecorded discharge strategy"}
    return {"mode": "configured", "discharge": discharge_map[strategy], "charging_strategy": fields["ChargingStrategy"],
            "values": {key: fields[key] for key in sorted(expected)}}

