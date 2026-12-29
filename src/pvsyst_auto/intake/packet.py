"""Original documents and the extraction manifest used for independent reinspection."""

import csv
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import re

from .. import domain
from ..domain.values import Value
from .extract import extract
from .tokens import Evidence, Token
from .weather import extract_weather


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


@dataclass(frozen=True, slots=True)
class Station(Value):
    site: str
    latitude: float
    longitude: float
    altitude: float
    country: str
    offset: int


def _register(data, source, scope, installed):
    rows = csv.reader(StringIO(data.decode("utf-8-sig")), strict=True)
    domain.require(next(rows, None) == ["string", "plane", "module", "count", "inverter", "mppt"],
                   "expected an explicit circuit register")
    strings = tuple(domain.StringAssignment(run, plane, panel, int(count), inverter, int(tracker))
                    for run, plane, panel, count, inverter, tracker in rows)
    topology = domain.Topology(source.source_id + ":" + source.revision, strings)
    book = Evidence(source, scope)
    if installed:
        token = Token(source.sha256, f"circuit register lines 2-{rows.line_num}")
        book.add(token, "installed_wiring", topology.topology_id, "installed", "project", scope)
    return topology, book.batch() if installed else domain.ExtractionBatch((source,), ())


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

    def site(self):
        raw = self.document("station").data
        site = domain.decode_value(Station, json.loads(raw))
        domain.require(domain.canonical_bytes(site) == raw, "ambiguous station metadata")
        return site

    def weather(self):
        return extract_weather(self.document("weather").data, utc_offset_minutes=self.site().offset,
                               cadence_seconds=3600)

    def topology(self, installed):
        item = self.document("installed" if installed else "proposal")
        return _register(item.data, item.source(self.scope), self.scope, installed)[0]

    def assets(self):
        manifest = [(item.name, item.kind, item.revision) for item in self.documents]
        files = {"evidence/source/" + item.name: item.data for item in self.documents}
        files["evidence/inputs.json"] = json.dumps(manifest, separators=(",", ":")).encode()
        return files


def inspect_documents(scope: str, documents: tuple[Document, ...]) -> Inspection:
    domain.require(type(documents) is tuple and all(type(item) is Document for item in documents),
                   "provide immutable original documents")
    domain.require(len({item.name.casefold() for item in documents}) == len(documents), "duplicate document")
    ordered = tuple(sorted(documents, key=lambda item: item.name))
    sources, observations, diagnostics = [], [], []
    for item in ordered:
        source = item.source(scope)
        sources.append(source)
        if item.kind in ("PAN", "OND", "station", "weather"):
            continue
        if item.kind in ("installed", "proposal"):
            _, batch = _register(item.data, source, scope, item.kind == "installed")
        else:
            batch = extract(item.data, source=source, scope=scope, kind=item.kind)
        observations.extend(batch.facts)
        diagnostics.extend(batch.diagnostics)
    batch = domain.ExtractionBatch(tuple(sources), tuple(observations), tuple(diagnostics))
    return Inspection(scope, ordered, batch)
