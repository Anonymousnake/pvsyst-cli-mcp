"""One operation inventory and invocation path for Python, CLI and MCP."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from pydantic import JsonValue, ValidationError

from . import schemas


Argument = str | int | float | bool | tuple["Argument", ...] | dict[str, "Argument"]


class ServiceProtocol(Protocol):
    """The injected service owns preflight, isolation, authorization, accounting and outcomes."""

    def invoke(self, operation: str, /, **arguments: Argument) -> schemas.ServiceResult: ...


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    request: type[schemas.Request]
    description: str

    @property
    def command(self) -> str:
        return self.name.removeprefix("pv_").replace("_", "-")


OPERATIONS = (
    Operation("pv_status", schemas.Status, "Check runtime, native capabilities and license status or administer the license."),
    Operation("pv_catalog", schemas.Catalog, "Search projects, variants, components or sites in the workspace."),
    Operation("pv_inspect", schemas.Inspect,
              "Read, bind or review evidence. Use action=checklist without files. "
              "JSON fields: geometry (13 Field keys), plane_origin ([x,y]), roof_footprint ({unit,boundary,cutouts})."),
    Operation("pv_component", schemas.Component,
              "Qualify or prepare a component from workspace sources or a bound evidence_id."),
    Operation("pv_weather", schemas.Weather, "Acquire, bind or validate site weather from a named source."),
    Operation("pv_load", schemas.Load, "Prepare demand aligned to the bound weather series."),
    Operation("pv_plan_design", schemas.PlanDesign,
              "Preview design or reconstruction. Use action=checklist with partial evidence. Approve via pv_execute."),
    Operation("pv_plan_revision", schemas.PlanRevision,
              "Preview an authorized child revision from sources or evidence_id. Approve via pv_execute."),
    Operation("pv_plan_comparison", schemas.PlanComparison,
              "Freeze candidates, evidence and budget. Approve via pv_execute."),
    Operation("pv_run", schemas.Run,
              "Authorize one unchanged, unbudgeted variant launch after preflight. No edits or retries."),
    Operation("pv_execute", schemas.Execute, "Approve and execute the exact frozen plan_sha256 returned by preview."),
    Operation("pv_job", schemas.Job, "Read job progress and launch accounting or request cancellation."),
    Operation("pv_results", schemas.Results, "Retrieve observations, diagnostics and conclusions by study_id or run_id."),
    Operation("pv_price", schemas.Price, "Reprice verified physical results without a new simulation."),
    Operation("pv_export", schemas.Export, "Package a sealed study without a new simulation."),
    Operation("pv_verify", schemas.Verify,
              "Offline integrity, audit or reference check. For one isolated replay supply run_id, request_id and "
              "allow_single_launch. For budgeted or multiple runs use plan_replay with run_ids, budget, authority_id "
              "and case_id, then pv_execute."),
)
REGISTRY = MappingProxyType({operation.name: operation for operation in OPERATIONS})


def serialize(reply: schemas.ServiceResult | schemas.Reply, detail: schemas.Detail) -> dict[str, JsonValue]:
    checked = schemas.Reply.model_validate(reply)
    excluded = {"tables"} if detail == "compact" else set()
    payload = checked.model_dump(mode="json", exclude=excluded, exclude_none=True)
    payload["holds"] = payload["holds"]["holds"]
    for conflict in payload["conflicts"]:
        conflict["conflict_code"] = conflict.pop("code")
    if checked.outcome is not None:
        payload["outcome"]["type"] = type(checked.outcome).__name__
    return payload


def invoke(service: ServiceProtocol, name: str, arguments: object) -> dict[str, JsonValue]:
    """Validate before the single service call. A service failure is never a request error or a retry."""
    operation = REGISTRY.get(name)
    if operation is None:
        return {"status": "invalid", "message": "Unknown operation"}
    try:
        request = operation.request.model_validate(arguments)
    except ValidationError as error:
        issue = error.errors(include_input=False, include_context=False, include_url=False)[0]
        path = issue["loc"][:-1] if issue["type"] == "extra_forbidden" else issue["loc"]
        location = ".".join(map(str, path)) or "request"
        return {"status": "invalid", "message": f"{location}: {issue['msg']}"}
    # Detail controls projection. The service already defaults to read and preview.
    excluded = {"detail"}
    if (isinstance(request, schemas.Inspect) and request.action == "read"
            or isinstance(request, schemas.PlanDesign) and request.action == "preview"):
        excluded.add("action")
    parameters = request.model_dump(exclude=excluded, exclude_none=True)
    try:
        reply = service.invoke(name, **parameters)
        return serialize(reply, request.detail)
    except Exception:
        return {"status": "error", "message": "Study service failed"}
