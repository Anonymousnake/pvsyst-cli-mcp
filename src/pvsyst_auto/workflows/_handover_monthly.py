"""Derive a signed two-boundary schedule only from the recorded native run."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
from itertools import chain
import math
import re

from pvsyst_auto.native.csv_reader import _iter_result_cells_stream, _result_timestamp, _rows_from_cells
from pvsyst_auto.results import SUPPORTED_ANNUAL_STEPS, energy_unit_scale, interval_energy_factor

from ._handover_files import AssetChanged, digest
from ._handover_inputs import _check_csv, get, mapping, recorded_hash


_CHANNELS = ("EOutInv", "E_Grid")
_PRECISION = Decimal("0.000001")


class _Unavailable(ValueError):
    """Reason safe to include in the scope document."""


def _year(identity, result, spec, metrics):
    requested = [value for value in (identity.get("year"), result.get("year"), spec.get("year"),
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
            reader = csv.reader((line, units_line), delimiter=line.lstrip()[4])
            names, units = ([cell.strip() for cell in row] for row in reader)
            if len({name.casefold() for name in names}) != len(names) or len(names) != len(units) or units[0]:
                raise _Unavailable("Provide unique native columns and a complete, aligned units row.")
            by_name = dict(zip(names[1:], units[1:]))
            for channel in _CHANNELS:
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
        if minutes and int(minutes[1]) not in SUPPORTED_ANNUAL_STEPS:
            raise _Unavailable("Use a supported native annual interval in minutes.")
        declared = 60 if dated and fields[1] == "hourly values" else 0
        if minutes:
            declared = int(minutes[1])
    raise _Unavailable("Export native date, EOutInv and E_Grid headers with units.")


def _aggregate(lines, year, metrics):
    units, declared, source = _header(lines, year)
    rows = _rows_from_cells(_iter_result_cells_stream(source, strict=True), strict=True)
    first = datetime(year, 1, 1)
    end = datetime(year + 1, 1, 1)
    expected = first
    step = None
    loss_total = 0.0
    samples = {name: [[] for month in range(12)] for name in _CHANNELS}
    for count, (headers, row) in enumerate(rows, 1):
        stamp = row[0]
        if count == 1:
            indices = {name: headers.index(name) for name in _CHANNELS}
            loss_index = headers.index("EACOhmL") if "EACOhmL" in headers else None
        if count == 2:
            step = (stamp - first).total_seconds() / 60
            if step not in SUPPORTED_ANNUAL_STEPS or (declared and declared != step):
                raise _Unavailable("Reconcile the native interval with the supported annual time steps.")
            interval = timedelta(minutes=step)
            expected = first + interval
        if stamp != expected or stamp >= end:
            raise _Unavailable("Export the bound year from Jan 1 midnight without gaps, duplicates or extra rows.")
        for name in _CHANNELS:
            value = row[indices[name]]
            if not math.isfinite(value):
                raise _Unavailable(f"Provide finite {name} values at every interval, including overnight.")
            samples[name][stamp.month - 1].append(value)
        if loss_index is not None:
            loss_total += row[loss_index]
        if step is not None:
            expected += interval
    if step is None or expected != end:
        raise _Unavailable("Export all intervals through the end of the bound calendar year.")
    for key, value in (("rows", count), ("step_minutes", step), ("first", str(first)), ("last", str(end - interval))):
        if key in metrics and metrics[key] != value:
            raise _Unavailable("Reconcile the CSV clock and row count with the recorded annual summary.")
    if metrics.get("complete_year", True) is not True:
        raise _Unavailable("Verify complete annual coverage in the recorded run.")
    totals = {}
    channels = {}
    for name, months in samples.items():
        factor = interval_energy_factor(units[name], step)
        totals[name] = [Decimal(str(math.fsum(values) * factor)).quantize(_PRECISION) for values in months]
        channels[name] = {"unit": units[name], "integration": "power_times_step_hours" if energy_unit_scale(units[name])[1]
                          else "interval_energy_once"}
    inverter, grid = (totals[name] for name in _CHANNELS)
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
               "balance": "EOutInv minus signed E_Grid (including night imports); not a measure of cable loss.",
               "precision": "Annual totals sum the monthly boundaries rounded to six decimals in kWh."}
    loss_factor = interval_energy_factor(units.get("EACOhmL", ""), step)
    recorded_loss = metrics.get("ac_cable_loss_kwh")
    if (loss_factor and type(recorded_loss) in (int, float) and math.isfinite(loss_total)
            and math.isclose(loss_total * loss_factor, recorded_loss, rel_tol=1e-10, abs_tol=1e-6)):
        details["verified_loss_channel"] = "EACOhmL"
    return ("\n".join(output) + "\n").encode("ascii"), details


def monthly_ac(inventory, identity, result, spec, context):
    """Hash the stream actually parsed, in addition to checking its confined snapshot."""
    try:
        snap, expected = _binding(inventory, identity, result, context)
        metrics = mapping(result.get("metrics"))
        year = _year(identity, result, spec, metrics)
        _, prefix = inventory.workspace.scan(snap.relative, expected=snap, prefix=65536)
        if not re.search(rb"^\s*date[;,]", prefix, re.I | re.M):
            raise _Unavailable("Supply a native date header within the verified CSV context prefix.")
        _check_csv(prefix, expected)
        checksum = hashlib.sha256()

        def lines(stream):
            for index, raw in enumerate(stream):
                checksum.update(raw)
                yield raw.decode("utf-8" if index else "utf-8-sig", errors="replace")

        try:
            with inventory.workspace.read(snap.relative) as stream:
                data, details = _aggregate(lines(stream), year, metrics)
            if checksum.hexdigest() != snap.sha256:
                raise AssetChanged("Target CSV changed during monthly aggregation")
        finally:
            inventory.workspace.scan(snap.relative, expected=snap)
        return data, {**details, "source_csv": snap.relative, "source_sha256": snap.sha256}
    except AssetChanged:
        raise
    except _Unavailable as exc:
        return None, {"reason": str(exc)}
    except (ValueError, TypeError, ArithmeticError, csv.Error):
        return None, {"reason": "Check the run binding, native CSV context, timestamps, units and numeric cells."}
