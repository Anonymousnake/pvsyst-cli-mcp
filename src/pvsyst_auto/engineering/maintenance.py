"""O&M diagnostics bridge wiring IEC 60076-7 transformer thermal & IEC 61724-1 SCADA into MCP results (v0.41.0)."""
from __future__ import annotations

import csv
from datetime import datetime
import io
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering._scada_diag import diagnose_scada_iec61724
from pvsyst_auto.engineering._tx_thermal import simulate_transformer_thermal_ageing
from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.results import ENERGY_TO_KWH, IRRAD_UNIT_KIND, POWER_TO_KW, RegularResultCsv

MAX_SCADA_CSV_BYTES = 16 * 1024 * 1024

_ALLOWED_TX_KEYS = frozenset({
    "rated_kva", "load_kva", "tamb_c", "dt_hours", "power_factor",
    "cooling_mode", "loss_ratio_r", "insulation_type", "design_life_years",
    "max_hotspot_limit_c", "max_top_oil_limit_c", "max_current_pu",
    "rated_top_oil_rise_k", "rated_hotspot_gradient_k", "k21_override",
    "phases", "return_series",
})

_ALLOWED_SCADA_KEYS = frozenset({
    "csv_name", "folder", "poa_column", "tamb_column", "tmod_column", "inv_columns",
    "poa_wm2", "tamb_c", "tmod_c", "inv_power_kw", "inv_rated_dc_kw", "inv_rated_ac_kw",
    "inv_names", "dt_hours", "gamma_p_per_c", "poa_min_wm2", "t_ref_c", "curtailment_limit_kw",
})


def _scale_kw_value(val: float, unit: str, dt_hours: float) -> float | None:
    if unit in POWER_TO_KW:
        return val * POWER_TO_KW[unit]
    if unit in ENERGY_TO_KWH and dt_hours > 0.0:
        return val * ENERGY_TO_KWH[unit] / dt_hours
    return None


def _scale_wm2_value(val: float, unit: str, dt_hours: float) -> float | None:
    info = IRRAD_UNIT_KIND.get(unit)
    if info is None:
        return None
    scale, is_power = info
    if not is_power and dt_hours <= 0.0:
        return None
    return val * (scale * 1000.0) / (1.0 if is_power else dt_hours)


def extract_hourly_load_and_tamb_from_sfi(
    csv_path: Path,
    *,
    power_factor: float = 0.98,
) -> tuple[list[float], list[float], float]:
    """Extract positive apparent load (kVA), ambient temperature (C), and step hours from a PVsyst SFI CSV."""
    if isinstance(power_factor, bool) or not (math.isfinite(float(power_factor)) and 0.5 <= float(power_factor) <= 1.0):
        raise ValueError("tx_thermal.power_factor must be finite in [0.5, 1.0]")
    pf = float(power_factor)
    parsed = RegularResultCsv(csv_path, required_any_of=("E_Grid", "EOutInv", "EArray"))
    col_res = parsed.load_columnar()
    load_kva: list[float] = []
    tamb_c: list[float] = []
    if col_res is not None:
        table, dt_hours = col_res
        p_col = next((c for c in ("E_Grid", "EOutInv", "EArray") if c in parsed.idx), None)
        if p_col is None:
            raise ValueError("SFI CSV does not contain E_Grid, EOutInv, or EArray")
        imp_col = "EFrGrid" if "EFrGrid" in parsed.idx else None
        t_col = next((c for c in ("T_Amb", "Tamb", "TAmb") if c in parsed.idx), None)
        p_scale = parsed.col_kw_scale(p_col, dt_hours)
        imp_scale = parsed.col_kw_scale(imp_col, dt_hours) if imp_col else 0.0
        p_vals = table.column(p_col)
        imp_vals = table.column(imp_col) if imp_col else None
        t_vals = table.column(t_col) if t_col else None
        if p_vals is None:
            raise ValueError(f"Column {p_col} missing from columnar table")
        for i in range(table.n_rows):
            pv = p_vals[i]
            p_exp = (float(pv) * p_scale) if (pv is not None and math.isfinite(float(pv))) else 0.0
            iv = imp_vals[i] if imp_vals is not None else None
            p_imp = (float(iv) * imp_scale) if (iv is not None and math.isfinite(float(iv))) else 0.0
            # Apparent throughput magnitude at the transformer covers both export and grid-import charging
            p_mag = max(abs(p_exp), abs(p_imp))
            load_kva.append(p_mag / pf)
            tv = t_vals[i] if t_vals is not None else None
            tamb_c.append(float(tv) if (tv is not None and math.isfinite(float(tv))) else 25.0)
        return load_kva, tamb_c, dt_hours

    dt_hours = 1.0
    p_col: str | None = None
    imp_col: str | None = None
    t_col: str | None = None
    for _stamp, row, dt_h in parsed.iter_rows():
        if p_col is None:
            p_col = next((c for c in ("E_Grid", "EOutInv", "EArray") if c in parsed.idx), None)
            if p_col is None:
                raise ValueError("SFI CSV does not contain E_Grid, EOutInv, or EArray")
            imp_col = "EFrGrid" if "EFrGrid" in parsed.idx else None
            t_col = next((c for c in ("T_Amb", "Tamb", "TAmb") if c in parsed.idx), None)
            dt_hours = dt_h
        p_exp = parsed.cell_kw(row, p_col, dt_h)
        p_imp = parsed.cell_kw(row, imp_col, dt_h) if imp_col is not None else 0.0
        load_kva.append(max(abs(p_exp), abs(p_imp)) / pf)
        raw_t = row[parsed.idx[t_col]] if t_col is not None else None
        tamb_c.append(float(raw_t) if (isinstance(raw_t, (int, float)) and math.isfinite(raw_t)) else 25.0)
    if not load_kva:
        raise ValueError("SFI CSV contains zero data rows")
    return load_kva, tamb_c, dt_hours


def _parse_float_or_nan(raw: str) -> float:
    s = raw.strip()
    if not s or s.lower() in ("nan", "na", "null", "none", "-"):
        return math.nan
    return float(s)


_TS_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%d/%m/%y %H:%M",
    "%d/%m/%Y %H:%M",
    "%Y/%m/%d %H:%M",
)


def _parse_scada_ts(raw: str) -> datetime | None:
    s = raw.strip()
    if not s:
        return None
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def load_scada_csv_for_audit(
    workspace: Path,
    csv_name: str,
    *,
    folder: str = "UserData",
    poa_column: str | None = None,
    tamb_column: str | None = None,
    tmod_column: str | None = None,
    inv_columns: list[str] | None = None,
) -> dict[str, Any]:
    """Safely load a workspace-bounded SCADA telemetry CSV for IEC 61724-1 fleet diagnostics."""
    if folder not in ("UserData", "Results"):
        raise ValueError("scada_audit.folder must be 'UserData' or 'Results'")
    path = workspace_file(workspace, folder, csv_name, ".csv")
    if not path.is_file():
        raise FileNotFoundError(f"SCADA CSV not found under {folder}/: {path.name}")
    with path.open("rb") as stream:
        raw_bytes = stream.read(MAX_SCADA_CSV_BYTES + 1)
    if len(raw_bytes) > MAX_SCADA_CSV_BYTES:
        raise ValueError("SCADA CSV exceeds 16 MiB size limit")
    text = raw_bytes.decode("utf-8-sig")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError("SCADA CSV must have a header row and at least one data row")
    delim = ";" if lines[0].count(";") >= lines[0].count(",") and ";" in lines[0] else ","
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delim)
    header = [h.strip() for h in next(reader)]
    idx_map = {h: i for i, h in enumerate(header)}

    ts_col = next((c for c in ("Timestamp", "timestamp", "Date", "date", "Time", "time", "datetime") if c in idx_map), None)
    poa_col = poa_column or next((c for c in ("POA", "poa_wm2", "GlobInc", "G_POA", "Irradiance") if c in idx_map), None)
    tamb_col = tamb_column or next((c for c in ("T_Amb", "tamb_c", "Tamb", "TAmb", "AmbientTemp") if c in idx_map), None)
    tmod_col = tmod_column or next((c for c in ("T_Mod", "tmod_c", "TMod", "TArray", "ModuleTemp") if c in idx_map), None)
    if poa_col is None or poa_col not in idx_map:
        raise ValueError("SCADA CSV missing POA irradiance column (expected POA / poa_wm2 / GlobInc or specify poa_column)")
    if tamb_col is None or tamb_col not in idx_map:
        raise ValueError("SCADA CSV missing ambient temperature column (expected T_Amb / tamb_c / Tamb or specify tamb_column)")
    if tmod_column is not None and tmod_column not in idx_map:
        raise ValueError(f"Requested tmod_column {tmod_column!r} not found in SCADA CSV")

    if inv_columns:
        missing_invs = [c for c in inv_columns if c not in idx_map]
        if missing_invs:
            raise ValueError(f"Requested inv_columns not found in SCADA CSV: {missing_invs}")
        selected_invs = list(inv_columns)
    else:
        skip = {poa_col, tamb_col, tmod_col, "Date", "date", "Timestamp", "timestamp", "Time", "time", "datetime"}
        selected_invs = [h for h in header if h and h not in skip]
    if not selected_invs:
        raise ValueError("SCADA CSV contains no inverter power columns")

    poa_wm2: list[float] = []
    tamb_c: list[float] = []
    tmod_c: list[float] | None = [] if tmod_col else None
    inv_power: list[list[float]] = [[] for _ in selected_invs]
    poa_i, tamb_i = idx_map[poa_col], idx_map[tamb_col]
    tmod_i = idx_map[tmod_col] if tmod_col else -1
    ts_i = idx_map[ts_col] if ts_col else -1
    inv_is = [idx_map[c] for c in selected_invs]

    prev_ts: datetime | None = None
    inferred_dt_hours: float | None = None
    ts_parseable = ts_i >= 0

    for row_num, row in enumerate(reader, start=2):
        if len(row) < len(header):
            raise ValueError(f"SCADA CSV row {row_num} has fewer columns than header")
        if ts_parseable:
            cur_ts = _parse_scada_ts(row[ts_i])
            if cur_ts is None:
                ts_parseable = False
                inferred_dt_hours = None
            else:
                if prev_ts is not None:
                    delta_h = (cur_ts - prev_ts).total_seconds() / 3600.0
                    if delta_h <= 0.0:
                        raise ValueError(f"SCADA CSV timestamps must be strictly increasing (row {row_num})")
                    if inferred_dt_hours is None:
                        inferred_dt_hours = delta_h
                    elif abs(delta_h - inferred_dt_hours) > 1e-4:
                        raise ValueError(f"SCADA CSV timestamps do not have a regular cadence at row {row_num}")
                prev_ts = cur_ts
        g_val = float(row[poa_i].strip())
        t_val = float(row[tamb_i].strip())
        if not (math.isfinite(g_val) and g_val >= 0.0 and math.isfinite(t_val)):
            raise ValueError(f"Invalid POA/T_Amb value at SCADA CSV row {row_num}")
        poa_wm2.append(g_val)
        tamb_c.append(t_val)
        if tmod_c is not None:
            tm_val = float(row[tmod_i].strip())
            if not math.isfinite(tm_val):
                raise ValueError(f"Invalid T_Mod value at SCADA CSV row {row_num}")
            tmod_c.append(tm_val)
        for k, ci in enumerate(inv_is):
            inv_power[k].append(_parse_float_or_nan(row[ci]))
    if not poa_wm2:
        raise ValueError("SCADA CSV contains zero data rows")
    return {
        "source_csv": path.name,
        "poa_wm2": poa_wm2,
        "tamb_c": tamb_c,
        "tmod_c": tmod_c,
        "inv_power_kw": inv_power,
        "inv_names": selected_invs,
        "inferred_dt_hours": inferred_dt_hours,
    }


def run_tx_thermal_from_config(
    cfg: dict[str, Any],
    *,
    sfi_csv_path: Path | None = None,
) -> dict[str, Any]:
    """Validate and run IEC 60076-7 transformer thermal ageing from inline config or SFI CSV."""
    if not isinstance(cfg, dict):
        raise ValueError("tx_thermal must be an object")
    if "backend" in cfg and "peak_hotspot_c" in cfg:
        return dict(cfg)
    unknown = sorted(set(cfg) - _ALLOWED_TX_KEYS)
    if unknown:
        raise ValueError("Unknown tx_thermal parameter(s): " + ", ".join(unknown))

    load_kva = cfg.get("load_kva")
    tamb_c = cfg.get("tamb_c")
    dt_hours = cfg.get("dt_hours")
    if load_kva is None or tamb_c is None:
        if sfi_csv_path is None or not sfi_csv_path.is_file():
            raise ValueError("tx_thermal requires load_kva/tamb_c or an existing SFI CSV")
        csv_load, csv_tamb, csv_dt = extract_hourly_load_and_tamb_from_sfi(
            sfi_csv_path, power_factor=float(cfg.get("power_factor", 0.98)),
        )
        if load_kva is None:
            load_kva = csv_load
        if tamb_c is None:
            tamb_c = csv_tamb
        if dt_hours is None:
            dt_hours = csv_dt
    if dt_hours is None:
        dt_hours = 1.0
    rated_kva = cfg.get("rated_kva")
    if rated_kva is None:
        peak = max((float(v) for v in load_kva), default=0.0)
        rated_kva = max(100.0, peak)
    kwargs = {
        k: v for k, v in cfg.items()
        if k not in ("load_kva", "tamb_c", "rated_kva", "dt_hours", "power_factor")
    }
    return simulate_transformer_thermal_ageing(
        load_kva=load_kva,
        tamb_c=tamb_c,
        rated_kva=float(rated_kva),
        dt_hours=float(dt_hours),
        **kwargs,
    )


def run_scada_audit_from_config(
    cfg: dict[str, Any],
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Validate and run IEC 61724-1 SCADA diagnostics from inline series or workspace CSV."""
    if not isinstance(cfg, dict):
        raise ValueError("scada_audit must be an object")
    if "backend" in cfg and "inverters" in cfg:
        return dict(cfg)
    unknown = sorted(set(cfg) - _ALLOWED_SCADA_KEYS)
    if unknown:
        raise ValueError("Unknown scada_audit parameter(s): " + ", ".join(unknown))

    source_csv: str | None = None
    inferred_dt: float | None = None
    if cfg.get("csv_name"):
        if workspace is None:
            raise ValueError("workspace is required when loading scada_audit.csv_name")
        loaded = load_scada_csv_for_audit(
            workspace,
            str(cfg["csv_name"]),
            folder=str(cfg.get("folder", "UserData")),
            poa_column=cfg.get("poa_column"),
            tamb_column=cfg.get("tamb_column"),
            tmod_column=cfg.get("tmod_column"),
            inv_columns=cfg.get("inv_columns"),
        )
        source_csv = loaded["source_csv"]
        poa_wm2 = loaded["poa_wm2"]
        tamb_c = loaded["tamb_c"]
        tmod_c = loaded["tmod_c"]
        inv_power_kw = loaded["inv_power_kw"]
        inv_names = cfg.get("inv_names") or loaded["inv_names"]
        inferred_dt = loaded["inferred_dt_hours"]
    else:
        poa_wm2 = cfg.get("poa_wm2")
        tamb_c = cfg.get("tamb_c")
        tmod_c = cfg.get("tmod_c")
        inv_power_kw = cfg.get("inv_power_kw")
        inv_names = cfg.get("inv_names")
        if poa_wm2 is None or tamb_c is None or inv_power_kw is None:
            raise ValueError("scada_audit requires either csv_name or inline poa_wm2/tamb_c/inv_power_kw")

    if "dt_hours" in cfg and cfg["dt_hours"] is not None:
        eff_dt = float(cfg["dt_hours"])
        if inferred_dt is not None and abs(eff_dt - inferred_dt) > 1e-4:
            raise ValueError(
                f"scada_audit.dt_hours={eff_dt} conflicts with CSV timestamp cadence {inferred_dt:.6g} h"
            )
    elif inferred_dt is not None:
        eff_dt = inferred_dt
    elif source_csv is not None:
        raise ValueError("Specify scada_audit.dt_hours when SCADA CSV has no parseable regular timestamp column")
    else:
        eff_dt = 1.0

    n_inv = len(inv_power_kw)
    rated_dc = cfg.get("inv_rated_dc_kw")
    rated_ac = cfg.get("inv_rated_ac_kw")
    if isinstance(rated_dc, (int, float)) and not isinstance(rated_dc, bool):
        rated_dc = [float(rated_dc)] * n_inv
    if isinstance(rated_ac, (int, float)) and not isinstance(rated_ac, bool):
        rated_ac = [float(rated_ac)] * n_inv
    if rated_dc is None or rated_ac is None:
        raise ValueError("scada_audit requires inv_rated_dc_kw and inv_rated_ac_kw (scalar or per-inverter list)")

    res = diagnose_scada_iec61724(
        poa_wm2=poa_wm2,
        tamb_c=tamb_c,
        inv_power_kw=inv_power_kw,
        inv_rated_dc_kw=list(rated_dc),
        inv_rated_ac_kw=list(rated_ac),
        inv_names=inv_names,
        tmod_c=tmod_c,
        dt_hours=eff_dt,
        gamma_p_per_c=float(cfg.get("gamma_p_per_c", -0.0035)),
        poa_min_wm2=float(cfg.get("poa_min_wm2", 50.0)),
        t_ref_c=cfg.get("t_ref_c"),
        curtailment_limit_kw=cfg.get("curtailment_limit_kw"),
    )
    if source_csv:
        res["source_csv"] = source_csv
        res["dt_hours"] = round(eff_dt, 6)
    return res


def enrich_diagnostics_with_om(
    diag: dict[str, Any],
    *,
    csv_path: Path,
    workspace: Path | None = None,
    scada_audit: dict[str, Any] | None = None,
    tx_thermal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach optional IEC 60076-7 transformer thermal & IEC 61724-1 SCADA diagnostics onto diagnose_results."""
    if scada_audit is None and tx_thermal is None:
        return diag

    findings = list(diag.get("findings") or [])
    if tx_thermal is not None:
        tx_res = run_tx_thermal_from_config(tx_thermal, sfi_csv_path=csv_path)
        diag["transformer_thermal"] = tx_res
        if not tx_res.get("thermal_compliance", True):
            findings.append({
                "code": "TRANSFORMER_THERMAL_NONCOMPLIANT",
                "severity": "high",
                "message": (
                    f"IEC 60076-7 thermal/ageing limit exceeded: peak hot-spot {tx_res['peak_hotspot_c']} C, "
                    f"top-oil {tx_res['peak_top_oil_c']} C, ageing {tx_res['annual_ageing_days']} d/yr "
                    f"(headroom {tx_res['overload_headroom_pu']} pu)."
                ),
                "recommendation": "Increase transformer kVA rating, upgrade cooling mode (e.g. ONAF), or cap export current.",
            })

    if scada_audit is not None:
        sc_res = run_scada_audit_from_config(scada_audit, workspace=workspace)
        diag["scada_diagnostics"] = sc_res
        fault_sum = sc_res.get("fault_summary") or {}
        faulty_cnt = sum(int(v) for k, v in fault_sum.items() if k not in ("healthy", "unassessed"))
        if faulty_cnt > 0:
            findings.append({
                "code": "SCADA_FLEET_FAULTS_DETECTED",
                "severity": "medium" if faulty_cnt <= 2 else "high",
                "message": (
                    f"IEC 61724-1 SCADA audit flagged {faulty_cnt} inverter(s) with faults "
                    f"({ {k: v for k, v in fault_sum.items() if k != 'healthy'} }); "
                    f"peer energy loss {sc_res['total_peer_energy_loss_mwh']} MWh."
                ),
                "recommendation": "Inspect flagged inverters for telemetry dropout, breaker trip, string fuse fault, or soiling.",
            })

    diag["findings"] = findings
    diag["finding_count"] = len(findings)
    if any(f.get("severity") in ("high", "critical") for f in findings):
        diag["needs_review"] = True
        if diag.get("status") == "ok":
            diag["status"] = "needs_review"
    return diag
