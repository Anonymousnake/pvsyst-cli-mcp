"""Separate engineering eligibility from financial rank in the design selector."""
from __future__ import annotations

from pathlib import Path

from pvsyst_auto.contracts.selector import SelectorCandidateGate, SelectorGateDecision
from pvsyst_auto.engineering.diagnostics import diagnose_simulation_csv
from pvsyst_auto.engineering.verification_gate import merge_verification_gates
from pvsyst_auto.workflows._run_evidence import evaluate_run_gate


def _flag_text(flag):
    return ": ".join(dict.fromkeys(str(flag[k]) for k in ("code", "message") if flag.get(k)))


def _csv_diagnostics(path, store, project, variant):
    # Context adds variant-aware checks. A stub store or missing variant must
    # not hide faults that can be detected from the CSV alone.
    if store is not None and project and variant and hasattr(store, "inspect_parameters"):
        try:
            return diagnose_simulation_csv(path, store=store, project=project, variant=variant)
        except (ValueError, OSError, KeyError):
            pass
    return diagnose_simulation_csv(path)


def evaluate_selector_candidate_gate(
    sim_result: dict, *, store=None, project: str | None = None, variant: str | None = None,
    csv_path: Path | None = None,
) -> SelectorCandidateGate:
    label = str(sim_result.get("label") or project or "")
    blockers, warnings = [], []
    attached = sim_result.get("verification_gate") or {}
    if sim_result.get("native_consumption_verified") is False:
        blockers.append("native_consumption_verified=False")
    if sim_result.get("status") == "needs_review":
        warnings.append("Simulation status is needs_review")
    if sim_result.get("allow_investment_conclusion") is False or attached.get("allow_investment_conclusion") is False:
        blockers.append("allow_investment_conclusion=False")

    evidence = [d for k in ("diagnostics", "physical_diagnostics")
                if isinstance(d := sim_result.get(k), dict)]
    if csv_path is not None:
        try:
            evidence.append(_csv_diagnostics(csv_path, store, project, variant))
        except (ValueError, OSError):
            warnings.append("CSV diagnostics unavailable; review preliminary result")

    # Seed with neutral evidence so an attached gate can tighten, but never
    # clear, native findings. Missing diagnostics alone isn't a red flag.
    gate = {"verdict_en": "", "verdict_zh": ""}
    for d in evidence:
        findings = [f for f in (d.get("findings") or d.get("top_findings") or ()) if isinstance(f, dict)]
        severe = [f for f in findings if str(f.get("severity")).lower() in ("critical", "high")]
        blockers.extend(_flag_text(f) or "High-severity diagnostic" for f in severe)
        severity = str(d.get("max_severity") or d.get("severity") or "").lower()
        if severity in ("critical", "high") and not severe:
            blockers.append(f"Diagnostic severity: {severity}")
        evaluated = evaluate_run_gate(
            {**d, "findings": findings}, store=store, project=project, variant=variant,
            csv_path=csv_path, provenance=sim_result.get("provenance"),
        )
        gate = merge_verification_gates(gate, evaluated)
    gate = merge_verification_gates(gate, attached)
    blockers.extend(_flag_text(f) for f in gate["red_flags"])
    warnings.extend(_flag_text(f) for f in gate["yellow_flags"])
    warnings.extend(gate["assumptions_disclosure"])
    red_count = int(attached.get("red_count") or 0)
    yellow_count = int(attached.get("yellow_count") or 0)
    if red_count > 0 and not gate["red_flags"]:
        blockers.append(f"verification_gate.red_count={red_count}")
    if (yellow_count or attached.get("traffic_light") == "yellow" or gate["traffic_light"] == "yellow") and not warnings:
        warnings.append("Verification gate is preliminary")
    blockers = tuple(dict.fromkeys(blockers))
    warnings = tuple(dict.fromkeys(warnings))
    return SelectorCandidateGate(label, not blockers, "red" if blockers else "yellow" if warnings else "green",
                                 max(red_count, len(blockers)), max(yellow_count, len(warnings)), blockers, warnings)


def select_gated_winner(
    table_rows: list[dict], gates_by_label: dict[str, SelectorCandidateGate], *,
    rank_by: str, any_defined: bool,
) -> tuple[dict | None, SelectorGateDecision]:
    """Annotate rows in their already sorted numeric order, without changing ranks."""
    numeric_top = table_rows[0]["label"] if table_rows and any_defined else None
    winner = None
    gates = []
    metric = {"irr": "irr_pct", "annual_yield_kwh": "year1_energy_kwh",
              "specific_yield": "specific_yield_kwh_per_kwp"}.get(rank_by, rank_by)
    for row in table_rows:
        gate = gates_by_label[row["label"]]
        gates.append(gate)
        role = "diagnostic_only"
        if gate.eligible:
            role = "eligible_alternative"
            # A rank-only projection may omit the metric; an explicitly undefined
            # metric (e.g. IRR) cannot win even if another candidate has one.
            if any_defined and winner is None and (metric not in row or row[metric] is not None):
                role = "recommended"
                winner = row
        row.update(gate_eligible=gate.eligible, confidence_tier=gate.confidence_tier,
                   gate_blockers=list(gate.blockers), recommendation_role=role)

    blocked = numeric_top is not None and not gates[0].eligible
    reason = None
    if blocked:
        blockers = "; ".join(gates[0].blockers) or "failed verification"
        reason = f"Numeric leader {numeric_top} by {rank_by} withheld: {blockers}. "
        reason += (f"Recommended {winner['label']} instead." if winner is not None else
                   f"No eligible candidate has a defined {rank_by}; comparison is diagnostic only.")
    elif winner is None:
        reason = f"No defined {rank_by} for an eligible candidate; no recommendation."
    return winner, SelectorGateDecision(numeric_top, winner["label"] if winner is not None else None,
                                        blocked, winner is None, reason, tuple(gates))
