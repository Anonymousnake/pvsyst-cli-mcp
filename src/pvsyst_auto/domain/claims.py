"""Source identity, measured context, diagnostics and physical terminals."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from .values import Digest, Scope, Use, Value, distinct, logical_name_key, require


IntakeState = Literal["ready", "blocked"]
VerifyState = Literal["passed", "failed", "not_checked", "not_requested", "unavailable"]
DiagnosticCode = Literal[
    "incompatible_units", "extraction_gap", "missing_text_layer", "unsupported_format", "commercial_gap",
    "grid_conflict", "safety", "scope_mismatch", "installed_contradiction", "commercial_dispute",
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
    machine_reconstruction: VerifyState
    engineering_recomputation: VerifyState
    native_replay: VerifyState
