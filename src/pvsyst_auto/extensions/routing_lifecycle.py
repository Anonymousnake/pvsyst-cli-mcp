"""Compare routed sites using PVsyst net yield and year-end USD cash flows."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from fractions import Fraction

from ..decision.economics import _exact, _flows
from ..domain import InputProvenance, PricingSpec, require
from ..domain.values import distinct, finite_number


DEFAULT_USD_COST_MODEL = {
    "currency": "USD",
    "study_years": 25,
    "discount_rate": 0.08,
    "degradation": 0.005,
    "tariff_escalation": 0.0,
    "opex_escalation": 0.0,
    "energy_price_usd_kwh": 0.10,
    "tray_usd_per_m": 28.0,
    "vertical_riser_usd_per_m": 55.0,
    "crossing_usd_each": 120.0,
    "dc_pull_labor_usd_per_m": 1.2,
    "ac_pull_labor_usd_per_m": 4.5,
    "site_equip_install_usd_per_inverter": {
        "roof_room": 450.0, "roof_distributed": 650.0, "downstairs_room": 350.0,
    },
    "site_annual_opex_usd_per_inverter": {
        "roof_room": 95.0, "roof_distributed": 145.0, "downstairs_room": 65.0,
    },
    "equipment_usd": 0.0,
}
_TERMS = ("currency", "study_years", "discount_rate", "degradation", "tariff_escalation", "opex_escalation")
_QUANTITIES = ("useful_yield_kwh", "cable_cost_usd", "shared_tray_m", "vertical_riser_m", "dc_one_way_m",
               "ac_one_way_m")


def _origin(parameter, value, supplied):
    kind = "user_assumption" if supplied else "system_default"
    source = "用户输入" if supplied else "三维布点美元估算基准"
    return asdict(InputProvenance("routing." + parameter, str(value), kind, source))


def _nonnegative(value, field):
    require(type(value) in (int, float) and finite_number(value) >= 0, f"expected non-negative {field}")
    return _exact(value)


def _costs(overrides):
    require(isinstance(overrides, Mapping) and overrides.keys() <= DEFAULT_USD_COST_MODEL.keys(),
            "expected known routing cost parameters")
    model = {**DEFAULT_USD_COST_MODEL, **overrides}
    require(model["currency"] == "USD", "routing costs require USD")
    terms = PricingSpec(**{key: model[key] for key in _TERMS})
    origins = []
    for key, default in DEFAULT_USD_COST_MODEL.items():
        parameter = "cost_model." + key
        if isinstance(default, dict):
            sites = overrides.get(key, {})
            require(isinstance(sites, Mapping) and sites.keys() <= default.keys(), f"invalid sites for {key}")
            model[key] = {}
            for mode, value in {**default, **sites}.items():
                model[key][mode] = _nonnegative(value, key)
                origins.append(_origin(parameter + "." + mode, value, mode in sites))
        else:
            origins.append(_origin(parameter, model[key], key in overrides))
            if key not in _TERMS:
                model[key] = _nonnegative(model[key], key)
    return model, terms, origins


def _factors(terms):
    """Discount one dollar of first-year revenue and one dollar of annual expense separately."""
    energy = _flows(capital=0, annual=0, revenue=1, terms=terms)
    opex = _flows(capital=0, annual=1, revenue=0, terms=terms)
    return sum(pv for *_, pv in energy), -sum(pv for *_, pv in opex)


def _observations(item):
    fields = ("grid_kwh", "year1_revenue_usd", "ac_ohmic_loss_kwh", "dc_ohmic_loss_pct")
    values = {key: finite_number(item[key]) for key in fields if item.get(key) is not None}
    require(values.get("year1_revenue_usd", 0) >= 0, "expected non-negative year1_revenue_usd")
    require(values.get("ac_ohmic_loss_kwh", 0) >= 0 and 0 <= values.get("dc_ohmic_loss_pct", 0) <= 100,
            "invalid ohmic loss observation")
    return values


def _candidate(item, model, origins):
    require(isinstance(item, Mapping), "expected a routing candidate")
    name, mode = item.get("name"), item.get("siting_mode")
    require(isinstance(name, str) and name.strip() and name.isprintable(), "missing or invalid candidate name")
    require(isinstance(mode, str) and mode in model["site_equip_install_usd_per_inverter"], "invalid siting_mode")
    row = dict(name=name, siting_mode=mode, **_observations(item))
    row.update({key: item[key] for key in ("run_id", "site_ids") if key in item})
    for key in _QUANTITIES:
        row[key] = _nonnegative(item.get(key), key)
    for key, minimum in (("crossing_count", 0), ("inverter_count", 1)):
        require(type(item.get(key)) is int and item[key] >= minimum, f"invalid {key}")
        finite_number(item[key])
        row[key] = item[key]
    for key in ("equipment_cost_usd", "energy_price_usd_kwh"):
        if item.get(key) is not None:
            row[key] = _nonnegative(item[key], key)
            origins.append(_origin(f"candidates[{name}].{key}", item[key], True))
    items = item.get("unverified_items", ())
    require(isinstance(items, (list, tuple)) and all(isinstance(s, str) and s.strip() for s in items),
            "expected a list of unverified items")
    row["unverified_items"] = list(items)
    return row


def _value(row, model, energy_factor, opex_factor):
    mode, count = row["siting_mode"], row["inverter_count"]
    equipment = row.get("equipment_cost_usd", model["equipment_usd"])
    equipment += count * model["site_equip_install_usd_per_inverter"][mode]
    cable = row["cable_cost_usd"]
    tray = (row["shared_tray_m"] * model["tray_usd_per_m"]
            + row["vertical_riser_m"] * model["vertical_riser_usd_per_m"]
            + row["crossing_count"] * model["crossing_usd_each"])
    labor = (row["dc_one_way_m"] * model["dc_pull_labor_usd_per_m"]
             + row["ac_one_way_m"] * model["ac_pull_labor_usd_per_m"])
    capex = equipment + cable + tray + labor
    annual = count * model["site_annual_opex_usd_per_inverter"][mode]
    opex = annual * opex_factor
    cost = capex + opex

    # PVsyst has already applied the routed DC resistance and AC cables to useful yield.
    if "year1_revenue_usd" in row:
        revenue = _exact(row["year1_revenue_usd"])
        source = "year1_revenue_usd"
    else:
        price = row.get("energy_price_usd_kwh", model["energy_price_usd_kwh"])
        revenue = row["useful_yield_kwh"] * price
        source = "energy_price_usd_kwh"
    energy = revenue * energy_factor
    row.update(equipment_usd=equipment, cable_usd=cable, tray_usd=tray, labor_usd=labor, capex_usd=capex,
               annual_opex_usd=annual, pv_opex_usd=opex, total_lifecycle_cost_usd=cost,
               year1_revenue_usd=revenue, revenue_source=source, pv_energy_value_usd=energy,
               lifecycle_net_value_usd=energy - cost)


def _number(value):
    try:
        return float(value)
    except OverflowError as error:
        raise ValueError("routing value out of range") from error


def evaluate_routing_lifecycle(
    candidates: Sequence[Mapping[str, object]], *, cost_model: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Rank net value before rounding. AC one-way metres already include parallel runs.

    Native settlement takes precedence over a candidate or model energy price.
    Signed yield differences use a common price to isolate yield from tariff differences.
    """
    require(isinstance(candidates, Sequence) and not isinstance(candidates, (str, bytes, bytearray)) and candidates,
            "expected at least one routing candidate")
    model, terms, origins = _costs({} if cost_model is None else cost_model)
    rows = [_candidate(item, model, origins) for item in candidates]
    distinct((row["name"] for row in rows), "candidate names")
    energy_factor, opex_factor = _factors(terms)
    for row in rows:
        _value(row, model, energy_factor, opex_factor)
    rows.sort(key=lambda r: (-r["lifecycle_net_value_usd"], r["total_lifecycle_cost_usd"], r["name"]))
    margin = None
    if len(rows) > 1:
        margin = _number(rows[0]["lifecycle_net_value_usd"] - rows[1]["lifecycle_net_value_usd"])

    best = max(row["useful_yield_kwh"] for row in rows)
    risks = ["请按当地报价复核美元单价，系统默认单价仅供估算。", "请现场核实各候选位置的可用性、竖井通道及穿越许可。"]
    ranked = []
    for rank, row in enumerate(rows, 1):
        delta = row["useful_yield_kwh"] - best
        row.update(rank=rank, yield_delta_vs_best_kwh=delta,
                   yield_value_delta_vs_best_usd=delta * model["energy_price_usd_kwh"] * energy_factor)
        ranked.append({k: _number(v) if isinstance(v, Fraction) else v for k, v in row.items()})
        risks.extend(f"{row['name']} · {item}" for item in row["unverified_items"])
    return dict(currency=terms.currency, study_years=terms.study_years, winner=ranked[0]["name"],
                delta_vs_runner_up_usd=margin, energy_loss_already_in_net_yield=True,
                pv_energy_factor=_number(energy_factor), pv_opex_factor=_number(opex_factor),
                yield_attribution="相对最高净有效发电量的差额按模型统一电价折现，仅作归因说明，不另计入净现值。",
                candidates=ranked, provenance=origins, unverified_items=list(dict.fromkeys(risks)))
