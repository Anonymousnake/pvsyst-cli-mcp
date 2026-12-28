"""Source decoding, evidence records, and labelled design table parsing."""
from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from pathlib import Path

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.workflows._design_fact_lines import (
    check_pdf_matrix, inverter_readings, labelled_parts, pipe_letterhead, repeated_assignment,
)
from pvsyst_auto.workflows._design_facts_geo import (
    dxf_source_blocks, extract_pdf_page_text, parse_scoped_sld,
)
from pvsyst_auto.workflows._equipment_columns import EXTRA_RATINGS
from pvsyst_auto.workflows._equipment_ratings import front_stc
from pvsyst_auto.workflows._equipment_text import context_rows, retired_sections
from pvsyst_auto.workflows._equipment_catalog import model_code
from pvsyst_auto.workflows._pv_fact_tables import converter_cells, model_matrix, pv_cells
from pvsyst_auto.workflows._schedule_csv import read_csv_rows
from pvsyst_auto.workflows._weather_csv_routing import classify_csv_entry, weather_csv_info
from pvsyst_auto.workflows._equipment_tables import ModelColumnError, long_field, matrix_field, model_columns, table_style
from pvsyst_auto.workflows.attachments import (
    SourceBlock as _Block, image_excerpts, project_blocks, read_attachment, spreadsheet,
)

_MAX_CHARS, _MAX_RECORDS, _MAX_FACTS = 300_000, 6_000, 1_000
_MAX_METER_ROWS = 600_000
_MAX_METER_LINE = 64 * 1024
_METER_TIMESTAMP = re.compile(r"(?<![a-z0-9])(?:time[ _-]?stamp|date[ _-]?time|date|time|ts)(?![a-z0-9])|时间|日期", re.I)
_METER_DATE = re.compile(r"(\d{4}|\d{1,2})([-/.])(\d{1,2})\2(\d{4}|\d{1,2})(?:[ T](\d{1,2})(:\d{2}.*))?", re.ASCII)
_DASHES = str.maketrans("−–—﹣－＋", "-----+")
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_SITE_ELEVATION = re.compile(
    rf"(?:approximately\s+)?(?P<height>{_NUMBER}\s*m)\s+(?:above (?:mean )?sea level|a(?:m)?sl)"
    r"(?:\s*\((?:design|planning) datum, not surveyed\))?"
    r"(?:,\s*(?:an?\s+)?(?:approximate\s+)?(?:planning|site|design) datum"
    r"(?:,\s*not\s+(?:(?:a|the)\s+)?(?:weather\s+)?station elevation)?)?\.?", re.I)
_VALUE = re.compile(rf"(?P<number>{_NUMBER})\s*(?P<unit>(?:[^\d.,;+\-\s][^\d.,;+\-]*(?:(?<!\s)[23])?)?)", re.ASCII)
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


_INJECTION_LABELS = ("grid export limit", "grid injection limit", "上网功率上限", "上网功率限制", "并网点上网功率上限")
_APPROVAL_LABELS = ("grid approval capacity", "approved ac capacity", "并网容量", "接入容量", "并网批复容量", "核准交流容量")
_INJECTION_LIMITS = frozenset(("grid_export_limit_kw", *_INJECTION_LABELS))


_FIELDS = {
    "target_dc_kw": _Field("kWp", 0.001, 1e7, ("dc capacity", "array dc capacity", "dc system size", "直流容量", "光伏装机容量")),
    "ac_capacity_kw": _Field("kW", 0.001, 1e7, ("ac capacity", "installed ac capacity", "交流装机容量", "交流容量")),
    "tilt": _Field("°", 0, 90, ("tilt", "tilt angle", "array tilt", "组件倾角", "倾角")),
    "azimuth": _Field("°", -180, 180, ("pvsyst azimuth", "pvsyst 方位角")),
    "azimuth_bearing": _Field("°", 0, 360, ("azimuth from north", "azimuth bearing", "true azimuth", "方位角（从北顺时针）")),
    "weather.latitude": _Field("°", -90, 90, ("latitude", "纬度")),
    "weather.longitude": _Field("°", -180, 180, ("longitude", "经度")),
    "weather.altitude": _Field("m", -500, 9000, ("altitude", "elevation", "海拔")),
    "year": _Field("", 1969, 2068, ("simulation year", "weather year", "仿真年份"), True),
    "module_count": _Field("", 1, 20_000_000, ("module count", "modules", "number of modules", "total modules", "组件数", "组件数量"), True),
    "uniform_strings": _Field("", 0, 1, ("equal string lengths", "等长组串"), True),
    "modules_per_string": _Field("", 1, 200, ("modules per string", "module series count", "modules in series", "series modules", "每串组件数"), True),
    "strings_per_inverter": _Field("", 1, 100000, ("strings per inverter", "strings per converter", "strings/inverter"), True),
    "used_mppts_per_inverter": _Field("", 1, 256, ("mppt per inverter", "mppts per inverter", "used mppts per inverter", "used trackers per inverter"), True),
    "string_count": _Field("", 1, 3_200_000, ("string count", "total strings", "number of strings", "组串数"), True),
    "inverter_count": _Field("", 1, 320_000, ("inverter count", "number of inverters", "逆变器数量"), True),
    "used_mppt_count": _Field("", 1, 3_200_000, ("used mppts", "connected mppts", "已接入mppt数", "使用mppt数"), True),
    "strings_per_mppt": _Field("", 1, 100_000, ("strings per mppt", "parallel strings per mppt", "每路mppt串数"), True),
    "module.pnom_wp": _Field("Wp", 1, 5000, ("module stc power", "module nominal power", "nominal maximum power", "maximum power at stc", "pmax at stc", "nominal max. power", "pnom", "组件额定功率")),
    "module.vmp_v": _Field("V", 0.1, 2000, ("vmp", "vmpp", "voltage at maximum power", "maximum power voltage", "opt. operating voltage")),
    "module.voc_v": _Field("V", 0.1, 2000, ("voc", "open circuit voltage", "open-circuit voltage")),
    "module.imp_a": _Field("A", 0.01, 2000, ("imp", "impp", "current at maximum power", "maximum power current", "opt. operating current")),
    "module.isc_a": _Field("A", 0.01, 2000, ("isc", "short circuit current", "short-circuit current")),
    "inverter.nominal_ac_kw": _Field("kW", 0.001, 1e6, ("inverter nominal ac power", "inverter rated ac power", "nominal ac power", "rated ac power", "ac nominal power", "pnomconv", "逆变器额定交流功率")),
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
    "ambiguous_capacity_kw": _Field("kW", 0.001, 1e7, ("ambiguous capacity", "project capacity", "installed capacity", "system capacity", "plant capacity", "装机容量", "拟建容量", "项目容量")),
    "grid_export_limit_kw": _Field("kW", 0.001, 1e7, (*_INJECTION_LABELS, *_APPROVAL_LABELS, "interconnection limit", "ac grid limit")),
    "transformer_capacity_kw": _Field("kW", 0.001, 1e7, ("transformer capacity", "transformer nominal power", "transformer capacity limit", "变压器容量上限", "变压器容量")),
    "transformer_capacity_kva": _Field("kVA", 0.001, 1e7, ("transformer apparent power",)),
    "available_area_m2": _Field("m²", 1.0, 1e9, ("available area", "net roof area", "usable roof area", "roof area", "usable area", "site area", "屋面净面积", "可用屋面面积", "屋面可用面积", "屋面面积", "场区可用面积", "场区净面积")),
    "gross_area_m2": _Field("m²", 1.0, 1e9, ("gross area", "gross roof area", "total roof area", "总屋面面积", "屋面总面积", "地块总面积")),
    "exclusion_area_m2": _Field("m²", 0.0, 1e9, ("exclusion area", "keepout area", "禁建区面积", "障碍物面积")),
    "obstacle_count": _Field("", 0, 10000, ("obstacle count", "obstacles", "障碍物数量"), True),
    "roof_length_m": _Field("m", 0.5, 2000.0, ("roof length", "屋面长度", "屋顶长度")),
    "roof_width_m": _Field("m", 0.5, 2000.0, ("roof width", "屋面宽度", "屋顶宽度")),
    "parapet_height_m": _Field("m", 0.0, 20.0, ("parapet height", "女儿墙高度")),
    "design_min_temp_c": _Field("°C", -60.0, 40.0, ("design minimum temperature", "minimum design temperature", "extreme minimum temperature", "min ambient temperature", "极端最低温度", "设计最低温度", "最低设计温度")),
    "meter_year": _Field("", 1969, 2068, ("meter year", "billing year", "measured year", "电表年份", "实测年份"), True),
    "annual_load_kwh": _Field("kWh", 1.0, 1e11, ("annual electricity consumption", "annual load", "年用电量")),
}
_FIELDS.update({name: _Field(unit, minimum, maximum, (), integer=not unit)
                for name, (unit, minimum, maximum) in EXTRA_RATINGS.items()})
_UNITS = {
    "W": {"w": 1, "wdc": 1, "w dc": 1, "kw": 1000},
    "kVA": {"va": .001, "kva": 1, "mva": 1000},
    "": {"": 1}, "kWp": {"wp": .001, "kwp": 1, "mwp": 1000, "w": .001, "kw": 1, "mw": 1000},
    "Wp": {"wp": 1, "kwp": 1000, "w": 1, "kw": 1000}, "kW": {"w": .001, "kw": 1, "mw": 1000, "wac": .001, "kwac": 1, "mwac": 1000},
    "°": {"°": 1, "deg": 1, "degree": 1, "degrees": 1, "度": 1}, "V": {"v": 1, "vdc": 1, "kv": 1000, "kvdc": 1000},
    "Vac": {"v": 1, "vac": 1, "kv": 1000, "kvac": 1000}, "A": {"a": 1, "ma": .001}, "Hz": {"hz": 1},
    "m": {"m": 1, "km": 1000, "ft": .3048}, "mΩ": {"mω": 1, "mohm": 1, "ω": 1000, "ohm": 1000}, "%": {"%": 1},
    "m²": {"m2": 1, "m²": 1, "sqm": 1, "平方米": 1, "平米": 1, "ha": 10000, "公顷": 10000},
    "°C": {"°c": 1, "c": 1, "degc": 1, "℃": 1},
    "kWh": {"kwh": 1, "mwh": 1000, "gwh": 1000000, "度": 1, "万度": 10000},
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
_LABELS.update({'station strings': 'string_count', 'plant total strings': 'string_count', 'ordered module model': 'module.model',
                'nominal ac active power': 'inverter.nominal_ac_kw', 'rated ac active power': 'inverter.nominal_ac_kw',
                'maximum ac active power': 'inverter.max_ac_kw', 'maximum active power': 'inverter.max_ac_kw',
                'maximum apparent power': 'inverter.max_apparent_kva', 'maximum ac apparent power': 'inverter.max_apparent_kva',
                'independent mppt count': 'inverter.mppt_count', 'inputs per mppt': 'inverter.ports_per_mppt',
                'independent mppts per inverter': 'inverter.mppt_count', 'string sockets per tracker': 'inverter.ports_per_mppt',
                'dc absolute maximum': 'inverter.max_dc_voltage_v', 'absolute maximum dc voltage': 'inverter.max_dc_voltage_v',
                'nominal input': 'inverter.reference_dc_v', 'start-up': 'inverter.start_voltage_v',
                'maximum operating current per mppt': 'inverter.mppt_max_operating_current_a',
                'maximum short circuit current per mppt': 'inverter.mppt_max_short_circuit_current_a',
                'terminal rating': 'inverter.port_max_operating_current_a', 'maximum connected dc': 'inverter.max_connected_kwp',
                'total dc operating limit': 'inverter.unit_max_operating_current_a',
                'total short circuit limit': 'inverter.unit_max_short_circuit_current_a',
                'maximum continuous active power': 'inverter.max_ac_kw', 'continuous active ceiling': 'inverter.max_ac_kw'})
_TOPOLOGY = {"module_count", "modules_per_string", "string_count", "inverter_count", "used_mppt_count",
             "strings_per_mppt", "strings_per_inverter", "used_mppts_per_inverter"}
_MISSING = {"", "-", "n/a", "na", "unknown", "tbd", "未提供", "待确认"}
_INHERITED_MODEL_FIELDS = ("model", "manufacturer", "region")
_AMBIGUOUS_CAPACITY_LABELS = frozenset({
    "光伏装机容量", "装机容量", "拟建容量", "项目容量",
    "installed capacity", "project capacity", "system capacity", "plant capacity",
})
_CAPACITY_UNITS = {
    'mw': 'ambiguous_capacity_kw', 'kw': 'ambiguous_capacity_kw', 'w': 'ambiguous_capacity_kw',
    'mwp': 'target_dc_kw', 'kwp': 'target_dc_kw', 'wp': 'target_dc_kw',
    'mwac': 'ac_capacity_kw', 'kwac': 'ac_capacity_kw', 'wac': 'ac_capacity_kw',
}
_SCOPE_KEYS = ("row_id", "zone_id", "area_id", "block_id", "array_id", "equipment_id", "device_id",
               "inverter_id", "feeder_id", "row", "zone", "area", "block", "array", "feeder")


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
    feeder: str | None = None
    original: str | None = None
    quantity_scope: tuple[tuple[str, str], ...] = ()
    rating_evidence: tuple[tuple[str, str | int | dict], ...] = ()

    @cached_property
    def metadata(self):
        return dict(self.rating_evidence)

    @cached_property
    def label_key(self):
        return _key(self.label)


@dataclass(frozen=True, kw_only=True)
class _PdfPage(_Block):
    line_numbers: list[int]


@dataclass(frozen=True, kw_only=True)
class _MeterYear(_Block):
    line: int
    column: str


@dataclass(frozen=True, kw_only=True)
class _WeatherFile(_Block):
    line: int


@dataclass(frozen=True)
class _Source:
    entry: dict
    sha256: str
    format: str

    def metadata(self) -> dict:
        keys = ("path", "locator", "revision", "stage")
        if self.format == "dxf":
            keys += ("dxf_layers", "dxf_unit_scale")
        return {key: self.entry[key] for key in keys if self.entry.get(key) is not None}

    def evidence(self, record: _Record) -> dict:
        where = {"source_id": self.entry["id"], "sha256": self.sha256, "line": record.line,
                 "kind": self.entry["kind"], **self.metadata()}
        for key, value in (("page", record.block.page), ("region", record.block.region), ("column", record.column)):
            if value is not None:
                where[key] = value
        if record.original:
            where["text"] = record.original
        if record.feeder:
            where["feeder"] = record.feeder
        where.update(record.metadata)
        if record.block.region is not None and record.block.page is not None:
            where["transcription_sha256"] = hashlib.sha256(record.block.text.encode()).hexdigest()
        return where


def _checked_sha256(raw, entry):
    expected = entry.get("sha256")
    if entry.get("excerpts") and not expected:
        raise ValueError("Bind located excerpts to the source sha256 from the initial inspection")
    actual = hashlib.sha256(raw).hexdigest()
    if expected is not None and actual != expected:
        raise ValueError("Source SHA-256 mismatch. Recheck the revision and its transcription")
    return actual


def _read_source(workspace, entry, report, *, documents=()):
    if entry.get("path"):
        entry = {**entry, "path": entry["path"].replace("\\", "/")}
    ext = "text" if entry.get("path") is None else Path(entry.get("path")).suffix.lower().lstrip(".")
    meter_csv = ext == "csv" and entry.get("kind") == "meter"
    native = ext == "prj" or re.fullmatch(r"vc[a-z0-9]", ext)
    if entry.get("path") and not native and ext not in {"txt", "md", "csv", "pdf", "pan", "ond", "xlsx", "dxf", "png", "jpg", "jpeg"}:
        raise ValueError("Source extension must be TXT, MD, CSV, PDF, PAN, OND, XLSX, DXF, PNG, JPEG, PRJ or VCx")
    if entry.get("path"):
        path, raw = read_attachment(workspace, entry["path"], limit=(32 if meter_csv else 8) * 1024**2)
    else:
        path, raw = None, entry.get("text").encode("utf-8")
    digest = _checked_sha256(raw, entry)
    if ext == "csv" and entry.get("kind", "design") == "design":
        entry = classify_csv_entry(entry, path, raw, workspace, documents=documents)
    source = _Source(entry, digest, ext)
    summary = {"id": entry["id"], "sha256": source.sha256, "bytes": len(raw), "kind": entry.get("kind"),
               "format": ext, **source.metadata()}
    summary.update({key: entry[key] for key in ("group", "equipment") if entry.get(key) is not None})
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
        return source, _verified_pdf_blocks(raw, entry, report)
    if ext == "dxf":
        return source, dxf_source_blocks(workspace, path, raw, entry, summary)
    if ext == "pan" and path.parent == workspace.resolve() / "UserData":
        from .attachments import supplier_pan_block
        block = supplier_pan_block(raw, entry, summary)
        return _Source({**entry, "equipment": "module"}, digest, "txt"), [block]
    if ext in {"pan", "ond"}:
        return source, [_native_block(workspace, path, raw, source, summary)]
    if ext == "csv" and entry.get("kind") == "weather":
        if path.parent != (workspace.resolve() / "Meteo"):
            raise ValueError("Use a workspace-relative weather source path such as Meteo/weather.csv")
        summary.update(weather_csv_info(path, raw, documents))
        return source, [_WeatherFile(path.name, line=summary["header_line"])]
    if meter_csv:
        with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="") as stream:
            blocks = _meter_csv_blocks(stream, summary, report)
        if blocks is not None:
            return source, blocks
        if len(raw) > 8 * 1024**2:
            raise ValueError("Only interval meter CSVs may exceed the 8 MiB file limit")
    return source, [_Block(raw.decode("utf-8-sig"))]


def _meter_timestamp(value: str) -> datetime | None:
    match = _METER_DATE.fullmatch(value.strip()) if len(value) <= 64 else None
    if not match:
        return None
    first, separator, month, last, hour, rest = match.groups()
    if len(first) == 4 and len(last) <= 2:
        year, day = int(first), last
    elif len(first) <= 2 and len(last) == 4:
        year, day = int(last), first
    elif len(first) <= 2 and separator == "/" and len(last) == 2:
        year, day = int(last) + (2000 if int(last) <= 68 else 1900), first
    else:
        return None
    if not _FIELDS["meter_year"].minimum <= year <= _FIELDS["meter_year"].maximum:
        return None
    clock = f"T{hour.zfill(2)}{rest}".replace("Z", "+00:00") if hour else ""
    try:
        return datetime.fromisoformat(f"{year}-{month.zfill(2)}-{day.zfill(2)}{clock}")
    except ValueError:
        return None


def _meter_lines(stream):
    while line := stream.readline(_MAX_METER_LINE + 1):
        if len(line) > _MAX_METER_LINE:
            raise ValueError("Meter CSV line exceeds 64 KiB of text")
        yield line


def _meter_csv_blocks(stream, summary, report):
    lines = _meter_lines(stream)
    header_line, text = next(((number, line) for number, line in enumerate(lines, 1) if line.strip()), (0, ""))
    separator = re.match(r'^(?:"(?:[^"]|"")*"|[^",;]*)([,;])', text)
    if not separator:
        raise ValueError("Expected a comma- or semicolon-separated meter CSV header")
    delimiter = separator[1]
    header = [cell.strip() for cell in next(csv.reader([text], delimiter=delimiter, strict=True))]
    if not 2 <= len(header) <= 128:
        raise ValueError("Meter CSV must have 2–128 columns")
    labels = {_key(cell) for cell in header}
    if "" in labels or len(labels) != len(header):
        raise ValueError("Meter CSV has blank or duplicate headers")
    if {"field", "value"} <= labels:
        return None
    timestamp = next((index for index, name in enumerate(header) if _METER_TIMESTAMP.search(name)), None)
    reader = csv.reader(lines, delimiter=delimiter, strict=True)
    years = set()
    count = invalid = 0
    year_start = step = None
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            raise ValueError(f"Meter CSV row {header_line + reader.line_num} has {len(row)} fields; expected {len(header)}")
        if not count:
            first_line = header_line + reader.line_num
        stamp = _meter_timestamp(row[timestamp or 0])
        if timestamp is None:
            if stamp is None:
                return None
            timestamp = 0
        count += 1
        if count > _MAX_METER_ROWS:
            raise ValueError(f"Meter CSV exceeds {_MAX_METER_ROWS:,} rows")
        if stamp is None:
            invalid += 1
            continue
        years.add(stamp.year)
        if count == 1:
            year_start = datetime(stamp.year, 1, 1, tzinfo=stamp.tzinfo)
            offset = stamp - year_start
            if timedelta(0) < offset <= timedelta(days=1):
                step = offset
        elif step and (stamp.tzinfo != year_start.tzinfo or stamp != year_start + count * step):
            step = None
    if timestamp is None:
        return None
    if step and not invalid and stamp == year_start.replace(year=year_start.year + 1):
        years = {year_start.year}
        summary["timestamp_label"] = "end"
    column = header[timestamp][:160]
    summary.update(header=delimiter.join(header)[:1000], row_count=count, timestamp_column=column, detected_years=sorted(years))
    field = f"design_sources.sources.{summary['id']}"
    if not years:
        _warn(report, field, "Meter CSV timestamp column contains no recognizable calendar year.")
    elif len(years) > 1:
        _warn(report, field, "Meter CSV spans multiple calendar years; confirm the coincident comparison year.")
    elif invalid:
        _warn(report, field, f"Meter CSV has {invalid} unrecognized timestamps; confirm the meter year.")
    else:
        return [_MeterYear(str(next(iter(years))), region="Meter CSV summary", line=first_line, column=column)]
    return []


def _pdf_blocks(raw, entry, report):
    """Validate direct byte inputs just as the workspace source reader does."""
    _checked_sha256(raw, entry)
    return _verified_pdf_blocks(raw, entry, report)


def _verified_pdf_blocks(raw, entry, report):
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
        line_numbers = []
        text = extract_pdf_page_text(pdf_page, line_numbers=line_numbers)
        if not any(char.isalnum() for char in text):
            _warn(report, field, f"PDF page {page} has no extractable text (scan or drawing); review its located transcription.")
            if not by_page[page]:
                if entry.get('kind') == 'single_line':
                    _issue(report, field, f'Unresolved single-line drawing on page {page}')
                _question(report, field, f"Supply a checked transcription with page {page} and the drawing region if it contains relevant design values.")
        else:
            blocks.append(_PdfPage(text, page, line_numbers=line_numbers))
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
    field = symbol.get(_key(suffix))
    return stem, "" if field and field == _LABELS.get(_key(stem)) else suffix


def _add_unit(value, unit):
    if not unit or _key(value) in _MISSING:
        return value
    match = _VALUE.fullmatch(value.translate(_DASHES))
    if match and _key(match["unit"]) == _key(unit):
        return value
    return f"{value} {unit}" if re.fullmatch(_NUMBER, value.strip().translate(_DASHES)) else f"{value} [{unit}]"


def _table_body(rows):
    width = len(rows[0][1])
    for line, cells in rows[1:]:
        if len(cells) != width:
            raise ValueError(f"Table row width differs from header at line {line}")
        if not all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
            yield line, cells


def _rating_record(field, value, unit, block, line, group, role, model, column, label, context):
    evidence = (("original_label", label), ("unit", unit), *context)
    if field.endswith("_ac_kw") and re.search(r"(?<![A-Za-z])mW(?:[Aa][Cc])?\b", f"{label} {unit} {value}"):
        raise ValueError(f"Milliwatts cannot be interpreted as megawatts at line {line}")
    if field.endswith("_kva") and re.search(r"(?<![A-Za-z])mVA\b", f"{label} {unit} {value}"):
        raise ValueError(f"Millivolt-amperes cannot be interpreted as megavolt-amperes at line {line}")
    unit_key = _key(unit)
    if unit_key == "v dc" and field.endswith("_v"):
        match = _VALUE.fullmatch(value.translate(_DASHES))
        if match and _key(match["unit"]) == "v dc":
            value = match["number"]
        unit = "VDC"
    elif field.endswith("_a") and unit_key == "a dc":
        unit = "A"
    elif field.startswith("inverter.efficiency_at_") and unit_key in {"pct", "percent"}:
        unit = "%"
    return _Record(field, _add_unit(value, unit), block, line, group, role, model, column, rating_evidence=evidence)


def _valid_model_label(text):
    return len(text) <= 160 and not any(ord(char) < 32 for char in text) and _key(text) not in _MISSING


def _cell_record(cell, block, source):
    group = source.get("group")
    table_group = dict(cell.context).get("table_group")
    if group and table_group and _key(group) != _key(table_group):
        raise ValueError(f"Equipment group disagrees with declared scope at line {cell.line}")
    group = table_group or group
    if cell.field in {"model", "manufacturer"}:
        return _Record(cell.field, cell.value, block, cell.line, group, cell.role, cell.model, cell.heading,
                       rating_evidence=(("original_label", cell.label), *cell.context))
    inline = _VALUE.fullmatch(cell.value.translate(_DASHES)) if not cell.unit else None
    unit = inline["unit"].strip() if inline else cell.unit
    record = _rating_record(cell.field, cell.value, unit, block, cell.line, group, cell.role,
                            cell.model, cell.heading, cell.label, cell.context)
    if _key(cell.unit) == "count" and cell.field in {"inverter.mppt_count", "inverter.ports_per_mppt"}:
        return replace(record, value=cell.value)
    return record


def _equipment_matrix(rows, source, block, role, heads):
    number, header = rows[0]
    if source.get("equipment") and source["equipment"] != role:
        raise ValueError(f"Table disagrees with the declared equipment role at line {number}")
    selector = (source.get("_model_selectors") or {}).get(role) or ""
    columns = model_columns(role, heads, _key(selector), number)
    if isinstance(block, _PdfPage):
        end = len(header) - int(role == "inverter")
        check_pdf_matrix(header[2:end], [(line, cells[2:end]) for line, cells in rows])
    group = source.get("group")
    models = {}
    for index, prefixed in columns:
        column = header[index]
        model = column.split(maxsplit=1)[1] if prefixed else column
        if not _valid_model_label(column) or _key(_split_label(column)[0]) in _LABELS:
            raise ModelColumnError(role, number)
        models[index] = model
        yield _Record("model", model, block, number, group, role, model, column,
                      rating_evidence=(("original_label", column),))
    for line, cells in _table_body(rows):
        parts = (cells[0], cells[1], cells[-1] if role == "inverter" else cells[2])
        field = matrix_field(role, [_key(part) for part in parts], line)
        if not field:
            continue
        context = (("condition", cells[0]),) if role == "module" else (("section", cells[0]), ("basis", cells[-1]))
        for index, model in models.items():
            yield _rating_record(field, cells[index], cells[2], block, line, group, role, model,
                                 header[index], cells[1], context)


def _equipment_long(rows, source, block, heads):
    """Cite all identities, withholding ratings that would pool conflicting makers."""
    columns = dict(zip(heads, rows[0][1]))
    identities = set()
    manufacturers = defaultdict(set)
    ratings = []
    for line, cells in _table_body(rows):
        data = dict(zip(heads, cells))
        normalized = {key: _key(value) for key, value in data.items()}
        field = long_field(normalized, source.get("equipment"), line)
        if not field:
            continue
        role = normalized["item"]
        model = data["model"]
        if not _valid_model_label(model):
            raise ValueError(f"Supply the exact {role} model at line {line}")
        group = data.get("group") or source.get("group")
        maker = normalized["manufacturer"]
        identity_key = (_key(group or ""), role, normalized["model"])
        if maker not in _MISSING:
            manufacturers[identity_key].add(maker)
        context = tuple((key, data[key]) for key in ("condition", "basis") if data.get(key))
        notes = normalized.get("notes", "")
        if not context and (front_stc(notes) if role == "module" else notes == "ac"):
            context = (("condition" if role == "module" else "basis", data["notes"]),)
        for key in ("model", "manufacturer"):
            identity = (group, role, model, key, data[key])
            if identity not in identities and normalized[key] not in _MISSING:
                identities.add(identity)
                yield _Record(key, data[key], block, line, group, role, model, columns[key],
                              rating_evidence=(("original_label", columns[key]), *context))
        rating = _rating_record(field, data["value"], data["unit"], block, line, group, role, model,
                                columns["value"], data["field"], context)
        ratings.append((identity_key, rating))
        if len(identities) + len(ratings) > _MAX_RECORDS:
            raise ValueError(f"Source set exceeds the {_MAX_RECORDS:,}-record limit")
    for identity_key, rating in ratings:
        if len(manufacturers[identity_key]) <= 1:
            yield rating


def _table_records(rows, source, block):
    from ._source_wiring import register_columns, tracker_records

    line, header = rows[0]
    if not 2 <= len(header) <= 128:
        raise ValueError(f"Invalid table width at line {line}")
    heads = [_key(cell) for cell in header]
    style = table_style(heads)
    if style not in _EQUIPMENT:
        labels = [_split_label(cell) for cell in header]
        heads = [_key(label) for label, _ in labels]
        if table_style(heads) != style:
            raise ValueError(f"Ambiguous equipment table headers at line {line}")
    fields = set(heads)
    if len(fields) != len(heads) or not all(heads):
        if style in _EQUIPMENT:
            raise ModelColumnError(style, line)
        raise ValueError(f"Table has blank or duplicate headers at line {line}")
    if style:
        if style == "long":
            yield from _equipment_long(rows, source, block, heads)
        else:
            yield from _equipment_matrix(rows, source, block, style, heads)
        return
    if columns := register_columns(heads):
        yield from tracker_records(rows, source, block, columns)
        return
    if heads[0] == "module model" and all(map(model_code, header[1:])):
        if isinstance(block, _PdfPage):
            check_pdf_matrix(header, rows)
        for cell in model_matrix(line, header, _table_body(rows), 1, "module"):
            yield _cell_record(cell, block, source)
        return
    matrix = heads[0] in {"model", "parameter", "field", "型号", "参数"} and "value" not in heads and not any(
        head in _LABELS or head in {"manufacturer", "equipment", "group", "model"} for head in heads[1:]
    )
    if matrix:
        if isinstance(block, _PdfPage):
            check_pdf_matrix(header, rows)
        for line, cells in _table_body(rows):
            if not source.get("equipment"):
                raise ValueError(f"Model-column table at line {line} needs a module or inverter equipment role")
            label, unit = _split_label(cells[0])
            for model, value in zip(header[1:], cells[1:]):
                yield _Record(label, _add_unit(value, unit), block, line, source.get("group"), source.get("equipment"), model, model)
        return
    scope_keys = _SCOPE_KEYS + (("mppt", "socket", "terminal", "port") if "inverter_id" in heads else ())
    scoped = [key for key in scope_keys if key in heads]
    columns = [(index, head, unit) for index, (head, unit) in enumerate(labels)
               if heads[index] not in {"group", "equipment", "field", "value", "unit"}]
    wiring = {"string", "inverter", "mppt"} <= fields
    labelled = {"field", "value"} <= fields
    for line, cells in _table_body(rows):
        data = dict(zip(heads, cells))
        if wiring:
            link = f"String {data['string']} -> {data['inverter']}/MPPT {data['mppt']}"
            if not _WIRE.fullmatch(link):
                raise ValueError(f"Invalid connection at line {line}")
            yield _Record("string_connection", link, block, line, data.get("group") or source.get("group"), None)
        equipment = _key(data.get("equipment") or source.get("equipment") or "") or None
        if equipment not in (None, *_EQUIPMENT):
            raise ValueError(f"Unknown equipment role in table at line {line}")
        group = data.get("group") or source.get("group")
        model = data.get("model") or data.get(f"{equipment}.model") or data.get(f"{equipment} model") or None
        quantity_scope = tuple((key, data[key]) for key in scoped)
        if labelled:
            yield _Record(data["field"], _add_unit(data["value"], data.get("unit", "")), block, line, group, equipment,
                          model, "value", quantity_scope=quantity_scope)
        for index, head, unit in columns:
            if value := cells[index]:
                yield _Record(head, _add_unit(value, unit), block, line, group, equipment, model, header[index],
                              quantity_scope=quantity_scope)


def _records(block, source, ext, report=None, retired=None):
    ratings = defaultdict(set)
    selectors = source.get("_model_selectors") or {}
    if retired is None:
        retired = retired_sections(block.text) if ext in {"text", "txt", "md", "csv"} else {}
    if ext in {"text", "txt", "md"} and source.get('kind') in {'design', 'schedule', 'layout', 'single_line'}:
        from ._inspection_evidence import document_records

        yield from document_records(block, source, retired, report)
    for record in _source_records(block, source, ext, report):
        if record.line in retired:
            if record.label in {"active_equivalence", "dc_load_basis", "eta_definition", "received_model", "offered_model"}:
                continue
            if record.rating_evidence:
                record = replace(record, rating_evidence=(*record.rating_evidence, *retired[record.line]))
        if (record.rating_evidence and record.equipment and record.label.startswith(record.equipment + ".")
                and "header_line" not in record.metadata):
            selected = selectors.get(record.equipment)
            if not selected or (record.model and _key(selected) == _key(record.model)):
                ratings[record.equipment].add(record.label)
        label_key = record.label_key
        field = _LABELS.get(label_key)
        if field == "transformer_capacity_kw" or label_key in _AMBIGUOUS_CAPACITY_LABELS:
            match = _VALUE.fullmatch(record.value.strip().translate(_DASHES))
            if match:
                unit = _key(match["unit"])
                if field == "transformer_capacity_kw":
                    if unit in _UNITS["kVA"]:
                        record = replace(record, label="transformer_capacity_kva", original=f"{record.label}: {record.value}")
                elif unit in _CAPACITY_UNITS and not (field == _CAPACITY_UNITS[unit] == "target_dc_kw"):
                    record = replace(record, label=_CAPACITY_UNITS[unit])
        yield record
    if report is not None:
        for role, nameplate in (("module", "module.pnom_wp"), ("inverter", "inverter.nominal_ac_kw")):
            if role in ratings and nameplate not in ratings[role]:
                basis = "front STC power" if role == "module" else "nominal AC active power"
                _question(report, nameplate, f"Supply the exact-model {basis} with units for {source['id']}.")


def _text_table(rows, source, block, report):
    if not isinstance(block, _PdfPage) or report is None:
        try:
            yield from _table_records(rows, source, block)
        except ModelColumnError as exc:
            if report is not None:
                _question(report, f"{exc.role}.model", str(exc))
            raise
        return
    from ._ordered_model import pdf_table_records

    yield from pdf_table_records(rows, source, block, report)


def _known_label(label):
    return _LABELS.get(_key(_split_label(label)[0]))


def _labelled_records(row, block, number, group, equipment, following=""):
    label, unit = _split_label(row[1])
    value = row[2].strip()
    label_key = _key(label)
    field = _LABELS.get(label_key)
    if readings := inverter_readings(label_key, field, value):
        for name, reading in readings:
            yield _Record(name, _add_unit(reading, unit), block, number, group, equipment, original=row[0],
                          rating_evidence=(("original_label", row[0]),))
        return
    if field == "weather.altitude" and (not unit or _key(unit) == "m"):
        for continuation in ("", "\n" + following):
            if height := _SITE_ELEVATION.fullmatch((value + continuation).translate(_DASHES)):
                yield _Record(label, height["height"], block, number, group, equipment, original=row[0] + continuation)
                return
    repeat = repeated_assignment(value) if field in _FIELDS else None
    primary = repeat['primary'].strip() if repeat else value
    if (not unit and label_key == field and field in {"design_min_temp_c", "parapet_height_m"}
            and re.fullmatch(_NUMBER, primary.translate(_DASHES))):
        unit = _FIELDS[field].unit
    if (repeat and _LABELS.get(_key(repeat['label'])) == field
            and _key(repeat['primary']) not in _MISSING and _key(repeat['repeat']) not in _MISSING):
        original = row[0]
        yield _Record(label, _add_unit(primary, unit), block, number, group, equipment, original=original)
        repeated = repeat['repeat'].strip()
        if re.fullmatch(_NUMBER, repeated.translate(_DASHES)):
            repeated = _add_unit(repeated, _FIELDS[field].unit)
        yield _Record(repeat['label'].strip(), repeated, block, number, group, equipment, original=original)
    elif field in _FIELDS and re.search(r"[:=：]", value):
        yield _Record(label, value, block, number, group, equipment, original=row[0])
    else:
        yield _Record(label, _add_unit(value, unit), block, number, group, equipment)


def _source_records(block, source, ext, report=None):
    if isinstance(block, _WeatherFile):
        yield _Record("Weather CSV", block.text, block, block.line, source.get("group"), None)
        return
    if isinstance(block, _MeterYear):
        yield _Record("meter_year", block.text, block, block.line, source.get("group"), source.get("equipment"), column=block.column)
        return
    consumed = set()
    lines = block.text.splitlines()
    if ext in {"txt", "text", "md"}:
        lines = ["" if "|" in line and re.match(r"\s*(?:notes?|remarks?)\s*[:：]", line, re.I) else line for line in lines]
    if ext in {"pdf", "text", "txt", "md"} and source.get("kind") in {"datasheet", "design", "schedule"}:
        for cell in converter_cells(lines, block.line_numbers if isinstance(block, _PdfPage) else None):
            yield _cell_record(cell, block, source)
    csv_rows = read_csv_rows(block.text)[1] if ext == "csv" and source.get("kind") != "weather" else None
    if ext in {"csv", "txt", "text", "md"} and source.get("kind") not in {"weather", "meter"}:
        if csv_rows is None:
            for label, value, line, column, original in context_rows(lines):
                yield _Record(label, value, block, line, source.get("group"), source.get("equipment"),
                              column=column, original=original)
        for cell in pv_cells(lines, source.get("equipment"), consumed, csv_file=csv_rows is not None, parsed_rows=csv_rows):
            yield _cell_record(cell, block, source)
    if csv_rows is not None:
        if not consumed:
            yield from _text_table(csv_rows, source, block, report)
        return
    if ext == "xlsx":
        reader = csv.reader(io.StringIO(block.text, newline=""), strict=True)
        rows = [(reader.line_num, [cell.strip() for cell in row]) for row in reader if any(cell.strip() for cell in row)]
        if not rows:
            raise ValueError("Design CSV is empty")
        yield from _text_table(rows, source, block, report)
        return
    header_end = pipe_letterhead(lines, _LABELS) if ext in {"txt", "text", "md"} else 0
    table = []
    for number, line in enumerate(lines, 1):
        if number <= header_end or number in consumed:
            if table:
                yield from _text_table(table, source, block, report)
                table = []
            continue
        if isinstance(block, _PdfPage) and block.line_numbers:
            number = block.line_numbers[number - 1]
        line = line.strip().lstrip("•").strip()
        if line.startswith("|") or (line.count("|") >= (1 if table else 2) and not re.match(r"^group\s+[^|]+\|", line, re.I)):
            cells = [cell.strip() for cell in line.removeprefix("|").removesuffix("|").split("|")]
            if (table and isinstance(block, _PdfPage) and _key(cells[0]) in {"model", "parameter", "field", "型号", "参数"}
                    and not (_key(table[0][1][0]) == "field" and _key(cells[0]) == "model")):
                yield from _text_table(table, source, block, report)
                table = []
            table.append((number, cells))
            continue
        if table:
            yield from _text_table(table, source, block, report)
            table = []
        group = source.get("group")
        if scoped := re.fullmatch(r"group\s+([^|]{1,160})\|\s*(.+)", line, re.I):
            group, line = scoped[1].strip(), scoped[2]
        if link := _WIRE.fullmatch(line):
            yield _Record("string_connection", line, block, number, group, source.get("equipment"))
            continue
        try:
            feeder, sld_items = parse_scoped_sld(line)
        except ValueError as exc:
            if report is None:
                raise
            _issue(report, "feeder_summary", f"{source['id']}, line {number}: {exc}")
            continue
        if sld_items:
            for sld_field, sld_value in sld_items:
                yield _Record(sld_field, sld_value, block, number, group, source.get("equipment"),
                              feeder=feeder, original=line if feeder else None)
        elif row := _ROW.fullmatch(line):
            following = lines[number] if number < len(lines) and not isinstance(block, _PdfPage) else ""
            field = _known_label(row[1])
            compound = field in _FIELDS or field in {"module.model", "inverter.model"} or _key(row[1]) in {"mppt voltage range", "output"}
            parts = labelled_parts(line, _known_label) if compound else [line]
            for part in parts:
                clause = row if part == line else _ROW.fullmatch(part)
                if not clause:
                    raise ValueError(f"Missing labelled value at line {number}")
                for record in _labelled_records(clause, block, number, group, source.get("equipment"), following):
                    yield replace(record, original=line) if part != line else record
        elif note := _SERIES_NOTE.fullmatch(line.translate(_DASHES)):
            yield _Record("modules_per_string", note[1], block, number, group, source.get("equipment"))
    if table:
        yield from _text_table(table, source, block, report)


def _issue(report, field, message):
    report["issues"].append({"field": field, "message": message})


def _conflict(report, field, facts, message, *, selected=None):
    conflict = {"field": field, "message": message, "facts": [fact["id"] for fact in facts]}
    if selected is None:
        if conflict in report["conflicts"]:
            return
        _issue(report, field, message)
    else:
        conflict["selected"] = selected["id"]
        _warn(report, field, message)
    report["conflicts"].append(conflict)


def _warn(report, field, message):
    report["warnings"].append({"field": field, "message": message})


def _question(report, field, message):
    report["questions"].append({"field": field, "message": message})
