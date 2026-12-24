"""Verify the owning native weather headers and the exact archive-only edit."""
from __future__ import annotations

from codecs import BOM_UTF8
from datetime import datetime
import re

from pvsyst_auto.weather._met_calendar import MET_HEADER_LIMIT, parse_met_dates

from ._handover_files import delivery_filename
from ._handover_native import _basename, _SOURCE


def _decode(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252")


def _source(raw):
    name = _basename(raw)
    value = _decode(name)
    if not value.isprintable() or value.strip() != value:
        raise ValueError("Invalid weather source name")
    delivery_filename(value, "")
    path = _decode(raw).replace("\\", "/")
    if raw != name:
        if path.startswith("//"):
            parts = path[2:].split("/")
        elif path.startswith("/"):
            parts = path[1:].split("/")
        else:
            parts = path[3:].split("/")
        for part in parts[:-1]:
            if not part.isprintable() or part != part.strip():
                raise ValueError("Invalid weather source directory")
            delivery_filename(part, "")
    return name, value, path if raw != name else None


def _met_fields(data):
    start = len(BOM_UTF8) if data.startswith(BOM_UTF8) else 0
    fields, site = {}, {}
    owner = None
    nested = False
    for match in re.compile(rb"[^\r\n]+").finditer(data, start, MET_HEADER_LIMIT):
        raw = match[0].strip(b" \t")
        if not raw:
            continue
        if match.end() == MET_HEADER_LIMIT and len(data) > MET_HEADER_LIMIT:
            break
        if owner is None:
            if raw != b"PVObject_=pvMeteo":
                raise ValueError("Expected a native MET root")
            owner = fields
        elif owner is fields and (raw in (b"End of PVObject pvMeteo", b"EndTags")
                                  or re.fullmatch(rb"VarMeteo, list of[ \t]*=[ \t]*[1-9][0-9]*[ \t]+TVar\w+", raw)):
            return fields, site
        elif owner is fields and raw == b"PVObject_SiteMet=pvSite" and not nested:
            owner, nested = site, True
        elif owner is site and raw == b"End of PVObject pvSite":
            owner = fields
        elif (raw.lower().startswith((b"pvobject_", b"end of ", b"varmeteo, list of", b"endtags"))
              or re.search(rb"[\x00-\x08\x0b-\x1f\x7f]", raw)):
            raise ValueError("Malformed native MET header")
        else:
            key, sep, value = raw.partition(b"=")
            if not sep and not re.fullmatch(rb"[A-Za-z][A-Za-z0-9_]*", raw):
                raise ValueError("Unrecognized native MET declaration")
            key = _decode(key.strip()).casefold()
            if key in ("nomfsource", "nomf", "datedebf", "datefinf"):
                if key in owner or not sep or not value.strip():
                    raise ValueError("Ambiguous native MET declaration")
                owner[key] = (match.start(), value.strip(b" \t"))
    raise ValueError("Native MET header is not safely bounded")


def _dates(entries):
    root = {key: [{"value": value}] for key, value in entries.items()}
    _, dates, issues, warnings = parse_met_dates({"root": root})
    if issues or warnings:
        raise ValueError("Invalid native weather dates")
    return dates["DateDebF"], dates["DateFinF"]


def _calendar(fields, requested, year):
    begin, end = _dates({key: _decode(fields[key.lower()][1]) for key in ("DateDebF", "DateFinF")})
    if begin > datetime(year, 1, 1) or end < datetime(year, 12, 31, 23):
        raise ValueError("MET does not cover the native year")
    if requested != year and (begin != datetime(1990, 1, 1) or end >= datetime(1991, 1, 1)):
        raise ValueError("Not a generic reference-year MET")
    return begin, end


class WeatherBinding:
    def __init__(self, inventory, site, meteo):
        self.inventory = inventory
        self.site = site
        self.meteo = meteo
        self.sources = []
        self.calendars = set()

    def _check_edit(self, snap, data, offset):
        expected = data
        if offset is None:
            self.sources.append((None, None))
        else:
            line = re.compile(rb"[^\r\n]+").match(data, offset)
            record = _SOURCE.fullmatch(line[0])
            if not record:
                raise ValueError("Invalid native NomFSource declaration")
            name, value, absolute = _source(record[2])
            self.sources.append((value, absolute))
            expected = data[:offset + record.start(2)] + name + data[offset + record.end(2):]
        projected = self.inventory.projections.get(snap.relative, (len(data), data))
        if projected != (len(data), expected):
            raise ValueError("Weather edit is not confined to the owning record")

    def variant(self, snap, data, block):
        if "DateDebF" in block.fields or "DateFinF" in block.fields:
            self.calendars.add(_dates({key: block.one(key)[1] for key in ("DateDebF", "DateFinF")}))
        indices = [index for key, entries in block.fields.items() if key.casefold() == "nomfsource"
                   for index, _ in entries]
        if len(indices) > 1:
            raise ValueError("Ambiguous variant NomFSource")
        offset = sum(map(len, data.splitlines(keepends=True)[:indices[0]])) if indices else None
        self._check_edit(snap, data, offset)

    def header(self, snap, data, requested, year):
        fields, site = _met_fields(data)
        if "nomf" in fields and _decode(fields["nomf"][1]).casefold() != self.meteo.casefold():
            raise ValueError("Wrong MET filename")
        if "nomf" in site and _decode(site["nomf"][1]).casefold() != self.site.casefold():
            raise ValueError("Wrong MET site")
        self.calendars.add(_calendar(fields, requested, year))
        if len(self.calendars) != 1:
            raise ValueError("The embedded weather dates disagree with the bound MET")
        self._check_edit(snap, data, fields.get("nomfsource", (None,))[0])
        names = {name for name, _ in self.sources}
        paths = {path for _, path in self.sources if path}
        if len(names) != 1 or len(paths) > 1:
            raise ValueError("Conflicting weather sources")
        source = names.pop()
        if source and source.casefold() in {"manifest.json", "sha256sums", "readme.md", "handover_scope.json",
                                            "monthly_ac.csv"}:
            raise ValueError("Weather source conflicts with a handover document")
        if source and any(source.casefold() == item.relative.rsplit("/", 1)[1].casefold()
                          for item, _ in self.inventory.snapshots.values()):
            if paths or source.casefold() != self.site.casefold():
                raise ValueError("Weather source filename collision")
