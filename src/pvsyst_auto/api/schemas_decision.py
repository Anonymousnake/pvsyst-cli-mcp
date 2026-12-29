"""Strict, opt-in decision input; keep the nested schema off tools/list."""
from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, Field, field_validator

from pvsyst_auto.api._schema_base import _StrictModel
from pvsyst_auto.api.schemas_repower import SubarraySizingOverride
from pvsyst_auto.contracts.decision import (
    CableMode, LimitQuantity, Objective, Point, Request, Signal, TariffMode,
)
from pvsyst_auto.project.paths import safe_filename


def _json_number(value):
    if type(value) not in (int, float):
        raise ValueError("Expected a JSON number")
    return value


StrictNum = Annotated[int | float, BeforeValidator(_json_number)]
Token = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,23}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Text = Annotated[str, Field(pattern=r"\S", max_length=500)]
Pointer = Annotated[str, Field(pattern=r"^(?:/(?:[^~/]|~[01])*)+$", max_length=500)]
Positive = Annotated[StrictNum, Field(gt=0)]
Money = Annotated[StrictNum, Field(ge=0)]
JsonName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,118}\.json$")]


class _Citation(_StrictModel):
    source_id: Text
    locator: Text
    sha256: Digest


class _Grid(_StrictModel):
    point: Point
    quantity: LimitQuantity
    limit_kw: Positive
    approval: _Citation


class _Lock(_StrictModel):
    path: Pointer
    value_sha256: Digest
    basis: _Citation


class _Sizing(SubarraySizingOverride):
    subarray_id: int = Field(ge=1)

    @field_validator("*")
    @classmethod
    def _supplied_count(cls, value):
        if value is None:
            raise ValueError("Omit unchanged counts rather than supplying null")
        return value


class _Cable(_StrictModel):
    mode: CableMode
    value: Positive
    subarray_id: int = Field(ge=1)


class _Swap(_StrictModel):
    ond_name: Text


class _Patch(_StrictModel):
    tilt: StrictNum = Field(default=None)
    pitch_m: Positive = Field(default=None)
    subarray_sizing: list[_Sizing] = Field(default=None, min_length=1, max_length=64)
    dc_cabling: _Cable = Field(default=None)
    components: _Swap = Field(default=None)


class _Trial(_StrictModel):
    candidate_id: Token
    changes: _Patch
    permitted_dependencies: list[Pointer]
    basis: _Citation


class _Period(_StrictModel):
    name: Text
    hours: list[Annotated[int, Field(ge=0, le=23)]] = Field(min_length=1, max_length=24)
    import_rate: StrictNum
    export_rate: StrictNum


class _Tariff(_StrictModel):
    mode: TariffMode
    feed_in_tariff: StrictNum
    import_tariff: StrictNum
    tou_schedule: list[_Period] = Field(default_factory=list)


class _Financial(_StrictModel):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    project_life_years: int = Field(ge=1, le=50)
    discount_rate_pct: StrictNum
    first_year_degradation_pct: StrictNum
    annual_degradation_pct: StrictNum
    opex_escalation_pct: StrictNum
    tariff_escalation_pct: StrictNum


class _Quote(_StrictModel):
    candidate_id: Token
    capex_total: Money
    annual_opex: Money
    basis: _Citation


class _CostEvidence(_StrictModel):
    financial: _Financial
    tariff: _Tariff
    tariff_basis: _Citation
    quotes: list[_Quote]
    npv_scale_amount: Positive | None
    scale_basis: _Citation | None


class _DecisionRequest(_StrictModel):
    study_id: Token
    objective: Objective
    signal: Signal
    locked_constraints: list[_Lock] = Field(max_length=64)
    authorized_variables: list[_Trial] = Field(max_length=12)
    max_native_simulations: int = Field(ge=0, le=12)
    uncertainty_pct: Annotated[StrictNum, Field(ge=0, le=100)] | None
    uncertainty_basis: _Citation | None
    grid_evidence: _Grid | None
    cost_evidence: _CostEvidence | None = None
    baseline_receipt: JsonName | None = None
    expected_plan_sha256: Digest | None = None


def _unique(values, label):
    if len(values) != len(set(values)):
        raise ValueError(f"Duplicate {label} in decision request")


def parse_request(raw: dict) -> Request:
    request = _DecisionRequest.model_validate(raw, strict=True)
    if request.baseline_receipt:
        safe_filename(request.baseline_receipt, ".json")
    _unique([lock.path for lock in request.locked_constraints], "lock path")
    _unique(["base", *(trial.candidate_id for trial in request.authorized_variables)], "candidate_id")
    patches = []
    for trial in request.authorized_variables:
        _unique(trial.permitted_dependencies, "dependency")
        changes = trial.changes
        if len(changes.model_fields_set) != 1:
            raise ValueError("Authorize exactly one change per candidate")
        if changes.components:
            safe_filename(changes.components.ond_name, ".OND")
        identity = changes
        if changes.subarray_sizing:
            identity = {item.subarray_id: item for item in changes.subarray_sizing}
            if len(identity) != len(changes.subarray_sizing):
                raise ValueError("Duplicate subarray_id in decision request")
        if identity in patches:
            raise ValueError("Duplicate authorized changes")
        patches.append(identity)
    if cost := request.cost_evidence:
        _unique([quote.candidate_id for quote in cost.quotes], "quote candidate_id")
        for period in cost.tariff.tou_schedule:
            _unique(period.hours, "TOU hour")
    return request.model_dump(mode="json", exclude_unset=True)
