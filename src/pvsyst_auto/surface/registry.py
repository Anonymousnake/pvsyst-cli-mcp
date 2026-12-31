"""Single inventory for MCP, CLI and Python calls."""

from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Protocol

from pydantic import JsonValue, TypeAdapter, ValidationError

from . import schemas


class ServiceProtocol(Protocol):
    def invoke(self, operation: str, /, **arguments: JsonValue) -> dict: ...


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    method: str
    request: type[schemas.Request]
    description: str

    @property
    def command(self) -> str:
        return self.name.removeprefix("pv_")


OPERATIONS = (
    Operation("pv_status", "status", schemas.Status, "Check local runtime and native capabilities."),
    Operation("pv_catalog", "catalog", schemas.Catalog,
              "Search local equipment, sites (weather), projects or variants. For missing models, "
              'check the official datasheet and use pv_component(action="create").'),
    Operation("pv_inspect", "inspect_files", schemas.Inspect, "Read project files and identify physical inputs and gaps."),
    Operation("pv_component", "component", schemas.Component,
              "Inspect a PAN or OND, or create an estimated model from nameplate values. "
              "PAN accepts iam_mode (FresnelAR or Fresnel) or iam_profile (2-9 [degrees, factor] pairs)."),
    Operation("pv_design", "design", schemas.Design,
              "Simulate a ground or roof design. Supply base_run to revise a previous run, or preview_only to check inputs."),
    Operation("pv_compare", "compare", schemas.Compare,
              "Compare two or more named designs or saved runs in one call. Use base for common inputs."),
    Operation("pv_run", "run_native", schemas.Run, "Run a project variant, saved run or artifact."),
    Operation("pv_results", "results", schemas.Results, "Read results for one study or run, with optional paging."),
    Operation("pv_price", "reprice", schemas.Price, "Apply prices to a study or run without repeating simulation."),
    Operation("pv_export", "export", schemas.Export, "Export a study or run to a workspace destination."),
    Operation("pv_verify", "verify", schemas.Verify, "Check artifact integrity or recompute engineering results."),
)
REGISTRY = MappingProxyType({operation.name: operation for operation in OPERATIONS})


_REPLY = TypeAdapter(dict[str, object])


def _safe_line(value: str) -> str:
    """Expose only the first line, stopping at an absolute file path."""
    for index, char in enumerate(value):
        if char in "\r\n":
            return value[:index].strip()
        if char in "/\\":
            if index >= 2 and value[index - 1] == ":" and value[index - 2].isalpha():
                return (value[:index - 2].rstrip(" '\"") + " [path]").strip()
            if not index or value[index - 1] in " \t:'\"=([":
                return (value[:index].rstrip(" '\"") + " [path]").strip()
    return value


def _public(value):
    if isinstance(value, str):
        return re.sub("[0-9a-fA-F]{64}", "[redacted]", value)
    if isinstance(value, list):
        return [_public(item) for item in value]
    if isinstance(value, dict):
        result = {_public(key): _public(item) for key, item in value.items()
                  if not key.casefold().endswith("sha256")}
        if "status" in result and isinstance(result.get("errors"), list):
            for item in result["errors"]:
                if isinstance(item, dict) and isinstance(item.get("message"), str):
                    item.setdefault("retryable", False)
                    item["message"] = _safe_line(item["message"])
        return result
    return value


def serialize(reply: dict) -> dict[str, JsonValue]:
    """Keep all engineering outputs and separate the three sources even on partial results."""
    payload = _public(_REPLY.dump_python(reply, mode="json"))
    origins = payload.get("provenance") or {}
    grouped = {"facts": [], "assumptions": [], "defaults": []}
    if isinstance(origins, list):
        groups = {"document_fact": "facts", "user_assumption": "assumptions", "system_default": "defaults"}
        for item in origins:
            grouped[groups[item["kind"]]].append(item)
    else:
        grouped.update(origins)
    payload["provenance"] = grouped
    payload.setdefault("unverified_items", [])
    return payload


def issue(code, stage, field, message, retryable=False):
    return dict(code=code, stage=stage, field=field, message=message, retryable=retryable)


def _field_path(arguments, location):
    """Follow actual object keys and array positions, skipping validator branch labels."""
    parts = []
    for key in location:
        if isinstance(arguments, dict) and key in arguments:
            arguments = arguments[key]
        elif isinstance(arguments, list) and isinstance(key, int):
            arguments = arguments[key]
        elif key != location[-1] or not isinstance(arguments, dict) or "[" in str(key):
            continue
        parts.append(str(key))
    return ".".join(parts) or "request"


def invoke(service: ServiceProtocol, name: str, arguments: object) -> dict[str, JsonValue]:
    operation = REGISTRY.get(name)
    if operation is None:
        errors = [issue("unknown_operation", "validation", "name", "Unknown tool")]
    else:
        try:
            request = operation.request.model_validate(arguments)
        except ValidationError as error:
            errors = [
                issue(item["type"], "validation", _field_path(arguments, item["loc"]), item["msg"])
                for item in error.errors(include_input=False, include_context=False, include_url=False)
            ]
        else:
            return serialize(service.invoke(name, **request.model_dump(exclude_none=True)))
    return serialize({"status": "invalid", "errors": errors})
