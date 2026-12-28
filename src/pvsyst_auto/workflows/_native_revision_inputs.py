"""Read one native engineering revision, including its verified hourly result."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import hashlib
import io
import json
import math
import re

from pvsyst_auto.engineering.comparison import build_project_handoff
from pvsyst_auto.native.csv_reader import _iter_result_cells_stream, _rows_from_cells
from pvsyst_auto.project.paths import project_name, variant_id
from pvsyst_auto.results import IRRAD_UNIT_KIND, POWER_UNIT_KIND

from ._handover_files import delivery_filename, digest
from ._handover_inputs import _check_csv, _check_pdf
from ._revision_assets import bind_assets, required
from ._revision_geometry import SCOPE as FIXED_TILT_SCOPE


def _unique_object(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate run manifest field")
    return record


def _year(run):
    requested, metrics = run["year"], run["metrics"]
    generic = run["output_definition"]["generic_reference"]
    if type(requested) is not int or not 1969 <= requested <= 2068 or type(generic) is not bool:
        raise ValueError("Invalid revision year")
    year = 1990 if generic else requested
    if generic and (requested == year or "simulated_year" not in run or "requested_year" not in metrics):
        raise ValueError("Missing generic reference-year binding")
    for value, expected in ((run.get("simulated_year", requested), year), (metrics["year"], year),
                            (metrics.get("requested_year", requested), requested)):
        if type(value) is not int or value != expected:
            raise ValueError("Inconsistent native year")
    return year


def read_run(inventory, manifest_name):
    snap, raw = inventory.add("run_manifest", "Results", manifest_name, ".json", archive=False,
                              capture=True, found_state="reference_only")
    if not snap:
        raise ValueError("Missing run manifest")
    run = json.loads(raw, object_pairs_hook=_unique_object)
    if (run["operation"] != "engineering_revision" or run["dry_run"] is not False
            or type(run["schema_version"]) is not int or run["schema_version"] != 1
            or run["status"] not in ("completed", "needs_review") or run["stage"] != "completed"
            or run["native_consumption_verified"] is not True
            or run.get("scope") not in (None, "brownfield_repowering", FIXED_TILT_SCOPE)
            or run.get("database_references") != [] or run.get("baseline_database_references")
            or any(run.get(key) for key in ("sharding_summary", "runs", "scenarios", "comparison",
                                           "baseline_vs_revised", "load_binding", "storage_output"))
            or set(run["artifacts"]) != {"manifest", "sfi", "csv", "pdf"}
            or set(run["result_files"]) != {"csv", "pdf"}):
        raise ValueError("Expected a single completed workspace revision")
    if not re.fullmatch(r"(?:PVsyst(?:CLI)? )?[vV]?[0-9]+(?:\.[0-9]+){1,3}(?: \(rev\. [0-9]+\))?", run["cli_version"]):
        raise ValueError("Unrecognized CLI version")
    locator = inventory.workspace.bind("Results", run["artifacts"]["manifest"], ".json")
    if locator != snap.relative:
        raise ValueError("Wrong manifest filename")
    project, variant = project_name(run["working_project"]), variant_id(run["working_variant"])
    return run, {"kind": "engineering_revision", "project": project, "variant": variant,
                 "year": _year(run), "run_manifest_sha256": snap.sha256}


def _hourly(data, run, year):
    metrics = run["metrics"]
    first, end = datetime(year, 1, 1), datetime(year + 1, 1, 1)
    step = timedelta(hours=1)
    rows = (end - first) // step
    if (metrics["complete_year"] is not True or metrics.get("first", str(first)) != str(first)
            or metrics.get("last", str(end - step)) != str(end - step)):
        raise ValueError("Incomplete annual metrics")
    for count, expected in ((run["hourly_rows"], rows), (metrics["rows"], rows), (metrics["step_minutes"], 60)):
        if type(count) is not int or count != expected:
            raise ValueError("Expected a complete hourly run")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    stream = io.StringIO(text, newline="")
    reader = csv.reader(stream, delimiter=";", strict=True)
    context_names = {key.casefold() for key in run["native_context"]}
    for headers in reader:
        if not headers:
            continue
        label = headers[0].strip().casefold()
        if label == "date":
            break
        if label in context_names and headers[0].strip() not in run["native_context"]:
            raise ValueError("Ambiguous native CSV identity")
    else:
        raise ValueError("Missing native CSV header")
    headers = [name.strip() for name in headers]
    units = [unit.strip() for unit in next(reader)]
    if (len(headers) != len(units) or units[0] or not all(headers)
            or len(set(map(str.casefold, headers))) != len(headers) or headers[1:] != run["numeric_columns"]):
        raise ValueError("Wrong native output columns")
    by_name = dict(zip(headers, units))
    power_columns = {"EArray", "E_Grid", "IL_Pmax"} | (by_name.keys() & {
        "EOutInv", "EMVTrfL", "EHVTrfL", "EACOhmL", "EMVOhmL", "EHVOhmL"})
    if (by_name["GlobInc"] not in IRRAD_UNIT_KIND or by_name["PR"] not in ("ratio", "%")
            or any(by_name[name] not in POWER_UNIT_KIND for name in power_columns)):
        raise ValueError("Unexpected native output units")
    stream.seek(0)
    expected = first
    cells = _iter_result_cells_stream(stream, strict=True)
    for columns, row in _rows_from_cells(cells, strict=True):
        if (columns != headers or row[0] != expected or expected >= end
                or not all(math.isfinite(value) for value in row[1:])):
            raise ValueError("Invalid native result row")
        expected += step
    if expected != end:
        raise ValueError("Incomplete native result")
    return dict(zip(headers[1:], units[1:]))


def sfi_definition(data, name):
    """Read the actual native request, never substitute a preset for a delivered SFI."""
    delivery_filename(name, ".SFI")
    lines = [line.strip() for line in data.decode("utf-8-sig").splitlines()]
    if not lines or lines[0] != "PVObject_=pvSimulFile" or lines[-1] != "End of TSimulFich":
        raise ValueError("Invalid SFI output definition")
    fields = {}
    for line in lines[1:-1]:
        key, _, value = line.partition("=")
        key = key.strip().casefold()
        if key in fields:
            raise ValueError(f"Ambiguous SFI field: {key}")
        fields[key] = value.strip()
    variables = fields.get("varidentwr", "").removesuffix(",").split(",")
    step = fields.get("typevalw", "").lower()
    unit = {"uikW": "kW", "uiW": "W"}.get(fields.get("units", "").partition(",")[0])
    if (step not in ("hour", "subhour") or not unit or fields.get("filenamewr") != "results.CSV"
            or fields.get("separator") != "$003B" or fields.get("decimalsep") != "$002E"
            or len(set(map(str.casefold, variables))) != len(variables)
            or any(not re.fullmatch(r"vi[A-Za-z0-9_]+", variable) for variable in variables)):
        raise ValueError("Require unambiguous SFI variables, hour/subhour time step and explicit W or kW units")
    return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "variables": variables,
            "time_step": step, "power_unit": unit}


def check_sfi_columns(definition, units):
    requested = {variable[2:].casefold() for variable in definition["variables"]}
    if (not units or any(name.casefold() not in requested for name in units)
            or any(name not in units for name in ("E_Grid", "EOutInv") if name.casefold() in requested)):
        raise ValueError("SFI variables disagree with recorded CSV columns; check E_Grid and EOutInv")
    for name in ("E_Grid", "EOutInv", "EArray", "IL_Pmax"):
        if name in units and units[name] != definition["power_unit"]:
            raise ValueError(f"SFI power unit disagrees with the recorded {name} unit")


def require_completed_dispatch(response):
    if (not isinstance(response, dict) or response.get("status") not in (None, "completed", "needs_review")
            or response.get("returncode", 0) or response.get("exit_code", 0)
            or response.get("pending") or response.get("uncertain")):
        raise ValueError("Native run pending or uncertain; inspect the original execution, do not retry")


def bind_outputs(inventory, run, identity):
    artifacts, hashes = run["artifacts"], run["result_files"]
    definition = run["output_definition"]
    name = delivery_filename(definition["name"], ".SFI")
    if inventory.workspace.bind("Models", artifacts["sfi"], ".SFI") != "Models/" + name:
        raise ValueError("Conflicting SFI filename")
    _, sfi = required(inventory, "sfi", "Models", name, ".SFI", definition["sha256"], capture=True)
    observed = sfi_definition(sfi, name)
    variables = definition["variables"]
    if (not isinstance(variables, list) or observed["variables"] != list(dict.fromkeys(variables))
            or observed["time_step"] != "hour" or definition.get("time_step", "hour") != "hour"):
        raise ValueError("Conflicting native output definition")
    required(inventory, "pdf", "Results", artifacts["pdf"], ".pdf", hashes["pdf"], prefix=8, check_prefix=_check_pdf)
    snap, data = required(inventory, "csv", "Results", artifacts["csv"], ".csv", hashes["csv"], capture=True)
    if digest(run["metrics"]["sha256"]) != snap.sha256:
        raise ValueError("Conflicting native result checksum")
    project, variant = identity["project"], identity["variant"]
    context = _check_csv(data, {"Project": project, "Simulation variant": project[:-4] + "." + variant,
                                "Geographical Site": run["input_assets"]["site"]["name"],
                                "Weather data": run["input_assets"]["meteo"]["name"]})
    if context != run["native_context"]:
        raise ValueError("Wrong recorded CSV context")
    units = _hourly(data, run, identity["year"])
    return context, {**observed, "generic_reference": definition["generic_reference"],
                     "columns": list(units), "units": units}


def verify_run(store, inventory, manifest_name, run, identity, load_run):
    from ._revision_delivery import _saved_inputs_match

    bind_assets(store, inventory, run, identity)
    loaded = load_run(store, manifest_name, project=identity["project"], variant=identity["variant"])
    if loaded != run:
        raise ValueError("Run manifest changed during validation")
    handoff = loaded["input_handoff"]
    current = build_project_handoff(store, project=identity["project"], variant=identity["variant"],
                                    declarations=handoff.get("declarations"))
    if (current["status"] == "blocked" or handoff["status"] not in ("ready", "needs_review")
            or not _saved_inputs_match(current["saved"], handoff["saved"])):
        raise ValueError("Saved inputs differ from the native run")
    return loaded
