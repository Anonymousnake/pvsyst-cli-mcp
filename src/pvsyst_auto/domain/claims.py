"""Typed source evidence, authorization, proposed changes and review results."""

from dataclasses import dataclass, fields
from datetime import date
from types import MappingProxyType
from typing import Literal

from .values import Digest, Purpose, Scope, Use, Value, distinct, logical_name_key, require


AssuranceLevel = Literal["machine_structured", "independently_reviewed", "operator_interpreted"]
IntakeState = Literal["ready", "needs_binding", "blocked"]
InstrumentRole = Literal["owner", "grid", "surveyor", "manufacturer", "installer", "commercial", "reviewer"]
InstrumentState = Literal["issued", "draft", "unsigned", "revoked", "expired", "superseded", "disputed"]
ClaimDisposition = Literal["grant", "deny", "conditional", "unknown"]
BlockDispositionKind = Literal["claimed", "background", "unresolved", "machine_decoded"]
ReviewMethod = Literal["engineer", "independent_agent", "external_attestation"]
ReviewVerdict = Literal["agree", "dispute", "incomplete"]
VerifyState = Literal["passed", "failed", "not_checked", "not_requested", "unreviewed", "unavailable"]
DeltaOpKind = Literal[
    "keep", "set", "adjust", "replace", "add", "transfer", "disconnect", "resize", "register", "lock",
]
DiagnosticCode = Literal[
    "incompatible_units", "extraction_gap", "missing_text_layer", "unsupported_format", "commercial_gap",
    "grid_authority", "safety", "scope_mismatch", "anchor_invalid", "coverage_incomplete",
    "supersession_invalid", "review_dispute", "review_untrusted", "unsigned_instrument",
    "prohibited_action", "duplicate_claim", "invalid_delta",
]


def _period(start: str | None, end: str | None) -> None:
    for bound in (start, end):
        if bound is not None:
            require(date.fromisoformat(bound).isoformat() == bound, "expected ISO calendar date")
    require(start is None or end is None or start <= end, "reversed effective period")


def _span(block_id: int, start: int, end: int) -> None:
    require(block_id >= 1 and 0 <= start < end, "invalid block or UTF-8 span")


@dataclass(frozen=True, slots=True)
class SourceDocument(Value):
    logical_id: str
    display_name: str
    kind: str
    revision: str
    sha256: Digest
    media_type: str

    def _check(self):
        key = self.logical_id
        require(key.isascii() and len(key) <= 91 and key[0].isalnum()
                and all(c.isalnum() or c in "_.-" for c in key), "invalid logical ID")
        logical_name_key(self.display_name)


@dataclass(frozen=True, slots=True)
class ExtractionGap(Value):
    source_id: str
    code: str
    locator: str
    detail: str
    blocks_launch: bool = True


@dataclass(frozen=True, slots=True)
class SourceBlock(Value):
    block_id: int
    source_id: str
    revision: str
    view_sha256: Digest
    locator: str
    start_utf8: int
    end_utf8: int
    content_sha256: Digest

    def _check(self):
        _span(self.block_id, self.start_utf8, self.end_utf8)


@dataclass(frozen=True, slots=True)
class Anchor(Value):
    block_id: int
    source_id: str
    start_utf8: int
    end_utf8: int
    quote_sha256: Digest
    whole_block: bool

    def _check(self):
        _span(self.block_id, self.start_utf8, self.end_utf8)


@dataclass(frozen=True, slots=True)
class BlockDisposition(Value):
    block_id: int
    kind: BlockDispositionKind
    start_utf8: int
    end_utf8: int
    ref_ids: tuple[str, ...]
    reason: str | None = None

    def _check(self):
        _span(self.block_id, self.start_utf8, self.end_utf8)
        distinct(self.ref_ids, "disposition references", required=self.kind == "claimed")


@dataclass(frozen=True, slots=True)
class MeterScope(Value):
    meter_id: str
    start_date: str | None
    end_date: str | None
    direction: Literal["export", "import"] = "export"

    def _check(self):
        require(self.meter_id == self.meter_id.strip(), "ambiguous meter ID")
        _period(self.start_date, self.end_date)


@dataclass(frozen=True, slots=True)
class SettlementScope(Value):
    account: str
    period: str


@dataclass(frozen=True, slots=True)
class TariffBand(Value):
    account: str
    direction: Literal["import", "export"]
    currency: str
    rate: float
    months: tuple[int, ...] = ()
    start_minute: int = 0
    end_minute: int = 1440
    day_type: Literal["all", "weekday", "weekend"] = "all"

    def _check(self):
        require(0 <= self.start_minute < self.end_minute <= 1440, "invalid tariff interval")
        require(self.rate >= 0, "negative tariff")
        require(len(self.currency) == 3 and all("A" <= c <= "Z" for c in self.currency),
                "expected three-letter currency")
        distinct(self.months, "tariff months", required=False)
        require(all(1 <= month <= 12 for month in self.months), "invalid month")


@dataclass(frozen=True, slots=True)
class Socket(Value):
    inverter_id: str
    mppt: int
    terminal: str

    def _check(self):
        require(self.mppt >= 1, "invalid MPPT")


@dataclass(frozen=True, slots=True)
class FactContext(Value):
    project_id: str
    scope: Scope
    subject: str
    condition: str
    candidate_id: str | None = None
    equipment_model: str | None = None
    meter: MeterScope | None = None
    settlement: SettlementScope | None = None


@dataclass(frozen=True, slots=True)
class Instrument(Value):
    instrument_id: str
    project_id: str
    role: InstrumentRole
    issuer: str
    revision: str
    state: InstrumentState
    signed: bool
    anchors: tuple[Anchor, ...]
    issued_date: str | None = None
    valid_until: str | None = None

    def _check(self):
        distinct(self.anchors, "instrument anchors")
        _period(self.issued_date, self.valid_until)
        require(self.state != "unsigned" or not self.signed, "unsigned instrument marked signed")


@dataclass(frozen=True, slots=True)
class GrantClaim(Value):
    claim_id: str
    instrument_id: str
    project_id: str
    purpose: Purpose
    disposition: ClaimDisposition
    granted_uses: tuple[Use, ...]
    anchors: tuple[Anchor, ...]
    start_limit: int | None = None
    candidates: tuple[str, ...] = ()
    reference_candidate: str | None = None
    objective: Literal["E_Grid", "year1_revenue", "incremental_npv"] | None = None
    loss_channel: Literal["IL_Imax", "IL_Pmax"] | None = None
    absolute_tolerance: float | None = None
    relative_tolerance: float | None = None
    zero_loss_basis: str | None = None
    supersedes: str | None = None

    def _check(self):
        distinct(self.anchors, "grant anchors")
        distinct(self.granted_uses, "granted uses", required=self.disposition == "grant")
        require(self.disposition == "grant" or not self.granted_uses, "non-grant confers uses")
        distinct(self.candidates, "grant candidates", required=False)
        if self.reference_candidate is not None and self.candidates:
            require(self.reference_candidate in self.candidates, "unknown reference candidate")
        require(self.start_limit is None or self.start_limit >= 0, "negative start limit")
        require(self.absolute_tolerance is None or self.absolute_tolerance >= 0, "negative tolerance")
        require(self.relative_tolerance is None or 0 <= self.relative_tolerance <= 1, "invalid fraction")
        require(self.supersedes != self.claim_id, "self supersession")


@dataclass(frozen=True, slots=True)
class RestrictionClaim(Value):
    claim_id: str
    instrument_id: str
    subject: str
    scope: Scope
    code: str
    prohibited_uses: tuple[Use, ...]
    anchors: tuple[Anchor, ...]
    candidate_id: str | None = None
    locked_field: str | None = None
    supersedes: str | None = None

    def _check(self):
        distinct(self.anchors, "restriction anchors")
        distinct(self.prohibited_uses, "prohibited uses", required=self.locked_field is None)
        require(self.supersedes != self.claim_id, "self supersession")


# Each entry names the required operands and the only optional operands.
_OPERANDS = MappingProxyType({
    "keep": ((), ()),
    "set": (("field", "after_value"), ("unit",)),
    "adjust": (("field", "before_value", "after_value", "unit"), ()),
    "replace": (("component_model",), ("component_sha256",)),
    "add": (("component_model",), ("component_sha256",)),
    "transfer": (("source_socket", "destination_socket"), ()),
    "disconnect": ((), ("source_socket",)),
    "resize": (("field", "before_value", "after_value", "unit"), ()),
    "register": (("register_source_id",), ()),
    "lock": (("field",), ()),
})


@dataclass(frozen=True, slots=True)
class DeltaOp(Value):
    op: DeltaOpKind
    target: str
    field: str | None = None
    before_value: str | int | float | None = None
    after_value: str | int | float | None = None
    unit: str | None = None
    source_socket: Socket | None = None
    destination_socket: Socket | None = None
    component_model: str | None = None
    component_sha256: Digest | None = None
    register_source_id: str | None = None

    def _check(self):
        required, optional = _OPERANDS[self.op]
        present = {f.name for f in fields(self) if getattr(self, f.name) is not None} - {"op", "target"}
        require(set(required) <= present <= set(required + optional), f"invalid_delta operands for {self.op}")
        if self.op in ("adjust", "resize"):
            require(all(type(v) in (int, float) for v in (self.before_value, self.after_value)),
                    "numeric values required")
            require(self.before_value != self.after_value, "unchanged delta")
        if self.op == "resize":
            require(min(self.before_value, self.after_value) > 0, "nonpositive size")
        if self.op == "transfer":
            require(self.source_socket != self.destination_socket, "unchanged socket")


@dataclass(frozen=True, slots=True)
class OptionDeltaSpec(Value):
    delta_id: str
    candidate_id: str
    authority_id: str
    base_type: Literal["run", "option", "survey"]
    base_ref: str
    operations: tuple[DeltaOp, ...]
    locked_fields: tuple[str, ...]
    anchors: tuple[Anchor, ...]

    def _check(self):
        distinct(self.anchors, "delta anchors")
        distinct(self.operations, "delta operations")
        distinct(self.locked_fields, "locked fields", required=False)
        require(self.base_type != "option" or self.base_ref != self.candidate_id, "self-referential option")
        locked = set(self.locked_fields) | {item.field for item in self.operations if item.op == "lock"}
        require(all(item.field not in locked for item in self.operations if item.op != "lock"),
                "change to locked field")


@dataclass(frozen=True, slots=True)
class ReviewAttestation(Value):
    """The host assigns trust after independently verifying the proof and reviewer."""

    review_id: str
    bundle_id: Digest
    claim_set_sha256: Digest
    disposition_sha256: Digest
    reviewed_uses: tuple[Use, ...]
    reviewer_id: str
    method: ReviewMethod
    verdict: ReviewVerdict
    trusted: bool
    proof_ref: str
    findings: tuple[str, ...] = ()

    def _check(self):
        distinct(self.reviewed_uses, "reviewed uses")
        distinct(self.findings, "review findings", required=False)

    def _check_wire(self, authenticated: tuple[Value, ...]) -> None:
        require(not self.trusted or self in authenticated, "review_untrusted")


@dataclass(frozen=True, slots=True)
class TypedDiagnostic(Value):
    code: DiagnosticCode
    subject: str
    scope: Scope
    source_ids: tuple[str, ...]
    detail: str
    prohibited_uses: tuple[Use, ...] = ()

    def _check(self):
        distinct(self.source_ids, "diagnostic sources", required=False)
        distinct(self.prohibited_uses, "prohibited uses", required=False)


@dataclass(frozen=True, slots=True)
class VerificationDimensions(Value):
    archive_integrity: VerifyState
    source_anchors: VerifyState
    machine_reconstruction: VerifyState
    documentary_review: VerifyState
    engineering_recomputation: VerifyState
    native_replay: VerifyState
