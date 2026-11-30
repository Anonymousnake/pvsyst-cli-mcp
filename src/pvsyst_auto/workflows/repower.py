"""Brownfield repowering & equipment swap workflow inside isolated project revisions."""
from __future__ import annotations

from decimal import Decimal
import json
import math
from pathlib import Path
import re
import subprocess
from typing import Any

from pvsyst_auto.components.editor import objects, pan_blocks, replace_value
from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.energy.ageing import replace_ageing_enabled, replace_ageing_model
from pvsyst_auto.energy.dc import _format_res, _number, _resolve_pan_stc
from pvsyst_auto.energy.system import (
    AC_FIELDS,
    AC_FLAG,
    METALS as AC_METALS,
    SECTIONS as AC_SECTIONS,
    _ac_length,
)
from pvsyst_auto.energy.transformers import apply_transformers_to_variant_lines
from pvsyst_auto.engineering.comparison import build_project_handoff
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.native.cli import (
    PVsystError,
    VAR_GROUPS,
    build_sfi,
    iter_result_csv,
    validate_report_pages,
)
from pvsyst_auto.native.headless import strip_result_cache
from pvsyst_auto.project.bifacial import replace_bifacial
from pvsyst_auto.project.circuit import circuit_nodes
from pvsyst_auto.project.circuit_branches import validate_structure_lines
from pvsyst_auto.project.paths import safe_filename, workspace_file, write_json
from pvsyst_auto.project.tracking import WRITABLE as TRACKING_WRITABLE, tracking_values
from pvsyst_auto.results import (
    annual_summary,
    fingerprint,
    verify_native_csv_context,
    verify_pdf_header,
)
from pvsyst_auto.scene.reader import module_layout_state, shading_state
from pvsyst_auto.weather.preparation import inspect_met_calendar

BROWNFIELD_CHANGE_KEYS = frozenset({
    "components",
    "subarray_sizing",
    "auto_resize",
    "transformers",
    "dc_cabling",
    "ac_cabling",
    "bifacial",
    "ageing",
    "scene_conflict_policy",
})
LOSS_FIELDS = frozenset({"LIDLoss", "PMismMPP", "ModuleQualityLoss", "UFactor", "ageing"})
SHADING_ELEC_FLAG_MASK = 0x00000C40


def should_use_repower_pipeline(parameters: dict, shading: dict, changes: dict) -> bool:
    """Return True when the engineering revision requires brownfield multi-subarray/3D/repower logic."""
    if not isinstance(changes, dict):
        return False
    if set(changes) & BROWNFIELD_CHANGE_KEYS:
        return True
    losses = changes.get("losses")
    if isinstance(losses, dict) and "ageing" in losses:
        return True
    subarrays = parameters.get("subarrays", [])
    orientations = parameters.get("orientations", [])
    if len(subarrays) != 1 or len(orientations) != 1:
        return True
    if shading.get("mode") == "active":
        return True
    ft = (orientations[0].get("values") or {}).get("FieldType")
    return ft not in ("FixedPlane", "UnlimTracking")


def _asset_path(store, folder: str, name: str, library: str) -> Path:
    from pvsyst_auto.workflows.revision import _asset_path as _rev_asset_path

    return _rev_asset_path(store, {"folder": folder, "name": name, "library": library})


def _resolve_component_asset(store, kind: str, name: str) -> tuple[dict | None, dict]:
    """Locate PAN/OND in workspace or builtin library and extract geometric/electrical specs."""
    folder = "ComposPV/PVmodules" if kind == "PAN" else "ComposPV/Inverters"
    libraries = ("workspace", "builtin") if store.components.builtin else ("workspace",)
    library = next((lib for lib in libraries if store.components._path(kind, name, lib).is_file()), None)
    if library is None:
        return None, {"kind": kind, "name": name, "readable": False}
    path = store.components._path(kind, name, library)
    data = path.read_bytes()
    meta: dict[str, Any] = {
        "kind": kind,
        "name": name,
        "library": library,
        "readable": False,
        "asset": {"folder": folder, "name": name, "library": library, "sha256": fingerprint(path)},
    }
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return meta["asset"], meta
    if not text.startswith("PVObject_="):
        return meta["asset"], meta
    inv = electrical_inventory(kind, text)
    fields = inv.get("fields", {})
    meta["readable"] = True
    if kind == "PAN":
        meta["pnom_w"] = (fields.get("PNom") or {}).get("value")
        meta["vmp_stc"] = (fields.get("Vmp") or {}).get("value")
        meta["imp_stc"] = (fields.get("Imp") or {}).get("value")
        try:
            root, comm = pan_blocks(text)
            width = _first_positive_float(root, comm, ("Width", "LargApp"))
            height = _first_positive_float(root, comm, ("Height", "LongApp"))
            if width and height:
                meta["width_m"] = width
                meta["height_m"] = height
                meta["area_m2"] = width * height
        except ValueError:
            pass
    else:
        meta["pnom_ac_kw"] = (fields.get("PNomConv") or {}).get("value")
        meta["nb_mppt"] = int((fields.get("NbMPPT") or {}).get("value") or 1)
    return meta["asset"], meta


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
            long_s = _float_field(blk, "LongShed", 0.0)
            larg_s = _float_field(blk, "LargShed", 0.0)
            n_elems = max(1, _int_field(blk, "NElemChamps", 1))
            area = max(0.0, long_s * larg_s * n_elems)
            oid = _int_field(blk, "NoOrient", 1)
            area_by_orient[oid] = area_by_orient.get(oid, 0.0) + area
            total_area_m2 += area
            if otype == "pvShdArrayDome":
                strict_table_bindings = True
            elif otype == "pvShdArrayTable":
                src = blk.fields.get("Source", [[0, ""]])[0][1]
                if src == "osPVCollada":
                    strict_table_bindings = True
    if total_area_m2 <= 0.0:
        shd_root = next((b for b in blocks if b.object_type == "pvShading"), None)
        if shd_root is not None:
            surf = _float_field(shd_root, "SurfTot", 0.0)
            if surf > 0:
                total_area_m2 = surf
    return {
        "shading_active": shading.get("mode") == "active",
        "shading_object_types": shading.get("object_types", []),
        "module_layout_present": bool(ml.get("configured")),
        "module_layout_status": ml.get("status", "absent"),
        "collector_area_m2": round(total_area_m2, 3),
        "collector_area_by_orient_m2": {k: round(v, 3) for k, v in area_by_orient.items()},
        "strict_table_bindings": strict_table_bindings,
    }


def _collect_source_assets(store, original: dict, source_project: str, source_variant: str, subarrays_meta: list[dict]):
    references = original["sources"]
    project_refs = references[source_project]
    variant_refs = references[Path(source_project).stem + "." + source_variant]
    assets: dict[str, dict] = {}
    db_refs: list[dict] = []
    for label, folder in (("site", "Sites"), ("meteo", "Meteo")):
        name = variant_refs[label]["name"]
        if not name or name.casefold() != (project_refs[label]["name"] or "").casefold():
            raise ValueError("Project and variant must bind the same explicit " + label)
        asset = {"folder": folder, "name": name, "library": "workspace"}
        asset["sha256"] = fingerprint(_asset_path(store, folder, name, "workspace"))
        assets[label] = asset
    seen_components: set[tuple[str, str]] = set()
    for sub in subarrays_meta:
        for kind, field_name in (("PAN", "target_pan"), ("OND", "target_ond")):
            comp_name = sub[field_name]
            key = (kind, comp_name.casefold())
            if key in seen_components:
                continue
            seen_components.add(key)
            asset, _ = _resolve_component_asset(store, kind, comp_name)
            if asset is None:
                db_refs.append({"kind": kind, "name": comp_name, "resolution": "native_database_uninspected"})
            else:
                assets[f"{kind}:{comp_name}"] = asset
    return assets, db_refs


def _parse_component_targets(store, changes: dict, subarrays: list[dict], lines: list[str]) -> dict[int, dict]:
    comp = changes.get("components")
    if comp is not None and not isinstance(comp, dict):
        raise ValueError("components must be an object")
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in lines))
    sub_blocks = {
        int(b.one("SubArrayId")[1]): b
        for b in blocks
        if b.object_type == "pvSubArray" and "SubArrayId" in b.fields
    }
    by_sub_map: dict[int, dict] = {}
    if comp and comp.get("by_subarray"):
        valid_ids = {s["id"] for s in subarrays}
        for item in comp["by_subarray"]:
            sid = item["subarray_id"]
            if sid not in valid_ids:
                raise ValueError(f"components.by_subarray references unknown subarray_id={sid}")
            by_sub_map[sid] = item
    targets: dict[int, dict] = {}
    for sub in subarrays:
        sid = sub["id"]
        blk = sub_blocks.get(sid)
        src_pan = blk.one("PVModule")[1] if (blk is not None and "PVModule" in blk.fields) else None
        src_ond = blk.one("GInverter")[1] if (blk is not None and "GInverter" in blk.fields) else None
        src_comment = blk.one("Comment")[1] if (blk is not None and "Comment" in blk.fields) else None
        if not src_pan or not src_ond:
            raise ValueError(f"Subarray {sid} must reference explicit PAN and OND files")
        sub_ovr = by_sub_map.get(sid, {})
        tgt_pan = sub_ovr.get("pan_name") or (comp or {}).get("pan_name") or src_pan
        tgt_ond = sub_ovr.get("ond_name") or (comp or {}).get("ond_name") or src_ond
        _, pan_meta = _resolve_component_asset(store, "PAN", tgt_pan)
        _, ond_meta = _resolve_component_asset(store, "OND", tgt_ond)
        if tgt_pan != src_pan and pan_meta.get("asset") is None:
            raise FileNotFoundError(f"Target PAN component not found in workspace or builtin library: {tgt_pan}")
        if tgt_ond != src_ond and ond_meta.get("asset") is None:
            raise FileNotFoundError(f"Target OND component not found in workspace or builtin library: {tgt_ond}")
        _, src_pan_meta = _resolve_component_asset(store, "PAN", src_pan)
        targets[sid] = {
            "source_pan": src_pan,
            "source_ond": src_ond,
            "comment": src_comment,
            "target_pan": tgt_pan,
            "target_ond": tgt_ond,
            "pan_meta": pan_meta,
            "ond_meta": ond_meta,
            "source_pan_meta": src_pan_meta,
        }
    return targets


def _plan_repower(store, lines: list[str], parameters: dict, changes: dict, nominal_dc_power_kw: float) -> dict:
    """Validate brownfield changes, compute sizing & 3D guards, and emit deterministic plan."""
    subarrays = parameters["subarrays"]
    orientations = parameters["orientations"]
    orient_by_id = {o["id"]: o for o in orientations}
    scene_info = inspect_scene_limits(lines)
    policy = changes.get("scene_conflict_policy", "block")
    if policy not in ("block", "keep_with_warning", "strip_module_layout"):
        raise ValueError("scene_conflict_policy must be 'block', 'keep_with_warning', or 'strip_module_layout'")
    if "subarray_sizing" in changes and "auto_resize" in changes:
        raise ValueError("Specify either subarray_sizing or auto_resize, not both in one repower request")

    comp_targets = _parse_component_targets(store, changes, subarrays, lines)
    sizing_ovr: dict[int, dict] = {}
    if "subarray_sizing" in changes:
        valid_ids = {s["id"] for s in subarrays}
        for row in changes["subarray_sizing"]:
            sid = row["subarray_id"]
            if sid not in valid_ids:
                raise ValueError(f"subarray_sizing references unknown subarray_id={sid}")
            if sid in sizing_ovr:
                raise ValueError(f"Duplicate subarray_id={sid} in subarray_sizing")
            sizing_ovr[sid] = row

    auto_cfg = changes.get("auto_resize")
    if auto_cfg is not None:
        target_ids = set(auto_cfg.get("subarray_ids") or [s["id"] for s in subarrays])
        unknown = target_ids - {s["id"] for s in subarrays}
        if unknown:
            raise ValueError(f"auto_resize.subarray_ids contains unknown IDs: {sorted(unknown)}")
    else:
        target_ids = set()

    # Compute source DC kWp per subarray to support proportional auto_resize targets.
    src_dc_by_sub: dict[int, float] = {}
    src_mods_by_sub: dict[int, int] = {}
    for sub in subarrays:
        sid = sub["id"]
        vals = sub["values"]
        mods = int(vals["NModSerie"]) * int(vals["NStringCh"])
        src_mods_by_sub[sid] = mods
        src_w = comp_targets[sid]["source_pan_meta"].get("pnom_w")
        src_dc_by_sub[sid] = (mods * float(src_w) / 1000.0) if src_w else 0.0
    total_src_dc = sum(src_dc_by_sub.values())
    if total_src_dc <= 0:
        total_mods = max(1, sum(src_mods_by_sub.values()))
        for sid, mods in src_mods_by_sub.items():
            src_dc_by_sub[sid] = float(nominal_dc_power_kw) * (mods / total_mods)
        total_src_dc = float(nominal_dc_power_kw)

    targeted_src_dc = max(1e-6, sum(src_dc_by_sub[sid] for sid in target_ids)) if target_ids else total_src_dc
    req_target_dc = auto_cfg.get("target_dc_kw") if auto_cfg else None

    # Precompute orientation module area share for fit_3d_area capping.
    dc_by_orient: dict[int, float] = {}
    for sub in subarrays:
        oid = int(sub["values"]["NoOrientation"])
        dc_by_orient[oid] = dc_by_orient.get(oid, 0.0) + src_dc_by_sub[sub["id"]]

    planned_subs: list[dict] = []
    warnings: list[str] = []
    fit_capped_any = False
    split_asym_spec: dict | None = None

    for sub in subarrays:
        sid = sub["id"]
        vals = sub["values"]
        oid = int(vals["NoOrientation"])
        comp = comp_targets[sid]
        old_series = int(vals["NModSerie"])
        old_strings = int(vals["NStringCh"])
        old_inv = int(vals["NInverter"])
        old_mppt = int(vals["NInvMPPT"])
        old_pnom_mppt = float(vals.get("PNomAC_InMPPT") or 0.0)

        new_series, new_strings, new_inv, new_mppt = old_series, old_strings, old_inv, old_mppt
        new_pnom_mppt = old_pnom_mppt
        if comp["target_ond"] != comp["source_ond"]:
            ond_ac = comp["ond_meta"].get("pnom_ac_kw")
            ond_ports = comp["ond_meta"].get("nb_mppt") or 1
            if ond_ac:
                new_pnom_mppt = round(float(ond_ac) / max(1, ond_ports), 3)

        if sid in sizing_ovr:
            ovr = sizing_ovr[sid]
            new_series = ovr.get("n_mod_serie") or old_series
            new_strings = ovr.get("n_string_ch") or old_strings
            new_inv = ovr.get("n_inverter") or old_inv
            if ovr.get("n_inv_mppt") is not None:
                new_mppt = ovr["n_inv_mppt"]
            elif ovr.get("n_inverter") is not None or comp["target_ond"] != comp["source_ond"]:
                ports = comp["ond_meta"].get("nb_mppt") or max(1, round(old_mppt / max(1, old_inv)))
                new_mppt = max(new_inv, new_inv * ports)
        elif sid in target_ids and auto_cfg is not None:
            share = src_dc_by_sub[sid] / targeted_src_dc
            sub_target_dc = (float(req_target_dc) * share) if req_target_dc is not None else src_dc_by_sub[sid]
            mod_area = comp["pan_meta"].get("area_m2")
            mod_w = comp["pan_meta"].get("pnom_w")
            orient_area = scene_info["collector_area_by_orient_m2"].get(oid, 0.0)
            if orient_area <= 0 and scene_info["collector_area_m2"] > 0 and len(orientations) == 1:
                orient_area = scene_info["collector_area_m2"]
            sub_area_share = src_dc_by_sub[sid] / max(1e-6, dc_by_orient.get(oid, src_dc_by_sub[sid]))
            sub_area_limit = orient_area * sub_area_share
            has_transformers = any(
                node.kind == "TransformerNode"
                for root_n in circuit_nodes(lines)
                for node in _walk_nodes(root_n)
            )
            max_mods_limit: int | None = None
            if scene_info["shading_active"] and sub_area_limit > 0 and mod_area and mod_w and auto_cfg.get("fit_3d_area"):
                max_mods_limit = max(1, math.floor(sub_area_limit / mod_area))
                max_dc = max_mods_limit * (float(mod_w) / 1000.0)
                if sub_target_dc > max_dc + 1e-6:
                    fit_capped_any = True
                    warnings.append(
                        f"Subarray {sid}: auto_resize capped target DC from {sub_target_dc:.2f} kWp "
                        f"to {max_dc:.2f} kWp ({max_mods_limit} modules) to fit inside 3D collector area ({sub_area_limit:.2f} m2)."
                    )
                    sub_target_dc = max_dc

            can_split_asym = (
                bool(auto_cfg.get("allow_asymmetric_mppt", True))
                and len(subarrays) == 1
                and not scene_info["shading_active"]
                and not has_transformers
                and orient_by_id[oid]["values"].get("FieldType") != "Dome"
            )
            sized = _run_suggest_sizing_with_fallback(
                store,
                pan_name=comp["target_pan"],
                ond_name=comp["target_ond"],
                target_dc_kw=sub_target_dc,
                auto_cfg=auto_cfg,
                allow_asymmetric=can_split_asym,
                max_modules=max_mods_limit,
            )
            rec = sized["recommended"]
            if rec.get("asymmetric_mppt"):
                split_asym_spec = {"subarray_id": sid, "recommended": rec, "comp": comp, "vals": vals}
            else:
                new_series = int(rec["series_modules"])
                new_strings = int(rec["string_count"])
                new_inv = int(rec["inverter_count"])
                new_mppt = int(rec["inverter_count"]) * int(rec["mppt_per_inverter"])

        new_mods = new_series * new_strings
        mod_area = comp["pan_meta"].get("area_m2")
        mod_w = comp["pan_meta"].get("pnom_w")
        planned_subs.append({
            "id": sid,
            "comment": comp.get("comment") or sub.get("comment") or f"Subarray {sid}",
            "orientation_id": oid,
            "orientation_id_2": int(vals["NoOrientation2"]) if vals.get("NoOrientation2") else None,
            "before": {
                "pan": comp["source_pan"],
                "ond": comp["source_ond"],
                "n_mod_serie": old_series,
                "n_string_ch": old_strings,
                "n_inverter": old_inv,
                "n_inv_mppt": old_mppt,
                "modules": old_series * old_strings,
                "dc_kw": round(src_dc_by_sub[sid], 4),
            },
            **comp,
            "n_mod_serie": new_series,
            "n_string_ch": new_strings,
            "n_inverter": new_inv,
            "n_inv_mppt": new_mppt,
            "pnom_ac_in_mppt": new_pnom_mppt,
            "independent_mppt": bool(vals.get("Flags") and int(vals["Flags"][1:], 16) & 0x0400),
            "modules": new_mods,
            "area_m2": (new_mods * float(mod_area)) if mod_area else None,
            "dc_kw": round(new_mods * float(mod_w) / 1000.0, 4) if mod_w else round(src_dc_by_sub[sid], 4),
        })

    # Smart 3D Shading & pvModuleLayout Guard
    module_geo_changed = any(
        s["target_pan"] != s["source_pan"]
        or s["n_mod_serie"] != s["before"]["n_mod_serie"]
        or s["n_string_ch"] != s["before"]["n_string_ch"]
        for s in planned_subs
    )
    module_count_changed = any(s["modules"] != s["before"]["modules"] for s in planned_subs)

    if scene_info["shading_active"] and scene_info["collector_area_m2"] > 0 and module_geo_changed:
        by_orient_limits = scene_info["collector_area_by_orient_m2"]
        if by_orient_limits:
            for oid, limit_area in by_orient_limits.items():
                subs_for_oid = [s for s in planned_subs if s["orientation_id"] == oid]
                known = [s["area_m2"] for s in subs_for_oid if s["area_m2"] is not None]
                if len(known) == len(subs_for_oid) and sum(known) > limit_area * 1.005:
                    raise ValueError(
                        f"Orientation {oid}: revised PV module area ({sum(known):.2f} m2) exceeds existing 3D shading collector area "
                        f"({limit_area:.2f} m2). Set changes.auto_resize.fit_3d_area=True or reduce counts."
                    )
        else:
            known_areas = [s["area_m2"] for s in planned_subs if s["area_m2"] is not None]
            if len(known_areas) == len(planned_subs):
                total_pv_area = sum(known_areas)
                if total_pv_area > scene_info["collector_area_m2"] * 1.005:
                    raise ValueError(
                        f"Revised PV module area ({total_pv_area:.2f} m2) exceeds existing 3D shading collector area "
                        f"({scene_info['collector_area_m2']:.2f} m2). Set changes.auto_resize.fit_3d_area=True or reduce counts."
                    )

    strip_ml = False
    if scene_info["module_layout_present"] and module_geo_changed:
        if policy == "block":
            raise ValueError(
                "Variant carries pvModuleLayout 3D electrical-shading bindings and PAN/string/module geometry changed. "
                "Keep OND/transformer/cabling/loss-only edits to preserve pvModuleLayout untouched, or set "
                "changes.scene_conflict_policy='strip_module_layout' or 'keep_with_warning'."
            )
        if policy == "strip_module_layout":
            strip_ml = True
            warnings.append("Stripped pvModuleLayout and disabled ShdElec electrical-shading flags after PAN/string geometry repowering.")
        else:
            warnings.append("Retained pvModuleLayout despite PAN/string geometry change (scene_conflict_policy='keep_with_warning'); inspect 3D partition alignment.")

    if scene_info["strict_table_bindings"] and module_count_changed and not strip_ml:
        if policy == "block":
            raise ValueError(
                "Existing 3D Dome / PVCollada table scene tightly binds module count per table. "
                "Preserve module counts (e.g. OND/transformer/loss swap) or set changes.scene_conflict_policy='keep_with_warning'."
            )
        warnings.append("Module count changed on a Dome/PVCollada 3D scene; verify 3D table partition alignment in the PVsyst report.")

    # Guard orientation tilt/azimuth edits against 3D desync
    if any(k in changes for k in ("tilt", "azimuth")):
        if scene_info["shading_active"]:
            raise ValueError("Tilt/azimuth edits are blocked on active 3D shading scenes to prevent table-angle desynchronization")
        if any((o.get("values") or {}).get("FieldType") != "FixedPlane" for o in orientations):
            raise ValueError("Tilt/azimuth edits require FixedPlane orientations")

    total_new_dc = sum(s["dc_kw"] for s in planned_subs)
    return {
        "subarrays": planned_subs,
        "split_asym_spec": split_asym_spec,
        "scene": scene_info,
        "strip_module_layout": strip_ml,
        "module_geometry_changed": module_geo_changed,
        "warnings": warnings,
        "revised_nominal_dc_kw": round(total_new_dc, 4) if total_new_dc > 0 else float(nominal_dc_power_kw),
        "baseline_nominal_dc_kw": round(total_src_dc, 4),
    }


def _walk_nodes(node):
    yield node
    for child in node.children:
        yield from _walk_nodes(child)


def _run_suggest_sizing_with_fallback(
    store, *, pan_name: str, ond_name: str, target_dc_kw: float, auto_cfg: dict, allow_asymmetric: bool,
    max_modules: int | None = None,
) -> dict:
    base_kwargs: dict[str, Any] = dict(
        pan_name=pan_name,
        ond_name=ond_name,
        voltage_standard=auto_cfg.get("voltage_standard", "IEC"),
        min_ambient_c=auto_cfg.get("design_min_temperature_c", -10.0),
        max_operating_c=auto_cfg.get("design_max_operating_temperature_c", 65.0),
    )
    if auto_cfg.get("target_dc_ac_ratio") is not None:
        r = float(auto_cfg["target_dc_ac_ratio"])
        base_kwargs["min_dc_ac_ratio"] = max(0.5, round(r - 0.15, 3))
        base_kwargs["max_dc_ac_ratio"] = min(3.0, round(r + 0.15, 3))
    scales = (1.0, 0.94, 0.88, 0.80) if max_modules is not None else (1.0,)
    last_res = None
    for scale in scales:
        dc_try = max(0.1, target_dc_kw * scale)
        for tol, asym in ((5.0, False), (5.0, allow_asymmetric), (12.0, allow_asymmetric), (20.0, False)):
            if tol == 5.0 and asym and not allow_asymmetric:
                continue
            res = suggest_sizing(store, target_dc_kw=dc_try, capacity_tolerance_pct=tol, allow_asymmetric_mppt=asym, **base_kwargs)
            last_res = res
            if res.get("status") == "ready":
                if max_modules is not None and int(res["recommended"]["module_count"]) > max_modules:
                    continue
                return res
    issues = "; ".join(item.get("message", "") for item in (last_res or {}).get("issues", []))
    cap_note = f" within <= {max_modules} modules" if max_modules is not None else ""
    raise ValueError(f"auto_resize failed for {pan_name} + {ond_name} ({target_dc_kw:.2f} kWp{cap_note}): {issues or 'no feasible sizing'}")


def _extract_existing_node_cables(lines: list[str]) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
    """Extract existing StringNode and InverterNode CableDefinition line snippets by SubArrayId."""
    dc_cables: dict[int, list[str]] = {}
    ac_cables: dict[int, list[str]] = {}
    for root in circuit_nodes(lines):
        stack = [root]
        while stack:
            node = stack.pop()
            if node.kind in ("StringNode", "InverterNode"):
                sid_raw = node.one("SubArrayId")
                if sid_raw and sid_raw.isdigit():
                    sid = int(sid_raw)
                    cable = _extract_cable_def_lines(lines, node)
                    if cable:
                        (dc_cables if node.kind == "StringNode" else ac_cables).setdefault(sid, cable)
            stack.extend(node.children)
    return dc_cables, ac_cables


def _extract_cable_def_lines(lines: list[str], node) -> list[str]:
    in_cable = False
    out: list[str] = []
    for idx in range(node.line, node.end_line - 1):
        stripped = lines[idx].strip()
        if stripped == "Children=Start":
            break
        if stripped == "CableDefinition=Start":
            in_cable = True
        if in_cable:
            out.append(lines[idx])
        if stripped == "CableDefinition=End":
            break
    return out


def _replace_inverter_branches(lines: list[str], sub_plan: list[dict], split_asym_spec: dict | None, eol: str) -> list[str]:
    """Update pvSubArray blocks and rebuild InverterNode subtrees inside InjectionPoint/Transformer parents."""
    dc_cables, ac_cables = _extract_existing_node_cables(lines)
    candidate = list(lines)

    # 1. Update scalar fields inside existing pvSubArray blocks (or split into power-sharing subarrays).
    if split_asym_spec is None:
        blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in candidate))
        sub_blocks = {
            int(b.one("SubArrayId")[1]): b
            for b in blocks
            if b.object_type == "pvSubArray" and "SubArrayId" in b.fields
        }
        plan_by_id = {s["id"]: s for s in sub_plan}
        replacements: list[tuple[int, str]] = []
        for sid, s in plan_by_id.items():
            blk = sub_blocks[sid]
            updates = {
                "PVModule": s["target_pan"],
                "GInverter": s["target_ond"],
                "NModSerie": str(s["n_mod_serie"]),
                "NStringCh": str(s["n_string_ch"]),
                "NInverter": str(s["n_inverter"]),
                "NInvMPPT": str(s["n_inv_mppt"]),
            }
            if s["pnom_ac_in_mppt"] > 0:
                updates["PNomAC_InMPPT"] = f"{s['pnom_ac_in_mppt']:.2f}"
            if "NStrOrient1" in blk.fields:
                if "NStrOrient2" in blk.fields and s.get("orientation_id_2"):
                    o1 = int(blk.one("NStrOrient1")[1])
                    o2 = int(blk.one("NStrOrient2")[1])
                    tot = max(1, o1 + o2)
                    n1 = max(0, min(s["n_string_ch"], round(s["n_string_ch"] * (o1 / tot))))
                    updates["NStrOrient1"] = str(n1)
                    updates["NStrOrient2"] = str(s["n_string_ch"] - n1)
                else:
                    updates["NStrOrient1"] = str(s["n_string_ch"])
            for field, val in updates.items():
                if field in blk.fields:
                    idx = blk.one(field)[0]
                    replacements.append((idx, replace_value(candidate[idx], val)))
        for idx, new_line in replacements:
            candidate[idx] = new_line

    # 2. Rebuild each InverterNode whose SubArrayId was resized or had component/name updates.
    changed_sids = {
        s["id"] for s in sub_plan
        if (
            s["n_mod_serie"] != s["before"]["n_mod_serie"]
            or s["n_string_ch"] != s["before"]["n_string_ch"]
            or s["n_inverter"] != s["before"]["n_inverter"]
            or s["n_inv_mppt"] != s["before"]["n_inv_mppt"]
        )
    }
    if not changed_sids and split_asym_spec is None:
        return candidate

    plan_by_id = {s["id"]: s for s in sub_plan}
    if split_asym_spec is not None:
        # Handle 1->N power-sharing split cleanly by delegating circuit/subarray block synthesis.
        return _apply_asym_split_to_lines(candidate, split_asym_spec, eol)

    # Replace matching top-level InverterNode blocks inside their parent Children container.
    roots = circuit_nodes(candidate)
    edits: list[tuple[int, int, list[str]]] = []

    def walk(node):
        if node.kind == "InverterNode":
            sid_raw = node.one("SubArrayId")
            if sid_raw and sid_raw.isdigit() and int(sid_raw) in changed_sids:
                s = plan_by_id[int(sid_raw)]
                node_indent = re.match(r"[ \t]*", candidate[node.line - 1]).group(0)
                rendered = _render_inverter_node(
                    s, indent=node_indent, eol=eol,
                    ac_cable=ac_cables.get(s["id"]),
                    dc_cable=dc_cables.get(s["id"]),
                )
                edits.append((node.line - 1, node.end_line, rendered))
                return
        for child in node.children:
            walk(child)

    for root in roots:
        walk(root)
    for start, end, rep in sorted(edits, key=lambda item: item[0], reverse=True):
        candidate[start:end] = rep
    return candidate


def _render_inverter_node(s: dict, *, indent: str, eol: str, ac_cable: list[str] | None, dc_cable: list[str] | None) -> list[str]:
    sid = s["id"]
    cmt = s["comment"]
    c1, c2, c3, c4 = indent + "  ", indent + "    ", indent + "      ", indent + "        "
    out = [
        f"{indent}InverterNode Start;{eol}",
        f"{c1}NElements={s['n_inverter']}{eol}",
        *(ac_cable or []),
        f"{c1}SubArrayId={sid}{eol}",
        f"{c1}SubArrayName={cmt}{eol}",
        f"{c1}Children=Start{eol}",
    ]
    if s["independent_mppt"]:
        if s["n_inv_mppt"] % s["n_inverter"] != 0 or s["n_string_ch"] % s["n_inv_mppt"] != 0:
            raise ValueError(
                f"Subarray {sid}: NInvMPPT ({s['n_inv_mppt']}) must divide NStringCh ({s['n_string_ch']}) "
                f"and be divisible by NInverter ({s['n_inverter']}) for independent MPPT circuit wiring"
            )
        m_cnt = s["n_inv_mppt"] // s["n_inverter"]
        str_cnt = s["n_string_ch"] // s["n_inv_mppt"]
        out.extend([
            f"{c2}MPPTNode Start;{eol}",
            f"{c3}NElements={m_cnt}{eol}",
            f"{c3}SubArrayId={sid}{eol}",
            f"{c3}SubArrayName={cmt}{eol}",
            f"{c3}Children=Start{eol}",
            *_render_string_node(str_cnt, sid, cmt, indent=c4, eol=eol, dc_cable=dc_cable),
            f"{c3}Children=End{eol}",
            f"{c2}MPPTNode End;{eol}",
        ])
    else:
        if s["n_string_ch"] % s["n_inverter"] != 0:
            raise ValueError(f"Subarray {sid}: NStringCh ({s['n_string_ch']}) must be divisible by NInverter ({s['n_inverter']})")
        out.extend(_render_string_node(s["n_string_ch"] // s["n_inverter"], sid, cmt, indent=c2, eol=eol, dc_cable=dc_cable))
    out.extend([f"{c1}Children=End{eol}", f"{indent}InverterNode End;{eol}"])
    return out


def _render_string_node(cnt: int, sid: int, cmt: str, *, indent: str, eol: str, dc_cable: list[str] | None) -> list[str]:
    ci = indent + "  "
    return [
        f"{indent}StringNode Start;{eol}",
        f"{ci}NElements={cnt}{eol}",
        *(dc_cable or []),
        f"{ci}SubArrayId={sid}{eol}",
        f"{ci}SubArrayName={cmt}{eol}",
        f"{indent}StringNode End;{eol}",
    ]


def _apply_asym_split_to_lines(lines: list[str], split_spec: dict, eol: str) -> list[str]:
    """Replace single subarray + InverterNode with power-sharing asymmetric MPPT subarrays."""
    from pvsyst_auto.project.synthesize import synthesize_circuit_and_subarrays

    rec = split_spec["recommended"]
    comp = split_spec["comp"]
    orig_vals = split_spec["vals"]
    allocs = rec["subarray_allocations"]
    inv_cnt = int(rec["inverter_count"])
    oid = int(orig_vals["NoOrientation"])
    pnom_mppt = round(float(comp["ond_meta"].get("pnom_ac_kw") or 0.0) / max(1, comp["ond_meta"].get("nb_mppt") or 1), 3) or float(orig_vals.get("PNomAC_InMPPT") or 1.0)
    synth_subs = [
        {
            "subarray_id": idx + 1,
            "orientation_id": oid,
            "comment": f"PV Array Part {idx + 1}",
            "pan_name": comp["target_pan"],
            "ond_name": comp["target_ond"],
            "n_mod_serie": int(rec["series_modules"]),
            "n_string_ch": int(alloc["mppt_count"]) * int(alloc["strings_per_mppt"]) * inv_cnt,
            "n_inverter": inv_cnt,
            "n_inv_mppt": int(alloc["mppt_count"]) * inv_cnt,
            "independent_mppt": True,
            "power_sharing_inverter_id": 1,
            "pnom_ac_in_mppt": pnom_mppt,
        }
        for idx, alloc in enumerate(allocs)
    ]
    circ_lines, sub_lines, _ = synthesize_circuit_and_subarrays(subarrays=synth_subs, default_pan=comp["target_pan"], default_ond=comp["target_ond"])
    circ_start = next(i for i, ln in enumerate(lines) if ln.strip() == "PVObject_SystemCircuit=pvCircuit")
    circ_end = next(i for i in range(circ_start, len(lines)) if lines[i].strip() == "End of PVObject pvCircuit")
    sub_start = next(i for i, ln in enumerate(lines) if ln.strip() == "SubArrays=Start")
    sub_end = next(i for i in range(sub_start, len(lines)) if lines[i].strip() == "EndTags")
    cand = list(lines)
    cand[sub_start:sub_end + 1] = [ln + eol for ln in sub_lines]
    cand[circ_start:circ_end + 1] = [ln + eol for ln in circ_lines]
    return cand


def _apply_dc_cabling_multi(lines: list[str], store, dc_cfg: dict, warnings: list[str]) -> list[str]:
    mode = dc_cfg["mode"]
    value = _number(dc_cfg["value"])
    if mode == "percent" and (value != value.quantize(Decimal("0.01")) or value >= 99):
        raise ValueError("DC loss percent must be in [0, 99) with at most 0.01 precision")
    if mode == "resistance" and value != value.quantize(Decimal("0.001")):
        raise ValueError("DC resistance (mOhm) supports at most 0.001 precision")

    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    main = next(b for b in blocks if b.object_type == "pvMainArray")
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    eol = "\r\n" if cand and cand[0].endswith("\r\n") else "\n"

    sub_res: dict[int, tuple[str, str, str]] = {}
    for sub in subs:
        sid = int(sub.one("SubArrayId")[1])
        n_mod = int(sub.one("NModSerie")[1])
        n_str = int(sub.one("NStringCh")[1])
        pan_name = sub.one("PVModule")[1]
        pan_info = _resolve_pan_stc(store.components, pan_name)
        if pan_info is not None:
            r_stc = (n_mod * pan_info["vmp_stc"] / (n_str * pan_info["imp_stc"])) * 1000.0
            if mode == "percent":
                res_d = Decimal("0") if value == 0 else Decimal(f"{(float(value) / 100.0) * r_stc:.12g}")
                pct_d = value.quantize(Decimal("0.01"))
            else:
                res_d = value
                pct_d = Decimal(f"{(float(value) / r_stc) * 100.0:.2f}")
                if pct_d >= 99:
                    raise ValueError(f"Resistance {value} mOhm corresponds to {pct_d:.2f}% STC loss (>=99%)")
        else:
            if mode == "percent":
                raise ValueError(f"Module {pan_name!r} lacks readable text .PAN parameters; use dc_cabling.mode='resistance'")
            res_d, pct_d = value, Decimal("0.00")
            warnings.append(f"Subarray {sid}: module {pan_name!r} has no readable text .PAN; RSCablagePC stored as 0.00.")
        sub_res[sid] = (_format_res(res_d), f"{res_d:.3f}", f"{pct_d:.2f}")

    main_flags = int(main.one("Flags")[1][1:], 16) | 0x01800000
    edits: list[tuple[int, int, list[str]]] = [
        (main.one("Flags")[0], main.one("Flags")[0] + 1, [replace_value(cand[main.one("Flags")[0]], f"${main_flags:08X}")])
    ]
    for sub in subs:
        sid = int(sub.one("SubArrayId")[1])
        _, ch_str, pc_str = sub_res[sid]
        sf = int(sub.one("Flags")[1][1:], 16)
        sf = (sf | 0x01800005) if mode == "percent" else ((sf | 0x01800000) & ~0x00000005)
        for idx, val in (
            (sub.one("Flags")[0], f"${sf:08X}"),
            (sub.one("RSCablageCh")[0], ch_str),
            (sub.one("RSCablagePC")[0], pc_str),
        ):
            edits.append((idx, idx + 1, [replace_value(cand[idx], val)]))

    for root in circuit_nodes(cand):
        stack = [root]
        while stack:
            node = stack.pop()
            if node.kind == "StringNode":
                sid = int(node.one("SubArrayId") or "1")
                res_str = sub_res.get(sid, next(iter(sub_res.values())))[0]
                res_line = next(
                    (i for i in range(node.line, node.end_line - 1) if cand[i].strip().startswith("Resistance=")),
                    None,
                )
                if res_line is not None:
                    edits.append((res_line, res_line + 1, [replace_value(cand[res_line], f"{res_str} m\u03a9")]))
                else:
                    anchor = node.field_lines["SubArrayId"][0] if "SubArrayId" in node.field_lines else node.line
                    ind = re.match(r"[ \t]*", cand[anchor]).group(0)
                    edits.append((anchor, anchor, [
                        f"{ind}CableDefinition=Start{eol}",
                        f"{ind}    Resistance={res_str} m\u03a9{eol}",
                        f"{ind}CableDefinition=End{eol}",
                    ]))
            stack.extend(node.children)

    for start, end, rep in sorted(edits, key=lambda item: item[0], reverse=True):
        cand[start:end] = rep
    return cand


def _apply_ac_cabling_multi(lines: list[str], ac_cfg: dict) -> list[str]:
    length = _ac_length(ac_cfg["length_m"])
    metal = ac_cfg.get("metal") or "Copper"
    section = ac_cfg.get("section") or "ISO60228_10"
    if metal not in AC_METALS or section not in AC_SECTIONS:
        raise ValueError("Invalid AC cabling metal or ISO60228 section")

    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    main = next(b for b in blocks if b.object_type == "pvMainArray")
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    eol = "\r\n" if cand and cand[0].endswith("\r\n") else "\n"
    main_flags = int(main.one("Flags")[1][1:], 16) | AC_FLAG
    edits: list[tuple[int, int, list[str]]] = [
        (main.one("Flags")[0], main.one("Flags")[0] + 1, [replace_value(cand[main.one("Flags")[0]], f"${main_flags:08X}")])
    ]
    if "ACWireMetal" in main.fields:
        idx = main.one("ACWireMetal")[0]
        edits.append((idx, idx + 1, [replace_value(cand[idx], metal)]))
    else:
        anchor_key = next((k for k in ("UFAverEffic", "MVNbTransfos", "Flags2", "Flags") if k in main.fields), "Flags")
        idx = main.one(anchor_key)[0] + 1
        ind = re.match(r"\s*", cand[idx - 1]).group(0)
        edits.append((idx, idx, [f"{ind}{k}={v}{eol}" for k, v in (("ACWireNoSect", "0"), ("ACWireLength", "0.0"), ("ACWireMetal", metal))]))
    for sub in subs:
        if "ACWireLength" in sub.fields:
            idx = sub.one("ACWireLength")[0]
            edits.append((idx, idx + 1, [replace_value(cand[idx], f"{length:.1f}")]))

    for root in circuit_nodes(cand):
        stack = [root]
        while stack:
            node = stack.pop()
            if node.kind == "InverterNode":
                anchor = (
                    node.field_lines["NElements"][0]
                    if "NElements" in node.field_lines
                    else node.line
                )
                ind = re.match(r"[ \t]*", cand[anchor]).group(0)
                rep = [ind + ln + eol for ln in (
                    "CableDefinition=Start",
                    "    CustomResistance=False",
                    f"    Length={format(length.normalize(), 'f')} m",
                    "    CableType=Start",
                    f"        Material={metal}",
                    f"        StdCrossSect={section}",
                    "    CableType=End",
                    "CableDefinition=End",
                )]
                cab_start = next((i for i in range(node.line, node.end_line - 1) if cand[i].strip() == "Children=Start"), node.end_line - 1)
                c_open = next((i for i in range(node.line, cab_start) if cand[i].strip() == "CableDefinition=Start"), None)
                c_close = next((i for i in range(c_open + 1, cab_start) if cand[i].strip() == "CableDefinition=End"), None) if c_open is not None else None
                start, end = (c_open, c_close + 1) if (c_open is not None and c_close is not None) else (anchor + 1, anchor + 1)
                edits.append((start, end, rep))
            stack.extend(node.children)

    for start, end, rep in sorted(edits, key=lambda item: item[0], reverse=True):
        cand[start:end] = rep
    return cand


def _apply_losses_multi(lines: list[str], losses: dict) -> list[str]:
    if not isinstance(losses, dict) or set(losses) - LOSS_FIELDS:
        raise ValueError("Unsupported losses field; allowed: LIDLoss, PMismMPP, ModuleQualityLoss, UFactor, ageing")
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    main = next(b for b in blocks if b.object_type == "pvMainArray")
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    if "UFactor" in losses:
        uval = float(losses["UFactor"])
        if not math.isfinite(uval) or not 5.0 <= uval <= 60.0:
            raise ValueError("UFactor must be within 5.0..60.0 W/m2K")
        if "UFactor" in main.fields:
            idx = main.one("UFactor")[0]
            cand[idx] = replace_value(cand[idx], f"{uval:.3f}")
    if "LIDLoss" in losses:
        lid = float(losses["LIDLoss"])
        if not math.isfinite(lid) or not 0.0 <= lid <= 20.0:
            raise ValueError("LIDLoss must be within 0.0..20.0%")
    if "PMismMPP" in losses:
        pmism = float(losses["PMismMPP"])
        if not math.isfinite(pmism) or not 0.0 <= pmism <= 20.0:
            raise ValueError("PMismMPP must be within 0.0..20.0%")
    if "ModuleQualityLoss" in losses:
        mql = float(losses["ModuleQualityLoss"])
        if not math.isfinite(mql) or not -10.0 <= mql <= 20.0:
            raise ValueError("ModuleQualityLoss must be within -10.0..20.0%")
    for sub in subs:
        sf = int(sub.one("Flags")[1][1:], 16)
        if "LIDLoss" in losses and "LIDLoss" in sub.fields:
            idx = sub.one("LIDLoss")[0]
            cand[idx] = replace_value(cand[idx], f"{float(losses['LIDLoss']):.3f}")
        if "PMismMPP" in losses:
            sf &= ~0x00040000
            if "PMismMPP" in sub.fields:
                idx = sub.one("PMismMPP")[0]
                cand[idx] = replace_value(cand[idx], f"{float(losses['PMismMPP']):.3f}")
        if "ModuleQualityLoss" in losses:
            sf &= ~0x00100000
            val = f"{float(losses['ModuleQualityLoss']):.3f}"
            for key in ("PQualityModU", "PQualityModI", "PQualityModP"):
                if key in sub.fields:
                    idx = sub.one(key)[0]
                    cand[idx] = replace_value(cand[idx], val)
        idx_f = sub.one("Flags")[0]
        cand[idx_f] = replace_value(cand[idx_f], f"${sf:08X}")
    return cand


def _apply_ageing(lines: list[str], age_cfg: dict) -> list[str]:
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    main = next(b for b in blocks if b.object_type == "pvMainArray")
    bounds = (main.line - 1, main.end_line - 1)
    if age_cfg.get("enabled", True):
        spec = {k: v for k, v in age_cfg.items() if k != "enabled"}
        spec.setdefault("simulation_year", 1)
        spec.setdefault("annual_module_degradation_percent", 0.4)
        replace_ageing_model(cand, bounds, spec)
    else:
        replace_ageing_enabled(cand, bounds, False)
    return cand


def _apply_bifacial(lines: list[str], bif_cfg: dict) -> list[str]:
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    orients = [b for b in blocks if b.object_type == "pvOrient"]
    if not orients:
        raise ValueError("Bifacial editing requires pvOrient blocks (unsupported on pvDomeOrient)")
    # Process bottom-to-top so line insertions preserve earlier bounds.
    for ori in reversed(orients):
        replace_bifacial(cand, (ori.line - 1, ori.end_line - 1), bif_cfg)
    return cand


def _apply_orientation_or_tracking(lines: list[str], changes: dict) -> list[str]:
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    orients = [b for b in blocks if b.object_type == "pvOrient"]
    if "tilt" in changes or "azimuth" in changes:
        for ori in orients:
            if "tilt" in changes and "FieldTilt" in ori.fields:
                idx = ori.one("FieldTilt")[0]
                cand[idx] = replace_value(cand[idx], f"{float(changes['tilt']):.3f}")
            if "azimuth" in changes and "FieldAzim" in ori.fields:
                idx = ori.one("FieldAzim")[0]
                cand[idx] = replace_value(cand[idx], f"{float(changes['azimuth']):.3f}")
    if "tracking" in changes:
        trk = changes["tracking"]
        applied = False
        for ori in orients:
            ft = ori.one("FieldType")[1]
            if ft in TRACKING_WRITABLE:
                vals = tracking_values(trk, ft, ori)
                for field, rendered in vals.items():
                    idx = ori.one(field)[0]
                    cand[idx] = replace_value(cand[idx], rendered)
                applied = True
        if not applied:
            raise ValueError("Tracking updates require a tracked orientation (e.g. UnlimTracking, TrackHorizNSAxis)")
    return cand


def _strip_module_layout_and_shdelec(lines: list[str]) -> list[str]:
    cand = list(lines)
    start = next((i for i, ln in enumerate(cand) if ln.strip() == "PVObject_ModuleLayout=pvModuleLayout"), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(cand)) if cand[i].strip() == "End of PVObject pvModuleLayout"), None)
        if end is None:
            raise ValueError("Unclosed PVObject_ModuleLayout block")
        del cand[start:end + 1]
    for blk_type in ("pvVCalcul", "pvShading"):
        blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
        for blk in blocks:
            if blk.object_type == blk_type and "Flags" in blk.fields:
                idx, raw = blk.one("Flags")
                if re.fullmatch(r"\$[0-9a-fA-F]{1,8}", raw):
                    cleaned = int(raw[1:], 16) & ~SHADING_ELEC_FLAG_MASK
                    cand[idx] = replace_value(cand[idx], f"${cleaned:08X}")
    return cand


def apply_repower_to_variant_lines(store, lines: list[str], changes: dict, plan: dict) -> tuple[list[str], list[str]]:
    """Apply all planned brownfield repower edits onto cloned .VC0 lines and verify integrity."""
    cand = list(lines)
    eol = "\r\n" if cand and cand[0].endswith("\r\n") else "\n"
    extra_warnings = list(plan.get("warnings") or [])

    if "components" in changes or "subarray_sizing" in changes or "auto_resize" in changes:
        cand = _replace_inverter_branches(cand, plan["subarrays"], plan.get("split_asym_spec"), eol)
    if "dc_cabling" in changes:
        cand = _apply_dc_cabling_multi(cand, store, changes["dc_cabling"], extra_warnings)
    if "ac_cabling" in changes:
        cand = _apply_ac_cabling_multi(cand, changes["ac_cabling"])
    if "transformers" in changes:
        tr_spec = changes["transformers"]
        if tr_spec == "remove":
            cand, tr_meta = apply_transformers_to_variant_lines(
                cand, remove_transformers=True, default_ref_power_kw=plan["revised_nominal_dc_kw"], components=store.components
            )
        else:
            cand, tr_meta = apply_transformers_to_variant_lines(
                cand, mv=tr_spec.get("mv"), hv=tr_spec.get("hv"),
                default_ref_power_kw=plan["revised_nominal_dc_kw"], components=store.components,
            )
        extra_warnings.extend(tr_meta.get("warnings") or [])
    if "losses" in changes:
        if "ageing" in changes and isinstance(changes["losses"], dict) and changes["losses"].get("ageing") is not None:
            raise ValueError("Specify ageing in either changes.ageing or changes.losses.ageing, not both")
        cand = _apply_losses_multi(cand, changes["losses"])
        if changes["losses"].get("ageing") is not None:
            cand = _apply_ageing(cand, changes["losses"]["ageing"])
    if "ageing" in changes:
        cand = _apply_ageing(cand, changes["ageing"])
    if "bifacial" in changes:
        cand = _apply_bifacial(cand, changes["bifacial"])
    if any(k in changes for k in ("tilt", "azimuth", "tracking")):
        cand = _apply_orientation_or_tracking(cand, changes)
    if plan.get("strip_module_layout"):
        cand = _strip_module_layout_and_shdelec(cand)

    cand, _ = strip_result_cache(cand)
    validation = validate_structure_lines(store, cand)
    if validation.get("valid") is not True:
        issues = "; ".join(validation.get("issues") or ["unknown structural error"])
        raise ValueError("Revised brownfield variant failed native structure check: " + issues)
    return cand, extra_warnings


def build_baseline_comparison(
    cli, store, *, source_project: str, source_variant: str, new_project: str, new_variant: str,
    year: int, site_name: str, meteo_name: str, baseline_dc_kw: float, revised_dc_kw: float,
    revised_metrics: dict, baseline_csv_name: str | None = None, economics: dict | None = None,
    variables: list[str] | None = None,
) -> dict[str, Any]:
    """Compare baseline annual yield (existing CSV or simulated source inside new_project) vs revised."""
    if baseline_csv_name:
        safe_filename(baseline_csv_name, ".csv")
        base_csv = workspace_file(store.workspace, "Results", baseline_csv_name, ".csv")
        if not base_csv.is_file():
            raise FileNotFoundError(f"Baseline CSV not found in Results: {baseline_csv_name}")
        verify_native_csv_context(
            base_csv,
            {"Project": source_project, "Simulation variant": Path(source_project).stem + "." + source_variant,
             "Geographical Site": site_name, "Weather data": meteo_name},
            mismatch_message="baseline_csv_name does not match source project/variant/site/weather",
        )
        base_metrics = annual_summary(base_csv, year, baseline_dc_kw)
        base_source = {"mode": "existing_csv", "csv": str(base_csv)}
    else:
        stem = Path(new_project).stem
        base_sfi = workspace_file(store.workspace, "Models", f"{stem}_baseline_{year}.SFI", ".SFI")
        base_csv = workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.csv", ".csv")
        base_pdf = workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.pdf", ".pdf")
        if any(p.exists() for p in (base_sfi, base_csv, base_pdf)):
            raise FileExistsError("Baseline comparison artifact already exists; choose a new project name")
        build_sfi(base_sfi, list(variables or VAR_GROUPS["all_common"]))
        cli.run_simulation(
            new_project, source_variant, sfi=base_sfi, out_csv=base_csv, report_pdf=base_pdf,
            site=workspace_file(store.workspace, "Sites", site_name, ".SIT"),
            met=workspace_file(store.workspace, "Meteo", meteo_name, ".MET"),
            time_step="hour", start_date=f"{year}.01.01", end_date=f"{year}.12.31", report_language="en", log_level=3,
        )
        verify_native_csv_context(
            base_csv,
            {"Project": new_project, "Simulation variant": stem + "." + source_variant,
             "Geographical Site": site_name, "Weather data": meteo_name},
            mismatch_message="Baseline simulation output context mismatch",
        )
        verify_pdf_header(base_pdf)
        base_metrics = annual_summary(base_csv, year, baseline_dc_kw)
        base_source = {"mode": "simulated_in_isolated_project", "csv": str(base_csv), "pdf": str(base_pdf)}

    b_grid = float(base_metrics["grid_energy_kwh"])
    r_grid = float(revised_metrics["grid_energy_kwh"])
    b_arr = float(base_metrics.get("array_energy_kwh") or 0.0)
    r_arr = float(revised_metrics.get("array_energy_kwh") or 0.0)
    b_sy = b_grid / baseline_dc_kw if baseline_dc_kw > 0 else 0.0
    r_sy = r_grid / revised_dc_kw if revised_dc_kw > 0 else 0.0
    b_clip = float(base_metrics.get("clipping_loss_kwh") or 0.0)
    r_clip = float(revised_metrics.get("clipping_loss_kwh") or 0.0)
    b_pr = float(base_metrics.get("pr_percent") or 0.0)
    r_pr = float(revised_metrics.get("pr_percent") or 0.0)

    comp: dict[str, Any] = {
        "source": base_source,
        "baseline": {
            "project": source_project,
            "variant": source_variant,
            "installed_dc_kw": round(baseline_dc_kw, 4),
            "specific_yield_kwh_per_kwp": round(b_sy, 2),
            "metrics": base_metrics,
        },
        "revised": {
            "project": new_project,
            "variant": new_variant,
            "installed_dc_kw": round(revised_dc_kw, 4),
            "specific_yield_kwh_per_kwp": round(r_sy, 2),
            "metrics": revised_metrics,
        },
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

    if economics is not None:
        fin = dict(economics["financial"])
        if economics.get("capex_per_kw_dc") is not None and "capex_per_kw_dc" not in fin:
            fin["capex_per_kw_dc"] = economics["capex_per_kw_dc"]
        base_capex = float(economics.get("baseline_remaining_capex", 0.0))
        if economics.get("repower_capex_total") is not None:
            rev_capex = float(economics["repower_capex_total"])
        elif fin.get("capex_per_kw_dc") is not None:
            rev_capex = float(fin["capex_per_kw_dc"]) * revised_dc_kw
        else:
            raise ValueError("economics requires repower_capex_total or capex_per_kw_dc for revised scenario")

        b_sc: dict[str, Any] = {"label": "Baseline", "csv_name": base_csv.name, "installed_dc_kw": baseline_dc_kw, "capex_total": base_capex}
        if economics.get("baseline_annual_opex") is not None:
            b_sc["annual_opex"] = economics["baseline_annual_opex"]
        revised_csv_path = revised_metrics.get("csv_path")
        r_sc: dict[str, Any] = (
            {"label": "Revised", "csv_path": Path(revised_csv_path), "installed_dc_kw": revised_dc_kw, "capex_total": rev_capex}
            if revised_csv_path
            else {"label": "Revised", "annual_yield_kwh": r_grid, "installed_dc_kw": revised_dc_kw, "capex_total": rev_capex}
        )
        if economics.get("revised_annual_opex") is not None:
            r_sc["annual_opex"] = economics["revised_annual_opex"]

        econ = evaluate_economics(
            workspace=store.workspace,
            scenarios=[b_sc, r_sc],
            financial=fin,
            tariff=economics.get("tariff"),
        )
        by_lbl = {s["label"]: s for s in econ["scenarios"]}
        b_npv = float(by_lbl["Baseline"]["financials"]["npv"])
        r_npv = float(by_lbl["Revised"]["financials"]["npv"])
        inc_capex = rev_capex - base_capex
        inc_y1_benefit = float(by_lbl["Revised"]["financials"]["year1_net_benefit"]) - float(by_lbl["Baseline"]["financials"]["year1_net_benefit"])
        comp["economics_comparison"] = {
            **econ,
            "incremental": {
                "incremental_capex": round(inc_capex, 2),
                "annual_yield_gain_kwh": round(r_grid - b_grid, 2),
                "year1_incremental_net_benefit": round(inc_y1_benefit, 2),
                "incremental_npv": round(r_npv - b_npv, 2),
                "simple_payback_on_incremental_capex_years": (
                    round(inc_capex / inc_y1_benefit, 2) if (inc_capex > 0 and inc_y1_benefit > 0) else None
                ),
            },
        }
    return comp


def execute_repower_revision(
    cli, store, *, source_project: str, source_variant: str, new_project: str, new_variant: str,
    objective: str, year: int, nominal_dc_power_kw: float, power_source: str, changes: dict,
    declarations: dict | None = None, report_pages: list[str] | None = None, dry_run: bool = True,
    compare_with_baseline: bool = False, baseline_csv_name: str | None = None, economics: dict | None = None,
) -> dict[str, Any]:
    """Preflight, apply, simulate, and optionally A/B compare a brownfield repowering revision."""
    record: dict[str, Any] = {
        "schema_version": 1,
        "operation": "engineering_revision",
        "scope": "brownfield_repowering",
        "dry_run": dry_run,
        "status": "blocked",
        "stage": "preflight",
        "native_consumption_verified": False,
        "issues": [],
        "warnings": [],
        "changes": [],
    }
    with store.lock:
        try:
            if type(dry_run) is not bool:
                raise ValueError("Use a strict dry_run boolean")
            if type(compare_with_baseline) is not bool:
                raise ValueError("compare_with_baseline must be a strict boolean")
            if not isinstance(objective, str) or not objective.strip():
                raise ValueError("Declare the engineering objective")
            if not isinstance(power_source, str) or not power_source.strip():
                raise ValueError("Declare the source of the nominal DC power")
            if type(year) is not int or not 1969 <= year <= 2068:
                raise ValueError("Annual year must be an integer in 1969..2068")
            if type(nominal_dc_power_kw) not in (int, float) or not math.isfinite(nominal_dc_power_kw) or nominal_dc_power_kw <= 0:
                raise ValueError("Declare a positive finite nominal DC power in kWp")
            if report_pages is not None:
                validate_report_pages(report_pages)

            original = store.inspect_project(source_project)
            if source_variant not in original["variants"]:
                raise ValueError("Source variant is missing")
            if new_variant in original["variants"]:
                raise ValueError("Choose a new variant absent from the source project")
            if any(store._belongs_to_project(p, new_project) for p in store._root().iterdir()):
                raise FileExistsError("Choose a new isolated project name")

            source_handoff = build_project_handoff(store, project=source_project, variant=source_variant, declarations=declarations)
            if source_handoff["status"] == "blocked":
                raise ValueError("Source handoff is blocked: " + str(source_handoff["issues"]))

            parameters = store.inspect_parameters(source_project, source_variant)
            structure = store.validate_structure(source_project, source_variant)
            if structure["valid"] is not True or structure["system_type"] != "Grid":
                raise ValueError("Brownfield repowering requires a valid Grid project variant")
            data = store._read(store._path(source_project, source_variant))
            _, lines = store._text(data)
            blocks = objects("".join(lines))
            if any(b.object_type == "pvGridStorage" for b in blocks):
                raise ValueError("Brownfield repowering currently excludes pvGridStorage variants; use storage updates instead")
            root = next(b for b in blocks if not b.path)
            if root.one("PRCorrTemp")[1] != "False":
                raise ValueError("Standard annual grid PR requires PRCorrTemp=False")

            plan = _plan_repower(store, lines, parameters, changes, float(nominal_dc_power_kw))
            record["warnings"].extend(plan["warnings"])
            for s in plan["subarrays"]:
                b = s["before"]
                for fld, bk, ak in (
                    ("PVModule", b["pan"], s["target_pan"]),
                    ("GInverter", b["ond"], s["target_ond"]),
                    ("NModSerie", b["n_mod_serie"], s["n_mod_serie"]),
                    ("NStringCh", b["n_string_ch"], s["n_string_ch"]),
                    ("NInverter", b["n_inverter"], s["n_inverter"]),
                ):
                    if bk != ak:
                        record["changes"].append({"field": f"subarrays.{s['id']}.{fld}", "before": bk, "after": ak})
            for k in sorted(set(changes) - {"components", "subarray_sizing", "auto_resize", "scene_conflict_policy"}):
                record["changes"].append({"field": k, "before": "source", "after": changes[k]})

            assets, db_refs = _collect_source_assets(store, original, source_project, source_variant, plan["subarrays"])
            calendar = inspect_met_calendar(_asset_path(store, "Meteo", assets["meteo"]["name"], "workspace"), year)
            if calendar["issues"]:
                raise ValueError("Weather calendar: " + "; ".join(calendar["issues"]))
            record["warnings"].extend(calendar["warnings"])
            record["input_assets"] = assets
            record["database_references"] = db_refs

            prefix = f"{Path(new_project).stem}_engineering_{year}"
            paths = {
                kind: workspace_file(store.workspace, folder, prefix + extension, extension)
                for kind, folder, extension in (("manifest", "Results", ".json"), ("csv", "Results", ".csv"),
                                                ("pdf", "Results", ".pdf"), ("sfi", "Models", ".SFI"))
            }
            if any(p.exists() for p in paths.values()):
                raise FileExistsError("An engineering output already exists; choose a new project name")
            for opt in ("input-sfi-file", "start-date", "end-date", "time-step", "site", "input-met-file"):
                cli._require("run-simulation", opt)
            license_state = cli.license_info()
            if license_state.get("status") == "TRIAL" and license_state.get("remaining_executions") == 0:
                raise ValueError("PVsystCLI reports no remaining trial executions")
            version = cli.version()
            if baseline_csv_name:
                safe_filename(baseline_csv_name, ".csv")
                base_csv = workspace_file(store.workspace, "Results", baseline_csv_name, ".csv")
                if not base_csv.is_file():
                    raise FileNotFoundError(f"Baseline CSV not found in Results: {baseline_csv_name}")
            elif compare_with_baseline:
                stem = Path(new_project).stem
                base_artifacts = (
                    workspace_file(store.workspace, "Models", f"{stem}_baseline_{year}.SFI", ".SFI"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.csv", ".csv"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.pdf", ".pdf"),
                )
                if any(p.exists() for p in base_artifacts):
                    raise FileExistsError("Baseline comparison artifact already exists; choose a new project name")

            record.update(
                status="ready",
                source_project=source_project,
                source_variant=source_variant,
                working_project=new_project,
                working_variant=new_variant,
                year=year,
                objective=objective,
                nominal_dc_power_kw=plan["revised_nominal_dc_kw"],
                baseline_nominal_dc_kw=plan["baseline_nominal_dc_kw"],
                power_source=power_source,
                requested_changes=changes,
                repower_plan=plan,
                source_handoff=source_handoff,
                source_files=original["files"],
                artifacts={kind: str(p) for kind, p in paths.items()},
                cli_version=version,
                license=license_state,
                report_pages=report_pages,
            )
            if db_refs:
                record["warnings"].append("Inherited native database model contents are uninspected.")
        except (ValueError, OSError, KeyError, TypeError, PVsystError, subprocess.TimeoutExpired) as exc:
            record["issues"].append(str(exc))
            return record

        if dry_run:
            return record

        def save(stage=None, first=False):
            if stage:
                record.update(status="running", stage=stage)
            write_json(paths["manifest"], record, first=first)

        manifest_owned = False
        try:
            from pvsyst_auto.workflows.revision import _check_assets

            save("clone", first=True)
            manifest_owned = True
            if store.inspect_project(source_project)["files"] != original["files"]:
                raise ValueError("Source changed after preflight")
            _check_assets(store, record)
            store.clone_project(source_project, new_project)
            save("revision")
            cloned = store.clone(new_project, source_variant, new_variant)
            target_vc = store._path(new_project, new_variant)
            raw_vc = store._read(target_vc)
            _, vc_lines = store._text(raw_vc)
            updated_lines, mut_warnings = apply_repower_to_variant_lines(store, vc_lines, changes, plan)
            for w in mut_warnings:
                if w not in record["warnings"]:
                    record["warnings"].append(w)
            out_text = "".join(updated_lines).lstrip("\ufeff")
            prefix = b"\xef\xbb\xbf" if (raw_vc.startswith(b"\xef\xbb\xbf") or not out_text.isascii()) else b""
            target_vc.write_bytes(prefix + out_text.encode("utf-8"))
            record["revision"] = {**cloned, "sha256": fingerprint(target_vc)}
            record["working_files"] = store.inspect_project(new_project)["files"]
            record["input_handoff"] = build_project_handoff(store, project=new_project, variant=new_variant, declarations=declarations)
            if record["input_handoff"]["status"] == "blocked":
                raise ValueError("Revised input handoff is blocked: " + str(record["input_handoff"]["issues"]))

            save("simulation")
            _check_assets(store, record)
            variables = list(VAR_GROUPS["all_common"])
            if any(o["values"].get("FieldType") not in ("FixedPlane", None) for o in parameters["orientations"]) or plan["scene"]["shading_active"]:
                if "viGlobShd" not in variables:
                    variables.append("viGlobShd")
            build_sfi(paths["sfi"], variables)
            site_path = _asset_path(store, "Sites", assets["site"]["name"], "workspace")
            met_path = _asset_path(store, "Meteo", assets["meteo"]["name"], "workspace")
            run = cli.run_simulation(
                new_project, new_variant, sfi=paths["sfi"], out_csv=paths["csv"], report_pdf=paths["pdf"],
                site=site_path, met=met_path, time_step="hour",
                start_date=f"{year}.01.01", end_date=f"{year}.12.31",
                report_language="en", report_pages=report_pages, log_level=3,
            )
            record["run"] = run
            save("results")
            record["native_context"] = verify_native_csv_context(
                paths["csv"],
                {"Project": new_project, "Simulation variant": Path(new_project).stem + "." + new_variant,
                 "Geographical Site": assets["site"]["name"], "Weather data": assets["meteo"]["name"]},
                mismatch_message="Native output identifies a different project/variant/site/weather",
            )
            record["metrics"] = annual_summary(paths["csv"], year, plan["revised_nominal_dc_kw"])
            count = 0
            headers: list[str] = []
            for headers, row in iter_result_csv(paths["csv"], strict=True):
                if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in row[1:]):
                    raise ValueError("Native output contains missing or nonfinite numeric data")
                count += 1
            verify_pdf_header(paths["pdf"])
            record["result_files"] = {"csv": record["metrics"]["sha256"], "pdf": fingerprint(paths["pdf"])}
            record["warnings"].extend(run.get("warnings", []))
            record["warnings"].extend(record["metrics"].get("diagnostic_flags", []))

            if compare_with_baseline:
                save("baseline_comparison")
                record["baseline_vs_revised"] = build_baseline_comparison(
                    cli, store,
                    source_project=source_project, source_variant=source_variant,
                    new_project=new_project, new_variant=new_variant,
                    year=year, site_name=assets["site"]["name"], meteo_name=assets["meteo"]["name"],
                    baseline_dc_kw=plan["baseline_nominal_dc_kw"], revised_dc_kw=plan["revised_nominal_dc_kw"],
                    revised_metrics={**record["metrics"], "csv_path": str(paths["csv"])},
                    baseline_csv_name=baseline_csv_name, economics=economics, variables=variables,
                )

            record.update(stage="completed", native_consumption_verified=True, hourly_rows=count, numeric_columns=headers[1:])
            review = (
                record["database_references"] or run.get("warnings") or calendar["warnings"]
                or record["metrics"].get("diagnostic_flags")
                or source_handoff.get("review_items") or source_handoff.get("missing_items")
            )
            record["status"] = "needs_review" if review else "completed"
        except (ValueError, OSError, KeyError, TypeError, PVsystError, subprocess.TimeoutExpired) as exc:
            record.update(status="failed", native_consumption_verified=False, error=cli._redact(str(exc))[-12000:])
        except BaseException as exc:
            record.update(status="failed", native_consumption_verified=False, error=cli._redact(f"{type(exc).__name__}: {exc}")[-12000:])
            if manifest_owned:
                try:
                    save()
                except Exception:
                    pass
            raise

        try:
            record["source_preserved"] = store.inspect_project(source_project)["files"] == original["files"]
            if not record["source_preserved"]:
                record.update(status="failed", native_consumption_verified=False, error="Source changed during the engineering task")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            record.update(status="failed", native_consumption_verified=False, error=str(exc))
        record["recovery"] = "Retain the isolated project and outputs for review; no automatic retry, overwrite, deletion or rollback. Use a new project name for a new execution."
        if manifest_owned:
            save()
        return record
