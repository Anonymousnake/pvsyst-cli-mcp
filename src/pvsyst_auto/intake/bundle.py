"""Deterministic format dispatch. Only closed machine formats produce observations."""

from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from io import StringIO
import json
from types import MappingProxyType

from .. import domain
from ..domain import require
from ..domain.values import Value, distinct, logical_name_key
from ..native import codecs
from . import layout, pdf, registers, tables, weather
from .tokens import Evidence, Token


_MEDIA = {
    "csv": "text/csv", "tsv": "text/tab-separated-values", "dxf": "application/dxf",
    "pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "eml": "message/rfc822",
    "epw": "text/plain", "btr": "text/plain",
    "json": "application/json", "pan": "text/plain", "ond": "text/plain",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_MAX_XLSX_VIEW_BYTES = 16 * 1024 * 1024
_CIRCUIT = ("string", "plane", "module", "count", "inverter", "mppt")
_LEADS = {"circuit_ref", "destination", "positive_m", "negative_m", "metal", "area_mm2", "loop20_ohm", "loop55_ohm"}
_SPEC_FIELDS = domain.COMPONENT_RATING_FIELDS


@dataclass(frozen=True, slots=True)
class Document:
    name: str
    kind: str
    revision: str
    data: bytes

    def __post_init__(self):
        require(type(self.name) is str and "/" not in self.name and self.name.isprintable(), "invalid filename")
        logical_name_key(self.name)
        require(type(self.data) is bytes, "expected original document bytes")
        self.source_document()

    @property
    def extension(self):
        return self.name.rpartition(".")[2].lower() if "." in self.name else ""

    @property
    def logical_id(self):
        name = self.name
        if (name.isascii() and len(name) <= 91 and name[0].isalnum()
                and all(c.isalnum() or c in "_.-" for c in name)):
            return name
        ext = self.extension
        if not (ext.isascii() and ext.isalnum() and len(ext) <= 74):
            ext = "bin"
        return f"doc-{sha256(name.encode()).hexdigest()[:12]}-{ext}"

    @property
    def display_name(self):
        return self.name

    def source_document(self) -> domain.SourceDocument:
        return domain.SourceDocument(self.logical_id, self.name, self.kind, self.revision,
                                     sha256(self.data).hexdigest(), _MEDIA.get(self.extension, "application/octet-stream"))

    def source(self, scope: str) -> domain.Source:
        settings = domain.fingerprint("source-format", self.kind, self.name, scope)
        return domain.Source(self.logical_id, self.revision, sha256(self.data).hexdigest(), settings, "2.0.0")


@dataclass(frozen=True, slots=True)
class Station(Value):
    site: str
    latitude: float
    longitude: float
    elevation_m: float
    offset: int
    calendar: str = "standard"
    cadence_seconds: int = 3600
    country: str = "XX"

    @property
    def altitude(self) -> float:
        return self.elevation_m

    def _check(self):
        require(-90 <= self.latitude <= 90 and -180 <= self.longitude <= 180, "invalid coordinates")
        require(-500 <= self.elevation_m <= 9000, "invalid elevation")
        require(-720 <= self.offset <= 840, "invalid UTC offset")
        require(self.calendar in ("standard", "gregorian", "no_leap"), "invalid calendar")
        require(self.cadence_seconds in (300, 600, 900, 1800, 3600), "invalid cadence")
        require(len(self.country) == 2 and self.country.isascii() and self.country.isupper(), "invalid country code")


@dataclass(frozen=True, slots=True)
class Decoded:
    document: Document
    format: str
    view: str
    # Positions are byte offsets into view, never into a re-encoded or normalized quote.
    spans: tuple[tuple[str, int, int], ...]
    machine: bool = False
    gaps: tuple[domain.ExtractionGap, ...] = ()
    facts: tuple[domain.CandidateFact, ...] = ()
    station: Station | None = None
    series: domain.WeatherSeries | domain.LoadSeries | None = None
    interval_site: Station | None = None
    register: tuple[domain.Topology, tuple[registers.CircuitRow, ...]] | None = None
    leads: tuple[registers.Lead, ...] = ()
    component: domain.NativeComponentSnapshot | None = None
    drawing: layout.DxfExtraction | None = None
    tariffs: tuple[domain.TariffBand, ...] = ()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("invalid JSON number")


def json_value(data: bytes):
    require(type(data) is bytes, "expected JSON bytes")
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=_invalid_constant)


def json_object(data: bytes) -> dict:
    value = json_value(data)
    require(type(value) is dict, "expected JSON object")
    return value


def _gap(doc, code, locator, detail, *, blocks_launch=True):
    return domain.ExtractionGap(doc.logical_id, code, locator, detail, blocks_launch)


def _decode_failure(doc, error):
    summary = f"Cannot decode {doc.name} ({type(error).__name__})."
    if isinstance(error, ImportError):
        summary += " Install the matching component codec and engineering kernel to decode this source."
    reason = str(error)
    if error.__cause__:
        reason += f" ({error.__cause__})"
    try:
        return _gap(doc, "extraction_gap", "document", f"{summary} {reason[:512]}")
    except ValueError:
        # An exception can contain a machine path forbidden in evidence records.
        return _gap(doc, "extraction_gap", "document", summary)


def _text(doc):
    text = doc.data.decode("utf-8-sig")
    require("\0" not in text, "NUL in text input")
    return text


def _lines(text, row_starts=None):
    lines = StringIO(text, newline="").readlines()
    starts = row_starts if row_starts is not None else range(1, len(lines) + 1)
    offset = 0
    boundaries = iter(starts)
    first = next(boundaries, None)
    while first is not None:
        following = next(boundaries, None)
        last = following - 1 if following else len(lines)
        data = "".join(lines[first - 1:last])
        content = data.rstrip("\r\n")
        if content.strip():
            label = str(first) if first == last else f"{first}-{last}"
            yield f"line:{label}", offset, offset + len(content.encode())
        offset += len(data.encode())
        first = following


def _plain(doc, text, *, gaps=()):
    spans = tuple(_lines(text))
    if not spans and not gaps:
        gaps = (_gap(doc, "extraction_gap", "document", "No nonempty source text."),)
    return Decoded(doc, doc.extension, text, spans, gaps=gaps)


def _pdf(doc):
    rows, spans, gaps = [], [], []
    offset = 0
    for page in pdf.extract_pdf_pages(doc.data):
        if not page.has_text_layer:
            gaps.append(_gap(doc, "missing_text_layer", f"page:{page.page}",
                             "Page has no extractable text.", blocks_launch=False))
        for row in pdf.page_rows(page.cells):
            text = "\t".join(cell.text for cell in row)
            rows.append(text)
            end = offset + len(text.encode())
            spans.append((row[0].locator, offset, end))
            offset = end + 1
    if not rows:
        gaps.append(_gap(doc, "missing_text_layer", "document", "No PDF pages with text."))
    return Decoded(doc, "pdf", "\n".join(rows), tuple(spans), gaps=tuple(gaps))


def _mime_parts(message):
    """Never promote the body of an attached message to the enclosing message."""
    yield message
    if message.is_multipart() and not message.is_attachment():
        for part in message.iter_parts():
            yield from _mime_parts(part)


def _email(doc):
    message = BytesParser(policy=policy.default).parsebytes(doc.data)
    parts, gaps = [], []
    for index, part in enumerate(_mime_parts(message), 1):
        if part.is_multipart() and not part.is_attachment():
            continue
        if part.get_content_type() != "text/plain" or part.is_attachment():
            gaps.append(_gap(doc, "unsupported_format", f"part:{index}",
                             f"Skipped MIME part ({part.get_content_type()}).", blocks_launch=False))
            continue
        data = part.get_payload(decode=True)
        body = data.decode(part.get_content_charset() or "utf-8")
        require(not part.defects, "invalid MIME encoding")
        parts.append(body)
    headers = [f"{key}: {value}" for key, value in message.items()]
    text = "\n".join(headers + parts)
    require("\0" not in text, "NUL in email text")
    return _plain(doc, text, gaps=tuple(gaps))


def _machine(doc, name, **kwargs):
    text = _text(doc)
    spans = (("document", 0, len(text.encode())),) if text.strip() else ()
    return Decoded(doc, name, text, spans, machine=True, **kwargs)


def _station(doc, book):
    data = json_object(doc.data)
    if "type" in data:
        site = domain.decode_value(Station, data)
    else:
        site = Station(**data)
    for key in ("site", "latitude", "longitude", "elevation_m", "offset", "calendar", "cadence_seconds"):
        value = getattr(site, key)
        field = "utc_offset_minutes" if key == "offset" else key
        book.add(Token(str(value), "station." + key), field, value, "declared", "project", book.project)
    return _machine(doc, "station", station=site, facts=tuple(book.facts))


def _json_rows(doc, key):
    data = json_object(doc.data)
    require(set(data) == {key} and type(data[key]) is list and data[key], "invalid machine schema")
    require(all(type(row) is dict and None not in row.values() for row in data[key]), "invalid machine row")
    return data[key]


def _tariff(doc):
    bands = []
    for entry in _json_rows(doc, "bands"):
        if "months" in entry:
            require(type(entry["months"]) is list, "expected months")
            entry["months"] = tuple(entry["months"])
        bands.append(domain.TariffBand(**entry))
    distinct(bands, "tariff band")
    return _machine(doc, "tariff", tariffs=tuple(bands))


def _spec(doc, book):
    """Machine specification rows contain canonical manufacturer measurements only."""
    for i, row in enumerate(_json_rows(doc, "facts")):
        require(set(row) == {"field", "value", "unit", "subject", "condition", "scope"}, "invalid spec fields")
        field = row["field"]
        require(field in _SPEC_FIELDS and row["unit"] == domain.FIELD_SPECS[field].unit, "invalid spec quantity")
        token = Token(str(row["value"]), f"facts[{i}]")
        book.add(token, field, row["value"], row["condition"], row["scope"], row["subject"])
    return _machine(doc, "spec", facts=tuple(book.facts))


def _component(doc, book):
    snapshot = codecs.decode_component(doc.data, kind=doc.extension.upper())
    require(snapshot.kind == doc.extension.upper() and snapshot.sha256 == book.source.sha256,
            f"component identity mismatch for {doc.name}")
    scope = {"PAN": "module", "OND": "inverter", "BTR": "battery"}[snapshot.kind]
    subject = snapshot.model or doc.logical_id
    values = {"equipment": snapshot.model}
    if snapshot.kind == "PAN":
        values.update(operating_current=snapshot.operating_current_a,
                      short_circuit_current=snapshot.short_circuit_current_a)
    elif snapshot.kind == "OND":
        values.update(mppt_count=snapshot.mppt_count, terminal_count=snapshot.terminals_per_mppt)
    for field, value in values.items():
        if value is not None:
            condition = "STC" if field in ("operating_current", "short_circuit_current") else "declared"
            level = "mppt" if field == "terminal_count" else scope
            book.add(Token(str(value), f"{snapshot.kind}.{field}"), field, value, condition, level, subject)
    return _machine(doc, snapshot.kind, component=snapshot, facts=tuple(book.facts))


def _drawing(doc, book):
    drawing = layout.extract_dxf(_text(doc))
    gaps = tuple(_gap(doc, "extraction_gap", locator, f"{doc.name} ({code})",
                      blocks_launch=code != layout.IGNORED_ENTITY) for code, locator in drawing.issues)
    if not drawing.rings and not any(gap.blocks_launch for gap in gaps):
        gaps += (_gap(doc, "extraction_gap", "document", f"No closed DXF polygons in {doc.name}."),)
    rows, spans = [], []
    offset = 0
    for ring in drawing.rings:
        payload = json.dumps({"layer": ring.layer, "unit": "m", "area_m2": ring.area_m2,
                              "vertices": ring.vertices_m}, ensure_ascii=False, separators=(",", ":"))
        book.add(Token(payload, ring.locator), "dxf_ring", payload, "declared", "plane", ring.layer)
        coords = json.dumps(ring.vertices_m, separators=(",", ":"))
        line = f"layer={ring.layer}\tunit=m\tarea_m2={ring.area_m2:g}\tvertices={coords}"
        rows.append(line)
        end = offset + len(line.encode())
        spans.append((ring.locator, offset, end))
        offset = end + 1
    return Decoded(doc, "dxf", "\n".join(rows), tuple(spans), machine=True,
                   drawing=drawing, facts=tuple(book.facts), gaps=gaps)


def _xlsx_row(row, remaining):
    # Both shared strings and gaps between columns can expand well beyond the source XML.
    fields = [""] * row[-1].col
    size = len(fields) - 1
    for cell in row:
        size += len(cell.raw.encode())
        require(size <= remaining, "xlsx_view_limit_exceeded")
        fields[cell.col - 1] = cell.raw
    return "\t".join(fields), size


def _xlsx(doc):
    workbook = tables.extract_xlsx(doc.data)
    rows, spans = [], []
    offset = 0
    for sheet in workbook.sheets:
        for row in sheet.rows:
            text, size = _xlsx_row(row, _MAX_XLSX_VIEW_BYTES - offset)
            rows.append(text)
            end = offset + size
            spans.append((f"sheet:{sheet.name}:row:{row[0].row}", offset, end))
            offset = end + 1
    gaps = tuple(_gap(doc, code, locator, detail, blocks_launch=False)
                 for code, locator, detail in workbook.issues)
    if not rows and not gaps:
        gaps = (_gap(doc, "extraction_gap", "document", "No nonempty worksheet cells.", blocks_launch=False),)
    return Decoded(doc, "xlsx", "\n".join(rows), tuple(spans), gaps=gaps)


def _register(doc, book):
    topology, rows = registers.extract_circuit_register(doc.data, source_id=doc.logical_id, revision=doc.revision)
    if doc.kind == "installed":
        book.add(Token(book.source.sha256, "register"), "installed_wiring", topology.topology_id,
                 "installed", "project", book.project)
    return _machine(doc, "register", register=(topology, rows), facts=tuple(book.facts))


def _interval_format(doc, text):
    header = weather.interval_header(text)
    if weather.weather_header(header) or (doc.extension == "csv" and weather.is_tmy3(doc.data)):
        return "weather"
    if doc.kind == "load":
        return "load"
    # Reuse the reader's exact load schema before the station clock is available.
    try:
        roles, measures = weather._schema_roles(weather._headings(header, None), weather=False)
        weather._check_axis(roles - measures, has_year=True, cadence=3600)
    except ValueError:
        return None
    return "load"


def _typical_intervals(doc, site):
    if doc.extension == "epw":
        location, reader = weather.extract_epw_site(doc.data), weather.extract_epw_weather
    else:
        location, reader = weather.extract_tmy3_site(doc.data), weather.extract_tmy3_weather
    if site:
        require(site.cadence_seconds == 3600, "expected hourly station cadence")
        for key, limit in (("latitude", 0.05), ("longitude", 0.05), ("elevation_m", 100)):
            require(abs(location[key] - getattr(site, key)) <= limit + 1e-12, f"station coordinate mismatch ({key})")
    return reader(doc.data, utc_offset_minutes=site.offset if site else location["utc_offset_minutes"])


def _read_intervals(doc, kind, site):
    if doc.extension == "epw" or (kind == "weather" and doc.extension == "csv" and weather.is_tmy3(doc.data)):
        return _typical_intervals(doc, site)
    offset, cadence = (site.offset, site.cadence_seconds) if site else (0, 3600)
    reader = weather.extract_weather if kind == "weather" else weather.extract_load
    series = reader(doc.data, utc_offset_minutes=offset, cadence_seconds=cadence)
    if site:
        tags = weather.station_metadata(doc.data, offset, cadence)
        for tag, expected, limit in (("#Latitude", site.latitude, 0.01), ("#Longitude", site.longitude, 0.01),
                                     ("#Altitude", site.elevation_m, 25)):
            if tag in tags:
                value, line = tags[tag]
                # Allow roundoff at the inclusive weather tolerance boundary.
                tolerance = limit + 1e-12 if kind == "weather" else 0
                require(abs(float(value) - expected) <= tolerance,
                        f"CSV line {line}: station coordinate mismatch ({tag} {value}, expected {expected})")
    return series


def _intervals(doc, kind, site, book):
    try:
        series = _read_intervals(doc, kind, site)
    except ValueError as error:
        gap = _decode_failure(doc, error)
        return _machine(doc, kind, interval_site=site, gaps=(gap,))
    if kind == "weather":
        book.add(Token(doc.name, "header"), "weather_file", doc.name, "declared", "project", book.project)
    return _machine(doc, kind, interval_site=site, series=series, facts=tuple(book.facts))


def redecode_intervals(scope, decoded, site):
    """Replace clock-dependent observations only. Retain the source view even on failure."""
    updated = []
    for item in decoded:
        if item.machine and item.format in ("weather", "load") and item.interval_site != site:
            doc = item.document
            book = Evidence(doc.source(scope), scope)
            replacement = _intervals(doc, item.format, site, book)
            require((replacement.view, replacement.spans) == (item.view, item.spans), "interval view changed")
            item = replacement
        updated.append(item)
    return tuple(updated)


def _table(doc, book, site):
    text = _text(doc)
    kind = _interval_format(doc, text)
    if kind:
        return _intervals(doc, kind, site, book)
    rows = tables.extract_table_rows(text)
    require(rows, "empty table")
    header = tuple(cell.raw for cell in rows[0])
    names = {"area_mm2" if key == "area_mm²" else key for key in header}
    if header[:6] == _CIRCUIT and names <= set(_CIRCUIT) | {"metal", "length_m", "area_mm2", "cable_id"}:
        return _register(doc, book)
    if _LEADS <= names <= _LEADS | {"string_id"}:
        return _machine(doc, "leads", leads=registers.extract_leads(doc.data))
    spans = tuple(_lines(text, (row[0].row for row in rows)))
    require(spans, "empty table")
    return Decoded(doc, "table", text, spans)


def _json_format(doc, schema):
    name = doc.name.lower()
    suffix = schema + ".json"
    return name == suffix or name.endswith("." + suffix)


def _decode(doc, scope, site):
    book = Evidence(doc.source(scope), scope)
    ext = doc.extension
    try:
        if _json_format(doc, "station"):
            return _station(doc, book)
        if _json_format(doc, "tariff"):
            return _tariff(doc)
        if _json_format(doc, "spec"):
            return _spec(doc, book)
        if ext == "epw":
            return _intervals(doc, "weather", site, book)
        if ext in ("pan", "ond", "btr"):
            return _component(doc, book)
        if ext in ("csv", "tsv"):
            return _table(doc, book, site)
        if ext == "dxf":
            return _drawing(doc, book)
        if ext == "xlsx":
            return _xlsx(doc)
        if ext == "pdf":
            return _pdf(doc)
        if ext == "eml":
            return _email(doc)
        if ext in ("txt", "md") or _json_format(doc, "claims"):
            return _plain(doc, _text(doc))
    except (ValueError, TypeError, LookupError, OverflowError, ImportError) as error:
        gap = _decode_failure(doc, error)
        return Decoded(doc, ext, "", (), gaps=(gap,))
    gap = _gap(doc, "unsupported_format", "document", "Provide a supported source or an accessible text version.")
    return Decoded(doc, ext, "", (), gaps=(gap,))


def extract_documents(scope, documents) -> tuple[Decoded, ...]:
    require(type(scope) is str and scope and scope == scope.strip(), "invalid scope")
    require(type(documents) is tuple and all(type(doc) is Document for doc in documents), "expected documents")
    distinct((logical_name_key(doc.name) for doc in documents), "document names")
    distinct((doc.logical_id.casefold() for doc in documents), "logical IDs")
    stations = [_decode(doc, scope, None) for doc in documents if _json_format(doc, "station")]
    require(len(stations) <= 1, "ambiguous station")
    site = stations[0].station if stations else None
    decoded = stations + [_decode(doc, scope, site) for doc in documents if not _json_format(doc, "station")]
    return tuple(sorted(decoded, key=lambda item: logical_name_key(item.document.name)))


def source_blocks(decoded):
    blocks, texts = [], {}
    for item in decoded:
        view = item.view.encode()
        digest = sha256(view).hexdigest()
        doc = item.document
        for locator, start, end in item.spans:
            whole = start == 0 and end == len(view)
            content_digest = digest if whole else sha256(view[start:end]).hexdigest()
            number = len(blocks) + 1
            blocks.append(domain.SourceBlock(number, doc.logical_id, doc.revision, digest, locator,
                                             start, end, content_digest))
            texts[number] = item.view if whole else view[start:end].decode()
    return tuple(blocks), MappingProxyType(texts)
