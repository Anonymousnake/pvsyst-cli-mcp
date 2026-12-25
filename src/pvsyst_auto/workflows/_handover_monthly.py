"""Derive a signed two-boundary schedule only from the recorded native run."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
from decimal import Context, Decimal, localcontext
import hashlib
from itertools import chain
import math
import re

from pvsyst_auto.native.csv_reader import _iter_result_cells_stream, _result_timestamp
from pvsyst_auto.results import SUPPORTED_ANNUAL_STEPS, energy_unit_scale, interval_energy_factor

from ._handover_files import AssetChanged, digest
from ._handover_hourly import AC_CHANNELS, HourlyAC
from ._handover_inputs import _check_csv, get, mapping, recorded_hash


_PRECISION = Decimal("0.000001")


class _Unavailable(ValueError):
    """Reason safe to include in the scope document."""


def _year(identity, result, spec, metrics):
    identity_year = identity.get("year")
    if identity.get("kind") == "engineering_revision" and identity_year == result.get("simulated_year") == 1990:
        identity_year = None
    requested = [value for value in (identity_year, result.get("year"), spec.get("year"),
                                    metrics.get("requested_year")) if value is not None]
    simulated = [value for value in (result.get("simulated_year"), metrics.get("year")) if value is not None]
    if (not (requested or simulated) or any(type(value) is not int or not 1 <= value < 9999 for value in requested + simulated)
            or len(set(requested)) > 1 or len(set(simulated)) > 1):
        raise _Unavailable("Reconcile the recorded requested and simulated calendar year before export.")
    if requested and simulated and requested[0] != simulated[0]:
        synthetic = identity.get("kind") == "design" and "synthetic_from_site" in (
            get(spec, "weather", "mode"), get(result, "design_evidence", "weather", "mode"))
        reference = simulated[0] == 1990 and (identity.get("kind") == "design" or result.get("simulated_year") == 1990)
        if not (reference or synthetic) or metrics.get("requested_year") != requested[0] or metrics.get("year") != simulated[0]:
            raise _Unavailable("Verify the explicit generic-reference or synthetic calendar before exporting a different year.")
    return (simulated or requested)[0]


def _binding(inventory, identity, result, context):
    if (not isinstance(context, dict) or not isinstance(result.get("native_context", {}), dict)
            or not isinstance(identity.get("project"), str) or not isinstance(identity.get("variant"), str)):
        raise _Unavailable("Supply the recorded project, variant and native CSV context.")
    if identity.get("kind") == "engineering_revision":
        digest(identity.get("run_manifest_sha256"))
        if type(identity.get("year")) is not int:
            raise _Unavailable("Bind the revision to the recorded run year.")
    entries = [row for row in inventory.coverage if row["role"] == "csv"]
    if len(entries) != 1 or entries[0].get("binding") != "recorded_sha256" or entries[0]["state"] != "included":
        raise _Unavailable("Supply one target result CSV with its recorded run SHA-256.")
    entry = entries[0]
    relative = entry.get("relative")
    if not isinstance(relative, str) or not re.fullmatch(r"Results/[^/\\]+\.csv", relative, re.I):
        raise _Unavailable("Bind the result to one archived native CSV member.")
    for target in (get(result, "artifacts", "csv"), get(result, "artifacts", "simulate", "csv"),
                   get(result, "input_assets", "csv", "name")):
        if target is not None and inventory.workspace.bind("Results", target, ".csv").casefold() != relative.casefold():
            raise _Unavailable("Reconcile the recorded CSV filename with the target result member.")
    snap, archived = inventory.snapshots.get(relative.casefold(), (None, False))
    sha = recorded_hash(digest(entry.get("sha256")), get(result, "metrics", "sha256"), get(result, "result_files", "csv"),
                        get(result, "output_guards", "csv"), get(result, "input_assets", "csv", "sha256"))
    if (not archived or snap.relative != relative or snap.sha256 != sha or snap.size != entry.get("bytes")
            or inventory.delivered.get(relative) != (sha, snap.size)):
        raise _Unavailable("Rebind the archived CSV to the recorded result bytes.")
    project = identity["project"]
    for key, value in (("working_project", project), ("working_variant", identity["variant"])):
        if key in result and str(result[key]).casefold() != value.casefold():
            raise _Unavailable("Resolve the recorded target project and variant before export.")
    expected = {"Project": project, "Simulation variant": f"{project[:-4]}.{identity['variant']}"}
    for key, role in (("Geographical Site", "site"), ("Weather data", "meteo")):
        asset_name = get(result, "input_assets", role, "name")
        if key in context or asset_name:
            expected[key] = asset_name or context[key]
    for record in (expected, mapping(result.get("native_context"))):
        if any(not isinstance(value, str) or not value or not isinstance(context.get(key), str)
               or context[key].casefold() != value.casefold() for key, value in record.items()):
            raise _Unavailable("Verify CSV project, variant, site and weather against the recorded run.")
    return snap, expected


def _header(lines, year):
    declared = None
    for line in lines:
        if re.match(r"^\s*date[;,]", line, re.I):
            units_line = next(lines, "")
            reader = csv.reader((line, units_line), delimiter=line.lstrip()[4], strict=True)
            names, units = ([cell.strip() for cell in row] for row in reader)
            if not all(names) or len({name.casefold() for name in names}) != len(names) or len(names) != len(units) or units[0]:
                raise _Unavailable("Provide unique native columns and a complete, aligned units row.")
            by_name = dict(zip(names[1:], units[1:]))
            for channel in AC_CHANNELS:
                if channel not in by_name:
                    raise _Unavailable(f"Request {channel} in the native output definition and rerun the full year.")
                if not energy_unit_scale(by_name[channel])[0]:
                    raise _Unavailable(f"Supply an explicit supported power or energy unit for {channel}.")
            return by_name, declared, chain((line, units_line), lines)
        fields = [part.strip().lower() for part in re.split("[;,]", line)]
        if fields[0] != "simulation:":
            continue
        if (declared is not None or len(fields) < 2 or not fields[1]
                or fields[1] in ("daily values", "weekly values", "monthly values", "yearly values")):
            raise _Unavailable("Export one hourly or sub-hourly native simulation, not period totals.")
        dated = any(part.startswith(("from ", "to ")) for part in fields[2:])
        if dated and (len(fields) < 4 or not fields[2].startswith("from ") or not fields[3].startswith("to ")
                      or _result_timestamp(fields[2][5:] + " 00:00") != datetime(year, 1, 1)
                      or _result_timestamp(fields[3][3:] + " 00:00") != datetime(year, 12, 31)):
            raise _Unavailable("Reconcile the CSV simulation dates with the bound calendar year.")
        minutes = re.fullmatch(r"(\d+)\s*min(?:ute)?s?\.?\s+values", fields[1])
        if (not minutes and fields[1] != "hourly values") or (minutes and int(minutes[1]) not in SUPPORTED_ANNUAL_STEPS):
            raise _Unavailable("Use a supported native annual interval in minutes.")
        declared = 60 if dated and fields[1] == "hourly values" else 0
        if minutes:
            declared = int(minutes[1])
    raise _Unavailable("Export native date, EOutInv and E_Grid headers with units.")


def _aggregate(lines, year, metrics, result):
    units, declared, source = _header(lines, year)
    recorded = result.get("numeric_columns")
    if recorded is not None:
        expected = len(units) if type(recorded) is int else list(units)
        if recorded != expected:
            raise _Unavailable("Reconcile the recorded native columns with the target result header.")
    for receipt in (result, metrics):
        if ((receipt.get("exported_columns") is not None and receipt["exported_columns"] != list(units)[:128])
                or receipt.get("exported_column_count", len(units)) != len(units)):
            raise _Unavailable("Reconcile the recorded export column order with the target result header.")
    rows = _iter_result_cells_stream(source, strict=True)
    hourly = HourlyAC(units)
    first = datetime(year, 1, 1)
    end = datetime(year + 1, 1, 1)
    expected = first
    step = None
    loss_total = 0.0
    loss_index = list(units).index("EACOhmL") if "EACOhmL" in units else None
    other_indices = [index for index, name in enumerate(units) if name not in (*AC_CHANNELS, "TArray", "EACOhmL")]
    for count, (_, stamp, cells) in enumerate(rows, 1):
        if count == 2:
            step = (stamp - first).total_seconds() / 60
            if step not in SUPPORTED_ANNUAL_STEPS or (declared and declared != step):
                raise _Unavailable("Reconcile the native interval with the supported annual time steps.")
            interval = timedelta(minutes=step)
            expected = first + interval
        if stamp != expected or stamp >= end:
            raise _Unavailable("Export the bound year from Jan 1 midnight without gaps, duplicates or extra rows.")
        for index in other_indices:
            if cells[index].strip():
                float(cells[index])
        hourly.add(stamp, cells)
        if loss_index is not None:
            loss_total += float(cells[loss_index].strip() or "nan")
        if step is not None:
            expected += interval
    if step is None or expected != end:
        raise _Unavailable("Export all intervals through the end of the bound calendar year.")
    for key, value in (("rows", count), ("step_minutes", step), ("first", str(first)), ("last", str(end - interval))):
        if key in metrics and metrics[key] != value:
            raise _Unavailable("Reconcile the CSV clock and row count with the recorded annual summary.")
    if metrics.get("complete_year", True) is not True or result.get("hourly_rows", count) != count:
        raise _Unavailable("Verify complete annual coverage in the recorded run.")
    channels = {}
    for name in AC_CHANNELS:
        channels[name] = {"unit": units[name], "integration": "power_times_step_hours" if energy_unit_scale(units[name])[1]
                          else "interval_energy_once"}
    hourly_data, hourly_details, totals = hourly.render(int(step), channels)
    inverter, grid = ([amount.quantize(_PRECISION) for amount in totals[name]] for name in AC_CHANNELS)
    for key, annual in (("grid_energy_kwh", sum(grid)), ("inverter_energy_kwh", sum(inverter)),
                        ("inverter_minus_grid_kwh", sum(inverter) - sum(grid))):
        if key in metrics and (type(metrics[key]) not in (int, float)
                               or not math.isclose(metrics[key], float(annual), rel_tol=1e-10, abs_tol=0.000012)):
            raise _Unavailable("Reconcile signed annual kWh with the recorded native metrics.")
    output = ["period,EOutInv_kWh,E_Grid_kWh,inverter_minus_grid_kWh"]
    for month, (inv, net) in enumerate(zip(inverter, grid), 1):
        output.append(f"{year}-{month:02d},{inv:f},{net:f},{inv - net:f}")
    output.append(f"annual,{sum(inverter):f},{sum(grid):f},{sum(inverter) - sum(grid):f}")
    details = {"year": year, "rows": count, "step_minutes": int(step), "channels": channels, "unit": "kWh",
               "time_basis": "Native interval starts, Jan 1 00:00 to next Jan 1 exclusive; no time-zone shift.",
               "balance": "EOutInv is inverter generation; E_Grid is signed grid injection (negative for imports). "
                          "Their difference is not a measure of cable loss.",
               "precision": "Annual totals sum the monthly boundaries rounded to six decimals in kWh."}
    loss_factor = interval_energy_factor(units.get("EACOhmL", ""), step)
    recorded_loss = metrics.get("ac_cable_loss_kwh")
    if (loss_factor and type(recorded_loss) in (int, float) and math.isfinite(loss_total)
            and math.isclose(loss_total * loss_factor, recorded_loss, rel_tol=1e-10, abs_tol=1e-6)):
        details["verified_loss_channel"] = "EACOhmL"
    return ("\n".join(output) + "\n").encode("ascii"), details, hourly_data, hourly_details


def aggregate_stream(stream, year, metrics, result):
    checksum = hashlib.sha256()

    def lines():
        for index, raw in enumerate(stream):
            checksum.update(raw)
            try:
                yield raw.decode("utf-8" if index else "utf-8-sig")
            except UnicodeDecodeError:
                yield raw.decode("cp1252", errors="replace")

    with localcontext(Context(prec=40)):
        schedules = _aggregate(lines(), year, metrics, result)
    return schedules, checksum.hexdigest()


def ac_schedules(inventory, identity, result, spec, context):
    """Hash the stream actually parsed, in addition to checking its confined snapshot."""
    try:
        snap, expected = _binding(inventory, identity, result, context)
        metrics = mapping(result.get("metrics"))
        year = _year(identity, result, spec, metrics)
        _, prefix = inventory.workspace.scan(snap.relative, expected=snap, prefix=65536)
        if not re.search(rb"^\s*date[;,]", prefix, re.I | re.M):
            raise _Unavailable("Supply a native date header within the verified CSV context prefix.")
        _check_csv(prefix, expected)
        try:
            with inventory.workspace.read(snap.relative) as stream:
                (data, details, hourly, hourly_details), checksum = aggregate_stream(stream, year, metrics, result)
            if checksum != snap.sha256:
                raise AssetChanged("Target CSV changed during AC aggregation")
        finally:
            inventory.workspace.scan(snap.relative, expected=snap)
        source = {"source_csv": snap.relative, "source_sha256": snap.sha256}
        shared = {key: details[key] for key in ("year", "unit", "time_basis", "balance")}
        return (data, {**details, **source}), (hourly, {**hourly_details, **shared, **source})
    except AssetChanged:
        raise
    except _Unavailable as exc:
        reason = str(exc)
    except (ValueError, TypeError, ArithmeticError, csv.Error):
        reason = "Check the run binding, native CSV context, timestamps, units and numeric cells."
    return (None, {"reason": reason}), (None, {"reason": reason})


def monthly_ac(inventory, identity, result, spec, context):
    """Preserve the monthly-only entry point for callers outside the package builder."""
    return ac_schedules(inventory, identity, result, spec, context)[0]
