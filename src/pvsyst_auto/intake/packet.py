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
from .sheets import PROJECT, PROVENANCE, REVISION, heading, identifier, labels, one, table_parts, validate_scope
from .station import Station
from .text import records
from .tokens import Evidence, Token, cited, key
from .weather import weather_header


SHEETS = {"authority", "grid_permit", "survey", "settlement", "station", "site", "equipment", "composite"}
RECORD_TITLES = {"project record", "site record", "project information"}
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


def _clauses(text):
    for name, token in labels(text):
        if not name and (token.key in RECORD_TITLES | offers.OFFER_TITLES or _title(token)):
            yield name, token
            continue
        name, token = authority.clause(name, token)
        name, token = offers.clause(name, token)
        yield survey.clause(name, token)


def _title(token):
    if kind := authority.title_kind(token):
        return kind
    if offers.settlement_title(token):
        return "settlement"
    if survey.equipment_title(token):
        return "equipment"
    if token.key in survey.TITLES:
        return "survey"
    if token.key in station.TITLES:
        return "station"
    return None


def _owners(name, token):
    if name in PROJECT | REVISION:
        return set()
    if name in station.SITE:
        return {"site"}
    if not name:
        title = _title(token)
        return {title} if title else set()
    fields = {"authority": authority.OWNER_FIELDS, "grid_permit": authority.GRID_FIELDS,
              "settlement": offers.TERM_FIELDS, "survey": survey.KNOWN,
              "equipment": survey.EQUIPMENT, "station": station.FIELDS}
    return {kind for kind, names in fields.items() if name in names}


def _target(name, kinds, present, current, section):
    if kinds == {"site"}:
        return "station" if "station" in present else "site"
    if section == "record" and name in authority.DETAILS and present & {"authority", "grid_permit"}:
        return current if current in kinds and current in {"equipment", "survey", "settlement"} else None
    if name in authority.SIGNATURE and (section or len(present) > 1):
        if current in kinds and current != section:
            return None
        return section if section in kinds else None
    if current in kinds:
        return current
    eligible = kinds & present
    if len(eligible) == 1:
        return next(iter(eligible))
    return None


def _partition(entries):
    choices = [_owners(name, token) for name, token in entries]
    present = {next(iter(kinds)) for kinds in choices if len(kinds) == 1}
    sections = {}
    issues = []
    current = section = None
    for index, ((name, token), kinds) in enumerate(zip(entries, choices)):
        if name in PROJECT | REVISION:
            continue
        if not name and token.key in RECORD_TITLES:
            current, section = None, "record"
            continue
        if not kinds and name in PROVENANCE:
            sections[index] = current
            continue
        kind = _target(name, kinds, present, current, section)
        if not kind:
            reason = "ambiguous_material_clause" if kinds else "unknown_material_clause"
            issues.append((token, reason + ": clarify " + (name or token.value)))
            continue
        if not name:
            section = kind
        sections[index] = kind
        current = kind
    facets = {}
    for kind in dict.fromkeys(sections.values()):
        if kind:
            facets[kind] = tuple(entry for index, entry in enumerate(entries)
                                 if entry[0] in PROJECT | REVISION or sections.get(index) == kind)
    return facets, issues


def _sheet_kind(entries):
    if all(name in station.SITE for name, token in entries):
        return None
    if any((not name and token.key in offers.OFFER_TITLES) or offers.OFFER_NAMES.get(name) in offers.COSTS
           for name, token in entries):
        return "offers"
    facets, _ = _partition(entries)
    return "composite" if len(facets) > 1 else next(iter(facets), None)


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


def _weather_table(text, legends):
    header = next((line for line in StringIO(text) if line.strip() and not line.lstrip().startswith("#")), "")
    if not any(mark in header for mark in ",;\t|"):
        return False
    captions = [cell.value for cell in next(records(header))]
    return weather_header(captions) or frozenset(name.casefold() for name in captions) in legends


def _loose_kind(item, text, legends):
    if _weather_table(text, legends):
        return replace(item, kind="weather")
    prefix, body = table_parts(text)
    cells = next((row for row in records(body) if any(cell.value for cell in row)), ())
    kind = _table_kind(text, cells, legends) if cells else None
    if kind:
        entries = tuple(labels(prefix))
    elif not cells or cells[0].key in {"field", "parameter", "label"}:
        entries = tuple(_clauses(text))
        kind = _sheet_kind(entries)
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
    if key(first) in {"weather legend", "channel legend", "weather instructions"}:
        return replace(item, kind="weather_legend")
    original = replace(item, kind="text") if item.kind in {"PAN", "OND"} else item
    return _loose_kind(original, text, legends)


def _legend_headers(documents):
    headers = set()
    for item in documents:
        if item.kind not in {"text", "csv", "PAN", "OND", "weather_legend", "station", "composite"}:
            continue
        if b"=" not in item.data or not re.search(rb"=\s*interval start\b", item.data, re.I):
            continue
        for line in _decode(item).splitlines():
            if not re.search(r"=\s*interval start\b", line, re.I):
                continue
            marker = re.search(r"\b(?:channel legend|weather channels)\s*[:=]\s*", line, re.I)
            channels = line[marker.end():] if marker else line
            headers.add(frozenset(part.partition("=")[0].strip().casefold() for part in channels.split(";")))
    return headers


def _circuits(item, book):
    text = _decode(item)
    if item.kind != "circuits" and next(csv.reader(StringIO(text)), []) == TYPED_HEADER:
        topology, batch = _register(item.data, book.source, book.project, item.kind == "installed")
        book.facts.extend(batch.facts)
        return (("project", topology, (), item.name),)
    return tuple((*group, item.name) for group in circuits.register(book, text, item.kind))


def _select(groups, candidate_id, overrides):
    axis = "candidate=" + identifier(candidate_id) if candidate_id is not None else "project"
    specific = [(topology, members) for name, topology, members, source in groups if name == axis]
    common = [(topology, members) for name, topology, members, source in groups if name == "project"]
    matches = specific or common
    domain.require(matches, "register not found for " + axis)
    if specific and (axis, "register") not in overrides:
        matches = specific + common
    domain.require(all(members == matches[0][1] and topology.strings == matches[0][0].strings
                       for topology, members in matches), "ambiguous register for " + axis)
    return matches[0][0]


def _register_dimensions(axis, registers, overrides):
    specific = any(name == axis for name, topology, members, source in registers)
    include_common = not specific or (axis, "register") not in overrides
    seen = set()
    for name, topology, members, source in registers:
        if name != axis and not (name == "project" and include_common):
            continue
        for circuit in members:
            plane = circuit.assignment.plane_id
            for field, value, token in circuit.geometry:
                claim = source, plane, field, value
                if claim not in seen:
                    seen.add(claim)
                    yield plane, field, value, source + ":" + token.locator.partition(" | ")[0]


def _compare_geometry(axis, registers, planes, overrides):
    observed = {}
    for plane, field, value, citation in _register_dimensions(axis, registers, overrides):
        subject = f"register geometry {field} for {plane} ({axis})"
        previous, location = observed.setdefault((plane, field), (value, citation))
        if previous != value:
            yield f"{subject} mismatch at {citation} against {location}"
        applicable = planes.get((axis, plane), [])
        if axis != "project" and (not applicable or (axis, "geometry") not in overrides):
            applicable = applicable + planes.get(("project", plane), [])
        if planes and not applicable:
            yield f"{subject} missing applicable survey at {citation}"
        cited_sources = set()
        for fact, geometry in applicable:
            if fact.source_id in cited_sources:
                continue
            if type(geometry.get(field)) is not float or geometry[field] != value:
                cited_sources.add(fact.source_id)
                anchor = fact.locator.partition(" | ")[0]
                yield f"{subject} mismatch at {citation} against {fact.source_id}:{anchor}"


def _geometry_issues(registers, facts, overrides):
    if not any(circuit.geometry for name, topology, members, source in registers for circuit in members):
        return
    planes = defaultdict(list)
    for fact in facts:
        if fact.field != "geometry" or fact.scope != "plane":
            continue
        try:
            geometry = json.loads(fact.normalized)
            domain.require(type(geometry) is dict and geometry.get("type") == "Field", "expected Field")
        except ValueError:
            yield f"invalid survey geometry at {fact.source_id}:{fact.locator}"
            continue
        planes[fact.model_column, fact.applicability].append((fact, geometry))
    axes = {name for name, topology, members, source in registers}
    if "project" in axes and planes:
        axes.remove("project")
        axes.update(axis for axis, plane in planes)
    for axis in sorted(axes):
        yield from _compare_geometry(axis, registers, planes, overrides)


def _facets(item, scope):
    entries = tuple(_clauses(_decode(item)))
    validate_scope(entries, scope)
    revision = one(entries, REVISION)
    domain.require(not revision or revision.value == item.revision, "revision differs from document")
    facets, issues = _partition(entries)
    domain.require(facets, "no_recognized_fields: provide labelled evidence")
    actual = "composite" if len(facets) > 1 else next(iter(facets))
    domain.require(actual == item.kind, "sheet kind differs from document: " + actual)
    return facets, issues


def _matches(item, kind):
    if item.kind == kind:
        return True
    if item.kind == "composite" and kind in SHEETS:
        facets, _ = _partition(tuple(_clauses(_decode(item))))
        return kind in facets
    return False


def _station_entries(item, scope):
    facets, issues = _facets(item, scope)
    domain.require(not issues, "; ".join(f"{code} at {token.locator}" for token, code in issues))
    return facets["station"]


def _observations(item, location, scope, legends):
    domain.require(len(legends) <= 1, "ambiguous weather legends")
    if station.typed(location):
        domain.require(not legends, "cannot join a channel legend to typed station metadata")
        return station.observations(item, location, scope, legends)
    return station.observations(item, location, scope, legends, entries=_station_entries(location, scope))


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
        matches = [item for item in self.documents if _matches(item, kind)]
        domain.require(len(matches) == 1, "missing or ambiguous document: " + kind)
        return matches[0]

    def site(self) -> Station:
        location = self.document("station")
        if station.typed(location):
            return station.site(location, self.scope)
        return station.site(location, self.scope, entries=_station_entries(location, self.scope))

    def weather(self):
        legends = tuple(item for item in self.documents if item.kind == "weather_legend")
        return _observations(self.document("weather"), self.document("station"), self.scope, legends)

    def topology(self, installed, *, candidate_id=None):
        kind = "installed" if installed else "proposal"
        groups = []
        for item in self.documents:
            if item.kind == kind:
                book = Evidence(item.source(self.scope), self.scope)
                groups.extend(_circuits(item, book))
                domain.require(not book.diagnostics, "; ".join(book.diagnostics))
        overrides = set(authority.replacements(self.batch.facts))
        issues = tuple(_geometry_issues(groups, self.batch.facts, overrides))
        domain.require(not issues, "; ".join(issues))
        return _select(groups, candidate_id, overrides)

    def assets(self):
        manifest = [(item.name, item.kind, item.revision) for item in self.documents]
        files = {"evidence/source/" + item.name: item.data for item in self.documents}
        files["evidence/inputs.json"] = json.dumps(manifest, separators=(",", ":")).encode()
        return files


def _facet(kind, item, book, entries):
    before = len(book.facts), len(book.diagnostics)
    try:
        if kind == "authority":
            authority.owner(book, entries, _decode(item))
        elif kind == "grid_permit":
            authority.permit(book, entries)
        elif kind == "settlement":
            offers.terms(book, entries)
        elif kind == "station":
            station.metadata(book, entries)
        elif kind == "site":
            site = one(entries, station.SITE, required=True)
            book.add(cited(site, one(entries, PROJECT)), "site", site.value, "declared", "project", book.project, "project")
        elif kind == "equipment":
            survey.equipment(book, entries)
        else:
            survey.survey(book, entries)
        if before == (len(book.facts), len(book.diagnostics)):
            book.issue(entries[0][1], "no_recognized_fields: " + kind)
    except ValueError as error:
        book.issue(entries[0][1], f"{item.name}: {kind}: {error}")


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


def _read(item, book, permits, groups, pending):
    if item.kind in {"PAN", "OND", "weather", "offers"}:
        return
    if item.kind == "station" and station.typed(item):
        station.site(item, book.project)
        return
    if item.kind in REGISTERS:
        groups[item.kind].extend(_circuits(item, book))
        return
    if item.kind == "weather_legend":
        station.legend(item, book.project)
        return
    if item.kind in SHEETS:
        facets, issues = _facets(item, book.project)
        for token, code in issues:
            book.issue(token, f"{item.name}: {code}")
        if entries := facets.pop("grid_permit", None):
            _facet("grid_permit", item, book, entries)
            if book.facts and not book.diagnostics:
                permits.append((book, entries))
        pending.extend((kind, item, book, entries) for kind, entries in facets.items())
    elif item.kind == "tariff":
        offers.rates(book, _decode(item))
    else:
        _legacy(item, book)


def _bindings(documents, books, permits, groups, pending):
    diagnostics = []
    try:
        authority.corrections(permits)
    except ValueError as error:
        diagnostics.append("grid corrections: " + str(error))
    for facet in pending:
        _facet(*facet)
    support = tuple(fact for book in books for fact in book.facts)
    references = {fact.normalized for fact in support if fact.field == "reference_candidate"}
    reference = next(iter(references)) if len(references) == 1 else None
    if len(references) > 1:
        diagnostics.append("conflicting signed reference candidates")
    for item, book in zip(documents, books):
        if item.kind == "offers":
            try:
                offers.offers(book, _decode(item), reference, facts=support)
                book.batch()
            except ValueError as error:
                book.issue(Token("", "document:" + item.name), str(error))
    facts = tuple(fact for book in books for fact in book.facts)
    overrides = set(authority.replacements(facts))
    diagnostics.extend(authority.disputes(facts, overrides))
    for kind, registers in groups.items():
        diagnostics.extend(_geometry_issues(registers, facts, overrides))
        diagnostics.extend(_register_issues(kind, registers, overrides))
    return diagnostics


def _register_issues(kind, registers, overrides):
    for axis in sorted({name for name, topology, members, source in registers}):
        try:
            _select(registers, axis.removeprefix("candidate=") if axis != "project" else None, overrides)
        except ValueError as error:
            yield kind + ": " + str(error)


def _weather_checks(scope, documents, books, pending):
    locations = [item for item in documents if item.kind == "station"]
    locations.extend(item for kind, item, book, entries in pending if kind == "station" and item.kind == "composite")
    readings = [item for item in documents if item.kind == "weather"]
    legends = [item for item in documents if item.kind == "weather_legend"]
    if not locations and not readings and not legends:
        return []
    if not locations:
        return ["weather: missing station metadata"]
    if len(locations) != 1 or len(readings) > 1:
        return ["weather: missing or ambiguous station or series"]
    if len(legends) > 1:
        return ["weather: ambiguous weather legends"]
    if not readings:
        if legends or any(fact.field == "weather_file" for book in books for fact in book.facts):
            return ["weather: missing bound weather series"]
        return []
    try:
        _observations(readings[0], locations[0], scope, legends)
    except ValueError as error:
        return [f"weather: {error} at {readings[0].name}"]
    return []


def inspect_documents(scope: str, documents: tuple[Document, ...]) -> Inspection:
    domain.require(type(documents) is tuple and all(type(item) is Document for item in documents),
                   "provide immutable original documents")
    domain.require(len({item.name.casefold() for item in documents}) == len(documents), "duplicate document")
    domain.require(all(type(item.data) is bytes and item.data for item in documents), "missing original document")
    legends = _legend_headers(documents)
    originals, books = [], []
    permits, groups, pending = [], defaultdict(list), []
    for item in sorted(documents, key=lambda item: item.name):
        try:
            item = _classify(item, legends)
        except ValueError as error:
            book = Evidence(item.source(scope), scope)
            book.issue(Token("", "document:" + item.name), str(error))
        else:
            book = Evidence(item.source(scope), scope)
        originals.append(item)
        books.append(book)
        if book.diagnostics:
            continue
        try:
            _read(item, book, permits, groups, pending)
        except ValueError as error:
            book.issue(Token("", "document:" + item.name), str(error))
    ordered = tuple(originals)
    diagnostics = _bindings(ordered, books, permits, groups, pending)
    diagnostics.extend(_weather_checks(scope, ordered, books, pending))
    diagnostics.extend(issue for book in books for issue in book.diagnostics)
    facts = tuple(fact for book in books for fact in book.facts)
    diagnostics.extend(offers.disputes(facts))
    batch = domain.ExtractionBatch(tuple(book.source for book in books), facts, tuple(diagnostics))
    return Inspection(scope, ordered, batch)
