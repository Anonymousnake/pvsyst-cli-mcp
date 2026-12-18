"""Shared, immutable zone breakdown for HTML, workbook and structured replies."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from html import escape
from math import isfinite, isclose
import re

from pvsyst_auto.contracts.sharded_delivery import ShardDeliveryIndex


def _text(value):
    if not isinstance(value, str):
        return None
    # Only retain the basename of locators. Never forward arbitrary nested data.
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value).strip()
    if not value:
        return None
    if "\\" in value or re.search(r"(?<!<)/", value):
        value = value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return value or None


def _pick(record, *keys):
    return next((record[k] for k in keys if record.get(k) is not None), None)


def _number(value, *, count=False):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value):
        return None
    if count:
        return int(value) if value >= 0 and int(value) == value else None
    return float(value)


@dataclass(frozen=True)
class ShardReportRow:
    zone_name: str | None
    project: str | None
    variant: str | None
    scope: str | None
    orientation_count: int | None
    module_count: int | None
    installed_dc_kw: float | None
    annual_e_grid_kwh: float | None
    pr_pct: float | None
    status: str | None
    csv: str | None
    manifest: str | None
    share_pct: float | None = None


@dataclass(frozen=True)
class ShardReportBundle:
    rows: tuple[ShardReportRow, ...]
    shard_count: int
    total_modules: int | None
    total_installed_dc_kw: float | None
    total_annual_e_grid_kwh: float | None
    reconciled: bool
    reconciliation_warnings: tuple[str, ...]
    compared_totals: tuple[str, ...]

    def to_dict(self):
        return {"rows": [asdict(r) for r in self.rows], "shard_count": self.shard_count,
                "total_modules": self.total_modules, "total_installed_dc_kw": self.total_installed_dc_kw,
                "total_annual_e_grid_kwh": self.total_annual_e_grid_kwh, "reconciled": self.reconciled,
                "reconciliation_warnings": list(self.reconciliation_warnings), "compared_totals": list(self.compared_totals)}


def _row(raw):
    return ShardReportRow(
        _text(_pick(raw, "zone_name", "zone")), _text(raw.get("project")), _text(raw.get("variant")),
        _text(raw.get("scope")), _number(raw.get("orientation_count"), count=True),
        _number(_pick(raw, "module_count", "total_modules", "modules"), count=True),
        _number(_pick(raw, "installed_dc_kw", "dc_kw")),
        _number(_pick(raw, "annual_e_grid_kwh", "grid_energy_kwh")),
        _number(_pick(raw, "pr_pct", "pr_percent")), _text(raw.get("status")),
        _text(_pick(raw, "csv", "csv_member", "csv_path")),
        _text(_pick(raw, "manifest", "manifest_path", "run_manifest", "summary_member")),
    )


def build_shard_report_bundle(sharding_summary, *, primary_dc_kw: float | None = None,
                              primary_annual_kwh: float | None = None) -> ShardReportBundle:
    if isinstance(sharding_summary, ShardDeliveryIndex):
        sharding_summary = sharding_summary.to_dict()
    if not isinstance(sharding_summary, Mapping):
        raise ValueError("Expected a sharding summary or delivery index")
    raw = sharding_summary.get("shards", ())
    if not isinstance(raw, (list, tuple)) or not all(isinstance(r, Mapping) for r in raw):
        raise ValueError("Expected an array of shard records")
    rows = tuple(_row(r) for r in raw)
    count = _number(sharding_summary.get("shard_count", len(rows)), count=True)
    warnings = []
    complete = bool(rows) and count == len(rows)
    if not complete:
        warnings.append("Incomplete shard coverage: declared count and available rows do not form a complete set.")
    if sharding_summary.get("reconciled") is False:
        warnings.append("Source delivery index is not reconciled.")

    def total(key):
        values = [getattr(r, key) for r in rows]
        return sum(values) if complete and all(v is not None for v in values) else None

    modules, dc, energy = (total(k) for k in ("module_count", "installed_dc_kw", "annual_e_grid_kwh"))
    comparisons = []
    for label, actual, declared, primary, floor, fraction in (
            ("DC capacity (kWp)", dc, _pick(sharding_summary, "total_installed_dc_kw", "total_dc_kw"),
             primary_dc_kw, 0.05, 0.005),
            ("Annual yield (kWh)", energy, _pick(sharding_summary, "total_annual_e_grid_kwh", "total_e_grid_kwh"),
             primary_annual_kwh, 1., 0.01),
            ("Modules", modules, sharding_summary.get("total_modules"), None, 0, 0)):
        if actual is None:
            if label != "Modules" or declared is not None:
                warnings.append(f"{label}: incomplete shard measurements; total not verified.")
            continue
        for source, expected in (("summary", declared), ("primary", primary)):
            if expected is None:
                continue
            if _number(expected) is None:
                warnings.append(f"{label}: invalid {source} total.")
                continue
            comparisons.append(f"{source}: {label} = {expected:g}")
            diff, tolerance = abs(actual - expected), max(floor, fraction * abs(expected))
            if diff > tolerance and not isclose(diff, tolerance, rel_tol=1e-12):
                warnings.append(f"{label} mismatch: shards={actual:g}, {source}={expected:g}.")
    if not comparisons:
        warnings.append("No comparable reference totals; reconciliation not verified.")
    if energy:
        rows = tuple(replace(r, share_pct=100 * r.annual_e_grid_kwh / energy) for r in rows)
    return ShardReportBundle(rows, count if count is not None else len(rows), modules, dc, energy,
                             not warnings, tuple(warnings), tuple(comparisons))


_LABELS = {
    "en": ("Multi-Zone Shard Breakdown", ("Zone", "Project", "Variant", "Modules", "DC Capacity (kWp)",
           "Annual Yield (kWh)", "Share (%)", "Status"), "Totals", "Reconciliation", "Reconciled", "Not verified"),
    "zh": ("多分区装机与发电汇总", ("分区", "项目", "变体", "组件数", "直流装机 (kWp)", "年发电量 (kWh)",
           "发电量占比 (%)", "状态"), "合计", "核对结果", "已核对", "未核实"),
}


def _values(bundle, labels):
    for r in bundle.rows:
        yield (r.zone_name, r.project, r.variant, r.module_count, r.installed_dc_kw,
               r.annual_e_grid_kwh, r.share_pct, r.status)
    yield (labels[2], None, None, bundle.total_modules, bundle.total_installed_dc_kw,
           bundle.total_annual_e_grid_kwh, 100 if bundle.total_annual_e_grid_kwh else None, None)


def render_shard_report_html(bundle, *, language: str = "zh") -> str:
    labels = _LABELS[language]

    def cells(tag, row):
        return "".join(f"<{tag}>{escape(str(v)) if v is not None else '—'}</{tag}>" for v in row)

    rows = "".join("<tr>" + cells("td", r) + "</tr>" for r in _values(bundle, labels))
    verdict = labels[4] if bundle.reconciled else labels[5]
    banner = ": ".join((labels[3], verdict))
    if bundle.compared_totals:
        banner += " (" + "; ".join(bundle.compared_totals) + ")"
    note = "Share of total annual yield" if language == "en" else "占全部分区年发电量的比例"
    return (f"<section class='card'><h2>{escape(labels[0])}</h2><table><caption>{escape(note)}</caption><thead><tr>"
            f"{cells('th', labels[1])}</tr></thead><tbody>{rows}</tbody></table>"
            f"<p>{escape(banner)}</p>" + "".join(f"<p>{escape(w)}</p>" for w in bundle.reconciliation_warnings)
            + "</section>")


def append_shard_breakdown_sheet(wb, bundle, *, language: str = "zh") -> None:
    labels = _LABELS[language]
    ws = wb.create_sheet("Zone_Breakdown")
    ws.freeze_panes = "B3"
    rows = ((labels[0],), labels[1], *_values(bundle, labels),
            (labels[3], labels[4] if bundle.reconciled else labels[5]),
            *((s,) for s in bundle.compared_totals), *((w,) for w in bundle.reconciliation_warnings),
            ("Share of total annual yield" if language == "en" else "占全部分区年发电量的比例",))
    for i, row in enumerate(rows, start=1):
        for j, value in enumerate(row, start=1):
            cell = ws.cell(i, j, value)
            if isinstance(value, str):
                cell.data_type = "s"  # Never interpret evidence as Excel syntax.
            elif j == 7:
                cell.number_format = '0.00"%"'
    for col, width in zip("ABCDEFGH", (36, 24, 16, 14, 22, 24, 18, 22)):
        ws.column_dimensions[col].width = width
