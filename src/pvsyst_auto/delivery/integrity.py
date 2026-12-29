"""Check canonical projections and their claims against the packaged evidence."""

import csv
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, localcontext
from hashlib import sha256
from io import BytesIO, StringIO
import json
from math import isfinite
from operator import attrgetter
import re
import stat
import struct
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
import zlib

from ..domain import (
    LoadSeries, NativeExecutionPlan, NeedsVerification, Recommended, StudyArtifact, Tie, Withheld,
    canonical_bytes, decode_record, decode_value, fingerprint, require,
)
from .archive import check_sizes
from .manifest import STUDY, check_names, documents


def _inventory(archive: ZipFile, data: bytes) -> dict[str, tuple[ZipInfo, memoryview]]:
    entries = archive.infolist()
    count = len(entries)
    directory_size = len(data) - archive.start_dir - 22
    require(struct.unpack_from("<4H2I", data, -18) == (0, 0, count, count, directory_size, archive.start_dir),
            "inconsistent ZIP directory")
    check_sizes({info.filename: info.file_size for info in entries})
    check_names(info.orig_filename for info in entries)
    members = {}
    view = memoryview(data)
    offset = 0
    for info in sorted(entries, key=attrgetter("header_offset")):
        kind = stat.S_IFMT(info.external_attr >> 16)
        require(info.orig_filename == info.filename and kind in (0, stat.S_IFREG)
                and not info.external_attr & 0x410, "unsafe handover member")
        require(info.compress_type in (ZIP_DEFLATED, ZIP_STORED) and not info.flag_bits & ~0x800,
                "unsupported handover encoding")
        require(info.compress_type != ZIP_STORED or info.compress_size == info.file_size, "wrong stored size")
        require(not info.extra and not info.comment, "unbound member metadata")
        header = info.FileHeader()
        require(info.header_offset == offset and data.startswith(header, offset), "inconsistent ZIP header")
        start = offset + len(header)
        offset = start + info.compress_size
        members[info.filename] = (info, view[start:offset])
    require(offset == archive.start_dir, "unbound ZIP data")
    return members


def _inflate(payload: memoryview):
    """Read the entire DEFLATE stream; ZipExtFile truncates at the claimed size."""
    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
    block = 1 << 16
    for offset in range(0, len(payload), block):
        pending = payload[offset:offset + block]
        while pending:
            chunk = decoder.decompress(pending, 1 << 20)
            require(not decoder.unused_data, "unbound data after compressed member")
            yield chunk
            pending = decoder.unconsumed_tail
    require(decoder.eof, "incomplete compressed member")


def _checked_chunks(info: ZipInfo, payload: memoryview):
    chunks = (payload,) if info.compress_type == ZIP_STORED else _inflate(payload)
    size = 0
    checksum = 0
    for chunk in chunks:
        size += len(chunk)
        require(size <= info.file_size, "excess handover member data")
        checksum = zlib.crc32(chunk, checksum)
        yield chunk
    require(size == info.file_size and checksum == info.CRC, "corrupt handover member")


def _check_roof_claims(spec):
    required = {"sensitivity_only", "recommendation_restricted", "construction_restricted", "quotation_restricted"}
    for plane in spec.planes:
        if not plane.roof_authority_id:
            continue
        authority = spec.ledger.cite(plane.roof_authority_id, "roof_section", "study_only_authority")
        geometry = spec.ledger.cite(plane.geometry_fact_id, "geometry")
        require(authority.revision == geometry.revision, "stale roof authority")
        if authority.field == "study_only_authority":
            claims = {hold.code for hold in spec.holds.holds if hold.scope == "plane" and hold.subject == plane.plane_id
                      and {geometry.fact_id, authority.fact_id} <= set(hold.evidence_ids)}
            require(required <= claims, "missing study-only claim restrictions")


def _comparison_values(decision):
    if "settlement" in decision.required_evidence:
        if "incremental_npv" in decision.required_evidence:
            amounts = {item.run_id: item.incremental_npv_minor for item in decision.settlement
                       if item.incremental_npv_minor is not None}
        else:
            amounts = {item.run_id: item.amount_minor for item in decision.settlement}
        return {item.candidate_id: amounts[identifier] for item in decision.receipts
                if (identifier := item.receipt.run_id) in amounts}
    totals = {item.candidate_id: sum(Decimal(str(value)) for value in series.samples)
              for item in decision.receipts for series in item.receipt.readback.series if series.variable == "E_Grid"}
    require(all(map(isfinite, totals.values())), "inconsistent_results: grid total overflow")
    return totals


def _comparison_gaps(plan, feasible):
    reasons = []
    outputs = [item.plan.output for item in feasible if type(item.plan) is NativeExecutionPlan]
    if any("E_Grid" not in output.required_variables for output in outputs):
        reasons.append("required_channel_missing: E_Grid")
    if plan.baseline:
        outputs.append(plan.baseline.execution.output)
    if len({(item.calendar, item.start_utc, item.cadence_seconds, item.interval_count) for item in outputs}) > 1:
        reasons.append("missing_coverage: align comparison intervals")
    if not feasible:
        reasons.append("no_feasible_option")
    return reasons


def _withholding_reasons(decision, feasible, missing):
    reasons = [f"{hold.code}: {hold.remedy}" for hold in decision.holds.holds
               if not {"launch", "compare"}.isdisjoint(hold.prohibited_uses)]
    reasons.extend(_comparison_gaps(decision.plan, feasible))
    priority = {"required_channel_missing": 0, "inconsistent_results": 1, "baseline_loss_not_observed": 2}
    reasons.sort(key=lambda reason: priority.get(reason.partition(":")[0], 3))
    reasons.extend(f"{hold.code}: {hold.remedy}" for hold in decision.holds.holds if "recommend" in hold.prohibited_uses)
    recorded = ()
    if type(decision.outcome) is Withheld:
        recorded = decision.outcome.required_evidence
    prefixes = ("comparison_terms: ", "comparison_precision: ")
    if "settlement" in decision.required_evidence:
        prefixes += ("commercial_terms: ",)
    evidence = [reason for reason in recorded if reason.startswith(prefixes)]
    reasons.extend(evidence)
    if missing and not evidence and decision.budget_used == decision.plan.policy.budget:
        reasons.append("budget_exhausted")
    if not reasons and not missing and len(feasible) < 2:
        reasons.append("comparison_reference_required: no verified margin")
    return tuple(dict.fromkeys(reasons))


def _check_disclosure(outcome, values, threshold):
    """Two rounded disclosures bound a gap to within one minor unit. Audit proves the exact margin."""
    if type(outcome) is Tie:
        tied = outcome.candidate_ids
        amounts = [values[key] for key in tied]
        require(amounts[0] == max(values.values()) and amounts == sorted(amounts, reverse=True),
                "inconsistent disclosed tie order")
        for key, amount in values.items():
            gap = amounts[0] - amount
            if key in tied:
                require(gap <= threshold + 1, "inconsistent disclosed tie")
            else:
                require(gap + 1 > threshold, "omitted tied disclosure")
        return
    require(type(outcome) is Recommended, "expected a recorded financial comparison")
    others = (value for key, value in values.items() if key != outcome.selected_id)
    gap = values[outcome.selected_id] - max(others)
    require(gap >= 0 and abs(float(gap) - outcome.margin) <= 1, "inconsistent disclosed recommendation or margin")


def _check_margin(decision, values):
    outcome = decision.outcome
    threshold = Decimal(str(decision.uncertainty))
    ledger = decision.plan.policy.ledger
    if "settlement" in decision.required_evidence and any(
            fact.field == "objective" and fact.applicability == ledger.scope and fact.fact_id in ledger.resolved_ids
            for fact in ledger.facts):
        _check_disclosure(outcome, values, threshold)
        return
    if type(outcome) is Tie:
        best = max(values.values())
        tied = (name for name, value in values.items() if best - value <= threshold)
        ordered = sorted(tied, key=lambda name: (-values[name], name))
        require(tuple(ordered) == outcome.candidate_ids, "inconsistent tie")
        return
    require(type(outcome) is Recommended and not decision.holds.prohibits("recommend"),
            "unauthorized recommendation")
    others = (value for name, value in values.items() if name != outcome.selected_id)
    gap = values[outcome.selected_id] - max(others)
    margin = gap if type(gap) is int else float(gap)
    require(gap > threshold and margin == outcome.margin, "inconsistent recommendation or margin")


def _check_hold_sources(decision, feasible):
    sources = [decision.plan.policy.holds]
    if decision.plan.baseline:
        sources.append(decision.plan.baseline.holds)
    sources.extend(item.model.holds for item in feasible)
    sources.extend(item.receipt.holds for item in decision.receipts)
    require(set(decision.holds.holds) == {hold for source in sources for hold in source.holds},
            "unbound decision hold")


def _check_conclusion(decision):
    """Check the recorded margin against the sealed metric, without pricing or selecting a replacement."""
    outcome = decision.outcome
    feasible = tuple(item for item in decision.plan.candidates if item.model.feasible)
    _check_hold_sources(decision, feasible)
    uses = ("compare", "recommend", "construct", "quote") if type(outcome) is Recommended else ("compare",)
    require(decision.permitted_uses == tuple(use for use in uses if not decision.holds.prohibits(use)),
            "inconsistent permitted uses")
    with localcontext(Context(prec=680)):
        values = _comparison_values(decision)
        missing = tuple(item.candidate_id for item in feasible if item.candidate_id not in values)
        reasons = _withholding_reasons(decision, feasible, missing)
        if reasons or type(outcome) is Withheld:
            require(type(outcome) is Withheld and outcome.required_evidence == reasons,
                    "inconsistent withholding reasons")
        elif missing:
            require(type(outcome) is NeedsVerification and outcome.missing == missing, "verification gaps")
        else:
            _check_margin(decision, values)


def _check_register(data, facts, *, csv_source):
    fields = ("id", "field", "value", "condition", "scope", "subject")
    first = BytesIO(data).readline().lower()
    if not all(key.encode() in first for key in fields):
        require(not csv_source or not any(re.fullmatch(r"line:\d+", fact.locator) for fact in facts),
                "missing register header")
        return
    rows = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    header = next(rows, [])
    require(sorted(header) == sorted(fields), "invalid evidence register")
    expected = {fact.locator: (fact.fact_id, fact.field, fact.raw, fact.condition, fact.scope, fact.applicability)
                for fact in facts}
    require(len(expected) == len(facts), "ambiguous register citation")
    for line, row in enumerate(rows, 2):
        record = dict(zip(header, row, strict=True))
        require(expected.pop(f"line:{line}", None) == tuple(record[key] for key in fields),
                "source register contradicts sealed evidence")
    require(not expected, "missing register evidence")


def _check_load(artifact, document):
    load = decode_value(LoadSeries, document)
    require(load.source_sha256 == artifact.request.load_sha256, "stale load")
    priced = {item.run_id for item in artifact.adjudication.settlement}
    for binding in artifact.adjudication.receipts:
        if binding.receipt.run_id in priced:
            output = binding.receipt.execution.output
            require(load.cadence_seconds == output.cadence_seconds and load.timestamps_utc[0] == output.start_utc
                    and len(load.timestamps_utc) == output.interval_count, "unaligned packaged load")


def _check_terms(artifact, terms_documents):
    """Bind packaged commercial inputs; settlement calculations belong to the settlement engine."""
    schedules = [item for item in terms_documents if item["type"] == "TariffSchedule"]
    loads = [item for item in terms_documents if item["type"] == "LoadSeries"]
    if "settlement" in artifact.adjudication.required_evidence and artifact.adjudication.settlement:
        require(schedules, "missing packaged tariff for financial comparison")
    if loads:
        require(len(loads) == 1, "ambiguous packaged load")
        _check_load(artifact, loads[0])
    if schedules:
        require(len(schedules) == 1 and bool(loads) == bool(artifact.request.load_sha256), "ambiguous tariff terms")
        schedule = schedules[0]
        terms = ["pvsyst_auto", "year-one-tariff", [schedule, loads[0] if loads else None]]
        payload = json.dumps(terms, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        require(sha256(payload.encode()).hexdigest() == artifact.request.tariff_sha256, "stale packaged tariff")
        require(all(item.currency == schedule["currency"] for item in artifact.adjudication.settlement),
                "settlement currency mismatch")


def _check_snapshot(data, saved):
    reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    require(next(reader, []) == ["string", "plane", "module", "count", "inverter", "mppt"],
            "invalid saved circuit header")
    for row, string in zip(reader, saved.topology.strings, strict=True):
        require(row == [string.string_id, string.plane_id, string.module_model, str(string.module_count),
                        string.inverter_id, str(string.mppt)], "saved circuit evidence mismatch")


def _timestamp(token, offset, calendar):
    if "/" in token:
        stamp = datetime.strptime(token, "%d/%m/%y %H:%M")
    else:
        require(re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)?", token),
                "invalid interval timestamp")
        stamp = datetime.fromisoformat(token.replace("Z", "+00:00"))
    require(calendar != "no_leap" or (stamp.month, stamp.day) != (2, 29), "inconsistent interval calendar")
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=offset)
    require(stamp.utcoffset() == offset.utcoffset(None), "wrong interval offset")
    return (stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()


def _interval_scale(series, unit, cadence):
    if unit == "kW" and series.unit == "kWh":
        return cadence / 3600
    aliases = {"\u00b0C": "degC", "W/m\u00b2": "W/m2"}
    require(aliases.get(unit, unit) == series.unit, "inconsistent native units")
    return 1


def _interval_sample(token, scale):
    token = token.strip()
    require(re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", token),
            "invalid native interval sample")
    value = float(token) * scale
    require(isfinite(value), "non-finite native interval sample")
    if value == 0:
        require(not re.search(r"[1-9]", token.lower().partition("e")[0]), "native interval underflow")
    return value


def _native_text(data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252")
    require("\0" not in text, "invalid native text")
    return text


def _native_field(data, key, message):
    matches = []
    for line in _native_text(data).splitlines():
        name, separator, value = line.partition("=")
        if name.strip().casefold() == key.casefold():
            require(separator and name.strip() == key, message)
            matches.append(value.strip())
    require(len(matches) == 1 and matches[0], message)
    return matches[0]


def _site_offset(data):
    token = _native_field(data, "TimeZone", "missing or ambiguous site time zone")
    require(re.fullmatch(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,15})?", token), "invalid site time zone")
    with localcontext(Context(prec=34)):
        minutes = Decimal(token) * 60
    require(-720 <= minutes <= 840 and minutes == int(minutes), "invalid site UTC offset")
    return timezone(timedelta(minutes=int(minutes)))


def _check_intervals(data, receipt, offset):
    lines = StringIO(_native_text(data), newline="")
    header = next((line for line in lines if re.match(r'^\s*"?(date|timestamp)"?\s*;', line, re.I)), "")
    fields = next(csv.reader([header.strip()], delimiter=";", strict=True), [])
    require(fields and fields[0].strip().casefold() in ("date", "timestamp"), "required_channel_missing: timestamp")
    names = [name.strip() for name in fields[1:]]
    series = {item.variable: item for item in receipt.readback.series}
    require(len(names) == len(series) and set(names) == series.keys(), "required_channel_missing")
    rows = csv.reader(lines, delimiter=";", strict=True)
    units = next(rows, [])
    require(len(units) == len(names) + 1, "missing native units")
    output = receipt.execution.output
    columns = [(series[name], _interval_scale(series[name], unit.strip(), output.cadence_seconds))
               for name, unit in zip(names, units[1:], strict=True)]
    count = 0
    for row in rows:
        if not row:
            continue
        require(count < output.interval_count and len(row) == len(units), "inconsistent interval coverage")
        require(_timestamp(row[0].strip(), offset, output.calendar) == output.start_utc + count * output.cadence_seconds,
                "inconsistent interval timestamp")
        for (channel, scale), token in zip(columns, row[1:], strict=True):
            require(_interval_sample(token, scale) == channel.samples[count], "inconsistent interval sample")
        count += 1
    require(count == output.interval_count, "incomplete interval coverage")


def _check_run(receipt, native, read):
    execution = receipt.execution
    prefix = f"runs/{receipt.run_id}/native/"
    dependencies = {item.role: item for item in execution.dependencies}
    selection = dependencies["SFI"]
    if selection.redistributable:
        field = _native_field(read(prefix + selection.name), "VarIdentWr", "inconsistent SFI selection")
        expected = ",".join(receipt.readback.sfi_variables) + ","
        require(field == expected, "inconsistent SFI selection")
    saved = receipt.saved_model
    checks = {item.check: item.evidence_sha256 for item in receipt.findings}
    require(checks["saved_model"] == saved.saved_sha256, "saved model proof mismatch")
    offset = timezone.utc
    if checks["intervals"] == receipt.result_sha256:
        require(checks["dependencies"] == sha256(canonical_bytes(execution.dependencies)).hexdigest(),
                "dependency proof mismatch")
        _check_snapshot(read(native[saved.saved_sha256]), saved)
    else:
        require(checks["dependencies"] == fingerprint("native-inventory", execution.dependencies)
                and checks["intervals"] == fingerprint("native-intervals", receipt.result_sha256, receipt.readback)
                and saved.saved_sha256 == dependencies["variant"].sha256, "native receipt proof mismatch")
        site = dependencies["SIT"]
        if site.redistributable:
            offset = _site_offset(read(prefix + site.name))
    _check_intervals(read(native[receipt.result_sha256]), receipt, offset)


def _unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "duplicate commercial evidence field")
    return fields


def _asset_index(artifact, read):
    sources = {}
    native = {}
    terms = []
    for asset in artifact.assets:
        if asset.role == "native":
            identifier = asset.name.split("/", 2)[1]
            native.setdefault(identifier, {})[asset.sha256] = asset.name
        elif asset.role == "evidence":
            sources[asset.sha256] = asset.name
        elif asset.role == "settlement":
            content = read(asset.name)
            if not asset.name.lower().endswith(".json") and not content.lstrip().startswith(b"{"):
                continue
            document = json.loads(content, object_pairs_hook=_unique_fields)
            require(type(document) is dict and document.get("type") in ("TariffSchedule", "LoadSeries"),
                    "unknown commercial evidence")
            terms.append(document)
    _check_terms(artifact, terms)
    return sources, native


def _check_evidence(artifact, members):
    def read(name):
        return b"".join(_checked_chunks(*members[name]))

    sources, native = _asset_index(artifact, read)
    decision = artifact.adjudication
    receipts = [binding.receipt for binding in decision.receipts]
    if decision.plan.baseline:
        receipts.append(decision.plan.baseline)
    specs = {candidate.model.spec for candidate in decision.plan.candidates}
    specs.update(receipt.execution.model.spec for receipt in receipts)
    for spec in specs:
        _check_roof_claims(spec)
    for ledger in {spec.ledger for spec in specs}:
        for source in ledger.sources:
            name = sources[source.sha256]
            facts = [fact for fact in ledger.facts if fact.source_id == source.source_id
                     and fact.revision == source.revision]
            csv_source = name.lower().endswith(".csv")
            if csv_source or any(re.fullmatch(r"line:\d+", fact.locator) for fact in facts):
                _check_register(read(name), facts, csv_source=csv_source)
    for receipt in receipts:
        _check_run(receipt, native[receipt.run_id], read)


def _verify(members: dict[str, tuple[ZipInfo, memoryview]]) -> StudyArtifact:
    for name in (STUDY, "decision.json", "decision.md", "decision.csv", "package.json", "SHA256SUMS"):
        require(name in members and members[name][0].file_size, "missing or empty handover document: " + name)
    sealed = b"".join(_checked_chunks(*members[STUDY]))
    artifact = decode_record(sealed)
    require(type(artifact) is StudyArtifact, "expected sealed StudyArtifact")
    expected = documents(artifact)
    names = expected.keys() | {asset.name for asset in artifact.assets}
    require(members.keys() == names, "missing or unbound handover member")
    for name, content in expected.items():
        require(members[name][0].file_size == len(content), "handover projection mismatch: " + name)
        observed = sealed if name == STUDY else b"".join(_checked_chunks(*members[name]))
        require(observed == content, "handover projection mismatch: " + name)
    for asset in artifact.assets:
        digest = sha256()
        for chunk in _checked_chunks(*members[asset.name]):
            digest.update(chunk)
        require(digest.hexdigest() == asset.sha256, "changed handover asset")
    _check_conclusion(artifact.adjudication)
    _check_evidence(artifact, members)
    return artifact


def verify_archive(data: bytes) -> StudyArtifact:
    require(type(data) is bytes, "expected handover ZIP bytes")
    require(data[-22:-18] == b"PK\x05\x06" and data[-2:] == b"\0\0", "invalid handover ZIP ending")
    try:
        with ZipFile(BytesIO(data)) as archive:
            require(not archive.comment, "unbound ZIP comment")
            return _verify(_inventory(archive, data))
    except (BadZipFile, EOFError, OSError, RuntimeError, struct.error, zlib.error, csv.Error, TypeError,
            AttributeError, LookupError, OverflowError, UnicodeError) as error:
        raise ValueError("invalid handover ZIP or sealed study") from error
