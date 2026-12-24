"""Canonical projection of paired physical measurements and billing-cycle evidence."""
from __future__ import annotations

from dataclasses import fields
from html import escape
from math import isfinite
import re

from pvsyst_auto.contracts.meter_report import MeterComparisonPanel, MeterReportBundle, MeterSettlementSummary
from pvsyst_auto.engineering._meter_field_validation import _EXPORT_BOUNDARIES


def _map(value):
    return value if isinstance(value, dict) else {}


def _num(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return value
    return None


def _count(value):
    number = _num(value)
    return int(number) if number is not None and number >= 0 and number == int(number) else 0


def _strings(*sources):
    warnings = []
    for source in sources:
        items = [source] if isinstance(source, str) else source
        if isinstance(items, (list, tuple)):
            warnings.extend(item for item in items if isinstance(item, str))
    return tuple(dict.fromkeys(warnings))


def _text(value):
    return value if isinstance(value, str) else None


def _scope(value):
    value = _map(value).get("kind", value)
    return value.lower() if isinstance(value, str) else ""


def _blocked(*nodes):
    for node in nodes:
        status = _scope(node.get("status"))
        if status in {"blocked", "error", "failed", "mismatch", "scope_mismatch", "needs_review"} or node.get("error") or node.get("errors"):
            return (_text(node.get("reason")) or _text(node.get("error")) or
                    f"Source reported {status or 'an error'}")
    return None


def _boundary_problem(node, boundary):
    coverage = _map(node.get("physical_coverage"))
    scopes = [_scope(node.get(key)) for key in ("meter_scope", "simulation_scope", "scope")]
    if coverage.get("status") == "verified_export_coverage" and coverage.get("boundary"):
        if _scope(coverage["boundary"]) != _scope(boundary):
            return "Physical scope mismatch: the checked export has a different meter boundary"
        if _scope(coverage) != "ac_meter":
            scopes.append(_scope(coverage))
    else:
        scopes.append(_scope(node.get("physical_coverage")))
    grid = {"ac_meter", "grid_ac", "grid_meter", "e_grid"}
    branch = {"inverter", "inverter_ac", "inverter_output", "subarray", "array_dc", "earray", "eoutinv"}
    scopes += [_scope(node.get(k)) for k in ("boundary", "meter_boundary", "simulation_boundary")]
    scopes += [_scope(_map(node.get("simulation")).get("column")), _scope(boundary)]
    if grid & set(scopes) and branch & set(scopes):
        return "Physical scope mismatch: inverter or subarray evidence cannot stand in for the grid meter"
    if (node.get("scope_mismatch") or
        (node.get("simulation_scope") is not None and node.get("meter_scope") is not None
         and node["simulation_scope"] != node["meter_scope"])):
        return "Physical scope mismatch: the declared simulation and meter scopes do not match"
    return None


def _rows(source, fields):
    if not isinstance(source, (list, tuple)):
        return ()
    return tuple({key: row[key] for key in fields if key in row and
                  (_text(row[key]) is not None or _num(row[key]) is not None)}
                 for row in source if isinstance(row, dict) and any(key in row for key in fields))


_SEASON = ("season", "month", "period", "matched_intervals", "expected_intervals", "coverage_pct",
           "signed_bias_pct", "bias_pct", "nrmse_pct", "measured_kwh", "modeled_kwh")
_MONTH = ("month", "period", "start", "end_exclusive", "baseline_bill", "solar_bill", "storage_bill",
          "total_savings", "peak_demand_before_kw", "peak_demand_after_kw")
_UNVERIFIED_REASON = "Statistical comparison only: physical meter scope not declared; field accuracy not assessed"
_DESCRIPTIVE_REASON = "Statistical comparison only: insufficient field evidence; field accuracy not assessed"


def _field_validation(source):
    """Keep the public assessment metrics, never the input declarations or source rows."""
    if not isinstance(source, dict):
        return None
    reasons = []
    if isinstance(source.get("reasons"), list):
        reasons = [item for item in source["reasons"][:16] if isinstance(item, str) and 0 < len(item) <= 240
                   and item.isprintable() and not re.search(r"[\\/]|certifi", item, re.I)]
    monthly = []
    rows = source.get("monthly")
    for row in rows[:12] if isinstance(rows, list) else ():
        month = _text(_map(row).get("month"))
        if not month or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month):
            continue
        paired = _count(row.get("paired_intervals"))
        monthly.append({"month": month, "paired_intervals": paired,
                        "expected_intervals": _count(row.get("expected_intervals")),
                        "signed_bias_pct": _num(row.get("signed_bias_pct")) if paired else None,
                        "nrmse_pct": _num(row.get("nrmse_pct")) if paired else None})
    valid = _num(source.get("valid_coverage_pct"))
    return {"status": _text(source.get("status")), "reasons": reasons,
            "valid_coverage_pct": valid if valid is not None and 0 <= valid <= 100 else None,
            "annual_signed_bias_pct": _num(source.get("annual_signed_bias_pct")), "monthly": monthly}


def _comparison_status(data, coverage, validation):
    """Never promote a paired statistic or billing result over the field assessment."""
    unverified = (coverage.get("status") == "unverified" or
                  data.get("evidence_tier") == "statistical_only_unverified_scope" or
                  data.get("reason") == _UNVERIFIED_REASON)
    if unverified:
        return "descriptive_only", _UNVERIFIED_REASON
    if data.get("status") == "descriptive_only":
        return "descriptive_only", _DESCRIPTIVE_REASON
    projected = all(field.name in data for field in fields(MeterComparisonPanel)) and "paired_intervals" not in data
    if ("field_validation_eligible" not in data and
            ("field_validation" not in data or (projected and data["field_validation"] is None))):
        return "assessed", None
    projected = projected and data.get("status") == "assessed" and not coverage
    declared = coverage.get("status") == "declared_match" and coverage.get("kind") == "project"
    boundary = data.get("boundary")
    checked = (coverage.get("status") == "verified_export_coverage"
               and _EXPORT_BOUNDARIES.get(_scope(coverage)) == coverage.get("boundary") == boundary)
    scoped = ((declared or checked) and boundary in ("grid_ac", "inverter_ac", "array_dc")
              and (_text(coverage.get("id")) or "").strip() and _map(data.get("simulation")).get("annual_complete") is True)
    if (validation and validation["status"] == "assessed" and validation["valid_coverage_pct"]
            and not validation["reasons"] and validation["annual_signed_bias_pct"] is not None
            and len({row["month"] for row in validation["monthly"] if row["paired_intervals"]}) == 12
            and data.get("field_validation_eligible", projected) is True
            and (scoped or projected)):
        return "assessed", None
    return "descriptive_only", _DESCRIPTIVE_REASON


def _comparison(raw):
    wrapped = _map(raw.get("meter_comparison", raw.get("comparison", raw)))
    d = {**wrapped, **(_map(wrapped.get("summary")) if wrapped.get("mode") != "comparison" else {})}
    native = wrapped.get("mode") == "comparison"
    request_fields = ({"timestamp_column", "value_column"} <= d.keys()
                      or {"csv_name", "step_minutes", "timestamp_label"} <= d.keys())
    result_fields = {"matched_intervals", "paired_intervals", "paired_samples", "metrics", "status"}
    if request_fields and not native and result_fields.isdisjoint(d):
        raise ValueError(
            "meter_comparison requires the computed output of pvsyst_read_results(meter_comparison=...), "
            "not raw MeterComparisonRequest parameters."
        )
    column = next((col for col in ("E_Grid", "EOutInv", "EArray") if col in _map(wrapped.get("summary"))), "")
    if native and column:
        d.update(_map(wrapped["summary"][column]))
    coverage = _map(d.get("physical_coverage"))
    meter, metrics = _map(d.get("meter")), _map(d.get("metrics"))
    boundary = (_text(d.get("meter_boundary")) or _text(d.get("boundary"))
                or _scope(d.get("meter_scope")) or _scope(d.get("scope"))
                or {"E_Grid": "grid_ac", "EOutInv": "inverter_ac", "EArray": "array_dc"}.get(column, "unspecified"))
    matched = _count(d.get("matched_intervals", d.get("paired_intervals", d.get("paired_samples"))))
    expected = _count(d.get("expected_intervals", d.get("rows")))
    pct = _num(d.get("coverage_pct"))
    if pct is None:
        fraction = _num(d.get("coverage_fraction", d.get("paired_coverage")))
        pct = 100 * fraction if fraction is not None else (100 * matched / expected if expected else None)
    reason = (_blocked(raw, wrapped, d, coverage) or _boundary_problem(d, boundary) or
              ("Physical scope mismatch: comparison column is not grid-meter energy"
               if native and column in {"EArray", "EOutInv"} and boundary in {"ac_meter", "grid_ac"} else None))
    scope = _map(d.get("meter_scope", d.get("scope")))
    meter_id = _text(d.get("meter_id")) or _text(meter.get("meter_id"))
    for declared in (scope, coverage):
        if not meter_id and _scope(declared) == "ac_meter":
            meter_id = _text(declared.get("id"))
    base = dict(meter_boundary=boundary, meter_id=meter_id,
                matched_intervals=matched, expected_intervals=expected, coverage_pct=pct,
                excluded_intervals=_count(d.get("excluded_intervals", max(0, expected - matched))),
                warnings=_strings(d.get("warnings"), coverage.get("warning"),
                                  "Native result-column pairing does not establish an independent meter identity."
                                  if native and not meter_id else None))
    if reason:
        return MeterComparisonPanel(status="blocked", reason=reason, **base)
    validation = _field_validation(d.get("field_validation"))
    if not matched or d.get("status") in {"not_assessed", "no_complete_pairs"}:
        if validation is not None:
            validation.update(status="not_assessed", valid_coverage_pct=0, annual_signed_bias_pct=None,
                              monthly=[row for row in validation["monthly"] if not row["paired_intervals"]])
        return MeterComparisonPanel(status="not_assessed", reason="No usable paired intervals; field accuracy not assessed",
                                    field_validation=validation, **base)
    bias = _num(d.get("signed_bias_pct", metrics.get("signed_bias_pct", d.get("paired_relative_change_pct"))))
    rmse = _num(d.get("nrmse_pct", metrics.get("nrmse_pct")))
    reference = _num(metrics.get("meter_kwh"))
    if reference and matched:
        if bias is None and _num(metrics.get("bias_kwh")) is not None:
            bias = 100 * metrics["bias_kwh"] * matched / reference
        if rmse is None and _num(metrics.get("rmse_kwh")) is not None:
            rmse = 100 * metrics["rmse_kwh"] * matched / abs(reference)
    status, reason = _comparison_status(d, coverage, validation)
    if validation is not None:
        validation["status"] = status
    return MeterComparisonPanel(status=status, reason=reason, field_validation=validation,
                                signed_bias_pct=_num(bias), nrmse_pct=_num(rmse),
                                seasonal_bias=_rows(d.get("seasonal_bias", d.get("monthly_bias")), _SEASON), **base)


def _billing_rows(source):
    rows = []
    if not isinstance(source, (tuple, list)):
        return ()
    for raw in source:
        item = _map(raw)
        row = next(iter(_rows([item], _MONTH)), {})
        scenarios = _map(item.get("scenarios"))
        for name, bill, peak in (("no_storage", "baseline_bill", "peak_demand_before_kw"),
                                 ("solar_charge", "solar_bill", None),
                                 ("grid_enabled", "storage_bill", "peak_demand_after_kw")):
            values = _map(scenarios.get(name))
            for key, field in ((bill, "total_charge"), (peak, "peak_kw")):
                if key and _num(values.get(field)) is not None:
                    row[key] = values[field]
        if row:
            rows.append(row)
    return tuple(rows)


def _settlement(raw):
    d = _map(raw.get("meter_settlement", raw.get("settlement", raw)))
    data = {**d, **_map(d.get("summary"))}
    base = dict(meter_id=_text(data.get("meter_id")), tariff_version=_text(data.get("tariff_version")),
                currency=_text(data.get("currency", raw.get("currency"))),
                warnings=_strings(data.get("warnings"), data.get("disclosures")))
    reason = _blocked(raw, d, data) or _boundary_problem(data, data.get("meter_boundary"))
    if data.get("bill_check") in {"mismatch", "needs_review"}:
        reason = reason or "Settlement differs from the supplied bill"
    if reason:
        return MeterSettlementSummary(status="blocked", reason=reason, **base)
    rows = _billing_rows(data.get("monthly_rows", data.get("monthly", data.get("cycles"))))
    cycles = _count(data.get("cycles", len(rows))) if not isinstance(data.get("cycles"), list) else len(rows)
    totals = _map(data.get("period_totals"))
    charges = _map(totals.get("total_charges"))
    amounts = {}
    for key, name, row_key in (("baseline_bill_total", "no_storage", "baseline_bill"),
                               ("solar_bill_total", "solar_charge", "solar_bill"),
                               ("storage_bill_total", "grid_enabled", "storage_bill")):
        amounts[key] = _num(data.get(key, charges.get(name)))
        if amounts[key] is None and rows and all(_num(r.get(row_key)) is not None for r in rows):
            amounts[key] = sum(r[row_key] for r in rows)
    savings = _num(data.get("annual_savings", totals.get("total_savings")))
    if savings is None and amounts["baseline_bill_total"] is not None and amounts["storage_bill_total"] is not None:
        savings = amounts["baseline_bill_total"] - amounts["storage_bill_total"]
    if not cycles or data.get("status") == "not_assessed" or not any(v is not None for v in (*amounts.values(), savings)):
        return MeterSettlementSummary(status="not_assessed", reason="No usable billing cycles; settlement not assessed", **base)
    for key in ("peak_demand_before_kw", "peak_demand_after_kw"):
        amounts[key] = _num(data.get(key))
        if amounts[key] is None:
            amounts[key] = max((r[key] for r in rows if _num(r.get(key)) is not None), default=None)
    return MeterSettlementSummary(status="assessed", cycles=cycles, annual_savings=savings, monthly_rows=rows, **amounts, **base)


def build_meter_report_bundle(*, meter_comparison: dict | None = None, meter_settlement: dict | None = None) -> MeterReportBundle:
    comparison = _comparison(meter_comparison) if meter_comparison is not None else None
    settlement = _settlement(meter_settlement) if meter_settlement is not None else None
    states = [panel.status for panel in (comparison, settlement) if panel]
    status = states[0] if states else "not_assessed"
    if "blocked" in states:
        status = "blocked"
    return MeterReportBundle(comparison, settlement, status,
                             _strings(*(panel.warnings for panel in (comparison, settlement) if panel)))


_LABELS = {
    "title": ("Meter validation", "电表验证"), "overall_status": ("Overall status", "总体状态"),
    "comparison": ("Measured vs modeled", "实测与模拟对比"), "settlement": ("Meter settlement", "电表结算"),
    "status": ("Status", "状态"), "reason": ("Reason", "原因"), "warnings": ("Warnings", "提示"),
    "field_validation": ("Field assessment", "现场评估"), "monthly": ("Monthly field metrics", "逐月现场指标"),
    "valid_coverage_pct": ("Valid coverage (%)", "有效覆盖率 (%)"), "paired_intervals": ("Paired intervals", "配对时段数"),
    "annual_signed_bias_pct": ("Annual signed bias (%)", "年度有符号偏差 (%)"),
    "meter_boundary": ("Meter boundary", "计量边界"), "meter_id": ("Meter ID", "电表编号"),
    "matched_intervals": ("Matched intervals", "配对时段数"), "expected_intervals": ("Expected intervals", "预期时段数"),
    "coverage_pct": ("Coverage (%)", "覆盖率 (%)"), "signed_bias_pct": ("Signed bias (%)", "有符号偏差 (%)"),
    "nrmse_pct": ("NRMSE (%)", "归一化均方根误差 (%)"), "excluded_intervals": ("Excluded intervals", "排除时段数"),
    "seasonal_bias": ("Seasonal or monthly bias", "分季或分月偏差"), "monthly_rows": ("Billing cycles", "各期账单"),
    "tariff_version": ("Tariff version", "电价版本"), "currency": ("Currency", "币种"),
    "cycles": ("Cycle count", "结算周期数"), "baseline_bill_total": ("Baseline bill total", "基准账单总额"),
    "solar_bill_total": ("Solar bill total", "光伏账单总额"), "storage_bill_total": ("Storage bill total", "储能账单总额"),
    "annual_savings": ("Savings for supplied cycles", "所给周期节省额"), "peak_demand_before_kw": ("Peak before (kW)", "调整前最大需量 (kW)"),
    "peak_demand_after_kw": ("Peak after (kW)", "调整后最大需量 (kW)"), "month": ("Month", "月份"), "season": ("Season", "季节"),
    "period": ("Period", "周期"), "start": ("Start", "起始"), "end_exclusive": ("End (exclusive)", "截止（不含）"),
    "baseline_bill": ("Baseline bill", "基准账单"), "solar_bill": ("Solar bill", "光伏账单"), "storage_bill": ("Storage bill", "储能账单"),
    "total_savings": ("Savings", "节省额"), "bias_pct": ("Bias (%)", "偏差 (%)"),
    "measured_kwh": ("Measured (kWh)", "实测电量 (kWh)"), "modeled_kwh": ("Modeled (kWh)", "模拟电量 (kWh)"),
}


def _report_rows(bundle, language):
    def label(key):
        return _LABELS[key][int(language == "zh")]

    yield [label("overall_status"), bundle.overall_status]
    for panel_name in ("comparison", "settlement"):
        panel = getattr(bundle, panel_name)
        if panel is None:
            continue
        yield [label(panel_name)]
        for key, value in panel.to_dict().items():
            if key in ("seasonal_bias", "monthly_rows", "field_validation"):
                continue
            if key == "warnings":
                for warning in value:
                    yield [label(key), warning]
            elif value is not None:
                yield [label(key), value]
        validation = getattr(panel, "field_validation", None) or {}
        if validation:
            yield [label("field_validation"), validation["status"]]
            for reason in validation["reasons"]:
                yield [label("reason"), reason]
            for key in ("valid_coverage_pct", "annual_signed_bias_pct"):
                if validation[key] is not None:
                    yield [label(key), validation[key]]
        for key in ("seasonal_bias", "monthly_rows", "monthly"):
            rows = validation.get("monthly") if key == "monthly" else getattr(panel, key, ())
            if not rows:
                continue
            yield [label(key)]
            columns = tuple(dict.fromkeys(k for row in rows for k in row if k in _LABELS))
            yield [label(k) for k in columns]
            for row in rows:
                yield [row.get(k) for k in columns]


def render_meter_report_html(bundle: MeterReportBundle, *, language="zh") -> str:
    title = _LABELS["title"][int(language == "zh")]
    def cells(row):
        return "".join("<td>" + escape(str(value) if value is not None else "") + "</td>" for value in row)
    rows = "".join("<tr>" + cells(row) + "</tr>" for row in _report_rows(bundle, language))
    return f"<section class='card'><h2>{title}</h2><table><tbody>{rows}</tbody></table></section>"


def append_meter_validation_sheet(wb, bundle: MeterReportBundle, *, language="zh") -> None:
    ws = wb.create_sheet("Meter_Validation")
    ws.freeze_panes = "B2"
    for row in _report_rows(bundle, language):
        ws.append(row)
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"  # Treat user-supplied IDs and labels as literal text.
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 42
