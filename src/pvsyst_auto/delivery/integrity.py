"""Check canonical projections and their claims against the packaged evidence."""

from collections import defaultdict
import csv
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, localcontext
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

from .. import domain
from ..domain import LoadSeries, StudyArtifact, canonical_bytes, decode_value, fingerprint, require
from .archive import check_sizes
from .manifest import DESIGN, RUN, STUDY, asset_paths, check_names, documents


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


def _register_value(token, fact):
    kind = domain.FIELD_SPECS[fact.field].value_type
    if kind == "text":
        return token == fact.normalized
    if kind == "count":
        return re.fullmatch(r"-?(?:0|[1-9][0-9]*)", token) and int(token) == fact.normalized
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", token):
        return False
    try:
        return Decimal(token) == Decimal(str(fact.normalized))
    except InvalidOperation:
        return False


def _check_register(data, facts, *, csv_source):
    fields = ("id", "field", "value", "condition", "scope", "subject")
    first = BytesIO(data).readline().decode("utf-8-sig")
    if not set(fields).issubset(next(csv.reader([first]), [])):
        require(not csv_source or not any(re.fullmatch(r"line:\d+", fact.locator) for fact in facts),
                "missing register header")
        return
    rows = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    header = next(rows, [])
    require(sorted(header) == sorted(fields), "invalid evidence register")
    expected = {fact.locator: fact for fact in facts}
    require(len(expected) == len(facts), "ambiguous register citation")
    for line, row in enumerate(rows, 2):
        record = dict(zip(header, row, strict=True))
        fact = expected.pop(f"line:{line}", None)
        require(fact is not None and record["id"] == fact.fact_id and record["field"] == fact.field
                and record["condition"] == fact.condition and record["scope"] == fact.scope
                and record["subject"] == fact.applicability and _register_value(record["value"], fact),
                "source register contradicts sealed evidence")
    require(not expected, "missing register evidence")


def _check_sources(ledger, evidence, read, prefix="evidence/"):
    by_digest = defaultdict(list)
    for name, digest in evidence.items():
        by_digest[digest].append(name)
    documents = {(item.logical_id, item.revision) for item in ledger.documents}
    for source in ledger.sources:
        names = by_digest[source.sha256]
        require(names, "missing original evidence source")
        if (source.source_id, source.revision) in documents:
            name = f"{prefix}source/{source.source_id}"
            require(evidence.get(name) == source.sha256, "source document hash mismatch")
        else:
            name = next((item for item in names if item.lower().endswith(".csv")), names[0])
        facts = [fact for fact in ledger.facts if fact.source_id == source.source_id
                 and fact.revision == source.revision]
        csv_source = name.lower().endswith(".csv") or source.source_id.lower().endswith(".csv")
        if csv_source or any(re.fullmatch(r"line:\d+", fact.locator) for fact in facts):
            _check_register(read(name), facts, csv_source=csv_source)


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
    if series.variable == "SOC_End":
        require(series.unit == "frac" and unit in ("", "frac", "ratio", "-", "%"), "inconsistent native units")
        return 0.01 if unit == "%" else 1
    if unit == "kW" and series.unit == "kWh" and domain.VARIABLE_UNITS.get(series.variable) == "kWh":
        return cadence / 3600
    aliases = {"\u00b0C": "degC", "W/m\u00b2": "W/m2", "\u00b0": "deg"}
    require(aliases.get(unit, unit) == series.unit, "inconsistent native units")
    return 1


def _interval_sample(token, scale, variable):
    token = token.strip()
    require(re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", token),
            "invalid native interval sample")
    # Match native division exactly. Multiplying by 0.01 can round to a different float.
    value = float(token)
    value = value / 100.0 if variable == "SOC_End" and scale == 0.01 else value * scale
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
            require(_interval_sample(token, scale, channel.variable) == channel.samples[count],
                    "inconsistent interval sample")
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
        elif asset.role == "report" and asset.name.lower().endswith(".pdf"):
            require(read(asset.name).startswith(b"%PDF-"), "invalid PDF report")
        elif asset.role == "evidence":
            sources[asset.name] = asset.sha256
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
    baseline = decision.plan.baseline.execution.model.spec.ledger if decision.plan.baseline else None
    has_parent = any(name.startswith("evidence/parent/") for name in sources)
    ledgers = {spec.ledger for spec in specs}
    ledgers.add(decision.plan.policy.ledger)
    for ledger in ledgers:
        prefix = "evidence/parent/" if has_parent and ledger == baseline and ledger != decision.plan.policy.ledger else "evidence/"
        _check_sources(ledger, sources, read, prefix=prefix)
    for receipt in receipts:
        _check_run(receipt, native[receipt.run_id], read)


def _verify(members: dict[str, tuple[ZipInfo, memoryview]]) -> StudyArtifact:
    sealed = b"".join(_checked_chunks(*members[STUDY]))
    artifact = domain.decode_record(sealed)
    require(type(artifact) is StudyArtifact, "expected sealed StudyArtifact")
    paths = asset_paths(artifact)
    inputs = {name: b"".join(_checked_chunks(*members[name])) for name in (DESIGN, RUN) if name in paths}
    expected = documents(artifact, assets=inputs)
    require(members.keys() == expected.keys() | set(paths.values()), "missing or unbound handover member")
    for name, content in expected.items():
        require(members[name][0].file_size == len(content), "handover projection mismatch: " + name)
        observed = sealed if name == STUDY else b"".join(_checked_chunks(*members[name]))
        require(observed == content, "handover projection mismatch: " + name)
    logical = {name: members[path] for name, path in paths.items()}
    for asset in artifact.assets:
        digest = sha256()
        for chunk in _checked_chunks(*logical[asset.name]):
            digest.update(chunk)
        require(digest.hexdigest() == asset.sha256, "changed handover asset")
    _check_evidence(artifact, logical)
    return artifact


def verify_archive(data: bytes) -> StudyArtifact:
    """Validate inventory, canonical projections and physical readback without launching a simulator."""
    require(type(data) is bytes, "expected handover ZIP bytes")
    require(data[-22:-18] == b"PK\x05\x06" and data[-2:] == b"\0\0", "invalid handover ZIP ending")
    try:
        with ZipFile(BytesIO(data)) as archive:
            require(not archive.comment, "unbound ZIP comment")
            return _verify(_inventory(archive, data))
    except (BadZipFile, EOFError, OSError, RuntimeError, struct.error, zlib.error, csv.Error, TypeError,
            AttributeError, LookupError, OverflowError, UnicodeError) as error:
        raise ValueError("invalid handover ZIP or sealed study") from error
