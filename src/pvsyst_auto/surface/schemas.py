"""Strict transport contracts. The service resolves all workspace references and authority."""

from __future__ import annotations

import json
import re
from types import MappingProxyType
from typing import Annotated, Literal, TypedDict

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, SerializerFunctionWrapHandler,
    model_serializer, model_validator,
)
from pydantic.json_schema import JsonSchemaValue

from ..domain import (
    CandidateFact, ConflictRecord, HoldSet, NeedsVerification, Recommended, Settlement, Tie, Use, Withheld,
)
from ..domain.physical import ChangeField


class InvalidObject(ValueError):
    def __init__(self, reason: str, request_id: str | int | None = None):
        super().__init__(reason)
        self.request_id = request_id


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON number")


def decode_object(document: str | bytes) -> dict[str, JsonValue]:
    """Check raw CLI and MCP input before a JSON decoder can discard an earlier approval."""
    duplicate = False
    duplicate_id = False

    def collect(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
        nonlocal duplicate, duplicate_id
        duplicate_id = False
        result = {}
        for key, value in pairs:
            if key in result:
                duplicate = True
                duplicate_id |= key == "id"
            result[key] = value
        return result

    text = document.decode("utf-8") if isinstance(document, bytes) else document
    payload = json.loads(text, object_pairs_hook=collect, parse_constant=_reject_constant)
    if not isinstance(payload, dict):
        raise InvalidObject("expected one JSON object")
    if duplicate:
        identity = payload.get("id")
        if duplicate_id or type(identity) not in (str, int):
            identity = None
        if isinstance(identity, str):
            identity.encode("utf-8")
        raise InvalidObject("duplicate JSON key", identity)
    return payload


def _sequence(value: object) -> object:
    return tuple(value) if isinstance(value, list) else value


def _distinct(values: tuple) -> tuple:
    if len(values) != len(set(values)):
        raise ValueError("duplicate item")
    return values


def _explicit_launch(value: object) -> bool:
    if value is not True:
        raise ValueError("explicit single-launch approval must be true")
    return True


CONTROL_CHARACTERS = r"[\x00-\x1f\x7f]"


def _reference(value: str) -> str:
    if re.search(CONTROL_CHARACTERS, value):
        raise ValueError("reference contains a control character")
    return value


Reference = Annotated[
    str, Field(pattern=r"\S", json_schema_extra={"not": {"pattern": CONTROL_CHARACTERS}}), AfterValidator(_reference),
]
Digest = Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
Budget = Annotated[int, Field(ge=0)]
DistinctItems = Field(min_length=1, json_schema_extra={"uniqueItems": True})
References = Annotated[tuple[Reference, ...], DistinctItems, BeforeValidator(_sequence), AfterValidator(_distinct)]
RunIds = Annotated[tuple[Digest, ...], DistinctItems, BeforeValidator(_sequence), AfterValidator(_distinct)]
LaunchApproval = Annotated[Literal[True], BeforeValidator(_explicit_launch)]
Detail = Literal["compact", "full"]


class WireModel(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, allow_inf_nan=False, revalidate_instances="always",
    )


class Change(WireModel):
    key: ChangeField
    authorization_id: Reference
    change_sha256: Digest


class Request(WireModel):
    detail: Detail = "compact"


class Status(Request):
    action: Literal["capabilities", "license", "activate", "deactivate", "sync"] | None = None


class Catalog(Request):
    kind: Literal["projects", "variants", "components", "sites"]
    project: Reference | None = None
    query: Reference | None = None


class EvidenceRequest(Request):
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["sources"], "properties": {"sources": {"type": "array"}}},
        {"required": ["evidence_id"], "properties": {"evidence_id": {"type": "string"}}},
    ]})

    sources: References | None = None
    evidence_id: Digest | None = None

    @model_validator(mode="after")
    def check_binding(self) -> EvidenceRequest:
        if (self.sources is None) == (self.evidence_id is None):
            raise ValueError("supply exactly one of sources or evidence_id")
        return self


class Inspect(EvidenceRequest):
    project: Reference | None = None
    variant: Reference | None = None


class Component(EvidenceRequest):
    action: Literal["qualify", "create", "edit", "fit"]
    kind: Literal["PAN", "OND"]
    model: Reference


class Weather(Request):
    action: Literal["acquire", "bind", "validate"]
    site: Reference
    source: Reference
    year: int | None = None


class Load(Request):
    source: Reference
    weather_id: Digest


class Plan(EvidenceRequest):
    case_id: Reference
    authority_id: Reference
    budget: Budget
    choice_ids: References | None = None


class PlanDesign(Plan):
    family: Literal["fixed_ground", "ci_roof"]
    purpose: Literal["as_built", "design"]
    weather_id: Digest | None = None
    load_id: Digest | None = None


class PlanRevision(Plan):
    project: Reference
    variant: Reference
    year: int
    changes: Annotated[tuple[Change, ...], DistinctItems, BeforeValidator(_sequence), AfterValidator(_distinct)] | None = None
    baseline_run_id: Digest | None = None


class PlanComparison(Plan):
    candidate_ids: References
    policy_id: Digest
    baseline_run_id: Digest | None = None


class Run(Request):
    project: Reference
    variant: Reference
    year: int
    evidence_id: Digest
    request_id: Reference
    allow_single_launch: LaunchApproval


class Execute(Request):
    plan_sha256: Digest
    request_id: Reference | None = None


class Job(Request):
    job_id: Reference
    action: Literal["progress", "cancel"] | None = None


class Results(Request):
    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["study_id"], "properties": {"study_id": {"type": "string"}}},
        {"required": ["run_id"], "properties": {"run_id": {"type": "string"}}},
    ]})

    study_id: Digest | None = None
    run_id: Digest | None = None

    @model_validator(mode="after")
    def check_target(self) -> Results:
        if (self.study_id is None) == (self.run_id is None):
            raise ValueError("supply exactly one of study_id or run_id")
        return self


class Price(Request):
    run_id: Digest
    tariff_id: Digest
    load_id: Digest | None = None


class Export(Request):
    study_id: Digest
    destination: Reference


REPLAY_FIELDS = MappingProxyType({
    "integrity": (),
    "audit": (),
    "reference": ("reference",),
    "replay": ("run_id", "request_id", "allow_single_launch"),
    "plan_replay": ("run_ids", "budget", "authority_id", "case_id"),
})
VERIFY_COMMON = frozenset(("artifact", "mode", "detail"))


def _verify_schema(schema: JsonSchemaValue) -> None:
    fields = schema["properties"]
    conditional = sorted(set(fields) - VERIFY_COMMON)
    for key in conditional:
        fields[key] = fields[key]["anyOf"][0]
    schema["oneOf"] = [
        {"properties": {"mode": {"const": mode}, **{key: False for key in conditional if key not in required}},
         "required": ["mode", *required]}
        for mode, required in REPLAY_FIELDS.items()
    ]


class Verify(Request):
    model_config = ConfigDict(json_schema_extra=_verify_schema)

    artifact: Reference
    mode: Literal["integrity", "audit", "reference", "replay", "plan_replay"]
    reference: Reference | None = None
    run_id: Digest | None = None
    request_id: Reference | None = None
    allow_single_launch: LaunchApproval | None = None
    run_ids: RunIds | None = None
    budget: Budget | None = None
    authority_id: Reference | None = None
    case_id: Reference | None = None

    @model_validator(mode="after")
    def check_mode(self) -> Verify:
        required = set(REPLAY_FIELDS[self.mode])
        supplied = self.model_fields_set - VERIFY_COMMON
        populated = {key for key in type(self).model_fields.keys() - VERIFY_COMMON if getattr(self, key) is not None}
        if supplied != required or populated != required:
            fields = ", ".join(sorted(required)) or "no extra fields"
            raise ValueError(f"{self.mode} requires exactly {fields}")
        return self

    @model_serializer(mode="wrap")
    def wire_fields(self, handler: SerializerFunctionWrapHandler):
        return {key: value for key, value in handler(self).items() if value is not None}


Text = Annotated[str, Field(pattern=r"\S")]


class Table(WireModel):
    title: Text
    columns: tuple[Text, ...]
    rows: tuple[tuple[str | int | float | bool | None, ...], ...]


class CatalogEntry(WireModel):
    kind: Literal["project", "variant", "component", "site"]
    identifier: Text
    name: Text


class VerifiedResult(WireModel):
    candidate_id: Text
    run_id: Digest
    grid_kwh: float


Disposition = Literal["ok", "pending", "planned", "blocked", "withheld", "conflict", "error"]


class ServiceResult(TypedDict):
    """Minimum structural return contract; service code need not import the surface."""

    status: Disposition
    holds: HoldSet
    conflicts: tuple[ConflictRecord, ...]


class Reply(WireModel):
    """Service-owned disposition and evidence. Only supplementary tables are abridged."""

    status: Disposition
    holds: HoldSet
    conflicts: tuple[ConflictRecord, ...]
    message: Text | None = None
    capabilities: tuple[Text, ...] | None = None
    license_status: Text | None = None
    runtime: Text | None = None
    entries: tuple[CatalogEntry, ...] | None = None
    scope: Text | None = None
    authority_id: Reference | None = None
    run_ids: tuple[Digest, ...] | None = None
    remedy: Text | None = None
    evidence_id: Digest | None = None
    ledger_id: Digest | None = None
    policy_id: Digest | None = None
    candidate_ids: tuple[Text, ...] | None = None
    model_id: Digest | None = None
    weather_id: Digest | None = None
    load_id: Digest | None = None
    component_id: Digest | None = None
    plan_sha256: Digest | None = None
    changes: tuple[Change, ...] | None = None
    required_starts: Budget | None = None
    required_evidence: tuple[Text, ...] | None = None
    permitted_uses: tuple[Use, ...] | None = None
    budget_used: Budget | None = None
    remaining_budget: Budget | None = None
    parent_charges: Budget | None = None
    quantities: tuple[VerifiedResult, ...] | None = None
    objective: Text | None = None
    uncertainty: float | None = None
    job_id: Text | None = None
    run_id: Digest | None = None
    study_id: Digest | None = None
    artifact: Text | None = None
    facts: tuple[CandidateFact, ...] | None = None
    outcome: Withheld | NeedsVerification | Tie | Recommended | None = None
    settlement: tuple[Settlement, ...] | None = None
    tables: tuple[Table, ...] | None = None

    @model_validator(mode="after")
    def check_continuation(self) -> Reply:
        if self.status == "planned" and (self.plan_sha256 is None or self.required_starts is None):
            raise ValueError("planned reply requires plan_sha256 and required_starts")
        if self.status == "pending" and self.job_id is None:
            raise ValueError("pending reply requires job_id")
        return self

    @model_validator(mode="after")
    def check_outcome_binding(self) -> Reply:
        if isinstance(self.outcome, Recommended):
            if self.status != "ok" or self.holds != self.outcome.holds:
                raise ValueError("recommendation does not match reply disposition or holds")
            if self.scope is not None and self.scope != self.outcome.scope:
                raise ValueError("recommendation does not match reply scope")
        if isinstance(self.outcome, Withheld) and self.status not in ("blocked", "withheld", "conflict"):
            raise ValueError("withheld outcome requires a non-success disposition")
        return self
