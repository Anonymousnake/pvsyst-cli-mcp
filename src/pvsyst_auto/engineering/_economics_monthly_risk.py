"""Economic input normalization and monthly risk projections."""
from __future__ import annotations

from typing import Any, Callable

from pvsyst_auto.energy.p50_p90 import compute_probabilistic_economics, resolve_p50_p90_config
from pvsyst_auto.engineering._bess_augmentation import validate_bess_augmentation
from pvsyst_auto.engineering._economics_helpers import (
    validate_cit_config as _validate_cit, validate_financing_config as _validate_financing,
    validate_vat_config as _validate_vat,
)
from pvsyst_auto.engineering._revenue_stacking import validate_revenue_stacking_config, validate_spot_price_config
from pvsyst_auto.validation import finite_number as _finite

_VALID_SENSITIVITY_FACTORS = ("tariff", "capex", "yield", "degradation")
def _int_range(val: Any, label: str, lo: int, hi: int) -> int:
    if type(val) is not int or not lo <= val <= hi: raise ValueError(f"{label} must be an integer in {lo}..{hi}")
    return val
def _strict_bool(raw: dict, key: str, label: str, default: bool) -> bool:
    val = raw.get(key, default)
    if type(val) is not bool: raise ValueError(f"{label} must be a strict boolean")
    return val
def _opt_fin(raw: dict, key: str, label: str, **kw) -> float | None:
    return _finite(raw[key], label, **kw) if raw.get(key) is not None else None
def _validate_opex_tiers(raw_tiers: list | None, life: int) -> list[dict]:
    if not raw_tiers: return []
    if not isinstance(raw_tiers, list): raise ValueError("financial.opex_tiers must be a list of tier objects")
    tiers: list[dict] = []
    override_years: set[int] = set()
    for idx, raw in enumerate(raw_tiers):
        if not isinstance(raw, dict): raise ValueError(f"financial.opex_tiers[{idx}] must be an object")
        prefix = f"financial.opex_tiers[{idx}]"
        sy = _int_range(raw.get("start_year"), f"{prefix}.start_year", 1, life)
        ey = _int_range(raw.get("end_year"), f"{prefix}.end_year", sy, life)
        ann = _opt_fin(raw, "annual_opex", f"{prefix}.annual_opex", minimum=0.0)
        per_kw = _opt_fin(raw, "opex_per_kw_year", f"{prefix}.opex_per_kw_year", minimum=0.0)
        pct_cap = _opt_fin(raw, "opex_pct_capex", f"{prefix}.opex_pct_capex", minimum=0.0, maximum=50.0)
        extra = _opt_fin(raw, "extra_annual_opex", f"{prefix}.extra_annual_opex", minimum=0.0)
        if ann is None and per_kw is None and pct_cap is None and extra is None:
            raise ValueError(f"{prefix} must set annual_opex, opex_per_kw_year, opex_pct_capex, or extra_annual_opex")
        escalate = _strict_bool(raw, "escalate", f"{prefix}.escalate", False)
        if any(v is not None for v in (ann, per_kw, pct_cap)):
            span = set(range(sy, ey + 1))
            if span & override_years: raise ValueError(f"{prefix} base-OPEX year span {sy}..{ey} overlaps an earlier base-OPEX tier")
            override_years |= span
        tiers.append({"start_year": sy, "end_year": ey, "annual_opex": ann, "opex_per_kw_year": per_kw,
            "opex_pct_capex": pct_cap, "extra_annual_opex": extra, "escalate": escalate,
            "label": str(raw.get("label") or f"tier_{idx + 1}").strip()})
    return tiers
def _validate_demand_charge(raw_dc: dict | None) -> dict | None:
    if raw_dc is None: return None
    if not isinstance(raw_dc, dict): raise ValueError("tariff.demand_charge must be an object")
    mode = raw_dc.get("billing_mode", "demand")
    if mode not in ("demand", "capacity", "compare"):
        raise ValueError("tariff.demand_charge.billing_mode must be 'demand', 'capacity', or 'compare'")
    demand_rate = _finite(raw_dc.get("demand_rate_per_kw_month", 0.0), "tariff.demand_charge.demand_rate_per_kw_month", minimum=0.0)
    cap_rate = _opt_fin(raw_dc, "capacity_rate_per_kva_month", "tariff.demand_charge.capacity_rate_per_kva_month", minimum=0.0)
    contract_kva = _opt_fin(raw_dc, "contract_capacity_kva", "tariff.demand_charge.contract_capacity_kva", minimum=0.0)
    if mode in ("capacity", "compare") and (cap_rate is None or contract_kva is None):
        raise ValueError("tariff.demand_charge requires capacity_rate_per_kva_month and contract_capacity_kva when billing_mode is 'capacity' or 'compare'")
    pf = _finite(raw_dc.get("power_factor", 0.95), "tariff.demand_charge.power_factor", minimum=0.5, maximum=1.0)
    months_raw = raw_dc.get("months")
    if months_raw is not None:
        if not isinstance(months_raw, list) or not months_raw or any(type(m) is not int or not 1 <= m <= 12 for m in months_raw):
            raise ValueError("tariff.demand_charge.months must be integers in 1..12")
        active_months = frozenset(months_raw)
    else: active_months = frozenset(range(1, 13))
    return {"billing_mode": mode, "demand_rate_per_kw_month": demand_rate,
        "capacity_rate_per_kva_month": cap_rate, "contract_capacity_kva": contract_kva, "power_factor": pf, "months": active_months}
def _validate_sensitivity(raw_sens: dict | None, *, monthly: bool = False) -> dict | None:
    if raw_sens is None: return None
    if not isinstance(raw_sens, dict): raise ValueError("sensitivity must be an object")
    if not _strict_bool(raw_sens, "enabled", "sensitivity.enabled", True): return None
    allowed = _VALID_SENSITIVITY_FACTORS + (("opex", "discount_rate") if monthly else ())
    raw_factors = raw_sens.get("factors")
    if raw_factors is None: factors = list(_VALID_SENSITIVITY_FACTORS)
    else:
        if not isinstance(raw_factors, list) or not raw_factors: raise ValueError("sensitivity.factors must be a non-empty list")
        factors = []
        for f in raw_factors:
            if f not in allowed:
                raise ValueError(f"sensitivity.factors entries must be in {allowed}")
            if f not in factors: factors.append(f)
    return {"enabled": True, "factors": factors,
        "variation_pct": _finite(raw_sens.get("variation_pct", 15.0), "sensitivity.variation_pct", minimum=0.1, maximum=80.0)}
def _validate_tariff(tariff: dict | None) -> dict:
    raw = dict(tariff or {})
    mode = raw.get("mode", "feed_in")
    if mode not in ("feed_in", "self_consumption_flat", "tou", "spot"):
        raise ValueError("tariff.mode must be 'feed_in', 'self_consumption_flat', 'tou', or 'spot'")
    spot_cfg = validate_spot_price_config(raw.get("spot_price"))
    if mode == "spot" and spot_cfg is None:
        raise ValueError("tariff.spot_price is required when tariff.mode='spot'")
    feed_in = _finite(raw.get("feed_in_tariff", 0.0), "tariff.feed_in_tariff", minimum=0.0)
    import_rate = _finite(raw.get("import_tariff", 0.0), "tariff.import_tariff", minimum=0.0)
    sc_ratio = _opt_fin(raw, "self_consumption_ratio", "tariff.self_consumption_ratio", minimum=0.0, maximum=1.0)
    periods: list[dict] = []
    if mode == "tou":
        raw_periods = raw.get("tou_schedule")
        if not isinstance(raw_periods, list) or not raw_periods:
            raise ValueError("tariff.tou_schedule must be a non-empty list when tariff.mode='tou'")
        rates_by_name = {"default": (import_rate, feed_in)}
        for idx, item in enumerate(raw_periods):
            if not isinstance(item, dict): raise ValueError(f"tariff.tou_schedule[{idx}] must be an object")
            name = str(item.get("name") or f"period_{idx + 1}").strip()
            hours = item.get("hours")
            if not isinstance(hours, list) or not hours or any(type(h) is not int or not 0 <= h <= 23 for h in hours):
                raise ValueError(f"tariff.tou_schedule[{idx}].hours must be a non-empty list of integers in 0..23")
            months = item.get("months")
            if months is not None and (not isinstance(months, list) or not months or any(type(m) is not int or not 1 <= m <= 12 for m in months)):
                raise ValueError(f"tariff.tou_schedule[{idx}].months must be integers in 1..12")
            day_type = item.get("day_type", "all")
            if day_type not in ("all", "weekday", "weekend"):
                raise ValueError(f"tariff.tou_schedule[{idx}].day_type must be 'all', 'weekday', or 'weekend'")
            p_import = _finite(item.get("import_rate", import_rate), f"tariff.tou_schedule[{idx}].import_rate", minimum=0.0)
            p_export = _finite(item["export_rate"] if item.get("export_rate") is not None else feed_in, f"tariff.tou_schedule[{idx}].export_rate", minimum=0.0)
            if rates_by_name.setdefault(name, (p_import, p_export)) != (p_import, p_export):
                raise ValueError(f"tariff.tou_schedule uses period name {name!r} with different rates")
            periods.append({"name": name, "hours": frozenset(hours), "months": frozenset(months) if months is not None else None,
                "day_type": day_type, "import_rate": p_import, "export_rate": p_export})
    return {"mode": mode, "feed_in_tariff": feed_in, "import_tariff": import_rate,
        "self_consumption_ratio": sc_ratio, "tou_schedule": periods, "spot_price": spot_cfg,
        "demand_charge": _validate_demand_charge(raw.get("demand_charge"))}
def _parse_replacement_events(raw_events: Any, life: int, prefix: str, *, scenario_mode: bool = False) -> list[dict]:
    events: list[dict] = []
    for idx, ev in enumerate(raw_events or ()):
        if not isinstance(ev, dict): raise ValueError(f"{prefix}.replacement_events[{idx}] must be an object")
        yr = ev.get("year")
        if scenario_mode:
            if type(yr) is not int or not 1 <= yr <= life:
                raise ValueError(f"{prefix}.replacement_events[{idx}].year out of project life")
        else: yr = _int_range(yr, f"{prefix}.replacement_events[{idx}].year", 1, life)
        replaces_bat = ev.get("replaces_battery", False)
        if type(replaces_bat) is not bool:
            raise ValueError(f"{prefix}.replacement_events[{idx}].replaces_battery must be a boolean")
        events.append({"year": yr, "cost": _finite(ev.get("cost"), f"{prefix}.replacement_events[{idx}].cost", minimum=0.0),
            "label": str(ev.get("label") or f"replacement_year_{yr}").strip(), "replaces_battery": replaces_bat})
    return events
def _validate_financial(financial: dict | None) -> dict:
    raw = dict(financial or {})
    currency = str(raw.get("currency") or "CNY").strip()
    if not currency or len(currency) > 12: raise ValueError("financial.currency must be 1..12 characters")
    if currency[0] in "=+-@" or any(ord(c) < 32 for c in currency):
        raise ValueError("financial.currency must not start with Excel formula characters (=, +, -, @) or contain control characters")
    life = _int_range(raw.get("project_life_years", 25), "financial.project_life_years", 1, 50)
    bat_rep_year = raw.get("battery_replacement_year")
    if bat_rep_year is not None: bat_rep_year = _int_range(bat_rep_year, "financial.battery_replacement_year", 1, life)
    cap_per_kw_dc = _opt_fin(raw, "capex_per_kw_dc", "financial.capex_per_kw_dc", minimum=0.0)
    cap_per_kw = cap_per_kw_dc if cap_per_kw_dc is not None else _opt_fin(raw, "capex_per_kw", "financial.capex_per_kw", minimum=0.0)
    return {"currency": currency, "project_life_years": life,
        "discount_rate_pct": _finite(raw.get("discount_rate_pct", 6.0), "financial.discount_rate_pct", minimum=0.0, maximum=50.0),
        "first_year_degradation_pct": _finite(raw.get("first_year_degradation_pct", 1.0), "financial.first_year_degradation_pct", minimum=0.0, maximum=25.0),
        "annual_degradation_pct": _finite(raw.get("annual_degradation_pct", 0.4), "financial.annual_degradation_pct", minimum=0.0, maximum=10.0),
        "opex_escalation_pct": _finite(raw.get("opex_escalation_pct", 2.0), "financial.opex_escalation_pct", minimum=-10.0, maximum=20.0),
        "tariff_escalation_pct": _finite(raw.get("tariff_escalation_pct", 0.0), "financial.tariff_escalation_pct", minimum=-10.0, maximum=20.0),
        "capex_per_kw": cap_per_kw,
        "battery_capex_per_kwh": _opt_fin(raw, "battery_capex_per_kwh", "financial.battery_capex_per_kwh", minimum=0.0),
        "fixed_capex": _finite(raw.get("fixed_capex", 0.0), "financial.fixed_capex", minimum=0.0),
        "opex_per_kw_year": _finite(raw.get("opex_per_kw_year", 0.0), "financial.opex_per_kw_year", minimum=0.0),
        "opex_pct_capex": _finite(raw.get("opex_pct_capex", 0.0), "financial.opex_pct_capex", minimum=0.0, maximum=50.0),
        "salvage_value_pct": _finite(raw.get("salvage_value_pct", 0.0), "financial.salvage_value_pct", minimum=0.0, maximum=100.0),
        "upfront_opex": _finite(raw.get("upfront_opex", 0.0), "financial.upfront_opex", minimum=0.0),
        "opex_tiers": _validate_opex_tiers(raw.get("opex_tiers"), life),
        "vat": _validate_vat(raw.get("vat")), "cit": _validate_cit(raw.get("cit"), life),
        "financing": _validate_financing(raw.get("financing")), "battery_replacement_year": bat_rep_year,
        "battery_replacement_cost_ratio": _opt_fin(raw, "battery_replacement_cost_ratio", "financial.battery_replacement_cost_ratio", minimum=0.0, maximum=2.0),
        "battery_replacement_cost": _opt_fin(raw, "battery_replacement_cost", "financial.battery_replacement_cost", minimum=0.0),
        "replacement_events": _parse_replacement_events(raw.get("replacement_events"), life, "financial"),
        "bess_augmentation": validate_bess_augmentation(raw.get("bess_augmentation"), life),
        "revenue_stacking": validate_revenue_stacking_config(raw.get("revenue_stacking"), life),
        "p50_p90": resolve_p50_p90_config(raw.get("p50_p90"), raw.get("uncertainty"))}


def compute_monthly_sensitivity(*, sens_cfg: dict, base_metrics: dict, run_monthly: Callable) -> dict:
    """Same four metrics and tornado row format as annual sensitivity."""
    pct = sens_cfg["variation_pct"]
    keys = ("npv", "irr_pct", "lcoe", "simple_payback_years")

    def snapshot(metrics):
        return {key: metrics[key] for key in keys}

    rows = []
    for factor in sens_cfg["factors"]:
        low, high = (snapshot(run_monthly(factor=factor, scale=1 + sign * pct / 100))
                     for sign in (-1, 1))
        irr = (round(abs(high["irr_pct"] - low["irr_pct"]), 3)
               if low["irr_pct"] is not None and high["irr_pct"] is not None else None)
        rows.append(dict(factor=factor, low_label=f"-{pct:g}%", high_label=f"+{pct:g}%",
                         low=low, high=high, npv_swing=round(abs(high["npv"] - low["npv"]), 2),
                         irr_swing_pct=irr))
    return dict(variation_pct=pct, base=snapshot(base_metrics),
                factors=sorted(rows, key=lambda item: -item["npv_swing"]))


def compute_monthly_p50_p90(*, p50_spec: dict, base_metrics: dict, y1_energy: float,
                            installed_dc_kw: float | None, financial: dict,
                            run_monthly_for_scale: Callable[[float], dict]) -> dict:
    return compute_probabilistic_economics(year1_energy_kwh=y1_energy, p50_spec=p50_spec,
        base_metrics=base_metrics, installed_dc_kw=installed_dc_kw, financial=financial,
        run_cashflow_for_scale=run_monthly_for_scale)
