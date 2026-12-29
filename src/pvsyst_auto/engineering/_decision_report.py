"""Text projections of the adjudicated ledger, without an independent ranking."""
from __future__ import annotations

import csv
import json
from html import escape
from io import StringIO

from pvsyst_auto.contracts.decision import Citation, Ledger


_COLUMNS = (
    "candidate_id,state,screen_rank,estimate_kwh,grid_kwh,delta_grid_kwh,pricing,capex_total,"
    "delta_capex,delta_year1_net_benefit,delta_npv,remaining_constraints,launch_count,verdict,"
    "selected_id,summary"
)


def _cell(value) -> str:
    if value is None:
        return "—"
    return escape(" ".join(str(value).splitlines()), quote=False).replace("|", r"\|")


def _source(citation: Citation | None) -> str:
    if not citation:
        return "—"
    return f"{_cell(citation['source_id'])}, {_cell(citation['locator'])} ({citation['sha256']})"


def _line(*values) -> str:
    return "| " + " | ".join(map(_cell, values)) + " |"


def render_decision(*, ledger: Ledger) -> tuple[str, str]:
    """Return Markdown and CSV in declaration order, preserving the original verdict."""
    study = ledger["study"]
    verdict = ledger["verdict"]
    plan = study["plan"]
    request = plan["request"]
    cost = request.get("cost_evidence")
    grid = request["grid_evidence"]
    usage = study["usage"]
    usable = usage["usable_count"]
    per_trial = usage["launches"] / usable if usable else None
    unit = cost["financial"]["currency"] if cost and verdict["unit"] == "currency" else verdict["unit"]
    lines = [
        f"# Decision: {request['study_id']}", "", ledger["summary"], "",
        f"- Source: {plan['route']} / {study['phase']}, CLI {_cell(plan['cli_build'])}",
        f"- Plan: `{study['plan_sha256']}`",
        f"- Objective: {request['objective']}; scope: {verdict['scope']}; verdict: {verdict['status']}",
        f"- Selected ID: {_cell(verdict['selected_id'])}; tied IDs: {', '.join(verdict['tied_ids']) or '—'}",
        f"- Pending IDs: {', '.join(verdict['pending_ids']) or '—'}",
        f"- Reasons: {', '.join(verdict['reason_codes'])}",
        f"- Margin: {_cell(verdict['margin'])} {unit}; threshold: {_cell(verdict['threshold'])} {unit}",
        f"- Uncertainty (%): {_cell(request['uncertainty_pct'])}; "
        f"basis: {_source(request['uncertainty_basis'])}",
        f"- Launches: {usage['launches']}/{usage['limit']}; remaining: {usage['remaining']}; "
        f"verified: {usage['verified_count']}; usable alternatives: {usable}; "
        f"starts/usable: {_cell(per_trial)}",
        f"- Reused runs: {', '.join(usage['reused_run_ids']) or '—'}; "
        f"active/wait minutes: {_cell(usage['operator_active_minutes'])}/"
        f"{_cell(usage['machine_wait_minutes'])}",
    ]
    if grid:
        lines.append(f"- Grid: {grid['point']}, {grid['limit_kw']} active kW; {_source(grid['approval'])}")
    if cost:
        lines.append(
            f"- Costs: {cost['financial']['currency']}, {cost['financial']['project_life_years']} years; "
            f"tariff: {cost['tariff']['mode']}, {_source(cost['tariff_basis'])}"
        )
        if verdict["unit"] == "currency":
            scale = _cell(cost["npv_scale_amount"])
            lines.append(f"- NPV scale: {scale} {unit}; {_source(cost['scale_basis'])}")
    if verdict["required_evidence"]:
        lines.extend(["", "## Required evidence", ""])
        lines.extend(f"- {_cell(item)}" for item in verdict["required_evidence"])
    lines.extend([
        "", "## Results (deltas relative to base)", "",
        "| ID | State | Screen rank | Estimate kWh | DC kWp | Net grid kWh | Δ kWh | Δ % | Starts |",
        "|---|---|---|---|---|---|---|---|---|",
    ])
    amounts = [
        "", "## Economics", "",
        "| ID | Pricing | CAPEX | Annual OPEX | Year 1 net | NPV | Δ CAPEX | Δ Year 1 net | Δ NPV |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    checks = ["", "## Constraint checks", ""]
    for lock in request["locked_constraints"]:
        checks.append(f"- Locked {_cell(lock['path'])}: `{lock['value_sha256']}`; {_source(lock['basis'])}")
    checks.append("")
    quotes = {quote["candidate_id"]: quote["basis"] for quote in cost["quotes"]} if cost else {}
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(_COLUMNS.split(","))
    for row in study["candidates"]:
        label = row["candidate_id"]
        screen = row["screen"]
        native = row["native"] or {}
        price = row["economics"] or {}
        delta = row["deltas"] or {}
        launches = len(row["launch_ids"])
        lines.append(_line(label, row["state"], screen["rank"], screen["estimate_kwh"], native.get("dc_kwp"),
                           native.get("grid_kwh"), delta.get("grid_kwh"), delta.get("grid_pct"), launches))
        amounts.append(_line(label, price.get("pricing"), price.get("capex_total"), price.get("annual_opex"),
                             price.get("year1_net_benefit"), price.get("npv"), delta.get("capex"),
                             delta.get("year1_net_benefit"), delta.get("npv")))
        checks.append(f"### {label} ({row['state']})\n")
        if native:
            checks.append(f"- {native['point']} ({native['register']}): peak {native['peak_kw']} kW, "
                          f"limit {native['limit_kw']} kW, excess hours: {native['excess_hours']}")
        if label in quotes:
            checks.append(f"- Quote: {_source(quotes[label])}")
        if row["reason_codes"]:
            checks.append(f"- Reasons: {', '.join(row['reason_codes'])}")
        for check in row["constraint_checks"]:
            checks.append(f"- {check['kind']}: {_cell(check['field'])} — {check['status']}; "
                          f"observed: {_cell(check['observed'])}; required: {_cell(check['required'])}; "
                          f"source: {_source(check['source'])}")
        checks.append("")
        remaining = [check for check in row["constraint_checks"] if check["status"] != "passed"]
        writer.writerow([
            label, row["state"], screen["rank"], screen["estimate_kwh"], native.get("grid_kwh"),
            delta.get("grid_kwh"), price.get("pricing"), price.get("capex_total"), delta.get("capex"),
            delta.get("year1_net_benefit"), delta.get("npv"),
            json.dumps(remaining, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            launches, verdict["status"], verdict["selected_id"], ledger["summary"],
        ])
    return "\n".join(lines + amounts + checks), output.getvalue()
