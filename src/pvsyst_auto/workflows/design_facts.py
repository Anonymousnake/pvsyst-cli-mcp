"""Resolve explicitly labelled design facts without opening PVsyst or choosing a component proxy."""
from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.workflows._source_formats import (
    SourceBlock as _Block, image_excerpts, project_blocks, read_attachment, spreadsheet,
)

_MAX_CHARS, _MAX_RECORDS, _MAX_FACTS = 300_000, 6_000, 1_000
_DASHES = str.maketrans("−–—", "---")
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_VALUE = re.compile(rf"(?P<number>{_NUMBER})\s*(?P<unit>[^\d.,;+\-]*)", re.ASCII)
_ROW = re.compile(r"(?P<label>[^:=：]{1,110})\s*[:=：]\s*(?P<value>.+)")
_TAG = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_WIRE = re.compile(rf"(?:pv\s+)?string\s+({_TAG})\s*(?:->|→)\s*(?:inverter\s+)?({_TAG})\s*[/,]\s*MPPT\s*({_TAG})", re.I)
_SERIES_NOTE = re.compile(r"(?:\d+\s*-\s*)?\(\s*(\d+)\s*\)\s+module strings?(?:\s*-.*)?", re.I)
_UNIT_LABEL = re.compile(r"(.+?)\s*[\[(]([^][()]+)[\])]")
_EQUIPMENT = ("module", "inverter")


@dataclass(frozen=True)
class _Field:
    unit: str
    minimum: float
    maximum: float
    labels: tuple[str, ...]
    integer: bool = False


_FIELDS = {
    "target_dc_kw": _Field("kWp", 0.001, 1e7, ("dc capacity", "array dc capacity", "dc system size", "直流容量", "光伏装机容量")),
    "tilt": _Field("°", 0, 90, ("tilt", "tilt angle", "array tilt", "组件倾角", "倾角")),
    "azimuth": _Field("°", -180, 180, ("pvsyst azimuth", "pvsyst 方位角")),
    "azimuth_bearing": _Field("°", 0, 360, ("azimuth from north", "azimuth bearing", "true azimuth", "方位角（从北顺时针）")),
    "weather.latitude": _Field("°", -90, 90, ("latitude", "纬度")),
    "weather.longitude": _Field("°", -180, 180, ("longitude", "经度")),
    "weather.altitude": _Field("m", -500, 9000, ("altitude", "elevation", "海拔")),
    "year": _Field("", 1969, 2068, ("simulation year", "weather year", "仿真年份"), True),
    "module_count": _Field("", 1, 20_000_000, ("module count", "modules", "number of modules", "total modules", "组件数", "组件数量"), True),
    "uniform_strings": _Field("", 0, 1, ("equal string lengths", "等长组串"), True),
    "modules_per_string": _Field("", 1, 200, ("modules per string", "module series count", "每串组件数"), True),
    "string_count": _Field("", 1, 3_200_000, ("string count", "total strings", "number of strings", "组串数"), True),
    "inverter_count": _Field("", 1, 320_000, ("inverter count", "number of inverters", "逆变器数量"), True),
    "used_mppt_count": _Field("", 1, 3_200_000, ("used mppts", "connected mppts", "已接入mppt数", "使用mppt数"), True),
    "strings_per_mppt": _Field("", 1, 100_000, ("strings per mppt", "每路mppt串数"), True),
    "module.pnom_wp": _Field("Wp", 1, 5000, ("module stc power", "module nominal power", "nominal maximum power", "maximum power at stc", "pmax at stc", "nominal max. power", "pnom", "组件额定功率")),
    "module.vmp_v": _Field("V", 0.1, 2000, ("vmp", "vmpp", "voltage at maximum power", "maximum power voltage", "opt. operating voltage")),
    "module.voc_v": _Field("V", 0.1, 2000, ("voc", "open circuit voltage", "open-circuit voltage")),
    "module.imp_a": _Field("A", 0.01, 2000, ("imp", "impp", "current at maximum power", "maximum power current", "opt. operating current")),
    "module.isc_a": _Field("A", 0.01, 2000, ("isc", "short circuit current", "short-circuit current")),
    "inverter.nominal_ac_kw": _Field("kW", 0.001, 1e6, ("inverter nominal ac power", "nominal ac power", "rated ac power", "ac nominal power", "pnomconv", "逆变器额定交流功率")),
    "inverter.max_ac_kw": _Field("kW", 0.001, 1e6, ("inverter maximum ac power", "maximum ac power", "max. ac power", "逆变器最大交流功率")),
    "inverter.max_dc_voltage_v": _Field("V", 1, 5000, ("maximum input voltage", "maximum dc voltage", "vabsmax", "max. input voltage")),
    "inverter.mppt_min_v": _Field("V", 1, 5000, ("mppt minimum voltage", "minimum mppt voltage", "vmppmin")),
    "inverter.mppt_max_v": _Field("V", 1, 5000, ("mppt maximum voltage", "maximum mppt voltage", "vmppmax")),
    "inverter.mppt_max_operating_current_a": _Field("A", 0.01, 10000, ("max operating current per mppt", "max. input current per mppt")),
    "inverter.mppt_max_short_circuit_current_a": _Field("A", 0.01, 10000, ("max short circuit current per mppt", "max. short-circuit current per mppt")),
    "inverter.ac_voltage_v": _Field("Vac", 1, 100000, ("nominal ac voltage", "rated ac voltage", "inverter output voltage", "voutconv")),
    "inverter.frequency_hz": _Field("Hz", 1, 500, ("rated frequency", "grid frequency", "ac frequency")),
    "inverter.mppt_count": _Field("", 1, 256, ("number of mppt inputs", "number of independent mpp inputs", "number of mppts", "mppt count"), True),
    "dc_wire_length_m": _Field("m", 0.01, 100000, ("dc cable length", "dc wire length", "直流线长")),
    "dc_wiring_equivalent_mohm": _Field("mΩ", 0, 1e7, ("array equivalent dc resistance", "dc wiring equivalent resistance")),
    "losses.dc_wiring_loss_pct": _Field("%", 0, 98.99, ("stc dc wiring loss", "dc wiring loss at stc")),
}
_UNITS = {
    "": {"": 1}, "kWp": {"wp": .001, "kwp": 1, "mwp": 1000, "w": .001, "kw": 1, "mw": 1000},
    "Wp": {"wp": 1, "kwp": 1000, "w": 1, "kw": 1000}, "kW": {"w": .001, "kw": 1, "mw": 1000},
    "°": {"°": 1, "deg": 1, "degree": 1, "degrees": 1, "度": 1}, "V": {"v": 1, "vdc": 1, "kv": 1000, "kvdc": 1000},
    "Vac": {"v": 1, "vac": 1, "kv": 1000, "kvac": 1000}, "A": {"a": 1, "ma": .001}, "Hz": {"hz": 1},
    "m": {"m": 1, "km": 1000, "ft": .3048}, "mΩ": {"mω": 1, "mohm": 1, "ω": 1000, "ohm": 1000}, "%": {"%": 1},
}
_TEXT_FIELDS = {
    "module.model": ("module model", "组件型号"), "module.manufacturer": ("module manufacturer", "组件制造商"),
    "inverter.model": ("inverter model", "逆变器型号"), "inverter.manufacturer": ("inverter manufacturer", "逆变器制造商"),
    "hemisphere": ("hemisphere", "site hemisphere", "半球"),
    "inverter.region": ("inverter region", "grid region", "grid market"),
    "inverter.model_designation": ("type designation", "inverter model designation"),
    "weather.site_label": ("site label", "site name", "站点名称"), "weather.country_code": ("country code", "国家代码"),
    "weather.time_basis": ("weather time basis", "time basis"), "weather.timezone_name": ("weather timezone", "timezone name"),
    "weather.csv_name": ("weather csv", "weather csv name"), "weather.sit_name": ("sit file", "site file"),
    "weather.met_name": ("met file", "meteo file"),
}


def _key(value: str) -> str:
    return " ".join(value.translate(_DASHES).casefold().split())


_LABELS = {alias: field for field, aliases in _TEXT_FIELDS.items() for alias in (field, *aliases)}
_LABELS.update({alias: field for field, desc in _FIELDS.items() for alias in (field, *desc.labels)})
_TOPOLOGY = {"module_count", "modules_per_string", "string_count", "inverter_count", "used_mppt_count", "strings_per_mppt"}
_MISSING = {"", "-", "n/a", "na", "unknown", "tbd", "未提供", "待确认"}
_INHERITED_MODEL_FIELDS = ("model", "manufacturer", "region")


@dataclass(frozen=True)
class _Record:
    label: str
    value: str
    block: _Block
    line: int
    group: str | None
    equipment: str | None
    model: str | None = None
    column: str | None = None


@dataclass(frozen=True)
class _Source:
    entry: dict
    sha256: str
    format: str

    def evidence(self, record: _Record) -> dict:
        where = {"source_id": self.entry["id"], "sha256": self.sha256, "line": record.line, "kind": self.entry["kind"]}
        for key, value in (("path", self.entry.get("path")), ("locator", self.entry.get("locator")), ("page", record.block.page),
                           ("region", record.block.region), ("column", record.column)):
            if value is not None:
                where[key] = value
        if record.block.region is not None and record.block.page is not None:
            where["transcription_sha256"] = hashlib.sha256(record.block.text.encode()).hexdigest()
        return where


def _read_source(workspace, entry, report):
    ext = "text" if entry.get("path") is None else Path(entry.get("path")).suffix.lower().lstrip(".")
    native = ext == "prj" or re.fullmatch(r"vc[a-z0-9]", ext)
    if entry.get("path") and not native and ext not in {"txt", "md", "csv", "pdf", "pan", "ond", "xlsx", "png", "jpg", "jpeg"}:
        raise ValueError("Source extension must be TXT, MD, CSV, PDF, PAN, OND, XLSX, PNG, JPEG, PRJ or VCx")
    if entry.get("path"):
        path, raw = read_attachment(workspace, entry["path"])
    else:
        path, raw = None, entry.get("text").encode("utf-8")
    if ext in ('jpg', 'jpeg', 'png') and entry.get('excerpts') and not entry.get('sha256'):
        raise ValueError('Bind drawing excerpts to the source sha256 from the initial inspection')
    if entry.get('sha256') and hashlib.sha256(raw).hexdigest() != entry['sha256']:
        raise ValueError('Source SHA-256 mismatch. Recheck the revision and its transcription')
    source = _Source(entry, hashlib.sha256(raw).hexdigest(), ext)
    summary = {"id": entry["id"], "sha256": source.sha256, "bytes": len(raw), "kind": entry.get("kind"), "format": ext}
    summary.update({key: entry[key] for key in ("path", "locator", "group", "equipment") if entry.get(key) is not None})
    report["sources"].append(summary)
    if ext in ('jpg', 'jpeg', 'png') and not entry.get('excerpts'):
        _issue(report, 'design_sources.sources.' + entry['id'], 'Image needs a located transcription and source sha256')
    if ext == 'xlsx':
        return source, spreadsheet(raw, entry)
    if ext in ('png', 'jpeg', 'jpg'):
        return source, image_excerpts(raw, entry, report)
    if native:
        return source, project_blocks(raw, ext, summary)
    if ext == "pdf":
        return source, _pdf_blocks(raw, entry, report)
    if ext in {"pan", "ond"}:
        return source, [_native_block(workspace, path, raw, source, summary)]
    if ext == "csv" and entry.get("kind") == "weather":
        if path.parent != (workspace.resolve() / "Meteo"):
            raise ValueError("Weather CSV must be in workspace/Meteo to map to weather.csv_name")
        header = raw.split(b"\n", 1)[0].decode("utf-8-sig")
        if not 2 <= len(next(csv.reader([header], strict=True))) <= 128:
            raise ValueError("Expected a comma-separated weather header")
        summary["header"] = header.rstrip("\r")[:1000]
        return source, [_Block(f"Weather CSV: {path.name}")]
    return source, [_Block(raw.decode("utf-8-sig"))]


def _pdf_blocks(raw, entry, report):
    field = f"design_sources.sources.{entry['id']}"
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("PDF extraction needs the optional project [pdf] extra; inline text is also supported") from exc
    if not raw.startswith(b"%PDF-"):
        raise ValueError("File has no PDF header")
    reader = PdfReader(io.BytesIO(raw))
    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are unsupported")
    pages = len(reader.pages)
    if not 1 <= pages <= 20:
        raise ValueError("PDF must have 1–20 pages; supply a smaller document or relevant text")
    by_page = defaultdict(list)
    for excerpt in entry.get("excerpts", ()):
        if excerpt["page"] > pages:
            raise ValueError(f"Excerpt page {excerpt['page']} is outside this {pages}-page PDF")
        by_page[excerpt["page"]].append(excerpt)
    blocks = []
    size = 0
    for page, pdf_page in enumerate(reader.pages, 1):
        text = pdf_page.extract_text() or ""
        if not any(char.isalnum() for char in text):
            _warn(report, field, f"PDF page {page} has no extractable text (scan or drawing); review its located transcription.")
            if not by_page[page]:
                if entry.get('kind') == 'single_line':
                    _issue(report, field, f'Unresolved single-line drawing on page {page}')
                _question(report, field, f"Supply a checked transcription with page {page} and the drawing region if it contains relevant design values.")
        else:
            blocks.append(_Block(text, page))
        blocks.extend(_Block(ex["text"], page, ex["region"]) for ex in by_page[page])
        size += len(text) + sum(len(ex["text"]) for ex in by_page[page])
        if size > _MAX_CHARS:
            raise ValueError("PDF extraction exceeds 300,000 characters")
    return blocks


def _native_block(workspace, path, raw, source, summary):
    kind = source.format.upper()
    store = ComponentStore(workspace)
    if path.parent != store._folder(kind):
        raise ValueError("Native equipment source must be in its standard workspace component folder")
    # Reuse native parsing on the hashed bytes. No catalog scan or sidecar read is needed.
    result = store._inspect(kind, raw)
    if result.get("structural_errors") or result.get("known_value_errors") or result.get("format") != "text":
        raise ValueError("Native source requires a structurally readable text component with valid known values")
    summary["component_origin"] = "unverified_workspace_file"
    equipment = "module" if kind == "PAN" else "inverter"
    if source.entry.get("equipment") not in (None, equipment):
        raise ValueError("Native component extension conflicts with the assigned equipment role")
    fields = store._extract_specs(kind, store._text(kind, raw)[1])
    identity = {f"{equipment} model": result.get("model"), f"{equipment} manufacturer": result.get("manufacturer"),
                f"{equipment}.file_name": path.name}
    rows = [f"{label}: {value}" for label, value in identity.items() if isinstance(value, str) and value.strip()]
    mapping = (("PNom", "pnom_w", "Wp"), ("Vmp", "vmp_v", "V"), ("Imp", "imp_a", "A"),
               ("Voc", "voc_v", "V"), ("ISC", "isc_a", "A")) if kind == "PAN" else (
        ("PNomConv", "pnom_ac_kw", "kW"), ("maximum ac power", "pmax_ac_kw", "kW"), ("VMppMin", "vmpp_min_v", "V"),
        ("VMPPMax", "vmpp_max_v", "V"), ("VAbsMax", "vabs_max_v", "V"), ("mppt count", "nb_mppt", ""))
    rows.extend(f"{label}: {fields[key]} {unit}" for label, key, unit in mapping if isinstance(fields.get(key), (int, float)))
    return _Block("\n".join(rows), region="ComponentStore inspected fields")


def _split_label(label):
    label = label.strip()
    match = _UNIT_LABEL.fullmatch(label)
    if not match:
        return label, ""
    stem, suffix = match[1].strip(), match[2].strip()
    symbol = {"pmax": "module.pnom_wp", "vmp": "module.vmp_v", "imp": "module.imp_a", "voc": "module.voc_v", "isc": "module.isc_a"}
    return stem, "" if symbol.get(_key(suffix)) == _LABELS.get(_key(stem)) and _key(suffix) in symbol else suffix


def _add_unit(value, unit):
    if not unit or _key(value) in _MISSING:
        return value
    match = _VALUE.fullmatch(value.translate(_DASHES))
    if match and _key(match["unit"]) == _key(unit):
        return value
    return f"{value} {unit}" if re.fullmatch(_NUMBER, value.strip().translate(_DASHES)) else f"{value} [{unit}]"


def _table_records(rows, source, block):
    line, header = rows[0]
    if not 2 <= len(header) <= 128:
        raise ValueError(f"Invalid table width at line {line}")
    heads = [_key(_split_label(cell)[0]) for cell in header]
    if len(set(heads)) != len(heads) or not all(heads):
        raise ValueError(f"Table has blank or duplicate headers at line {line}")
    matrix = heads[0] in {"model", "parameter", "field", "型号", "参数"} and "value" not in heads and not any(
        head in _LABELS or head in {"manufacturer", "equipment", "group", "model"} for head in heads[1:]
    )
    for line, cells in rows[1:]:
        if len(cells) != len(header):
            raise ValueError(f"Table row width differs from header at line {line}")
        if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
            continue
        if matrix:
            if not source.get("equipment"):
                raise ValueError(f"Model-column table at line {line} needs a module or inverter equipment role")
            label, unit = _split_label(cells[0])
            for model, value in zip(header[1:], cells[1:]):
                yield _Record(label, _add_unit(value, unit), block, line, source.get("group"), source.get("equipment"), model, model)
            continue
        data = dict(zip(heads, cells))
        if {"string", "inverter", "mppt"} <= data.keys():
            link = f"String {data['string']} -> {data['inverter']}/MPPT {data['mppt']}"
            if not _WIRE.fullmatch(link):
                raise ValueError(f"Invalid connection at line {line}")
            yield _Record("string_connection", link, block, line, data.get("group") or source.get("group"), None)
        equipment = _key(data.get("equipment") or source.get("equipment") or "") or None
        if equipment not in (None, *_EQUIPMENT):
            raise ValueError(f"Unknown equipment role in table at line {line}")
        group = data.get("group") or source.get("group")
        model = data.get("model") or data.get(f"{equipment}.model") or data.get(f"{equipment} model") or None
        if {"field", "value"} <= data.keys():
            yield _Record(data["field"], _add_unit(data["value"], data.get("unit", "")), block, line, group, equipment, model, "value")
        for column, label, value in zip(header, heads, cells):
            if label in {"group", "equipment", "field", "value", "unit"} or not value:
                continue
            head, unit = _split_label(column)
            yield _Record(head, _add_unit(value, unit), block, line, group, equipment, model, column)


def _records(block, source, ext):
    if ext == "xlsx" or (ext == "csv" and source.get("kind") != "weather"):
        reader = csv.reader(io.StringIO(block.text, newline=""), strict=True)
        rows = [(reader.line_num, [cell.strip() for cell in row]) for row in reader if any(cell.strip() for cell in row)]
        if not rows:
            raise ValueError("Design CSV is empty")
        yield from _table_records(rows, source, block)
        return
    lines = block.text.splitlines()
    table = []
    for number, line in enumerate(lines, 1):
        line = line.strip().lstrip("•").strip()
        if line.startswith("|") or (line.count("|") >= 2 and not re.match(r"^group\s+[^|]+\|", line, re.I)):
            table.append((number, [cell.strip() for cell in line.strip("|").split("|")]))
            continue
        if table:
            yield from _table_records(table, source, block)
            table = []
        group = source.get("group")
        if scoped := re.fullmatch(r"group\s+([^|]{1,160})\|\s*(.+)", line, re.I):
            group, line = scoped[1].strip(), scoped[2]
        if link := _WIRE.fullmatch(line):
            yield _Record("string_connection", line, block, number, group, source.get("equipment"))
        elif row := _ROW.fullmatch(line):
            label, unit = _split_label(row[1])
            yield _Record(label, _add_unit(row[2].strip(), unit), block, number, group, source.get("equipment"))
        elif note := _SERIES_NOTE.fullmatch(line.translate(_DASHES)):
            yield _Record("modules_per_string", note[1], block, number, group, source.get("equipment"))
    if table:
        yield from _table_records(table, source, block)


def _issue(report, field, message):
    report["issues"].append({"field": field, "message": message})


def _warn(report, field, message):
    report["warnings"].append({"field": field, "message": message})


def _question(report, field, message):
    report["questions"].append({"field": field, "message": message})


def _field(record):
    label = _key(record.label)
    if label in _INHERITED_MODEL_FIELDS and record.equipment:
        label = f"{record.equipment}.{label}"
    return _LABELS.get(label, label if label in {"string_connection", "module.file_name", "inverter.file_name"} else None)


def _value(field, raw):
    text = raw.strip().translate(_DASHES)
    if field not in _FIELDS:
        if field in {"module.file_name", "inverter.file_name"}:
            safe_filename(text, ".PAN" if field.startswith("module.") else ".OND")
        if not text or len(text) > 160 or any(ord(char) < 32 for char in text):
            raise ValueError("Expected a nonblank label of at most 160 characters")
        if field == "hemisphere":
            hemisphere = {"north": "north", "northern": "north", "northern hemisphere": "north", "北半球": "north",
                          "south": "south", "southern": "south", "southern hemisphere": "south", "南半球": "south"}.get(_key(text))
            if not hemisphere:
                raise ValueError("Identify the geographic hemisphere as north or south")
            return hemisphere, raw, "", ""
        if field == "string_connection" and not _WIRE.fullmatch(text):
            raise ValueError("Expected a labelled string, inverter and MPPT connection")
        if field == "weather.country_code" and not re.fullmatch(r"[a-zA-Z]{2}", text):
            raise ValueError("Expected a two-letter country code")
        if field in {"weather.csv_name", "weather.sit_name", "weather.met_name"}:
            safe_filename(text, "." + field[8:11])
        return (text.upper() if field == "weather.country_code" else text), raw, "", ""
    desc = _FIELDS[field]
    if field == "modules_per_string" and (note := _SERIES_NOTE.fullmatch(text)):
        text = note[1]
    match = _VALUE.fullmatch(text)
    if not match:
        raise ValueError("Expected one decimal number with the stated unit")
    number, unit = match["number"], match["unit"].strip()
    conversion = _UNITS[desc.unit].get(_key(unit))
    if conversion is None:
        raise ValueError(f"Expected {desc.unit or 'a unitless count'}; found {unit or 'no unit'}")
    try:
        value = Decimal(number) * Decimal(str(conversion))
        if not Decimal(str(desc.minimum)) <= value <= Decimal(str(desc.maximum)):
            raise ValueError(f"Value outside {desc.minimum}–{desc.maximum} {desc.unit}".rstrip())
        if desc.integer and value != value.to_integral_value():
            raise ValueError("Expected an integer count")
        if field == "losses.dc_wiring_loss_pct" and value != value.quantize(Decimal("0.01")):
            raise ValueError("STC DC wiring loss requires 0.01 percentage-point resolution")
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal number") from exc
    return int(value) if desc.integer else float(value), number, unit, desc.unit


def _same(first, second):
    if isinstance(first, str) and isinstance(second, str):
        return _key(first) == _key(second)
    if isinstance(first, bool) != isinstance(second, bool):
        return False
    return first == second


def _add_fact(report, field, value, *, status, raw=None, unit="", canonical_unit="", source=None, scope=None, depends=()):
    if len(report["facts"]) >= _MAX_FACTS:
        raise ValueError("Evidence exceeds the 1,000-fact limit; narrow the source set")
    fact = {
        "id": f"f{len(report['facts']) + 1}", "field": field, "value": value, "unit": canonical_unit,
        "raw_value": raw, "raw_unit": unit, "status": status, "source": source, "scope": scope or {},
        "depends_on": list(depends),
    }
    report["facts"].append(fact)
    return fact


def _collect(workspace, config, report):
    entries = []
    char_count = 0
    for entry in config["sources"]:
        field = f"design_sources.sources.{entry['id']}"
        try:
            source, blocks = _read_source(workspace, entry, report)
            char_count += sum(len(block.text) for block in blocks)
            if char_count > _MAX_CHARS:
                raise ValueError("Combined extracted material exceeds 300,000 characters")
            rows = []
            for block in blocks:
                role = {"pan": "module", "ond": "inverter"}.get(source.format)
                effective = {**entry, "equipment": role} if role else entry
                for record in _records(block, effective, source.format):
                    if len(entries) + len(rows) >= _MAX_RECORDS:
                        raise ValueError("Source set exceeds the 6,000-record limit")
                    rows.append(record)
            entries.extend((source, row) for row in rows)
        except (ValueError, OSError, csv.Error, RuntimeError) as exc:
            _issue(report, field, f"Cannot read source: {exc}" if not isinstance(exc, OSError) else "Cannot open or read the workspace source")
        except Exception as exc:
            if not type(exc).__module__.startswith("pypdf"):
                raise
            _issue(report, field, f"Malformed PDF ({type(exc).__name__})")
    return entries


def _selection(config, spec, report, rows):
    groups = {_key(row.group): row.group for _, row in rows if row.group and _field(row)}
    report['groups'] = sorted(groups.values(), key=_key)
    group = _key(config.get("group")) if config.get("group") else None
    if group is None and len(groups) == 1:
        group = next(iter(groups))
    if (group is None and len(groups) > 1) or (group and group not in groups):
        _issue(report, "design_sources.group", "Select one exact group supported by the documents")
        return {}, []
    scoped_docs = {source.entry["id"] for source, row in rows if row.group and _field(row)}
    array_fields = _TOPOLOGY | {"string_connection", "target_dc_kw", "dc_wire_length_m", "dc_wiring_equivalent_mohm", "losses.dc_wiring_loss_pct"}
    rows = [(source, row) for source, row in rows if (row.group is not None and _key(row.group) == group)
            or (row.group is None and not (source.entry["id"] in scoped_docs and _field(row) in array_fields))]
    selection = {"group": groups.get(group)}
    for role in _EQUIPMENT:
        incoming = (spec.get(role) or {}).get("model") if isinstance(spec.get(role) or {}, dict) else None
        chosen = config.get(f"{role}_model")
        if chosen and incoming and not _same(chosen, incoming):
            _issue(report, f"{role}.model", "Explicit spec and source model selector disagree")
        models = {}
        for _, row in rows:
            field = _field(row) or ""
            if field == f"{role}.model":
                models[_key(row.value)] = row.value
            elif row.model and row.equipment == role:
                models[_key(row.model)] = row.model
        exact = chosen or incoming
        if exact and _key(exact) not in models and (chosen or models):
            _issue(report, f"{role}.model", "Exact model was not found in the selected material; suffixes and grid variants are significant")
        if not exact and len(models) > 1:
            _issue(report, f"{role}.model", "Multiple exact models found; supply the model selector or a scoped equipment table")
        selection[role] = exact or (next(iter(models.values())) if len(models) == 1 else None)
    return selection, rows


def _records_to_facts(report, selection, rows):
    local_models = defaultdict(dict)
    for source, row in rows:
        field = _field(row)
        if field in ("module.model", "inverter.model"):
            role = field.split(".")[0]
            local_models[(source.entry["id"], row.group, role)][_key(row.value)] = row.value
        if row.model and row.equipment:
            local_models[(source.entry["id"], row.group, row.equipment)][_key(row.model)] = row.model
    facts = defaultdict(list)
    for source, row in rows:
        if not (field := _field(row)):
            continue
        role = field.split(".")[0]
        model = row.model
        if model and row.equipment and field in _TOPOLOGY | {"target_dc_kw"} and not _same(model, selection.get(row.equipment)):
            continue
        if role in _EQUIPMENT:
            if row.equipment and role != row.equipment:
                _issue(report, field, f"Source {source.entry['id']} labels the wrong equipment role")
                continue
            known = local_models[(source.entry["id"], row.group, role)]
            if field == f"{role}.model":
                model = row.value
            elif model is None and len(known) == 1:
                model = next(iter(known.values()))
            if model is None or not _same(model, selection.get(role)):
                if model is None:
                    _question(report, field, f"Identify the exact equipment model for {source.entry['id']}, line {row.line}.")
                continue
        where = source.evidence(row)
        where["label"] = row.label[:160]
        scope = {key: val for key, val in (("equipment", role if role in _EQUIPMENT else None), ("group", row.group), ("model", model)) if val}
        status = "transcribed" if row.block.page and row.block.region else source.entry.get("kind")
        if _key(row.value) in _MISSING:
            _question(report, field, f"Supply the missing value in {source.entry['id']}, line {row.line}.")
            facts[field].append(_add_fact(report, field, None, status="unknown", raw=row.value, source=where, scope=scope))
            continue
        if field in {"module.file_name", "inverter.file_name"} and source.format not in {"pan", "ond"}:
            continue
        if source.format in {"pan", "ond"}:
            status = "native_component"
        try:
            value, raw, unit, canonical = _value(field, row.value)
        except ValueError as exc:
            fact = _add_fact(report, field, None, status="invalid", raw=row.value, source=where, scope=scope)
            facts[field].append(fact)
            _issue(report, field, f"{source.entry['id']}, line {row.line}: {exc}")
            continue
        facts[field].append(_add_fact(report, field, value, status=status, raw=raw, unit=unit, canonical_unit=canonical, source=where, scope=scope))
        if row.column and row.model and field != f"{role}.model" and role in _EQUIPMENT and not any(
            fact["source"]["source_id"] == source.entry["id"] for fact in facts[f"{role}.model"]
        ):
            facts[f"{role}.model"].append(_add_fact(report, f"{role}.model", model, status=status, raw=row.column, source=where, scope=scope))
    return facts


def _conflict(report, field, facts, message, *, selected=None):
    conflict = {"field": field, "message": message, "facts": [fact["id"] for fact in facts]}
    if selected is None:
        _issue(report, field, message)
    else:
        conflict["selected"] = selected["id"]
        _warn(report, field, message)
    report["conflicts"].append(conflict)


def _resolve_facts(report, facts, config):
    values = {}
    choices = dict(config.get('select_sources') or {})
    if config.get('inverter_rating_source'):
        if choices.setdefault('inverter.nominal_ac_kw', config['inverter_rating_source']) != config['inverter_rating_source']:
            _issue(report, 'design_sources', 'Conflicting inverter rating selectors')
    for field, choice in choices.items():
        if field == 'string_connection' or not any(f['source']['source_id'] == choice and f['source']['kind'] != 'assumption'
                and f['status'] not in {'invalid','unknown'} for f in facts.get(field, ())):
            _issue(report, 'design_sources.select_sources', f'No eligible source {choice} for {field}')
    for field, candidates in facts.items():
        if not candidates or field == "string_connection" or any(fact["status"] == "invalid" for fact in candidates):
            continue
        candidates = [fact for fact in candidates if fact["status"] != "unknown"]
        if not candidates:
            continue
        preferred = [f for f in candidates if f['source']['source_id'] == choices.get(field) and f['source']['kind'] != 'assumption']
        first = (preferred or candidates)[0]
        if all(_same(first["value"], fact["value"]) for fact in candidates):
            values[field] = first
            continue
        locked = preferred[0] if preferred and all(_same(preferred[0]["value"], f["value"]) for f in preferred) else None
        _conflict(report, field, candidates, "Sources disagree on the selected field; review the cited evidence.", selected=locked)
        if locked:
            values[field] = locked
    return values


def _derive(report, values, facts, field, value, dependencies, *, unit="", status="derived"):
    if field not in values and any(fact["status"] != "unknown" for fact in facts.get(field, ())):
        return
    fact = _add_fact(report, field, value, status=status, canonical_unit=unit, depends=[item["id"] for item in dependencies])
    if field in values and not _same(values[field]["value"], value):
        _conflict(report, field, [values.pop(field), fact], "Derived value conflicts with the stated value.")
        facts[field].append(fact)
    elif field not in values:
        values[field] = fact


def _topology(report, values, facts):
    links = {}
    for fact in facts.get("string_connection", []):
        if fact["status"] in ("unknown", "invalid"):
            continue
        string, inverter, mppt = _WIRE.fullmatch(fact["value"]).groups()
        if _key(string) in links and links[_key(string)][0] != (_key(inverter), _key(mppt)):
            _conflict(report, "string_connection", [links[_key(string)][1], fact], f"String {string} is connected to more than one input.")
            return
        links[_key(string)] = ((_key(inverter), _key(mppt)), fact)
    if links:
        ports = Counter(port for port, _ in links.values())
        dependencies = [fact for _, fact in links.values()]
        _derive(report, values, facts, "string_count", len(links), dependencies)
        _derive(report, values, facts, "inverter_count", len({port[0] for port in ports}), dependencies)
        _derive(report, values, facts, "used_mppt_count", len(ports), dependencies)
        if len(set(ports.values())) == 1:
            _derive(report, values, facts, "strings_per_mppt", next(iter(ports.values())), dependencies)
        elif "strings_per_mppt" in values:
            _conflict(report, "strings_per_mppt", [values.pop("strings_per_mppt"), *dependencies], "Declared uniform MPPT allocation conflicts with the drawing.")
        _derive(report, values, facts, "mppt_allocation", dict(sorted((f"{inv}/{port}", count) for (inv, port), count in ports.items())), dependencies)
    if 'string_count' not in values and 'used_mppt_count' in values and 'strings_per_mppt' in values:
        a, b = (values[k] for k in ('used_mppt_count', 'strings_per_mppt'))
        if a['value'] * b['value'] <= _FIELDS['string_count'].maximum:
            _derive(report, values, facts, 'string_count', a['value'] * b['value'], (a, b))
    if 'modules_per_string' not in values and 'module_count' in values and 'string_count' in values:
        a, b = (values[k] for k in ('module_count', 'string_count'))
        length, left = divmod(a['value'], b['value'])
        if not left and 1 <= length <= 200 and values.get('uniform_strings', {}).get('value') == 1:
            _derive(report, values, facts, 'modules_per_string', length, (a, b, values['uniform_strings']))
    _multiply(report, values, facts, "module_count", "modules_per_string", "string_count")
    if all(k in values for k in ("module_count", "modules_per_string")) and "string_count" not in values and not any(fact["status"] != "unknown" for fact in facts.get("string_count", ())):
        a, b = (values[k] for k in ("module_count", "modules_per_string"))
        quotient, remainder = divmod(a["value"], b["value"])
        if not remainder and 1 <= quotient <= _FIELDS["string_count"].maximum:
            _derive(report, values, facts, "string_count", quotient, (a, b))
        else:
            _conflict(report, "string_count", [a, b], "Module count is not a supported whole number of strings.")
    _multiply(report, values, facts, "target_dc_kw", "module_count", "module.pnom_wp", scale=0.001, unit="kWp")
    _multiply(report, values, facts, "inverter.total_nominal_ac_kw", "inverter_count", "inverter.nominal_ac_kw", unit="kW")
    if all(key in values for key in ("target_dc_kw", "inverter.total_nominal_ac_kw")):
        dc, ac = (values[key] for key in ("target_dc_kw", "inverter.total_nominal_ac_kw"))
        _derive(report, values, facts, "dc_ac_ratio", round(dc["value"] / ac["value"], 9), (dc, ac))


def _multiply(report, values, facts, field, left, right, *, scale=1, unit=""):
    if left in values and right in values:
        a, b = values[left], values[right]
        exact = Decimal(str(a["value"])) * Decimal(str(b["value"])) * Decimal(str(scale))
        value = int(exact) if not unit else float(exact)
        _derive(report, values, facts, field, value, (a, b), unit=unit)


def _physical_checks(report, values):
    for left, right, relation in (
        ("module.voc_v", "module.vmp_v", "gt"), ("module.isc_a", "module.imp_a", "ge"),
        ("inverter.max_ac_kw", "inverter.nominal_ac_kw", "ge"),
        ("inverter.mppt_max_v", "inverter.mppt_min_v", "gt"), ("inverter.max_dc_voltage_v", "inverter.mppt_max_v", "ge"),
        ("inverter.mppt_max_short_circuit_current_a", "inverter.mppt_max_operating_current_a", "ge"),
    ):
        if left in values and right in values:
            a, b = values[left]["value"], values[right]["value"]
            if (a <= b if relation == "gt" else a < b):
                _conflict(report, left, [values[left], values[right]], f"{left} must be {'greater than' if relation == 'gt' else 'at least'} {right}.")
    if all(field in values for field in ("module.vmp_v", "module.imp_a", "module.pnom_wp")):
        voltage, current, power = (values[field] for field in ("module.vmp_v", "module.imp_a", "module.pnom_wp"))
        if abs(voltage["value"] * current["value"] / power["value"] - 1) > 0.03:
            _conflict(report, "module.pnom_wp", [power, voltage, current], "STC power differs from Vmp × Imp by more than 3%.")
    if "used_mppt_count" in values and "inverter.mppt_count" in values and "inverter_count" in values:
        used, available, count = (values[key] for key in ("used_mppt_count", "inverter.mppt_count", "inverter_count"))
        per_inverter = Counter(key.rsplit("/", 1)[0] for key in values.get("mppt_allocation", {}).get("value", {}))
        if used["value"] > available["value"] * count["value"] or any(n > available["value"] for n in per_inverter.values()):
            _conflict(report, "used_mppt_count", [used, available, count], "Drawing uses more MPPT inputs than the inverter configuration provides.")

    slots = values.get("mppt_allocation", {}).get("value", {})
    parallel = max(slots.values()) if slots else values.get("strings_per_mppt", {}).get("value")
    for quantity, multiplier, boundary, less in (
        ("module.voc_v", "modules_per_string", "inverter.max_dc_voltage_v", False),
        ("module.vmp_v", "modules_per_string", "inverter.mppt_max_v", False),
        ("module.vmp_v", "modules_per_string", "inverter.mppt_min_v", True),
        ("module.imp_a", None, "inverter.mppt_max_operating_current_a", False),
        ("module.isc_a", None, "inverter.mppt_max_short_circuit_current_a", False),
    ):
        count = values.get(multiplier, {}).get("value") if multiplier else parallel
        if quantity not in values or boundary not in values or count is None:
            continue
        actual, limit = values[quantity]["value"] * count, values[boundary]["value"]
        if (actual < limit if less else actual > limit):
            scale = values.get(multiplier) if multiplier else (values.get("mppt_allocation") or values.get("strings_per_mppt"))
            _conflict(report, boundary, [values[quantity], values[boundary], scale],
                      f"STC wiring implies {actual:.6g} {values[boundary]['unit']}, outside the declared limit of {limit:g}.")


def _get(spec, path):
    current = spec
    for key in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _put(spec, report, path, value):
    keys = path.split(".")
    current = spec
    for key in keys[:-1]:
        if current.get(key) is None:
            current[key] = {}
        current = current[key]
        if not isinstance(current, dict):
            _issue(report, path, "Explicit spec has an incompatible parent object")
            return
    old = current.get(keys[-1])
    if old is None:
        current[keys[-1]] = value
        report["applied"][path] = value
    elif not _same(old, value):
        _issue(report, path, "Explicit spec and source-derived value disagree; explicit value retained")


def _apply_equipment(spec, report, values):
    for role in _EQUIPMENT:
        filename = values.get(f"{role}.file_name")
        model = values.get(f"{role}.model", {}).get("value")
        maker = values.get(f"{role}.manufacturer", {}).get("value")
        old_model, old_maker = (_get(spec, f"{role}.{key}") for key in ("model", "manufacturer"))
        for key, old, new in (("model", old_model, model), ("manufacturer", old_maker, maker)):
            if old is not None and new is not None and not _same(old, new):
                _issue(report, f"{role}.{key}", "Explicit equipment identity disagrees with source evidence")
        if _get(spec, f"{role}.file_name") is not None:
            if filename:
                _put(spec, report, f"{role}.file_name", filename["value"])
            else:
                _question(report, f"{role}.file_name", "Verify the specified component file matches the document model and ratings.")
            continue
        if filename and old_model is None and old_maker is None:
            _put(spec, report, f"{role}.file_name", filename["value"])
        elif model and maker:
            _put(spec, report, f"{role}.model", model)
            _put(spec, report, f"{role}.manufacturer", maker)
        elif not (old_model and old_maker):
            _question(report, role, "Provide the exact manufacturer and model, or a matching workspace component filename.")


def _apply_topology(spec, report, values):
    layout = {key: values[key]["value"] for key in sorted(_TOPOLOGY | {"mppt_allocation"}) if key in values}
    report["topology"] = layout
    length, strings, inverters, used, uniform = (layout.get(key) for key in (
        "modules_per_string", "string_count", "inverter_count", "used_mppt_count", "strings_per_mppt"))
    ports = layout.get("mppt_allocation", {})
    if spec.get("subarrays") is not None:
        existing = spec["subarrays"]
        if layout and existing:
            from pvsyst_auto.workflows._source_totals import verify_source_totals
            try:
                verify_source_totals(existing, layout, report)
            except (ValueError, KeyError, TypeError) as exc:
                _issue(report, 'subarrays', str(exc))
        if len(existing) == 1 and ports and inverters == 1 and existing[0].get('strings_per_mppt') is not None:
            if not _same(existing[0]['strings_per_mppt'], list(ports.values())):
                _issue(report, 'subarrays.0.strings_per_mppt', 'Explicit subarray disagrees with source wiring')
        return
    if any(spec.get(key) is not None for key in ("capacity", "electrical_design", "template_project")) or spec.get("sizing_mode") == "auto_from_components":
        if strings:
            _question(report, "subarrays", "Reconcile the solved or template wiring with the source topology.")
        return
    if spec.get("scope") not in (None, "fixed_unshaded_grid", "ground_sheds", "ground_tracker"):
        _question(report, "subarrays", "Map the extracted wiring manually for this design scope.")
        return
    if not all(item is not None for item in (length, strings, inverters, used)) or (not ports and uniform is None):
        _question(report, "subarrays", "Confirm string length, string and inverter counts, and wiring per used MPPT.")
        return
    if inverters != 1:
        _question(report, "subarrays", "Provide an explicit plan for the source's multi-inverter wiring.")
        return
    if used > 256 or strings > 100000:
        _issue(report,'subarrays','Split aggregate counts into explicit native subarrays or use a network')
        return
    port_labels = {key.rsplit("/", 1)[1]: count for key, count in ports.items()}
    if port_labels and all(label.isascii() and label.isdigit() for label in port_labels):
        if set(port_labels) != {str(n) for n in range(1, used + 1)}:
            _question(report, "subarrays", "Confirm physical MPPT order; numbered inputs do not run from 1 without gaps.")
            return
        allocation = [port_labels[str(n)] for n in range(1, used + 1)]
    else:
        allocation = list(ports.values()) if ports else [uniform] * used
    if sum(allocation) != strings or len(allocation) != used or used > 256 or strings > 100000:
        _issue(report, "subarrays", "MPPT allocation does not agree with the supported string and input counts")
        return
    if any(item["field"].split(".")[0] in _TOPOLOGY | {"string_connection", "subarrays"} for item in report["issues"]):
        return
    _put(spec, report, "subarrays", [{"label": "Array 1", "n_mod_serie": length, "n_string_ch": strings,
                                      "n_inverter": inverters, "n_inv_mppt": used, "strings_per_mppt": allocation}])


def _convert_azimuth(spec, report, values, facts):
    bearing = values.get("azimuth_bearing")
    if not bearing:
        return
    hemisphere = values.get("hemisphere")
    latitude = values.get("weather.latitude")
    explicit = _get(spec, "weather.latitude")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and -90 <= explicit <= 90:
        if latitude and not _same(explicit, latitude["value"]):
            _issue(report, "azimuth", "Cannot convert north-based azimuth with conflicting source and explicit site latitude")
            return
        if latitude is None and explicit:
            latitude = _add_fact(report, "weather.latitude", explicit, status="explicit_spec", raw=explicit,
                                 unit="°", canonical_unit="°", source={"spec_field": "weather.latitude"})
    if any(item["field"] in {"weather.latitude", "hemisphere"} for item in report["issues"]):
        return
    if latitude and latitude["value"]:
        side = "north" if latitude["value"] > 0 else "south"
        if hemisphere and hemisphere["value"] != side:
            _conflict(report, "hemisphere", [hemisphere, latitude], "Declared hemisphere contradicts the signed site latitude.")
            return
        hemisphere = hemisphere or latitude
    elif hemisphere:
        side = hemisphere["value"]
    else:
        _question(report, "azimuth", "Provide the site hemisphere or a nonzero signed latitude for conversion from north-based bearing.")
        return
    angle = Decimal(str(bearing["value"]))
    angle = angle - 180 if side == "north" else -angle
    if angle <= -180:
        angle += 360
    if "azimuth" in values and abs(angle) == abs(values["azimuth"]["value"]) == 180:
        angle = values["azimuth"]["value"]
    _derive(report, values, facts, "azimuth", float(angle), (bearing, hemisphere), unit="°")


def _apply_values(spec, config, report, values):
    direct = {"target_dc_kw", "year", "tilt", "azimuth", "losses.dc_wiring_loss_pct"}
    for field, fact in values.items():
        if field in direct or field.startswith("weather."):
            if field == "azimuth" and isinstance(spec.get("azimuth"), (int, float)) and abs(spec["azimuth"]) == abs(fact["value"]) == 180:
                continue
            if field == "losses.dc_wiring_loss_pct" and (_get(spec, "losses.dc_wiring") is not None or "dc_wiring_equivalent_mohm" in values):
                _issue(report, field, "Percentage and resistance descriptions of DC wiring need an explicit choice")
                continue
            _put(spec, report, field, fact["value"])
    if "weather.csv_name" in values:
        _put(spec, report, "weather.mode", "csv")
    _apply_equipment(spec, report, values)
    _apply_topology(spec, report, values)
    for path in ("capacity.target_dc_kw", "electrical_design.target_dc_kw"):
        supplied, resolved = _get(spec, path), _get(spec, "target_dc_kw")
        if supplied is not None and resolved is not None and not _same(supplied, resolved):
            _issue(report, path, "Explicit nested target disagrees with source capacity")
    if resistance := values.get("dc_wiring_equivalent_mohm"):
        subarrays = spec.get("subarrays") or []
        if (isinstance(subarrays, list) and len(subarrays) == 1 and isinstance(subarrays[0], dict)
                and subarrays[0].get("label") and _get(spec, "losses.dc_wiring_loss_pct") is None
                and "losses.dc_wiring_loss_pct" not in values):
            _put(spec, report, "losses.dc_wiring", {"mode": "resistance", "by_subarray": [
                {"label": subarrays[0]["label"], "equivalent_mohm": resistance["value"]}]})
        else:
            _question(report, "losses.dc_wiring", "Confirm which single labelled subarray the stated equivalent resistance applies to.")
    if "dc_wire_length_m" not in values and _get(spec, "losses.dc_wiring") is None:
        _question(report, "dc_wire_length_m", "Confirm DC route lengths and conductor details before deriving resistance.")
    for field, message in (
        ("new_project", "Supply the name of the new modelling project."), ("year", "Confirm the simulation year."),
        ("target_dc_kw", "Confirm installed STC capacity or provide module count and STC power."),
        ("tilt", "Confirm the array tilt in degrees."), ("azimuth", "Confirm the azimuth convention and array azimuth."),
    ):
        if _get(spec, field) is None:
            _question(report, field, message)
    mode = _get(spec, "weather.mode") or "existing"
    for key in {"existing": ("sit_name", "met_name"), "synthetic_from_site": ("sit_name",),
                "csv": ("csv_name", "country_code", "time_basis")}.get(mode, ()):
        if _get(spec, f"weather.{key}") is None:
            _question(report, f"weather.{key}", f"Supply {key} for weather mode {mode}.")
    for field in ("module.imp_a", "module.isc_a", "inverter.mppt_max_operating_current_a", "inverter.mppt_max_short_circuit_current_a"):
        role = field.split(".")[0]
        if field not in values and (values.get(f"{role}.model") or config.get(f"{role}_model")):
            _question(report, field, "Confirm the exact-model current value before electrical sizing or limit checks.")


def resolve_design_facts(workspace: Path, spec: dict, *, collected=None) -> tuple[dict, dict]:
    """Consume an optional API-validated design_sources dict and return spec plus evidence.

    The workflow accepts the Python dump of DesignSources. Callers gate backend use on issues.
    """
    result = deepcopy(spec)
    raw = result.pop("design_sources", None)
    report = {"issues": [], "warnings": [], "facts": [], "questions": [], "conflicts": [],
              "sources": [], "selection": {}, "applied": {}, "topology": {}, "resolved": {}, "review_required": False}
    if raw is None:
        return result, report
    if not isinstance(raw, dict) or not isinstance(raw.get("sources"), list):
        _issue(report, "design_sources", "Pass a validated design_sources dictionary from the API")
    else:
        try:
            if collected is None:
                rows = _collect(Path(workspace), raw, report)
            else:
                rows, sources = collected
                report['sources'] = sources
            selection, rows = _selection(raw, result, report, rows)
            report["selection"] = selection
            facts = _records_to_facts(report, selection, rows)
            values = _resolve_facts(report, facts, raw)
            _convert_azimuth(result, report, values, facts)
            _topology(report, values, facts)
            _physical_checks(report, values)
            report["resolved"] = {field: fact["id"] for field, fact in values.items()}
            _apply_values(result, raw, report, values)
        except ValueError as exc:
            _issue(report, "design_sources", str(exc))
    if not report["facts"] and not report["issues"]:
        _question(report, "design_sources", "Provide material with labelled design values or located diagram transcriptions.")
    report["review_required"] = bool(report["issues"] or report["warnings"] or report["questions"] or any(
        fact["status"] in {"transcribed", "assumption", "native_component"} for fact in report["facts"]
    ))
    return result, report
