"""Storage-aware PR computation for active time-shifting grid-storage diagnostics."""
from __future__ import annotations

import math
import re
from typing import Any

_SUBARRAY_START = re.compile(r"^\s*PVObject_(?:SubArray\d*)?=pvSubArray\b")
_SUBARRAY_END = re.compile(r"^\s*End of PVObject pvSubArray\b")
_FIELD_RE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.*?)\s*$")
BATTERY_CSV_COLUMNS = frozenset(("EBatCh", "EBatDis", "EBatLss", "SOC_Beg", "SOC_End", "SOC", "SOCmean", "CL_Chrg", "CL_InvB"))


def storage_discharge_skip_reason(
    has_storage_ctx: bool,
    idx: dict[str, int],
    counts: dict[str, int],
    ebat_unit_ok: bool,
    skipped_missing_ebatdis_rows: int = 0,
) -> str | None:
    """Return skip reason when storage context lacks complete valid EBatDis values."""
    if not has_storage_ctx:
        return None
    if "EBatDis" not in idx or counts.get("EBatDis", 0) == 0:
        return "missing_column"
    if not ebat_unit_ok:
        return "unrecognized_unit"
    if skipped_missing_ebatdis_rows > 0:
        return "incomplete_column"
    return None


def _parse_pos_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        v = float(raw.strip())
        return v if math.isfinite(v) and v > 0 else None
    except ValueError:
        return None


def extract_variant_pnom_dc_kwp(vc_lines: list[str] | None, *, store: Any = None) -> float | None:
    """Extract total installed DC nameplate (kWp) from .VC0 subarray blocks (fallback to ComponentStore .PAN)."""
    if not vc_lines:
        return None
    total_w = 0.0
    subarray_count = 0
    in_sub = False
    in_mod = False
    n_mod: float | None = None
    n_str: float | None = None
    pnom_w: float | None = None
    pan_file: str | None = None
    incomplete = False

    def _flush() -> None:
        nonlocal total_w, subarray_count, pnom_w, incomplete
        subarray_count += 1
        if n_mod is None or n_str is None:
            incomplete = True
            return
        eff_pnom = pnom_w
        if eff_pnom is None and pan_file and store is not None and getattr(store, "components", None) is not None:
            comps = store.components
            for lib in ("workspace", "builtin"):
                if lib == "builtin" and getattr(comps, "builtin", None) is None:
                    continue
                try:
                    p = comps._path("PAN", pan_file, lib)
                    if p is None:
                        continue
                    lines = p.read_text(encoding="utf-8-sig").splitlines()
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    raise ValueError(f"Cannot read {lib} PAN {pan_file}: {exc}") from exc
                for ln in lines:
                    m = _FIELD_RE.match(ln)
                    if m and m[1] == "PNom":
                        eff_pnom = _parse_pos_float(m[2])
                        break
                if eff_pnom is None:
                    raise ValueError(f"Missing or invalid PNom in {lib} PAN {pan_file}")
                break
        if eff_pnom is None:
            incomplete = True
            return
        total_w += n_mod * n_str * eff_pnom

    for raw_line in vc_lines:
        stripped = raw_line.strip()
        if _SUBARRAY_START.match(raw_line):
            if in_sub:
                incomplete = True
                break
            in_sub, in_mod = True, False
            n_mod = n_str = pnom_w = None
            pan_file = None
            continue
        if in_sub and _SUBARRAY_END.match(raw_line):
            _flush()
            in_sub = in_mod = False
            continue
        if not in_sub:
            continue
        if stripped.startswith("PVObject_PVModule=") or stripped.startswith("PVObject_Module="):
            in_mod = True
            continue
        if in_mod and stripped.startswith("End of PVObject pvModule"):
            in_mod = False
            continue
        m = _FIELD_RE.match(raw_line)
        if not m:
            continue
        k, v = m[1], m[2]
        if in_mod:
            if k == "PNom" and pnom_w is None:
                pnom_w = _parse_pos_float(v)
        else:
            if k == "NModSerie":
                n_mod = _parse_pos_float(v)
            elif k == "NStringCh":
                n_str = _parse_pos_float(v)
            elif k in ("PVModule", "PVModuleFile", "ModuleFile") and not pan_file:
                pan_file = v.strip()

    return round(total_w / 1000.0, 4) if (subarray_count > 0 and not incomplete and not in_sub and total_w > 0) else None


def evaluate_storage_pr_context(
    *,
    has_grid_storage: bool,
    vc_lines: list[str] | None,
    store: Any,
    egrid_kwh: float | None,
    earray_kwh: float | None,
    ebat_ch_kwh: float | None,
    ebat_dis_kwh: float | None,
    globinc_kwh_m2: float | None,
    variant_attribution_used: bool = True,
    ebat_dis_count: int = 0,
    ref_energy_count: int = 0,
    csv_overlap_dis_kwh: float | None = None,
    csv_overlap_count: int = 0,
    csv_negative_dis_rows: int = 0,
) -> dict[str, Any] | None:
    """Compute separate period grid-export PR and DC-array PR when active grid-storage shifting is present."""
    # One negative sample invalidates attribution, even if the net sum is positive.
    if csv_negative_dis_rows or any(
        value is not None and (not math.isfinite(value) or value < 0)
        for value in (ebat_dis_kwh, csv_overlap_dis_kwh)
    ):
        return None
    dis = ebat_dis_kwh or 0.0
    chg = abs(ebat_ch_kwh) if (ebat_ch_kwh is not None and math.isfinite(ebat_ch_kwh)) else 0.0
    ref_energy = max(
        abs(earray_kwh) if (earray_kwh is not None and math.isfinite(earray_kwh)) else 0.0,
        abs(egrid_kwh) if (egrid_kwh is not None and math.isfinite(egrid_kwh)) else 0.0,
    )
    if not has_grid_storage:
        signed_dis = csv_overlap_dis_kwh if csv_overlap_dis_kwh is not None else ebat_dis_kwh
        eff_count = csv_overlap_count if csv_overlap_dis_kwh is not None else ebat_dis_count
        if (
            variant_attribution_used
            or signed_dis is None
            or not math.isfinite(signed_dis)
            or signed_dis <= 1.0
            or ref_energy <= 0.0
        ):
            return None
        if ref_energy_count > 0 and eff_count < 0.5 * ref_energy_count:
            return None
        if (signed_dis / ref_energy) < 0.03:
            return None
        return {
            "active_storage_shifting": True,
            "evidence_source": "csv_battery_discharge",
            "battery_charge_kwh": round(chg, 3),
            "battery_discharge_kwh": round(signed_dis, 3),
            "pnom_dc_kwp": None,
            "annual_grid_export_pr": None,
            "array_dc_pr": None,
        }
    active_storage = dis > 1.0 and (ref_energy <= 0.0 or (dis / ref_energy) >= 0.03)
    if not active_storage:
        return None

    lookup_error = None
    try:
        pnom_dc_kwp = extract_variant_pnom_dc_kwp(vc_lines, store=store)
    except ValueError as exc:
        pnom_dc_kwp = None
        lookup_error = str(exc)
    e_ref_kwh = (
        pnom_dc_kwp * globinc_kwh_m2
        if (pnom_dc_kwp is not None and pnom_dc_kwp > 0 and globinc_kwh_m2 is not None and globinc_kwh_m2 > 0)
        else None
    )
    grid_export_pr = (
        round(egrid_kwh / e_ref_kwh, 4)
        if (e_ref_kwh is not None and egrid_kwh is not None)
        else None
    )
    array_dc_pr = (
        round(earray_kwh / e_ref_kwh, 4)
        if (e_ref_kwh is not None and earray_kwh is not None)
        else None
    )
    return {
        "active_storage_shifting": True,
        "evidence_source": "variant_grid_storage",
        "battery_charge_kwh": round(chg, 3),
        "battery_discharge_kwh": round(dis, 3),
        **({"pan_lookup_error": lookup_error} if lookup_error else {}),
        "pnom_dc_kwp": pnom_dc_kwp,
        "annual_grid_export_pr": grid_export_pr,
        "array_dc_pr": array_dc_pr,
    }


def build_storage_pr_finding(
    storage_pr_ctx: dict[str, Any],
    *,
    weighted_pr: float | None,
    pr_min: float,
    ctx: str,
    curt_share_pct: float | None = None,
    pre_curt_col: str | None = None,
) -> tuple[str, str, str, float, float, str, str, list[str]]:
    """Return (severity, category, metric, observed, threshold, message, root_cause_hint, actions) for PR_TOO_LOW."""
    arr_pr = storage_pr_ctx.get("array_dc_pr")
    exp_pr = storage_pr_ctx.get("annual_grid_export_pr")
    dis_kwh = storage_pr_ctx["battery_discharge_kwh"]
    exp_min = max(0.50, pr_min - 0.08)
    wp_txt = f"{weighted_pr:.4f}" if weighted_pr is not None else "n/a"
    curt_note = (
        f" (alongside {curt_share_pct:.1f}% curtailment in {pre_curt_col})"
        if (curt_share_pct is not None and curt_share_pct > 10.0 and pre_curt_col)
        else ""
    )
    if storage_pr_ctx.get("evidence_source") == "csv_battery_discharge":
        if weighted_pr is not None and weighted_pr < 0.50:
            return (
                "critical",
                "pr_integrity",
                "PR",
                weighted_pr,
                pr_min,
                f"Active battery discharge (EBatDis={dis_kwh:.1f} kWh) is present in the CSV, but daytime weighted PR ({wp_txt}) is critically low (< 0.50) and PV-array attribution is unresolved without project/variant nameplate{curt_note}{ctx}.",
                "Severe PV underproduction, curtailment, or heavy storage shifting; variant nameplate is required to verify DC-array PR.",
                ["Pass project and variant to pvsyst_diagnose_results to evaluate DC-array PR and inspect IL_Vmax, IL_Pmax, GlobShd/ShdElec, and EUnused/EGrdLim."],
            )
        return (
            "medium",
            "storage_time_shifting",
            "PR",
            weighted_pr if weighted_pr is not None else 0.0,
            pr_min,
            f"Storage active (EBatDis={dis_kwh:.1f} kWh) lowers daytime weighted PR ({wp_txt} < {pr_min:.2f}), while PV-array performance is undetermined without project/variant nameplate{curt_note}{ctx}.",
            "Active battery time-shifting/self-consumption reduces apparent daytime PR; variant nameplate is required to confirm healthy DC-array PR.",
            ["Pass project and variant to pvsyst_diagnose_results to compute DC-array PR and period grid-export PR."],
        )
    if arr_pr is not None and arr_pr < pr_min:
        curt_explained = (
            curt_share_pct is not None
            and 10.0 < curt_share_pct < 99.0
            and (arr_pr / (1.0 - curt_share_pct / 100.0)) >= pr_min
        )
        if curt_explained:
            return (
                "info",
                "shading_soiling_curtailment",
                "array_dc_pr",
                arr_pr,
                pr_min,
                f"Active storage shifting (EBatDis={dis_kwh:.1f} kWh) and {curt_share_pct:.1f}% curtailment ({pre_curt_col}) reduce realized DC-array PR ({arr_pr:.4f}) and daytime weighted PR ({wp_txt}); uncurtailed DC PR is normal{ctx}.",
                "Expected apparent PR reduction under combined battery shifting and high grid/battery curtailment.",
                ["Review GRID_CURTAILMENT_HIGH and evaluate storage sizing or grid export limit."],
            )
        return (
            "critical" if arr_pr < 0.50 else "high",
            "pr_integrity",
            "array_dc_pr",
            arr_pr,
            pr_min,
            f"Active storage shifting (EBatDis={dis_kwh:.1f} kWh) lowers daytime weighted PR ({wp_txt}), and DC-array PR ({arr_pr:.4f}) is also below {pr_min:.2f}{curt_note} (period grid-export PR={exp_pr}){ctx}.",
            "Underlying PV array underproduction (shading, clipping, string mismatch) or curtailment alongside battery shifting.",
            ["Inspect EArray, GlobShd/ShdElec, EUnused/EGrdLim, IL_Vmax, and IL_Pmax in the result CSV."],
        )
    if exp_pr is not None and exp_pr < exp_min and arr_pr is None:
        return (
            "critical" if exp_pr < 0.45 else "high",
            "pr_integrity",
            "annual_grid_export_pr",
            exp_pr,
            exp_min,
            f"Active storage shifting (EBatDis={dis_kwh:.1f} kWh): period grid-export PR ({exp_pr:.4f}) is below {exp_min:.2f}{curt_note}; DC-array PR undetermined (daytime weighted PR={wp_txt}){ctx}.",
            "High storage/curtailment losses or PV array underproduction.",
            ["Include EArray in the SFI to separate PV DC performance from battery round-trip losses."],
        )
    parts = [f"EBatDis={dis_kwh:.1f} kWh"]
    if exp_pr is not None:
        parts.append(f"period grid-export PR={exp_pr:.4f}")
    if arr_pr is not None:
        parts.append(f"DC-array PR={arr_pr:.4f}")
        verdict = "PV DC-array PR is healthy."
    else:
        verdict = "PV DC-array performance is undetermined (missing EArray or complete .VC0 nameplate)."
    return (
        "info",
        "storage_time_shifting",
        "PR",
        weighted_pr if weighted_pr is not None else (arr_pr or exp_pr or 0.0),
        pr_min,
        f"Daytime irradiance-weighted PR ({wp_txt}) is reduced by active battery time-shifting ({', '.join(parts)}){curt_note}; {verdict}{ctx}",
        "Expected apparent daytime PR reduction when PV energy is stored and exported during low-irradiance/evening hours.",
        ["Evaluate period grid-export PR and DC-array PR (pass project+variant and include EArray when undetermined)."],
    )


def emit_storage_pr_finding(
    add_fn,
    storage_pr_ctx: dict[str, Any],
    *,
    weighted_pr: float | None,
    pr_min: float,
    ctx: str,
    curt_share_pct: float | None = None,
    pre_curt_col: str | None = None,
) -> None:
    """Emit a single storage-aware PR_TOO_LOW finding via diagnostics.py's add() callback."""
    sev, cat, met, obs, thr, msg, hint, acts = build_storage_pr_finding(
        storage_pr_ctx, weighted_pr=weighted_pr, pr_min=pr_min, ctx=ctx,
        curt_share_pct=curt_share_pct, pre_curt_col=pre_curt_col,
    )
    add_fn("PR_TOO_LOW", sev, cat, met, obs, thr, "ratio", msg, hint, acts)
