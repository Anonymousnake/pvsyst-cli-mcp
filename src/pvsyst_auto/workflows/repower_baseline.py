"""Component resolution, 3D scene inspection, asset collection, and A/B baseline comparison helpers."""
from __future__ import annotations

import csv
import hashlib
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.pvobject import objects, pan_blocks
from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.native.cli import VAR_GROUPS, build_sfi
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.results import (
    annual_summary,
    fingerprint,
    verify_native_csv_context,
    verify_pdf_header,
)
from pvsyst_auto.scene.reader import module_layout_state, shading_state


def _asset_path(store, folder: str, name: str, library: str) -> Path:
    from pvsyst_auto.workflows.revision import _asset_path as _rev_asset_path

    return _rev_asset_path(store, {"folder": folder, "name": name, "library": library})


def _first_positive_float(root, comm, keys: tuple[str, ...]) -> float | None:
    for block in (root, comm):
        if block is None:
            continue
        for key in keys:
            if key in block.fields and block.fields[key]:
                try:
                    val = float(block.fields[key][0][1])
                except (ValueError, TypeError):
                    continue
                if math.isfinite(val) and val > 0:
                    return val
    return None


def _float_field(block, key: str, default: float = 0.0) -> float:
    entry = block.fields.get(key)
    if not entry:
        return default
    try:
        val = float(entry[0][1])
        return val if math.isfinite(val) else default
    except (ValueError, TypeError):
        return default


def _int_field(block, key: str, default: int = 1) -> int:
    entry = block.fields.get(key)
    if not entry:
        return default
    try:
        return int(entry[0][1])
    except (ValueError, TypeError):
        return default


def _walk_nodes(node):
    yield node
    for child in node.children:
        yield from _walk_nodes(child)


def _resolve_component_asset(
    store, kind: str, name: str, cache: dict[tuple[str, str], tuple[dict | None, dict]] | None = None
) -> tuple[dict | None, dict]:
    """Locate PAN/OND with bounded 2 MB read and extract geometric/electrical specs once per request."""
    cache_key = (kind, name.casefold())
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    folder = "ComposPV/PVmodules" if kind == "PAN" else "ComposPV/Inverters"
    libraries = ("workspace", "builtin") if store.components.builtin else ("workspace",)
    library = next((lib for lib in libraries if store.components._path(kind, name, lib).is_file()), None)
    if library is None:
        res = (None, {"kind": kind, "name": name, "readable": False})
        if cache is not None:
            cache[cache_key] = res
        return res
    path = store.components._path(kind, name, library)
    data = store.components._read(path)
    sha = hashlib.sha256(data).hexdigest()
    meta: dict[str, Any] = {
        "kind": kind,
        "name": name,
        "library": library,
        "readable": False,
        "asset": {"folder": folder, "name": name, "library": library, "sha256": sha},
    }
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        res = (meta["asset"], meta)
        if cache is not None:
            cache[cache_key] = res
        return res
    if not text.startswith("PVObject_="):
        res = (meta["asset"], meta)
        if cache is not None:
            cache[cache_key] = res
        return res
    inv = electrical_inventory(kind, text)
    fields = inv.get("fields", {})
    meta["readable"] = True
    if kind == "PAN":
        meta["pnom_w"] = (fields.get("PNom") or {}).get("value")
        meta["voc_stc"] = (fields.get("Voc") or {}).get("value")
        meta["vmp_stc"] = (fields.get("Vmp") or {}).get("value")
        meta["imp_stc"] = (fields.get("Imp") or {}).get("value")
        meta["isc_stc"] = (fields.get("ISC") or {}).get("value")
        meta["vmax_iec"] = (fields.get("VMaxIEC") or {}).get("value")
        beta_voc_pct = -0.30
        try:
            root, comm = pan_blocks(text)
            mu_voc = root.one("muVocSpec")[1] if "muVocSpec" in root.fields else None
            if mu_voc is not None and meta["voc_stc"]:
                mu_val = float(mu_voc)
                # PVsyst stores muVocSpec in mV/degC (negative for crystalline Si)
                cand_beta = (mu_val / 1000.0) / float(meta["voc_stc"]) * 100.0
                if math.isfinite(cand_beta) and -1.0 <= cand_beta <= -0.05:
                    beta_voc_pct = cand_beta
            width = _first_positive_float(root, comm, ("Width", "LargApp"))
            height = _first_positive_float(root, comm, ("Height", "LongApp"))
            if width and height:
                meta["width_m"] = width
                meta["height_m"] = height
                meta["area_m2"] = width * height
        except (ValueError, TypeError):
            pass
        if meta.get("voc_stc"):
            voc_val = float(meta["voc_stc"])
            meta["voc_beta_pct"] = beta_voc_pct
            meta["cold_voc_v"] = round(max(voc_val, voc_val * (1.0 + (beta_voc_pct / 100.0) * (-10.0 - 25.0))), 3)
    else:
        meta["pnom_ac_kw"] = (fields.get("PNomConv") or {}).get("value")
        meta["nb_mppt"] = int((fields.get("NbMPPT") or {}).get("value") or 1)
        meta["vabs_max"] = (fields.get("VAbsMax") or {}).get("value")
        meta["vmpp_min"] = (fields.get("VMppMin") or {}).get("value")
        meta["vmpp_max"] = (fields.get("VMPPMax") or {}).get("value")
    res = (meta["asset"], meta)
    if cache is not None:
        cache[cache_key] = res
    return res


def inspect_scene_limits(lines: list[str]) -> dict[str, Any]:
    """Summarize 3D shading collector areas and pvModuleLayout presence on a variant."""
    shading = shading_state(lines)
    ml = shading.get("module_layout") if shading.get("mode") == "active" else module_layout_state(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in lines))
    area_by_orient: dict[int, float] = {}
    total_area_m2 = 0.0
    strict_table_bindings = False
    for blk in blocks:
        if not blk.path.startswith("PVObject_Ombrage/"):
            continue
        otype = blk.object_type
        if otype in ("pvShdArrayTable", "pvShdArrayShed", "pvShdArrayTracking", "pvShdArrayDome"):
            area = max(0.0, _float_field(blk, "LongShed", 0.0) * _float_field(blk, "LargShed", 0.0) * max(1, _int_field(blk, "NElemChamps", 1)))
            oid = _int_field(blk, "NoOrient", 1)
            area_by_orient[oid] = area_by_orient.get(oid, 0.0) + area
            total_area_m2 += area
            if otype == "pvShdArrayDome" or (otype == "pvShdArrayTable" and blk.fields.get("Source", [[0, ""]])[0][1] == "osPVCollada"):
                strict_table_bindings = True
    if total_area_m2 <= 0.0:
        shd_root = next((b for b in blocks if b.object_type == "pvShading"), None)
        if shd_root is not None:
            total_area_m2 = max(0.0, _float_field(shd_root, "SurfTot", 0.0))
    return {
        "shading_active": shading.get("mode") == "active",
        "shading_object_types": shading.get("object_types", []),
        "module_layout_present": bool(ml.get("configured")),
        "module_layout_status": ml.get("status", "absent"),
        "collector_area_m2": round(total_area_m2, 3),
        "collector_area_by_orient_m2": {k: round(v, 3) for k, v in area_by_orient.items()},
        "strict_table_bindings": strict_table_bindings,
    }


def _collect_source_assets(store, original: dict, source_project: str, source_variant: str, subarrays_meta: list[dict], comp_cache: dict):
    references = original["sources"]
    project_refs = references[source_project]
    variant_refs = references[Path(source_project).stem + "." + source_variant]
    assets: dict[str, dict] = {}
    db_refs: list[dict] = []
    for label, folder in (("site", "Sites"), ("meteo", "Meteo")):
        name = variant_refs[label]["name"]
        if not name or name.casefold() != (project_refs[label]["name"] or "").casefold():
            raise ValueError("Project and variant must bind the same explicit " + label)
        assets[label] = {
            "folder": folder, "name": name, "library": "workspace",
            "sha256": fingerprint(_asset_path(store, folder, name, "workspace")),
        }
    seen_components: set[tuple[str, str]] = set()
    baseline_db_refs: list[dict] = []
    for sub in subarrays_meta:
        for kind, target_field, source_field in (
            ("PAN", "target_pan", "before_pan"),
            ("OND", "target_ond", "before_ond"),
        ):
            for field_name, is_baseline in ((target_field, False), (source_field, True)):
                comp_name = sub.get(field_name) or sub[target_field]
                key = (kind, comp_name.casefold())
                if key not in seen_components:
                    seen_components.add(key)
                    asset, _ = _resolve_component_asset(store, kind, comp_name, comp_cache)
                    if asset is None:
                        ref = {"kind": kind, "name": comp_name, "resolution": "native_database_uninspected"}
                        db_refs.append(ref)
                        if is_baseline or sub[target_field] == (sub.get(source_field) or sub[target_field]):
                            baseline_db_refs.append(ref)
                    else:
                        assets[f"{kind}:{comp_name}"] = asset
                elif is_baseline:
                    asset, _ = _resolve_component_asset(store, kind, comp_name, comp_cache)
                    if asset is None and not any(
                        r["kind"] == kind and r["name"].casefold() == comp_name.casefold() for r in baseline_db_refs
                    ):
                        baseline_db_refs.append({"kind": kind, "name": comp_name, "resolution": "native_database_uninspected"})
    return assets, db_refs, baseline_db_refs


def check_baseline_csv_binding(
    store, baseline_csv_name: str, *, source_project: str, source_variant: str, site_name: str, meteo_name: str
) -> dict[str, Any]:
    """Verify imported baseline CSV context headers and check if a bound engineering run manifest exists."""
    from pvsyst_auto.workflows.revision import load_engineering_run

    safe_filename(baseline_csv_name, ".csv")
    base_csv = workspace_file(store.workspace, "Results", baseline_csv_name, ".csv")
    if not base_csv.is_file():
        raise FileNotFoundError(f"Baseline CSV not found in Results: {baseline_csv_name}")
    try:
        verify_native_csv_context(
            base_csv,
            {"Project": source_project, "Simulation variant": Path(source_project).stem + "." + source_variant,
             "Geographical Site": site_name, "Weather data": meteo_name},
            mismatch_message="baseline_csv_name does not match source project/variant/site/weather",
        )
    except csv.Error as exc:
        raise ValueError(f"Malformed baseline CSV '{baseline_csv_name}': {exc}") from exc
    results_dir = workspace_file(store.workspace, "Results", "anchor.json", ".json").parent
    verified_manifest: str | None = None
    for mf in results_dir.glob("*.json"):
        try:
            loaded = load_engineering_run(store, mf.name, project=source_project, variant=source_variant, csv_name=baseline_csv_name)
            if Path(loaded["artifacts"]["csv"]).name.casefold() == baseline_csv_name.casefold():
                verified_manifest = mf.name
                break
        except (ValueError, OSError, KeyError):
            continue
    return {
        "csv_path": base_csv,
        "historical_input_binding_verified": verified_manifest is not None,
        "manifest_name": verified_manifest,
        "warning": (
            None if verified_manifest is not None
            else f"Baseline CSV '{baseline_csv_name}' was matched by CSV context headers only without a verified run manifest; historical input binding is unverified."
        ),
    }


def resolve_revised_capex(economics: dict, revised_dc_kw: float) -> float:
    """Resolve revised CAPEX explicitly so zero per-kW rates are never falsy-skipped."""
    fin = economics["financial"]
    if economics.get("repower_capex_total") is not None:
        return float(economics["repower_capex_total"])
    if fin.get("capex_per_kw_dc") is not None:
        return float(fin["capex_per_kw_dc"]) * revised_dc_kw
    if economics.get("capex_per_kw_dc") is not None:
        return float(economics["capex_per_kw_dc"]) * revised_dc_kw
    if fin.get("capex_per_kw") is not None:
        return float(fin["capex_per_kw"]) * revised_dc_kw
    raise ValueError("economics requires repower_capex_total, capex_per_kw_dc, or financial.capex_per_kw")


def preflight_repower_economics(workspace: Path, economics: dict, baseline_dc_kw: float, revised_dc_kw: float) -> None:
    """Validate financial/tariff parameters and CAPEX basis before running any simulation."""
    fin = dict(economics["financial"])
    if fin.get("capex_per_kw_dc") is None and economics.get("capex_per_kw_dc") is not None:
        fin["capex_per_kw_dc"] = economics["capex_per_kw_dc"]
    rev_capex = resolve_revised_capex(economics, revised_dc_kw)
    evaluate_economics(
        workspace=workspace,
        scenarios=[
            {
                "label": "Baseline", "annual_yield_kwh": 1000.0,
                "installed_dc_kw": baseline_dc_kw, "capex_total": float(economics.get("baseline_remaining_capex", 0.0)),
            },
            {
                "label": "Revised", "annual_yield_kwh": 1000.0,
                "installed_dc_kw": revised_dc_kw, "capex_total": rev_capex,
            },
        ],
        financial=fin,
        tariff=economics.get("tariff"),
    )


def build_baseline_comparison(
    cli, store, *, source_project: str, source_variant: str, new_project: str, new_variant: str,
    year: int, site_name: str, meteo_name: str, baseline_dc_kw: float, revised_dc_kw: float,
    revised_metrics: dict, baseline_csv_name: str | None = None, economics: dict | None = None,
    variables: list[str] | None = None, baseline_inputs_verified: bool = True,
    generic_reference: bool = False,
) -> dict[str, Any]:
    """Compare baseline annual yield (existing CSV or simulated source inside new_project) vs revised."""
    comp_warnings: list[str] = []
    expected_year = 1990 if generic_reference else year
    if baseline_csv_name:
        binding = check_baseline_csv_binding(
            store, baseline_csv_name,
            source_project=source_project, source_variant=source_variant,
            site_name=site_name, meteo_name=meteo_name,
        )
        base_csv = binding["csv_path"]
        base_metrics = annual_summary(base_csv, expected_year, baseline_dc_kw)
        if generic_reference and expected_year != year:
            base_metrics["requested_year"] = year
        if binding["warning"]:
            comp_warnings.append(binding["warning"])
        base_source = {
            "mode": "existing_csv", "csv": str(base_csv),
            "historical_input_binding_verified": binding["historical_input_binding_verified"],
            **({"manifest_name": binding["manifest_name"]} if binding["manifest_name"] else {}),
        }
    else:
        stem = Path(new_project).stem
        base_sfi = workspace_file(store.workspace, "Models", f"{stem}_baseline_{year}.SFI", ".SFI")
        base_csv = workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.csv", ".csv")
        base_pdf = workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.pdf", ".pdf")
        if any(p.exists() for p in (base_sfi, base_csv, base_pdf)):
            raise FileExistsError("Baseline comparison artifact already exists; choose a new project name")
        build_sfi(base_sfi, list(variables or VAR_GROUPS["all_common"]))
        sfi_digest = fingerprint(base_sfi)
        base_run = cli.run_simulation(
            new_project, source_variant, sfi=base_sfi, out_csv=base_csv, report_pdf=base_pdf,
            site=workspace_file(store.workspace, "Sites", site_name, ".SIT"),
            met=workspace_file(store.workspace, "Meteo", meteo_name, ".MET"),
            time_step="hour",
            start_date=None if generic_reference else f"{year}.01.01",
            end_date=None if generic_reference else f"{year}.12.31",
            report_language="en", log_level=3,
        )
        verify_native_csv_context(
            base_csv,
            {"Project": new_project, "Simulation variant": stem + "." + source_variant,
             "Geographical Site": site_name, "Weather data": meteo_name},
            mismatch_message="Baseline simulation output context mismatch",
        )
        verify_pdf_header(base_pdf)
        comp_warnings.extend((base_run or {}).get("warnings") or [])
        base_metrics = annual_summary(base_csv, expected_year, baseline_dc_kw)
        if generic_reference and expected_year != year:
            base_metrics["requested_year"] = year
        comp_warnings.extend(base_metrics.get("diagnostic_flags") or [])
        if not baseline_inputs_verified:
            comp_warnings.append("Baseline variant references uninspected native database PAN/OND component(s); input binding is unverified.")
        base_source = {
            "mode": "simulated_in_isolated_project",
            "csv": str(base_csv),
            "pdf": str(base_pdf), "pdf_sha256": fingerprint(base_pdf),
            "sfi_name": base_sfi.name, "sfi_sha256": sfi_digest,
            "historical_input_binding_verified": baseline_inputs_verified,
        }

    if (revised_metrics.get("year") is not None and base_metrics.get("year") != revised_metrics.get("year")) or (
        revised_metrics.get("rows") is not None and base_metrics.get("rows") != revised_metrics.get("rows")
    ):
        raise ValueError(
            f"Baseline ({base_metrics.get('year')}/{base_metrics.get('rows')} rows) and revised "
            f"({revised_metrics.get('year')}/{revised_metrics.get('rows')} rows) outputs do not share the same calendar year and cadence"
        )

    b_grid, r_grid = float(base_metrics["grid_energy_kwh"]), float(revised_metrics["grid_energy_kwh"])
    b_arr, r_arr = float(base_metrics.get("array_energy_kwh") or 0.0), float(revised_metrics.get("array_energy_kwh") or 0.0)
    b_sy = b_grid / baseline_dc_kw if baseline_dc_kw > 0 else 0.0
    r_sy = r_grid / revised_dc_kw if revised_dc_kw > 0 else 0.0
    b_clip, r_clip = float(base_metrics.get("clipping_loss_kwh") or 0.0), float(revised_metrics.get("clipping_loss_kwh") or 0.0)
    b_pr, r_pr = float(base_metrics.get("pr_percent") or 0.0), float(revised_metrics.get("pr_percent") or 0.0)

    comp: dict[str, Any] = {
        "source": base_source,
        "warnings": comp_warnings,
        "baseline": {"project": source_project, "variant": source_variant, "installed_dc_kw": round(baseline_dc_kw, 4), "specific_yield_kwh_per_kwp": round(b_sy, 2), "metrics": base_metrics},
        "revised": {"project": new_project, "variant": new_variant, "installed_dc_kw": round(revised_dc_kw, 4), "specific_yield_kwh_per_kwp": round(r_sy, 2), "metrics": revised_metrics},
        "deltas": {
            "delta_grid_energy_kwh": round(r_grid - b_grid, 2),
            "delta_grid_energy_pct": round(((r_grid - b_grid) / b_grid * 100.0) if b_grid > 0 else 0.0, 3),
            "delta_array_energy_kwh": round(r_arr - b_arr, 2),
            "delta_specific_yield_kwh_per_kwp": round(r_sy - b_sy, 2),
            "delta_pr_percent": round(r_pr - b_pr, 3),
            "delta_clipping_loss_kwh": round(r_clip - b_clip, 2),
            "delta_installed_dc_kw": round(revised_dc_kw - baseline_dc_kw, 4),
        },
    }

    for key in ("mv_transformer_loss_kwh", "hv_transformer_loss_kwh"):
        if key in base_metrics and key in revised_metrics:
            comp["deltas"]["delta_" + key] = round(revised_metrics[key] - base_metrics[key], 3)
    if economics is not None:
        fin = dict(economics["financial"])
        if fin.get("capex_per_kw_dc") is None and economics.get("capex_per_kw_dc") is not None:
            fin["capex_per_kw_dc"] = economics["capex_per_kw_dc"]
        base_capex = float(economics.get("baseline_remaining_capex", 0.0))
        rev_capex = resolve_revised_capex(economics, revised_dc_kw)

        b_sc: dict[str, Any] = {"label": "Baseline", "csv_path": base_csv, "installed_dc_kw": baseline_dc_kw, "capex_total": base_capex}
        if economics.get("baseline_annual_opex") is not None:
            b_sc["annual_opex"] = economics["baseline_annual_opex"]
        rev_csv = revised_metrics.get("csv_path")
        r_sc: dict[str, Any] = (
            {"label": "Revised", "csv_path": Path(rev_csv), "installed_dc_kw": revised_dc_kw, "capex_total": rev_capex}
            if rev_csv else {"label": "Revised", "annual_yield_kwh": r_grid, "installed_dc_kw": revised_dc_kw, "capex_total": rev_capex}
        )
        if economics.get("revised_annual_opex") is not None:
            r_sc["annual_opex"] = economics["revised_annual_opex"]

        econ = evaluate_economics(workspace=store.workspace, scenarios=[b_sc, r_sc], financial=fin, tariff=economics.get("tariff"))
        by_lbl = {s["label"]: s for s in econ["scenarios"]}
        r_fin, b_fin = by_lbl["Revised"]["financials"], by_lbl["Baseline"]["financials"]
        inc_capex = rev_capex - base_capex
        inc_y1_benefit = (
            float(r_fin["year1_net_benefit"]) - float(b_fin["year1_net_benefit"])
            if (r_fin.get("year1_net_benefit") is not None and b_fin.get("year1_net_benefit") is not None)
            else None
        )
        inc_npv = (
            round(float(r_fin["npv"]) - float(b_fin["npv"]), 2)
            if (r_fin.get("npv") is not None and b_fin.get("npv") is not None)
            else None
        )
        comp["economics_comparison"] = {
            **econ,
            "incremental": {
                "incremental_capex": round(inc_capex, 2),
                "annual_yield_gain_kwh": round(r_grid - b_grid, 2),
                "year1_incremental_net_benefit": round(inc_y1_benefit, 2) if inc_y1_benefit is not None else None,
                "incremental_npv": inc_npv,
                "simple_payback_on_incremental_capex_years": (
                    round(inc_capex / inc_y1_benefit, 2)
                    if (inc_capex > 0 and inc_y1_benefit is not None and inc_y1_benefit > 0)
                    else None
                ),
            },
        }
    return comp


def compute_fixed_orient_area(
    subarrays: list[dict], comp_targets: dict[int, dict], target_ids: set[int], sizing_ovr: dict[int, dict],
) -> dict[int, float]:
    """Sum collector area occupied per orientation by unchanged or explicitly sized subarrays."""
    fixed_used: dict[int, float] = {}
    for o_sub in subarrays:
        o_sid = o_sub["id"]
        if o_sid in target_ids and o_sid not in sizing_ovr:
            continue
        o_area = comp_targets[o_sid]["pan_meta"].get("area_m2")
        if not o_area:
            continue
        o_old_ser = int(o_sub["values"]["NModSerie"])
        o_old_str = int(o_sub["values"]["NStringCh"])
        if o_sid in sizing_ovr:
            ovr_o = sizing_ovr[o_sid]
            eff_ser = int(ovr_o.get("n_mod_serie") or o_old_ser)
            eff_str = int(ovr_o.get("n_string_ch") or o_old_str)
        else:
            eff_ser, eff_str = o_old_ser, o_old_str
        tot_a = eff_ser * eff_str * float(o_area)
        o_oid = int(o_sub["values"]["NoOrientation"])
        o_oid2 = int(o_sub["values"]["NoOrientation2"]) if o_sub["values"].get("NoOrientation2") else None
        if o_oid2 is not None:
            os1 = int(o_sub["values"].get("NStrOrient1") or max(1, o_old_str // 2))
            eff_s1 = max(1, min(eff_str - 1, round(eff_str * (os1 / max(2, o_old_str))))) if (eff_str != o_old_str and eff_str >= 2) else os1
            of1 = eff_s1 / max(1, eff_str)
            fixed_used[o_oid] = fixed_used.get(o_oid, 0.0) + tot_a * of1
            fixed_used[o_oid2] = fixed_used.get(o_oid2, 0.0) + tot_a * (1.0 - of1)
        else:
            fixed_used[o_oid] = fixed_used.get(o_oid, 0.0) + tot_a
    return fixed_used
