"""Direct, workspace-scoped engineering operations."""

from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import wraps
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import MappingProxyType
from uuid import uuid4
from zipfile import BadZipFile

from . import domain, intake, verify
from .domain import require
from .intake.bundle import json_object, json_value
from .native.session import NativeProvider

_ORIGINS = {"document_fact": "facts", "user_assumption": "assumptions", "system_default": "defaults"}
_ERRORS = (ValueError, TypeError, LookupError, OSError, ArithmeticError, ImportError, BadZipFile, RuntimeError, sqlite3.Error)

def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()

def _public(result):
    # Include nested exceptions, file names and user-supplied labels in the projection.
    return json.loads(re.sub("[0-9a-fA-F]{64}", "[internal]", _json(result).decode()))

def _ledger(origins=(), unverified=()):
    groups = {group: [] for group in _ORIGINS.values()}
    for item in origins:
        groups[_ORIGINS[item.kind]].append(asdict(item))
    return dict(provenance=groups, unverified_items=list(unverified))

def _ond_component_origins(details, nameplate, origins):
    if nameplate.get("three_voltage_curves") is not None:
        origins.append(domain.InputProvenance("efficiency_curve", "三电压曲线", "user_assumption", "nameplate",
                                              "三电压曲线用户假设"))
        estimate = "效率曲线采用三电压曲线用户假设"
    elif any(key.startswith("three_voltage_") for key in nameplate):
        origins.append(domain.InputProvenance("efficiency_curve", "三电压曲线", "system_default", "estimated_efficiency",
                                              "三电压曲线默认估算"))
        estimate = "效率曲线为三电压曲线默认估算"
    else:
        origins.append(domain.InputProvenance("efficiency_curve", "默认估算", "system_default", "estimated_efficiency"))
        estimate = "效率曲线为默认估算"
    for key, source in (("p_seuil_w", "default_p_seuil_w"),
                        ("effic_euro_pct", "default_effic_euro_pct"),
                        ("night_loss_w", "default_night_loss_w")):
        if key not in nameplate and details.get(key) is not None:
            note = "默认启动阈值功率（0.475% Pnom）" if key == "p_seuil_w" else None
            origins.append(domain.InputProvenance(key, str(details[key]), "system_default", source, note))
    if "terminals_per_mppt" not in nameplate and details.get("terminals_per_mppt") is not None:
        origins.append(domain.InputProvenance("terminals_per_mppt", str(details["terminals_per_mppt"]),
                                              "system_default", "default_terminals_per_mppt"))
    return estimate


def _component_ledger(details, nameplate):
    kind = details["kind"]
    note = f"由铭牌参数自建的 .{kind}" if nameplate else None
    model = details["model"] or Path(details["filename"]).stem
    origins = [domain.InputProvenance("model", model, "document_fact", details["filename"], note)]
    if not nameplate:
        source = str(details.get("data_source") or "")
        warning = (f"该 .{kind} 由铭牌参数自建（{source}），正式设计建议核实厂家官方 .{kind} 文件。"
                   if source.startswith("Nameplate,") else None)
        return _ledger(origins, (warning,) if warning else ())
    custom = nameplate.get("iam_profile") is not None
    for key, value in nameplate.items():
        if value is not None and key != "model" and not (custom and key == "iam_mode"):
            origins.append(domain.InputProvenance(key, str(value), "user_assumption", "nameplate"))
    if kind == "PAN":
        if nameplate.get("iec61853_matrix") is not None:
            origins.append(domain.InputProvenance("single_diode", "IEC 61853 矩阵校准", "user_assumption",
                                                  "nameplate", "IEC 61853 矩阵校准"))
            estimate = "单二极管参数按 IEC 61853 矩阵校准"
        elif nameplate.get("rel_eff_200_pct") is not None:
            origins.append(domain.InputProvenance("single_diode", "200 W/m² 低照度校准", "user_assumption",
                                                  "nameplate", "低照度校准"))
            estimate = "单二极管参数按 200 W/m² 低照度效率校准"
        else:
            origins.append(domain.InputProvenance("single_diode", "铭牌拟合", "system_default", "silicon_diode_fit"))
            estimate = "单二极管参数为拟合估算"
        if custom:
            estimate += "，入射角修正曲线（IAM）来自显式输入"
        else:
            mode = nameplate.get("iam_mode", "FresnelAR")
            glass = "AR 镀膜玻璃" if mode == "FresnelAR" else "普通未镀膜玻璃"
            origins.append(domain.InputProvenance("iam_profile", mode, "system_default", "PVsyst 8.1", glass))
            estimate += f"，入射角修正曲线（IAM）采用{glass}默认曲线"
        if "cells_in_series" not in nameplate:
            origins.append(domain.InputProvenance("cells_in_series", "72", "system_default", "default_cells_in_series"))
        if "technology" not in nameplate:
            origins.append(domain.InputProvenance("technology", "Si-mono", "system_default", "default_technology"))
        if "pnom_tol_low_pct" not in nameplate and "pnom_tol_up_pct" not in nameplate:
            origins.append(domain.InputProvenance("pnom_tol_pct", "0.0/+0.0%", "system_default", "default_pnom_tol"))
    elif kind == "OND":
        estimate = _ond_component_origins(details, nameplate, origins)
    else:
        source = f"{nameplate.get('chemistry', 'LFP')}_default"
        origins.append(domain.InputProvenance("battery_model", "化学体系默认参数估算", "system_default", source))
        estimate = "电池模型采用化学体系默认参数估算"
    risk = f"该 .{kind} 由铭牌参数自建，{estimate}，正式设计建议核实厂家官方 .{kind} 文件。"
    if kind == "BTR":
        risk = "储能电池模型采用化学体系默认参数估算，正式设计请核实厂家 .BTR 或电芯参数。"
    return _ledger(origins, [risk])

def _pdf_spec(pdf):
    if pdf is None or pdf is False:
        return None
    if pdf is True:
        return domain.PdfReportSpec(language="zh")
    if isinstance(pdf, dict):
        require(set(pdf) <= {"language", "pages"}, "unknown PDF report field")
        return domain.PdfReportSpec(language=pdf.get("language", "zh"), pages=tuple(pdf.get("pages") or ()))
    raise ValueError("pdf must be true, false, or an object")

def _error(message, stage, field, code="invalid_input", actual=None, limit=None, unit=None, *, retryable=None):
    error = dict(code=code, stage=stage, field=field, message=message, actual=actual, limit=limit, unit=unit)
    if retryable is not None:
        error["retryable"] = retryable
    return error

class _Missing(ValueError):
    def __init__(self, field):
        super().__init__(field)
        self.field = field


def _failure(exc, stage, field="request"):
    if isinstance(exc, _Missing):
        return dict(status="needs_input", missing_inputs=[exc.field], **_ledger())
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return dict(status="error", errors=[_error(str(exc), stage, field, "upstream_unavailable", retryable=True)],
                    **_ledger())
    code = "file_not_found" if isinstance(exc, FileNotFoundError) else "invalid_input"
    if isinstance(exc, ImportError):
        code = "capability_unavailable"
    if isinstance(exc, FileExistsError):
        code = "already_exists"
    return dict(status="error", errors=[_error(str(exc), stage, field, code)], **_ledger())


def _operation(method):
    @wraps(method)
    def call(self, workspace_root, *args, **kwargs):
        try:
            root = Path(workspace_root).resolve(strict=True)
            require(root.is_dir(), "workspace must be a directory")
            result = method(self, root, *args, **kwargs)
            return _public({**_ledger(), **result})
        except _ERRORS as exc:
            return _public(_failure(exc, method.__name__))
    return call


def _name(value):
    require(type(value) is str and 0 < len(value) <= 63 and value == value.strip()
            and not value.endswith(".") and not PureWindowsPath(value).is_reserved()
            and all(c.isprintable() and c not in '/\\:*?"<>|' for c in value), "invalid short name")
    return value


def _component_stem(model: str) -> str:
    chars = []
    for char in model:
        char = "-" if char in '/\\:*?"<>|' else char
        if char == "-" and chars and chars[-1] == "-":
            continue
        chars.append(char)
    stem = "".join(chars).strip().rstrip(". ")
    return _name(stem)


def _path(root, name, *, internal=False):
    require(type(name) is str and name and not PureWindowsPath(name).anchor, "use a workspace-relative path")
    return checked_workspace_path(root, name.replace("\\", "/").split("/"), internal=internal)


def checked_workspace_path(root: Path, parts: list[str], *, internal: bool = False) -> Path:
    require(internal or parts[0].casefold() != ".pvsyst", "reserved workspace directory")
    path = root
    for part in parts:
        require(part and part == part.rstrip(". ") and not PureWindowsPath(part).is_reserved()
                and all(c.isprintable() and c not in ':<>"|?*' for c in part), "invalid workspace path")
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        linked = stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (
            stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT,
        )
        require(not linked and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)),
                "linked or special workspace path")
    resolved = path.resolve()
    require(resolved.is_relative_to(root) and (internal or not resolved.is_relative_to(root / ".pvsyst")),
            "path outside workspace")
    return path


def publish_new_file(temporary: Path, path: Path, data: bytes) -> None:
    """Link the staged bytes, or reserve the destination exclusively on other filesystems."""
    try:
        os.link(temporary, path)
        return
    except FileExistsError:
        raise
    except OSError:
        pass
    # Only clean up a file we successfully created, including on a failed flush.
    out = path.open("xb")
    try:
        with out:
            if out.write(data) != len(data):
                raise OSError("incomplete workspace write")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _publish(path, data, *, update=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        if update:
            os.replace(temporary, path)
        else:
            publish_new_file(temporary, path, data)
    finally:
        temporary.unlink(missing_ok=True)


def _page(items, offset, limit):
    require(type(offset) is int and offset >= 0 and type(limit) is int and limit > 0, "invalid page")
    return items[offset:offset + limit]


def _reference(value):
    if isinstance(value, dict):
        value = next((value[k] for k in ("path", "file", "model", "csv", "met") if value.get(k)), None)
    require(type(value) is str and value.strip(), "missing file or catalog reference")
    return value


def _inspect(files, root, paths):
    require(paths, "supply at least one file")
    documents, inventory, parameters, warnings = [], [], [], []
    tables, polygons, conflicts = [], [], []
    for name in paths:
        path = _path(root, name)
        extension = path.suffix.lower()
        data = path.read_bytes()
        inventory.append(dict(path=name, size_bytes=len(data), kind=extension[1:]))
        if extension in (".pan", ".ond", ".btr"):
            component = files.inspect_component(path)
            component["path"] = name
            parameters.append(component)
            warnings.extend(component["warnings"])
        if extension == ".sit":
            parameters.append(dict(path=name, **files.inspect_site(data)))
        elif extension == ".json" and not path.name.lower().endswith(("station.json", "tariff.json", "spec.json")):
            parameters.append(dict(path=name, value=json_value(data)))
        else:
            documents.append(intake.Document(path.name, extension[1:], "1", data))
    if documents:
        packet = intake.inspect_documents("inspection", tuple(documents))
        for item in packet.decoded:
            name = item.document.name
            warnings.extend(gap.detail for gap in item.gaps)
            if item.drawing:
                polygons.extend(dict(file=name, **asdict(ring)) for ring in item.drawing.rings)
            if item.format in ("table", "xlsx", "register", "leads"):
                tables.append(dict(file=name, rows=item.view.splitlines()))
            elif not item.machine and item.view:
                parameters.append(dict(file=name, text=item.view))
            if item.series:
                parameters.append(dict(file=name, intervals=len(item.series.timestamps_utc),
                                       cadence_seconds=item.series.cadence_seconds))
            parameters.extend(dict(file=name, field=f.field, value=f.normalized, unit=f.unit,
                                   locator=f.locator) for f in item.facts)
            parameters.extend(dict(file=name, **asdict(t)) for t in item.tariffs)
        conflicts = [dict(code=c.code, message=c.remedy) for c in packet.conflicts]
    origins = [domain.InputProvenance("file", Path(n).name, "document_fact", Path(n).name) for n in paths]
    return dict(status="ok", files=inventory, extracted_parameters=parameters, tables=tables, dxf_polygons=polygons,
                conflicts=conflicts, missing_inputs=[], warnings=warnings, **_ledger(origins))


def _merge(base, changes):
    result = dict(base)
    for key, value in changes.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            # A new file or a change of representation replaces the old parameters.
            old = result[key]
            if key in ("module", "inverter") and value.keys() & {"path", "file", "model"}:
                if _reference(value) != _reference(old):
                    old = {}
            elif key == "weather" and (value.get("provider") != old.get("provider") or
                                        value.keys() & {"path", "file", "csv", "met"}):
                old = {}
            elif key == "horizon" and (value.get("provider") != old.get("provider") or
                                        (value.keys() - old.keys()) & {"enabled", "points_deg", "dem"}):
                old = {}
            elif key == "storage" and "battery" in value and value.get("battery") != old.get("battery"):
                old = dict(old)
                old["battery"] = None
            elif key == "ac_wiring" and ("loss_fraction" in value) != ("loss_fraction" in old):
                old = {}
            value = _merge(old, value)
        result[key] = value
    return result


def _pricing(root, supplied):
    if supplied is None:
        return None
    if isinstance(supplied, str):
        supplied = {"path": supplied}
    data = dict(supplied)
    source = data.pop("path", None) or data.pop("file", None)
    if source:
        path = _path(root, source)
        values = json_object(path.read_bytes())
        file_fields = {key: path.name for key in values if key not in data}
        data = {**values, **data, "sources": file_fields}
    verify.pricing_spec(data)
    return data


def _geometry(data):
    result = []
    for index, plane in enumerate(data, 1):
        plane = dict(plane)
        plane.setdefault("plane_id", f"plane-{index}")
        if "length_m" in plane:
            require("depth_m" not in plane, "choose one depth dimension")
            plane["depth_m"] = plane.pop("length_m")
        if "dxf" in plane:
            require("source_file" not in plane, "choose one geometry source file")
            plane["source_file"] = plane.pop("dxf")
        result.append(plane)
    return result


def _site(files, root, value):
    if not value:
        return {}, None
    path = None
    if isinstance(value, str) or "path" in value or "file" in value:
        ref = _reference(value)
        try:
            path = _path(root, ref) if ref.lower().endswith(".json") else files.station_file(root, ref, ".sit")
            data = path.read_bytes()
        except FileNotFoundError as exc:
            raise _Missing("site") from exc
        value = files.inspect_site(data) if path.suffix.lower() == ".sit" else json_object(data)
    site = dict(value)
    site.pop("type", None)
    for alias, key in (("site", "name"), ("offset", "utc_offset_minutes"), ("altitude", "elevation_m")):
        if alias in site:
            site[key] = site.pop(alias)
    return site, path


def _missing_equipment(design):
    missing = []
    for i, array in enumerate(design.get("subarrays") or [{}]):
        require(type(array) is dict, f"subarrays[{i}] must be an object")
        for key in ("module", "inverter"):
            if not array.get(key, design.get(key)):
                missing.append(f"subarrays[{i}].{key}" if design.get("subarrays") else key)
    return missing


def _missing(design, site, planes):
    missing = _missing_equipment(design)
    if not design.get("weather"):
        missing.append("weather")
    if not site:
        missing.append("site")
    else:
        missing.extend(f"site.{key}" for key in ("latitude", "longitude", "elevation_m", "utc_offset_minutes")
                       if site.get(key) is None)
    if not planes and not any(Path(f).suffix.lower() == ".dxf" for f in design.get("documents", ())):
        missing.append("geometry")
    for i, plane in enumerate(planes):
        if plane.get("boundary") or plane.get("source_file"):
            continue
        prefix = "geometry" if len(planes) == 1 else f"geometry[{i}]"
        missing.extend(f"{prefix}.{key}" for key in ("width_m", "depth_m") if plane.get(key) is None)
    return missing


def _bounds(planes, wiring, design):
    errors = []
    for i, plane in enumerate(planes):
        prefix = "geometry" if len(planes) == 1 else f"geometry[{i}]"
        for key, low, high, unit in (("width_m", 0, None, "m"), ("depth_m", 0, None, "m"),
                                     ("tilt_deg", 0, 90, "deg"), ("azimuth_deg", -180, 180, "deg")):
            actual = plane.get(key)
            if type(actual) in (int, float) and (actual <= low if high is None else not low <= actual <= high):
                errors.append(_error("Outside the physical range", "geometry", f"{prefix}.{key}",
                                     "invalid_geometry", actual, low if high is None else [low, high], unit))
    for key, actual in wiring.items():
        if type(actual) in (int, float) and key != "topology" and actual <= 0:
            errors.append(_error("Expected a positive value", "electrical", "wiring." + key,
                                 "invalid_wiring", actual, 0, "kWp" if key == "target_kwp" else "count"))
    limit = design.get("export_limit_kw")
    if limit is not None and limit < 0:
        errors.append(_error("Negative export limit", "grid", "export_limit_kw", "invalid_limit", limit, 0, "kW"))
    return errors


def _source_file(files, root, key, role, ref):
    try:
        if role in ("PAN", "OND", "BTR"):
            path = files.resolve_component(root, ref, role)
            require(any(path.is_relative_to(base) for base in files.roots(root)), "unknown component library")
        elif key == "weather" and Path(ref).suffix.lower() in ("", ".met"):
            path = files.station_file(root, ref, ".met")
        else:
            path = _path(root, ref)
        return intake.Document(path.name, role, "1", path.read_bytes())
    except FileNotFoundError as exc:
        raise _Missing(key) from exc


def _documents(files, root, data, planes, retained):
    documents = {}
    for key, role in (("weather", "weather"), ("load", "load")):
        if not data.get(key):
            continue
        ref = _reference(data[key])
        documents[key] = retained.get(key) or _source_file(files, root, key, role, ref)
    paths = {p["source_file"]: "dxf" for p in planes if p.get("source_file")}
    for name in data.get("documents", ()):
        paths.setdefault(name, Path(name).suffix[1:])
    for ref, kind in paths.items():
        if ref in retained:
            documents[ref] = retained[ref]
        else:
            path = _path(root, ref)
            documents[ref] = intake.Document(path.name, kind, "1", path.read_bytes())
    for plane in planes:
        if plane.get("source_file"):
            plane["source_file"] = documents[plane["source_file"]].name
    return documents


def _device_asset(doc, assets):
    identity = doc.extension, doc.data
    if identity in assets:
        return assets[identity]
    # Distinct files from different folders may have the same basename.
    names = {d.name.casefold() for d in assets.values()}
    name = doc.name
    index = 2
    while name.casefold() in names:
        name = f"{index}-{doc.name}"
        index += 1
    assets[identity] = replace(doc, name=name) if name != doc.name else doc
    return assets[identity]


def _auto_battery(files, storage):
    energy = float(storage["energy_kwh"])
    module_energy = energy / 10 if energy >= 50 else energy
    power = max(float(storage.get("power_kw", 0) or 0), float(storage.get("max_charge_kw", 0) or 0),
                float(storage.get("max_discharge_kw", 0) or 0))
    voltage = 51.2
    capacity = module_energy * 1000 / voltage
    module_count = 10 if energy >= 50 else 1
    requested_current = power * 1000 / (voltage * module_count)
    charge = max(0.5 * capacity, requested_current)
    discharge = max(1.0 * capacity, requested_current)
    plate = dict(model="Auto_LFP_Pack", manufacturer="pvsyst-auto", chemistry="LFP",
                 nominal_voltage_v=voltage, energy_kwh=module_energy, max_charge_current_a=charge,
                 max_discharge_current_a=discharge)
    return files.create_component("BTR", plate)


def _device_documents(files, root, data, retained, documents):
    # Keep each selector as a revision key. Aliases of a file share one evidence asset.
    assets = {(d.extension, d.data): d for d in documents.values() if d.extension in ("pan", "ond", "btr")}
    references = []
    arrays = []
    for i, array in enumerate(data.get("subarrays") or [{}]):
        resolved = dict(array)
        for label, role in (("module", "PAN"), ("inverter", "OND")):
            value = array.get(label, data.get(label))
            ref = _reference(value)
            path = f"subarrays[{i}].{label}" if data.get("subarrays") else label
            key = f"{role}:{ref}" if data.get("subarrays") else label
            doc = documents.get(key) or retained.get((role, ref))
            if doc is None:
                doc = _source_file(files, root, path, role, ref)
            doc = _device_asset(doc, assets)
            documents[key] = doc
            if data.get("subarrays"):
                resolved[label] = doc.logical_id
                references.append(intake.component_reference(value, role, path, source_id=doc.logical_id))
        arrays.append(resolved)
    if data.get("subarrays"):
        data = dict(data, subarrays=arrays)
    storage = data.get("storage")
    if storage is None:
        return data, tuple(references), (), ()
    return _battery_document(files, root, data, retained, documents, assets, references)


def _battery_document(files, root, data, retained, documents, assets, references):
    storage = data["storage"]
    require(isinstance(storage, dict), "storage must be an object")
    origins, risks = (), ()
    if storage.get("battery") is not None:
        ref = _reference(storage["battery"])
        doc = retained.get(("BTR", ref)) or _source_file(files, root, "storage.battery", "BTR", ref)
        doc = _device_asset(doc, assets)
        references.append(intake.component_reference(storage["battery"], "BTR", "storage.battery",
                                                     source_id=doc.logical_id))
    elif storage.get("energy_kwh") is not None:
        doc = retained.get("battery") or intake.Document("Auto_LFP_Pack.BTR", "BTR", "1",
                                                        _auto_battery(files, storage))
        references.append(domain.ComponentRef("BTR", doc.logical_id))
        origins = (domain.InputProvenance("storage.battery", doc.logical_id, "system_default", doc.name),)
        risks = ("储能电芯采用自动生成的默认磷酸铁锂（LFP）模型，正式设计请核实厂家 .BTR 或电芯参数",)
    else:
        return data, tuple(references), (), ()
    documents["battery"] = doc
    resolved = dict(data, storage=dict(storage, battery=doc.logical_id))
    return resolved, tuple(references), origins, risks


def _retained(previous, changes):
    result = {}
    invalidate_weather = bool({"weather", "site", "horizon"} & set(changes))
    for key, doc in previous.documents.items():
        if key in ("module", "inverter"):
            if key not in changes:
                ref = _reference(previous.metadata["design"][key])
                result[doc.extension.upper(), ref] = doc
        elif key.startswith(("PAN:", "OND:", "BTR:")):
            role, _, ref = key.partition(":")
            result[role, ref] = doc
        elif key == "battery":
            if "storage" not in changes:
                battery = previous.metadata["design"].get("storage", {}).get("battery")
                if battery is not None:
                    result["BTR", _reference(battery)] = doc
                else:
                    result["battery"] = doc
        elif key not in changes and not (key == "weather" and invalidate_weather):
            result[key] = doc
    return result


def _physical_spec(data, site, wiring, planes, references):
    # A unique drawing outline supplies the implicit plane for a detailed design.
    raw = dict(data, geometry=planes or [{}])
    geometry = intake.parse_geometry(raw["geometry"])
    features = intake.parse_features(raw, geometry=geometry, references=references)
    if not features and not planes:
        geometry = ()
    params = {k: data[k] for k in ("total_quantity", "export_limit_kw", "approved_capacity_kw",
                                    "wiring_loss", "mismatch", "min_cell_c", "max_cell_c") if k in data}
    params.update({k: v for k, v in data.get("losses", {}).items() if k in ("wiring_loss", "mismatch")})
    temperatures = data.get("temperatures", {})
    require(temperatures.keys() <= {"min_cell_c", "max_cell_c"}, "unknown temperatures field")
    params.update(temperatures)
    inverter = data.get("inverter")
    if not data.get("subarrays") and isinstance(inverter, dict):
        params.update({k: inverter[k] for k in ("imax_mppt_a", "isc_max_mppt_a") if k in inverter})
    if features:
        params.update(features=features, provenance=tuple(intake.feature_origins(features, raw)))
    cls = domain.DetailedDesignSpec if features else domain.DirectDesignSpec
    return cls(data.get("scope", site["name"]), data.get("family", "fixed_ground"), site=domain.SiteSpec(**site),
               geometry=geometry, wiring=intake.parse_wiring(wiring, target_kwp=data.get("target_kwp")), **params)


def _local_weather_site(files, root, weather, site_ref, retained):
    if site_ref or not weather or (isinstance(weather, dict) and "provider" in weather):
        return site_ref, None, None
    ref = _reference(weather)
    if Path(ref).suffix.lower() not in (".epw", ".csv"):
        return site_ref, None, None
    doc = retained.get("weather") or _source_file(files, root, "weather", "weather", ref)
    if intake.is_epw(doc.data):
        site = intake.extract_epw_site(doc.data)
    elif intake.is_tmy3(doc.data):
        site = intake.extract_tmy3_site(doc.data)
    else:
        return site_ref, None, None
    return site, Path(doc.name), doc


def _online_weather(root, data, site, retained):
    weather = data.get("weather")
    if not isinstance(weather, dict) or "provider" not in weather:
        return data, retained, (), ()
    require(site, "missing site for online weather")
    if retained.get("weather") is not None:
        return dict(data, weather=retained["weather"].name), retained, (), ()
    cache = root / ".pvsyst" / "weather_cache"
    explicit_horizon = data.get("horizon")
    active = explicit_horizon is not None and explicit_horizon != {"enabled": False}
    spec = dict(weather)
    spec.pop("site", None)
    if spec.get("horizon") == "pvgis":
        require(explicit_horizon in (None, {"provider": "pvgis"}), "weather.horizon conflicts with design.horizon")
    res = intake.acquire_online_weather(spec, site=site, external_horizon_active=active, cache_dir=cache)
    doc = intake.Document(res.filename, "weather", "1", res.csv_bytes)
    kept = dict(retained)
    kept["weather"] = doc
    resolved = dict(data, weather=res.filename)
    warnings = tuple(res.warnings)
    origins = (domain.InputProvenance("weather", res.filename, "document_fact", res.source_label,
                                     "缓存命中" if res.cache_hit else "在线拉取并缓存"),)
    if res.horizon_profile is not None:
        resolved["horizon"] = {"name": res.horizon_profile.name,
                               "points_deg": [list(point) for point in res.horizon_profile.points_deg]}
        origins += (domain.InputProvenance("horizon", res.horizon_profile.name, "document_fact", res.source_label,
                                           "缓存命中" if res.cache_hit else "在线拉取并缓存"),)
    return resolved, kept, origins, warnings


def _resolve_pvgis_horizon(root, data, site, weather_origins, weather_warnings):
    horizon = data.get("horizon")
    if not (isinstance(horizon, dict) and horizon.get("provider") == "pvgis"):
        return data, weather_origins, weather_warnings
    require(site, "missing site for PVGIS horizon")
    require(set(horizon) <= {"provider", "name"}, "unknown PVGIS horizon field")
    hz = intake.acquire_pvgis_horizon(latitude=site["latitude"], longitude=site["longitude"],
                                      name=horizon.get("name"), cache_dir=root / ".pvsyst" / "weather_cache")
    resolved = dict(data, horizon={"name": hz.profile.name,
                                   "points_deg": [list(point) for point in hz.profile.points_deg]})
    origin = domain.InputProvenance("horizon", hz.profile.name, "document_fact", hz.source_label,
                                    "缓存命中" if hz.cache_hit else "在线拉取并缓存")
    return resolved, weather_origins + (origin,), weather_warnings + tuple(hz.warnings)


def _form_context(files, root, data, retained):
    weather = data.get("weather")
    site_ref = data.get("site") or (weather.get("site") if isinstance(weather, dict) else None)
    site_ref, local_path, local_doc = _local_weather_site(files, root, weather, site_ref, retained)
    online = isinstance(weather, dict) and "provider" in weather
    if weather and not online and not site_ref and Path(_reference(weather)).suffix.lower() == ".met":
        site_ref = str(Path(_reference(weather)).with_suffix(".sit"))
    site, site_path = _site(files, root, site_ref)
    if local_doc is not None:
        retained = dict(retained, weather=local_doc)
    return site, local_path or site_path, retained


def _form_documents(files, root, data, retained, site, site_path, planes):
    documents = _documents(files, root, data, planes, retained)
    resolved, references, origins, risks = _device_documents(files, root, data, retained, documents)
    spec = _physical_spec(resolved, site, data.get("wiring") or {}, planes, references)
    if documents["weather"].extension == "met":
        if "site" in retained:
            documents["site"] = retained["site"]
        else:
            if site_path is None or site_path.suffix.lower() != ".sit":
                site_path = files.station_file(root, Path(documents["weather"].name).stem, ".sit")
            documents["site"] = intake.Document(site_path.name, "SIT", "1", site_path.read_bytes())
    return spec, documents, origins, risks


def _form(files, root, data, retained, inherited=()):
    site, site_path, retained = _form_context(files, root, data, retained)
    geometry = data.get("geometry") or []
    planes = _geometry([geometry] if isinstance(geometry, dict) else geometry)
    wiring = data.get("wiring") or {}
    sizes = dict(wiring, target_kwp=data["target_kwp"]) if "target_kwp" in data else wiring
    errors = _bounds(planes, sizes, data)
    if errors:
        return dict(status="error", errors=errors)
    if missing := _missing(data, site, planes):
        return dict(status="needs_input", missing_inputs=missing)
    site.setdefault("name", "Site")
    resolved, retained, origins, warnings = _online_weather(root, data, site, retained)
    resolved, origins, warnings = _resolve_pvgis_horizon(root, resolved, site, origins, warnings)
    spec, documents, device_origins, risks = _form_documents(files, root, resolved, retained, site, site_path, planes)
    prepared = verify.prepare(files, spec, documents)
    external = origins + device_origins
    replaced = {item.parameter for item in external}
    sources = tuple(item for item in _source_origins(prepared, site_path, site, resolved, inherited)
                    if item.parameter not in replaced and
                    not ("horizon" in replaced and item.parameter.startswith("horizon.")))
    prepared = replace(prepared, provenance=sources + external, warnings=prepared.warnings + warnings,
                       unverified_items=prepared.unverified_items + risks)
    return prepared, documents, spec, {**resolved, "site": site}


def _explicit_plane_keys(data):
    raw = data.get("geometry")
    planes = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, (list, tuple)) else ())
    explicit = set()
    for index, plane in enumerate(planes, 1):
        if not isinstance(plane, dict):
            continue
        pid = plane.get("plane_id", f"plane-{index}")
        prefix = "geometry." if len(planes) == 1 else f"geometry.{pid}."
        for key in ("azimuth_deg", "tilt_deg"):
            if key in plane and plane[key] is not None:
                explicit.add(prefix + key)
    return explicit


def _source_origins(packet, path, site, data, inherited):
    prior = {(p.parameter, p.value): p for p in inherited}
    explicit = _explicit_plane_keys(data)
    for item in packet.provenance:
        if item.parameter.startswith("site."):
            if path and item.parameter[5:] in site:
                item = replace(item, kind="document_fact", source=path.name)
            elif not path:
                item = prior.get((item.parameter, item.value), item)
        if item.parameter == "family" and not data.get("family"):
            item = replace(item, kind="system_default", source="default_family")
        if item.parameter in explicit and item.kind == "system_default":
            item = replace(item, kind="user_assumption", source="user_input")
        yield item


def _missing_wiring(design):
    if design.wiring.topology:
        return []
    arrays = design.features.subarrays if isinstance(design, domain.DetailedDesignSpec) else ()
    if not arrays and len(design.geometry) > 1:
        return ["wiring.topology"]
    missing = []
    for item in arrays or (design,):
        wiring = item.wiring
        if not (wiring.topology or item.total_quantity or wiring.target_kwp or wiring.module_count or
                wiring.modules_per_string and wiring.strings_per_mppt and wiring.inverter_count):
            missing.append(f"subarrays.{item.id}.target_kwp" if arrays else "target_kwp")
    return missing


def _study(root, study):
    return _path(root, f".pvsyst/studies/{_name(study)}", internal=True)


def _run_path(root, run_id):
    study, _, number = _name(run_id).rpartition("-")
    require(study and number.isdecimal(), "invalid run name")
    return _path(root, f".pvsyst/studies/{study}/{run_id}.zip", internal=True)


def _load(root, run_id):
    run, = verify.read_runs(_run_path(root, run_id).read_bytes())
    require(run.metadata["run_id"] == run_id, "saved run name mismatch")
    return run


def _saved_run(root, run_id, artifact):
    if artifact is None:
        return _load(root, run_id)
    runs = verify.read_runs(_path(root, artifact).read_bytes())
    require(len(runs) == 1, "select a single-run archive")
    return runs[0]


def _study_state_path(root, study):
    return _path(root, f".pvsyst/studies/{_name(study)}/study_state.json", internal=True)


def _load_study_state(root, study):
    path = _study_state_path(root, study)
    return json_object(path.read_bytes()) if path.is_file() else None


def _save_study_state(root, study, state):
    _publish(_study_state_path(root, study), _json(_public(state)), update=True)


def _select_study(root, study, run):
    require(bool(study) != bool(run), "select one study or run")
    if run:
        return [_load(root, run)], None
    state = _load_study_state(root, study)
    folder = _study(root, study)
    paths = [p for p in folder.glob("*.zip") if p.stem.rpartition("-")[0] == study]
    if not paths:
        if state is not None:
            return [], state
        require(False, "no completed runs in this study")
    by_id = {path.stem: _load(root, path.stem) for path in sorted(paths, key=lambda p: int(p.stem.rpartition("-")[2]))}
    if state and isinstance(state.get("run_ids"), list):
        ordered = [by_id.pop(key) for key in state["run_ids"] if key in by_id]
        ordered.extend(by_id.values())
        return ordered, state
    return list(by_id.values()), state


def _is_comparison_study(runs, state):
    if len(runs) != 1:
        return True
    return state is not None and (state.get("total_candidates", 0) > 1 or state.get("failed_count", 0) > 0)


def _reserve(root, study, request_id, payload):
    """Bind a retry to a readable run number before conversion, including across restarts."""
    directory = _study(root, study)
    directory.mkdir(parents=True, exist_ok=True)
    db = _path(root, ".pvsyst/requests.sqlite3", internal=True)
    for suffix in ("-journal", "-shm", "-wal"):
        _path(root, ".pvsyst/" + db.name + suffix, internal=True)
    identifier = request_id or uuid4().hex
    digest = sha256(_json(payload)).hexdigest()
    with closing(sqlite3.connect(db, timeout=60)) as connection, connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS requests(
                       id TEXT PRIMARY KEY, study TEXT COLLATE NOCASE, number INTEGER, payload TEXT,
                       UNIQUE(study,number))""")
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute("SELECT study,number,payload FROM requests WHERE id=?", (identifier,)).fetchone()
        if previous:
            require(previous[0] == study and previous[2] == digest, "request ID already bound to a different payload")
            number = previous[1]
        else:
            number, = connection.execute(
                "SELECT COALESCE(MAX(number),0)+1 FROM requests WHERE study=?", (study,)).fetchone()
            while _run_path(root, f"{study}-{number}").exists():
                number += 1
            connection.execute("INSERT INTO requests VALUES(?,?,?,?)", (identifier, study, number, digest))
    key = sha256(_json([str(root), identifier])).hexdigest()
    return f"{study}-{number}", key, digest


def _origins(meta):
    return tuple(domain.InputProvenance(**p) for group in meta["provenance"].values() for p in group)


def _combined(rows):
    origins, items = [], []
    for row in rows:
        origins.extend(_origins(row))
        items.extend(row["unverified_items"])
    return _ledger(dict.fromkeys(origins), dict.fromkeys(items))


def _resolve_routing_lead(root, item):
    if not isinstance(item, dict) or not isinstance(item.get("module_lead"), str):
        return item
    path = _path(root, item["module_lead"])
    lead = json_object(path.read_bytes())
    lead.setdefault("source", path.name)
    return dict(item, module_lead=lead)


def _resolve_routing_sources(root, spec):
    def source(value):
        if isinstance(value, str):
            return _path(root, value)
        require(value is None or isinstance(value, (list, tuple)), "expected routing rows or a CSV path")
        return value

    return source(spec.get("modules")), source(spec.get("mppt_schedule"))


def _attach_routing(meta, plan):
    if meta.get("objective"):
        plan["name"] = meta["name"]
    origins = [*_origins(meta), *(domain.InputProvenance(**p) for p in plan["provenance"])]
    items = dict.fromkeys((*meta["unverified_items"], *plan["unverified_items"]))
    meta.update(routing=plan, **_ledger(origins, items))
    meta["warnings"].extend(plan["native_wiring"]["warnings"])


def _views(rows, comparison=None, routing_comparison=None, *, study_id=None):
    from . import delivery

    ledger = _combined(rows)
    return delivery.build_views(study_id=study_id or rows[0]["study_id"], runs=tuple(rows), comparison=comparison,
                                routing_comparison=routing_comparison,
                                provenance=_origins(ledger), unverified_items=tuple(ledger["unverified_items"]),
                                warnings=tuple(w for row in rows for w in row.get("warnings", ())))


def _seal(run):
    from . import decision, delivery

    meta, receipt = run.metadata, run.receipt
    ledger = receipt.execution.model.spec.ledger
    key = meta["run_id"]
    policy = domain.ConstraintPolicy(ledger, (key,), ledger.holds)
    plan = domain.StudyPlan(receipt.original_request_sha256, policy, (domain.CandidatePlan(key, receipt.execution),))
    conclusion = decision.adjudicate(plan, (domain.ReceiptBinding(key, receipt),))
    require(isinstance(conclusion.outcome, domain.Completed), "missing verified result")
    prefix = f"runs/{receipt.run_id}/native/"
    assets = {prefix + name: data for name, data in run.inputs.items()}
    assets[prefix + "UserHourly/Intervals.csv"] = run.result
    assets.update({"evidence/source/" + doc.logical_id: doc.data for doc in run.documents.values()})
    if run.direct_input is not None:
        assets["evidence/inputs.json"] = run.direct_input
    else:
        assets["evidence/project.json"] = _json(meta["project"])
    if run.pdf is not None:
        assets[prefix + "UserReports/Report.pdf"] = run.pdf
    assets["evidence/run.json"] = _json(meta)
    records = tuple(domain.Asset(name, sha256(data).hexdigest(),
                                 "report" if name == prefix + "UserReports/Report.pdf" else
                                 "native" if name.startswith(prefix) else "evidence")
                    for name, data in assets.items())
    sealed = domain.SealedRequest(plan.physical_request_sha256, ledger.evidence_id, None, None)
    return delivery.build_archive(domain.StudyArtifact(sealed, plan.plan_sha256, conclusion, records), assets=assets)


def _summary(meta):
    result = {k: v for k, v in meta.items() if k not in ("design", "spec", "documents", "project", "pricing", "bess_spec")}
    result["grid_kwh"] = meta["diagnostics"]["grid_kwh"]
    return result


def _save(root, run, *, update=False):
    key = run.metadata["run_id"]
    target = _run_path(root, key)
    contents = _seal(run)
    try:
        _publish(target, contents, update=update)
    except FileExistsError:
        existing = _load(root, key)
        require(existing.receipt == run.receipt, "saved run already exists")
        return _summary(existing.metadata)
    summary = _summary(run.metadata)
    name = f".pvsyst/studies/{run.metadata['study_id']}/{key}.json"
    _publish(_path(root, name, internal=True), _json(_public(summary)), update=update)
    return summary


def _project_view(run, view, offset, limit):
    row = _summary(run.metadata)
    if view == "summary":
        return row
    if view == "diagnostics":
        return dict(run_id=row["run_id"], diagnostics=row["diagnostics"], **_combined([row]))
    if view == "monthly":
        items = [dict(month=i, grid_kwh=kwh) for i, kwh in enumerate(row["diagnostics"]["monthly_kwh"], 1)]
        total = len(items)
        entries = _page(items, offset, limit)
    else:
        require(view == "hourly", "unsupported results view")
        series = run.receipt.readback.series
        total = len(series[0].samples)
        entries = [dict(timestamp_utc=series[0].timestamps_utc[i], **{s.variable: s.samples[i] for s in series})
                   for i in _page(range(total), offset, limit)]
    return dict(run_id=row["run_id"], total=total, entries=entries, **{view: entries}, **_combined([row]))


def _zip(members):
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in sorted(members.items()):
            archive.writestr(name, data)
    return stream.getvalue()


def _archive(runs, views, comparison, *, cost_model=None):
    from . import delivery

    if comparison is None and len(runs) == 1:
        return _seal(runs[0])
    keys = [run.metadata["run_id"] for run in runs]
    members = {f"runs/{key}.zip": _seal(run) for key, run in zip(keys, runs, strict=True)}
    payload = dict(run_ids=keys, **(comparison or {}))
    if cost_model:
        payload["cost_model"] = dict(cost_model)
    members.update({"comparison.json": _json(payload),
                    "report.md": delivery.render_report(views).encode(), "summary.csv": delivery.render_csv(views)})
    members["manifest.json"] = _json(dict(files={k: sha256(v).hexdigest() for k, v in members.items()}))
    return _zip(members)


def _project_evidence(files, compiled, record, model):
    # The native ledger binds the record read from the patched variant before routing updates its advice.
    source, = model.spec.ledger.sources
    if sha256(_json(record)).hexdigest() == source.sha256:
        return record
    inputs = dict(compiled.inputs)
    with TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        for dependency in compiled.dependencies:
            path = _path(root, files.layout(dependency))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(inputs[dependency.name])
        _, _, evidence = files.project(root, record["project"], record["variant"], record["year"])
    require(sha256(_json(evidence)).hexdigest() == source.sha256, "native project evidence mismatch")
    return evidence


def _native_files(files, runs):
    for run in runs:
        prefix = run.metadata["run_id"] + "/" if len(runs) > 1 else ""
        for item in run.receipt.execution.dependencies:
            require(item.redistributable, "native dependency cannot be redistributed")
            yield prefix + files.layout(item), run.inputs[item.name]
        yield prefix + "UserHourly/Intervals.csv", run.result


def _price_origins(meta, pricing):
    retained = [p for p in _origins(meta) if not p.parameter.startswith("pricing.")]
    if pricing is not None:
        for key, value in asdict(verify.pricing_spec(pricing)).items():
            if value is None or value == ():
                continue
            supplied = key in pricing
            source = pricing.get("sources", {}).get(key)
            kind = "user_assumption" if supplied else "system_default"
            retained.append(domain.InputProvenance("pricing." + key, str(value),
                                                   "document_fact" if source else kind,
                                                   source or ("user_input" if supplied else "default_" + key)))
        economics = meta.get("economics")
        if economics and economics.get("defaults") and "annual_opex" not in pricing:
            retained.append(domain.InputProvenance("pricing.annual_opex", str(economics["annual_opex"]),
                                                   "system_default", economics["defaults"][0]))
    meta.update(_ledger(retained, meta["unverified_items"]), pricing=pricing)


def _reprice(files, run, pricing):
    from . import decision

    load = run.prepared(files).load if "load" in run.documents else None
    economics = decision.calculate_economics(run.receipt, verify.pricing_spec(pricing),
                                              dc_kwp=run.metadata["dc_kwp"], load=load)
    run.metadata.update(economics=economics)
    _price_origins(run.metadata, pricing)


def _apply_bess(bess_ext, files, run, bess):
    pricing = verify.pricing_spec(run.metadata["pricing"]) if run.metadata.get("pricing") else None
    load = run.prepared(files).load if "load" in run.documents else None
    result = dict(bess_ext.evaluate_bess(run.receipt, bess, pricing=pricing,
                                         dc_kwp=run.metadata["dc_kwp"], load=load))
    origins = result.pop("provenance", ())
    risks = result.pop("unverified_items", ())
    converted = tuple(item if isinstance(item, domain.InputProvenance) else domain.InputProvenance(**item)
                      for item in origins)
    kept = [item for item in _origins(run.metadata) if not item.parameter.startswith("bess.")]
    kept.extend(converted)
    merged = list(dict.fromkeys((*run.metadata.get("unverified_items", ()), *risks)))
    run.metadata.update(_ledger(kept, merged), bess=result, bess_spec=dict(bess))


def _pdf_origin(pdf, explicit):
    if pdf is None:
        return None
    return domain.InputProvenance("pdf.language", pdf.language, "user_assumption" if explicit else "system_default",
                                  "user_input" if explicit else "default_pdf_language")


def _wiring_notices(packet):
    design = packet.design
    features = design.features if isinstance(design, domain.DetailedDesignSpec) else None
    notices = []
    losses = features.losses if features else None
    if not losses or not (losses.ac_wiring or losses.transformers):
        notices.append("交流线缆 ACWireLength=0 且未配置交流线缆或变压器损耗，结果未计入交流线损；"
                       "如有逆变器至配电柜/并网点实际走线与截面，请通过 losses.ac_wiring 补充")
    if not (losses and losses.dc_wiring_mohm) and (design.wiring_loss is None or design.wiring_loss > 0):
        notices.append("直流线损按固定百分比假设（RSCablageCh 由 STC 电阻换算）建模，未按逐串实际走线回算；"
                       "请结合组串端点、桥架、竖井与直流正负极回路长度核对")
    return tuple(notices)


class StudyService:
    def __init__(self, provider: NativeProvider, sessions, *, extensions=None):
        self.provider = provider
        self.sessions = sessions
        self.files = provider.files
        self.extensions = MappingProxyType(dict(extensions or {}))

    def _bess_extension(self, bess):
        extension = self.extensions.get("bess")
        if extension is None:
            raise ImportError("BESS extension is not enabled")
        require(isinstance(bess, dict), "bess must be an object")
        return extension

    def _routing_extension(self, routing):
        extension = self.extensions.get("routing")
        if extension is None:
            raise ImportError("Routing extension is not enabled")
        require(isinstance(routing, dict), "routing must be an object")
        return extension

    @_operation
    def status(self, workspace_root: Path) -> dict[str, object]:
        roots = self.files.roots(workspace_root)
        try:
            ready = self.provider.runtime is not None
        except (ValueError, OSError):
            ready = False
        try:
            from .modeling import expand_wiring
            can_design = callable(expand_wiring)
        except ImportError:
            can_design = False
        return dict(status="ok", runtime="native" if ready else "offline",
                    version=getattr(self.provider, "version", None) if ready else None,
                    license_status="not_checked" if ready else "unavailable",
                    pvsyst_roots=[str(p) for p in roots[1:]],
                    capabilities={"catalog": True, "local_catalog": len(roots) > 1, "offline_design": can_design,
                                  "component": True, "native_simulation": ready, "bess": "bess" in self.extensions,
                                  "bom": "bom" in self.extensions, "routing": "routing" in self.extensions,
                                  "pdf": True, "online_weather": True, "native_storage": True})

    @_operation
    def catalog(self, workspace_root: Path, *, kind: str = "components", query: str | None = None,
                source: str = "all", project: str | None = None, limit: int = 50, offset: int = 0) -> dict[str, object]:
        require(source in ("all", "workspace", "pvsyst_user", "pvsyst_builtin"), "unknown catalog source")
        entries = self.files.discover_catalog(workspace_root, kind, query=query, project=project, source=source)
        result = dict(status="ok", total=len(entries), entries=_page(entries, offset, limit),
                      roots=[str(p) for p in self.files.roots(workspace_root)])
        if not entries and kind in ("components", "modules", "inverters", "batteries"):
            result["hint"] = ('本机库未找到匹配设备。可联网查厂家官方规格书，提取铭牌参数后用 '
                              'pv_component(action="create") 创建 .PAN、.OND 或 .BTR，或向用户索取规格书、放宽关键词。')
        return result

    @_operation
    def inspect_files(self, workspace_root: Path, paths: tuple[str, ...]) -> dict[str, object]:
        return _inspect(self.files, workspace_root, paths)

    @_operation
    def component(self, workspace_root: Path, *, action: str, kind: str, source: str | None = None,
                  nameplate: dict[str, object] | None = None, destination: str | None = None) -> dict[str, object]:
        kind = {"module": "PAN", "inverter": "OND", "battery": "BTR"}.get(kind, kind.upper())
        require(kind in ("PAN", "OND", "BTR"), "expected PAN, OND or BTR")
        if action == "inspect":
            path = self.files.resolve_component(workspace_root, _reference(source), kind)
            require(any(path.is_relative_to(folder) for folder in self.files.roots(workspace_root)),
                    "unknown component library")
        else:
            require(action == "create" and nameplate, "supply a component nameplate")
            normalized = self.files.normalize_nameplate(kind, nameplate)
            data = self.files.create_component(kind, normalized)
            filename = destination if destination is not None else f"{_component_stem(normalized['model'])}.{kind}"
            path = _path(workspace_root, filename)
            require(not re.search("[0-9a-fA-F]{64}", str(path.relative_to(workspace_root))), "use a readable name")
            require(path.suffix.upper() == "." + kind, "wrong component extension")
            _publish(path, data)
            require(path.read_bytes() == data, "component changed after creation")
        details = self.files.inspect_component(path)
        if action == "create":
            require(details["model"] == normalized["model"] and details["kind"] == kind, "component readback mismatch")
        if path.is_relative_to(workspace_root):
            details["path"] = path.relative_to(workspace_root).as_posix()
        ledger = _component_ledger(details, normalized if action == "create" else None)
        return dict(status="ok", component=details, **details, **ledger)

    @_operation
    def design(self, workspace_root: Path, *, design: dict[str, object], study_id: str | None = None,
               base_run: str | None = None, pricing: dict[str, object] | None = None, preview_only: bool = False,
               request_id: str | None = None, pdf: bool | dict[str, object] | None = None,
               bess: dict[str, object] | None = None,
               routing: dict[str, object] | None = None) -> dict[str, object]:
        return self._design(workspace_root, design, study_id, base_run, pricing, preview_only, request_id,
                            pdf=pdf, bess=bess, routing=routing)

    def _design(self, root, design, study, base_run, pricing, preview, request, *, candidate=None, objective=None,
                reference=None, pdf=None, bess=None, routing=None):
        pdf_spec = _pdf_spec(pdf)
        if bess is not None:
            self._bess_extension(bess)
        retained = {}
        inherited = ()
        if base_run:
            previous = _load(root, base_run)
            require(previous.direct_input, "the selected native project has no direct design")
            retained = _retained(previous, design)
            inherited = _origins(previous.metadata)
            design = _merge(previous.metadata["design"], design)
            study = study or previous.metadata["study_id"]
            if pricing is None:
                pricing = previous.metadata["pricing"]
        study = _name(study or ("roof" if design.get("family") == "ci_roof" else "ground"))
        form, plan = self._design_form(root, design, retained, inherited, routing)
        if isinstance(form, dict):
            return {**_ledger(), **form}
        packet, documents, spec, restored = form
        terms = _pricing(root, pricing)
        pdf_origin = _pdf_origin(pdf_spec, isinstance(pdf, dict) and "language" in pdf)
        report_origins = (pdf_origin,) if pdf_origin else ()
        unverified = tuple(dict.fromkeys((*packet.unverified_items, *_wiring_notices(packet))))
        meta = dict(study_id=study, name=candidate or study, design=restored, base_run=base_run,
                    objective=objective, reference=reference, spec=json.loads(domain.canonical_bytes(spec)),
                    warnings=list(packet.warnings), **_ledger((*packet.provenance, *report_origins), unverified))
        if missing := _missing_wiring(packet.design):
            return dict(status="needs_input", missing_inputs=missing, **_combined([meta]))
        try:
            model, _, _, origins = verify.solve(packet, packet.weather.source_sha256)
        except ValueError as exc:
            return dict(status="error", errors=[_error(str(exc), "modeling", "design", "infeasible")],
                        **_combined([meta]))
        meta.update(_ledger((*origins, *report_origins), unverified))
        meta.update(self.files.ratings(model, **verify.component_inputs(packet, documents)))
        meta.update(module_count=model.spec.intent.module_count, inverter_count=len(model.inverters),
                    string_count=len(model.spec.wiring.topology.strings))
        _price_origins(meta, terms)
        if plan is not None:
            _attach_routing(meta, plan)
        if preview:
            return dict(status="preview", **_summary_preview(meta))
        try:
            return self._simulate_design(root, meta, request, documents, packet, pdf_spec=pdf_spec, bess=bess)
        except _ERRORS as exc:
            return {**_failure(exc, "native", "simulation"), **_combined([meta])}

    def _design_form(self, root, design, retained, inherited, routing):
        extension = self._routing_extension(routing) if routing is not None else None
        form = _form(self.files, root, design, retained, inherited)
        if extension is None or isinstance(form, dict) or _missing_wiring(form[0].design):
            return form, None
        packet = form[0]
        model, *_ = verify.solve(packet, packet.weather.source_sha256)
        components = packet.components or (packet.module, packet.inverter)
        electrical, arrays, inverters = extension.design_inputs(model, components)
        modules, schedule = _resolve_routing_sources(root, routing)
        spec = _resolve_routing_lead(root, routing)
        plan = extension.plan_siting_candidate(spec, modules_source=modules, mppt_source=schedule,
                                               phases=spec.get("phases", 3), **electrical)
        extension.check_inventory(plan, electrical["default_mppt_rows"], len(inverters))
        losses = extension.design_losses_patch(plan, subarray_ids=arrays, inverter_ids=inverters)
        routed = _merge(design, {"losses": losses})
        return _form(self.files, root, routed, retained, inherited), plan

    def _simulate_design(self, root, meta, request, documents, packet, *, pdf_spec=None, bess=None):
        require(self.provider.runtime is not None, "native simulation unavailable")
        payload = (meta, packet.ledger.evidence_id, asdict(pdf_spec) if pdf_spec is not None else None, bess)
        token = _reserve(root, meta["study_id"], request, payload)
        if _run_path(root, token[0]).exists():
            return _summary(_load(root, token[0]).metadata)
        if documents["weather"].extension == "met":
            _, met, sit = self.files.met_inputs(documents["weather"].data, documents["site"].data, packet.station)
        else:
            met, sit = self.provider.convert(packet.station, packet.weather)
        model, compiled, points = verify.compile_design(self.files, packet, documents, met, sit)
        plan = verify.execution(model, compiled, self.provider.runtime)
        return self._dispatch(root, token, meta, plan, dict(compiled.inputs), documents, packet, points,
                              pdf_spec=pdf_spec, bess=bess)

    def _dispatch(self, root, token, meta, plan, inputs, documents, packet, points, *, pdf_spec=None, bess=None):
        run_id, identifier, payload = token
        case = sha256(_json([str(root), meta["study_id"]])).hexdigest()
        session = self.sessions(inputs, case_id=case)
        receipt = session.run(plan, request_id=identifier, original_request_sha256=payload,
                              effective_request_sha256=plan.execution_id, pdf=pdf_spec)
        result = self.provider.results(receipt)
        self.files.validate(receipt, inputs, result, packet.weather if packet else None, points)
        meta.update(verify.metrics(receipt, meta["dc_kwp"], meta.get("pricing"), packet.load if packet else None))
        _price_origins(meta, meta.get("pricing"))
        if pdf_spec is not None:
            pdf_bytes = self.provider.pdf_report(receipt)
            require(pdf_bytes is not None, "official PDF report was not generated")
            meta["pdf_report"] = dict(language=pdf_spec.language, pages=list(pdf_spec.pages),
                                      size_bytes=len(pdf_bytes))
        meta.update(status="ok", run_id=run_id, documents={
            key: dict(name=doc.name, id=doc.logical_id, kind=doc.kind) for key, doc in documents.items()})
        run = verify.Run(meta, receipt, inputs, result, documents, verify.direct_input(packet) if packet else None,
                         pdf=pdf_bytes if pdf_spec is not None else None)
        if bess is not None:
            _apply_bess(self._bess_extension(bess), self.files, run, bess)
        return _save(root, run)

    @_operation
    def compare(self, workspace_root: Path, *, candidates: tuple[dict[str, object], ...],
                base: dict[str, object] | None = None, study_id: str | None = None, objective: str | None = None,
                reference: str | None = None, pricing: dict[str, object] | None = None, preview_only: bool = False,
                request_id: str | None = None, pdf: bool | dict[str, object] | None = None,
                bess: dict[str, object] | None = None,
                routing: dict[str, object] | None = None) -> dict[str, object]:
        if routing is not None:
            self._routing_extension(routing)
        study = _name(study_id or "comparison")
        names = [c.get("name", f"option-{i}") for i, c in enumerate(candidates, 1)]
        require(names and len(set(names)) == len(names), "expected distinct candidate names")
        has_routing = bool(routing or any(isinstance(c, dict) and c.get("routing") for c in candidates))
        eff_objective, obj_source = verify.resolve_objective(objective, has_routing=has_routing, fallback="energy")
        require(eff_objective != "incremental_npv" or reference in names, "select a reference candidate")
        terms = _pricing(workspace_root, pricing)
        evaluated = []
        for name, candidate in zip(names, candidates, strict=True):
            request = sha256(_json([request_id, name])).hexdigest() if request_id else None
            try:
                if candidate.get("run_id"):
                    result = self._reuse(workspace_root, candidate["run_id"], study, name, terms, preview_only,
                                         request, eff_objective, reference, pdf=pdf, bess=bess)
                else:
                    changes = {k: v for k, v in candidate.get("design", candidate).items()
                               if k not in ("name", "routing")}
                    cand_routing = routing
                    if candidate.get("routing") is not None:
                        self._routing_extension(candidate["routing"])
                        cand_routing = _merge(routing or {}, candidate["routing"])
                    result = self._design(workspace_root, _merge(base or {}, changes), study, None, terms,
                                          preview_only, request, candidate=name, objective=eff_objective,
                                          reference=reference, pdf=pdf, bess=bess, routing=cand_routing)
            except _ERRORS as exc:
                result = _failure(exc, "comparison", name)
            evaluated.append({**result, "name": name})
        return _finalize_comparison(workspace_root, study, evaluated, preview_only, eff_objective, obj_source,
                                    reference, self.extensions.get("routing"), (routing or {}).get("cost_model"))

    def _reuse(self, root, key, study, name, pricing, preview, request, objective, reference, *, pdf=None,
               bess=None):
        run = _load(root, key)
        meta = run.metadata
        if pricing is not None:
            _reprice(self.files, run, pricing)
        if bess is not None:
            _apply_bess(self._bess_extension(bess), self.files, run, bess)
        pdf_spec = _pdf_spec(pdf)
        if pdf_spec is not None:
            require(run.pdf is not None, "selected run has no saved official PDF")
        meta.update(name=name, study_id=study, objective=objective, reference=reference, source_run=key)
        if preview:
            return {**_summary(meta), "status": "preview"}
        run_id, _, _ = _reserve(root, study, request, (meta, run.receipt.run_id))
        meta["run_id"] = run_id
        return _save(root, run)

    @_operation
    def run_native(self, workspace_root: Path, *, project: str | None = None, variant: str | None = None,
                   year: int | None = None, run_id: str | None = None, artifact: str | None = None,
                   study_id: str | None = None, pricing: dict[str, object] | None = None, preview_only: bool = False,
                   request_id: str | None = None, pdf: bool | dict[str, object] | None = None,
                   bess: dict[str, object] | None = None, routing: dict[str, object] | None = None,
                   objective: str | None = None, reference: str | None = None) -> dict[str, object]:
        require(sum(bool(x) for x in (project, run_id, artifact)) == 1, "select a project, saved run or archive")
        options = dict(project=project, variant=variant, year=year, study_id=study_id, pricing=pricing,
                       preview_only=preview_only, request_id=request_id, pdf=pdf, bess=bess)
        if routing is not None:
            return self._run_native_routed(workspace_root, routing=routing, objective=objective,
                                           reference=reference, **options)
        require(objective is None and reference is None, "objective applies only to multi-candidate runs")
        return self._native(workspace_root, run_id=run_id, artifact=artifact, **options)

    def _run_native_routed(self, root, *, project, variant, year, study_id, request_id, preview_only, routing,
                           pricing, pdf, bess, objective=None, reference=None):
        extension = self._routing_extension(routing)
        require(project, "routing requires an imported project")
        candidates = extension.project_candidates(routing)
        routing_obj = routing.get("objective")
        require(routing_obj is None or objective is None or routing_obj == objective,
                "conflicting objective in request and routing")
        explicit = objective if objective is not None else routing_obj
        eff_objective, obj_source = verify.resolve_objective(explicit, has_routing=True)
        names = [c["name"] for c in candidates if c]
        require(eff_objective != "incremental_npv" or reference in names, "select a reference candidate")
        study = _name(study_id or Path(project).stem)
        spec = _resolve_routing_lead(root, routing)
        modules, schedule = _resolve_routing_sources(root, spec)
        elec = self.files.inspect_project_electrical(root, project, variant)
        ratings = {key: elec[key] for key in ("pan_vmp_v", "pan_imp_a", "ac_power_kw", "ac_voltage_v")}
        if "pan_model" in elec:
            ratings["pan_model"] = elec["pan_model"]
        if schedule is None:
            model, _, _ = self.files.project(root, project, variant, year)
            ratings["default_mppt_rows"] = extension.project_mppt_rows(model, elec["subarrays"])
        evaluated = []
        for candidate in candidates:
            item = _resolve_routing_lead(root, candidate) if candidate else None
            name = item["name"] if item else spec.get("name", study)
            request = sha256(_json([request_id, name])).hexdigest() if request_id and item else request_id
            try:
                plan = extension.plan_siting_candidate(spec, candidate=item, modules_source=modules,
                                                       mppt_source=schedule, phases=spec.get("phases", 3), **ratings)
                extension.check_inventory(plan, elec["subarrays"], elec["inverter_count"])
                run_obj = eff_objective if item is not None else None
                run_ref = reference if item is not None else None
                result = self._native(root, project=project, variant=variant, year=year, study_id=study, pricing=pricing,
                                      preview_only=preview_only, request_id=request, pdf=pdf, bess=bess,
                                      routing_plan=plan, wiring_overrides=extension.project_wiring_overrides(plan),
                                      objective=run_obj, reference=run_ref)
            except _ERRORS as exc:
                result = _failure(exc, "routing", name)
            if candidate is None:
                return result
            evaluated.append(dict(result, name=name))
        return _finalize_comparison(root, study, evaluated, preview_only, eff_objective, obj_source,
                                    reference, extension, spec.get("cost_model"))

    def _project_inputs(self, root, project, variant, year, study_id, routing_plan, overrides, preview,
                        objective=None, reference=None):
        options = {"wiring_overrides": overrides} if overrides else {}
        model, compiled, record = self.files.project(root, project, variant, year, **options)
        facts = tuple(domain.InputProvenance(key, str(value), "document_fact", record["variant"])
                      for key, value in record.items() if value is not None and key != "unverified_items")
        meta = dict(study_id=_name(study_id or Path(project).stem), project=record, spec=None, warnings=[],
                    pricing=None, objective=objective, reference=reference, name=record["variant"],
                    **_ledger(facts, record["unverified_items"]))
        if routing_plan is not None:
            meta["name"] = routing_plan["name"]
            if not preview:
                meta["project"] = _project_evidence(self.files, compiled, record, model)
            _attach_routing(meta, routing_plan)
        inputs = dict(compiled.inputs)
        meta.update(self.files.capacity(model, inputs, compiled.dependencies))
        return model, compiled, inputs, meta

    def _native(self, workspace_root, *, project, variant, year, study_id, pricing, preview_only, request_id,
                pdf, bess, run_id=None, artifact=None, routing_plan=None, wiring_overrides=None,
                objective=None, reference=None):
        pdf_spec = _pdf_spec(pdf)
        if bess is not None:
            self._bess_extension(bess)
        if project:
            model, compiled, inputs, meta = self._project_inputs(
                workspace_root, project, variant, year, study_id, routing_plan, wiring_overrides, preview_only,
                objective=objective, reference=reference)
            packet, points, documents = None, None, {}
        else:
            prior = _saved_run(workspace_root, run_id, artifact)
            meta = prior.metadata
            meta.update(study_id=_name(study_id or meta["study_id"]), source_run=meta["run_id"])
            model, compiled = prior.receipt.execution.model, prior.receipt.execution
            inputs, documents = prior.inputs, prior.documents
            packet, points = prior.reconstruct(self.files)
            if packet is None:
                self.files.validate_project(compiled, inputs)
        if year is not None:
            require((_year(packet) if packet else meta["project"]["year"]) == year,
                    "year differs from native weather coverage")
        meta.pop("pdf_report", None)
        origins = [item for item in _origins(meta) if item.parameter != "pdf.language"]
        if pdf_spec is not None:
            origins.append(_pdf_origin(pdf_spec, isinstance(pdf, dict) and "language" in pdf))
        meta.update(_ledger(origins, meta["unverified_items"]))
        if pricing is not None:
            _price_origins(meta, _pricing(workspace_root, pricing))
        if preview_only:
            return dict(status="preview", **_summary_preview(meta))
        require(self.provider.runtime is not None, "native simulation unavailable")
        plan = verify.execution(model, compiled, self.provider.runtime)
        if not packet:
            self.files.validate_project(plan, inputs)
        payload = (meta, plan.execution_id, asdict(pdf_spec) if pdf_spec is not None else None, bess)
        token = _reserve(workspace_root, meta["study_id"], request_id, payload)
        if _run_path(workspace_root, token[0]).exists():
            return _summary(_load(workspace_root, token[0]).metadata)
        return self._dispatch(workspace_root, token, meta, plan, inputs, documents, packet, points,
                              pdf_spec=pdf_spec, bess=bess)

    @_operation
    def results(self, workspace_root: Path, *, study_id: str | None = None, run_id: str | None = None,
                view: str = "summary", routes: tuple[dict[str, object], ...] | None = None,
                offset: int = 0, limit: int = 50) -> dict[str, object]:
        require(routes is None or view == "bom", "routes are supported only for BOM results")
        runs, state = _select_study(workspace_root, study_id, run_id)
        routing_ext = self.extensions.get("routing")
        is_study_comp = study_id is not None and _is_comparison_study(runs, state)
        comp, routing_comp, _ = _study_comparison(runs, state, routing_ext) if is_study_comp else (None, None, None)
        if view == "bom":
            return self._bom_results(runs, study_id, routes, state, comp)
        if not runs:
            return _empty_study_results(study_id, view, state, comp)
        rows = [dict(_project_view(r, view, offset, limit), run_status="ok") for r in runs]
        if not is_study_comp:
            result = dict(status="ok", run_status="ok", study_id=runs[0].metadata["study_id"], view=view,
                          **_combined(rows))
            result.update(rows[0])
            if run_id and (parent := _load_study_state(workspace_root, runs[0].metadata["study_id"])):
                if parent.get("comparison_complete") is False:
                    result.update(study_status=parent["study_status"], comparison_complete=False)
            return result
        return _study_results_payload(runs[0].metadata["study_id"], view, rows, state, comp, routing_comp)

    def _bom_results(self, runs, study_id, routes, state, comp):
        bom_ext = self.extensions.get("bom")
        if bom_ext is None:
            raise ImportError("BOM extension is not enabled")
        if not runs:
            return _empty_study_results(study_id, "bom", state, comp)
        rows = []
        for run in runs:
            summary = dict(bom_ext.summarize_bom(run.receipt.execution.model, routes=routes))
            risks = list(summary.pop("unverified_items", ()))
            routing = run.metadata.get("routing")
            if routes is None and routing and (extension := self.extensions.get("routing")):
                summary = {key: summary[key] for key in ("model_id", "modules_by_model", "inverters_by_model")}
                summary.update(extension.routing_bom_view(routing))
                risks = []
            elif routes:
                risks.append('pv_results(view="bom", routes=...) 仅按给定单程路径统计工程量，'
                             "不会自动回写或重算已运行仿真的交直流原生线损；如需按实线长计损请更新 losses 后重算并避免重复扣损")
            row = run.metadata
            items = dict.fromkeys((*row["unverified_items"], *risks))
            rows.append(dict(run_id=row["run_id"], status="ok", run_status="ok", bom=summary,
                             **_ledger(_origins(row), items)))
        result = dict(status="ok", study_id=runs[0].metadata["study_id"], view="bom", **_combined(rows))
        if comp is not None:
            result.update(runs=rows, **_partial_meta(comp, state))
        elif len(rows) == 1:
            result.update(rows[0])
        else:
            result["runs"] = rows
        return result

    @_operation
    def reprice(self, workspace_root: Path, *, pricing: dict[str, object] | None = None,
                bess: dict[str, object] | None = None, study_id: str | None = None,
                run_id: str | None = None, objective: str | None = None,
                reference: str | None = None) -> dict[str, object]:
        require(pricing is not None or bess is not None or objective is not None, "supply pricing, bess or objective")
        require(objective is None or study_id is not None, "objective requires study_id")
        terms = _pricing(workspace_root, pricing) if pricing is not None else None
        runs, state = _select_study(workspace_root, study_id, run_id)
        require(runs, "no completed runs in this study")
        is_study_comp = study_id is not None and _is_comparison_study(runs, state)
        if study_id is not None and not is_study_comp:
            require(objective is None, "objective requires a multi-candidate study")
        if is_study_comp:
            state = _apply_reprice_objective(runs, state, objective, reference)
        for run in runs:
            if terms is not None:
                _reprice(self.files, run, terms)
            spec = bess if bess is not None else run.metadata.get("bess_spec")
            if spec is not None:
                _apply_bess(self._bess_extension(spec), self.files, run, spec)
            if is_study_comp and state and state.get("objective"):
                run.metadata["objective"] = state["objective"]
                if "reference" in state:
                    run.metadata["reference"] = state["reference"]
        rows = [_save(workspace_root, run, update=True) for run in runs]
        if run_id is not None:
            return _reprice_single_reply(workspace_root, runs[0], rows[0], self.extensions.get("routing"))
        if not is_study_comp:
            return rows[0]
        comp, routing_comp, cost_model = _study_comparison(runs, state, self.extensions.get("routing"))
        _refresh_study_state(workspace_root, study_id, runs, state, comp, cost_model)
        run_warnings = list(dict.fromkeys(w for row in rows for w in row.get("warnings") or ()))
        payload = _attach_comparison_payload(dict(study_id=study_id, runs=rows, warnings=run_warnings,
                                                  **_combined(rows)), comp, routing_comp, state)
        if len(rows) == 1:
            return {**rows[0], "run_status": "ok", **payload}
        return payload

    @_operation
    def export(self, workspace_root: Path, *, format: str = "markdown", study_id: str | None = None,
               run_id: str | None = None, destination: str | None = None) -> dict[str, object]:
        from . import delivery

        runs, state = _select_study(workspace_root, study_id, run_id)
        suffixes = {"markdown": ".md", "csv": ".csv", "native": "-native", "zip": ".zip", "pdf": ".pdf"}
        require(format in suffixes, "unknown export format")
        if format in ("pdf", "native"):
            require(runs, "no completed runs in this study")
        rows = [r.metadata for r in runs]
        is_study_comp = study_id is not None and _is_comparison_study(runs, state)
        comp, routing_comp, cost_model = _study_comparison(runs, state, self.extensions.get("routing")) if is_study_comp else (None, None, None)
        if not is_study_comp and rows:
            routing_comp = _routing_comparison(self.extensions.get("routing"), rows)
        study_label = study_id or runs[0].metadata["study_id"]
        views = _views(rows, comp, routing_comp, study_id=study_label)
        name = _export_name(destination, format, suffixes[format], study_id, run_id, len(runs))
        if format == "pdf":
            _export_pdf(workspace_root, runs, name)
        elif format == "native":
            _export_native(workspace_root, self.files, runs, name)
        else:
            if format == "markdown":
                data = delivery.render_report(views).encode()
            elif format == "csv":
                data = delivery.render_csv(views)
            else:
                data = _archive(runs, views, comp, cost_model=cost_model)
            _publish(_path(workspace_root, name), data)
        return _export_reply(format, name, rows, comp)

    @_operation
    def verify(self, workspace_root: Path, *, artifact: str, mode: str = "integrity") -> dict[str, object]:
        data = _path(workspace_root, artifact).read_bytes()
        checked = verify.verify_study(self.files, data, mode, routing_ext=self.extensions.get("routing"))
        return {**checked, **_combined(checked["runs"])}


def _export_name(destination, fmt, suffix, study_id, run_id, count):
    if fmt == "pdf":
        name = destination or (f"exports/{run_id or study_id}.pdf" if count == 1 else f"exports/{study_id}-pdf")
    else:
        name = destination or f"exports/{run_id or study_id}{suffix}"
    require(not re.search("[0-9a-fA-F]{64}", name), "use a readable export name")
    return name


def _export_pdf(root, runs, name):
    require(all(run.pdf is not None for run in runs), "run has no saved official PDF, re-run with pdf=true")
    if len(runs) == 1:
        _publish(_path(root, name), runs[0].pdf)
        return
    target = _path(root, name)
    target.mkdir(parents=True, exist_ok=False)
    for run in runs:
        _publish(_path(root, f"{name}/{run.metadata['run_id']}.pdf"), run.pdf)


def _export_native(root, files, runs, name):
    members = dict(_native_files(files, runs))
    _path(root, name).mkdir(parents=True, exist_ok=False)
    for relative, content in members.items():
        _publish(_path(root, name + "/" + relative), content)


def _export_reply(fmt, name, rows, comp):
    reply = dict(status="ok", export_status="ok", format=fmt, path=name, artifact=name, **_combined(rows))
    if comp is None:
        return reply
    for key in ("study_status", "comparison_complete", "objective", "objective_source", "total_candidates",
                "succeeded_count", "failed_count", "failed_candidates", "failed_details"):
        if key in comp:
            reply[key] = comp[key]
    if comp.get("comparison_complete") and comp.get("pricing_consistent") is not False:
        for key in ("recommendation", "selected_id"):
            if key in comp:
                reply[key] = comp[key]
    if comp.get("pricing_consistent") is False:
        reply["pricing_consistent"] = False
    warnings = list(dict.fromkeys((*comp.get("warnings", ()), *(w for row in rows for w in row.get("warnings", ())))))
    if warnings:
        reply["warnings"] = warnings
    return reply


def _routing_comparison(extension, rows, cost_model=None):
    if extension and rows and all(row.get("routing") for row in rows):
        if cost_model is None:
            cost_model = rows[0]["routing"].get("cost_model")
        return extension.evaluate_candidates_lifecycle(rows, cost_model=cost_model)
    return None


def _reprice_single_reply(root, run, row, routing_ext):
    parent_study = run.metadata["study_id"]
    parent_runs, parent_state = _select_study(root, parent_study, None)
    if not _is_comparison_study(parent_runs, parent_state):
        return row
    comp, _, cost_model = _study_comparison(parent_runs, parent_state, routing_ext)
    _refresh_study_state(root, parent_study, parent_runs, parent_state, comp, cost_model)
    reply = dict(row, run_status="ok", study_status=comp["study_status"],
                 comparison_complete=comp["comparison_complete"])
    if comp.get("pricing_consistent") is False:
        reply["pricing_consistent"] = False
        reply["warnings"] = list(dict.fromkeys((*(reply.get("warnings") or ()), *(comp.get("warnings") or ()))))
    return reply


def _apply_reprice_objective(runs, state, objective, reference):
    if objective is None and reference is None:
        return state
    updated = dict(state or {})
    if objective is not None:
        require(objective in verify.OBJECTIVES, "unsupported objective")
        require(objective != "routing_lifecycle_npv" or all(r.metadata.get("routing") for r in runs),
                "routing_lifecycle_npv requires routed candidates")
        updated.update(objective=objective, objective_source="explicit")
    if reference is not None:
        updated["reference"] = reference
    eff_obj = updated.get("objective")
    if eff_obj == "incremental_npv":
        names = {r.metadata["name"] for r in runs}
        require(updated.get("reference") in names, "select a reference candidate")
    return updated


def _study_comparison(runs, state, routing_ext):
    rows = [r.metadata for r in runs]
    all_routed = bool(rows) and all(row.get("routing") for row in rows)
    if state and state.get("objective"):
        objective = state["objective"]
        obj_source = state.get("objective_source") or "explicit"
    elif rows and rows[0].get("objective"):
        objective = rows[0]["objective"]
        obj_source = "explicit"
    elif all_routed and routing_ext is not None:
        objective, obj_source = "routing_lifecycle_npv", "routing_default"
    else:
        objective, obj_source = "energy", "fallback_default"
    reference = state.get("reference") if state else (rows[0].get("reference") if rows else None)
    base_cost = ((state.get("base_cost_model") if state else None)
                 or (rows[0]["routing"].get("cost_model") if all_routed else None)
                 or (state.get("cost_model") if state else None))
    cost_model = verify.effective_routing_cost_model(rows, base_cost) if all_routed else None
    failed = tuple(state.get("failed_details") or ()) if state else ()
    total = state.get("total_candidates") if state else len(rows)
    raw = _routing_comparison(routing_ext, rows, cost_model)
    comp = verify.build_comparison(rows, objective=objective, objective_source=obj_source, reference=reference,
                                   failed_details=failed, total_candidates=total, routing_comparison=raw)
    sanitized = verify.sanitize_routing_comparison(
        raw, complete=comp["comparison_complete"], objective=objective,
        pricing_consistent=comp.get("pricing_consistent", True))
    return comp, sanitized, cost_model


def _partial_meta(comp, state):
    fields = ("status", "study_status", "comparison_complete", "objective", "objective_source", "total_candidates",
              "succeeded_count", "failed_count", "failed_candidates", "failed_details", "warnings")
    meta = {key: comp[key] for key in fields if key in comp}
    if state and not comp["comparison_complete"]:
        meta["errors"] = list(state.get("errors") or ())
        meta["missing_inputs"] = list(state.get("missing_inputs") or ())
    return meta


def _attach_comparison_payload(base, comp, routing_comp, state):
    result = dict(base, **comp)
    warnings = list(dict.fromkeys((*comp.get("warnings", ()), *(base.get("warnings") or ()))))
    result["warnings"] = warnings
    if not comp["comparison_complete"]:
        if state:
            result["errors"] = list(state.get("errors") or ())
            result["missing_inputs"] = list(state.get("missing_inputs") or ())
        if comp.get("provisional_ranking"):
            result["partial_ranking"] = dict(
                objective=comp["objective"], objective_source=comp["objective_source"],
                provisional_ranking=comp["provisional_ranking"],
                **({"provisional_leader": comp["provisional_leader"]} if "provisional_leader" in comp else {}),
            )
        if routing_comp:
            result["partial_routing_comparison"] = routing_comp
    elif routing_comp:
        result["routing_comparison"] = routing_comp
    return result


def _empty_study_results(study_id, view, state, comp):
    base = dict(study_id=study_id, view=view, runs=[], candidates=list((state or {}).get("candidates") or ()),
                **_ledger())
    return _attach_comparison_payload(base, comp, None, state)


def _study_results_payload(study_id, view, rows, state, comp, routing_comp):
    run_warnings = list(dict.fromkeys(w for row in rows for w in row.get("warnings") or ()))
    base = dict(study_id=study_id, view=view, runs=rows, warnings=run_warnings, **_combined(rows))
    if view != "summary":
        base.update(_partial_meta(comp, state))
        base["warnings"] = list(dict.fromkeys((*(comp.get("warnings") or ()), *run_warnings)))
        return base
    if state and state.get("candidates"):
        by_run = {row["run_id"]: row for row in rows if row.get("run_id")}
        base["candidates"] = [by_run[c["run_id"]] if c.get("run_id") in by_run else c for c in state["candidates"]]
    else:
        base["candidates"] = list(rows)
    return _attach_comparison_payload(base, comp, routing_comp, state)


def _candidate_snapshot(row):
    item = dict(name=row.get("name"), status=row.get("status"))
    for key in ("run_id", "errors", "missing_inputs", "warnings"):
        if row.get(key) is not None:
            item[key] = row[key]
    return item


def _refresh_study_state(root, study, runs, state, comp, cost_model):
    existing = {c.get("name"): c for c in (state or {}).get("candidates") or ()}
    by_name = {r.metadata["name"]: r.metadata for r in runs}
    candidates = []
    for name in dict.fromkeys((*existing, *by_name)):
        if name in by_name:
            meta = by_name[name]
            candidates.append(dict(name=name, status="ok", run_id=meta["run_id"], warnings=meta.get("warnings", [])))
        else:
            candidates.append(existing[name])
    base_cost = ((state.get("base_cost_model") if state else None)
                 or (runs[0].metadata["routing"].get("cost_model") if runs and runs[0].metadata.get("routing") else None)
                 or (state.get("cost_model") if state else None))
    saved = dict(schema_version=1, study_id=study, run_ids=[r.metadata["run_id"] for r in runs],
                 candidates=candidates, base_cost_model=dict(base_cost or {}), cost_model=dict(cost_model or {}),
                 errors=list((state or {}).get("errors") or ()),
                 missing_inputs=list((state or {}).get("missing_inputs") or ()), **comp)
    _save_study_state(root, study, saved)


def _finalize_comparison(root, study, evaluated, preview, objective, objective_source, reference,
                         routing_ext, cost_model):
    outcome = "preview" if preview else "ok"
    rows = [row for row in evaluated if row["status"] == outcome]
    failed = [row for row in evaluated if row["status"] != outcome]
    failed_details = [verify.failed_record(row) for row in failed]
    errors = [e for row in failed for e in row.get("errors", ())]
    missing = sorted({k for row in failed for k in row.get("missing_inputs", ())})
    raw_routing = _routing_comparison(routing_ext, rows, cost_model) if (not preview and rows) else None
    comp = verify.build_comparison(rows, objective=objective, objective_source=objective_source, reference=reference,
                                   failed_details=failed_details, total_candidates=len(evaluated),
                                   routing_comparison=raw_routing, preview=preview)
    routing_comp = verify.sanitize_routing_comparison(raw_routing, complete=comp["comparison_complete"],
                                                      objective=objective)
    candidates = [dict(row, run_status="ok") if row["status"] == "ok" else row for row in evaluated]
    state_meta = dict(errors=errors, missing_inputs=missing)
    cand_warnings = list(dict.fromkeys(w for row in evaluated for w in row.get("warnings") or ()))
    response = _attach_comparison_payload(
        dict(study_id=study, candidates=candidates, warnings=cand_warnings, **_combined(evaluated)),
        comp, routing_comp, state_meta)
    if not preview:
        saved = dict(schema_version=1, study_id=study,
                     run_ids=[row["run_id"] for row in rows if row.get("run_id")],
                     candidates=[_candidate_snapshot(row) for row in evaluated],
                     base_cost_model=dict(cost_model or {}), cost_model=dict(cost_model or {}),
                     errors=errors, missing_inputs=missing, **comp)
        _save_study_state(root, study, saved)
    return response


def _year(packet):
    require(packet.weather.timestamps_utc, "missing weather coverage")
    return datetime.fromtimestamp(packet.weather.timestamps_utc[0] + packet.station.offset * 60, timezone.utc).year


def _summary_preview(meta):
    return {key: meta[key] for key in ("study_id", "name", "module_count", "inverter_count", "string_count",
                                       "dc_kwp", "ac_kw", "warnings", "provenance", "unverified_items", "routing")
            if key in meta}
