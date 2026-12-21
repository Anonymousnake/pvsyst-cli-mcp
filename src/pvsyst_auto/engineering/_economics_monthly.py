"""Month-end PV projections and explicit marginal comparisons. No API dependency."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._economics_helpers import (
    format_multi_root_warning, resolve_irr, resolve_year_opex,
)
from pvsyst_auto.engineering._economics_monthly_bankable import (
    bisect_break_even_capex, bisect_break_even_yield, settle_bankable_monthly,
)
from pvsyst_auto.engineering._economics_monthly_risk import _validate_demand_charge
from pvsyst_auto.engineering._economics_monthly_bess import resolve_calendar_bess
from pvsyst_auto.engineering._economics_monthly_tou import (
    demand_peaks, peak_reduction,
    CSV_REQUIRED, external_profile, load_curves, load_settle, load_yield_root,
    settle_monthly_tou_profile, validate_phase_tou_periods,
)
from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.results import IRRAD_UNIT_KIND, RegularResultCsv
from pvsyst_auto.validation import finite_number


def _date(value: Any, field: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value):
        raise ValueError(f"{field} must be YYYY-MM")
    return int(value[:4]) * 12 + int(value[5:]) - 1


def _check_fields(obj: Any, fields: str, name: str) -> None:
    if not isinstance(obj, dict):
        raise ValueError(f"{name} must be an object")
    unknown = set(obj).difference(fields.split())
    if unknown:
        raise ValueError(f"Unexpected {name} fields: {unknown}")


def prepare_calendar(calendar: dict | None, financial: dict | None, tariff: dict | None,
                     scenarios: list[dict] | None, **unsupported: Any) -> dict | None:
    if calendar is None:
        return None
    _check_fields(calendar, "commissioning_month end_month discounting allow_annual_uniform_split "
                  "revenue_deduction_pct phases load_profile_csv demand_charge", "calendar")
    load_name = calendar.get("load_profile_csv")
    if load_name is not None:
        safe_filename(load_name, ".csv")
    dc = calendar.get("demand_charge")
    if dc is not None:
        if load_name is None:
            raise ValueError("calendar.demand_charge requires calendar.load_profile_csv")
        _check_fields(dc, "billing_mode demand_rate_per_kw_month months power_factor "
                      "capacity_rate_per_kva_month contract_capacity_kva", "calendar.demand_charge")
        dc = _validate_demand_charge(dc)
    fin, tar = financial or {}, tariff or {}
    if not isinstance(fin, dict) or not isinstance(tar, dict):
        raise ValueError("financial and tariff must be objects")
    # VAT, CIT and financing are handled by the bankable monthly state machine.
    has_positive_battery = any(
        isinstance(sc, dict) and sc.get("battery_kwh") is not None
        and finite_number(sc["battery_kwh"], "battery_kwh", minimum=0.0) > 0.0
        for sc in (scenarios or ())
    )
    if fin.get("bess_augmentation") is not None and not has_positive_battery:
        unsupported["financial.bess_augmentation"] = fin.get("bess_augmentation")
    for key in ("revenue_stacking",):
        unsupported[f"financial.{key}"] = fin.get(key)
    for key in ("tou_schedule", "spot_price", "demand_charge"):
        unsupported[f"tariff.{key}"] = tar.get(key)
    for key, value in unsupported.items():
        if value is not None:
            raise ValueError(f"calendar does not support {key}")
    if tar.get("mode") in ("tou", "spot"):
        raise ValueError("calendar does not support tariff.mode tou/spot")
    for sc in scenarios or ():
        if not isinstance(sc, dict):
            raise ValueError("calendar scenarios must be objects")
        if sc.get("battery_kwh") is not None and finite_number(sc["battery_kwh"], "battery_kwh") > 0:
            if not any(sc.get(key) for key in ("csv_name", "csv_path", "csv_names", "csv_paths")):
                raise ValueError("calendar positive battery_kwh requires an hourly CSV (csv_name/csv_path/csv_names/csv_paths)")
        if sc.get("reference_ghi_kwh_m2") is not None:
            if finite_number(sc["reference_ghi_kwh_m2"], "reference_ghi_kwh_m2") <= 0:
                raise ValueError("reference_ghi_kwh_m2 must be positive")
    life = fin.get("project_life_years", 25)
    if type(life) is not int or not 1 <= life <= 50:
        raise ValueError("financial.project_life_years must be an integer in 1..50")
    if calendar.get("discounting", "month_end") != "month_end":
        raise ValueError("calendar.discounting must be month_end")
    uniform = calendar.get("allow_annual_uniform_split", False)
    if type(uniform) is not bool:
        raise ValueError("calendar.allow_annual_uniform_split must be a strict boolean")
    deduction = finite_number(calendar.get("revenue_deduction_pct", 0), "calendar.revenue_deduction_pct",
                              minimum=0, maximum=50)
    start = _date(calendar.get("commissioning_month"), "calendar.commissioning_month")
    end = start + life * 12 - 1
    if calendar.get("end_month") is not None:
        end = _date(calendar["end_month"], "calendar.end_month")
    if not 1 <= end - start + 1 <= life * 12 or end >= 120000:
        raise ValueError("calendar.end_month outside project life or YYYY-MM range")
    phases = calendar.get("phases")
    if not isinstance(phases, list) or not 1 <= len(phases) <= 12:
        raise ValueError("calendar.phases requires 1..12 entries")
    cursor = start
    plan = []
    for i, phase in enumerate(phases):
        name = f"calendar.phases[{i}]"
        _check_fields(phase, "through mode label feed_in_tariff import_tariff "
                      "self_consumption_ratio tariff_escalation_pct tou_periods", name)
        last = i == len(phases) - 1
        through = phase.get("through")
        stop = end if through is None and last else _date(through, f"{name}.through")
        if stop < cursor or cursor > end or (last and stop < end) or (not last and stop >= end):
            raise ValueError(f"{name}.through must give ordered phases covering the calendar horizon")
        mode = phase.get("mode", "feed_in")
        if mode not in ("feed_in", "self_consumption_flat", "tou"):
            raise ValueError(f"unsupported {name}.mode")
        ratio = phase.get("self_consumption_ratio")
        if ratio is not None and load_name is not None:
            raise ValueError("calendar.phases[].self_consumption_ratio cannot be combined with calendar.load_profile_csv")
        if ratio is not None or (mode == "self_consumption_flat" and load_name is None):
            ratio = finite_number(ratio, f"{name}.self_consumption_ratio", minimum=0, maximum=1)
        share = (ratio or 0.) if mode == "self_consumption_flat" else 0.0
        feed = finite_number(phase.get("feed_in_tariff", 0), f"{name}.feed_in_tariff", minimum=0)
        buy = finite_number(phase.get("import_tariff", 0), f"{name}.import_tariff", minimum=0)
        periods = phase.get("tou_periods")
        if mode == "tou":
            periods = validate_phase_tou_periods(periods, import_tariff=buy, feed_in_tariff=feed,
                                                 name=f"{name}.tou_periods")
        elif periods is not None:
            raise ValueError(f"{name}.tou_periods requires mode=tou")
        escalation = phase.get("tariff_escalation_pct")
        if escalation is not None:
            escalation = finite_number(escalation, f"{name}.tariff_escalation_pct")
        label = phase.get("label")
        if label is not None and not isinstance(label, str):
            raise ValueError(f"{name}.label must be a string")
        plan.append(dict(label=label or f"phase_{i + 1}", mode=mode, start=cursor, stop=min(stop, end),
                         price=None if mode == "tou" else (share * buy + (1 - share) * feed) * (1 - deduction / 100),
                         tou_periods=periods, import_tariff=buy, feed_in_tariff=feed, self_consumption_ratio=ratio,
                         escalation=escalation))
        cursor = stop + 1
    return dict(start=start, end=end, plan=plan, uniform=uniform, deduction=deduction,
                **({"demand_charge": dc} if dc is not None else {}),
                **({"load_profile_csv": load_name} if load_name is not None else {}))


def scenario_opex(sc: dict, index: int, label: str, fin_cfg: dict, dc_kw: float | None,
                  capex: float) -> tuple[float, float, float]:
    """Retain fixed and proportional components for re-pricing the project."""
    if sc.get("annual_opex") is not None:
        opex_fixed, opex_pct_capex = finite_number(sc["annual_opex"], f"scenarios[{index}].annual_opex", minimum=0.0), 0.0
        opex = opex_fixed
    else:
        opex_pct_capex, opex_fixed = fin_cfg["opex_pct_capex"], 0.0
        if fin_cfg["opex_per_kw_year"] > 0:
            if dc_kw is None: raise ValueError(f"scenarios[{index}] ({label}): installed_dc_kw is required when financial.opex_per_kw_year > 0")
            opex_fixed = dc_kw * fin_cfg["opex_per_kw_year"]
        opex = capex * (opex_pct_capex / 100.0) + opex_fixed
    return opex, opex_fixed, opex_pct_capex


def csv_sources(sc: dict, index: int, label: str, workspace: Path | None, resolve: Any):
    """Resolve once for both energy settlement and any reference irradiation."""
    has_single_csv = bool(sc.get("csv_name") or sc.get("csv_path"))
    has_multi_csv = bool(sc.get("csv_names") or sc.get("csv_paths"))
    if has_single_csv and has_multi_csv:
        raise ValueError(f"scenarios[{index}] ({label}): specify either csv_name/csv_path or csv_names/csv_paths, not both")
    if has_multi_csv or has_single_csv:
        if has_multi_csv:
            raw_list = sc.get("csv_paths") or sc["csv_names"]
            if not isinstance(raw_list, list) or not 1 <= len(raw_list) <= 20:
                raise ValueError(f"scenarios[{index}].csv_names must contain 1..20 entries")
            resolved_paths = [resolve(workspace, ref) for ref in raw_list]
            raw_weights = sc.get("csv_weights")
            if raw_weights is None: weights = [1.0] * len(resolved_paths)
            else:
                if not isinstance(raw_weights, list) or len(raw_weights) != len(resolved_paths):
                    raise ValueError(f"scenarios[{index}].csv_weights length must match csv_names ({len(resolved_paths)})")
                weights = [finite_number(w, f"scenarios[{index}].csv_weights[{wi}]", minimum=1e-9) for wi, w in enumerate(raw_weights)]
            return resolved_paths, weights
        if sc.get("csv_weights") is not None:
            raise ValueError(f"scenarios[{index}] ({label}): csv_weights requires csv_names")
        return [resolve(workspace, sc.get("csv_path") or sc["csv_name"])], [1.0]
    return [], []


def add_comparisons(scenarios: list[dict], results: list[dict]) -> None:
    labels = [row["label"] for row in results]
    for spec, row in zip(scenarios, results):
        target = spec.get("compare_to")
        if target is None:
            continue
        if not isinstance(target, str) or not target.strip() or target.strip() == row["label"]:
            raise ValueError("compare_to must name a different scenario")
        target = target.strip()
        if labels.count(target) != 1:
            raise ValueError(f"compare_to must match exactly one scenario: {target!r}")
        baseline = results[labels.index(target)]
        comparison: dict[str, Any] = {"baseline_label": target}
        for key in ("capex_total", "year1_energy_kwh", "lifetime_energy_kwh", "npv", "year1_net_benefit"):
            values = [r.get(key, r["financials"].get(key)) for r in (row, baseline)]
            a, b = values
            name = "capex" if key == "capex_total" else key
            comparison[f"delta_{name}"] = a - b if a is not None and b is not None else None
        cost, npv = comparison["delta_capex"], comparison["delta_npv"]
        comparison["incremental_npv_per_capex"] = (
            npv / cost if cost is not None and cost > 0 and npv is not None else None
        )
        row["comparison"] = comparison


def _payback(flows: list[float]) -> float | None:
    balance = flows[0]
    if balance >= 0:
        return 0.0
    for month, value in enumerate(flows[1:], 1):
        if balance + value >= 0:
            return (month - 1 - balance / value) / 12
        balance += value
    return None


def _positive_root(intercept: float, slope: float) -> float | None:
    if not slope or not math.isfinite(slope):
        return None
    root = -intercept / slope
    return root if root > 0 and math.isfinite(root) else None


def _month(start: int) -> str:
    year, index = divmod(start, 12)
    return f"{year:04d}-{index + 1:02d}"


def _irradiation(path: Path) -> tuple[str, float] | None:
    """Use only a complete, nonnegative irradiation series in known units."""
    reader = RegularResultCsv(path)
    totals = {k: 0.0 for k in ("GlobInc", "GlobHor") if reader.units.get(k) in IRRAD_UNIT_KIND}
    if not totals:
        return None
    for _, row, dt in reader.iter_rows():
        for key in list(totals):
            value = row[reader.idx[key]] if key in reader.idx else None
            if (not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0
                    or reader.headers.count(key) != 1):
                del totals[key]
                continue
            factor, power = IRRAD_UNIT_KIND[reader.units[key]]
            totals[key] += value * factor * (dt if power else 1)
        if not totals:
            return None
    return next(((k, v) for k, v in totals.items() if math.isfinite(v) and v > 0), None)


def _reference(sc: dict, paths: list[Path]) -> float | None:
    if sc.get("reference_ghi_kwh_m2") is not None:
        return sc["reference_ghi_kwh_m2"]
    # Irradiation is intensive. A portfolio has no unique reference unless
    # every component has the same series total and measurement plane.
    references = {_irradiation(path) for path in paths}
    if len(references) == 1 and None not in references:
        return references.pop()[1]
    return None


def _profile(timeline: dict, settlement: dict | None, y1_energy: float,
             warnings: list[str]) -> list[float]:
    if settlement is None:
        if not timeline["uniform"]:
            raise ValueError("calendar requires a full-year CSV or allow_annual_uniform_split=True")
        warnings.append("Uniform monthly split assumed (annual_yield_kwh / 12); no seasonal profile available.")
        return [y1_energy / 12] * 12
    months = {r["month"]: r["pv_energy_kwh"] for r in settlement["monthly_summary"]}
    if set(months) != set(range(1, 13)) or len(settlement["monthly_summary"]) != 12:
        raise ValueError("calendar requires exactly twelve settlement months")
    return [months[i] for i in range(1, 13)]


def monthly_metrics(timeline: dict, sc: dict, settlement: dict | None, paths: list[Path],
                    y1_energy: float, financial: dict, dc_kw: float | None, capex: float,
                    opex_fixed: float, opex_pct: float, replacements: list[dict],
                    factors: dict[int, float] | None, include: bool, warnings: list[str],
                    *, weights: list[float] | None = None, workspace: Path | None = None,
                    yield_scale: float = 1.0, tariff_scale: float = 1.0, opex_scale: float = 1.0,
                    tou_profiles: dict | None = None, _skip_roots: bool = False) -> dict:
    tou_profiles = {} if tou_profiles is None else tou_profiles

    # Calendar BESS projections require native PVsyst hourly output.
    battery_kwh = float(sc.get("battery_kwh") or 0.0)
    if battery_kwh > 0.0:
        step_minutes = settlement.get("step_minutes") if settlement is not None else None
        if step_minutes is None or not math.isclose(float(step_minutes), 60.0, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(
                "calendar positive battery_kwh requires an hourly CSV "
                "(csv_name/csv_path/csv_names/csv_paths)"
            )

    name = timeline.get("load_profile_csv")
    dc = timeline.get("demand_charge")
    if name and "external" not in tou_profiles:
        samples = [{} for _ in range(12)] if dc else None
        tou_profiles["external"] = external_profile(paths, weights, workspace, name, peak_samples=samples)
        if samples is not None:
            tou_profiles["demand_peaks"] = [demand_peaks(month) for month in samples]
        tou_profiles["curves"] = [load_curves(tou_profiles["external"][0], p) for p in timeline["plan"]]
    for i, phase in enumerate(timeline["plan"]):
        if not name and phase["mode"] == "tou" and i not in tou_profiles:
            if not paths:
                raise ValueError(CSV_REQUIRED)
            tou_profiles[i] = settle_monthly_tou_profile(
                paths, weights, tou_periods=phase["tou_periods"], import_tariff=phase["import_tariff"],
                feed_in_tariff=phase["feed_in_tariff"], self_consumption_ratio=phase["self_consumption_ratio"])
            for warning in tou_profiles[i]["warnings"]:
                if warning not in warnings:
                    warnings.append(warning)
    # A pure-PV phase changes only the price/split, not the underlying generation.
    # Use the unrounded native energy where available, including for yield/PR roots.
    profile = (tou_profiles["external"][1] if name else next(iter(tou_profiles.values()))["monthly_energy"] if tou_profiles else
               _profile(timeline, settlement, y1_energy, warnings))
    profile = [e * yield_scale for e in profile]
    start, end = timeline["start"], timeline["end"]
    count = end - start + 1
    rate = financial["discount_rate_pct"] / 100
    upfront = financial["upfront_opex"] * opex_scale
    salvage_rate = financial["salvage_value_pct"] / 100
    deg1 = financial["first_year_degradation_pct"] / 100
    deg_ann = financial["annual_degradation_pct"] / 100
    # BESS augmentation contributes only exact year-end CAPEX events.
    replacements, bess_summary = resolve_calendar_bess(
        scenario=sc, financial=financial, settlement=settlement,
        replacements=replacements,
    )
    events: dict[int, float] = {}
    for event in replacements:
        m = 12 * event["year"]
        events[m] = events.get(m, 0.0) + event["cost"]

    def monthly_cost(year: int, investment: float) -> float:
        return resolve_year_opex(
            year, base_annual_opex=opex_fixed + investment * (opex_pct / 100),
            opex_esc=financial["opex_escalation_pct"] / 100, opex_tiers=financial["opex_tiers"],
            capex_total=investment, dc_kw=dc_kw,
        ) * opex_scale / 12

    # The permitted model is affine in CAPEX and in the profile scale.
    # Resolve the same tier overrides at zero and a nonzero investment to
    # isolate the variable OPEX, including when the supplied CAPEX is zero.
    probe = max(1e6, capex)
    fixed_pv, slope_pv = upfront, 1.0
    cost_pv = capex + upfront
    gross_pv = energy_pv = 0.0
    flows, discounted = [-cost_pv], [-cost_pv]
    cum = disc_cum = -cost_pv
    rows: list[dict] = []
    base_months: list[dict] = []
    annual: list[dict] = []
    breakdown: list[dict] = []
    terms = []
    demand_terms = []
    peak_reductions = []
    y1_base_charge = y1_actual_charge = 0.
    year1_self = 0.
    billing_mode = dc.get("billing_mode", "demand") if dc else None
    capacity_charge = None
    base_mode = actual_mode = billing_mode
    if dc and billing_mode in ("capacity", "compare"):
        capacity_charge = len(dc["months"]) * dc["contract_capacity_kva"] * dc["capacity_rate_per_kva_month"]
        if billing_mode == "capacity":
            base_mode = actual_mode = "capacity"
        else:
            b0 = a0 = 0.0
            for ph in timeline["plan"]:
                for d0 in range(ph["start"], ph["stop"] + 1):
                    if d0 >= start + 12:
                        break
                    mo0 = d0 % 12
                    if mo0 + 1 not in dc["months"]:
                        continue
                    deg0 = factors[1] if factors is not None else (1.0 - deg1)
                    curve0 = tou_profiles["demand_peaks"][mo0]
                    unit0 = dc["demand_rate_per_kw_month"] * (1.0 - timeline["deduction"] / 100.0) * tariff_scale
                    red0 = 0.0 if ph["mode"] == "feed_in" else peak_reduction(curve0, deg0 * yield_scale)
                    b0 += curve0[0] * unit0
                    a0 += (curve0[0] - red0) * unit0
            base_mode = "demand" if b0 <= capacity_charge else "capacity"
            actual_mode = "demand" if a0 <= capacity_charge else "capacity"

    for i, phase in enumerate(timeline["plan"]):
        tou = tou_profiles.get(i)
        periods = {label: [0., 0.] for label in tou["period_order"]} if tou else {}
        escalation = phase["escalation"]
        if escalation is None:
            escalation = financial["tariff_escalation_pct"]
        subtotal = dict(label=phase["label"], mode=phase["mode"],
                        start_month=_month(phase["start"]), end_month=_month(phase["stop"]),
                        months=phase["stop"] - phase["start"] + 1, energy_kwh=0.0, gross_benefit=0.0)
        breakdown.append(subtotal)
        total_self = 0.
        if name and phase["mode"] == "tou":
            periods = {p["name"]: [0., 0.] for p in phase["tou_periods"]}
        for date in range(phase["start"], phase["stop"] + 1):
            m = date - start + 1
            year = (m - 1) // 12 + 1
            if (m - 1) % 12 == 0:
                deg = factors[year] if factors is not None else (1 - deg1) * (1 - deg_ann) ** (year - 1)
                opex = monthly_cost(year, capex)
                fixed = monthly_cost(year, 0)
                slope = (monthly_cost(year, probe) - fixed) / probe
                annual.append(dict(year=year, degradation_factor=deg))
            month = date % 12
            price_scale = tariff_scale * (1 + escalation / 100) ** (year - 1)
            if name:
                energy = profile[month] * deg
                curves = tou_profiles["curves"][i][month]
                feed = phase["mode"] == "feed_in"
                price = (1 - timeline["deduction"] / 100) * price_scale
                gross, used = load_settle(curves, deg * yield_scale, feed, periods, price)
                terms.append((curves, deg, feed, price * (1 + rate) ** (-m / 12)))
                total_self += used
                if year == 1:
                    year1_self += used
            elif tou:
                energy = profile[month] * deg
                gross_scale = yield_scale * deg * (1 - timeline["deduction"] / 100) * price_scale
                gross = tou["monthly_revenue"][month] * gross_scale
                for label, (kwh, benefit) in tou["monthly_periods"][month].items():
                    periods[label][0] += kwh * yield_scale * deg
                    periods[label][1] += benefit * gross_scale
            else:
                energy = profile[month] * deg
                gross = energy * phase["price"] * price_scale
            energy_benefit = gross
            savings = 0.
            if dc and month + 1 in dc["months"]:
                curve = tou_profiles["demand_peaks"][month]
                reduction = 0. if feed else peak_reduction(curve, deg * yield_scale)
                unit_charge = dc["demand_rate_per_kw_month"] * price
                if billing_mode == "capacity":
                    cap_fixed_month = capacity_charge / len(dc["months"])
                    base_bill = actual_bill = cap_fixed_month
                    savings = 0.0
                elif billing_mode == "compare":
                    cap_fixed_month = capacity_charge / len(dc["months"])
                    base_bill = curve[0] * unit_charge if base_mode == "demand" else cap_fixed_month
                    actual_bill = (curve[0] - reduction) * unit_charge if actual_mode == "demand" else cap_fixed_month
                    savings = max(0.0, base_bill - actual_bill)
                else:
                    base_bill = curve[0] * unit_charge
                    actual_bill = (curve[0] - reduction) * unit_charge
                    savings = reduction * unit_charge
                gross += savings
                if not feed and billing_mode == "demand":
                    demand_terms.append((curve, deg, unit_charge * (1 + rate) ** (-m / 12)))
                if year == 1:
                    peak_reductions.append(reduction)
                    y1_base_charge += base_bill
                    y1_actual_charge += actual_bill
            replace = events.get(m, 0.0)
            residual = salvage_rate if m == count else 0.0
            salvage = capex * residual
            net = gross - opex - replace + salvage
            discount = (1 + rate) ** (-m / 12)
            disc = net * discount
            flows.append(net)
            discounted.append(disc)
            cum += net
            disc_cum += disc
            energy_pv += energy * discount
            gross_pv += gross * discount
            cost_pv += (opex + replace - salvage) * discount
            fixed_pv += (fixed + replace) * discount
            slope_pv += (slope - residual) * discount
            subtotal["energy_kwh"] += energy
            subtotal["gross_benefit"] += gross
            amounts = dict(energy_kwh=energy, gross_benefit=gross, opex=opex, net_cashflow=net,
                           discounted_cashflow=disc)
            base_months.append(dict(
                month_index=m, calendar_month=_month(date), phase=phase["label"], year=year,
                effective_tariff=round(energy_benefit / energy, 6) if energy else None,
                energy_kwh=energy, gross_benefit=gross, opex=opex,
                replacement_cost=replace, salvage_value=salvage, net_cashflow=net,
                **({"demand_savings": round(savings, 2)} if dc else {}),
            ))
            if dc:
                amounts.update(demand_savings=savings, energy_benefit=energy_benefit)
                subtotal["demand_savings"] = subtotal.get("demand_savings", 0.) + savings
                subtotal["energy_benefit"] = subtotal.get("energy_benefit", 0.) + energy_benefit
            balances = dict(cumulative_cashflow=cum, cumulative_discounted_cashflow=disc_cum)
        
            if include:
                rows.append(dict(month_index=m, calendar_month=_month(date), phase=phase["label"],
                                 effective_tariff=round(energy_benefit / energy, 6) if energy else None,
                                 **amounts, **balances))
                if dc:
                    rows[-1]["demand_savings"] = round(savings, 2)
            year_row = annual[-1]
            for k, amount in dict(**amounts, replacement_cost=replace, salvage_value=salvage).items():
                year_row[k] = year_row.get(k, 0.0) + amount
            year_row.update(balances)
        kwh = subtotal["energy_kwh"]
        subtotal["effective_tariff"] = round(subtotal.get("energy_benefit", subtotal["gross_benefit"]) / kwh, 6) if kwh else None
        if dc:
            subtotal["demand_savings"] = round(subtotal["demand_savings"], 2)
        if name:
            subtotal.update(self_consumed_kwh=total_self, exported_kwh=kwh-total_self,
                            realized_self_consumption_pct=100*total_self/kwh if kwh else 0.)
        if tou or (name and phase["mode"] == "tou"):
            subtotal["tou_period_summary"] = [
                dict(name=label, energy_kwh=round(e, 2), gross_benefit=round(g, 2),
                     share_pct=round(100 * e / kwh, 2) if kwh else 0.,
                     effective_rate=round(g / e, 6) if e else None)
                for label, (e, g) in periods.items()
            ]

    has_bankable = any(financial.get(k) is not None for k in ("vat", "cit", "financing"))
    bankable = settle_bankable_monthly(base_months, annual, financial, capex, include=include) if has_bankable else {}
    if bankable:
        annual = bankable["annual"]
        if include:
            rows = bankable["months"]

    base_yield = math.fsum(profile)
    nonlinear_roots = (
        has_bankable or bess_summary is not None
        or (dc is not None and billing_mode in ("capacity", "compare"))
    )
    if _skip_roots:
        capex_root = yield_root = None
    elif nonlinear_roots:
        probe_warnings: list[str] = []

        def _npv_for_capex(trial_capex: float) -> float:
            return monthly_metrics(
                timeline, sc, settlement, paths, y1_energy, financial, dc_kw, trial_capex,
                opex_fixed, opex_pct, replacements, factors, False, probe_warnings,
                weights=weights, workspace=workspace, yield_scale=yield_scale,
                tariff_scale=tariff_scale, opex_scale=opex_scale,
                tou_profiles=tou_profiles, _skip_roots=True,
            )["npv"]

        def _npv_for_scale(trial_scale: float) -> float:
            return monthly_metrics(
                timeline, sc, settlement, paths, y1_energy, financial, dc_kw, capex,
                opex_fixed, opex_pct, replacements, factors, False, probe_warnings,
                weights=weights, workspace=workspace, yield_scale=trial_scale,
                tariff_scale=tariff_scale, opex_scale=opex_scale,
                tou_profiles=tou_profiles, _skip_roots=True,
            )["npv"]

        capex_root = bisect_break_even_capex(_npv_for_capex)
        unscaled_yield = base_yield / yield_scale if yield_scale > 0 else base_yield
        yield_root = bisect_break_even_yield(_npv_for_scale, unscaled_yield)
    else:
        capex_root = _positive_root(gross_pv - fixed_pv, -slope_pv)
        yield_root = _positive_root(-cost_pv, gross_pv / base_yield) if base_yield > 0 else None
        if name:
            yield_root = load_yield_root(terms, cost_pv, math.fsum(tou_profiles["external"][1]), demand_terms)
    reference = None
    if dc_kw and yield_root:
        if name:
            if "reference" not in tou_profiles:
                tou_profiles["reference"] = _reference(sc, paths)
            reference = tou_profiles["reference"]
        else:
            reference = _reference(sc, paths)
    pr = 100 * yield_root / (dc_kw * reference) if reference and dc_kw and yield_root else None
    if bankable:
        npv_val = bankable["npv"]
        irr_pct_val = bankable["irr_pct"]
        simple_pb = bankable["simple_payback_years"]
        disc_pb = bankable["discounted_payback_years"]
        multiple = bankable["irr_multiple_roots"]
        roots = bankable["irr_roots"]
    else:
        irr, roots, multiple = resolve_irr(flows)
        npv_val = math.fsum(discounted)
        irr_pct_val = ((1 + irr) ** 12 - 1) * 100 if irr is not None else None
        simple_pb = _payback(flows)
        disc_pb = _payback(discounted)
    first = annual[0]
    summary = dict(commissioning_month=_month(start), end_month=_month(end),
                   total_months=count, discounting="month_end", phase_breakdown=breakdown,
                   revenue_deduction_pct=timeline["deduction"])
    if name:
        e = first["energy_kwh"]
        summary["load_profile_summary"] = dict(csv_name=name, annual_load_kwh=round(tou_profiles["external"][2], 2),
            year1_self_consumed_kwh=round(year1_self, 2), year1_exported_kwh=round(e-year1_self, 2),
            year1_self_consumption_pct=round(100*year1_self/e, 2) if e else 0.)
    metrics = dict(
        currency=financial["currency"], capex_total=capex, base_annual_opex=(opex_fixed + capex * (opex_pct / 100)) * opex_scale,
        year1_energy_kwh=first["energy_kwh"], year1_gross_benefit=first["gross_benefit"],
        year1_opex=first["opex"], year1_net_benefit=first["gross_benefit"] - first["opex"],
        year1_energy_benefit=first["gross_benefit"], year1_demand_savings=0.0,
        lifetime_energy_kwh=math.fsum(r["energy_kwh"] for r in annual),
        lifetime_gross_benefit=math.fsum(r["gross_benefit"] for r in annual),
        lifetime_opex=math.fsum(r["opex"] for r in annual),
        npv=npv_val, irr_pct=irr_pct_val,
        simple_payback_years=simple_pb, discounted_payback_years=disc_pb,
        lcoe=cost_pv / energy_pv if energy_pv > 0 else None,
        calendar_summary=summary, break_even_capex=capex_root, break_even_yield_kwh=yield_root,
        break_even_pr_pct=pr if pr is not None and math.isfinite(pr) else None,
    )
    if bess_summary is not None:
        metrics["bess_augmentation"] = bess_summary
        summary["bess_augmentation_summary"] = {
            key: bess_summary[key] for key in (
                "initial_battery_kwh", "annual_efc", "tranche_count",
                "augmentation_years", "total_augmented_kwh",
                "total_augmentation_cost", "lcos"
            ) if key in bess_summary
        }
    if bankable.get("tax_summary") is not None:
        metrics["tax_summary"] = bankable["tax_summary"]
    if bankable.get("financing_summary") is not None:
        metrics["financing_summary"] = bankable["financing_summary"]
        metrics["equity_npv"] = bankable["equity_npv"]
        metrics["equity_irr_pct"] = bankable["equity_irr_pct"]
    if dc:
        metrics.update(year1_demand_savings=first["demand_savings"], year1_energy_benefit=first["energy_benefit"])
        dc_sum = dict(
            billing_mode=billing_mode,
            recommended_mode=actual_mode,
            year1_baseline_demand_charge=round(y1_base_charge, 2),
            year1_actual_demand_charge=round(y1_actual_charge, 2),
            year1_demand_savings=round(first["demand_savings"], 2),
            lifetime_demand_savings=round(math.fsum(row["demand_savings"] for row in annual), 2),
            avg_monthly_peak_reduction_kw=round(sum(peak_reductions) / max(len(peak_reductions), 1), 3),
            max_monthly_peak_reduction_kw=round(max(peak_reductions, default=0.), 3),
        )
        if capacity_charge is not None:
            dc_sum["annual_capacity_charge"] = round(capacity_charge, 2)
            dc_sum["capacity_rate_per_kva_month"] = dc["capacity_rate_per_kva_month"]
            dc_sum["contract_capacity_kva"] = dc["contract_capacity_kva"]
        summary["demand_charge_summary"] = dc_sum
    if upfront:
        metrics["upfront_opex"] = upfront
    if multiple:
        annual_roots = [(1 + r) ** 12 - 1 for r in roots]
        metrics.update(irr_multiple_roots=True, irr_roots_pct=[r * 100 for r in annual_roots])
        warnings.append(format_multi_root_warning("project IRR", annual_roots, financial["discount_rate_pct"]))
    if include:
        metrics.update(cashflow_schedule=annual, monthly_cashflow_schedule=rows)
    if include and annual and rows:
        annual_total = math.fsum(row.get("net_cashflow", 0.0) for row in annual)
        monthly_total = math.fsum(row.get("net_cashflow", 0.0) for row in rows)
        summary["cashflow_accounting_guard"] = {
            "passed": math.isclose(annual_total, monthly_total, rel_tol=0.0, abs_tol=1e-7),
            "annual_net_cashflow": annual_total,
            "monthly_net_cashflow": monthly_total,
        }
    return metrics
