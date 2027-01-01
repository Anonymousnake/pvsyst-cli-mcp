"""Strict public requests shared by MCP, Python and the CLI."""

from __future__ import annotations

import json
import math
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, ValidationInfo, WithJsonSchema, field_validator

from .workspace import relative_parts, short_name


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
    """Check raw CLI and MCP input before a JSON decoder can discard duplicate keys."""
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


def _text(value: str) -> str:
    if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Expected nonblank text without control characters")
    return value


def _path(value: str) -> str:
    relative_parts(value)
    return value


Text = Annotated[str, Field(min_length=1), AfterValidator(_text)]
Identifier = Annotated[Text, Field(max_length=63), AfterValidator(short_name)]
File = Annotated[Text, AfterValidator(_path)]
# JSON Schema already permits JSON values. Avoid a recursive, empty value definition per property.
Values = Annotated[dict[str, JsonValue], WithJsonSchema({"type": "object", "additionalProperties": True})]
Pricing = Annotated[dict[str, JsonValue], Field(min_length=1)] | File
Positive = Annotated[int, Field(gt=0)]
Offset = Annotated[int, Field(ge=0)]


class Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        schema.pop("title", None)
        for field in schema.get("properties", {}).values():
            field.pop("title", None)
            if field.get("default", ...) is None:
                del field["default"]
        return schema


class Status(Request):
    pass


class Catalog(Request):
    kind: Literal["components", "modules", "inverters", "batteries", "sites", "projects", "variants"] = "components"
    query: Text | None = None
    source: Literal["all", "workspace", "pvsyst_user", "pvsyst_builtin"] = "all"
    project: Text | None = None
    limit: Positive = 50
    offset: Offset = 0


class Inspect(Request):
    paths: list[File] = Field(min_length=1, description="Paths relative to the workspace.")


class Component(Request):
    action: Literal["inspect", "create"]
    kind: Literal["PAN", "OND", "BTR"]
    source: Text | None = Field(None, validate_default=True, description="Catalog reference or file.")
    nameplate: Values | None = Field(
        None, validate_default=True,
        description="Model, manufacturer and ratings (PAN/OND/BTR; OND supports 3-voltage/thermal, PAN supports rel_eff_200_pct/iec61853_matrix).",
    )
    destination: File | None = None

    @field_validator("source", "nameplate")
    @classmethod
    def check_action(cls, value, info: ValidationInfo):
        required = {"inspect": "source", "create": "nameplate"}.get(info.data.get("action"))
        if info.field_name == required and not value:
            raise ValueError(f"Provide {required} for this component action")
        return value


class DesignInput(Request):
    family: Literal["fixed_ground", "ci_roof"] | None = None
    site: Text | Values | None = Field(None, description="Site file or latitude, longitude, elevation and UTC offset.")
    weather: Text | Values | None = Field(None, description="Weather file (.csv, .epw, .met) or online source (pvgis_tmy, nasa_power, open_meteo).")
    module: Text | Values | None = Field(None, description="PAN model, file or catalog entry.")
    inverter: Text | Values | None = Field(
        None, description="OND model/file with MPPT limits if path.",
    )
    geometry: Values | list[Values] | None = Field(
        None,
        description="Plane(s) with tilt, azimuth, width, depth and pitch.",
    )
    obstacles: list[Values] | None = Field(None, description="3D ENU objects.")
    horizon: Values | None = Field(None, description="points_deg, dem or {provider: pvgis}.")
    bifacial: Values | None = Field(None, description="Rear-side settings.")
    subarrays: list[Values] | None = Field(None, description="Equipment/wiring.")
    wiring: Values | None = Field(None, description="String counts, modules per string, inverter count.")
    target_kwp: Annotated[float, Field(gt=0)] | None = None
    total_quantity: Positive | None = None
    export_limit_kw: Annotated[float, Field(ge=0)] | None = Field(None, description="Zero means no export.")
    approved_capacity_kw: Annotated[float, Field(ge=0)] | None = None
    losses: Values | None = Field(None, description="DC, thermal, soiling, AC losses.")
    temperatures: Values | None = Field(None, description="Cell limits min_cell_c/max_cell_c.")
    load: Text | Values | None = None
    documents: list[File] | None = None
    storage: Values | None = Field(None, description="PVsyst native storage (battery, energy_kwh, strategy, power_kw).")


class Simulation(Request):
    study_id: Identifier | None = None
    pricing: Pricing | None = Field(None, description="Rates/costs or workspace JSON.")
    preview_only: bool = False
    request_id: Identifier | None = None
    pdf: bool | Values | None = Field(None, description="Official PVsyst PDF report (true=zh, or {language, pages}).")
    bess: Values | None = Field(None, description="Optional BESS dispatch or sweep spec.")


class Design(Simulation):
    design: DesignInput
    base_run: Identifier | None = None


def _check_selector(value, other: str, info: ValidationInfo):
    if other in info.data and (info.data[other] is None) == (value is None):
        raise ValueError(f"Specify exactly one of {other} or run_id")
    return value


class Candidate(Request):
    model_config = ConfigDict(json_schema_extra={"oneOf": [{"required": ["design"]}, {"required": ["run_id"]}]})
    name: Text
    design: DesignInput | None = None
    run_id: Identifier | None = Field(None, validate_default=True)

    @field_validator("run_id")
    @classmethod
    def check_target(cls, value, info: ValidationInfo):
        return _check_selector(value, "design", info)


class Compare(Simulation):
    candidates: list[Candidate] = Field(min_length=2)
    base: DesignInput | None = Field(None, description="Shared design inputs.")
    objective: Literal["energy", "year1_revenue", "npv", "incremental_npv"] = "energy"
    reference: Text | None = Field(None, description="Incremental NPV reference.")


class Run(Simulation):
    project: Text | None = None
    variant: Text | None = None
    year: int | None = None
    run_id: Identifier | None = None
    artifact: File | None = None


class Target(Request):
    model_config = ConfigDict(json_schema_extra={"oneOf": [{"required": ["study_id"]}, {"required": ["run_id"]}]})
    study_id: Identifier | None = None
    run_id: Identifier | None = Field(None, validate_default=True)

    @field_validator("run_id")
    @classmethod
    def check_target(cls, value, info: ValidationInfo):
        return _check_selector(value, "study_id", info)


class Results(Target):
    view: Literal["summary", "monthly", "hourly", "diagnostics", "bom"] = "summary"
    routes: list[Values] | None = Field(None, description="Optional 3D cable routes for view=bom.")
    offset: Offset = 0
    limit: Positive = 50


class Price(Target):
    pricing: Pricing | None = Field(None, description="Rates/costs or JSON path.")
    bess: Values | None = Field(None, validate_default=True, description="Optional BESS dispatch or sweep spec.")

    @field_validator("bess")
    @classmethod
    def check_payload(cls, value, info: ValidationInfo):
        if "pricing" in info.data and info.data["pricing"] is None and value is None:
            raise ValueError("Provide pricing or bess")
        return value


class Export(Target):
    format: Literal["markdown", "csv", "native", "zip", "pdf"] = "markdown"
    destination: File | None = None


class Verify(Request):
    artifact: File
    mode: Literal["integrity", "recompute"] = "integrity"
