"""Native inverter temperature, auxiliary, power factor, and grid control edits."""
from __future__ import annotations
import re
from decimal import Decimal
from pvsyst_auto.pvobject import ASSIGNMENT, finite, has_object, one, read_flat_grid_system, replace_value
from pvsyst_auto.energy.storage import APPARENT, ENABLED, INJECTION
from pvsyst_auto.native.load_records import grid_limit_state, replace_grid_limit

_HEX_FLAG = re.compile(r"\$[0-9a-fA-F]{1,8}")

# --- Shared system-block helper ---

def _apply_system_fields(lines, system, fields, new_flags: str | None, remove_keys, new_rows, read_fn, after, err_msg: str):
    """Replace Flags and owned fields inside a flat pvSystem block and verify the readback matches."""
    candidate = list(lines)
    if new_flags is not None:
        idx = one(fields, "Flags")[0]
        candidate[idx] = replace_value(candidate[idx], new_flags)
    remove = {row[0] for key in remove_keys for row in fields.get(key, [])}
    body = [candidate[i] for i in range(system[0] + 1, system[1]) if i not in remove]
    body.extend(new_rows)
    candidate[system[0] + 1:system[1]] = body
    if read_fn(candidate, (system[0], system[0] + len(body) + 1)) != after:
        raise ValueError(err_msg)
    lines[:] = candidate


def _system_eol_indent(lines, system):
    line = lines[system[0]]
    return ("\r\n" if line.endswith("\r\n") else "\n"), line[:len(line) - len(line.lstrip())] + "  "


def _step_limit(value, label, scale: int, minimum: float, maximum: float, step_err: str):
    num = finite(value, label, minimum=minimum, maximum=maximum)
    scaled = Decimal(str(num)) * scale
    if scaled != scaled.to_integral_value():
        raise ValueError(step_err)
    return num


def _native_parse(fn, raw, label: str, err: str | None = None):
    try:
        return fn(float(raw), label)
    except (ValueError, OverflowError):
        raise ValueError(err or f"Require a finite native {label}") from None


# --- Inverter temperature ---

_TEMP_FIELDS = ("TempShift", "TempFixed")
_TEMP_KNOWN = {"Comment", "Flags", "SystemType", *_TEMP_FIELDS}
_TEMP_FLAGS = {"ambient": "$00", "offset": "$4000", "fixed": "$8000"}


def _temp_limit(value, label):
    return _step_limit(value, label, 10, -100, 100, f"{label} must use 0.1 degree increments")


def _read_inverter_temp(lines, system):
    fields, index, flags = read_flat_grid_system(
        lines, system, feature_label="Inverter temperature editing", owned_fields=_TEMP_KNOWN,
        load_storage_error="Inverter temperature editing currently verifies PV-only variants",
        unknown_field_error="PF, grid limits or other system fields require separate review",
        hex_flag_error="Require native hexadecimal system Flags",
    )
    if flags & ~0xC000 or flags == 0xC000:
        raise ValueError("Require ambient, offset-only or fixed-only native system Flags")
    present = [one(fields, key, False) for key in _TEMP_FIELDS]
    if not flags:
        if any(entry is not None for entry in present):
            raise ValueError("An ambient system must not carry temperature fields")
        state = {"mode": "ambient", "offset_c": None, "fixed_c": None}
    else:
        if any(entry is None for entry in present):
            raise ValueError("A controlled system requires both temperature fields")
        vals = [_native_parse(_temp_limit, entry[1], key) for key, entry in zip(_TEMP_FIELDS, present)]
        state = {"mode": "offset" if flags == 0x4000 else "fixed", "offset_c": vals[0], "fixed_c": vals[1]}
    return fields, index, flags, state


def inverter_temperature_state(lines, system):
    try:
        return _read_inverter_temp(lines, system)[3]
    except ValueError as exc:
        return {"mode": None, "issue": str(exc)}


def replace_inverter_temperature(lines, system, updates):
    if not isinstance(updates, dict) or updates.get("mode") not in _TEMP_FLAGS:
        raise ValueError("Require inverter temperature mode ambient, offset or fixed")
    mode = updates["mode"]
    if set(updates) != ({"mode"} if mode == "ambient" else {"mode", "offset_c", "fixed_c"}):
        raise ValueError("Offset and fixed modes require explicit offset_c and fixed_c; ambient accepts no values")
    vals = [0.0, 0.0] if mode == "ambient" else [_temp_limit(updates["offset_c"], "offset_c"), _temp_limit(updates["fixed_c"], "fixed_c")]
    fields, _, _, before = _read_inverter_temp(lines, system)
    after = {"mode": mode, "offset_c": None if mode == "ambient" else vals[0], "fixed_c": None if mode == "ambient" else vals[1]}
    if after != before:
        eol, indent = _system_eol_indent(lines, system)
        rows = [] if mode == "ambient" else [f"{indent}{k}={Decimal(str(v)):.1f}{eol}" for k, v in zip(_TEMP_FIELDS, vals)]
        _apply_system_fields(lines, system, fields, _TEMP_FLAGS[mode], _TEMP_FIELDS, rows,
                             lambda c, s: _read_inverter_temp(c, s)[3], after, "Candidate inverter temperature state differs from the request")
    return {"before": before, "after": after}


# --- Power factor ---

_PF_FIELDS = ("TanPhi", "TanPhiM")
_PF_KNOWN = {"Comment", "Flags", "SystemType", *_PF_FIELDS}
_PF_BITS = {"constant": 0x00100000, "monthly": 0x00300000}
_PNOM_BITS = {"native": 0, "apparent": 0x00400000, "active": 0x00800000}


def _tan(value, label):
    return _step_limit(value, label, 1000, -1, 1, f"{label} must use 0.001 increments")


def _read_pf(lines, system):
    fields, index, flags = read_flat_grid_system(
        lines, system, feature_label="Power factor editing", owned_fields=_PF_KNOWN,
        load_storage_error="Power factor editing currently verifies PV-only variants",
        unknown_field_error="Storage, load, temperature, grid-limit or other system fields require separate review",
        hex_flag_error="Require native hexadecimal system Flags", exclusive_system_fields=_PF_FIELDS,
    )
    if flags & ~0x00F00000:
        raise ValueError("Only the PF and PNom bits are verified; other system bits require separate review")
    if flags & 0x00200000 and not flags & 0x00100000:
        raise ValueError("A monthly profile requires the constant PF bit as well")
    if flags & 0x00400000 and flags & 0x00800000:
        raise ValueError("Active and apparent PNom limits are mutually exclusive")
    present = [one(fields, key, False) for key in _PF_FIELDS]
    tan = monthly = None
    if not flags & 0x00100000:
        if any(entry is not None for entry in present):
            raise ValueError("A disabled power factor must not carry TanPhi fields")
        mode = "none"
    elif flags & 0x00200000:
        if present[0] is not None or present[1] is None:
            raise ValueError("A monthly profile requires exactly TanPhiM")
        monthly = [_native_parse(_tan, v, "TanPhiM") for v in present[1][1].removesuffix(",").split(",")]
        if len(monthly) != 12:
            raise ValueError("A monthly profile requires twelve TanPhiM values")
        mode = "monthly"
    else:
        if present[1] is not None or present[0] is None:
            raise ValueError("A constant profile requires exactly TanPhi")
        tan, mode = _native_parse(_tan, present[0][1], "TanPhi"), "constant"
    pnom = "apparent" if flags & 0x00400000 else "active" if flags & 0x00800000 else "native"
    if mode == "none" and pnom != "native":
        raise ValueError("A disabled power factor requires pnom_limit native")
    return fields, index, {"mode": mode, "tan_phi": tan, "monthly_tan_phi": monthly, "pnom_limit": pnom}


def power_factor_state(lines, system):
    """Semantic power-factor state; unsupported layouts report mode None and an issue."""
    try:
        return _read_pf(lines, system)[2]
    except ValueError as exc:
        return {"mode": None, "issue": str(exc)}


def replace_power_factor(lines, system, updates):
    """Write the verified native power-factor tags in place. Signed values are passed through."""
    if not isinstance(updates, dict) or updates.get("mode") not in ("none", "constant", "monthly"):
        raise ValueError("Require power factor mode none, constant or monthly")
    mode, pnom = updates["mode"], updates.get("pnom_limit")
    if not isinstance(pnom, str) or pnom not in _PNOM_BITS:
        raise ValueError("Require pnom_limit native, active or apparent")
    extra = {"tan_phi"} if mode == "constant" else {"monthly_tan_phi"} if mode == "monthly" else set()
    if set(updates) != {"mode", "pnom_limit"} | extra:
        raise ValueError("Provide only the values required by the chosen power factor mode")
    if mode == "none" and pnom != "native":
        raise ValueError("A disabled power factor requires pnom_limit native")
    tan = monthly = None
    if mode == "constant":
        tan = _tan(updates["tan_phi"], "tan_phi")
    elif mode == "monthly":
        supplied = updates["monthly_tan_phi"]
        if not isinstance(supplied, list) or len(supplied) != 12:
            raise ValueError("Monthly power factor requires twelve monthly_tan_phi values")
        monthly = [_tan(v, "monthly_tan_phi") for v in supplied]
    fields, _, before = _read_pf(lines, system)
    after = {"mode": mode, "tan_phi": tan, "monthly_tan_phi": monthly, "pnom_limit": pnom}
    if after != before:
        flags = "$00" if mode == "none" else "$%08X" % (_PF_BITS[mode] | _PNOM_BITS[pnom])
        eol, indent = _system_eol_indent(lines, system)
        rows = ([f"{indent}TanPhi={Decimal(str(tan)):.3f}{eol}"] if mode == "constant" else
                [f"{indent}TanPhiM={','.join(f'{Decimal(str(v)):.3f}' for v in monthly)},{eol}"] if mode == "monthly" else [])
        _apply_system_fields(lines, system, fields, flags, _PF_FIELDS, rows,
                             lambda c, s: _read_pf(c, s)[2], after, "Candidate power factor state differs from the request")
    return {"before": before, "after": after}


# --- Auxiliaries ---

_AUX_POWER_FIELDS = ("AuxPower_Const", "AuxPower_Night")
_AUX_PROFILE_FIELDS = ("AuxPower_CThresh", "AuxPower_Pout", "AuxPower_PThresh")
_AUX_OWNED = _AUX_POWER_FIELDS + _AUX_PROFILE_FIELDS
_AUX_STEPS = {"operating_kw": 100, "night_kw": 100, "operating_threshold_kw": 10,
              "proportional_w_per_kw": 10, "proportional_threshold_kw": 10}


def _coupled_p50(lines):
    return any(line.strip().startswith("P50_P90=") for line in lines)


def _profile_family(values):
    """Accept only the two verified native profile families, both with zero night power."""
    if values["night_kw"]:
        return None
    const, cthresh = values["operating_kw"], values["operating_threshold_kw"]
    pout, pthresh = values["proportional_w_per_kw"], values["proportional_threshold_kw"]
    if const > 0 and cthresh > 0 and not pout and not pthresh:
        return "constant"
    if not const and not cthresh and pout > 0 and pthresh >= 0:
        return "proportional"
    return None


def _read_aux(lines, system):
    fields, index, flags = read_flat_grid_system(
        lines, system, feature_label="Auxiliary editing", owned_fields=_AUX_OWNED,
        load_storage_error="Auxiliary editing currently verifies PV-only variants",
        unknown_field_error="PF, grid limits, coupled auxiliary or other system fields require separate review",
        hex_flag_error="Require verified auxiliary-only native system Flags", exclusive_system_fields=_AUX_OWNED,
    )
    if flags & ~0x00040000:
        raise ValueError("Require verified auxiliary-only native system Flags")
    native = {}
    for key in _AUX_OWNED:
        entry = one(fields, key, False)
        try:
            native[key] = finite(float(entry[1]), key) if entry else 0.0
        except (ValueError, OverflowError):
            raise ValueError(f"Require finite nonnegative native value for {key}") from None
    if not flags and any(key in fields for key in _AUX_OWNED):
        raise ValueError("Unverified inactive auxiliary cache; resave a native control first")
    operating, night = round(native["AuxPower_Const"] / 1000, 10), round(native["AuxPower_Night"] / 1000, 10)
    if any(key in fields for key in _AUX_PROFILE_FIELDS):
        state = {"mode": "profile", "operating_kw": operating, "night_kw": night,
                 "operating_threshold_kw": native["AuxPower_CThresh"],
                 "proportional_w_per_kw": native["AuxPower_Pout"], "proportional_threshold_kw": native["AuxPower_PThresh"]}
        if _profile_family(state) is None:
            raise ValueError("Profile auxiliary state is not one of the verified native families")
        if _coupled_p50(lines):
            raise ValueError("Coupled P50 parameter block with profile auxiliary fields requires separate review")
        return fields, index, flags, state
    return fields, index, flags, {"mode": "constant" if flags else "none", "operating_kw": operating, "night_kw": night}


def auxiliary_state(lines, system):
    try:
        return _read_aux(lines, system)[3]
    except ValueError as exc:
        return {"mode": None, "issue": str(exc)}


def replace_auxiliaries(lines, system, updates):
    if not isinstance(updates, dict) or updates.get("mode") not in ("none", "constant", "profile"):
        raise ValueError("Require auxiliary mode none, constant or profile")
    mode = updates["mode"]
    required = {"mode", *_AUX_STEPS} if mode == "profile" else ({"mode", "operating_kw", "night_kw"} if mode == "constant" else {"mode"})
    if set(updates) != required:
        raise ValueError("Profile mode requires all five explicit values; constant requires operating_kw and night_kw; none accepts no powers")
    values = {}
    for key, step in _AUX_STEPS.items():
        if key not in updates:
            values[key] = 0.0
            continue
        number = finite(updates[key], f"auxiliary {key}")
        if key in ("operating_kw", "night_kw"):
            finite(float(number) * 1000, f"native auxiliary watts for {key}")
        scaled = Decimal(str(number)) * step
        if scaled != scaled.to_integral_value():
            raise ValueError(f"Use {'0.01 kW' if step == 100 else '0.1 native unit'} increments for auxiliary {key}")
        values[key] = number
    if mode == "profile":
        if not any(values[key] for key in _AUX_STEPS):
            raise ValueError("Profile mode requires at least one non-zero threshold or proportional value; an all-zero profile must use constant mode")
        if _profile_family(values) is None:
            raise ValueError("Profile mode accepts only the verified native families: constant with threshold, or proportional")
        if _coupled_p50(lines):
            raise ValueError("Refusing profile auxiliary edit on a variant with a coupled P50 parameter block")
    fields, _, flags, before = _read_aux(lines, system)
    enabled = mode != "none"
    if mode == "profile":
        after = {"mode": "profile", **{k: values[k] for k in _AUX_STEPS}}
    else:
        after = {"mode": mode, "operating_kw": values["operating_kw"] if enabled else 0.0, "night_kw": values["night_kw"] if enabled else 0.0}
    if after != before:
        eol, indent = _system_eol_indent(lines, system)
        write = [("AuxPower_Const", Decimal(str(values["operating_kw"])) * 1000),
                 ("AuxPower_Night", Decimal(str(values["night_kw"])) * 1000)]
        if mode == "profile":
            write += [("AuxPower_CThresh", Decimal(str(values["operating_threshold_kw"]))),
                      ("AuxPower_Pout", Decimal(str(values["proportional_w_per_kw"]))),
                      ("AuxPower_PThresh", Decimal(str(values["proportional_threshold_kw"])))]
        rows = [f"{indent}{key}={val:.3f}{eol}" for key, val in write if val != 0]
        new_flags = ("$00040000" if enabled else "$00") if bool(flags) != enabled else None
        _apply_system_fields(
            lines, system, fields, new_flags, _AUX_OWNED, rows,
            lambda c, s: _read_aux(c, s)[3], after, "Candidate auxiliary state differs from the request",
        )
    return {"before": before, "after": after}


# --- Combined PF + grid limit ---

_PWR_COMMON = ("Comment", "Flags", "SystemType")
_PWR_PF_OWN = ("TanPhi", "TanPhiM")
_PWR_GRID_OWN = ("PLimGrid", "LimGrSeparLoss")
_PWR_ORDER = (*_PWR_PF_OWN, *_PWR_GRID_OWN)
_PWR_PF_BITS = 0x00F00000
_PWR_PF_MODE_BITS = {"none": 0x00000000, "constant": 0x00100000, "monthly": 0x00300000}
_PWR_LEGAL = frozenset((
    0x00000000, 0x00100000, 0x00300000, 0x00500000, 0x00900000, 0x01000000, 0x04000000, 0x05000000,
    0x06000000, 0x06100000, 0x05100000, 0x07100000, 0x05300000, 0x07300000, 0x01100000,
    0x03100000, 0x05900000, 0x07900000, 0x05500000, 0x07500000, 0x00B00000, 0x00700000, 0x05B00000, 0x05700000,
))


def _pwr_owning(lines, system):
    if not isinstance(system, tuple) or len(system) != 2:
        raise ValueError("Require one owning native pvSystem")
    if any(line.strip().startswith("PVObject_") or line.strip() == "EndTags" for line in lines[system[0] + 1:system[1]]):
        raise ValueError("Require a flat native grid system")
    if has_object(lines, "pvLoad", "pvGridStorage"):
        raise ValueError("Load or storage coupling is outside this scope")
    if any(line.strip() == "P50_P90=TP50_P90" for line in lines):
        raise ValueError("P50 parameter coupling is outside this scope")
    fields = {}
    for i in range(system[0] + 1, system[1]):
        match = ASSIGNMENT.fullmatch(lines[i].rstrip("\r\n"))
        if match is None or match[2] in fields:
            raise ValueError("Unknown or duplicate line inside the owning system")
        fields[match[2]] = (i, match[4])
    if set(fields) - set(_PWR_COMMON) - set(_PWR_ORDER):
        raise ValueError("Unknown owning system fields require separate review")
    for key in ("Flags", "SystemType"):
        if key not in fields:
            raise ValueError(f"Require one owning {key}")
    if fields["SystemType"][1] != "Grid":
        raise ValueError("Require SystemType=Grid")
    totals = dict.fromkeys(_PWR_ORDER, 0)
    for line in lines:
        match = ASSIGNMENT.fullmatch(line.rstrip("\r\n"))
        if match is not None and match[2] in totals:
            totals[match[2]] += 1
    for key, total in totals.items():
        if total != (1 if key in fields else 0):
            raise ValueError(f"Require {key} only in the owning system")
    raw = fields["Flags"][1]
    if not _HEX_FLAG.fullmatch(raw):
        raise ValueError("Require hexadecimal owning Flags")
    flags = int(raw[1:], 16)
    if flags not in _PWR_LEGAL:
        raise ValueError("Unverified native flag family for a combined control")
    if not flags & ENABLED and any(key in fields for key in _PWR_GRID_OWN):
        raise ValueError("A disabled grid limit must not carry PLimGrid or LimGrSeparLoss")
    return fields, flags


def _masked_view(lines, system, keep, own):
    view, delta = list(lines), 0
    for i in range(system[0] + 1, system[1]):
        match = ASSIGNMENT.fullmatch(lines[i].rstrip("\r\n"))
        key = match[2]
        if key == "Flags":
            masked = int(match[4][1:], 16) & keep
            view[i] = replace_value(lines[i], "$%08X" % masked if masked else "$00")
        elif key not in _PWR_COMMON and key not in own:
            view[i] = None
            delta -= 1
    return [line for line in view if line is not None], (system[0], system[1] + delta)


def _own_lines(view):
    own = {}
    for line in view:
        match = ASSIGNMENT.fullmatch(line.rstrip("\r\n"))
        if match and match[2] in _PWR_ORDER:
            own[match[2]] = match[4]
    return own


def _coupling(power_factor, grid):
    mode, pnom = power_factor["mode"], power_factor["pnom_limit"]
    if grid["mode"] != "constant":
        return
    strict = mode == "constant" and pnom == "native"
    separate, point = grid["separate_loss"], grid["point"]
    if mode == "none" and pnom == "native" and grid["quantity"] == "active" and point == "inverter":
        return
    if not separate and not (strict and point == "injection"):
        raise ValueError("A limit without separate loss is verified only for injection with native constant PF")
    if point == "inverter" and not (strict and separate):
        raise ValueError("An inverter-point limit requires constant PF, native PNom and separate loss")
    if mode == "monthly" and not (point == "injection" and separate):
        raise ValueError("Monthly PF is verified only with an injection-point limit and separate loss")
    if pnom != "native" and not (point == "injection" and separate):
        raise ValueError("A Legacy PNom limit is verified only with injection and separate loss")
    if mode == "none" and not (grid["quantity"] == "active" and point == "injection" and separate):
        raise ValueError("A limit without PF is verified only for active injection with separate loss")


def _pwr_parts(lines, system):
    _, flags = _pwr_owning(lines, system)
    pf_view, pf_bounds = _masked_view(lines, system, _PWR_PF_BITS, _PWR_PF_OWN)
    grid_view, grid_bounds = _masked_view(lines, system, ENABLED | INJECTION, _PWR_GRID_OWN)
    pf = power_factor_state(pf_view, pf_bounds)
    raw_grid = grid_limit_state(grid_view, grid_bounds)
    grid = raw_grid if raw_grid.get("mode") is None else {
        "mode": raw_grid["mode"], "limit": raw_grid["limit_kw"],
        "quantity": "apparent" if flags & APPARENT else "active",
        "point": raw_grid["point"], "separate_loss": raw_grid["separate_loss"],
    }
    if pf.get("mode") is None or grid.get("mode") is None:
        raise ValueError(pf.get("issue") or grid.get("issue"))
    if grid["mode"] == "constant" and type(grid["separate_loss"]) is not bool:
        raise ValueError("An enabled limit requires explicit native LimGrSeparLoss")
    _coupling(pf, grid)
    return pf, grid, pf_view, pf_bounds, grid_view, grid_bounds


def power_controls_state(lines, system):
    """Semantic state of both controls; unusable input reports mode None plus an issue."""
    if not isinstance(system, tuple) or len(system) != 2:
        return {"mode": None, "issue": "Require one owning native pvSystem"}
    try:
        pf, grid, *_ = _pwr_parts(lines, system)
    except ValueError as exc:
        return {"mode": None, "issue": str(exc)}
    if pf.get("mode") is None or grid.get("mode") is None:
        return {"mode": None, "issue": pf.get("issue") or grid.get("issue")}
    return {"mode": "configured", "power_factor": pf, "grid_limit": grid}


def replace_power_controls(lines, system, updates):
    """Validate everything first, then rewrite the single owning system once, in place."""
    if not isinstance(updates, dict) or set(updates) != {"power_factor", "grid_limit"}:
        raise ValueError("Require exactly power_factor and grid_limit")
    if not isinstance(system, tuple) or len(system) != 2:
        raise ValueError("Require one owning native pvSystem")
    grid = updates["grid_limit"]
    if not isinstance(grid, dict) or grid.get("mode") not in ("none", "constant"):
        raise ValueError("Require grid limit mode none or constant")
    keys = {"mode", "limit", "quantity", "point", "separate_loss"} if grid["mode"] == "constant" else {"mode", "quantity", "point"}
    if set(grid) != keys:
        raise ValueError("Constant needs limit/quantity/point/separate_loss; none needs quantity/point")
    if grid["quantity"] not in ("active", "apparent") or grid["point"] not in ("injection", "inverter"):
        raise ValueError("Require quantity active or apparent and point injection or inverter")
    if grid["mode"] == "constant" and type(grid["separate_loss"]) is not bool:
        raise ValueError("separate_loss must be a strict boolean")
    eol, indent = _system_eol_indent(lines, system)
    pf, grid_before, pf_view, pf_bounds, grid_view, grid_bounds = _pwr_parts(lines, system)
    if pf.get("mode") is None:
        raise ValueError(pf.get("issue", "Unsupported power factor source"))
    pf_after = replace_power_factor(pf_view, pf_bounds, updates["power_factor"])["after"]
    replace_grid_limit(grid_view, grid_bounds, {"mode": "constant", "limit_kw": grid["limit"]} if grid["mode"] == "constant" else {"mode": "none"})
    grid_after = {
        "mode": grid["mode"], "limit": grid["limit"] if grid["mode"] == "constant" else None,
        "quantity": grid["quantity"], "point": grid["point"],
        "separate_loss": grid["separate_loss"] if grid["mode"] == "constant" else None,
    }
    _coupling(pf_after, grid_after)
    flags = (_PWR_PF_MODE_BITS[pf_after["mode"]] | _PNOM_BITS[pf_after["pnom_limit"]]
             | (ENABLED if grid["mode"] == "constant" else 0)
             | (APPARENT if grid["quantity"] == "apparent" else 0)
             | (INJECTION if grid["point"] == "injection" else 0))
    if flags not in _PWR_LEGAL:
        raise ValueError("Combined control does not match a verified native flag family")
    before, after = {"power_factor": pf, "grid_limit": grid_before}, {"power_factor": pf_after, "grid_limit": grid_after}
    if before == after:
        return {"before": before, "after": after}
    rendered = {k: v for k, v in _own_lines(pf_view).items()
                if (k == "TanPhi" and pf_after["mode"] == "constant") or (k == "TanPhiM" and pf_after["mode"] == "monthly")}
    if grid["mode"] == "constant":
        rendered["PLimGrid"] = _own_lines(grid_view)["PLimGrid"]
        rendered["LimGrSeparLoss"] = "True" if grid["separate_loss"] else "False"
    body = []
    for i in range(system[0] + 1, system[1]):
        key = ASSIGNMENT.fullmatch(lines[i].rstrip("\r\n"))[2]
        if key not in _PWR_ORDER:
            body.append(replace_value(lines[i], "$%08X" % flags if flags else "$00") if key == "Flags" else lines[i])
    body.extend(f"{indent}{key}={rendered[key]}{eol}" for key in _PWR_ORDER if key in rendered)
    candidate = list(lines)
    candidate[system[0] + 1:system[1]] = body
    if power_controls_state(candidate, (system[0], system[0] + len(body) + 1)) != dict(mode="configured", **after):
        raise ValueError("Candidate combined control state differs from the request")
    lines[:] = candidate
    return {"before": before, "after": after}
