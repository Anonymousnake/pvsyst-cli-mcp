"""Reconcile each native submission before ranking or persisting its results."""
from __future__ import annotations

from collections import Counter
import math
from typing import Any

from pvsyst_auto.energy.ageing import batch_simulation_year


def submission_issues(parsed, planned, columns, descriptors):
    rows = parsed["scenarios"]
    expected = {item["id"]: item for item in planned}
    counts = Counter(row["id"] for row in rows)
    issues = []
    echoes = Counter(parsed.get("parameter_columns", []))
    for column, count in echoes.items():
        if count > 1:
            issues.append(f"Ambiguous repeated batch parameter {column!r}")
    for kind, ids in (("missing", expected.keys() - counts.keys()),
                      ("unexpected", counts.keys() - expected.keys()),
                      ("duplicate", {sid for sid, n in counts.items() if n > 1})):
        if ids:
            issues.append(f"{kind} batch IDs: {', '.join(sorted(ids))}")
    seen = {}
    for row in rows:
        sid = row["id"]
        if sid not in expected or row.get("error"):
            continue
        values = row["values"]
        # Identical native inputs share one cache entry. Never choose between conflicting readings.
        params = tuple(expected[sid]["formatted"].items())
        prior = seen.setdefault(params, row)
        if prior["values"] != values:
            issues.append(f"{prior['id']} and {sid}: identical parameters returned conflicting results")
        for key in columns:
            if values.get(key) is None or not math.isfinite(values[key]):
                issues.append(f"{sid}: missing or invalid {key}")
        # Compare native units after albedo conversion and independent MPPT scaling.
        echoes = {" ".join(k.lower().split()): v for k, v in row.get("parameters", {}).items()}
        for key, sent in expected[sid]["formatted"].items():
            spec = descriptors[key]
            name = f"{spec.row1} {spec.row2}".strip().lower()
            if key == "simulation_year":
                actual = batch_simulation_year(row)
            elif name in echoes or name in parsed.get("parameter_columns", []):
                actual = echoes.get(name)
            else:
                continue  # Some CLI builds omit parameter columns entirely.
            if spec.kind in ("int", "float"):
                matches = isinstance(actual, (int, float)) and math.isclose(actual, float(sent), rel_tol=1e-10, abs_tol=1e-8)
            else:
                matches = str(actual).casefold() == sent.casefold()
            if not matches:
                issues.append(f"{sid}: {key} returned {actual!r}, expected {sent}")
        hourly = expected[sid].get("hourly_file")
        if hourly and row.get("hourly_file", "").casefold() != hourly.casefold():
            issues.append(f"{sid}: hourly file does not match {hourly}")
    return issues


def _scenario_failed(entry: dict[str, Any], sort_by: str) -> bool:
    err = (entry.get("error") or "").strip()
    if err and not err.lower().startswith("warning:"):
        return True
    val = (entry.get("values") or {}).get(sort_by)
    return val is None or not math.isfinite(val)


def rank_batch_scenarios(
    parsed: dict[str, Any],
    input_scenarios: list[dict[str, Any]],
    *,
    sort_by: str,
    sort_descending: bool = True,
) -> dict[str, Any]:
    """Combine parsed UserBatch/*Results.CSV rows with input parameters and rank them."""
    by_id = {row["id"]: row for row in input_scenarios}
    completed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for row in parsed.get("scenarios", []):
        sid = row["id"]
        inp = by_id.get(sid, {})
        record = {
            "id": sid,
            "parameters": dict(inp.get("parameters", {})),
            "comment": inp.get("comment", ""),
            # PVsyst may echo a default CSV name even when no export was requested.
            "hourly_file": row.get("hourly_file", "") if inp.get("hourly_file") else "",
            "error": row.get("error", ""),
            **({"warning": row["warning"]} if row.get("warning") else {}),
            "values": dict(row.get("values", {})),
        }
        if _scenario_failed(record, sort_by):
            failed.append(record)
        else:
            completed.append(record)

    completed.sort(
        key=lambda item: float(item["values"][sort_by]),
        reverse=sort_descending,
    )

    baseline = next((item for item in completed if item["id"] == "SIM_1"), None)
    baseline_val = float(baseline["values"][sort_by]) if baseline is not None else None

    for rank, item in enumerate(completed, start=1):
        item["rank"] = rank
        val = float(item["values"][sort_by])
        if baseline_val is not None:
            delta = val - baseline_val
            rel = (delta / baseline_val * 100.0) if baseline_val != 0 else None
            item["delta_vs_baseline"] = {
                "baseline_id": baseline["id"],
                "metric": sort_by,
                "delta": round(delta, 4),
                "relative_pct": round(rel, 3) if rel is not None else None,
            }

    return {
        "best_scenario": completed[0] if completed else None,
        "ranked_scenarios": completed,
        "failed_scenarios": failed,
    }
