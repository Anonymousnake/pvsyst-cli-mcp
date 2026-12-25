"""Hourly observables for the native wind/temperature response check."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import math
from pathlib import Path

from pvsyst_auto.native.csv_reader import iter_result_csv, result_units
from pvsyst_auto.project.paths import variant_id, workspace_file
from pvsyst_auto.pvobject import objects
from pvsyst_auto.results import fingerprint
from pvsyst_auto.weather.preparation import compare_native_weather
from pvsyst_auto.workflows._pv_thermal import front_only_screen, hourly_profile, thermal_scope
from pvsyst_auto.workflows._wind_native import read_native_thermal, thermal_pair, write_native_thermal
from pvsyst_auto.workflows._wind_weather import wind_weather


def thermal_variables() -> tuple[str, ...]:
    """PVsystCLI 8.1.7 hourly SFI identifiers; requesting WindVel does not activate wind."""
    return ("viGlobHor", "viDiffHor", "viT_Amb", "viWindVel", "viTArray", "viGlobInc", "viGlobEff",
            "viEArray", "viEOutInv", "viE_Grid")


def _hourly(path, year):
    units = result_units(path, strict=True)
    for key in ("GlobHor", "DiffHor", "GlobInc", "GlobEff"):
        if units.get(key) not in ("W/m2", "W/m²"):
            raise ValueError(f"Require hourly {key} in W/m2")
    for key in ("T_Amb", "TArray"):
        if units.get(key) not in ("degC", "deg.C", "°C"):
            raise ValueError(f"Require {key} in degrees C")
    if units.get("WindVel") != "m/s":
        raise ValueError("Require native WindVel in m/s")
    if any(units.get(key) != "kW" for key in ("EArray", "EOutInv", "E_Grid")):
        raise ValueError("Require hourly EArray, EOutInv and E_Grid in kW")
    start, stop = datetime(year, 1, 1), datetime(year + 1, 1, 1)
    interval = timedelta(hours=1)
    required = [name[2:] for name in thermal_variables()]
    rows = []
    for header, row in iter_result_csv(path, strict=True):
        if not rows:
            if any(header.count(key) != 1 for key in required):
                raise ValueError("Missing or ambiguous hourly thermal evidence")
            positions = [header.index(key) for key in required]
        if row[0] != start + len(rows) * interval or row[0] >= stop:
            raise ValueError("Native thermal CSV is not a continuous fixed local year")
        values = dict(zip(required, (row[index] for index in positions)))
        if not all(math.isfinite(value) for value in values.values()) or values["WindVel"] < 0:
            raise ValueError("Invalid hourly thermal evidence")
        rows.append({"month": row[0].month, **values})
    if len(rows) != (stop - start) // interval:
        raise ValueError("Incomplete native thermal year")
    return rows


def _bound_variant(csv_path, variant_path, assets, expected, hashes):
    if variant_path is None:
        raise ValueError("Require the simulated variant for native coefficient readback")
    variant = Path(variant_path).resolve(strict=True)
    variant_id(variant.suffix[1:])
    workspace = variant.parent.parent
    if variant.parent.name.casefold() != "projects" or workspace not in Path(csv_path).resolve(strict=True).parents:
        raise ValueError("Hourly CSV and variant must belong to the same native workspace")
    text = variant.read_text(encoding="utf-8-sig")
    if read_native_thermal(text) != expected:
        raise ValueError("Native UFactor/UVFactor differ from the requested pair")
    if not assets:
        raise ValueError("Require the preparation manifest to bind original source, import CSV and MET")
    met_name = Path(assets["weather_met"]["path"]).name
    site_name = Path(assets["weather_sit"]["path"]).name
    project_name = variant.with_suffix(".PRJ").name
    blocks = objects(text)
    for owner, name in (("PVObject_MeteoSimul", met_name), ("PVObject_SiteSimul", site_name)):
        names = [block.one("NomF")[1].casefold() for block in blocks if block.path == owner]
        if names != [name.casefold()]:
            raise ValueError("Variant site or MET reference differs from prepared weather")
    references = {("Projects", project_name, ".PRJ"), ("Meteo", met_name, ".MET"), ("Sites", site_name, ".SIT")}
    for block in blocks:
        if block.object_type == "pvSubArray":
            references.add(("ComposPV/PVmodules", block.one("PVModule")[1], ".PAN"))
            references.add(("ComposPV/Inverters", block.one("GInverter")[1], ".OND"))
    inputs = {}
    output_time = Path(csv_path).stat().st_mtime_ns
    if variant.stat().st_mtime_ns > output_time:
        raise ValueError("Variant changed after native simulation")
    for folder, name, extension in sorted(references):
        path = workspace_file(workspace, folder, name, extension)
        if path.stat().st_mtime_ns > output_time:
            raise ValueError(f"Native {extension} input changed after simulation")
        digest = fingerprint(path)
        if path in hashes and hashes[path] != digest:
            raise ValueError(f"Native {extension} input changed during verification")
        hashes[path] = inputs[name] = digest
    if inputs[met_name] != assets["weather_met"]["sha256"] or inputs[site_name] != assets["weather_sit"]["sha256"]:
        raise ValueError("Variant workspace MET or SIT differs from prepared weather")
    with Path(csv_path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, delimiter=";", strict=True)
        if next(reader, []) != ["PVSYST 8.1.7"]:
            raise ValueError("Wind response requires the tested PVsystCLI 8.1.7 CSV profile")
        records = []
        for row in reader:
            if row and row[0].lower() == "date":
                break
            if len(row) >= 2:
                records.append((row[0], row[1]))
    for label, name in (("Project", project_name), ("Geographical Site", site_name),
                        ("Weather data", met_name), ("Simulation variant", variant.name)):
        if [value.casefold() for key, value in records if key == label] != [name.casefold()]:
            raise ValueError(f"Hourly CSV {label} does not match native inputs")
    return text, inputs


def _response(target, control):
    matched = cooled = increased = simultaneous = 0
    active_months, responding_months = set(), set()
    for left, right in zip(target, control, strict=True):
        if any(left[key] != right[key] for key in ("GlobHor", "DiffHor", "T_Amb", "WindVel", "GlobInc", "GlobEff")):
            raise ValueError("Control weather or plane irradiance differs from the candidate")
        if left["GlobEff"] <= 0 or left["WindVel"] <= 0:
            continue
        matched += 1
        active_months.add(left["month"])
        if left["TArray"] > right["TArray"] + 0.01:
            raise ValueError("Positive wind coefficient unexpectedly increased daytime TArray")
        cooling = left["TArray"] < right["TArray"] - 0.01
        gain = left["EArray"] > right["EArray"] and left["EOutInv"] > right["EOutInv"]
        cooled += cooling
        increased += gain
        simultaneous += cooling and gain
        if cooling and gain:
            responding_months.add(left["month"])
    if not simultaneous:
        raise ValueError("No simultaneous native cooling and electrical gain versus the zero-coefficient control")
    if responding_months != active_months:
        raise ValueError("Missing simultaneous thermal and electrical response in a windy irradiated month")
    return {"windy_irradiated_hours": matched, "cooler_hours": cooled, "electrical_gain_hours": increased,
            "simultaneous_response_hours": simultaneous, "responding_months": sorted(responding_months)}


def verify_wind_thermal(csv_path, *, weather_path, year, u_factor, wind_factor, variant_path=None,
                        control_csv_path=None, control_variant_path=None):
    """Require bound native inputs and an isolated same-weather UVFactor=0 counterfactual for proof."""
    result = {"status": "unverified", "issues": [], **thermal_scope()}
    try:
        pair = thermal_pair(u_factor, wind_factor)
        result.update(u_factor=pair[0], wind_factor=pair[1], wind_unit="m/s")
        if csv_path is None or type(year) is not int or not 1969 <= year <= 2068:
            raise ValueError("Require a native hourly CSV and fixed year in 1969..2068")
        hashes = {Path(csv_path): fingerprint(Path(csv_path))}
        if variant_path is not None:
            variant = Path(variant_path)
            hashes[variant] = fingerprint(variant)
            if read_native_thermal(variant.read_text(encoding="utf-8-sig")) != pair:
                raise ValueError("Native UFactor/UVFactor differ from the requested pair")
            result.update(native_fields={"UFactor": pair[0], "UVFactor": pair[1]}, variant_sha256=hashes[variant])
        rows = _hourly(csv_path, year)
        result.update(hourly_profile=hourly_profile(rows, pair), csv_sha256=hashes[Path(csv_path)])
        if weather_path is None:
            raise ValueError("Hourly observations alone do not bind the source wind; require a weather manifest")
        source, report, assets = wind_weather(weather_path, year)
        observed = [Path(weather_path), source, *(Path(item["path"]) for item in assets.values())]
        observed.extend(Path(path) for path in (control_csv_path, control_variant_path) if path is not None)
        hashes.update({path: fingerprint(path) for path in observed if path not in hashes})
        if any(hashes[Path(item["path"])] != item["sha256"] for item in assets.values()):
            raise ValueError("Prepared wind evidence changed during verification")
        readback = compare_native_weather(csv_path, source, report)
        result.update(rows=readback["rows"], weather_status=readback["simulation_readback_status"],
                      max_wind_delta_m_s=readback["columns"]["WindVel"]["max_abs_delta"],
                      source_sha256=report["sha256"], csv_sha256=hashes[Path(csv_path)])
        if readback["needs_review"]:
            raise ValueError("Native hourly weather differs from the source or normalized import")
        if pair[1] == 0 and variant_path is None:
            raise ValueError("PVsystCLI 8.1.7 changed TArray and EOutInv with wind at UVFactor=0; invariance unverified")
        text, inputs = _bound_variant(csv_path, variant_path, assets, pair, hashes)
        result["native_inputs_bound"] = True
        try:
            modules = [name for name in inputs if name.lower().endswith(".pan")]
            if len(modules) != 1:
                raise ValueError("Require one front-only module type")
            pan = workspace_file(Path(variant_path).resolve().parent.parent, "ComposPV/PVmodules", modules[0], ".PAN")
            result["steady_state_screen"] = front_only_screen(rows, pair, text, pan.read_text(encoding="utf-8-sig"))
        except (ValueError, OverflowError, KeyError) as exc:
            result["steady_state_screen"] = {"status": "unverified", "reason": str(exc)}
        if any(fingerprint(path) != expected for path, expected in hashes.items()):
            result.pop("steady_state_screen", None)
            result["native_inputs_bound"] = False
            raise ValueError("Wind evidence changed during verification")
        if pair[1] == 0:
            raise ValueError("Explicit UVFactor=0 is not proof of wind invariance or a prescribed temperature law")
        if control_csv_path is None or control_variant_path is None:
            raise ValueError("Hourly persistence alone cannot prove cooling: supply a matched zero-coefficient control")
        if Path(variant_path).resolve().parent.parent == Path(control_variant_path).resolve().parent.parent:
            raise ValueError("Wind control requires a separate isolated workspace")
        control, control_inputs = _bound_variant(control_csv_path, control_variant_path, assets, (pair[0], 0.0), hashes)
        if inputs != control_inputs:
            raise ValueError("Control project, equipment or weather inputs differ from the candidate")
        if write_native_thermal(text, u_factor=pair[0], wind_factor=0) != control:
            raise ValueError("Control variant differs beyond the wind coefficient")
        result.update(_response(rows, _hourly(control_csv_path, year)))
        if any(fingerprint(path) != expected for path, expected in hashes.items()):
            raise ValueError("Wind evidence changed during verification")
        result.update(status="verified", variant_sha256=hashes[Path(variant_path)],
                      control_csv_sha256=hashes[Path(control_csv_path)], control_variant_sha256=hashes[Path(control_variant_path)],
                      met_sha256=assets["weather_met"]["sha256"], proof="paired_hourly_zero_coefficient_control")
    except OSError:
        result["issues"].append("Required wind evidence is missing or unreadable")
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError, csv.Error) as exc:
        result["issues"].append(str(exc))
    return result
