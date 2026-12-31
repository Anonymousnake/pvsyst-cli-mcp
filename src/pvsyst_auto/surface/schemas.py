"""Strict transport contracts. The service resolves all workspace references and authority."""

from __future__ import annotations

import json
import math
import re
from types import MappingProxyType
from typing import Annotated, Literal, NamedTuple, TypedDict

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, SerializerFunctionWrapHandler,
    ValidationError, model_serializer, model_validator,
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


def _finite_float(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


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
    payload = json.loads(text, object_pairs_hook=collect, parse_constant=_reject_constant, parse_float=_finite_float)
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

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        # Omit redundant tool annotations. Required fields and nullable branches carry the constraints.
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        schema.pop("title", None)
        for field in schema.get("properties", {}).values():
            field.pop("title", None)
            if field.get("default", ...) is None:
                del field["default"]
        return schema


class Change(WireModel):
    key: ChangeField
    authorization_id: Reference
    change_sha256: Digest


class Request(WireModel):
    detail: Detail = "compact"

    def _populated_fields(self) -> set[str]:
        return {key for key in type(self).model_fields if getattr(self, key) is not None}


class Status(Request):
    action: Literal["capabilities", "license", "activate", "deactivate", "sync"] | None = None


class Catalog(Request):
    kind: Literal["projects", "variants", "components", "sites"]
    project: Reference | None = None
    query: Reference | None = None


EVIDENCE_BINDING = {
    "oneOf": [
        {"required": ["sources"], "properties": {"sources": {"type": "array"}}},
        {"required": ["evidence_id"], "properties": {"evidence_id": {"type": "string"}}},
    ],
}


class EvidenceRequest(Request):
    model_config = ConfigDict(json_schema_extra=EVIDENCE_BINDING)

    sources: References | None = None
    evidence_id: Digest | None = None

    @model_validator(mode="after")
    def check_binding(self) -> EvidenceRequest:
        if (self.sources is None) == (self.evidence_id is None):
            raise ValueError("supply exactly one of sources or evidence_id")
        return self


Positive = Annotated[int, Field(ge=1)]
Text = Annotated[str, Field(pattern=r"\S")]
Scope = Literal["project", "plane", "inverter", "mppt", "string", "module", "commercial"]
Purpose = Literal["as_built", "design", "revision"]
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
InspectView = Literal["blocks", "facts", "disclosure"]


class _Definition:
    """Emit a shared $defs entry for a repeated annotated type, preserving its validation."""

    def __init__(self, name: str, annotation=None):
        self.name = name
        self.annotation = annotation

    def __get_pydantic_core_schema__(self, source, handler):
        return {**handler(source if self.annotation is None else self.annotation), "ref": self.name}


# Keep Field metadata inside the definition even when a field is required.
Ref = Annotated[str, _Definition("Ref", Reference)]
RefList = Annotated[tuple[Reference, ...], _Definition("RefList", References)]
Sha256 = Annotated[Digest, _Definition("Sha256")]
Scalar = Annotated[Text | int | float, _Definition("Scalar")]
# Some JSON Schema engines match $ just before a final newline.
DecimalText = Annotated[
    str, Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$", json_schema_extra={"not": {"pattern": r"\n"}}),
]
Amount = Annotated[Budget | Annotated[float, Field(ge=0)] | DecimalText, _Definition("Amount")]
Uses = Annotated[
    tuple[Use, ...], DistinctItems, BeforeValidator(_sequence), AfterValidator(_distinct), _Definition("Uses"),
]


class InspectRecord(WireModel):
    """Optional inputs can be omitted. Explicit null is never a wire value."""

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        for name, field in schema["properties"].items():
            if cls.model_fields[name].default is None:
                choices = [item for item in field["anyOf"] if item != {"type": "null"}]
                schema["properties"][name] = choices[0] if len(choices) == 1 else {"anyOf": choices}
        return schema

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs):
        # A normal JSON decoder silently keeps only the last occurrence of a key.
        try:
            data = decode_object(bytes(json_data) if isinstance(json_data, bytearray) else json_data)
        except ValueError as error:
            issue = {"type": "json_invalid", "loc": (), "input": json_data, "ctx": {"error": str(error)}}
            raise ValidationError.from_exception_data(cls.__name__, [issue]) from error
        return cls.model_validate(data, **kwargs)

    @model_validator(mode="after")
    def check_present(self) -> InspectRecord:
        if self.model_fields_set - type(self).model_fields.keys():
            raise ValueError("unknown inspect fields")
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("omit absent fields instead of sending null")
        return self

    @model_serializer(mode="wrap")
    def wire_fields(self, handler: SerializerFunctionWrapHandler):
        return {key: value for key, value in handler(self).items() if value is not None}


class AnchorSpec(InspectRecord):
    model_config = ConfigDict(json_schema_extra={"dependentRequired": {"occurrence": ["quote"]}})

    block: Positive
    quote: Text | None = None
    occurrence: Positive | None = None

    @model_validator(mode="after")
    def check_occurrence(self) -> AnchorSpec:
        if self.occurrence is not None and "quote" not in self.model_fields_set:
            raise ValueError("occurrence requires a quote")
        return self


Anchors = Annotated[tuple[AnchorSpec, ...], Field(min_length=1), BeforeValidator(_sequence), _Definition("Anchors")]


class SocketSpec(InspectRecord):
    inverter: Ref
    mppt: Positive
    terminal: Ref


class DeltaFields(NamedTuple):
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


DELTA_FIELDS = MappingProxyType({
    "keep": DeltaFields(),
    "set": DeltaFields(("field", "after_value"), ("unit",)),
    "adjust": DeltaFields(("field", "before_value", "after_value", "unit")),
    "replace": DeltaFields(("component_model",), ("component_sha256",)),
    "add": DeltaFields(("component_model",), ("component_sha256",)),
    "transfer": DeltaFields(("source_socket", "destination_socket")),
    "disconnect": DeltaFields(optional=("source_socket",)),
    "resize": DeltaFields(("field", "before_value", "after_value", "unit")),
    "register": DeltaFields(("register_source_id",)),
    "lock": DeltaFields(("field",)),
})


def _delta_schema(schema: JsonSchemaValue) -> None:
    # Share a branch when two operations have identical field rules.
    groups: dict[DeltaFields, list[str]] = {}
    for op, fields in DELTA_FIELDS.items():
        groups.setdefault(fields, []).append(op)
    schema["oneOf"] = []
    for (required, optional), ops in groups.items():
        properties = {"op": {"enum": ops}}
        if "after_value" in required and "set" not in ops:
            properties["after_value"] = {"not": {"type": "boolean"}}
        branch = {"properties": properties, "required": list(required)}
        if optional:
            branch["propertyNames"] = {"enum": ["op", "target", *required, *optional]}
        else:
            branch["maxProperties"] = 2 + len(required)
        schema["oneOf"].append(branch)


class DeltaOpSpec(InspectRecord):
    model_config = ConfigDict(json_schema_extra=_delta_schema)

    op: DeltaOpKind
    target: Ref
    field: Ref | None = None
    before_value: Scalar | None = None
    after_value: Scalar | bool | None = None
    unit: Ref | None = None
    source_socket: SocketSpec | None = None
    destination_socket: SocketSpec | None = None
    component_model: Ref | None = None
    component_sha256: Sha256 | None = None
    register_source_id: Ref | None = None

    @model_validator(mode="after")
    def check_operation(self) -> DeltaOpSpec:
        fields = {name for name in type(self).model_fields if getattr(self, name) is not None}
        required, optional = DELTA_FIELDS[self.op]
        mandatory = {"op", "target", *required}
        if isinstance(self.after_value, bool) and self.op != "set":
            raise ValueError("only set accepts a boolean value")
        if not mandatory <= fields <= mandatory.union(optional):
            raise ValueError(f"invalid fields for delta operation {self.op}")
        return self


class InstrumentSpec(InspectRecord):
    id: Ref
    role: InstrumentRole
    issuer: Ref
    revision: Ref
    state: InstrumentState
    signed: bool
    at: Anchors
    issued_date: Ref | None = None
    valid_until: Ref | None = None


class Grant(InspectRecord):
    kind: Literal["grant"]
    purpose: Purpose
    disposition: ClaimDisposition
    uses: Uses
    start_limit: Budget | None = None
    candidates: RefList | None = None
    reference_candidate: Ref | None = None
    objective: Literal["E_Grid", "year1_revenue", "incremental_npv"] | None = None
    loss_channel: Literal["IL_Imax", "IL_Pmax"] | None = None
    absolute_tolerance: Annotated[float, Field(ge=0)] | None = None
    relative_tolerance: Annotated[float, Field(ge=0, le=1)] | None = None
    zero_loss_basis: Ref | None = None


class Restrict(InspectRecord):
    kind: Literal["restrict"]
    subject: Ref
    scope: Scope
    code: Ref
    prohibited_uses: Uses
    locked_field: Ref | None = None


class Grid(InspectRecord):
    kind: Literal["grid"]
    field: Literal["approved_capacity", "export_limit", "controller_limit"]
    meter: Ref
    direction: Literal["export", "import"]
    value: Amount
    unit: Ref
    start_date: Ref | None = None
    end_date: Ref | None = None


class Band(InspectRecord):
    kind: Literal["band"]
    account: Ref
    direction: Literal["import", "export"]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$", max_length=3)]
    rate: Amount
    months: Annotated[tuple[Annotated[int, Field(ge=1, le=12)], ...], DistinctItems,
                      BeforeValidator(_sequence), AfterValidator(_distinct)] | None = None
    start_minute: Annotated[int, Field(ge=0, lt=1440)] | None = None
    end_minute: Annotated[int, Field(gt=0, le=1440)] | None = None
    day_type: Literal["all", "weekday", "weekend"] | None = None

    @model_validator(mode="after")
    def check_interval(self) -> Band:
        if self.start_minute is not None and self.end_minute is not None and self.start_minute >= self.end_minute:
            raise ValueError("empty or reversed tariff interval")
        return self


class Delta(InspectRecord):
    kind: Literal["delta"]
    base_type: Literal["run", "option", "survey"]
    base_ref: Ref
    operations: Annotated[tuple[DeltaOpSpec, ...], Field(min_length=1), BeforeValidator(_sequence)]
    locked_fields: RefList | None = None


DatumField = Literal[
    "plane_origin", "capital_cost", "incremental_cost", "annual_opex", "incremental_opex", "quote_id",
    "effective_date", "currency", "offer_status", "issue_date", "valid_until", "valuation_date",
    "discount_rate", "study_years", "degradation", "tariff_escalation", "opex_escalation",
    "terminal_current", "terminal_short_circuit", "mppt_min_voltage", "mppt_max_voltage", "absolute_voltage",
    "cell_min_temperature", "cell_max_temperature", "rated_power", "module_width", "operating_voltage",
    "open_circuit_voltage", "operating_current", "short_circuit_current", "mppt_count", "terminal_count",
    "local_quantity", "total_quantity", "site", "weather_file", "equipment", "geometry", "roof_section",
    "string_state", "settlement_boundary", "settlement_deduction", "study_only_authority", "installed_wiring",
    "latitude", "longitude", "elevation_m", "utc_offset_minutes", "calendar", "cadence_seconds",
    "tilt_deg", "azimuth_deg", "pitch_m", "wiring_loss", "mismatch", "roof_footprint",
]


class Datum(InspectRecord):
    model_config = ConfigDict(json_schema_extra={"dependentRequired": {"account": ["period"], "period": ["account"]}})

    kind: Literal["datum"]
    field: DatumField
    subject: Ref
    scope: Scope
    condition: Literal[
        "declared", "installed", "energized", "disconnected", "locked_open", "STC", "operating", "approved", "study_only",
    ]
    value: Scalar
    unit: Ref | None = None
    account: Ref | None = None
    period: Ref | None = None

    @model_validator(mode="after")
    def check_settlement(self) -> Datum:
        if (self.account is None) != (self.period is None):
            raise ValueError("supply account and period together")
        return self


class ClaimSpec(InspectRecord):
    id: Ref
    instrument: Ref
    at: Anchors
    body: Annotated[Grant | Restrict | Grid | Band | Delta | Datum, Field(discriminator="kind")]
    option: Ref | None = None
    supersedes: Ref | None = None


class RemainingSpec(InspectRecord):
    at: Anchors
    state: Literal["background", "unresolved"]
    reason: Text


Claims = Annotated[tuple[ClaimSpec, ...], BeforeValidator(_sequence)]


class BindSubmission(InspectRecord):
    version: Literal["bind.v1"]
    instruments: Annotated[tuple[InstrumentSpec, ...], BeforeValidator(_sequence)]
    claims: Claims
    remaining: Annotated[tuple[RemainingSpec, ...], BeforeValidator(_sequence)]
    corrects: Sha256 | None = None


class ReviewSubmission(InspectRecord):
    version: Literal["review.v1"]
    target_sha256: Sha256
    uses: Uses
    method: ReviewMethod
    verdict: ReviewVerdict
    proof_ref: Ref
    findings: Annotated[tuple[Ref, ...], BeforeValidator(_sequence)] | None = None
    independent_claims: Claims | None = None


READ_ONLY_FIELDS = ("sources", "project", "variant", "cursor", "view")


def _inspect_schema(schema: JsonSchemaValue) -> None:
    schema["oneOf"] = [
        {
            "properties": {"action": {"const": "read"}, "submission": False, "submission_file": False},
            "oneOf": [{"required": ["sources"]}, {"required": ["evidence_id"]}],
            "dependentRequired": {"cursor": ["evidence_id"]},
        },
        *[
            {
                "required": ["action", "evidence_id"],
                "properties": {
                    "action": {"const": action}, **dict.fromkeys(READ_ONLY_FIELDS, False),
                    "submission": {"properties": {"version": {"const": version}}},
                },
                "oneOf": [{"required": ["submission"]}, {"required": ["submission_file"]}],
            }
            for action, version in (("bind", "bind.v1"), ("review", "review.v1"))
        ],
        {
            "required": ["action"],
            "properties": {"action": {"const": "checklist"}, "detail": True},
            "additionalProperties": False,
        },
    ]


class Inspect(Request, InspectRecord):
    model_config = ConfigDict(json_schema_extra=_inspect_schema)

    action: Literal["read", "bind", "review", "checklist"] = "read"
    sources: References | None = None
    evidence_id: Sha256 | None = None
    project: Ref | None = None
    variant: Ref | None = None
    view: InspectView | None = None
    cursor: Ref | None = None
    submission: Annotated[BindSubmission | ReviewSubmission, Field(discriminator="version")] | None = None
    submission_file: Ref | None = None

    @model_validator(mode="after")
    def check_action(self) -> Inspect:
        if self.action == "checklist":
            if self._populated_fields() - {"action", "detail"}:
                raise ValueError("checklist accepts only action and detail")
        elif self.action == "read":
            if (self.sources is None) == (self.evidence_id is None):
                raise ValueError("supply exactly one of sources or evidence_id")
            if self.cursor is not None and self.evidence_id is None:
                raise ValueError("cursor requires evidence_id")
            if self.submission is not None or self.submission_file is not None:
                raise ValueError("read does not accept a submission")
        else:
            if self.evidence_id is None or any(getattr(self, field) is not None for field in READ_ONLY_FIELDS):
                raise ValueError("bind and review require evidence_id without sources, project, variant, cursor or view")
            if (self.submission is None) == (self.submission_file is None):
                raise ValueError("supply exactly one of submission or submission_file")
            expected = BindSubmission if self.action == "bind" else ReviewSubmission
            if self.submission is not None and not isinstance(self.submission, expected):
                raise ValueError("submission version does not match action")
        return self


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
    sources: RefList | None = None
    evidence_id: Sha256 | None = None
    case_id: Ref
    authority_id: Ref
    budget: Budget
    choice_ids: RefList | None = None


PREVIEW_REQUIRED = ("case_id", "authority_id", "budget")
PREVIEW_ONLY = ("authority_id", "budget", "choice_ids", "weather_id", "load_id")


def _design_schema(schema: JsonSchemaValue) -> None:
    fields = schema["properties"]
    for name in PREVIEW_REQUIRED:
        fields[name] = fields[name]["anyOf"][0]
    schema["oneOf"] = [
        {
            "properties": {"action": {"const": "preview"}},
            "required": list(PREVIEW_REQUIRED),
            **EVIDENCE_BINDING,
        },
        {
            "required": ["action"],
            "properties": {
                "action": {"const": "checklist"}, **dict.fromkeys(PREVIEW_ONLY, False),
                "sources": {"type": "array"}, "evidence_id": {"type": "string"},
            },
            "not": {"required": ["sources", "evidence_id"]},
        },
    ]


class PlanDesign(Plan):
    model_config = ConfigDict(json_schema_extra=_design_schema)

    action: Literal["preview", "checklist"] = "preview"
    case_id: Ref | None = None
    authority_id: Ref | None = None
    budget: Budget | None = None
    family: Literal["fixed_ground", "ci_roof"]
    purpose: Literal["as_built", "design"]
    weather_id: Sha256 | None = None
    load_id: Sha256 | None = None

    @model_validator(mode="after")
    def check_binding(self) -> PlanDesign:
        if self.action == "preview":
            if any(getattr(self, name) is None for name in PREVIEW_REQUIRED):
                raise ValueError("preview requires case_id, authority_id and budget")
            super().check_binding()
        else:
            populated = self._populated_fields()
            if populated.intersection(PREVIEW_ONLY):
                raise ValueError("checklist does not accept preview fields")
            if self.model_fields_set - populated:
                raise ValueError("omit absent fields instead of sending null")
            if self.sources is not None and self.evidence_id is not None:
                raise ValueError("checklist accepts at most one of sources or evidence_id")
        return self

    @model_serializer(mode="wrap")
    def wire_fields(self, handler: SerializerFunctionWrapHandler):
        fields = handler(self)
        if self.action == "checklist":
            return {key: value for key, value in fields.items() if value is not None}
        return fields


class PlanRevision(Plan):
    project: Reference
    variant: Reference
    year: int
    changes: Annotated[tuple[Change, ...], DistinctItems, BeforeValidator(_sequence), AfterValidator(_distinct)] | None = None
    baseline_run_id: Sha256 | None = None


class PlanComparison(Plan):
    candidate_ids: RefList
    policy_id: Sha256
    baseline_run_id: Sha256 | None = None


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
        populated = self._populated_fields() - VERIFY_COMMON
        if supplied != required or populated != required:
            fields = ", ".join(sorted(required)) or "no extra fields"
            raise ValueError(f"{self.mode} requires exactly {fields}")
        return self

    @model_serializer(mode="wrap")
    def wire_fields(self, handler: SerializerFunctionWrapHandler):
        return {key: value for key, value in handler(self).items() if value is not None}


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


class BlockView(WireModel):
    block: Positive
    source_id: Reference
    display_name: Text | None = None
    revision: Reference
    locator: Text
    text: str
    start_utf8: Budget
    end_utf8: Positive
    view_sha256: Digest
    content_sha256: Digest
    disposition: BlockDispositionKind | None = None


class CoverageView(WireModel):
    total: Budget
    claimed: Budget
    background: Budget
    unresolved: Budget
    machine_decoded: Budget
    documents: Budget = 0
    extraction_gaps: Budget = 0


class PageView(WireModel):
    view: InspectView
    total: Budget
    next_cursor: Reference | None = None


class DisclosureView(WireModel):
    bundle_id: Digest
    claim_set_sha256: Digest
    disposition_sha256: Digest
    disclosure_sha256: Digest
    claim_count: Budget
    background_count: Budget
    unresolved_count: Budget
    review_status: Text
    granted_uses: tuple[Use, ...]
    reviewed_uses: tuple[Use, ...]
    accountable_uses: tuple[Use, ...]


class VerificationView(WireModel):
    archive_integrity: VerifyState
    source_anchors: VerifyState
    machine_reconstruction: VerifyState
    documentary_review: VerifyState
    engineering_recomputation: VerifyState
    native_replay: VerifyState


class MissingInput(WireModel):
    key: Reference
    category: Literal["document", "fact", "authority", "conflict", "extraction_gap", "physical_fit"]
    required_for: Annotated[tuple[Use, ...], Field(min_length=1), BeforeValidator(_sequence)]
    ask_user: Text
    candidate_id: Reference | None = None
    subject: Text | None = None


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
    missing_inputs: tuple[MissingInput, ...] | None = None
    evidence_id: Digest | None = None
    intake_state: IntakeState | None = None
    assurance_level: AssuranceLevel | None = None
    coverage: CoverageView | None = None
    blocks: tuple[BlockView, ...] | None = None
    page: PageView | None = None
    disclosure: DisclosureView | None = None
    verification: VerificationView | None = None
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
