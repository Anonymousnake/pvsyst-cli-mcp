"""Publish selector evidence alongside the ordinary HTML and XLSX engineering report."""
from __future__ import annotations

from html import escape
from io import BytesIO
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

from pvsyst_auto.project.paths import atomic_replace, is_reparse_point, project_path, publish_new, replace_checked, safe_filename, workspace_file
from pvsyst_auto.workflows._report_run import load_house_run_layout, resolve_scenario_house_run
from pvsyst_auto.workflows.preview_html import render_report_preview_html_staged
from pvsyst_auto.workflows.report import generate_report


def _local(workspace, folder, name, suffix):
    path = workspace_file(workspace, folder, name, suffix)
    expected = workspace.resolve() / folder / name
    if path != expected or is_reparse_point(expected.parent) or is_reparse_point(expected):
        raise ValueError("Linked comparison artifacts are not supported")
    return path


def _source(workspace, value, suffix, folders):
    p = Path(value)
    for folder in folders:
        local = _local(workspace, folder, p.name, suffix)
        if (p == local or p == Path(p.name) or p == Path(workspace) / folder / p.name
                or (p.is_absolute() and ".." not in p.parts and not p.is_symlink() and not p.parent.is_symlink() and p.resolve() == local)) and local.is_file():
            return local
    raise ValueError(f"Missing or non-workspace comparison input: {p.name}")


def _public(value, workspace):
    s = str(value)
    for root in (str(workspace.resolve()), workspace.resolve().as_posix()):
        s = re.sub(re.escape(root) + r"(?=[/\\]|\b)", "[workspace]", s, flags=re.I)
    # Gate messages may contain file locations unrelated to this workspace.
    return re.sub(r"(?:[A-Za-z]:[/\\]|\\\\)[^\r\n;]+", "[local path]", s)


def _selector_financials(row, economics):
    by_label = {r["label"]: r.get("financials") or {} for r in (economics or {}).get("scenarios", [])}
    fin = by_label.get(row["label"], {})
    return ["BLOCKED" if row["gate"] == "BLOCKED" else fin.get(k)
            for k in ("npv", "irr_pct", "lcoe", "simple_payback_years")]


_SUBSET = "Scoped Subset Leader (Unsimulated Contenders)"


def _index(rows, workspace, economics, notices=()):
    def cell(value):
        return "<td>" + escape(_public(value, workspace)) + "</td>"

    lines = []
    for row in rows:
        name = row.get("preview_html_name")
        link = f'<a href="{escape(quote(name, safe=""))}">3D preview</a>' if name else "Unavailable"
        role = row["role"]
        role_cell = f"<td><strong>{escape(role)}</strong></td>" if role in ("Recommended", _SUBSET) else cell(role)
        lines.append("<tr>" + "".join(cell(row[k]) for k in ("label", "architecture", "installed_dc_kw", "gate"))
                     + role_cell + cell("; ".join(row["blockers"])) + "<td>" + link + "</td>"
                     + "".join(cell(v if v is not None else "\u2014") for v in
                               [*_selector_financials(row, economics), row.get("year1_energy_kwh"), row.get("pr_percent")]) + "</tr>")
    headers = ("Label", "Architecture", "DC kWp", "Gate", "Role", "Blockers", "Preview", "NPV", "IRR (%)", "LCOE", "Payback (years)", "Year-1 grid energy (kWh)", "PR (%)")
    note = ("<p>Blocked options are shown for diagnosis only. The standard report withholds its "
            "investment headline when any selector gate is blocked.</p>" if any(
                r["gate"] == "BLOCKED" for r in rows) else "")
    note = "".join(f"<p><strong>{escape(n)}</strong></p>" for n in notices) + note
    return ('<section class="card" id="selector-comparison"><h2>Design Option Comparison &amp; 3D Preview Index</h2>' + note +
            '<table><thead><tr>' + "".join(f"<th>{h}</th>" for h in headers) + "</tr></thead><tbody>"
            + "".join(lines) + "</tbody></table></section>")


def _add_evidence_sheet(path, rows, economics, notices=()):
    """Keep eligible selector KPIs separate from the conservatively gated base report."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font

    before = path.read_bytes()
    wb = load_workbook(BytesIO(before))
    try:
        sheet = wb.create_sheet("Selector Evidence", 0)
        wb.active = 0
        sheet.append(["Label", "Architecture", "DC kWp", "Gate", "Role", "Blockers", "Preview",
                      "NPV", "IRR (%)", "LCOE", "Simple payback (years)", "Year-1 grid energy (kWh)", "PR (%)"])
        sheet.freeze_panes = "B2"
        for idx, row in enumerate(rows, 2):
            vals = [row[k] for k in ("label", "architecture", "installed_dc_kw", "gate", "role")]
            vals.extend(["; ".join(row["blockers"]), row.get("preview_html_name")])
            vals.extend([*_selector_financials(row, economics), row.get("year1_energy_kwh"), row.get("pr_percent")])
            for col, val in enumerate(vals, 1):
                cell = sheet.cell(idx, col, val)
                if isinstance(val, str):
                    cell.data_type = "s"  # Labels and reasons are data, never workbook formulas.
                if row["role"] in ("Recommended", _SUBSET):
                    cell.font = Font(bold=True, color="166534")
        for col, width in zip("ABCDEFGHIJK", [28, 22, 14, 13, 19, 52, 32, 16, 15, 14, 22]):
            sheet.column_dimensions[col].width = width
        for notice in notices:
            sheet.append([notice])
            sheet.cell(sheet.max_row, 1).data_type = "s"
        if notices:
            sheet.column_dimensions["A"].width = 52
            sheet.column_dimensions["E"].width = 50
        output = BytesIO()
        wb.save(output)
    finally:
        wb.close()
    replace_checked(path, before, output.getvalue(), Path.read_bytes, "Comparison workbook changed during publication")


def build_selector_comparison_report(*, workspace: Path, store, spec: dict, candidates: list[dict],
                                     gate_result: dict, economics: dict | None, dry_run: bool,
                                     comparison_scope: dict[str, Any] | None = None) -> dict | None:
    """Plan without touching disk, or report every simulated option in selector rank order."""
    rep = spec.get("report")
    if rep is None:
        return None
    prefix = safe_filename(spec["project_prefix"], "")
    html_name = rep.get("output_name") or f"{prefix}_design_comparison.html"
    xlsx_name = rep.get("excel_output_name")
    explicit = rep.get("interactive_3d_name")
    if explicit is not None:
        safe_filename(explicit, ".html")
    enabled = explicit is not None or rep.get("include_3d_layout") is True
    overwrite = rep.get("overwrite", False)
    if type(overwrite) is not bool:
        raise ValueError("report.overwrite must be a boolean")
    used = set()

    def reserve(name, suffix):
        target = _local(workspace, "Results", name, suffix)
        if name.casefold() in used:
            raise ValueError("Comparison output names must be distinct")
        used.add(name.casefold())
        if not dry_run and target.exists() and not overwrite:
            raise FileExistsError(f"Report already exists: {name}; choose a new name or set overwrite=true")
        return target

    out = reserve(html_name, ".html")
    excel = reserve(xlsx_name, ".xlsx") if xlsx_name is not None else None
    decisions = {g["label"]: g for g in gate_result.get("candidates", [])}
    winner = gate_result.get("recommended_label")
    scope = comparison_scope or {}
    missing = [_public(label, workspace) for label in scope.get("unsimulated_labels") or ()]
    partial = bool(missing or scope.get("simulated_count", 0) < scope.get("planned_count", 0))
    notices = (["Unsimulated contenders: " + ", ".join(missing)] if missing else [])
    if scope.get("top_blocked_by_gate"):
        notices.append("Numeric leader blocked by the evidence gate.")
    blocked_labels, rows, scenes, scenarios = [], [], [], []
    language = rep.get("language", spec.get("report_language", "en"))
    ordered = sorted(enumerate(candidates, 1), key=lambda pair: (
        pair[1].get("rank") is None, pair[1].get("rank") or 0))
    for original_index, c in ordered:
        if c.get("sim_status") not in (None, "completed", "needs_review"):
            continue
        label = c["label"]
        gate = decisions.get(label, {})
        eligible = (gate.get("eligible", c.get("gate_eligible")) is True
                    and c.get("gate_eligible") is not False and gate.get("confidence_tier") != "red"
                    and c.get("confidence_tier") != "red" and c.get("recommendation_role") != "diagnostic_only"
                    and not gate.get("red_count") and not (gate.get("blockers") or c.get("gate_blockers")))
        blockers = [_public(b, workspace) for b in (gate.get("blockers") or c.get("gate_blockers") or [])]
        if not eligible and not dry_run:
            blocked_labels.append(label)
        review = ((gate.get("yellow_count") or c.get("yellow_count") or 0) > 0 or gate.get("confidence_tier") in ("yellow", "needs_review")
                  or c.get("sim_status") == "needs_review" or c.get("confidence_tier") in ("yellow", "needs_review"))
        role = ("Diagnostic Only" if not eligible else "Eligible" if label != winner
                else _SUBSET if partial else "Recommended")
        manifest = c.get("house_run_manifest")
        scene = c.get("layout_preview") or c.get("scene_preview")
        # Older/resumed ground runs may carry the solved geometry only in their
        # saved variant. Use observed tables, never synthesize a layout for a link.
        if enabled and not dry_run and not (manifest or scene) and c.get("project") and c.get("variant"):
            from pvsyst_auto.workflows.report_layout import extract_vc_layout_preview
            native = project_path(workspace, c["project"], c["variant"])
            if native.is_file():
                if is_reparse_point(native) or is_reparse_point(native.parent):
                    raise ValueError("Linked native layout evidence is not supported")
                scene = extract_vc_layout_preview(native.read_text(encoding="utf-8-sig"))
        name = None
        if enabled and (dry_run or scene or manifest):
            idx = c.get("selector_index", original_index)
            name = c.get("preview_html_name") or (explicit if idx == 1 and explicit else f"{prefix}_{idx:02d}_preview.html")
            if not name.startswith(prefix + "_") and name != explicit:
                raise ValueError("Candidate preview is outside the reserved project family")
            target = reserve(name, ".html")
        rows.append(dict(label=label, architecture=c.get("architecture", ""), installed_dc_kw=c.get("installed_dc_kw", ""),
                         year1_energy_kwh=c.get("year1_energy_kwh"), pr_percent=c.get("pr_percent"),
                         gate="BLOCKED" if not eligible else "REVIEW" if review else "PASS", role=role, blockers=blockers, preview_html_name=name))
        if dry_run:
            continue
        csv_value = c.get("csv_path") or c.get("csv_name")
        csv = _source(workspace, csv_value, ".csv", ("Results", "UserHourly")) if csv_value else None
        sc = {k: c.get(k) for k in ("label", "project", "variant", "installed_dc_kw", "capex_total", "annual_opex")}
        if _public(label, workspace) != label:
            raise ValueError("Scenario labels must not contain local paths")
        if csv:
            sc["csv_name"] = csv.name
        if manifest:
            path = _source(workspace, manifest, "_house_task.json", ("Results",))
            if path.stat().st_size > 32 * 1024 * 1024:
                raise ValueError("Oversized house run manifest")
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict) or record.get("status") not in ("completed", "needs_review"):
                raise ValueError("Comparison needs a completed house run")
            sc["house_run_manifest"] = path.name
            sc = resolve_scenario_house_run(workspace, sc)
            if name:
                scene = {**load_house_run_layout(workspace, path.name, store=store), **(scene or {})}
            if not csv:
                csv = _source(workspace, sc["csv_name"], ".csv", ("Results",))
        if not csv:
            raise ValueError("Every simulated candidate needs CSV evidence for comparison reporting")
        scenarios.append(sc)
        if name:
            if not isinstance(scene, dict) or (scene.get("terrain") or {}).get("auto_dem"):
                raise ValueError("Comparison preview requires a local resolved scene")
            scenes.append((target, scene, csv, label, not eligible))
    previews = [{"label": row["label"], "preview_html_name": row["preview_html_name"]}
                for row in rows if row["preview_html_name"]]
    meta = dict(output_name=html_name, excel_output_name=xlsx_name, candidate_previews=previews,
                recommended_label=winner if winner not in blocked_labels else None, diagnostic_only_labels=blocked_labels)
    if dry_run:
        return dict(status="planned", dry_run=True, **meta)
    withheld = meta["recommended_label"] is None
    if withheld:
        notices.insert(0, "Recommendation Withheld")
    if partial and not withheld:
        notices.insert(0, _SUBSET)
    # The general report accepts a document-wide gate, not per-row supplied gates.
    # Be conservative: never allow a red option's cash flows into charts or Excel.
    verification = None
    if blocked_labels or withheld:
        verification = {"allow_investment_conclusion": False, "verdict_en": "; ".join(notices)
                        or "Selector evidence blocked one or more options."}
    elif partial:
        verification = {"confidence_tier": "preliminary_with_assumptions", "assumptions_disclosure": notices}
    rendered = []
    for target, scene, csv, label, blocked in scenes:
        doc, _ = render_report_preview_html_staged(
            preview_path=target, workspace=workspace, title=label, layout_preview=scene,
            primary_csv_paths=[csv], primary_csv_weights=None, language=language, gate_blocked=blocked)
        if not doc:
            raise ValueError("Candidate preview renderer produced no document")
        rendered.append((target, doc.encode("utf-8")))
    result = generate_report(
        workspace=workspace, store=store, output_name=html_name, excel_output_name=xlsx_name,
        title=_public(rep.get("title") or f"Greenfield Architecture Comparison ({prefix})", workspace),
        scenarios=scenarios, financial=spec.get("financial"), tariff=spec.get("tariff"),
        **({"calendar": spec["calendar"]} if spec.get("calendar") is not None else {}),
        rank_by=spec.get("rank_by", "npv"), language=language, plotlyjs=rep.get("plotlyjs", "cdn"),
        overwrite=overwrite, dry_run=False, verification_gate=verification,
    )
    for target, payload in rendered:
        (atomic_replace if overwrite else publish_new)(target, payload)
    if excel is not None:
        _add_evidence_sheet(excel, rows, economics, notices)
        result["excel_sheets"] = ["Selector Evidence", *(result.get("excel_sheets") or [])]
    before = out.read_bytes()
    doc = before.decode("utf-8")
    anchor = "</header>"
    if anchor not in doc:
        anchor = "</body>"
    pos = doc.find(anchor)
    if anchor == "</header>" and pos >= 0:
        pos += len(anchor)
    if pos < 0:
        pos = len(doc)
    data = (doc[:pos] + _index(rows, workspace, economics, notices) + doc[pos:]).encode("utf-8")
    replace_checked(out, before, data, Path.read_bytes, "Comparison report changed during publication")
    return {**result, "excel_report_path": result.get("excel_report_path"), "bytes": len(data),
            **({"excel_bytes": excel.stat().st_size} if excel is not None else {}), **meta}
