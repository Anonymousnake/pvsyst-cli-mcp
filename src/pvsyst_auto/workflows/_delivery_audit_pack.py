"""Pre-construction & O&M audit bundle assembly for pvsyst_export_engineering_delivery (v0.41.0)."""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._mv_powerflow import simulate_mv_loadflow_and_short_circuit
from pvsyst_auto.engineering._om_bridge import run_scada_audit_from_config, run_tx_thermal_from_config
from pvsyst_auto.scene._geom_clash import audit_site_layout_clashes
from pvsyst_auto.scene._geotech_wind import audit_wind_foundation_geotech
from pvsyst_auto.scene._hydrology import analyze_dem_hydrology
from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.workflows._delivery_hooks import inject_preconstruction_sheets_into_xlsx
from pvsyst_auto.workflows._pareto_opt import optimize_predesign_pareto

_ALLOWED_AUDIT_KEYS = frozenset({
    "geotech_wind", "hydrology", "clash_audit", "mv_powerflow",
    "tx_thermal", "scada_diag", "pareto_opt",
    "tables", "title", "asset_positions", "include_excel", "include_dxf",
})


_REQUIRED_PRECOMPUTED: dict[str, tuple[str, ...]] = {
    "mv_powerflow": ("energy", "voltage_thermal", "iec60909_short_circuit"),
    "hydrology": ("scs_cn_runoff_mm", "drainage_polyline_count", "high_risk_asset_count"),
    "clash_audit": ("total_clashes", "compliance_pass", "clashes"),
    "geotech_wind": ("v_design_ms", "zone_counts", "max_embed_depth_m", "total_foundation_steel_tonnes"),
    "pareto_opt": ("evaluated_count", "pareto_front_count", "pareto_front", "champions"),
    "tx_thermal": ("peak_top_oil_c", "peak_hotspot_c", "annual_ageing_days", "thermal_compliance"),
    "scada_diag": ("site_temp_corrected_pr_pct", "site_availability_pct", "fault_summary"),
}


def _validate_precomputed(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    req = _REQUIRED_PRECOMPUTED.get(name, ())
    missing = [k for k in req if k not in raw]
    if missing:
        raise ValueError(f"Incomplete precomputed engineering_audits.{name} payload; missing key(s): {', '.join(missing)}")
    if name == "mv_powerflow":
        sc = raw.get("iec60909_short_circuit")
        en = raw.get("energy")
        vt = raw.get("voltage_thermal")
        if (
            not isinstance(sc, dict)
            or "max_ik3_ka" not in sc
            or "recommended_switchgear_icu_ka" not in sc
            or not isinstance(en, dict)
            or "annual_mv_loss_pct" not in en
            or not isinstance(vt, dict)
            or "voltage_compliant" not in vt
            or "thermal_compliant" not in vt
        ):
            raise ValueError(
                "Incomplete precomputed engineering_audits.mv_powerflow nested energy/voltage_thermal/iec60909_short_circuit fields"
            )
    return dict(raw)


def _audit_review_reasons(resolved: dict[str, dict[str, Any]]) -> list[str]:
    reasons: list[str] = []
    if (mv := resolved.get("mv_powerflow")) is not None:
        vt = mv.get("voltage_thermal") or {}
        if mv.get("loadflow_converged") is False:
            reasons.append("MV load-flow did not converge across all steps")
        if vt.get("thermal_compliant") is False:
            reasons.append(f"MV branch thermal limit exceeded (max loading {vt.get('max_branch_loading_pct')}%)")
        if vt.get("voltage_compliant") is False:
            reasons.append(f"MV bus voltage limits violated ({vt.get('voltage_violation_hours')} h)")
    if (cl := resolved.get("clash_audit")) is not None and cl.get("compliance_pass") is False:
        reasons.append(f"GA clash audit failed ({cl.get('total_clashes', 0)} clashes)")
    if (hy := resolved.get("hydrology")) is not None and int(hy.get("high_risk_asset_count") or 0) > 0:
        reasons.append(f"DEM hydrology flagged {hy['high_risk_asset_count']} high-risk flood asset(s)")
    if (gw := resolved.get("geotech_wind")) is not None:
        if gw.get("foundation_section_feasible") is False:
            reasons.append("ASCE 7-22 pile foundation section unverified or overstressed")
        if int(gw.get("aeroelastic_unstable_count") or 0) > 0:
            reasons.append(f"Tracker aeroelastic check flagged {gw['aeroelastic_unstable_count']} table(s)")
    if (tx := resolved.get("tx_thermal")) is not None and tx.get("thermal_compliance") is False:
        reasons.append(f"IEC 60076-7 transformer thermal compliance failed (peak hot-spot {tx.get('peak_hotspot_c')} C)")
    if (sc := resolved.get("scada_diag")) is not None:
        faults = {k: v for k, v in (sc.get("fault_summary") or {}).items() if k not in ("healthy", "unassessed") and int(v) > 0}
        if faults:
            reasons.append(f"IEC 61724-1 SCADA audit flagged inverter faults: {faults}")
    return reasons


def _resolve_or_run(
    name: str,
    raw: Any,
    *,
    sfi_csv_path: Path | None,
    workspace: Path,
    tables_fallback: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"engineering_audits.{name} must be an object")
    if "backend" in raw:
        return _validate_precomputed(name, raw)
    if name == "geotech_wind":
        kw = dict(raw)
        if "tables" not in kw and tables_fallback:
            kw["tables"] = tables_fallback
        return audit_wind_foundation_geotech(**kw)
    if name == "hydrology":
        return analyze_dem_hydrology(**raw)
    if name == "clash_audit":
        return audit_site_layout_clashes(**raw)
    if name == "mv_powerflow":
        return simulate_mv_loadflow_and_short_circuit(**raw)
    if name == "tx_thermal":
        return run_tx_thermal_from_config(raw, sfi_csv_path=sfi_csv_path)
    if name == "scada_diag":
        return run_scada_audit_from_config(raw, workspace=workspace)
    if name == "pareto_opt":
        return optimize_predesign_pareto(**raw)
    raise ValueError(f"Unsupported engineering audit domain: {name}")


def _audit_markdown_section(resolved: dict[str, dict[str, Any]]) -> str:
    lines = ["", "## Pre-Construction & O&M Audits (v0.41.0)", ""]
    if (mv := resolved.get("mv_powerflow")) is not None:
        en = mv.get("energy") or mv
        sc = mv.get("iec60909_short_circuit") or mv
        lines.append(
            f"- **MV Power-Flow & IEC 60909**: annual loss {en.get('annual_mv_loss_pct', 0.0)}%, "
            f"max Ik3'' {sc.get('max_ik3_ka', 0.0)} kA (switchgear Icu {sc.get('recommended_switchgear_icu_ka', 0.0)} kA)."
        )
    if (hy := resolved.get("hydrology")) is not None:
        lines.append(
            f"- **DEM Hydrology**: SCS-CN runoff {hy.get('scs_cn_runoff_mm', 0.0)} mm, "
            f"{hy.get('drainage_polyline_count', 0)} drainage channels, {hy.get('high_risk_asset_count', 0)} high-risk assets."
        )
    if (cl := resolved.get("clash_audit")) is not None:
        lines.append(
            f"- **GA Clash Audit**: {cl.get('total_clashes', 0)} clashes (compliance_pass={cl.get('compliance_pass')})."
        )
    if (gw := resolved.get("geotech_wind")) is not None:
        lines.append(
            f"- **ASCE 7-22 Geotech**: v_design {gw.get('v_design_ms', 0.0)} m/s ({gw.get('exposure_category', 'C')}), "
            f"max embed {gw.get('max_embed_depth_m', 0.0)} m, foundation steel {gw.get('total_foundation_steel_tonnes', 0.0)} t, "
            f"section_feasible={gw.get('foundation_section_feasible')}."
        )
    if (tx := resolved.get("tx_thermal")) is not None:
        lines.append(
            f"- **IEC 60076-7 Transformer**: peak hot-spot {tx.get('peak_hotspot_c', 0.0)} C, "
            f"ageing {tx.get('annual_ageing_days', 0.0)} d/yr, headroom {tx.get('overload_headroom_pu', 0.0)} pu, "
            f"compliant={tx.get('thermal_compliance')}."
        )
    if (sc := resolved.get("scada_diag")) is not None:
        lines.append(
            f"- **IEC 61724-1 SCADA**: temp-corrected PR {sc.get('site_temp_corrected_pr_pct', 0.0)}%, "
            f"availability {sc.get('site_availability_pct', 0.0)}%, faults={sc.get('fault_summary', {})}."
        )
    if (po := resolved.get("pareto_opt")) is not None:
        ch = (po.get("champions") or {}).get("min_lcoe") or {}
        lines.append(
            f"- **Pareto Front**: {po.get('pareto_front_count', 0)} non-dominated / {po.get('evaluated_count', 0)} evaluated "
            f"(min LCOE={ch.get('lcoe')}, IRR={ch.get('irr_pct')}%)."
        )
    return "\n".join(lines) + "\n"


def prepare_delivery_audit_pack(
    store,
    task: dict[str, Any],
    *,
    audits_cfg: dict[str, Any] | None,
    excel_source_path: Path | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Validate and optionally stage in-memory ZIP audit artifacts without mutating workspace files."""
    if audits_cfg is None:
        return {"enabled": False, "domains": [], "extra_payloads": {}, "markdown_section": "", "audit_results": {}}
    if not isinstance(audits_cfg, dict):
        raise ValueError("engineering_audits must be an object")
    unknown = sorted(set(audits_cfg) - _ALLOWED_AUDIT_KEYS)
    if unknown:
        raise ValueError("Unknown engineering_audits key(s): " + ", ".join(unknown))

    domain_keys = [
        k for k in ("mv_powerflow", "hydrology", "clash_audit", "geotech_wind", "pareto_opt", "tx_thermal", "scada_diag")
        if audits_cfg.get(k) is not None
    ]
    if not domain_keys:
        raise ValueError("engineering_audits must specify at least one audit domain")

    tables_fallback = audits_cfg.get("tables")
    if tables_fallback is not None and not isinstance(tables_fallback, list):
        raise ValueError("engineering_audits.tables must be a list of table dicts")

    include_excel = bool(audits_cfg.get("include_excel", True))
    include_dxf = bool(audits_cfg.get("include_dxf", any(k in domain_keys for k in ("hydrology", "clash_audit", "geotech_wind"))))

    csv_art = (task.get("artifacts") or {}).get("csv")
    sfi_csv_path = Path(csv_art) if csv_art and Path(csv_art).is_file() else None
    if sfi_csv_path is None and csv_art:
        cand = store.workspace / "Results" / Path(csv_art).name
        if cand.is_file():
            sfi_csv_path = cand

    planned_members = ["audits/audit_summary.json"]
    if include_excel:
        planned_members.append("audits/preconstruction_audits.xlsx")
    if include_dxf:
        planned_members.append("audits/layout_with_audits.dxf")

    if dry_run:
        for k in domain_keys:
            if not isinstance(audits_cfg[k], dict):
                raise ValueError(f"engineering_audits.{k} must be an object")
            if "backend" in audits_cfg[k]:
                _validate_precomputed(k, audits_cfg[k])
        pre_reasons = _audit_review_reasons({k: audits_cfg[k] for k in domain_keys if "backend" in audits_cfg[k]})
        return {
            "enabled": True,
            "status": "planned",
            "domains": domain_keys,
            "planned_files": planned_members,
            "extra_payloads": {},
            "markdown_section": f"\n## Pre-Construction & O&M Audits (Planned)\n\nDomains: {', '.join(domain_keys)}\n",
            "audit_results": {},
            "review_required": bool(pre_reasons),
            "review_reasons": pre_reasons,
        }

    resolved: dict[str, dict[str, Any]] = {}
    for k in domain_keys:
        resolved[k] = _resolve_or_run(
            k,
            audits_cfg[k],
            sfi_csv_path=sfi_csv_path,
            workspace=store.workspace,
            tables_fallback=tables_fallback,
        )

    extra_payloads: dict[str, bytes] = {
        "audits/audit_summary.json": json.dumps(resolved, ensure_ascii=False, indent=2).encode("utf-8"),
    }
    with tempfile.TemporaryDirectory(prefix="pvsyst_delivery_audits_") as td:
        td_path = Path(td)
        if include_excel:
            xlsx_tmp = td_path / "preconstruction_audits.xlsx"
            if excel_source_path is not None and excel_source_path.is_file():
                shutil.copy2(excel_source_path, xlsx_tmp)
            inj = inject_preconstruction_sheets_into_xlsx(
                xlsx_tmp,
                mv_powerflow=resolved.get("mv_powerflow"),
                hydrology=resolved.get("hydrology"),
                clash_audit=resolved.get("clash_audit"),
                geotech_wind=resolved.get("geotech_wind"),
                pareto_opt=resolved.get("pareto_opt"),
                tx_thermal=resolved.get("tx_thermal"),
                scada_diag=resolved.get("scada_diag"),
            )
            if inj["sheet_count"] > 0 and xlsx_tmp.is_file():
                extra_payloads["audits/preconstruction_audits.xlsx"] = xlsx_tmp.read_bytes()

        if include_dxf:
            ws_tmp = td_path / "ws"
            (ws_tmp / "Results").mkdir(parents=True, exist_ok=True)
            dxf_meta = export_pv_layout_dxf(
                workspace=ws_tmp,
                output_name="layout_with_audits.dxf",
                title=str(audits_cfg.get("title") or f"{task.get('working_project', 'PV')} Audited GA Layout"),
                tables=tables_fallback,
                hydrology=resolved.get("hydrology"),
                clash_audit=resolved.get("clash_audit"),
                geotech_wind=resolved.get("geotech_wind"),
                asset_positions=audits_cfg.get("asset_positions"),
                overwrite=True,
            )
            extra_payloads["audits/layout_with_audits.dxf"] = Path(dxf_meta["dxf_path"]).read_bytes()

    reasons = _audit_review_reasons(resolved)
    return {
        "enabled": True,
        "status": "completed",
        "domains": domain_keys,
        "planned_files": list(extra_payloads.keys()),
        "extra_payloads": extra_payloads,
        "markdown_section": _audit_markdown_section(resolved),
        "audit_results": resolved,
        "review_required": bool(reasons),
        "review_reasons": reasons,
    }
