"""Immutable read, bind, review and archive replay for source-bound inspections."""

from collections import Counter, defaultdict
from collections.abc import Mapping
import csv
from dataclasses import dataclass, fields, replace
from hashlib import sha256
from io import StringIO
import json
from types import MappingProxyType

from .. import domain
from ..domain import fingerprint, require
from ..domain.values import Value
from . import bundle, claims, policy
from .bundle import Decoded, Document, Station
from .registers import CircuitRow


def _freeze(value):
    if isinstance(value, Mapping):
        require(all(type(key) is str for key in value), "expected JSON keys")
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if type(value) in (tuple, list):
        return tuple(_freeze(item) for item in value)
    require(type(value) in (str, int, bool, float), "unexpected JSON value")
    return value


def _wire(item):
    if isinstance(item, Value):
        return {"type": type(item).__name__, **{f.name: _wire(getattr(item, f.name)) for f in fields(item)}}
    if isinstance(item, Mapping):
        return {key: _wire(v) for key, v in item.items()}
    if isinstance(item, (tuple, list)):
        return tuple(_wire(v) for v in item)
    return item


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=_wire).encode()


def _by_block(items):
    groups = defaultdict(list)
    for item in items:
        groups[item.block_id].append(item)
    return MappingProxyType({k: tuple(v) for k, v in groups.items()})


def _kind(spans):
    kinds = {part.kind for part in spans}
    return next((kind for kind in ("unresolved", "claimed", "background", "machine_decoded") if kind in kinds), None)


def _single(items, label):
    require(len(items) == 1, f"missing or ambiguous {label}")
    return items[0]


@dataclass(frozen=True, slots=True)
class Inspection:
    scope: str
    documents: tuple[Document, ...]
    source_documents: tuple[domain.SourceDocument, ...]
    blocks: tuple[domain.SourceBlock, ...]
    block_texts: MappingProxyType[int, str]
    extraction_gaps: tuple[domain.ExtractionGap, ...]
    batch: domain.ExtractionBatch
    instruments: tuple[domain.Instrument, ...]
    grants: tuple[domain.GrantClaim, ...]
    restrictions: tuple[domain.RestrictionClaim, ...]
    deltas: tuple[domain.OptionDeltaSpec, ...]
    tariffs: tuple[domain.TariffBand, ...]
    dispositions: tuple[domain.BlockDisposition, ...]
    reviews: tuple[domain.ReviewAttestation, ...]
    typed_diagnostics: tuple[domain.TypedDiagnostic, ...]
    conflicts: tuple[domain.ConflictRecord, ...]
    holds: domain.HoldSet
    intake_state: domain.IntakeState
    assurance_level: domain.AssuranceLevel
    bundle_id: domain.Digest
    evidence_id: domain.Digest
    claim_set_sha256: domain.Digest
    disposition_sha256: domain.Digest
    disclosure_sha256: domain.Digest
    granted_uses: tuple[domain.Use, ...]
    reviewed_uses: tuple[domain.Use, ...]
    accountable_uses: tuple[domain.Use, ...]
    decoded: tuple[Decoded, ...]
    bound_claims: tuple[claims.BoundClaim, ...]
    ledger: domain.EvidenceLedger
    station: Station | None
    spans: MappingProxyType[int, tuple[domain.BlockDisposition, ...]]
    parent_evidence_id: domain.Digest | None = None
    submission_records: tuple[Mapping, ...] = ()
    review_records: tuple[Mapping, ...] = ()

    @property
    def review_target(self):
        return fingerprint("review-target", self.bundle_id, self.claim_set_sha256, self.disposition_sha256)

    def site(self) -> Station:
        require(self.station is not None, "missing or ambiguous station")
        return self.station

    def weather(self) -> domain.WeatherSeries:
        return _single([x.series for x in self.decoded if isinstance(x.series, domain.WeatherSeries)], "weather")

    def load(self) -> domain.LoadSeries:
        return _single([x.series for x in self.decoded if isinstance(x.series, domain.LoadSeries)], "load")

    def optional_load(self) -> domain.LoadSeries | None:
        loads = [x.series for x in self.decoded if isinstance(x.series, domain.LoadSeries)]
        require(len(loads) <= 1, "ambiguous load")
        return loads[0] if loads else None

    def register(self, installed: bool, *, candidate_id: str | None = None
                 ) -> tuple[domain.Topology, tuple[CircuitRow, ...]]:
        require(type(installed) is bool, "expected installation status")
        matches = [item for item in self.decoded if item.register and (item.document.kind == "installed") == installed]
        if candidate_id is not None:
            matches = self._candidate_registers(matches, candidate_id)
        return _single(matches, "circuit register").register

    def _candidate_registers(self, matches, candidate_id):
        candidates = {name for grant in self.ledger.active_grants for name in grant.candidates}
        require(not candidates or candidate_id in candidates, "unknown candidate")
        refs = {op.register_source_id for delta in self.deltas if delta.candidate_id == candidate_id
                for op in delta.operations if op.op == "register"}
        if refs:
            return [item for item in matches if item.document.logical_id in refs]
        if len(matches) > 1:
            return [item for item in matches if item.document.logical_id == candidate_id]
        return matches

    def document(self, kind: str) -> Document:
        return _single([d.document for d in self.decoded if kind in (d.document.kind, d.format)], "document")

    def coverage_summary(self) -> dict[str, int]:
        counts = Counter(_kind(spans) for spans in self.spans.values())
        return dict(total=len(self.blocks), claimed=counts["claimed"], background=counts["background"],
                    unresolved=counts["unresolved"], machine_decoded=counts["machine_decoded"],
                    documents=len(self.documents), extraction_gaps=len(self.extraction_gaps))

    def disclosure_summary(self) -> dict:
        status = "unreviewed"
        if any(review.trusted and review.verdict != "agree" for review in self.reviews):
            status = "disputed"
        elif self.reviewed_uses:
            status = "independently_reviewed"
        elif self.reviews:
            status = "untrusted"
        return dict(bundle_id=self.bundle_id, claim_set_sha256=self.claim_set_sha256,
                    disposition_sha256=self.disposition_sha256, disclosure_sha256=self.disclosure_sha256,
                    claim_count=len(self.bound_claims),
                    background_count=sum(s.kind == "background" for s in self.dispositions),
                    unresolved_count=sum(s.kind == "unresolved" for s in self.dispositions),
                    review_status=status, granted_uses=self.granted_uses, reviewed_uses=self.reviewed_uses,
                    accountable_uses=self.accountable_uses)

    def _block(self, block, *, summarize_machine=False):
        number = block.block_id
        disposition = _kind(self.spans.get(number, ()))
        text = self.block_texts[number]
        if summarize_machine and disposition == "machine_decoded" and len(text.encode()) > 4096:
            head = "\n".join(text.splitlines()[:4])
            total_bytes = block.end_utf8 - block.start_utf8
            total_lines = text.count("\n") + 1
            text = (f"{head}\n... [machine_decoded: {total_bytes} bytes, {total_lines} lines omitted; "
                    "no manual binding required]")
        display_name = next((doc.display_name for doc in self.source_documents
                             if doc.logical_id == block.source_id), block.source_id)
        return dict(block=number, source_id=block.source_id, display_name=display_name, revision=block.revision,
                    locator=block.locator, text=text, start_utf8=block.start_utf8, end_utf8=block.end_utf8,
                    view_sha256=block.view_sha256, content_sha256=block.content_sha256, disposition=disposition)

    def disclosure_rows(self) -> tuple[dict, ...]:
        by_id = {c.claim_id: _wire(c) for c in self.bound_claims}
        restricted = {c.claim_id for c in self.restrictions}
        rows = []
        for block in self.blocks:
            spans = self.spans.get(block.block_id, ())
            ids = sorted({ref for part in spans for ref in part.ref_ids})
            rows.append(dict(self._block(block), dispositions=_wire(spans),
                             claims=tuple(by_id[key] for key in ids),
                             restrictions=tuple(by_id[key] for key in ids if key in restricted)))
        return tuple(rows)

    def paged_blocks(self, *, cursor: str | None = None, limit: int = 32,
                     max_bytes: int = 12288) -> tuple[tuple[dict, ...], str | None]:
        require(type(limit) is int and limit > 0 and type(max_bytes) is int and max_bytes > 0, "invalid page limits")
        start = 0
        if cursor is not None:
            require(type(cursor) is str, "invalid cursor")
            digest, _, position = cursor.partition(".")
            require(digest == self.evidence_id and position.isascii() and position.isdecimal(), "stale cursor")
            start = int(position)
            require(0 < start < len(self.blocks), "invalid cursor")
        rows, size = [], 2
        for block in self.blocks[start:start + limit]:
            row = self._block(block, summarize_machine=True)
            size += len(_json(row)) + bool(rows)
            if size > max_bytes:
                require(rows, "increase max_bytes for this block")
                break
            rows.append(row)
        end = start + len(rows)
        return tuple(rows), f"{self.evidence_id}.{end}" if end < len(self.blocks) else None

    def assets(self) -> dict[str, bytes]:
        manifest = dict(scope=self.scope, documents=self.source_documents, bundle_id=self.bundle_id,
                        evidence_id=self.evidence_id, disclosure_sha256=self.disclosure_sha256)
        files = {
            "evidence/inputs.json": _json(manifest),
            "evidence/spans.json": _json(dict(blocks=self.blocks, extraction_gaps=self.extraction_gaps)),
            "evidence/submission.json": _json(self.submission_records),
            "evidence/dispositions.json": _json(self.dispositions),
            "evidence/reviews.json": _json(self.review_records),
            "evidence/traceability.csv": _traceability(self),
        }
        for item in self.decoded:
            key = item.document.logical_id
            files[f"evidence/source/{key}"] = item.document.data
            files[f"evidence/views/{key}.txt"] = item.view.encode()
        return files


def _traceability(inspection):
    text = StringIO(newline="")
    writer = csv.writer(text, lineterminator="\n")
    writer.writerow(("source_id", "block", "locator", "start_utf8", "end_utf8", "disposition", "ref_ids"))
    for block in inspection.blocks:
        for part in inspection.spans.get(block.block_id, ()) or (block,):
            writer.writerow((block.source_id, block.block_id, block.locator, part.start_utf8, part.end_utf8,
                             getattr(part, "kind", ""), _json(getattr(part, "ref_ids", ())).decode()))
    return text.getvalue().encode()


def _station(decoded, ledger):
    site = next((item.station for item in decoded if item.station), None)
    if site is not None:
        return site
    values = defaultdict(set)
    resolved = set(ledger.resolved_ids)
    for fact in ledger.facts:
        if fact.scope == "project" and fact.fact_id in resolved:
            values[fact.field].add(fact.normalized)
    keys = ("site", "latitude", "longitude", "elevation_m", "utc_offset_minutes", "calendar", "cadence_seconds")
    if all(len(values[k]) == 1 for k in keys):
        return Station(*(next(iter(values[k])) for k in keys))
    return None


def _disclosure(ledger, claims, texts):
    # The text may contain arbitrary prose, including path-like strings. Hash the
    # exact UTF-8 bytes, without domain identifier checks or normalization.
    hashes = tuple(sha256(texts[b.block_id].encode()).hexdigest() for b in ledger.blocks)
    return fingerprint("disclosure", ledger.bundle_id, ledger.claim_set_sha256, claims, ledger.dispositions,
                       hashes, ledger.extraction_gaps)


def _evaluate(scope, decoded, sources, blocks, instruments, bound, dispositions, assurance):
    gaps = tuple(gap for item in decoded for gap in item.gaps)
    tariffs = tuple(band for item in decoded for band in item.tariffs)
    batch = domain.ExtractionBatch(tuple(item.document.source(scope) for item in decoded),
                                   tuple(fact for item in decoded for fact in item.facts))
    return policy.compile_policy(scope, batch, sources, blocks, gaps, tariffs, instruments, bound,
                                 dispositions, assurance)


def _compile(scope, decoded, blocks, texts, instruments, bound, dispositions, *, submitted=False):
    documents = tuple(item.document for item in decoded)
    sources = tuple(doc.source_document() for doc in documents)
    machine = all(item.machine for item in decoded) and not submitted
    assurance = "machine_structured" if machine else "operator_interpreted"
    inputs = sources, blocks, instruments, bound, dispositions, assurance
    decision = _evaluate(scope, decoded, *inputs)
    site = _station(decoded, decision.ledger)
    if submitted and not any(item.station for item in decoded):
        # A correction may also withdraw the station. Never retain an earlier binding's clock.
        updated = bundle.redecode_intervals(scope, decoded, site)
        if updated != decoded:
            decoded = updated
            decision = _evaluate(scope, decoded, *inputs)
    ledger = decision.ledger
    batch = domain.ExtractionBatch(ledger.sources, ledger.facts, ledger.diagnostics)
    disclosure = _disclosure(ledger, decision.ordered, texts)
    state = "ready" if machine or submitted else "needs_binding"
    return Inspection(
        scope=scope, documents=documents, source_documents=sources, blocks=blocks, block_texts=texts,
        extraction_gaps=ledger.extraction_gaps, batch=batch, instruments=instruments, grants=ledger.grants,
        restrictions=ledger.restrictions, deltas=ledger.deltas, tariffs=ledger.tariffs, dispositions=dispositions,
        reviews=(), typed_diagnostics=ledger.typed_diagnostics, conflicts=ledger.conflicts, holds=ledger.holds,
        intake_state="blocked" if ledger.holds.prohibits("launch") else state, assurance_level=assurance,
        bundle_id=ledger.bundle_id, evidence_id=ledger.evidence_id, claim_set_sha256=ledger.claim_set_sha256,
        disposition_sha256=ledger.disposition_sha256, disclosure_sha256=disclosure, granted_uses=decision.granted,
        reviewed_uses=(), accountable_uses=(), decoded=decoded, bound_claims=decision.ordered, ledger=ledger,
        station=site, spans=_by_block(dispositions))


def inspect_documents(scope: str, documents: tuple[Document, ...]) -> Inspection:
    decoded = bundle.extract_documents(scope, documents)
    blocks, texts = bundle.source_blocks(decoded)
    machine = {item.document.logical_id for item in decoded if item.machine}
    dispositions = tuple(domain.BlockDisposition(b.block_id, "machine_decoded", b.start_utf8, b.end_utf8, ())
                         for b in blocks if b.source_id in machine)
    return _compile(scope, decoded, blocks, texts, (), (), dispositions)


def bind_submission(inspection: Inspection, submission: Mapping, *,
                    provenance: domain.AssuranceLevel = "operator_interpreted") -> Inspection:
    require(provenance in ("operator_interpreted", "machine_structured"), "invalid binding provenance")
    # Only the format readers can assert machine provenance. Binding is a documentary act.
    record = _freeze(submission)
    instruments, bound, dispositions = claims.decode_bind(inspection, record)
    result = _compile(inspection.scope, inspection.decoded, inspection.blocks, inspection.block_texts,
                      instruments, bound, dispositions, submitted=True)
    return replace(result, parent_evidence_id=inspection.evidence_id,
                   submission_records=inspection.submission_records + (record,), review_records=inspection.review_records)


def apply_review(inspection: Inspection, review: Mapping, *, trusted: bool = False,
                 reviewer_id: str = "untrusted-caller") -> Inspection:
    require(inspection.intake_state != "needs_binding", "bind documentary evidence before review")
    record = _freeze(review)
    attestation = _attestation(inspection, record, trusted, reviewer_id)
    return _append_review(inspection, record, attestation)


def _attestation(inspection, record, trusted, reviewer_id):
    attestation, independent = claims.decode_review(inspection, record, trusted=trusted, reviewer_id=reviewer_id)
    return policy.reconcile_review(inspection, attestation, independent)


def _append_review(inspection, record, attestation):
    reviews = inspection.reviews + (attestation,)
    reviewed, accountable, diagnostics, additional = policy.review_effects(reviews)
    assurance = "machine_structured" if inspection.assurance_level == "machine_structured" else "operator_interpreted"
    if reviewed and not additional.holds and assurance != "machine_structured":
        assurance = "independently_reviewed"
    ledger = replace(inspection.ledger, reviews=reviews, assurance_level=assurance)
    holds = ledger.holds | additional
    entry = _freeze(dict(after=len(inspection.submission_records), reviewer_id=attestation.reviewer_id,
                         trusted=attestation.trusted, review=record))
    return replace(inspection, reviews=reviews, review_records=inspection.review_records + (entry,),
                   assurance_level=assurance, reviewed_uses=reviewed, accountable_uses=accountable,
                   typed_diagnostics=ledger.typed_diagnostics + diagnostics, holds=holds, ledger=ledger,
                   intake_state="blocked" if holds.prohibits("launch") else inspection.intake_state,
                   evidence_id=ledger.evidence_id, parent_evidence_id=inspection.evidence_id)


def _replay(inspection, submissions, reviews, trusted_reviews):
    require(type(submissions) is list and type(reviews) is list, "invalid archive records")
    pending = iter(reviews)
    entry = next(pending, None)
    for index in range(len(submissions) + 1):
        if index:
            inspection = bind_submission(inspection, submissions[index - 1])
        while entry is not None and entry["after"] == index:
            require(inspection.intake_state != "needs_binding", "review before binding")
            record = _freeze(entry["review"])
            reviewer = entry["reviewer_id"]
            if entry["trusted"]:
                require(any(item.trusted and item.reviewer_id == reviewer for item in trusted_reviews),
                        "review_untrusted")
                attestation = _attestation(inspection, record, True, reviewer)
                require(attestation in trusted_reviews, "review_untrusted")
            else:
                attestation = _attestation(inspection, record, False, reviewer)
            inspection = _append_review(inspection, record, attestation)
            entry = next(pending, None)
    require(entry is None, "stale review history")
    return inspection


def reconstruct_inspection(scope: str, files: Mapping[str, bytes], prefix: str = "evidence/", *,
                           trusted_reviews: tuple[domain.ReviewAttestation, ...] = ()) -> Inspection:
    """Replay only archived inputs. Compare every derived asset byte for byte."""
    try:
        manifest = bundle.json_object(files[prefix + "inputs.json"])
        require(manifest["scope"] == scope, "wrong archive scope")
        sources = tuple(domain.decode_value(domain.SourceDocument, doc) for doc in manifest["documents"])
        documents = tuple(Document(doc.display_name, doc.kind, doc.revision, files[prefix + "source/" + doc.logical_id])
                          for doc in sources)
        result = _replay(inspect_documents(scope, documents), bundle.json_value(files[prefix + "submission.json"]),
                         bundle.json_value(files[prefix + "reviews.json"]), trusted_reviews)
        expected = {prefix + key.removeprefix("evidence/"): data for key, data in result.assets().items()}
        require(all(files[key] == data for key, data in expected.items()), "altered inspection assets")
        require(all(key in expected for key in files if key.startswith((prefix + "source/", prefix + "views/"))),
                "unexpected source or view")
        return result
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("missing or malformed inspection asset") from error
