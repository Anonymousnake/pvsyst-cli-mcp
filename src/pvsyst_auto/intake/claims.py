"""Strict bind.v1 and review.v1 decoding, independent of the transport framework."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
import json
import re

from .. import domain
from ..domain import require
from ..domain.values import Value, distinct, finite_number
from .anchors import partition, resolve_anchor


_SCALES = {
    "W": {"kW": "1000", "MW": "1000000"},
    "kW": {"W": "0.001", "MW": "1000"},
    "m": {"mm": "0.001", "cm": "0.01"},
    "A": {"mA": "0.001", "kA": "1000"},
    "V": {"mV": "0.001", "kV": "1000"},
    "fraction": {"%": "0.01"},
}
_GRID = ("approved_capacity", "export_limit", "controller_limit")
_SPECIAL = frozenset(("authorization", "candidate", "start_limit", "reference_candidate", "objective",
                      "absolute_tolerance", "relative_tolerance", "zero_loss_comparison_basis", "tariff", *_GRID))
_NUMBER = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_AMOUNT = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


@dataclass(frozen=True, slots=True)
class BoundClaim(Value):
    """Preserve provenance even for quantities whose domain type has no citation fields."""

    claim_id: str
    instrument_id: str
    anchors: tuple[domain.Anchor, ...]
    body: domain.GrantClaim | domain.RestrictionClaim | domain.OptionDeltaSpec | domain.TariffBand | domain.CandidateFact
    option: str | None
    supersedes: str | None
    grid: domain.GridLimit | None = None
    uses: tuple[domain.Use, ...] = ()
    context: domain.FactContext | None = None

    def _check(self):
        distinct(self.anchors, "claim anchors")
        distinct(self.uses, "uses", required=False)


def _object(item, required, optional=""):
    mandatory = set(required.split())
    require(isinstance(item, Mapping) and mandatory <= item.keys() <= mandatory | set(optional.split()),
            "missing or unexpected submission field")
    for key, value in item.items():
        require(value is not None, "null submission field")
        if type(value) is str:
            require(value.strip(), "blank field")
            if key not in ("reason", "value", "before_value", "after_value"):
                require(all(c >= " " and c != "\x7f" for c in value), "invalid reference")
    return item


def _sequence(items, *, empty=False):
    require(type(items) in (list, tuple) and (empty or items), "expected array")
    return tuple(items)


def _refs(items):
    values = _sequence(items)
    require(all(type(v) is str and v.strip() and v.isprintable() for v in values), "expected references")
    distinct(values, "references")
    return values


def _anchors(at, inspection):
    return tuple(resolve_anchor(spec, inspection.blocks, inspection.block_texts) for spec in _sequence(at))


def _instrument(item, inspection):
    _object(item, "id role issuer revision state signed at", "issued_date valid_until")
    return domain.Instrument(item["id"], inspection.scope, item["role"], item["issuer"], item["revision"],
                             item["state"], item["signed"], _anchors(item["at"], inspection),
                             item.get("issued_date"), item.get("valid_until"))


def _decimal(value, *, amount=False):
    if type(value) is str:
        pattern = _AMOUNT if amount else _NUMBER
        require(len(value) <= 64 and pattern.fullmatch(value), "invalid decimal")
    else:
        finite_number(value)
    number = Decimal(str(value))
    require(not amount or number >= 0, "negative amount")
    return number


def _finite(value):
    number = finite_number(float(value))
    require(number or not value, "underflow")
    require(Decimal(str(number)) == value, "lossy decimal")
    return number


_GEOMETRY_FLOATS = ("tilt_deg", "azimuth_deg", "width_m", "depth_m", "elevation_m", "pitch_m",
                    "module_width_m", "module_length_m", "wiring_loss", "mismatch")
_GEOMETRY_INTS = ("columns", "rows")
_GEOMETRY_KEYS = frozenset(("family", *_GEOMETRY_FLOATS, *_GEOMETRY_INTS))


def binding_hint(field: str) -> str:
    """Describe the registered context for both preflight and rejected bindings."""
    spec = domain.FIELD_SPECS[field]
    return (f'{field} (role={spec.authority}, scope={"/".join(spec.scopes)}, '
            f'condition={"/".join(spec.conditions)}, unit="{spec.unit}")')


def _canonical_geometry(raw):
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ValueError("invalid geometry JSON: provide an object with family, tilt_deg, azimuth_deg, width_m, "
                         "depth_m, elevation_m, pitch_m, module_width_m, module_length_m, columns, rows, "
                         "wiring_loss, mismatch") from error
    require(type(data) is dict, "invalid geometry JSON: expected object")
    if "type" in data:
        require(data["type"] == "Field", "invalid geometry record tag")
    keys = set(data) - {"type"}
    require(keys == _GEOMETRY_KEYS,
            f"invalid geometry fields: missing={sorted(_GEOMETRY_KEYS - keys)}, extra={sorted(keys - _GEOMETRY_KEYS)}")
    family = data["family"]
    require(family in ("fixed_ground", "ci_roof"), "invalid geometry family")
    out = {"type": "Field", "family": family}
    for key in _GEOMETRY_INTS:
        require(type(data[key]) is int and data[key] > 0, f"invalid geometry {key}")
        out[key] = data[key]
    for key in _GEOMETRY_FLOATS:
        out[key] = finite_number(data[key])
    require(0 <= out["tilt_deg"] < 90 and -180 < out["azimuth_deg"] <= 180, "invalid geometry orientation")
    require(out["elevation_m"] >= 0 and out["pitch_m"] >= 0, "invalid geometry elevation or pitch")
    require(0 <= out["wiring_loss"] <= 1 and 0 <= out["mismatch"] <= 1, "invalid geometry loss fraction")
    require(min(out["width_m"], out["depth_m"], out["module_width_m"], out["module_length_m"]) > 0,
            "invalid geometry extent")
    return json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical_origin(raw):
    try:
        point = json.loads(raw)
    except ValueError as error:
        raise ValueError("invalid plane_origin JSON: expected [x, y] in metres") from error
    require(type(point) is list and len(point) == 2, "invalid plane_origin JSON: expected [x, y] in metres")
    return json.dumps([finite_number(point[0]), finite_number(point[1])], separators=(",", ":"), allow_nan=False)


def _canonical_footprint(raw):
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ValueError("invalid roof_footprint JSON: expected object with unit('m'), boundary, cutouts") from error
    allowed = {"unit", "boundary", "cutouts", "setback_m", "cutout_clearance_m"}
    require(type(data) is dict and "boundary" in data and set(data) <= allowed,
            "invalid roof_footprint payload: expected unit, boundary, cutouts, setback_m, cutout_clearance_m")
    require(data.get("unit", "m") == "m", "roof_footprint requires unit='m'")
    def _poly(pts):
        require(type(pts) is list and len(pts) >= 3, "invalid roof polygon")
        return [[finite_number(p[0]), finite_number(p[1])] for p in pts
                if type(p) is list and len(p) == 2]
    boundary = _poly(data["boundary"])
    require(len(boundary) == len(data["boundary"]), "invalid roof boundary points")
    cutouts_raw = data.get("cutouts", [])
    require(type(cutouts_raw) is list, "invalid roof cutouts")
    cutouts = []
    for hole in cutouts_raw:
        pts = _poly(hole)
        require(len(pts) == len(hole), "invalid roof cutout points")
        cutouts.append(pts)
    setback = finite_number(data.get("setback_m", 0.0))
    clearance = finite_number(data.get("cutout_clearance_m", 0.0))
    require(setback >= 0 and clearance >= 0, "negative roof setback or clearance")
    out = {"unit": "m", "boundary": boundary, "cutouts": cutouts,
           "setback_m": setback, "cutout_clearance_m": clearance}
    return json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def scalar(field, value, unit=None):
    require(type(field) is str and field in domain.FIELD_SPECS, "unknown field")
    spec = domain.FIELD_SPECS[field]
    supplied = spec.unit if unit is None else unit
    if type(supplied) is not str:
        raise ValueError(f"invalid unit. Check {binding_hint(field)}.")
    factor = "1" if supplied == spec.unit else _SCALES.get(spec.unit, {}).get(supplied)
    if factor is None:
        raise ValueError(f"incompatible_units for {field}: got {supplied!r}, expected {spec.unit!r}. "
                         f"Check {binding_hint(field)}.")
    if spec.value_type == "text":
        require(type(value) is str, "expected text datum")
        if spec.unit == "date":
            require(date.fromisoformat(value).isoformat() == value, "invalid ISO date")
        if field == "calendar":
            require(value in ("standard", "gregorian", "no_leap"), "invalid calendar")
        if field == "geometry":
            return _canonical_geometry(value)
        if field == "plane_origin":
            return _canonical_origin(value)
        if field == "roof_footprint":
            return _canonical_footprint(value)
        return value
    with localcontext(Context(prec=96)):
        normalized = _decimal(value, amount=field in _GRID) * Decimal(factor)
    if spec.value_type == "count":
        require(normalized == normalized.to_integral_value(), "fractional count")
        if field == "cadence_seconds":
            require(normalized in (300, 600, 900, 1800, 3600), "invalid cadence")
        return int(normalized)
    return _finite(normalized)


def _socket(item):
    _object(item, "inverter mppt terminal")
    return domain.Socket(item["inverter"], item["mppt"], item["terminal"])


def _operation(item, registers):
    _object(item, "op target", "field before_value after_value unit source_socket destination_socket "
            "component_model component_sha256 register_source_id")
    data = dict(item)
    for key in ("source_socket", "destination_socket"):
        if key in data:
            data[key] = _socket(data[key])
    if data["op"] in ("adjust", "resize"):
        for key in ("before_value", "after_value"):
            if key in data:
                data[key] = _finite(_decimal(data[key]))
    if data["op"] == "set" and type(data.get("after_value")) is bool:
        # DeltaOp's scalar vocabulary stores boolean literals as canonical JSON text.
        data["after_value"] = json.dumps(data["after_value"])
    op = domain.DeltaOp(**data)
    if op.op == "register":
        require(op.register_source_id in registers, "invalid_delta: unknown register")
    return op


def _grant(item, body, inspection, anchors):
    _object(body, "kind purpose disposition uses", "start_limit candidates reference_candidate objective loss_channel "
            "absolute_tolerance relative_tolerance zero_loss_basis")
    uses = _refs(body["uses"])
    options = {k: value for k, value in body.items() if k not in ("kind", "purpose", "disposition", "uses")}
    if "candidates" in options:
        options["candidates"] = _refs(options["candidates"])
    granted = uses if body["disposition"] == "grant" else ()
    return domain.GrantClaim(item["id"], item["instrument"], inspection.scope, body["purpose"], body["disposition"],
                             granted, anchors, supersedes=item.get("supersedes"), **options)


def _restriction(item, body, anchors):
    _object(body, "kind subject scope code prohibited_uses", "locked_field")
    return domain.RestrictionClaim(item["id"], item["instrument"], body["subject"], body["scope"], body["code"],
                                   _sequence(body["prohibited_uses"], empty=True), anchors, item.get("option"),
                                   body.get("locked_field"), item.get("supersedes"))


def _delta(item, body, anchors, inspection):
    _object(body, "kind base_type base_ref operations", "locked_fields")
    registers = {part.document.logical_id for part in inspection.decoded if part.register}
    operations = tuple(_operation(op, registers) for op in _sequence(body["operations"]))
    locked = _refs(body["locked_fields"]) if "locked_fields" in body else ()
    require("option" in item, "invalid_delta: missing option")
    return domain.OptionDeltaSpec(item["id"], item["option"], item["instrument"], body["base_type"],
                                  body["base_ref"], operations, locked, anchors)


def _band(body):
    _object(body, "kind account direction currency rate", "months start_minute end_minute day_type")
    values = dict(body)
    del values["kind"]
    if "months" in values:
        values["months"] = _sequence(values["months"])
    values["rate"] = _finite(_decimal(values["rate"], amount=True))
    return domain.TariffBand(**values)


def _fact(inspection, item, anchors, value, condition, scope, subject, column):
    body = item["body"]
    field = body["field"]
    block = inspection.blocks[anchors[0].block_id - 1]
    locator = f"{block.locator} @ {anchors[0].start_utf8}-{anchors[0].end_utf8}"
    values = (locator, block.source_id, block.revision, field, str(body["value"]), value,
              domain.FIELD_SPECS[field].unit, column, condition, subject, scope)
    identity = domain.fingerprint("bound-fact", inspection.bundle_id, item["id"], item["instrument"], anchors,
                                  item.get("option"), body.get("subject"), body.get("unit"), values)
    try:
        return domain.CandidateFact(identity, *values)
    except ValueError as error:
        raise ValueError(f"{error}. Check {binding_hint(field)}.") from error


def _grid(inspection, item, body, anchors):
    _object(body, "kind field meter direction value unit", "start_date end_date")
    field = body["field"]
    require(field in _GRID, "invalid grid field")
    meter = domain.MeterScope(body["meter"], body.get("start_date"), body.get("end_date"), body["direction"])
    value = scalar(field, body["value"], body["unit"])
    # CandidateFact's meter: projection supports export only. Keep the full typed direction on GridLimit.
    prefix = "meter:" if meter.direction == "export" else "import-meter:"
    axis = prefix + json.dumps([meter.meter_id, meter.start_date, meter.end_date, meter.direction],
                               ensure_ascii=False, separators=(",", ":"))
    condition = "installed" if field == "controller_limit" else "approved"
    fact = _fact(inspection, item, anchors, value, condition, "project", inspection.scope, axis)
    return fact, domain.GridLimit(inspection.scope, fact.fact_id, field, meter, value)


def _datum(inspection, item, body, anchors):
    _object(body, "kind field subject scope condition value", "unit account period")
    field = body["field"]
    value = scalar(field, body["value"], body.get("unit"))
    require(field not in _SPECIAL, "use a typed claim for this quantity")
    require(("account" in body) == ("period" in body), "incomplete settlement axes")
    require(type(body["subject"]) is str, "invalid subject")
    scope = body["scope"]
    subject = inspection.scope if scope in ("project", "commercial") else body["subject"]
    column = "project" if scope == "commercial" and body["subject"] == inspection.scope else (
        body["subject"] if scope == "commercial" else field)
    settlement = None
    if "option" in item:
        column = "candidate=" + item["option"]
    if "account" in body:
        settlement = domain.SettlementScope(body["account"], body["period"])
        require(scope == "commercial" and not any(c in settlement.account + settlement.period for c in "|;,"),
                "invalid settlement context")
        column = f"account={settlement.account}|period={settlement.period}"
    elif field in ("settlement_boundary", "settlement_deduction"):
        raise ValueError("missing settlement context")
    context = domain.FactContext(inspection.scope, scope, body["subject"], body["condition"], item.get("option"),
                                 settlement=settlement)
    return _fact(inspection, item, anchors, value, body["condition"], scope, subject, column), context


def _claim(item, inspection, instruments):
    _object(item, "id instrument at body", "option supersedes")
    require(type(item["instrument"]) is str and item["instrument"] in instruments, "unknown instrument")
    require("option" not in item or type(item["option"]) is str, "invalid option")
    anchors = _anchors(item["at"], inspection)
    body = item["body"]
    require(isinstance(body, Mapping), "invalid claim body")
    grid = context = None
    uses = ()
    match body.get("kind"):
        case "grant":
            result = _grant(item, body, inspection, anchors)
            uses = tuple(body["uses"])
        case "restrict":
            result = _restriction(item, body, anchors)
        case "delta":
            result = _delta(item, body, anchors, inspection)
        case "band":
            result = _band(body)
        case "grid":
            result, grid = _grid(inspection, item, body, anchors)
            context = domain.FactContext(inspection.scope, "project", body["meter"], result.condition,
                                         item.get("option"), meter=grid.meter)
        case "datum":
            result, context = _datum(inspection, item, body, anchors)
        case _:
            raise ValueError("unknown claim kind")
    return BoundClaim(item["id"], item["instrument"], anchors, result, item.get("option"),
                      item.get("supersedes"), grid, uses, context)


def _claims(items, inspection, instruments, *, independent=False):
    ids = {instrument.instrument_id for instrument in instruments}
    claims = tuple(_claim(item, inspection, ids) for item in _sequence(items, empty=True))
    distinct((claim.claim_id for claim in claims), "claim ID", required=False)
    grants = [c.body for c in claims if isinstance(c.body, domain.GrantClaim)]
    candidates = {candidate for grant in grants for candidate in grant.candidates}
    if independent:
        candidates.update(candidate for grant in inspection.grants for candidate in grant.candidates)
    _validate_options(claims, candidates)
    return claims


def _validate_options(claims, candidates):
    for claim in claims:
        body = claim.body
        if claim.option is not None:
            require(claim.option in candidates, "unknown candidate")
        if isinstance(body, domain.OptionDeltaSpec) and body.base_type == "option":
            require(body.base_ref in candidates, "unknown base option")
        if isinstance(body, domain.GrantClaim) and body.reference_candidate:
            require(body.reference_candidate in candidates, "unknown reference candidate")


def _remaining(items, inspection):
    for item in _sequence(items, empty=True):
        _object(item, "at state reason")
        require(item["state"] in ("background", "unresolved"), "unknown disposition")
        for anchor in _anchors(item["at"], inspection):
            yield domain.BlockDisposition(anchor.block_id, item["state"], anchor.start_utf8, anchor.end_utf8,
                                          (), item["reason"])


def _protect_restrictions(inspection, instruments, current):
    # A corrected submission replaces the interpretation but cannot silently delete a prohibition.
    records = {claim.claim_id: claim for claim in current}
    original = {i.instrument_id: i for i in inspection.instruments}
    issuers = {i.instrument_id: i for i in instruments}
    for claim in inspection.bound_claims:
        if isinstance(claim.body, domain.RestrictionClaim) or (
                isinstance(claim.body, domain.GrantClaim) and claim.body.disposition != "grant"):
            require(records.get(claim.claim_id) == claim and
                    issuers.get(claim.instrument_id) == original[claim.instrument_id],
                    "supersession_invalid: retain prior restriction and authority")


def decode_bind(inspection, submission):
    _object(submission, "version instruments claims remaining", "corrects")
    require(submission["version"] == "bind.v1", "wrong submission version")
    if inspection.submission_records or "corrects" in submission:
        require(submission.get("corrects") == inspection.evidence_id, "stale correction")
    instruments = tuple(_instrument(item, inspection) for item in _sequence(submission["instruments"], empty=True))
    distinct((i.instrument_id for i in instruments), "instrument ID", required=False)
    claims = _claims(submission["claims"], inspection, instruments)
    _protect_restrictions(inspection, instruments, claims)
    machine = {item.document.logical_id for item in inspection.decoded if item.machine}
    dispositions = partition(inspection.blocks, inspection.block_texts, machine, claims,
                             _remaining(submission["remaining"], inspection))
    return instruments, claims, dispositions


def decode_review(inspection, item, *, trusted, reviewer_id):
    _object(item, "version target_sha256 uses method verdict proof_ref", "findings independent_claims")
    require(item["version"] == "review.v1", "wrong review version")
    target = inspection.bundle_id, inspection.claim_set_sha256, inspection.disposition_sha256
    require(item["target_sha256"] == domain.fingerprint("review-target", *target), "wrong review target")
    independent = None
    if "independent_claims" in item:
        independent = _claims(item["independent_claims"], inspection, inspection.instruments, independent=True)
    terms = (_refs(item["uses"]), reviewer_id, item["method"], item["verdict"], trusted, item["proof_ref"],
             tuple(_sequence(item.get("findings", ()), empty=True)))
    identity = domain.fingerprint("review", *target, *terms, independent)
    return domain.ReviewAttestation(identity, *target, *terms), independent
