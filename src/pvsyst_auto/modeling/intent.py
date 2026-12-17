"""Low-information ranged DesignIntent evaluation, sensitivity sweeps, and formal simulation gating."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import itertools
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE, ModelingDiagnostic

_VALID_ARCHITECTURES = frozenset(
    ("ground_sheds", "ground_tracker", "ground_dome", "roof_flat_tilted", "roof_flat_dome", "roof_flush")
)
_ECONOMIC_FIELDS = frozenset(
    ("tariff_rate", "capex_per_kw_dc", "opex_per_kw_year", "discount_rate", "yield_uncertainty_pct")
)
_CONSTRAINT_FIELDS = frozenset(("grid_ac_limit_kw", "site_area_m2", "max_budget"))
_HIGH_LEVERAGE_FIELDS = _ECONOMIC_FIELDS | _CONSTRAINT_FIELDS
_LOWER_IS_BETTER = frozenset(("lcoe", "simple_payback_years"))
_METRIC_ALIASES: dict[str, str] = {
    "irr": "irr_pct",
    "annual_yield_kwh": "year1_energy_kwh",
    "specific_yield": "specific_yield_kwh_per_kwp",
}
_DEFAULT_QUESTIONS: dict[str, str] = {
    "tariff_rate": "Confirm the electricity export or self-consumption tariff rate before formal simulation.",
    "capex_per_kw_dc": "Confirm installed turnkey CAPEX per kWp DC for this project.",
    "opex_per_kw_year": "Confirm annual O&M OPEX per kWp DC.",
    "discount_rate": "Confirm project financial discount rate (%).",
    "yield_uncertainty_pct": "Confirm site irradiance / yield uncertainty bounds (%).",
    "grid_ac_limit_kw": "Confirm utility interconnection AC export capacity limit (kW).",
    "site_area_m2": "Confirm usable site/roof parcel area (m2) from survey or CAD.",
    "max_budget": "Confirm total project CAPEX budget ceiling.",
}


@dataclass(frozen=True)
class NormalizedAssumption:
    """Validated, immutable range assumption for sensitivity analysis and gating."""

    field: str
    low: float
    base: float
    high: float
    unit: str | None
    declared_impact: str  # "auto" | "high" | "medium" | "low"
    effective_impact: str  # "high" | "medium" | "low"
    confirmed: bool
    question: str
    arch_target: str | None = None


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _metric_key(rank_by: str) -> str:
    return _METRIC_ALIASES.get(rank_by, rank_by)


def _extract_val(row: dict[str, Any], rank_by: str) -> float | None:
    val = row.get(_metric_key(rank_by))
    return float(val) if _is_num(val) else None


def _sort_rows(rows: list[dict[str, Any]], rank_by: str, orig_pos: dict[str, int]) -> list[dict[str, Any]]:
    def _key(r: dict[str, Any]) -> tuple[int, float, int]:
        v = _extract_val(r, rank_by)
        p = orig_pos.get(r["label"], 0)
        if v is None:
            return (1, 0.0, p)
        return (0, v, p) if rank_by in _LOWER_IS_BETTER else (0, -v, p)

    return sorted(rows, key=_key)


def _competition_ranks(ordered: list[dict[str, Any]], rank_by: str) -> dict[str, int]:
    """Assign joint competition ranks (tied equal metrics share the same rank)."""
    ranks: dict[str, int] = {}
    prev_val: float | None = None
    cur_rank = 0
    for idx, row in enumerate(ordered, start=1):
        val = _extract_val(row, rank_by)
        if val is None:
            continue
        if prev_val is None or abs(val - prev_val) > 1e-9:
            cur_rank = idx
            prev_val = val
        ranks[str(row["label"])] = cur_rank
    return ranks


def _winner_set(rows: list[dict[str, Any]], rank_by: str, orig_pos: dict[str, int]) -> frozenset[str]:
    ordered = _sort_rows(rows, rank_by, orig_pos)
    ranks = _competition_ranks(ordered, rank_by)
    return frozenset(lbl for lbl, rk in ranks.items() if rk == 1)


def _winner_label(rows: list[dict[str, Any]], rank_by: str, orig_pos: dict[str, int]) -> str | None:
    wset = _winner_set(rows, rank_by, orig_pos)
    if not wset:
        return None
    if len(wset) == 1:
        return next(iter(wset))
    return " / ".join(sorted(wset))


def _classify_impact(field: str, low: float, base: float, high: float, declared: str, arch_target: str | None) -> str:
    if declared in ("high", "medium", "low"):
        return declared
    spread = abs(high - low)
    if spread <= 1e-12:
        return "low"
    if field in _CONSTRAINT_FIELDS or arch_target is not None:
        return "high"
    if field == "yield_uncertainty_pct":
        return "high" if spread >= 5.0 else "medium"
    if field == "discount_rate":
        return "high" if spread >= 1.5 else "medium"
    denom = max(abs(base), abs(low), abs(high), 1e-9)
    rel_spread = spread / denom
    if field in _HIGH_LEVERAGE_FIELDS and rel_spread >= 0.05:
        return "high"
    return "medium" if rel_spread >= 0.02 else "low"


def validate_intent_assumptions(
    raw_items: Any,
    *,
    spec: dict[str, Any] | None = None,
) -> tuple[list[NormalizedAssumption], list[ModelingDiagnostic]]:
    """Strictly validate intent_assumptions, resolving effective impact and deterministic base values."""
    diags: list[ModelingDiagnostic] = []
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 16):
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "intent_assumptions",
                "intent_assumptions must be a non-empty list of 1..16 range assumptions.",
            )
        )
        return [], diags

    seen_fields: set[str] = set()
    out: list[NormalizedAssumption] = []
    for idx, item in enumerate(raw_items):
        path = f"intent_assumptions[{idx}]"
        if not isinstance(item, dict):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "Each assumption must be an object."))
            continue
        field = str(item.get("field") or "").strip()
        arch_target: str | None = None
        if field.startswith("architecture_capex."):
            arch_target = field.split(".", 1)[1]
            if arch_target not in _VALID_ARCHITECTURES:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        f"{path}.field",
                        f"Unknown architecture in {field!r}; expected one of {sorted(_VALID_ARCHITECTURES)}.",
                    )
                )
                continue
        elif field not in _ECONOMIC_FIELDS and field not in _CONSTRAINT_FIELDS:
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    f"{path}.field",
                    f"Unsupported assumption field {field!r}; supported fields: {sorted(_ECONOMIC_FIELDS | _CONSTRAINT_FIELDS)} or 'architecture_capex.<architecture>'.",
                )
            )
            continue

        if field in seen_fields:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.field", f"Duplicate assumption field {field!r}."))
            continue
        seen_fields.add(field)

        low_raw, high_raw = item.get("low"), item.get("high")
        if not _is_num(low_raw) or not _is_num(high_raw):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, f"{field!r} requires finite numeric low and high bounds."))
            continue
        low, high = float(low_raw), float(high_raw)
        if low > high:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, f"{field!r} requires low ({low}) <= high ({high})."))
            continue
        if field == "yield_uncertainty_pct" and low < -100.0:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.low", "yield_uncertainty_pct low cannot be below -100%."))
            continue
        base_raw = item.get("base")
        if base_raw is None:
            base = (low + high) / 2.0
        elif _is_num(base_raw):
            base = float(base_raw)
            if not (low <= base <= high):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.base", f"{field!r} base ({base}) must lie within [{low}, {high}]."))
                continue
        else:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.base", f"{field!r} base must be a finite number."))
            continue

        declared = item.get("impact", "auto")
        if declared not in ("auto", "high", "medium", "low"):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.impact", f"Invalid impact {declared!r}."))
            continue
        raw_conf = item.get("confirmed", False)
        if type(raw_conf) is not bool:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.confirmed", f"{field!r} confirmed must be a strict boolean."))
            continue
        confirmed = raw_conf
        if confirmed and isinstance(spec, dict):
            spec_val: float | None = None
            spec_path: str | None = None
            if field == "discount_rate" and isinstance(spec.get("financial"), dict):
                raw_sv = spec["financial"].get("discount_rate_pct")
                if _is_num(raw_sv):
                    spec_val, spec_path = float(raw_sv), "financial.discount_rate_pct"
            elif field == "tariff_rate" and isinstance(spec.get("tariff"), dict):
                t_mode = spec["tariff"].get("mode", "feed_in")
                t_key = "feed_in_tariff" if t_mode == "feed_in" else ("import_tariff" if t_mode == "self_consumption_flat" else None)
                if t_key is not None and _is_num(spec["tariff"].get(t_key)):
                    spec_val, spec_path = float(spec["tariff"][t_key]), f"tariff.{t_key}"
            elif field == "capex_per_kw_dc" and _is_num(spec.get("capex_per_kw_dc")):
                spec_val, spec_path = float(spec["capex_per_kw_dc"]), "capex_per_kw_dc"
            elif field == "opex_per_kw_year" and _is_num(spec.get("opex_per_kw_year")):
                spec_val, spec_path = float(spec["opex_per_kw_year"]), "opex_per_kw_year"
            elif field == "max_budget" and _is_num(spec.get("max_budget")):
                spec_val, spec_path = float(spec["max_budget"]), "max_budget"
            elif field == "grid_ac_limit_kw" and _is_num(spec.get("grid_ac_limit_kw")):
                spec_val, spec_path = float(spec["grid_ac_limit_kw"]), "grid_ac_limit_kw"
            elif field == "site_area_m2" and isinstance(spec.get("site"), dict) and _is_num(spec["site"].get("site_area_m2")):
                spec_val, spec_path = float(spec["site"]["site_area_m2"]), "site.site_area_m2"
            if spec_val is not None:
                if base_raw is not None and abs(base - spec_val) > 1e-6:
                    diags.append(
                        ModelingDiagnostic(
                            PHYSICAL_INFEASIBLE,
                            f"{path}.base",
                            f"Confirmed {field!r} base ({base}) conflicts with {spec_path} ({spec_val}); align spec before simulation.",
                        )
                    )
                    continue
                if not (low <= spec_val <= high):
                    diags.append(
                        ModelingDiagnostic(
                            PHYSICAL_INFEASIBLE,
                            path,
                            f"Confirmed {field!r} range [{low}, {high}] does not cover {spec_path} ({spec_val}); align spec before simulation.",
                        )
                    )
                    continue
        eff_impact = _classify_impact(field, low, base, high, declared, arch_target)
        q_raw = item.get("question")
        default_q = (
            f"Confirm installed CAPEX per kWp DC for architecture '{arch_target}'."
            if arch_target is not None
            else _DEFAULT_QUESTIONS.get(field, f"Confirm site assumption for {field}.")
        )
        question = str(q_raw).strip() if isinstance(q_raw, str) and q_raw.strip() else default_q
        out.append(
            NormalizedAssumption(
                field=field,
                low=low,
                base=base,
                high=high,
                unit=(str(item["unit"]) if isinstance(item.get("unit"), str) and item["unit"].strip() else None),
                declared_impact=declared,
                effective_impact=eff_impact,
                confirmed=confirmed,
                question=question,
                arch_target=arch_target,
            )
        )
    return out, diags


def _evaluate_scenario_rows(
    base_rows: list[dict[str, Any]],
    *,
    spec: dict[str, Any],
    workspace: Path,
    override_field: str | None = None,
    override_val: float | None = None,
    arch_target: str | None = None,
    overrides: list[tuple[str, float, str | None]] | None = None,
) -> list[dict[str, Any]] | None:
    """Re-evaluate all candidate rows together under one or more assumption overrides, or None if unsupported."""
    rank_by = str(spec.get("rank_by", "npv"))
    econ_rank = rank_by if rank_by in ("npv", "irr", "lcoe", "simple_payback_years") else "npv"
    financial = copy.deepcopy(spec["financial"])
    tariff = copy.deepcopy(spec["tariff"])

    active_overrides: list[tuple[str, float, str | None]] = list(overrides or [])
    if override_field is not None and override_val is not None:
        active_overrides.append((override_field, float(override_val), arch_target))
    # Apply global overrides before architecture-specific overrides so joint sweeps are order-independent.
    active_overrides.sort(key=lambda item: 1 if item[2] is not None else 0)

    for ov_field, ov_val, _ in active_overrides:
        if ov_field == "discount_rate":
            financial["discount_rate_pct"] = float(ov_val)
        elif ov_field == "tariff_rate":
            t_mode = tariff.get("mode", "feed_in")
            if t_mode == "feed_in":
                tariff["feed_in_tariff"] = float(ov_val)
            elif t_mode == "self_consumption_flat":
                tariff["import_tariff"] = float(ov_val)
            else:
                return None

    scenarios: list[dict[str, Any]] = []
    yields_by_lbl: dict[str, float] = {}
    capex_by_lbl: dict[str, float] = {}
    required = ("installed_dc_kw", "capex_total", "annual_opex", "year1_energy_kwh")
    for r in base_rows:
        lbl = str(r["label"])
        if not all(_is_num(r.get(key)) for key in required):
            # An incomplete candidate makes the entire winner comparison indeterminate.
            return None
        dc_kw, capex, opex, y1 = (float(r[key]) for key in required)

        for ov_field, ov_val, ov_arch in active_overrides:
            if ov_field == "capex_per_kw_dc":
                capex = max(0.0, float(ov_val) * dc_kw)
            elif ov_arch is not None:
                if str(r.get("architecture")) == ov_arch:
                    capex = max(0.0, float(ov_val) * dc_kw)
            elif ov_field == "opex_per_kw_year":
                opex = max(0.0, float(ov_val) * dc_kw)
            elif ov_field == "yield_uncertainty_pct":
                y1 = max(0.0, y1 * (1.0 + float(ov_val) / 100.0))

        yields_by_lbl[lbl] = y1
        capex_by_lbl[lbl] = capex
        scenarios.append(
            {
                "label": lbl,
                "installed_dc_kw": dc_kw,
                "capex_total": capex,
                "annual_opex": opex,
                "annual_yield_kwh": y1,
            }
        )

    econ = evaluate_economics(
        workspace=workspace,
        scenarios=scenarios,
        financial=financial,
        tariff=tariff,
        rank_by=econ_rank,
    )
    fin_by_lbl = {row["label"]: row["financials"] for row in econ["scenarios"]}
    out_rows: list[dict[str, Any]] = []
    for r in base_rows:
        lbl = str(r["label"])
        dc_kw = float(r["installed_dc_kw"])
        y1 = yields_by_lbl[lbl]
        fin = fin_by_lbl[lbl]
        out_rows.append(
            {
                "label": lbl,
                "architecture": r.get("architecture"),
                "metric_source": r.get("metric_source", "estimated_proxy"),
                "year1_energy_kwh": round(y1, 2),
                "specific_yield_kwh_per_kwp": round(y1 / dc_kw, 2) if dc_kw > 0 else 0.0,
                "capex_total": round(capex_by_lbl[lbl], 2),
                "lcoe": fin["lcoe"],
                "npv": fin["npv"],
                "irr_pct": fin["irr_pct"],
                "simple_payback_years": fin["simple_payback_years"],
            }
        )
    return out_rows


def evaluate_ranged_intent(
    base_rows: list[dict[str, Any]],
    assumptions: list[NormalizedAssumption],
    *,
    spec: dict[str, Any],
    workspace: Path,
    rejected_candidates: list[dict[str, Any]] | None = None,
    store: Any = None,
) -> dict[str, Any]:
    """Run one-at-a-time + bounded joint-corner sensitivity sweeps and rank decision-flipping questions."""
    has_budget_rejected = any(
        "budget" in str(rc.get("reason", "")).lower() or "capex" in str(rc.get("reason", "")).lower()
        for rc in (rejected_candidates or [])
        if isinstance(rc, dict)
    )
    rank_by = str(spec.get("rank_by", "npv"))
    orig_pos = {str(r["label"]): i for i, r in enumerate(base_rows)}
    base_ordered = _sort_rows(base_rows, rank_by, orig_pos)
    base_ranks = _competition_ranks(base_ordered, rank_by)
    base_wset = _winner_set(base_rows, rank_by, orig_pos)
    base_winner = _winner_label(base_rows, rank_by, orig_pos)

    # Track per-candidate metric min/max and joint competition rank min/max across observed OAT scenarios.
    cand_vals: dict[str, list[float]] = {str(r["label"]): [] for r in base_rows}
    cand_ranks: dict[str, list[int]] = {str(r["label"]): [] for r in base_rows}
    cand_base_val: dict[str, float | None] = {}
    cand_meta: dict[str, dict[str, Any]] = {}

    for r in base_ordered:
        lbl = str(r["label"])
        val = _extract_val(r, rank_by)
        cand_base_val[lbl] = val
        cand_meta[lbl] = {"architecture": r.get("architecture"), "metric_source": r.get("metric_source", "estimated_proxy")}
        if val is not None:
            cand_vals[lbl].append(val)
            if lbl in base_ranks:
                cand_ranks[lbl].append(base_ranks[lbl])

    questions: list[dict[str, Any]] = []
    for a in assumptions:
        flips: bool | None = None
        win_low: str | None = base_winner
        win_high: str | None = base_winner
        extra_q: dict[str, Any] = {}
        can_sweep = (a.field in _ECONOMIC_FIELDS or a.arch_target is not None) and bool(base_rows)
        can_constraint_sweep = (a.field in _CONSTRAINT_FIELDS) and (store is not None)
        if can_constraint_sweep:
            from pvsyst_auto.workflows._design_plan import re_evaluate_constraint_scenario
            low_sc = re_evaluate_constraint_scenario(store, spec=spec, field=a.field, value=a.low)
            high_sc = re_evaluate_constraint_scenario(store, spec=spec, field=a.field, value=a.high)
            if low_sc is not None and high_sc is not None:
                low_rows_c = low_sc["rows"]
                high_rows_c = high_sc["rows"]
                low_wset = _winner_set(low_rows_c, rank_by, orig_pos) if low_rows_c else frozenset()
                high_wset = _winner_set(high_rows_c, rank_by, orig_pos) if high_rows_c else frozenset()
                win_low = _winner_label(low_rows_c, rank_by, orig_pos) if low_rows_c else None
                win_high = _winner_label(high_rows_c, rank_by, orig_pos) if high_rows_c else None
                if not base_wset or not low_wset or not high_wset:
                    flips = None
                else:
                    flips = (low_wset != base_wset) or (high_wset != base_wset) or (low_wset != high_wset)
                capacities = [
                    {str(r["label"]): r.get("installed_dc_kw") for r in rows}
                    for rows in (base_rows, low_rows_c, high_rows_c)
                ]
                cap_changed: bool | None = None
                if all(_is_num(v) for group in capacities for v in group.values()):
                    cap_changed = not (capacities[0] == capacities[1] == capacities[2])
                extra_q["capacity_changed"] = cap_changed
                low_binds = sorted({str(r.get("binding_constraint")) for r in low_rows_c if r.get("binding_constraint")})
                high_binds = sorted({str(r.get("binding_constraint")) for r in high_rows_c if r.get("binding_constraint")})
                if low_binds:
                    extra_q["binding_constraints_at_low"] = low_binds
                if high_binds:
                    extra_q["binding_constraints_at_high"] = high_binds
                if cap_changed is False:
                    extra_q["capacity_note"] = (
                        f"Installed DC capacity remained unchanged across [{a.low}, {a.high}] "
                        f"(binding constraints: low={low_binds or ['other']}, high={high_binds or ['other']})."
                    )
                for sc_rows in (low_rows_c, high_rows_c):
                    for sr in sc_rows:
                        lbl = str(sr["label"])
                        if lbl not in orig_pos:
                            orig_pos[lbl] = len(orig_pos)
                            cand_vals[lbl] = []
                            cand_ranks[lbl] = []
                            cand_base_val[lbl] = None
                            cand_meta[lbl] = {
                                "architecture": sr.get("architecture"),
                                "metric_source": sr.get("metric_source", "estimated_proxy"),
                            }
                    sc_ord = _sort_rows(sc_rows, rank_by, orig_pos)
                    sc_ranks = _competition_ranks(sc_ord, rank_by)
                    for sr in sc_ord:
                        lbl = str(sr["label"])
                        sv = _extract_val(sr, rank_by)
                        if sv is not None:
                            cand_vals[lbl].append(sv)
                            if lbl in sc_ranks:
                                cand_ranks[lbl].append(sc_ranks[lbl])
        elif can_sweep:
            win_low = win_high = None
            low_rows = _evaluate_scenario_rows(
                base_rows, spec=spec, workspace=workspace,
                override_field=a.field, override_val=a.low, arch_target=a.arch_target,
            )
            high_rows = _evaluate_scenario_rows(
                base_rows, spec=spec, workspace=workspace,
                override_field=a.field, override_val=a.high, arch_target=a.arch_target,
            )
            if low_rows is not None and high_rows is not None:
                raw_budget = spec.get("max_budget")
                budget_limit = (
                    float(raw_budget)
                    if _is_num(raw_budget)
                    and float(raw_budget) > 0.0
                    and (a.field == "capex_per_kw_dc" or a.arch_target is not None)
                    else None
                )
                if budget_limit is not None and has_budget_rejected:
                    flips = None
                    win_low = None
                    win_high = None
                else:
                    eff_low = (
                        [sr for sr in low_rows if float(sr["capex_total"]) <= budget_limit + 1e-6]
                        if budget_limit is not None
                        else low_rows
                    )
                    eff_high = (
                        [sr for sr in high_rows if float(sr["capex_total"]) <= budget_limit + 1e-6]
                        if budget_limit is not None
                        else high_rows
                    )
                    low_wset = _winner_set(eff_low, rank_by, orig_pos)
                    high_wset = _winner_set(eff_high, rank_by, orig_pos)
                    win_low = _winner_label(eff_low, rank_by, orig_pos)
                    win_high = _winner_label(eff_high, rank_by, orig_pos)
                    if not base_wset or not low_wset or not high_wset:
                        flips = None  # indeterminate loss of finite/feasible winner
                    else:
                        flips = (low_wset != base_wset) or (high_wset != base_wset) or (low_wset != high_wset)
                    if budget_limit is not None and flips is False:
                        if len(eff_low) != len(low_rows) or len(eff_high) != len(high_rows):
                            flips = None
                    for sc_rows in (eff_low, eff_high):
                        sc_ord = _sort_rows(sc_rows, rank_by, orig_pos)
                        sc_ranks = _competition_ranks(sc_ord, rank_by)
                        for sr in sc_ord:
                            lbl = str(sr["label"])
                            sv = _extract_val(sr, rank_by)
                            if sv is not None:
                                cand_vals[lbl].append(sv)
                                if lbl in sc_ranks:
                                    cand_ranks[lbl].append(sc_ranks[lbl])
        questions.append(
            {
                "field": a.field,
                "impact": a.effective_impact,
                "confirmed": a.confirmed,
                "flips_winner": flips,
                "winner_at_low": win_low,
                "winner_at_high": win_high,
                "low": a.low,
                "base": a.base,
                "high": a.high,
                **({"unit": a.unit} if a.unit else {}),
                **extra_q,
                "question": a.question,
            }
        )

    # Deterministic priority order: winner-flipping first, then indeterminate, then unconfirmed, then high impact, then field name.
    def _q_sort_key(q: dict[str, Any]) -> tuple[int, bool, bool, str]:
        flip_prio = 0 if q["flips_winner"] is True else (1 if q["flips_winner"] is None else 2)
        return (flip_prio, q["confirmed"], q["impact"] != "high", q["field"])

    questions.sort(key=_q_sort_key)

    ranged_options: list[dict[str, Any]] = []
    seen_labels: list[str] = [str(r["label"]) for r in base_ordered]
    for lbl in orig_pos:
        if lbl not in seen_labels:
            seen_labels.append(lbl)
    for lbl in seen_labels:
        vals = cand_vals[lbl]
        ranks = cand_ranks[lbl]
        ranged_options.append(
            {
                "label": lbl,
                "architecture": cand_meta[lbl]["architecture"],
                "metric_source": cand_meta[lbl]["metric_source"],
                "rank_by": rank_by,
                "base_value": round(cand_base_val[lbl], 4) if cand_base_val[lbl] is not None else None,
                "low_value": round(min(vals), 4) if vals else None,
                "high_value": round(max(vals), 4) if vals else None,
                "rank_range": [min(ranks), max(ranks)] if ranks else None,
                "can_win": (1 in ranks) if ranks else False,
                "sweep_scope": "one_at_a_time_sampled",
            }
        )

    blocking_fields = [
        q["field"]
        for q in questions
        if (not q["confirmed"]) and (q["impact"] == "high" or q["flips_winner"] is True or q["flips_winner"] is None)
    ]
    # Check joint corners when 2..4 unconfirmed non-blocking sweepable assumptions remain so combined
    # low/medium shifts cannot flip the winner silently; >4 unconfirmed sweepable assumptions block explicitly.
    non_blocking_unconf = [
        a for a in assumptions
        if (not a.confirmed) and a.field not in set(blocking_fields)
        and (a.field in _ECONOMIC_FIELDS or a.arch_target is not None)
    ]
    joint_flip_detected = False
    joint_not_exhaustive = False
    if len(non_blocking_unconf) > 4:
        joint_not_exhaustive = True
        for a in non_blocking_unconf:
            blocking_fields.append(a.field)
    elif 2 <= len(non_blocking_unconf) <= 4 and base_rows and base_wset:
        for combo in itertools.product(*(((a.field, a.low, a.arch_target), (a.field, a.high, a.arch_target)) for a in non_blocking_unconf)):
            j_rows = _evaluate_scenario_rows(base_rows, spec=spec, workspace=workspace, overrides=list(combo))
            if j_rows is None or _winner_set(j_rows, rank_by, orig_pos) != base_wset:
                joint_flip_detected = True
                break
        if joint_flip_detected:
            for a in non_blocking_unconf:
                blocking_fields.append(a.field)

    unconfirmed_count = sum(1 for a in assumptions if not a.confirmed)
    intent_status = {
        "total_assumptions": len(assumptions),
        "confirmed_count": len(assumptions) - unconfirmed_count,
        "unconfirmed_count": unconfirmed_count,
        "unconfirmed_blocking_fields": blocking_fields,
        "ready_for_formal_simulation": len(blocking_fields) == 0,
        "sweep_scope": "one_at_a_time_plus_joint_corners",
        "joint_flip_detected": joint_flip_detected,
        "joint_sensitivity_not_exhaustive": joint_not_exhaustive,
    }
    return {
        "ranged_options": ranged_options,
        "decision_flipping_questions": questions,
        "intent_status": intent_status,
        "unconfirmed_assumptions": [q for q in questions if q["field"] in set(blocking_fields)],
    }
