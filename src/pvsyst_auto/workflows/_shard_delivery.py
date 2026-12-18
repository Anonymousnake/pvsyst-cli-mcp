"""Summarize bound shard evidence; never derive archive links from host locators."""
from __future__ import annotations

from html import escape
import math
from urllib.parse import quote

from pvsyst_auto.contracts.sharded_delivery import ShardDeliveryIndex, ShardEntry
from pvsyst_auto.project.paths import variant_id

from ._handover_documents import _saved_arrays, encode, safe_evidence
from ._handover_inputs import mapping


def _number(records, keys, *, integer=False):
    for record in records:
        for key in keys:
            n = record.get(key)
            if n is None:
                continue
            if (isinstance(n, bool) or not isinstance(n, (int, float))
                    or not math.isfinite(n) or (integer and (n < 0 or int(n) != n))):
                raise ValueError(f"Invalid shard delivery quantity: {key}")
            return int(n) if integer else float(n)
    return None


def _entry(identity, run, blocks, shard, inventory):
    project = identity["project"]
    data = mapping(run)
    sources = [shard, data, *(mapping(data.get(k)) for k in ("metrics", "plan", "design_summary")),
               mapping(mapping(data.get("utility_summary")).get("capacity")),
               mapping(mapping(data.get("preview")).get("utility_capacity"))]
    arrays = _saved_arrays(blocks)
    modules = _number(sources, ("module_count", "total_modules", "modules_installed"), integer=True)
    if modules is None and arrays and all(all(isinstance(a.get(k), int) and a[k] > 0
            for k in ("NModSerie", "NStringCh")) for a in arrays):
        modules = sum(a["NModSerie"] * a["NStringCh"] for a in arrays)
    orientations = _number(sources, ("orientation_count",), integer=True)
    if orientations is None:
        for source in sources:
            if isinstance(source.get("orientations"), list):
                orientations = len(source["orientations"])
                break
    if orientations is None and arrays and all(isinstance(a.get("NoOrientation"), int) for a in arrays):
        orientations = len({a[k] for a in arrays for k in ("NoOrientation", "NoOrientation2")
                            if isinstance(a.get(k), int) and a[k] >= 0})
    members = {}
    for item in inventory.coverage:
        if item.get("project") != project or item["state"] != "included":
            continue
        snapshot = inventory.snapshots.get(item.get("relative", "").casefold())
        if snapshot and snapshot[1]:
            members[item["role"]] = snapshot[0].relative
    zone = next((shard[k] for k in ("zone_name", "zone", "label") if isinstance(shard.get(k), str)), None)
    # Zone labels are free text, not locators.
    if zone and ("/" in zone or "\\" in zone):
        zone = "[location omitted]"
    var = identity.get("variant") or shard.get("variant")
    return ShardEntry(
        project=project, variant=variant_id(var) if var else None, zone_name=safe_evidence(zone),
        orientation_count=orientations, module_count=modules,
        installed_dc_kw=_number(sources, ("installed_dc_kw", "dc_kw", "nominal_dc_power_kw", "wired_dc_kw")),
        annual_e_grid_kwh=_number(sources, ("annual_e_grid_kwh", "grid_energy_kwh", "total_e_grid_kwh")),
        design_digest=identity.get("design_digest"), csv_member=members.get("csv"),
        summary_member=f"shards/{project}/engineering/summary.json" if run is not None else None,
        preview_member=members.get("preview_html"), dxf_member=members.get("cad"), sld_member=members.get("sld"),
        status=data.get("status", "missing_manifest"),
    )


def _overview(index):
    def cell(value):
        return escape(str(value)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ") if value is not None else "—"

    lines = ["# Shard delivery overview", "",
             "| Project | Zone | Variant | Orientations | Modules | kWp | E_Grid (kWh) | Status | Artifacts |",
             "|---|---|---|---:|---:|---:|---:|---|---|"]
    for s in index.shards:
        values = (s.project, s.zone_name, s.variant, s.orientation_count, s.module_count,
                  s.installed_dc_kw, s.annual_e_grid_kwh, s.status)
        links = []
        for role in ("summary", "csv", "preview", "dxf", "sld"):
            member = getattr(s, role + "_member")
            if member:
                target = member[7:] if member.startswith("shards/") else "../" + member
                links.append(f"[{role}]({quote(target)})")
        lines.append("| " + " | ".join([*(cell(v) for v in values), ", ".join(links)]) + " |")
    lines.extend(["", "## Reconciliation", "", f"Reconciled: {str(index.reconciled).lower()}",
                  f"- Total modules: {cell(index.total_modules)}",
                  f"- Total installed DC (kWp): {cell(index.total_installed_dc_kw)}",
                  f"- Total E_Grid (kWh): {cell(index.total_annual_e_grid_kwh)}",
                  *("- " + cell(n) for n in index.reconciliation_notes)])
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_shard_delivery_documents(project: str, result: dict, spec: dict, rows: list,
                                   inventory) -> tuple[ShardDeliveryIndex, dict[str, bytes]]:
    summary = result["sharding_summary"]
    advertised = {s["project"].casefold(): s for s in summary["shards"]}
    entries = tuple(sorted((_entry(i, run, blocks, advertised[i["project"].casefold()], inventory)
                            for i, run, _, _, _, blocks in rows), key=lambda s: s.project.casefold()))
    notes = []
    for s in entries:
        if s.status == "missing_manifest":
            notes.append(f"{s.project}: missing run manifest.")
        if s.module_count is None or s.installed_dc_kw is None:
            notes.append(f"{s.project}: incomplete module count or DC capacity.")
    totals = []
    for attr, keys, label, absolute, relative in (
            ("module_count", ("total_modules", "module_count"), "module count", 0, 0),
            ("installed_dc_kw", ("total_installed_dc_kw", "installed_dc_kw", "total_dc_kw", "nominal_dc_power_kw"),
             "installed_dc_kw", 0.05, 0.002),
            ("annual_e_grid_kwh", ("total_e_grid_kwh", "annual_e_grid_kwh", "total_annual_e_grid_kwh", "grid_energy_kwh"),
             "annual_e_grid_kwh", 1., 0.005)):
        values = [getattr(s, attr) for s in entries]
        total = sum(values) if all(v is not None for v in values) else None
        totals.append(total)
        for record in (summary, mapping(result.get("metrics"))):
            for key in keys:
                declared = _number([record], [key], integer=attr == "module_count")
                if declared is None or total is None:
                    continue
                if abs(total - declared) > max(absolute, relative * abs(declared)):
                    kind = "energy" if attr == "annual_e_grid_kwh" else "capacity"
                    raise ValueError(f"Shard delivery {kind} reconciliation failed: {label} mismatch "
                                     f"(shards={total}, declared={declared})")
    index = ShardDeliveryIndex(project, len(entries), *totals, reconciled=not notes,
                               reconciliation_notes=tuple(notes), shards=entries)
    docs = {"shards/index.json": encode(index.to_dict()), "shards/OVERVIEW.md": _overview(index)}
    for name in docs:
        inventory.document("shard_delivery_index", name)
    return index, docs
