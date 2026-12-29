"""Cited observations, field semantics and auditable resolution history."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import json
from operator import attrgetter
from pathlib import PureWindowsPath
import re
from types import MappingProxyType
from typing import Literal

from .values import Digest, HoldSet, Purpose, Scope, Use, Value, Version, distinct, finite_number, fingerprint, require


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
        require(fact.scope in self.scopes and fact.condition in self.conditions, "wrong field context")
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


def _registry():
    declared = ("declared", "installed")
    project = ("project",)
    specs = (
        *_study_fields(),
        *_certificate_fields(),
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
    return any(re.match(r"incompatible_units(?:\s|:|$)", item) for item in diagnostics)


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
    require(type(values) is list and len(values) == 4 and all(type(value) is str for value in values),
            "invalid meter scope")
    point, start, end, direction = values
    require(direction == "export" and point.strip() == point, "invalid export meter or direction")
    require(all(not bound or date.fromisoformat(bound).isoformat() == bound for bound in (start, end)),
            "invalid meter effective date")
    require(not start or not end or start <= end, "reversed meter effective period")
    return point, start, end, direction


def _grid_groups(facts):
    groups = {}
    for fact in facts:
        if fact.field not in ("approved_capacity", "export_limit", "controller_limit"):
            continue
        point, start, end, direction = meter_scope(fact)
        quantity = "capacity" if fact.field == "approved_capacity" else "export"
        group = fact.applicability, quantity, point, direction
        groups.setdefault(group, []).append((start, end, fact))
    return groups


def unbound_controllers(facts):
    for members in _grid_groups(facts).values():
        permits = [(start, end) for start, end, fact in members if fact.field == "export_limit"]
        for start, end, fact in members:
            if fact.field != "controller_limit":
                continue
            if not any((not end or first <= end) and (not last or start <= last) for first, last in permits):
                yield fact.fact_id


def grid_conflicts(facts):
    """Compare concurrent meter obligations without promoting an observed setting to approval."""
    for group, members in sorted(_grid_groups(facts).items()):
        project, quantity, point, direction = group
        conflicts = set()
        for instant in sorted({start for start, end, fact in members}):
            active = [fact for start, end, fact in members if start <= instant and (not end or instant <= end)]
            if len({fact.normalized for fact in active}) > 1:
                conflicts.add(tuple(sorted({fact.fact_id for fact in active})))
        for ids in sorted(conflicts):
            if any(set(ids) < set(other) for other in conflicts):
                continue
            remedy = "Provide a single applicable utility capacity approval" if quantity == "capacity" else (
                "Reconcile the utility export approval and all commissioned controller settings at " + (point or "the project meter"))
            yield ConflictRecord(fingerprint("intake.grid_authority", ids), "grid_authority", ids,
                                 ("launch", "compare", "recommend", "construct", "quote"),
                                 remedy + " for " + project + "; cite the effective period and any signed supersession.")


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
        if has_incompatible_units(self.diagnostics):
            require(any(hold.code == "incompatible_units" and hold.scope == "project"
                        and "launch" in hold.prohibited_uses for hold in self.holds.holds),
                    "incompatible_units requires a launch hold")
        self._check_dependencies(facts)
        self._check_choices(facts)
        self._check_resolutions(facts)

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
        return fingerprint("evidence", self.schema_version, self.sources, self.facts,
                           self.derivations, self.diagnostics)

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
