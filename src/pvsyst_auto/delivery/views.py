"""Project engineering observations, assumptions and comparison results for display."""

from dataclasses import asdict
from datetime import datetime, timezone
from math import fsum
import re

from .. import domain


ROUTING_SITE_CHECK = "请现场核实候选位置可用性及施工通道。"
_DIGEST = re.compile("[0-9a-fA-F]{64}")
_KINDS = ("document_fact", "user_assumption", "system_default")
_METRICS = ("dc_kwp", "ac_kw", "grid_kwh", "useful_yield_kwh", "specific_yield", "pr", "monthly_kwh", "clipping_kwh",
            "current_limit_kwh", "curtailment_kwh", "inverter_loss_kwh", "shading_irradiance_kwh_m2",
            "electrical_shading_kwh", "soiling_loss_kwh_m2", "bifacial_rear_kwh_m2", "ac_ohmic_loss_kwh",
            "mv_transformer_loss_kwh", "hv_transformer_loss_kwh", "mv_ohmic_loss_kwh", "hv_ohmic_loss_kwh",
            "ac_energy_balance_kwh", "ac_energy_balance_ok", "findings")
_FINANCIAL = ("currency", "capex", "annual_opex", "year1_revenue", "year1_net_cashflow", "simple_payback_years",
              "npv", "irr_pct", "lcoe", "cashflows", "defaults", "assumptions", "warnings")
_AC_CHANNELS = ("EACOhmL", "EMVOhmL", "EMVTrfL", "EHVOhmL", "EHVTrfL")
_STORAGE = {"E_User": "load_kwh", "EFrGrid": "grid_import_kwh", "EDirUse": "direct_solar_kwh",
            "EBatCh": "battery_charge_kwh", "EBatDis": "battery_discharge_kwh",
            "CL_Chrg": "charger_loss_kwh", "CL_InvB": "battery_inverter_loss_kwh"}
_STORAGE_METRICS = (*_STORAGE.values(), "self_consumption_ratio", "autarky_ratio")


def display_text(value):
    return _DIGEST.sub("…", str(value))


def _storage_observations(totals):
    values = {key: totals[channel] for channel, key in _STORAGE.items() if channel in totals}
    supplied = None
    if "EDirUse" in totals or "EBatDis" in totals:
        supplied = totals.get("EDirUse", 0.0) + totals.get("EBatDis", 0.0) - totals.get("CL_InvB", 0.0)
    elif "E_User" in totals and "EFrGrid" in totals:
        supplied = totals["E_User"] - totals["EFrGrid"] - totals.get("E_Miss", 0.0)
    if supplied is not None and totals.get("E_User", 0) > 0:
        values["autarky_ratio"] = supplied / totals["E_User"]
    if supplied is not None and totals.get("EOutInv", 0) > 0:
        values["self_consumption_ratio"] = supplied / totals["EOutInv"]
    return values


def _monthly(receipt, grid):
    output = receipt.execution.output
    ledger = receipt.execution.model.spec.ledger
    offsets = {f.normalized for f in ledger.facts if f.field == "utc_offset_minutes" and f.fact_id in ledger.resolved_ids}
    offset = next(iter(offsets), 0) if len(offsets) <= 1 else 0
    months = [[] for _ in range(12)]
    for index, sample in enumerate(grid):
        stamp = output.start_utc + index * output.cadence_seconds + offset * 60
        months[datetime.fromtimestamp(stamp, timezone.utc).month - 1].append(sample)
    return list(map(fsum, months))


def _ac_balance(totals):
    # Local loads and charging draw inverter output before it reaches the export meter.
    if "EBatCh" in totals or "E_User" in totals:
        return None
    channels = (*_AC_CHANNELS, "EGrdLim")
    if "EOutInv" in totals and any(key in totals for key in channels):
        network_loss = sum(totals.get(key, 0) for key in channels)
        return totals["EOutInv"] - network_loss - totals["E_Grid"]
    return None


def _useful_energy_kwh(totals):
    """Count export and on-site solar supply once, excluding unmet load (E_Miss)."""
    grid = totals.get("E_Grid")
    if grid is None:
        return None
    if "EDirUse" in totals or "EBatDis" in totals:
        return grid + totals.get("EDirUse", 0.0) + totals.get("EBatDis", 0.0) - totals.get("CL_InvB", 0.0)
    if "E_User" in totals and "EFrGrid" in totals:
        return grid + (totals["E_User"] - totals["EFrGrid"] - totals.get("E_Miss", 0.0))
    return grid


def _observations(receipt, dc_kwp):
    output = receipt.execution.output
    series = {s.variable: s.samples for s in receipt.readback.series}
    # Native readback supplies interval energy in kWh, while GlobInc is still in W/m2.
    totals = {key: fsum(samples) for key, samples in series.items()}
    storage = _storage_observations(totals)
    useful = _useful_energy_kwh(totals)
    if useful is None:
        return storage
    specific = useful / dc_kwp if dc_kwp and dc_kwp > 0 else None
    solar = totals.get("GlobInc", 0) * output.cadence_seconds / 3600000
    loss = None
    if "EArray" in totals and "EOutInv" in totals:
        loss = totals["EArray"] - totals["EOutInv"]
    incident = totals.get("GlobInc")
    shaded = totals.get("GlobShd")
    balance = _ac_balance(totals)
    tolerance = max(0.05, 0.0005 * len(series["E_Grid"]))
    return dict(storage, grid_kwh=totals["E_Grid"], monthly_kwh=_monthly(receipt, series["E_Grid"]),
                useful_yield_kwh=useful, specific_yield=specific,
                pr=specific / solar if specific is not None and solar > 0 else None,
                clipping_kwh=totals.get("IL_Pmax"), current_limit_kwh=totals.get("IL_Imax"),
                curtailment_kwh=totals.get("EGrdLim"), inverter_loss_kwh=loss,
                shading_irradiance_kwh_m2=(max(0, incident - shaded) * output.cadence_seconds / 3600000
                                          if incident is not None and shaded is not None else None),
                electrical_shading_kwh=totals.get("ShdElec"),
                soiling_loss_kwh_m2=(totals["SlgLoss"] * output.cadence_seconds / 3600000
                                    if "SlgLoss" in totals else None),
                bifacial_rear_kwh_m2=(totals["GlobBak"] * output.cadence_seconds / 3600000
                                     if "GlobBak" in totals else None),
                ac_ohmic_loss_kwh=totals.get("EACOhmL"), mv_transformer_loss_kwh=totals.get("EMVTrfL"),
                hv_transformer_loss_kwh=totals.get("EHVTrfL"), mv_ohmic_loss_kwh=totals.get("EMVOhmL"),
                hv_ohmic_loss_kwh=totals.get("EHVOhmL"), ac_energy_balance_kwh=balance,
                ac_energy_balance_ok=balance is None or abs(balance) <= tolerance)


def _capacity(model):
    ledger = model.spec.ledger
    ratings = {f.applicability: f.normalized for f in ledger.facts
               if f.field == "rated_power" and f.fact_id in ledger.resolved_ids}
    strings = model.spec.wiring.topology.strings
    if all(item.module_model in ratings for item in strings):
        return fsum(ratings[item.module_model] * item.module_count for item in strings) / 1000
    return None


def _study_rows(decision):
    receipts = {item.candidate_id: item.receipt for item in decision.receipts}
    prices = {item.run_id: item for item in decision.settlement}
    for item in decision.plan.candidates:
        model = item.model
        row = dict(candidate_id=item.candidate_id, dc_kwp=_capacity(model), status="待运行")
        if not model.feasible:
            row.update(status="不可行", warnings=[finding.detail for finding in model.findings
                                                if finding.status == "hard_infeasible"])
        if receipt := receipts.get(item.candidate_id):
            row.update(_observations(receipt, row["dc_kwp"]), status="已完成")
            if price := prices.get(receipt.run_id):
                row.update(currency=price.currency, amount_minor=price.amount_minor,
                           incremental_npv_minor=price.incremental_npv_minor)
        yield row


def _document_facts(ledger):
    documents = {doc.logical_id: doc.display_name for doc in ledger.documents}
    selected = set(ledger.resolved_ids) - {item.fact_id for item in ledger.derivations}
    for fact in ledger.facts:
        if fact.fact_id in selected and fact.source_id in documents:
            yield domain.InputProvenance(fact.field, str(fact.normalized), "document_fact",
                                         documents[fact.source_id], fact.locator)


def _metrics(source, key, single):
    if not source:
        return {}
    if isinstance(source.get(key), dict):
        return source[key]
    return source if single else {}


def _optional_fields(run, observed):
    values = {key: observed[key] for key in _STORAGE_METRICS if key in observed}
    values.update({key: run[key] for key in ("bess", "bom", "routing") if isinstance(run.get(key), dict)})
    return values


def specific_yield_from_energy(row):
    energy = row["useful_yield_kwh"] if row["useful_yield_kwh"] is not None else row["grid_kwh"]
    dc_kwp = row["dc_kwp"]
    return energy / dc_kwp if energy is not None and dc_kwp and dc_kwp > 0 else None


def _row(run, index, single, economics, diagnostics):
    key = str(run.get("candidate_id") or run.get("run_id") or run.get("name") or f"方案 {index}")
    observed = {**_metrics(diagnostics, key, single), **(run.get("diagnostics") or {}), **run}
    financial = {**_metrics(economics, key, single), **(run.get("economics") or {})}
    notices = [*(run.get("warnings") or ()), *(financial.get("warnings") or ())]
    financial.update(run)
    row = dict(candidate_id=key, name=run.get("name") or key, status=run.get("status"),
               amount_minor=run.get("amount_minor"), incremental_npv_minor=run.get("incremental_npv_minor"))
    row.update({field: observed.get(field) for field in _METRICS})
    row.update({field: financial.get(field) for field in _FINANCIAL})
    row.update(_optional_fields(run, observed))
    row["warnings"] = notices
    if row["specific_yield"] is None:
        row["specific_yield"] = specific_yield_from_energy(row)
    return row


def _disclosures(rows, provenance, warnings):
    messages = list(warnings)
    inputs = [asdict(item) for item in provenance]
    has_opex = any(item.parameter in ("annual_opex", "pricing.annual_opex") for item in provenance)
    for row in rows:
        prefix = row["name"] + " · " if len(rows) > 1 else ""
        messages.extend(prefix + str(item) for item in row["warnings"] or ())
        if has_opex:
            continue
        for default in row["defaults"] or ():
            inputs.append(dict(parameter=prefix + "annual_opex", value=row["annual_opex"],
                               kind="system_default", source=str(default), note=row["currency"]))
    inputs.sort(key=lambda item: _KINDS.index(item["kind"]))
    return inputs, list(dict.fromkeys(messages))


def _routing_disclosures(rows, comparison, provenance, unverified_items):
    checks = list(unverified_items)
    if comparison:
        origins = (domain.InputProvenance(**item) for item in comparison.get("provenance", ()))
        provenance = tuple(dict.fromkeys((*provenance, *origins)))
        checks.extend(comparison.get("unverified_items", ()))
    routed = [row for row in rows if "routing" in row]
    for row in routed:
        checks.extend(f"{row['name']} · {item}" for item in row["routing"].get("unverified_items", ()))
    if routed:
        # The routing section shows the common check once, including when a candidate supplied it.
        sites = (*routed, *(comparison.get("candidates") or ()))
        common = {f"{site.get('name')} · {ROUTING_SITE_CHECK}" for site in sites}
        common.add(ROUTING_SITE_CHECK)
        checks = [item for item in checks if item not in common]
        if not checks:
            checks.append("候选位置与施工通道（详见路由搜索范围与待核实边界）")
    return provenance, list(dict.fromkeys(checks))


def build_views(
    study: domain.StudyArtifact | None = None,
    *,
    study_id: str = "study",
    runs: tuple[dict[str, object], ...] = (),
    comparison: dict[str, object] | None = None,
    routing_comparison: dict[str, object] | None = None,
    economics: dict[str, object] | None = None,
    diagnostics: dict[str, object] | None = None,
    provenance: tuple[domain.InputProvenance, ...] = (),
    unverified_items: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
) -> dict[str, object]:
    """Keep the original provenance category. Only explicit defaults enter the default group."""
    if study is not None:
        domain.require(type(study) is domain.StudyArtifact, "expected sealed study")
        decision = study.adjudication
        ledger = decision.plan.policy.ledger
        if study_id == "study":
            study_id = ledger.scope
        runs = runs or tuple(_study_rows(decision))
        provenance = provenance or tuple(_document_facts(ledger))
        unverified_items = (*unverified_items, *ledger.gaps)
        outcome = asdict(decision.outcome)
        outcome.pop("holds", None)
        comparison = dict(objective=decision.plan.policy.objective, outcome=type(decision.outcome).__name__, **outcome)
    if not runs and (economics or diagnostics):
        runs = (dict(candidate_id=study_id),)
    rows = [_row(run, i, len(runs) == 1, economics, diagnostics) for i, run in enumerate(runs, 1)]
    notices = (comparison or {}).get("warnings") or ()
    provenance, checks = _routing_disclosures(rows, routing_comparison or {}, provenance, unverified_items)
    inputs, messages = _disclosures(rows, provenance, (*warnings, *notices))
    views = dict(study_id=study_id, runs=rows, provenance=inputs, comparison=comparison or {},
                 unverified_items=checks, warnings=messages)
    if routing_comparison:
        views["routing_comparison"] = routing_comparison
    return views
