"""Design-time DXF/SLD export and optional PVsyst DC/AC cabling closed-loop feedback orchestrator."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pvsyst_auto.energy.dc import create_dc_cabling_variant
from pvsyst_auto.energy.system import create_ac_cabling_variant
from pvsyst_auto.engineering.electrical_bom import compute_electrical_bom_and_routing
from pvsyst_auto.project.paths import safe_filename, workspace_file
from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.workflows.sld_export import export_sld


def preflight_design_cad_targets(
    *,
    workspace: Path,
    dxf_output_name: str | None,
    sld_output_name: str | None,
    dry_run: bool,
) -> None:
    """Validate DXF/SLD filenames and no-clobber preconditions before mutating the workspace."""
    if dxf_output_name is not None:
        target = workspace_file(workspace, "Results", safe_filename(dxf_output_name, ".dxf"), ".dxf")
        if not dry_run and target.exists():
            raise FileExistsError(f"DXF output already exists: {target.name}; choose a new dxf_output_name")
    if sld_output_name is not None:
        ext = ".dxf" if sld_output_name.strip().lower().endswith(".dxf") else ".svg"
        target = workspace_file(workspace, "Results", safe_filename(sld_output_name, ext), ext)
        if not dry_run and target.exists():
            raise FileExistsError(f"SLD output already exists: {target.name}; choose a new sld_output_name")


def _next_available_variant(store: Any, project: str, preferred_start: int = 1) -> str:
    """Pick the next unused VCx variant id inside project."""
    for idx in range(preferred_start, 36):
        code = f"VC{idx}" if idx < 10 else f"VC{chr(ord('A') + idx - 10)}"
        try:
            p = store._path(project, code)
        except Exception:
            continue
        if not p.exists():
            return code
    raise ValueError(f"No free variant slot left in project {project} for cabling feedback")


def _first_float(fields: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        v = fields.get(k)
        if isinstance(v, list) and v:
            v = v[0]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0:
            return float(v)
        if isinstance(v, str):
            try:
                f = float(v.strip().split()[0])
                if f > 0:
                    return f
            except (ValueError, IndexError):
                pass
    return None


def _inspect_saved_variant_electrical(store: Any, project: str | None, variant: str | None) -> dict[str, Any]:
    """Read authoritative subarray/module/inverter counts and electrical ratings from the saved .VCi & .PAN/.OND."""
    if store is None or not project or not variant:
        return {}
    try:
        v_insp = store.inspect(project, variant)
        p_insp = store.inspect_parameters(project, variant)
    except Exception:
        return {}

    ref_by_id = {int(s["id"]): (s.get("references") or {}) for s in (v_insp.get("subarrays") or [])}
    param_subs = p_insp.get("subarrays") or []
    if not param_subs and ref_by_id:
        param_subs = [{"id": sid} for sid in sorted(ref_by_id)]
    if not param_subs:
        return {}

    subarrays: list[dict[str, Any]] = []
    pan_name: str | None = None
    ond_name: str | None = None
    for s in param_subs:
        sid = int(s.get("id") or 1)
        fields = s.get("values") or s.get("fields") or s
        inv_st = s.get("inverter_state") or {}
        refs = ref_by_id.get(sid) or {}
        p_mod = (refs.get("PAN") or [inv_st.get("PVModule")])[0]
        p_inv = (refs.get("OND") or [inv_st.get("GInverter")])[0]
        if pan_name is None and p_mod:
            pan_name = str(p_mod)
        if ond_name is None and p_inv:
            ond_name = str(p_inv)
        n_ser = int(_first_float(fields, "NModSerie", "modules_in_series") or 0)
        n_str = int(_first_float(fields, "NStringCh", "strings_in_parallel", "strings") or 0)
        n_inv = int(_first_float(fields, "NInverter", "NbOndul", "inverters") or _first_float(inv_st, "NInverter") or 0)
        subarrays.append({
            "id": sid, "strings": n_str, "modules_in_series": n_ser, "inverters": n_inv,
            "pv_module": p_mod, "inverter": p_inv,
        })

    n_strings_total = sum(s["strings"] for s in subarrays)
    n_inverters_total = sum(s["inverters"] for s in subarrays)
    n_mod_ser = subarrays[0]["modules_in_series"] if subarrays else 0
    out: dict[str, Any] = {"subarrays": subarrays}
    if n_strings_total > 0:
        out["n_strings_total"] = n_strings_total
    if n_inverters_total > 0:
        out["n_inverters"] = n_inverters_total
    if n_mod_ser > 0:
        out["modules_per_string"] = n_mod_ser

    if pan_name:
        out["module_name"] = pan_name
        for lib in ("workspace", "builtin"):
            try:
                pan_data = store.components.inspect("PAN", pan_name, library=lib)
                pe = pan_data.get("electrical") or {}
                pf = pan_data.get("fields") or {}
                for dst, e_keys, f_keys in (
                    ("vmp_stc", ("vmp_stc", "vmp", "vmpp"), ("Vmp",)),
                    ("imp_stc", ("imp_stc", "imp", "impp"), ("Imp",)),
                    ("isc_stc", ("isc_stc", "isc"), ("Isc",)),
                    ("voc_stc", ("voc_stc", "voc"), ("Voc",)),
                ):
                    val = _first_float(pe, *e_keys) or _first_float(pf, *f_keys)
                    if val is not None:
                        out[dst] = val
                break
            except Exception:
                continue
    if ond_name:
        out["inverter_name"] = ond_name
        for lib in ("workspace", "builtin"):
            try:
                ond_data = store.components.inspect("OND", ond_name, library=lib)
                oe = ond_data.get("electrical") or {}
                of = ond_data.get("fields") or {}
                p_ac = _first_float(oe, "p_nom_ac_kw", "pnom_ac_kw", "pnom_conv_kw") or _first_float(of, "PNomConv")
                if p_ac is not None:
                    out["inverter_ac_kw"] = p_ac
                v_ac = _first_float(oe, "v_out_ac_v", "vout_conv_v", "ac_voltage_v", "v_nom_ac") or _first_float(of, "VOutConv")
                if v_ac is not None:
                    out["inverter_v_ac"] = v_ac
                mppt = _first_float(oe, "nb_mppt", "mppt_count") or _first_float(of, "NbMPPT")
                if mppt is not None:
                    out["n_mppt"] = int(round(mppt))
                imax = _first_float(oe, "imax_dc_mppt", "i_max_dc") or _first_float(of, "IMaxDC")
                if imax is not None:
                    out["max_dc_current_per_mppt_a"] = imax
                break
            except Exception:
                continue
    return out


def _extract_design_context(
    *,
    store: Any,
    workspace: Path,
    spec: dict[str, Any],
    result: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract authoritative scene geometry & electrical topology from saved variant, spec, and result."""
    layout = dict(spec.get("ground_layout") or {})
    scene: dict[str, Any] = {
        "site_polygon": layout.get("site_polygon"),
        "exclusion_zones": list(layout.get("exclusion_zones") or []),
        "terrain_points": None,
        "terrain_mesh": None,
        "tables": None,
    }
    if layout.get("gis_name"):
        from pvsyst_auto.scene.gis_import import parse_gis_site
        parsed = parse_gis_site(
            workspace, layout["gis_name"],
            exclusion_keywords=layout.get("gis_exclusion_keywords"),
            auto_dem=bool(layout.get("auto_dem", False)),
            dem_grid_dim=int(layout.get("dem_grid_dim", 9)),
            offline=True,
        )
        scene["site_polygon"] = parsed["site_polygon"]
        scene["exclusion_zones"] = [*parsed["exclusion_zones"], *scene["exclusion_zones"]]
        if parsed.get("terrain_points"):
            scene["terrain_points"] = parsed["terrain_points"]
    if layout.get("terrain"):
        try:
            mesh = build_terrain_mesh(layout["terrain"], workspace=workspace)
            scene["terrain_mesh"] = mesh
            scene["terrain_points"] = [[float(x), float(y), float(z)] for x, y, z in mesh.points]
        except Exception:
            pass
    elif scene["terrain_points"]:
        try:
            scene["terrain_mesh"] = build_terrain_mesh({"points": scene["terrain_points"]}, workspace=workspace)
        except Exception:
            pass

    prev = result.get("preview") or {}
    u_sum = result.get("utility_summary") or prev.get("utility_preflight") or {}
    g3d = u_sum.get("ground_3d_layout") if isinstance(u_sum, dict) else None
    if isinstance(g3d, dict) and isinstance(g3d.get("tables"), list):
        scene["tables"] = g3d["tables"]
    elif isinstance(prev.get("tables"), list):
        scene["tables"] = prev["tables"]

    prep = result.get("prepared_project") or {}
    proj = prep.get("project") or spec.get("new_project")
    var = prep.get("variant") or spec.get("variant") or "VC0"
    saved = _inspect_saved_variant_electrical(store, str(proj) if proj else None, str(var) if var else None)

    sel = result.get("selected") or {}
    pan_el = ((sel.get("PAN") or {}).get("electrical") or {}) if isinstance(sel, dict) else {}
    ond_el = ((sel.get("OND") or {}).get("electrical") or {}) if isinstance(sel, dict) else {}
    # Also resolve loose PAN/OND electrical specs directly from store.components.inspect if compacted out of response
    if not pan_el and store is not None and isinstance(sel.get("PAN"), dict) and sel["PAN"].get("filename"):
        try:
            pan_el = (store.components.inspect("PAN", sel["PAN"]["filename"]).get("electrical") or {})
        except Exception:
            pass
    if not ond_el and store is not None and isinstance(sel.get("OND"), dict) and sel["OND"].get("filename"):
        try:
            ond_el = (store.components.inspect("OND", sel["OND"]["filename"]).get("electrical") or {})
        except Exception:
            pass

    cap = spec.get("capacity") or {}
    ed = spec.get("electrical_design") or {}
    env = (prev.get("envelope") or {}) if isinstance(prev, dict) else {}
    u_cap = (u_sum.get("capacity") or {}) if isinstance(u_sum, dict) else {}

    vmp = float(saved.get("vmp_stc") or pan_el.get("vmp_stc") or pan_el.get("vmp") or 41.5)
    imp = float(saved.get("imp_stc") or pan_el.get("imp_stc") or pan_el.get("imp") or 13.5)
    isc = float(saved.get("isc_stc") or pan_el.get("isc_stc") or pan_el.get("isc") or (imp * 1.06))
    voc = float(saved.get("voc_stc") or pan_el.get("voc_stc") or pan_el.get("voc") or (vmp * 1.20))
    inv_ac_kw = float(saved.get("inverter_ac_kw") or ond_el.get("p_nom_ac_kw") or ond_el.get("pnom_ac_kw") or 50.0)
    inv_v_ac = saved.get("inverter_v_ac") or ond_el.get("v_out_ac_v") or ond_el.get("vout_conv_v") or ond_el.get("ac_voltage_v")
    n_mod_ser = int(
        saved.get("modules_per_string") or u_cap.get("modules_in_series")
        or cap.get("modules_in_series") or ed.get("modules_in_series") or env.get("modules_in_series") or 20
    )
    n_strings = int(
        saved.get("n_strings_total") or u_cap.get("strings") or u_cap.get("strings_in_parallel")
        or cap.get("strings") or cap.get("strings_in_parallel") or env.get("strings") or 0
    )
    n_inv = int(
        saved.get("n_inverters") or u_cap.get("inverters")
        or cap.get("inverters") or cap.get("inverter_count") or env.get("inverters") or 0
    )

    target_dc = float(spec.get("target_dc_kw") or (prev.get("installed_dc_kw") or 0.0))
    if n_strings < 1:
        str_kw = max(0.1, n_mod_ser * vmp * imp / 1000.0)
        n_strings = max(1, int(round(target_dc / str_kw))) if target_dc > 0 else 10
    if n_inv < 1:
        dc_kw = n_strings * n_mod_ser * vmp * imp / 1000.0
        n_inv = max(1, int(round(dc_kw / max(1.0, inv_ac_kw * 1.15))))

    tx_cfg = spec.get("transformers") if isinstance(spec.get("transformers"), dict) else {}
    mv_v = _first_float(tx_cfg, "mv_voltage_kv", "mv_kv", "secondary_voltage_kv")
    hv_v = _first_float(tx_cfg, "hv_voltage_kv", "hv_kv")
    electrical: dict[str, Any] = {
        "project": str(proj or "PV_Design"),
        "module_name": str(saved.get("module_name") or (sel.get("PAN") or {}).get("filename") or spec.get("pan_name") or "PV Module"),
        "inverter_name": str(saved.get("inverter_name") or (sel.get("OND") or {}).get("filename") or spec.get("ond_name") or "PV Inverter"),
        "mounting_type": str(spec.get("design_mode") or "ground_sheds"),
        "n_strings_total": n_strings,
        "modules_per_string": n_mod_ser,
        "n_inverters": n_inv,
        "vmp_stc": vmp,
        "imp_stc": imp,
        "isc_stc": isc,
        "voc_stc": voc,
        "inverter_ac_kw": inv_ac_kw,
        "has_mv_transformer": bool(tx_cfg or (n_strings * n_mod_ser * vmp * imp / 1000.0) >= 500.0),
    }
    if mv_v is not None:
        electrical["mv_voltage_kv"] = mv_v
    if hv_v is not None:
        electrical["hv_voltage_kv"] = hv_v
    if isinstance(inv_v_ac, (int, float)) and inv_v_ac > 0:
        electrical["inverter_v_ac"] = float(inv_v_ac)
    if saved.get("n_mppt") or ond_el.get("nb_mppt"):
        electrical["n_mppt"] = int(saved.get("n_mppt") or ond_el["nb_mppt"])
    if saved.get("max_dc_current_per_mppt_a"):
        electrical["max_dc_current_per_mppt_a"] = float(saved["max_dc_current_per_mppt_a"])
    if saved.get("subarrays"):
        electrical["_subarrays"] = saved["subarrays"]
    return scene, electrical


def _sum_egrid_kwh(csv_path: Path) -> float | None:
    """Sum annual E_Grid (kWh) from a PVsyst hourly simulation CSV via native summarize_results."""
    try:
        from pvsyst_auto.native.cli import summarize_results
        entry = summarize_results(csv_path, ("E_Grid",))["summary"].get("E_Grid") or {}
        val = entry.get("energy_kwh")
        if val is None:
            val = entry.get("observed_energy_kwh")
        if val is None:
            val = entry.get("sum")
        return round(float(val), 2) if val is not None else None
    except Exception:
        return None


def apply_pvsyst_cabling_feedback(
    *,
    cli: Any,
    store: Any,
    project: str,
    source_variant: str,
    bom: dict[str, Any],
    resimulate: bool = False,
    dry_run: bool = False,
    sim_kwargs: dict[str, Any] | None = None,
    baseline_csv_path: Path | None = None,
) -> dict[str, Any]:
    """Backfill BOM-computed DC resistance (per-subarray when multi-subarray) & AC cable specs into PVsyst."""
    summary = bom["summary"]
    dc_spec = dict(summary["pvsyst_dc_cabling"])
    ac_spec = dict(summary["pvsyst_ac_cabling"])
    dc_loss_pct = float(summary.get("dc_loss_stc_pct") or 0.0)
    warnings: list[str] = list(bom.get("warnings") or [])
    issues: list[str] = []

    # Check if variant has multiple subarrays so DC resistance preserves total STC loss per subarray
    saved_el = _inspect_saved_variant_electrical(store, project, source_variant)
    subarrays = saved_el.get("subarrays") or []

    # Apply AC cabling FIRST (while circuit Flags == $00) and DC cabling SECOND (which preserves AC flags via bitwise OR)!
    created_variants: list[str] = []
    cur_src = source_variant
    ac_res: dict[str, Any] | None = None
    ac_applied = False
    if not dry_run:
        ac_var = _next_available_variant(store, project, preferred_start=1)
        try:
            ac_res = create_ac_cabling_variant(
                store, project=project, source_variant=cur_src, new_variant=ac_var,
                ac=ac_spec, dry_run=False, variant_name="3D-BOM AC Cabling Feedback",
            )
            if ac_res.get("status") == "created" and ac_res.get("variant_created"):
                created_variants.append(ac_var)
                cur_src = ac_var
                ac_applied = True
            else:
                ac_iss = "; ".join(str(x) for x in (ac_res.get("issues") or ["unsupported native AC owner"]))
                warnings.append(f"AC native cabling backfill skipped: {ac_iss}")
        except ValueError as exc:
            warnings.append(f"AC native cabling backfill skipped: {exc}")

    created_dc_variants: list[str] = []
    dc_applied = False
    dc_res: dict[str, Any] = {}
    if len(subarrays) > 1 and not dry_run:
        tot_s = max(1, sum(max(1, int(s["strings"])) for s in subarrays))
        for sub in subarrays:
            sid = int(sub["id"])
            sub_s = max(1, int(sub["strings"]))
            r_sub = round(float(dc_spec["value"]) * (tot_s / sub_s), 3)
            nv = _next_available_variant(store, project, preferred_start=1)
            dc_res = create_dc_cabling_variant(
                store, project=project, source_variant=cur_src, new_variant=nv,
                dc={"mode": "resistance", "value": r_sub, "subarray_id": sid},
                dry_run=False, variant_name=f"3D-BOM DC Feedback Sub{sid}",
            )
            if dc_res.get("status") != "created" or not dc_res.get("variant_created"):
                issues.extend(dc_res.get("issues") or [f"DC cabling backfill blocked on subarray {sid}"])
                dc_applied = False
                break
            created_dc_variants.append(nv)
            created_variants.append(nv)
            cur_src = nv
            dc_applied = True
    else:
        dc_var = _next_available_variant(store, project, preferred_start=1)
        dc_res = create_dc_cabling_variant(
            store, project=project, source_variant=cur_src, new_variant=dc_var,
            dc=dc_spec, dry_run=dry_run, variant_name="3D-BOM DC+AC Cabling Feedback" if ac_applied else "3D-BOM DC Cabling Feedback",
        )
        if dry_run:
            if dc_res.get("status") != "ready":
                issues.extend(dc_res.get("issues") or ["DC cabling dry-run blocked"])
        elif dc_res.get("status") == "created" and dc_res.get("variant_created"):
            created_dc_variants.append(dc_var)
            created_variants.append(dc_var)
            cur_src = dc_var
            dc_applied = True
        else:
            issues.extend(dc_res.get("issues") or ["DC cabling variant creation blocked"])

    active_variant = cur_src if (dc_applied or ac_applied) else source_variant
    feedback_scope = "dc_and_ac" if (dc_applied and ac_applied) else ("dc_only" if dc_applied else ("ac_only" if ac_applied else "none"))
    status = "ready" if (dry_run and not issues) else ("applied" if (dc_applied and ac_applied) else ("applied_dc_only" if dc_applied else "blocked"))
    out: dict[str, Any] = {
        "status": status,
        "applied": dc_applied,
        "feedback_scope": feedback_scope,
        "source_variant": source_variant,
        "dc_variant": created_dc_variants[-1] if created_dc_variants else None,
        "dc_variants_created": created_dc_variants,
        "variants_created": created_variants,
        "final_variant": active_variant,
        "dc_cabling": dc_spec,
        "dc_loss_stc_pct": dc_loss_pct,
        "ac_cabling": ac_spec,
        "ac_applied": ac_applied,
        "dc_result": {"status": dc_res.get("status"), "issues": dc_res.get("issues") or [], "warnings": dc_res.get("warnings") or []},
        **({"ac_result": {"status": ac_res.get("status"), "issues": ac_res.get("issues") or [], "warnings": ac_res.get("warnings") or []}} if ac_res else {}),
        **({"issues": issues} if issues else {}),
        **({"warnings": warnings} if warnings else {}),
    }

    if resimulate and dc_applied and not dry_run and cli is not None:
        csv_out = workspace_file(cli.workspace, "Results", safe_filename(f"{Path(project).stem}_{active_variant}_cabling_fb.csv", ".csv"), ".csv")
        run_kw = dict(sim_kwargs or {})
        run_kw["out_csv"] = csv_out
        sim_res = cli.run_simulation(project, active_variant, **run_kw)
        e_fb = _sum_egrid_kwh(csv_out)
        e_base = _sum_egrid_kwh(baseline_csv_path) if (baseline_csv_path and baseline_csv_path.is_file()) else None
        out["resimulation"] = {
            "authoritative_variant": active_variant,
            "csv_path": str(csv_out),
            "csv_name": csv_out.name,
            "cli_status": sim_res.get("status", "completed") if isinstance(sim_res, dict) else "completed",
            **({"feedback_e_grid_kwh": e_fb} if e_fb is not None else {}),
            **({"baseline_e_grid_kwh": e_base} if e_base is not None else {}),
            **({"delta_e_grid_kwh": round(e_fb - e_base, 2)} if (e_fb is not None and e_base is not None) else {}),
        }
    return out


def validate_cabling_feedback_losses(losses: Any, apply_cabling_feedback: bool) -> None:
    if not apply_cabling_feedback or not isinstance(losses, dict):
        return
    for key in ("dc_wiring", "dc_wiring_loss_pct"):
        if losses.get(key) is not None:
            raise ValueError(f"Cannot combine losses.{key} with apply_cabling_feedback=true")


def maybe_run_design_cad_and_cabling(
    *,
    cli: Any,
    store: Any,
    spec: dict[str, Any],
    result: dict[str, Any],
    dxf_output_name: str | None = None,
    sld_output_name: str | None = None,
    apply_cabling_feedback: bool = False,
    cabling_options: dict[str, Any] | None = None,
    resimulate: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Optionally compute 3D electrical BOM, export DXF/SLD, and run PVsyst cabling feedback."""
    validate_cabling_feedback_losses(spec.get("losses"), apply_cabling_feedback)
    has_preview_opts = isinstance(cabling_options, dict) and any(
        cabling_options.get(k) for k in ("mv_collection", "grading_piles", "n_mv_transformers", "mv_transformer_ac_kw")
    )
    if not (dxf_output_name or sld_output_name or apply_cabling_feedback or has_preview_opts):
        return {}
    ws = cli.workspace
    scene, electrical = _extract_design_context(store=store, workspace=ws, spec=spec, result=result)
    eff_opts = dict(cabling_options or {})
    if scene.get("exclusion_zones"):
        eff_opts["exclusion_zones"] = [*list(scene["exclusion_zones"]), *list(eff_opts.get("exclusion_zones") or ())]
    bom = compute_electrical_bom_and_routing(
        electrical=electrical, tables=scene["tables"], terrain=scene["terrain_mesh"], options=eff_opts,
    )
    out: dict[str, Any] = {"electrical_bom": bom}
    if dry_run:
        return out

    title = f"{electrical['project']} — General Arrangement"
    mv_unroutable = (bom.get("mv_collection") or {}).get("all_routable") is False
    if dxf_output_name:
        if mv_unroutable:
            out["dxf_export"] = {
                "status": "blocked",
                "reason": "MV collection routing has unroutable hops or blocked transformer pads across exclusion zones",
                "unroutable_hops": (bom.get("mv_collection") or {}).get("unroutable_hops") or [],
                "pad_conflicts": (bom.get("mv_collection") or {}).get("pad_conflicts") or [],
            }
        else:
            out["dxf_export"] = export_pv_layout_dxf(
                workspace=ws, output_name=dxf_output_name, title=title,
                site_polygon=scene["site_polygon"], exclusion_zones=scene["exclusion_zones"],
                terrain_points=scene["terrain_points"], tables=scene["tables"],
                electrical_bom=bom, overwrite=False,
            )
    if sld_output_name:
        out["sld_export"] = export_sld(
            workspace=ws, output_name=sld_output_name,
            title=f"{electrical['project']} — Electrical Single-Line Diagram",
            topology=electrical, electrical_bom=bom, overwrite=False,
        )
    if apply_cabling_feedback:
        prep = result.get("prepared_project") or {}
        proj = prep.get("project") or spec.get("new_project")
        src_v = prep.get("variant") or spec.get("variant") or "VC0"
        sim_arts = (result.get("artifacts") or {}).get("simulate") or {}
        base_csv = Path(sim_arts["csv"]) if isinstance(sim_arts.get("csv"), str) else None
        sim_kw: dict[str, Any] = {}
        for dst, key in (("sfi", "sfi"), ("met", "met"), ("site", "site")):
            val = sim_arts.get(key)
            if isinstance(val, str) and val:
                sim_kw[dst] = val
        w_spec = spec.get("weather") or {}
        if w_spec.get("mode") == "synthetic_from_site":
            sim_kw["synthetic_weather"] = True
            if "site" not in sim_kw:
                site_n = prep.get("site") or w_spec.get("site_name") or w_spec.get("sit_name")
                if isinstance(site_n, str) and site_n:
                    sim_kw["site"] = site_n
        for key in ("time_step", "start_date", "end_date"):
            if isinstance(spec.get(key), str) and spec[key]:
                sim_kw[key] = spec[key]
        if proj:
            fb = apply_pvsyst_cabling_feedback(
                cli=cli, store=store, project=str(proj), source_variant=str(src_v),
                bom=bom, resimulate=resimulate, dry_run=False,
                sim_kwargs=sim_kw, baseline_csv_path=base_csv,
            )
            out["cabling_feedback"] = fb
            if fb.get("resimulation") and fb.get("status") == "applied":
                out["authoritative_cabling_variant"] = fb["final_variant"]
                out["authoritative_cabling_csv"] = fb["resimulation"]["csv_path"]
    return out
