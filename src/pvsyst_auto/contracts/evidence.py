"""Project status, provenance and handover coverage are independent observations."""
from __future__ import annotations
from typing import Literal, TypedDict


class Evidence(TypedDict):
    execution: str
    native_inputs: Literal["verified", "unverified"]
    engineering_review: Literal["required", "not_assessed"]
    field_accuracy: Literal["not_assessed"]
    delivery: Literal["complete", "partial", "not_created"]


# The CSV carries native channels. Aggregates and ratios use adapter formulas.
ITERATION_SOURCES = {
    "grid_kwh": "native_derived", "nominal_dc_kw": "project_input",
    "specific_yield": "native_derived", "clipping_pct": "native_derived", "shading_pct": "native_derived",
}


def describe_run(result: dict) -> Evidence:
    delivery = result.get("delivery") or {}
    status = result.get("status", "unknown")
    complete = delivery.get("package_complete") is True
    partial = bool(delivery.get("artifact")) and not complete
    return {
        "execution": result.get("simulation_status") or status,
        "native_inputs": "verified" if result.get("native_consumption_verified") is True else "unverified",
        "engineering_review": "required" if status == "needs_review" or result.get("review_required") else "not_assessed",
        "field_accuracy": "not_assessed",
        "delivery": "complete" if complete else "partial" if partial else "not_created",
    }


def with_evidence(result: dict) -> dict:
    result["evidence_status"] = describe_run(result)
    return result
