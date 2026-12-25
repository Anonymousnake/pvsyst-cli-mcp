"""Explicit, paired heat-transfer coefficients for verified grid variants."""
from __future__ import annotations

from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.pvobject import NUMBER, replace_key, replace_value, root_block
from pvsyst_auto.validation import is_finite_number


def thermal_pair(u_factor, wind_factor) -> tuple[float, float]:
    for value, name, lower, upper in ((u_factor, "UFactor", 15, 100), (wind_factor, "wind_factor", 0, 50)):
        if not is_finite_number(value) or not lower <= value <= upper or round(value, 3) != value:
            raise ValueError(f"{name} must be explicit, in [{lower}, {upper}] and exact at 0.001 resolution")
    return float(u_factor), float(wind_factor)


def _main(lines):
    bounds = VariantStore._main_array(lines)
    if bounds is None:
        raise ValueError("Thermal coefficients require one grid main array")
    block = root_block(lines, bounds)
    if block.problems or block.object_type != "pvMainArray":
        raise ValueError("Malformed main array")
    for name in block.fields:
        if name.casefold() in ("ufactor", "uvfactor") and name not in ("UFactor", "UVFactor"):
            raise ValueError("Ambiguous thermal field spelling")
    return bounds, block


def _existing(block, name):
    index, raw = block.one(name)
    if not NUMBER.fullmatch(raw):
        raise ValueError(f"Invalid existing {name}")
    return index, float(raw)


def read_native_thermal(text: str) -> tuple[float, float]:
    """Read direct fields only; an absent wind coefficient is not explicit zero."""
    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    bounds, block = _main(lines)
    arrays, system = VariantStore._sections(lines)
    VariantStore._uv_edit_gate(lines, system, arrays, bounds)
    return thermal_pair(_existing(block, "UFactor")[1], _existing(block, "UVFactor")[1])


def write_native_thermal(text: str, *, u_factor, wind_factor) -> str:
    """Stage an explicit pair in memory and verify the resulting variant before returning it."""
    requested = thermal_pair(u_factor, wind_factor)
    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    bounds, block = _main(lines)
    uc_index, old_uc = _existing(block, "UFactor")
    uv_index, old_uv = _existing(block, "UVFactor") if "UVFactor" in block.fields else (None, None)
    thermal_pair(old_uc, old_uv if old_uv is not None else requested[1])
    pos = bounds[0] + uc_index
    lines[pos] = replace_value(lines[pos], f"{requested[0]:.3f}")
    if uv_index is None:
        lines.insert(pos + 1, replace_value(replace_key(lines[pos], "UVFactor"), f"{requested[1]:.3f}"))
    else:
        pos = bounds[0] + uv_index
        lines[pos] = replace_value(lines[pos], f"{requested[1]:.3f}")
    result = ("\ufeff" if text.startswith("\ufeff") else "") + "".join(lines)
    if read_native_thermal(result) != requested:
        raise ValueError("Thermal coefficient readback differs from request")
    return result
