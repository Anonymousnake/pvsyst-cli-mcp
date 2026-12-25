"""Diagnostics on native hourly observations, never corrections to simulated output."""
from __future__ import annotations

import math
from statistics import fmean

from pvsyst_auto.pvobject import objects
from pvsyst_auto.validation import is_finite_number


def thermal_scope():
    return {
        "coefficient_units": {"UFactor": "W/(m2 K)", "UVFactor": "W/(m2 K)/(m/s)"},
        "owner_temperature_law": "unverified",
        "limitation": (
            "Native coefficients and hourly TArray do not establish a prescribed steady-state law. "
            "Confirm incident GlobInc vs effective GlobEff, absorptance, operating efficiency, "
            "wind exposure and interval aggregation. Native terminal energy is not owner net settlement."
        ),
    }


def _heat_transfer(pair, row):
    intercept, slope = pair
    speed = row["WindVel"]
    if not all(is_finite_number(value) for value in (intercept, slope, speed)) or min(slope, speed) < 0 or intercept <= 0:
        raise ValueError("Require positive heat intercept, nonnegative wind term and wind in m/s")
    transfer = intercept + slope * speed
    if not math.isfinite(transfer):
        raise ValueError("Nonfinite heat transfer coefficient")
    return transfer


def hourly_profile(rows, pair):
    """Summarize apparent heat fractions without assuming an optical or electrical law."""
    dark_rises = []
    fractions = {"GlobInc": [], "GlobEff": []}
    for row in rows:
        rise = row["TArray"] - row["T_Amb"]
        heat = rise * _heat_transfer(pair, row)
        if not math.isfinite(heat) or min(row["GlobEff"], row["GlobInc"]) < 0:
            raise ValueError("Invalid hourly temperature rise or negative plane irradiance")
        if row["GlobEff"] == 0:
            dark_rises.append(rise)
        if row["GlobInc"] >= 500 and row["GlobEff"] > 0:
            for channel, values in fractions.items():
                value = heat / row[channel]
                if not math.isfinite(value):
                    raise ValueError("Invalid apparent heat fraction")
                values.append(value)
    return {
        "basis": "hourly TArray minus T_Amb, WindVel in m/s; diagnostic only",
        "minimum_globinc_w_m2": 500,
        "bright_hours_with_effective_light": len(fractions["GlobEff"]),
        "mean_apparent_heat_fraction": {key: fmean(values) if values else None for key, values in fractions.items()},
        "zero_globeff_hours": len(dark_rises),
        "max_zero_globeff_rise_k": max(dark_rises, default=None),
    }


def steady_state_screen(rows, pair, *, irradiance, net_heat_fraction=None, absorptance=None, area_m2=None):
    """Compare bright hourly means with a specified net law or a conditional DC-based upper bound."""
    if irradiance not in ("GlobInc", "GlobEff"):
        raise ValueError("Specify GlobInc or GlobEff in W/m2")
    bound = net_heat_fraction is None
    if bound:
        if not is_finite_number(area_m2) or area_m2 <= 0 or not is_finite_number(absorptance) or not 0 < absorptance <= 1:
            raise ValueError("Require module area in m2 and absorptance as a fraction")
    elif (area_m2 is not None or absorptance is not None or not is_finite_number(net_heat_fraction)
          or not 0 < net_heat_fraction <= 1):
        raise ValueError("Use a net heat fraction alone, without another absorption or conversion correction")
    residuals, rising, falling = [], [], []
    previous = None
    for row in rows:
        flux = row[irradiance]
        if (not all(is_finite_number(row[key]) for key in ("GlobInc", irradiance, "T_Amb", "TArray"))
                or min(row["GlobInc"], flux) < 0):
            raise ValueError("Require finite hourly temperature and nonnegative plane irradiance")
        transfer = _heat_transfer(pair, row)
        prior, previous = previous, flux
        if row["GlobInc"] < 500 or flux <= 0:
            continue
        if bound:
            if not is_finite_number(row["EArray"]):
                raise ValueError("Require finite array DC in kW")
            electrical = 1000 * row["EArray"] / area_m2
            if not 0 <= electrical <= flux:
                raise ValueError("Array DC is incompatible with the assumed front-only operating boundary")
            heat = absorptance * (flux - electrical)
        else:
            heat = net_heat_fraction * flux
        residual = row["TArray"] - row["T_Amb"] - heat / transfer
        if not math.isfinite(residual):
            raise ValueError("Nonfinite hourly thermal residual")
        residuals.append(residual)
        if prior is not None and flux != prior:
            (rising if flux > prior else falling).append(residual)
    if not residuals:
        raise ValueError("No bright hourly rows for the selected plane irradiance")
    return {
        "basis": "conditional_upper_bound" if bound else "specified_net_heat_fraction",
        "irradiance": irradiance, "minimum_globinc_w_m2": 500, "hours": len(residuals),
        "mean_residual_k": fmean(residuals), "max_residual_k": max(residuals),
        "mean_absolute_residual_k": fmean(map(abs, residuals)),
        "positive_residual_hours": sum(value > 0 for value in residuals),
        "rising_mean_residual_k": fmean(rising) if rising else None,
        "falling_mean_residual_k": fmean(falling) if falling else None,
        "owner_temperature_law": "unverified",
    }


def front_only_screen(rows, pair, variant, pan):
    """Use only a single, unambiguous monofacial array with explicit PAN properties."""
    blocks = objects(variant.removeprefix("\ufeff"))
    arrays = [block for block in blocks if block.object_type == "pvSubArray"]
    planes = [block for block in blocks if block.object_type == "pvOrient"]
    modules = [block for block in objects(pan.removeprefix("\ufeff")) if block.object_type == "pvModule"]
    if (len(arrays) != 1 or len(planes) != 1 or len(modules) != 1
            or any(block.problems for block in (*arrays, *planes, *modules))
            or any("bifacial" in key.casefold() for key in modules[0].fields)
            or any("bifacial" in (block.path + block.object_type).casefold() for block in blocks)):
        raise ValueError("Require one front-only array, one plane and one unambiguous module")
    series, strings = (int(arrays[0].one(name)[1]) for name in ("NModSerie", "NStringCh"))
    width, length, absorption = (float(modules[0].one(name)[1]) for name in ("LargApp", "LongApp", "Absorb"))
    if min(series, strings, width, length) <= 0:
        raise ValueError("Invalid module geometry or wiring")
    area = series * strings * width * length
    screen = steady_state_screen(rows, pair, irradiance="GlobEff", absorptance=absorption, area_m2=area)
    return {**screen, "area_m2": area, "absorptance": absorption,
            "assumption": "EArray is no greater than pre-loss module DC; not measured operating efficiency. "
                          "Hourly aggregation or thermal lag can violate an instantaneous bound."}
