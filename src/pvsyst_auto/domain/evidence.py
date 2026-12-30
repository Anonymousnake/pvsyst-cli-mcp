"""Cited observations, field semantics and auditable resolution history."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
import json
from operator import attrgetter
from pathlib import PureWindowsPath
import re
from types import MappingProxyType
from typing import Literal

from .claims import (
    AssuranceLevel, BlockDisposition, ExtractionGap, GrantClaim, Instrument, MeterScope,
    OptionDeltaSpec, RestrictionClaim, ReviewAttestation, SourceBlock, SourceDocument, TariffBand,
    TypedDiagnostic,
)
from .values import (
    Digest, HoldSet, Purpose, Scope, Use, Value, Version, distinct, finite_number, fingerprint,
    logical_name_key, require,
)


Condition = Literal[
    "declared", "installed", "energized", "disconnected", "locked_open", "STC", "operating",
    "approved", "study_only",
]
Authority = Literal["manufacturer", "owner", "grid", "installer", "surveyor", "commercial"]
ConflictCode = Literal[
    "selectable", "equivalent", "missing_identity", "missing_coverage", "incompatible_units",
    "safety", "grid_authority", "installed_contradiction", "commercial_dispute", "mandatory_readback",
]


@dataclass(frozen=True, slots=True)
class FieldSpec(Value):
    key: str
    value_type: Literal["text", "count", "number"]
    unit: str
    minimum: float | None
    maximum: float | None
    aliases: tuple[str, ...]
    scopes: tuple[Scope, ...]
    conditions: tuple[Condition, ...]
    tolerance: float
    authority: Authority
    conflict_policy: Literal["strict", "selectable"] = "strict"

    def _check(self):
        distinct((self.key, *self.aliases), "field aliases")
        distinct(self.scopes, "scopes")
        distinct(self.conditions, "conditions")
        require(self.tolerance >= 0, "negative tolerance")
        if self.minimum is not None and self.maximum is not None:
            require(self.maximum >= self.minimum, "reversed bounds")

    def validate(self, fact):
        require(fact.unit == self.unit, "incompatible_units")
        require(fact.scope in self.scopes and fact.condition in self.conditions,
                f"wrong field context for {self.key}: expected scope in {self.scopes} and condition in {self.conditions}")
        allowed = {"text": (str,), "count": (int,), "number": (float, int)}
        require(type(fact.normalized) in allowed[self.value_type], "incorrect field type")
        if self.minimum is not None:
            require(fact.normalized >= self.minimum, "below field minimum")
        if self.maximum is not None:
            require(fact.normalized <= self.maximum, "above field maximum")


def _study_fields():
    project = ("project",)
    commercial = ("commercial",)
    declared = ("declared",)
    approved = ("approved",)
    return (
        FieldSpec("candidate", "text", "id", None, None, (), project, approved, 0, "owner"),
        FieldSpec("start_limit", "count", "count", 0, None, (), project, approved, 0, "owner"),
        FieldSpec("objective", "text", "id", None, None, (), project, approved, 0, "owner"),
        FieldSpec("reference_candidate", "text", "id", None, None, (), project, approved, 0, "owner"),
        FieldSpec("absolute_tolerance", "number", "objective", 0, None, (), project, approved, 0, "owner"),
        FieldSpec("relative_tolerance", "number", "fraction", 0, 1, (), project, approved, 0, "owner"),
        FieldSpec("plane_origin", "text", "m", None, None, (), ("plane",),
                  ("declared", "installed"), 0, "surveyor"),
        FieldSpec("capital_cost", "number", "currency", 0, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("incremental_cost", "number", "currency", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("annual_opex", "number", "currency/year", 0, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("incremental_opex", "number", "currency/year", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("quote_id", "text", "id", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("effective_date", "text", "date", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("currency", "text", "ISO4217", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("offer_status", "text", "state", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("issue_date", "text", "date", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("valid_until", "text", "date", None, None, (), commercial, declared, 0, "commercial"),
        FieldSpec("valuation_date", "text", "date", None, None, (), commercial, declared, 0, "owner"),
        FieldSpec("discount_rate", "number", "fraction", 0, None, (), commercial, declared, 0, "owner"),
        FieldSpec("study_years", "count", "year", 1, 100, (), commercial, declared, 0, "owner"),
        FieldSpec("degradation", "number", "fraction", 0, 1, (), commercial, declared, 0, "commercial"),
        FieldSpec("tariff_escalation", "number", "fraction", -1, None, (), commercial, declared, 0, "owner"),
        FieldSpec("opex_escalation", "number", "fraction", -1, None, (), commercial, declared, 0, "owner"),
        FieldSpec("controller_limit", "number", "kW", 0, None, (), project, ("installed",), 0, "installer"),
    )


def _certificate_fields():
    declared = ("declared",)
    inverter = ("inverter",)
    return (
        FieldSpec("terminal_current", "number", "A", 0, None, (), inverter, declared, 0, "manufacturer"),
        FieldSpec("terminal_short_circuit", "number", "A", 0, None, (), inverter, declared, 0, "manufacturer"),
        FieldSpec("mppt_min_voltage", "number", "V", 0, None, (), inverter, declared, 0, "manufacturer"),
        FieldSpec("mppt_max_voltage", "number", "V", 0, None, (), inverter, declared, 0, "manufacturer"),
        FieldSpec("absolute_voltage", "number", "V", 0, None, (), inverter, declared, 0, "manufacturer"),
        FieldSpec("cell_min_temperature", "number", "degC", -273.15, None, (), ("module",), declared, 0, "manufacturer"),
        FieldSpec("cell_max_temperature", "number", "degC", -273.15, None, (), ("module",), declared, 0, "manufacturer"),
    )


def _station_and_survey_fields():
    project = ("project",)
    plane = ("plane",)
    losses = ("project", "plane")
    conditions = ("declared", "installed")
    return (
        FieldSpec("latitude", "number", "deg", -90, 90, (), project, conditions, 0, "surveyor"),
        FieldSpec("longitude", "number", "deg", -180, 180, (), project, conditions, 0, "surveyor"),
        FieldSpec("elevation_m", "number", "m", -500, 9000, (), project, conditions, 0, "surveyor"),
        FieldSpec("utc_offset_minutes", "count", "count", -720, 840, (), project, conditions, 0, "surveyor"),
        FieldSpec("calendar", "text", "id", None, None, (), project, conditions, 0, "surveyor"),
        FieldSpec("cadence_seconds", "count", "s", 300, 3600, (), project, conditions, 0, "surveyor"),
        FieldSpec("tilt_deg", "number", "deg", 0, 90, (), plane, conditions, 0, "surveyor"),
        FieldSpec("azimuth_deg", "number", "deg", -180, 180, (), plane, conditions, 0, "surveyor"),
        FieldSpec("pitch_m", "number", "m", 0, None, (), plane, conditions, 0, "surveyor"),
        FieldSpec("wiring_loss", "number", "fraction", 0, 1, (), losses, conditions, 0, "installer"),
        FieldSpec("mismatch", "number", "fraction", 0, 1, (), losses, conditions, 0, "installer"),
        FieldSpec("dxf_ring", "text", "m", None, None, (), plane, conditions, 0, "surveyor"),
        FieldSpec("roof_footprint", "text", "m", None, None, (), plane, conditions, 0, "surveyor"),
    )


def _registry():
    declared = ("declared", "installed")
    project = ("project",)
    specs = (
        *_study_fields(),
        *_certificate_fields(),
        *_station_and_survey_fields(),
        FieldSpec("rated_power", "number", "W", 0, None, ("Pmax", "Pmpp"), ("module",),
                  ("STC",), 0.01, "manufacturer"),
        FieldSpec("module_width", "number", "m", 0, None, ("width",), ("module",),
                  declared, 0, "manufacturer"),
        FieldSpec("operating_voltage", "number", "V", 0, None, ("Vmp", "Vmpp"), ("module",),
                  ("STC", "operating"), 0.01, "manufacturer"),
        FieldSpec("open_circuit_voltage", "number", "V", 0, None, ("Voc",), ("module",),
                  ("STC",), 0.01, "manufacturer"),
        FieldSpec("operating_current", "number", "A", 0, None, ("Imp",), ("module", "mppt"),
                  ("STC", "operating"), 0.01, "manufacturer"),
        FieldSpec("short_circuit_current", "number", "A", 0, None, ("Isc",), ("module", "mppt"),
                  ("STC",), 0.01, "manufacturer"),
        FieldSpec("mppt_count", "count", "count", 1, None, ("trackers",), ("inverter",),
                  declared, 0, "manufacturer"),
        FieldSpec("terminal_count", "count", "count", 1, None, ("terminals",), ("inverter", "mppt"),
                  declared, 0, "manufacturer"),
        FieldSpec("approved_capacity", "number", "kW", 0, None, ("approved_kw",), project,
                  ("approved",), 0, "grid"),
        FieldSpec("export_limit", "number", "kW", 0, None, ("export_kw",), project,
                  ("approved",), 0, "grid"),
        FieldSpec("local_quantity", "count", "count", 1, None, ("modules_per_string",),
                  ("string", "plane", "mppt"), declared, 0, "installer"),
        FieldSpec("total_quantity", "count", "count", 1, None, ("total_modules",), project,
                  declared, 0, "installer"),
        FieldSpec("site", "text", "id", None, None, (), project, declared, 0, "owner"),
        FieldSpec("weather_file", "text", "id", None, None, (), project, declared, 0, "owner"),
        FieldSpec("equipment", "text", "id", None, None, (), ("module", "inverter"),
                  declared, 0, "manufacturer"),
        FieldSpec("geometry", "text", "id", None, None, (), ("plane",), declared, 0, "surveyor", "selectable"),
        FieldSpec("roof_section", "text", "id", None, None, (), ("plane",), declared, 0, "surveyor"),
        FieldSpec("study_only_authority", "text", "id", None, None, (), ("plane",),
                  ("study_only",), 0, "owner"),
        FieldSpec("installed_wiring", "text", "id", None, None, (), project,
                  ("installed", "energized", "disconnected", "locked_open"), 0, "installer"),
        FieldSpec("string_state", "text", "state", None, None, (), ("string",),
                  ("declared",), 0, "installer"),
        FieldSpec("authorization", "text", "id", None, None, (), project, ("approved",), 0, "owner"),
        FieldSpec("zero_loss_comparison_basis", "text", "id", None, None, (), project,
                  ("approved",), 0, "owner"),
        FieldSpec("tariff", "number", "currency/kWh", None, None, (), ("commercial",),
                  ("declared",), 0, "commercial", "selectable"),
        FieldSpec("settlement_boundary", "text", "channel", None, None, (), ("commercial",),
                  ("declared",), 0, "commercial"),
        FieldSpec("settlement_deduction", "text", "term", None, None,
                  ("deduction_inclusion", "settlement_inclusion"), ("commercial",),
                  ("declared",), 0, "commercial"),
    )
    distinct((name for spec in specs for name in (spec.key, *spec.aliases)), "registry key")
    return MappingProxyType({spec.key: spec for spec in specs})


FIELD_SPECS = _registry()
SETTLEMENT_FIELDS = ("settlement_boundary", "settlement_deduction")
ISOLATED = ("disconnected", "locked_open")


def has_incompatible_units(diagnostics):
    """Match typed diagnostics without parsing diagnostic prose."""
    return any(isinstance(item, TypedDiagnostic) and item.code == "incompatible_units"
               or item == "incompatible_units" for item in diagnostics)


def _settlement_axes(column):
    axes = {}
    for part in re.split(r"[|;,]", column):
        match = re.fullmatch(r"\s*(account|period)\s*[:=]\s*(.+?)\s*", part, re.I)
        require(match and match[2].strip(), "expected settlement account and period")
        key = match[1].casefold()
        require(key not in axes, "duplicate settlement axis")
        axes[key] = match[2].casefold()
    require(len(axes) == 2, "expected settlement account and period")
    return axes["account"], axes["period"]


@dataclass(frozen=True, slots=True)
class Source(Value):
    source_id: str
    revision: str
    sha256: Digest
    extraction_sha256: Digest
    parser_version: Version = "1.0.0"
    codec_version: Version = "1.0.0"


def _manifest(sources: tuple[Source, ...]) -> tuple[Source, ...]:
    require(type(sources) is tuple and all(type(item) is Source for item in sources),
            "expected source manifest")
    identity = attrgetter("source_id", "revision")
    distinct(map(identity, sources), "source revision", required=False)
    return tuple(sorted(sources, key=identity))


@dataclass(frozen=True, slots=True)
class EvidenceInput(Value):
    sources: tuple[Source, ...]
    evidence_id: Digest | None

    def _check(self):
        require(bool(self.sources) != bool(self.evidence_id), "choose sources or evidence_id")
        object.__setattr__(self, "sources", _manifest(self.sources))

    def validate(self, ledger: "EvidenceLedger", observed_sources: tuple[Source, ...]) -> None:
        require(type(ledger) is EvidenceLedger, "expected evidence ledger")
        observed = _manifest(observed_sources)
        require(observed == ledger.sources, "stale source dependencies")
        if self.evidence_id:
            require(self.evidence_id == ledger.evidence_id, "stale evidence ID")
        else:
            require(self.sources == observed, "source manifest mismatch")


@dataclass(frozen=True, slots=True)
class CandidateFact(Value):
    fact_id: str
    locator: str
    source_id: str
    revision: str
    field: str
    raw: str
    normalized: str | int | float
    unit: str
    model_column: str
    condition: Condition
    applicability: str
    scope: Scope

    def _check(self):
        require(self.field in FIELD_SPECS, "unknown field")
        spec = FIELD_SPECS[self.field]
        spec.validate(self)
        if self.field in SETTLEMENT_FIELDS:
            _settlement_axes(self.model_column)
        if self.field in ("export_limit", "controller_limit"):
            meter_scope(self)
        if self.field == "settlement_boundary":
            require(self.normalized in ("E_Grid", "EOutInv"), "invalid settlement boundary")
        if self.field == "objective":
            require(self.normalized in ("E_Grid", "year1_revenue", "incremental_npv"), "unknown objective")
        if self.field == "currency":
            require(re.fullmatch("[A-Z]{3}", self.normalized), "expected three-letter currency")
        if self.field == "offer_status":
            require(self.normalized in ("firm", "indicative", "expired", "disputed"), "unknown offer status")
        if self.field == "string_state":
            require(self.normalized in ("energized", "disconnected"), "invalid string state")
        if self.field == "installed_wiring" and self.normalized.lstrip().startswith("["):
            require(self.endpoint is not None, "invalid wiring endpoint")
        if spec.value_type == "number":
            object.__setattr__(self, "normalized", finite_number(self.normalized))

    @property
    def endpoint(self) -> tuple[str, str, str, str] | None:
        if self.field != "installed_wiring" or not self.normalized.lstrip().startswith("["):
            return None
        items = json.loads(self.normalized)
        require(type(items) is list and len(items) == 4 and
                all(type(item) is str and re.fullmatch(r"[\w.-]+", item) for item in items),
                "invalid wiring endpoint")
        return tuple(items)

    @property
    def context(self):
        axis = self.model_column
        if self.field in SETTLEMENT_FIELDS:
            axis = _settlement_axes(axis)
        elif self.field == "installed_wiring":
            endpoint = self.endpoint
            axis = endpoint[0] if endpoint else None
        return self.field, self.scope, self.applicability, self.condition, axis


@dataclass(frozen=True, slots=True)
class ExtractionBatch(Value):
    sources: tuple[Source, ...]
    facts: tuple[CandidateFact, ...]
    diagnostics: tuple[str, ...] = ()

    def _check(self):
        require(self.sources, "missing sources")
        object.__setattr__(self, "sources", _manifest(self.sources))
        distinct((fact.fact_id for fact in self.facts), "facts", required=False)
        revisions = {(source.source_id, source.revision) for source in self.sources}
        require(all((fact.source_id, fact.revision) in revisions for fact in self.facts), "stale source")


@dataclass(frozen=True, slots=True)
class ConflictRecord(Value):
    conflict_id: str
    code: ConflictCode
    candidate_ids: tuple[str, ...]
    affected_actions: tuple[Use, ...]
    remedy: str

    def _check(self):
        distinct(self.candidate_ids, "conflict candidates")
        distinct(self.affected_actions, "affected actions")
        object.__setattr__(self, "candidate_ids", tuple(sorted(self.candidate_ids)))
        object.__setattr__(self, "affected_actions", tuple(sorted(self.affected_actions)))
        if self.code in ("selectable", "equivalent"):
            require(len(self.candidate_ids) >= 2, "no alternatives")


def meter_scope(fact):
    if not fact.model_column.startswith("meter:"):
        return "", "", "", "export"
    values = json.loads(fact.model_column[6:])
    require(type(values) is list and len(values) == 4, "invalid meter scope")
    point, start, end, direction = values
    require(type(point) is str and point.strip() == point and direction == "export",
            "invalid export meter or direction")
    for bound in (start, end):
        require(bound is None or type(bound) is str, "invalid meter effective date")
    MeterScope(point or "project meter", start or None, end or None, direction)
    return point, start or "", end or "", direction


@dataclass(frozen=True, slots=True)
class GridLimit(Value):
    project_id: str
    fact_id: str
    field: Literal["approved_capacity", "export_limit", "controller_limit"]
    meter: MeterScope
    limit_kw: float

    def _check(self):
        require(self.limit_kw >= 0, "negative grid limit")


@dataclass(frozen=True, slots=True)
class GridInterval(Value):
    project_id: str
    meter: MeterScope
    fact_ids: tuple[str, ...]

    def _check(self):
        distinct(self.fact_ids, "interval evidence")


def _legacy_limits(facts):
    for fact in facts:
        if fact.field in ("approved_capacity", "export_limit", "controller_limit"):
            point, start, end, direction = meter_scope(fact)
            # Keep the implicit project meter separate even from a named meter with this label.
            meter = MeterScope(point or "project meter", start or None, end or None, direction)
            yield point, GridLimit(fact.applicability, fact.fact_id, fact.field, meter, fact.normalized)


def _partitions(members):
    """Sweep inclusive ranges. An open bound has no event on that side."""
    events = {}
    active = set()
    day = timedelta(days=1)
    for limit in members:
        meter = limit.meter
        if meter.start_date is None:
            active.add(limit)
        else:
            first = date.fromisoformat(meter.start_date)
            events.setdefault(first, []).append((True, limit))
        if meter.end_date is not None:
            last = date.fromisoformat(meter.end_date)
            if last < date.max:
                events.setdefault(last + day, []).append((False, limit))
    start = None
    for boundary, changes in sorted(events.items()):
        if active and boundary > date.min:
            yield start, (boundary - day).isoformat(), active
        for add, limit in changes:
            if add:
                active.add(limit)
            else:
                active.discard(limit)
        start = boundary.isoformat()
    if active:
        end = None if any(item.meter.end_date is None for item in active) else date.max.isoformat()
        yield start, end, active


def _grid_intervals(rows, *, uncovered):
    groups = {}
    for point, limit in rows:
        capacity = limit.field == "approved_capacity"
        key = limit.project_id, capacity, point, limit.meter.direction
        groups.setdefault(key, []).append(limit)
    for (project, capacity, point, direction), members in sorted(groups.items()):
        for start, end, active in _partitions(members):
            if uncovered:
                if any(item.field != "controller_limit" for item in active):
                    continue
            elif len({item.limit_kw for item in active}) <= 1:
                continue
            ids = tuple(sorted({item.fact_id for item in active}))
            meter = MeterScope(point or "project meter", start, end, direction)
            yield capacity, GridInterval(project, meter, ids)


def uncovered_controller_intervals(limits: Iterable[GridLimit]) -> tuple[GridInterval, ...]:
    """Return every interval where controllers lack an applicable permit."""
    rows = ((item.meter.meter_id, item) for item in limits)
    return tuple(interval for _, interval in _grid_intervals(rows, uncovered=True))


def conflicting_grid_intervals(limits: Iterable[GridLimit]) -> tuple[GridInterval, ...]:
    """Report concurrent disagreements, separating capacity from meter settings."""
    rows = ((item.meter.meter_id, item) for item in limits)
    return tuple(interval for _, interval in _grid_intervals(rows, uncovered=False))


def unbound_controllers(facts: Iterable[CandidateFact]) -> Iterator[str]:
    gaps = _grid_intervals(_legacy_limits(facts), uncovered=True)
    yield from sorted({fact_id for _, gap in gaps for fact_id in gap.fact_ids})


def grid_conflicts(facts: Iterable[CandidateFact]) -> Iterator[ConflictRecord]:
    """Preserve each distinct conflict set, including subsets after a permit expires."""
    seen = set()
    for capacity, interval in _grid_intervals(_legacy_limits(facts), uncovered=False):
        ids = interval.fact_ids
        if ids in seen:
            continue
        seen.add(ids)
        remedy = "Provide a single applicable utility capacity approval" if capacity else (
            "Reconcile the utility export approval and all commissioned controller settings at "
            + interval.meter.meter_id)
        yield ConflictRecord(fingerprint("intake.grid_authority", ids), "grid_authority", ids,
                             ("launch", "compare", "recommend", "construct", "quote"),
                             remedy + " for " + interval.project_id
                             + ". Cite the effective period and any signed supersession.")


@dataclass(frozen=True, slots=True)
class EvidenceChoice(Value):
    decision_id: str
    conflict_id: str
    candidate_id: str
    scope: Scope
    authority_id: str
    rationale: str
    supersedes: str | None = None


@dataclass(frozen=True, slots=True)
class Derivation(Value):
    fact_id: str
    input_ids: tuple[str, ...]
    rule: str

    def _check(self):
        distinct(self.input_ids, "derivation inputs")


@dataclass(frozen=True, slots=True)
class EvidenceLedger(Value):
    wire_defaults = frozenset((
        "assurance_level", "blocks", "grants", "restrictions", "deltas", "dispositions", "reviews",
        "extraction_gaps", "typed_diagnostics", "documents", "instruments", "tariffs",
    ))

    sources: tuple[Source, ...]
    facts: tuple[CandidateFact, ...]
    purpose: Purpose
    scope: str
    authority_ids: tuple[str, ...]
    resolved_ids: tuple[str, ...]
    conflicts: tuple[ConflictRecord, ...]
    choices: tuple[EvidenceChoice, ...]
    derivations: tuple[Derivation, ...]
    gaps: tuple[str, ...]
    diagnostics: tuple[str, ...]
    holds: HoldSet
    rules_version: Version = "1.0.0"
    assurance_level: AssuranceLevel = "machine_structured"
    blocks: tuple[SourceBlock, ...] = ()
    grants: tuple[GrantClaim, ...] = ()
    restrictions: tuple[RestrictionClaim, ...] = ()
    deltas: tuple[OptionDeltaSpec, ...] = ()
    dispositions: tuple[BlockDisposition, ...] = ()
    reviews: tuple[ReviewAttestation, ...] = ()
    extraction_gaps: tuple[ExtractionGap, ...] = ()
    typed_diagnostics: tuple[TypedDiagnostic, ...] = ()
    documents: tuple[SourceDocument, ...] = ()
    instruments: tuple[Instrument, ...] = ()
    tariffs: tuple[TariffBand, ...] = ()
    schema_version: Literal[1] = field(default=1, kw_only=True)

    def _check(self):
        require(self.sources, "missing sources")
        object.__setattr__(self, "sources", _manifest(self.sources))
        sources = {(item.source_id, item.revision) for item in self.sources}
        for name, key in (("facts", "fact_id"), ("derivations", "fact_id"), ("conflicts", "conflict_id")):
            object.__setattr__(self, name, tuple(sorted(getattr(self, name), key=attrgetter(key))))
        for name in ("authority_ids", "resolved_ids", "gaps"):
            object.__setattr__(self, name, tuple(sorted(getattr(self, name))))
        distinct((fact.fact_id for fact in self.facts), "facts", required=False)
        distinct(self.authority_ids, "authority", required=False)
        distinct(self.resolved_ids, "resolved facts", required=False)
        distinct(self.gaps, "gaps", required=False)
        facts = {fact.fact_id: fact for fact in self.facts}
        require(all((fact.source_id, fact.revision) in sources for fact in self.facts), "stale source")
        require(set(self.resolved_ids) <= facts.keys(), "unknown resolution")
        for citation in self.authority_ids:
            self.cite(citation, "authorization", "study_only_authority", "zero_loss_comparison_basis")
        for gap in self.gaps:
            spec = FIELD_SPECS.get(gap)
            require(any(hold.subject == gap and (spec is None or hold.scope in spec.scopes)
                        for hold in self.holds.holds), "unrestricted gap")
        self._check_sources(sources)
        self._check_claims()
        self._check_reviews()
        self._check_diagnostics()
        self._check_grid(facts)
        self._check_dependencies(facts)
        self._check_choices(facts)
        self._check_resolutions(facts)

    def _check_grid(self, facts):
        resolved = tuple(facts[key] for key in self.resolved_ids
                         if facts[key].field in ("approved_capacity", "export_limit", "controller_limit"))
        require(not any(grid_conflicts(resolved)), "conflicting grid limits cannot be resolved")
        for controller in unbound_controllers(resolved):
            require(any(hold.code == "grid_authority" and hold.scope == "project"
                        and controller in hold.evidence_ids and "launch" in hold.prohibited_uses
                        for hold in self.holds.holds), "uncovered controller requires grid authority hold")

    def _check_sources(self, sources):
        manifest = {(s.source_id, s.revision): s.sha256 for s in self.sources}
        distinct((doc.logical_id.casefold() for doc in self.documents), "logical IDs", required=False)
        distinct((logical_name_key(doc.display_name) for doc in self.documents), "display names", required=False)
        for doc in self.documents:
            require(manifest.get((doc.logical_id, doc.revision)) == doc.sha256, "stale source document")
        distinct((b.block_id for b in self.blocks), "block IDs", required=False)
        for block in self.blocks:
            require((block.source_id, block.revision) in sources, "unknown block source")

    def _check_diagnostics(self):
        if has_incompatible_units(self.typed_diagnostics) or has_incompatible_units(self.diagnostics):
            require(any(hold.code == "incompatible_units" and hold.scope == "project"
                        and "launch" in hold.prohibited_uses for hold in self.holds.holds),
                    "incompatible_units requires a launch hold")
        source_ids = {s.source_id for s in self.sources}
        for gap in self.extraction_gaps:
            require(gap.source_id in source_ids, "unknown gap source")
            require(not gap.blocks_launch or self.holds.prohibits("launch"), "unrestricted extraction gap")
        for item in self.typed_diagnostics:
            require(set(item.source_ids) <= source_ids, "unknown diagnostic source")
            require(all(self.holds.prohibits(use) for use in item.prohibited_uses), "unrestricted diagnostic")

    def _check_claims(self):
        distinct((i.instrument_id for i in self.instruments), "instrument IDs", required=False)
        distinct((c.claim_id for c in self.grants + self.restrictions), "claim IDs", required=False)
        distinct((d.delta_id for d in self.deltas), "delta IDs", required=False)
        self._check_history(self.grants, attrgetter("project_id", "purpose"))
        self._check_history(self.restrictions, attrgetter("subject", "scope", "candidate_id"))
        blocks = {block.block_id: block for block in self.blocks}
        for item in self.instruments + self.grants + self.restrictions + self.deltas:
            for anchor in item.anchors:
                block = self._cited_block(blocks, anchor)
                require(anchor.source_id == block.source_id, "wrong anchor source")
                if anchor.whole_block:
                    require((anchor.start_utf8, anchor.end_utf8, anchor.quote_sha256) ==
                            (block.start_utf8, block.end_utf8, block.content_sha256), "wrong whole block")
        for disposition in self.dispositions:
            self._cited_block(blocks, disposition)
        for claim in self.active_restrictions:
            require(all(self.holds.prohibits(use) for use in claim.prohibited_uses),
                    "unrestricted prohibition")

    @staticmethod
    def _cited_block(blocks, span):
        block = blocks.get(span.block_id)
        require(block and block.start_utf8 <= span.start_utf8 < span.end_utf8 <= block.end_utf8,
                "invalid block reference")
        return block

    @staticmethod
    def _check_history(claims, context):
        # A successor must cite a retained, still current predecessor in the same scope.
        current = {}
        for item in claims:
            if item.supersedes is not None:
                prior = current.pop(item.supersedes, None)
                require(prior and context(prior) == context(item), "invalid claim supersession")
            current[item.claim_id] = item

    @property
    def active_grants(self) -> tuple[GrantClaim, ...]:
        replaced = {item.supersedes for item in self.grants}
        return tuple(item for item in self.grants if item.claim_id not in replaced)

    @property
    def active_restrictions(self) -> tuple[RestrictionClaim, ...]:
        replaced = {item.supersedes for item in self.restrictions}
        return tuple(item for item in self.restrictions if item.claim_id not in replaced)

    @property
    def bundle_id(self) -> Digest:
        return fingerprint("source-bundle", self.sources, self.documents, self.blocks, self.extraction_gaps)

    @property
    def claim_set_sha256(self) -> Digest:
        """Bind the review target independently of the attestations that cite it."""
        return fingerprint("claim-set", self.bundle_id, self.sources, self.facts, self.derivations,
                           self.diagnostics, self.typed_diagnostics, self.purpose, self.scope, self.authority_ids,
                           self.resolved_ids, self.conflicts, self.choices, self.gaps, self.holds,
                           self.rules_version, self.instruments, self.grants, self.restrictions,
                           self.deltas, self.tariffs)

    @property
    def disposition_sha256(self) -> Digest:
        return fingerprint("block-dispositions", self.dispositions)

    def _check_reviews(self):
        distinct((review.review_id for review in self.reviews), "review IDs", required=False)
        if self.reviews:
            target = self.bundle_id, self.claim_set_sha256, self.disposition_sha256
            for item in self.reviews:
                require((item.bundle_id, item.claim_set_sha256, item.disposition_sha256) == target,
                        "wrong review target")
        if self.assurance_level == "independently_reviewed":
            require(self.trusted_uses, "independent review required")

    @property
    def trusted_uses(self) -> frozenset[Use]:
        agreed = set()
        disputed = set()
        for item in self.reviews:
            if item.trusted:
                (agreed if item.verdict == "agree" else disputed).update(item.reviewed_uses)
        return frozenset(agreed - disputed)

    def _check_dependencies(self, facts):
        distinct((link.fact_id for link in self.derivations), "derived facts", required=False)
        pending = {link.fact_id: set(link.input_ids) for link in self.derivations}
        require(pending.keys() <= facts.keys(), "unknown derivation")
        resolved = set(self.resolved_ids)
        for key in resolved.intersection(pending):
            require(pending[key] <= resolved, "unresolved derivation input")
        known = facts.keys() - pending.keys()
        while pending:
            ready = {key for key, inputs in pending.items() if inputs <= known}
            require(ready, "cyclic or unknown derivation inputs")
            for key in ready:
                known.add(key)
                del pending[key]

    def _check_choices(self, facts):
        distinct((item.conflict_id for item in self.conflicts), "conflicts", required=False)
        distinct((choice.decision_id for choice in self.choices), "decisions", required=False)
        conflicts = {item.conflict_id: item for item in self.conflicts}
        latest = {}
        for choice in self.choices:
            conflict = conflicts.get(choice.conflict_id)
            require(conflict and conflict.code == "selectable", "non-waivable conflict")
            require(choice.candidate_id in conflict.candidate_ids and choice.candidate_id in facts,
                    "ineligible candidate")
            require(choice.scope == facts[choice.candidate_id].scope, "wrong choice scope")
            require(choice.authority_id in self.authority_ids, "uncited authority")
            require(self.cite(choice.authority_id, "authorization").applicability == self.scope,
                    "choice authority outside scope")
            prior = latest.get(choice.conflict_id)
            require(choice.supersedes == (prior.decision_id if prior else None), "broken supersession")
            latest[choice.conflict_id] = choice
        for conflict in self.conflicts:
            self._check_conflict(conflict, latest.get(conflict.conflict_id), facts)

    def _check_conflict(self, conflict, choice, facts):
        ids = set(conflict.candidate_ids)
        require(ids <= facts.keys(), "unknown conflict fact")
        resolved = ids.intersection(self.resolved_ids)
        group = tuple(facts[key] for key in conflict.candidate_ids)
        if conflict.code in ("selectable", "equivalent", "commercial_dispute"):
            require(len({item.context for item in group}) == 1, "different field contexts")
        if conflict.code == "commercial_dispute":
            require(group[0].field in SETTLEMENT_FIELDS and not equivalent(group), "invalid settlement dispute")
            require(set(conflict.affected_actions) == {"compare", "recommend", "quote"},
                    "invalid commercial restrictions")
        if conflict.code == "equivalent":
            require(resolved == ids and equivalent(group), "lost or unequal citations")
            return
        if conflict.code == "selectable":
            spec = FIELD_SPECS[group[0].field]
            require(spec.conflict_policy == "selectable" and group[0].condition != "installed",
                    "not an arbitrable field")
            require(not equivalent(group), "preserve equivalent citations")
        if choice:
            selected = facts[choice.candidate_id]
            equivalents = {item.fact_id for item in group if equivalent((selected, item))}
            require(resolved == equivalents, "choice disagrees with equivalent citations")
            return
        require(not resolved, "unresolved conflict")
        code = "unresolved_conflict" if conflict.code == "selectable" else conflict.code
        self._require_conflict_holds(code, conflict, group)

    def _require_conflict_holds(self, code, conflict, group):
        required = set(conflict.affected_actions)
        for fact in group:
            require(any(hold.code == code and hold.subject == conflict.conflict_id
                        and hold.scope in (fact.scope, "project") and fact.fact_id in hold.evidence_ids
                        and required <= set(hold.prohibited_uses) for hold in self.holds.holds),
                    "missing conflict restrictions")

    def _check_resolutions(self, facts):
        groups = {}
        resolved = set(self.resolved_ids)
        active = {}
        for key in resolved:
            fact = facts[key]
            active.setdefault(fact.source_id, set()).add(fact.revision)
        for item in self.facts:
            if item.source_id in active and item.revision not in active[item.source_id]:
                continue
            groups.setdefault(item.context, []).append(item)
        for group in groups.values():
            ids = {item.fact_id for item in group}
            if group[0].field in SETTLEMENT_FIELDS and group[0].applicability == self.scope and not equivalent(group):
                require(any(conflict.code == "commercial_dispute" and ids == set(conflict.candidate_ids)
                            for conflict in self.conflicts), "missing settlement dispute")
            if not ids.intersection(resolved):
                continue
            if equivalent(group):
                require(ids <= resolved, "lost equivalent citation")
            else:
                require(any(ids == set(conflict.candidate_ids) for conflict in self.conflicts),
                        "undeclared alternatives")

    def cite(self, fact_id: str, *allowed_fields: str) -> CandidateFact:
        require(fact_id in self.resolved_ids, "unresolved citation")
        fact = next(item for item in self.facts if item.fact_id == fact_id)
        require(fact.field in allowed_fields, "wrong citation kind")
        return fact

    @property
    def evidence_id(self) -> str:
        inputs = (self.schema_version, self.sources, self.facts, self.derivations, self.diagnostics)
        bindings = (self.typed_diagnostics, self.instruments, self.grants, self.restrictions,
                    self.deltas, self.tariffs, self.dispositions, self.reviews)
        if self.assurance_level == "machine_structured" and not any((
                self.documents, self.blocks, self.extraction_gaps, *bindings)):
            return fingerprint("evidence", *inputs)
        return fingerprint("evidence", *inputs, self.bundle_id, *bindings, self.assurance_level)

    @property
    def ledger_id(self) -> str:
        return fingerprint("ledger", self)


def equivalent(group):
    if group[0].field == "installed_wiring":
        return len({(fact.condition, fact.endpoint or fact.normalized) for fact in group}) == 1
    values = [fact.normalized for fact in group]
    spec = FIELD_SPECS[group[0].field]
    if spec.key == "weather_file":
        paths = {PureWindowsPath(value) for value in values}
        if any(path.anchor or ".." in path.parts or not path.name for path in paths):
            return False
        return len({path.name.casefold() for path in paths}) == 1 and sum(len(path.parts) > 1 for path in paths) <= 1
    if spec.value_type == "text":
        return len(set(values)) == 1
    return Decimal(str(max(values))) - Decimal(str(min(values))) <= Decimal(str(spec.tolerance))
