"""Original documents and the extraction manifest used for independent reinspection."""

from collections import defaultdict
import csv
from dataclasses import dataclass, replace
from hashlib import sha256
from io import StringIO
import json
import re

from .. import domain
from . import authority, circuits, offers, station, survey
from .extract import extract
from .sheets import REVISION, heading, identifier, labels, one, table_parts, validate_scope
from .station import Station
from .text import records
from .tokens import Evidence, Token, key
from .weather import weather_header


SHEETS = {"authority", "grid_permit", "survey", "settlement", "station"}
REGISTERS = {"installed", "proposal", "circuits"}
TYPED_HEADER = ["string", "plane", "module", "count", "inverter", "mppt"]
COMPONENTS = {"pvModule": "PAN", "pvGInverter": "OND"}


@dataclass(frozen=True, slots=True)
class Document:
    name: str
    kind: str
    revision: str
    data: bytes

    def source(self, scope):
        domain.require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,90}", self.name), "unsafe document name")
        domain.require(type(self.data) is bytes and self.data, "missing original document")
        return domain.Source(self.name, self.revision, sha256(self.data).hexdigest(),
                             domain.fingerprint("source-format", self.kind, scope))


def _register(data, source, scope, installed):
    rows = csv.reader(StringIO(data.decode("utf-8-sig")), strict=True)
    domain.require(next(rows, None) == TYPED_HEADER, "expected an explicit circuit register")
    strings = tuple(domain.StringAssignment(run, plane, panel, int(count), inverter, int(tracker))
                    for run, plane, panel, count, inverter, tracker in rows)
    topology = domain.Topology(source.source_id + ":" + source.revision, strings)
    book = Evidence(source, scope)
    if installed:
        token = Token(source.sha256, f"circuit register lines 2-{rows.line_num}")
        book.add(token, "installed_wiring", topology.topology_id, "installed", "project", scope)
    return topology, book.batch() if installed else domain.ExtractionBatch((source,), ())


def _decode(item):
    try:
        text = item.data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("expected_utf8_text") from error
    domain.require("\x00" not in text, "expected_text_not_binary")
    return text


def _sheet_kind(first, names):
    if first in authority.titles(authority.OWNER) or names & {"authorization", "instruction", "owner instruction"}:
        return "authority"
    if first in authority.titles(authority.UTILITY) or names & (authority.APPROVAL | authority.INJECTION):
        return "grid_permit"
    if first in survey.TITLES or names & survey.PLANES and names & survey.FAMILY:
        return "survey"
    if first in station.TITLES or {"latitude", "longitude"} <= names:
        return "station"
    if first in offers.TITLES or names & (set(offers.RATES) | set(offers.SETTLEMENT)):
        return "settlement"
    if first in offers.OFFER_TITLES or names & {"capital cost", "capex", "annual opex", "incremental cost"}:
        return "offers"
    return None


def _table_kind(text, header, legends):
    captions = [token.value for token in header]
    if weather_header(captions) or frozenset(name.casefold() for name in captions) in legends:
        return "weather"
    names = {heading(token)[0] for token in header}
    columns = {circuits.ALIASES.get(name, name) for name in names}
    if {"string", "inverter"} <= columns and columns & {"plane", "mppt", "terminal"}:
        return circuits.role(text)
    if names & (set(offers.RATES) | {"direction", "import", "export", "rate", "energy rate"}):
        return "tariff"
    fields = {offers.OFFER_NAMES.get(name) for name in names}
    if fields & offers.COSTS or "option" in fields and fields & {"module", "inverter", "offer_status"}:
        return "offers"
    return None


def _loose_kind(item, text, first, legends):
    header = next((line for line in StringIO(text) if line.strip() and not line.lstrip().startswith("#")), "")
    if any(mark in header for mark in ",;\t|") and weather_header([cell.value for cell in next(records(header))]):
        return replace(item, kind="weather")
    prefix, body = table_parts(text)
    cells = next((row for row in records(body) if any(cell.value for cell in row)), ())
    kind = _table_kind(text, cells, legends) if cells else None
    entries = tuple(labels(prefix if kind else text)) if kind or not body or cells[0].key in {"field", "parameter", "label"} else ()
    if not kind:
        kind = _sheet_kind(key(first), {name for name, token in entries})
    if not kind:
        return item
    revision = one(entries, REVISION)
    return replace(item, kind=kind, revision=revision.value if revision else item.revision)


def _classify(item, legends):
    if item.revision != "unversioned" or item.kind not in {"text", "csv", "PAN", "OND"}:
        return item
    text = _decode(item)
    first = next((line.strip() for line in StringIO(text) if line.strip()), "")
    root = re.fullmatch(r"PVObject_\s*=\s*(pvModule|pvGInverter)", first)
    if root:
        return replace(item, kind=COMPONENTS[root[1]])
    if item.kind in {"PAN", "OND"}:
        return item
    if key(first) in {"weather legend", "channel legend", "weather instructions"}:
        return replace(item, kind="weather_legend")
    return _loose_kind(item, text, first, legends)


def _legend_headers(documents):
    headers = set()
    for item in documents:
        if item.kind not in {"text", "csv", "weather_legend", "station"} or b"=" not in item.data:
            continue
        for line in _decode(item).splitlines():
            if re.search(r"=\s*interval start\b", line, re.I):
                line = re.sub(r"^(?:channel legend|weather channels)\s*[:=]\s*", "", line.strip(), flags=re.I)
                headers.add(frozenset(part.partition("=")[0].strip().casefold() for part in line.split(";")))
    return headers


def _circuits(item, book):
    text = _decode(item)
    if item.kind != "circuits" and next(csv.reader(StringIO(text)), []) == TYPED_HEADER:
        topology, batch = _register(item.data, book.source, book.project, item.kind == "installed")
        book.facts.extend(batch.facts)
        return (("project", topology, ()),)
    return circuits.register(book, text, item.kind)


def _select(groups, candidate_id, overrides):
    axis = "candidate=" + identifier(candidate_id) if candidate_id is not None else "project"
    specific = [(topology, members) for name, topology, members in groups if name == axis]
    common = [(topology, members) for name, topology, members in groups if name == "project"]
    matches = specific or common
    domain.require(matches, "register not found for " + axis)
    if specific and (axis, "register") not in overrides:
        matches = specific + common
    domain.require(all(members == matches[0][1] and topology.strings == matches[0][0].strings
                       for topology, members in matches), "ambiguous register for " + axis)
    return matches[0][0]


@dataclass(frozen=True, slots=True)
class Inspection:
    scope: str
    documents: tuple[Document, ...]
    batch: domain.ExtractionBatch

    @property
    def evidence_id(self):
        facts = tuple(sorted(self.batch.facts, key=lambda fact: fact.fact_id))
        return domain.fingerprint("evidence", 1, self.batch.sources, facts, (), self.batch.diagnostics)

    def document(self, kind):
        matches = [item for item in self.documents if item.kind == kind]
        domain.require(len(matches) == 1, "missing or ambiguous document: " + kind)
        return matches[0]

    def site(self) -> Station:
        return station.site(self.document("station"), self.scope)

    def weather(self):
        legends = tuple(item for item in self.documents if item.kind == "weather_legend")
        return station.observations(self.document("weather"), self.document("station"), self.scope, legends)

    def topology(self, installed, *, candidate_id=None):
        kind = "installed" if installed else "proposal"
        groups = []
        for item in self.documents:
            if item.kind == kind:
                book = Evidence(item.source(self.scope), self.scope)
                groups.extend(_circuits(item, book))
                domain.require(not book.diagnostics, "; ".join(book.diagnostics))
        return _select(groups, candidate_id, set(authority.replacements(self.batch.facts)))

    def assets(self):
        manifest = [(item.name, item.kind, item.revision) for item in self.documents]
        files = {"evidence/source/" + item.name: item.data for item in self.documents}
        files["evidence/inputs.json"] = json.dumps(manifest, separators=(",", ":")).encode()
        return files


def _sheet(item, book):
    text = _decode(item)
    entries = tuple(labels(text))
    validate_scope(entries, book.project)
    revision = one(entries, REVISION)
    domain.require(not revision or revision.value == item.revision, "revision differs from document")
    if item.kind == "authority":
        authority.owner(book, entries, text)
    elif item.kind == "grid_permit":
        authority.permit(book, entries)
    elif item.kind == "settlement":
        offers.terms(book, entries)
    elif item.kind == "station":
        station.metadata(book, entries)
    else:
        survey.survey(book, entries)
    return entries


def _legacy(item, book):
    batch = extract(item.data, source=book.source, scope=book.project, kind=item.kind)
    for fact in batch.facts:
        if item.revision == "unversioned" and item.kind in {"text", "csv"} and fact.field in {
                "authorization", "candidate", "study_only_authority", "zero_loss_comparison_basis",
                "approved_capacity", "export_limit", "total_quantity", "tariff"}:
            book.issue(Token(fact.raw, fact.locator), "unbound evidence: supply signed terms or a complete register")
        else:
            book.facts.append(fact)
    book.diagnostics.extend(batch.diagnostics)


def _read(item, book, permits, groups):
    if item.kind in {"PAN", "OND", "weather", "offers"} or item.kind == "station" and station.typed(item):
        return
    if item.kind in REGISTERS:
        groups[item.kind].extend(_circuits(item, book))
        return
    if item.kind == "weather_legend":
        station.legend(item, book.project)
        return
    if item.kind in SHEETS:
        entries = _sheet(item, book)
        if item.kind == "grid_permit" and book.facts and not book.diagnostics:
            permits.append((book, entries))
    elif item.kind == "tariff":
        offers.rates(book, _decode(item))
    else:
        _legacy(item, book)


def _bindings(documents, books, permits, groups):
    diagnostics = []
    try:
        authority.corrections(permits)
    except ValueError as error:
        diagnostics.append("grid corrections: " + str(error))
    references = {fact.normalized for book in books for fact in book.facts if fact.field == "reference_candidate"}
    reference = next(iter(references)) if len(references) == 1 else None
    if len(references) > 1:
        diagnostics.append("conflicting signed reference candidates")
    for item, book in zip(documents, books):
        if item.kind == "offers":
            try:
                offers.offers(book, _decode(item), reference)
                book.batch()
            except ValueError as error:
                book.issue(Token("", "document:" + item.name), str(error))
    facts = tuple(fact for book in books for fact in book.facts)
    overrides = set(authority.replacements(facts))
    diagnostics.extend(authority.disputes(facts, overrides))
    for kind, registers in groups.items():
        for axis in sorted({name for name, topology, members in registers}):
            try:
                _select(registers, axis.removeprefix("candidate=") if axis != "project" else None, overrides)
            except ValueError as error:
                diagnostics.append(kind + ": " + str(error))
    return diagnostics


def _weather_checks(scope, documents, books):
    locations = [item for item in documents if item.kind == "station"]
    readings = [item for item in documents if item.kind == "weather"]
    legends = [item for item in documents if item.kind == "weather_legend"]
    if not any(not station.typed(item) for item in locations) and not legends:
        if not locations and any(item.revision == "unversioned" for item in readings):
            return ["weather: missing station metadata"]
        return []
    if len(locations) != 1 or len(readings) > 1:
        return ["weather: missing or ambiguous station or series"]
    if not readings or any(book.diagnostics for item, book in zip(documents, books) if item in locations + legends):
        return []
    try:
        station.observations(readings[0], locations[0], scope, legends)
    except ValueError as error:
        return [f"weather: {error} at {readings[0].name}"]
    return []


def inspect_documents(scope: str, documents: tuple[Document, ...]) -> Inspection:
    domain.require(type(documents) is tuple and all(type(item) is Document for item in documents),
                   "provide immutable original documents")
    domain.require(len({item.name.casefold() for item in documents}) == len(documents), "duplicate document")
    domain.require(all(type(item.data) is bytes and item.data for item in documents), "missing original document")
    legends = _legend_headers(documents)
    ordered = tuple(_classify(item, legends) for item in sorted(documents, key=lambda item: item.name))
    books = [Evidence(item.source(scope), scope) for item in ordered]
    permits, groups = [], defaultdict(list)
    for item, book in zip(ordered, books):
        try:
            _read(item, book, permits, groups)
        except ValueError as error:
            book.issue(Token("", "document:" + item.name), str(error))
    diagnostics = _bindings(ordered, books, permits, groups)
    diagnostics.extend(_weather_checks(scope, ordered, books))
    diagnostics.extend(issue for book in books for issue in book.diagnostics)
    facts = tuple(fact for book in books for fact in book.facts)
    diagnostics.extend(offers.disputes(facts))
    batch = domain.ExtractionBatch(tuple(book.source for book in books), facts, tuple(diagnostics))
    return Inspection(scope, ordered, batch)
