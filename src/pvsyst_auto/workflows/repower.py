"""Brownfield repowering & equipment swap workflow inside isolated project revisions."""
from __future__ import annotations

from decimal import InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import subprocess
from typing import Any

from pvsyst_auto.components.editor import objects, pan_blocks
from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.engineering.comparison import build_project_handoff
from pvsyst_auto.engineering.sizing import suggest_sizing
from pvsyst_auto.native.cli import (
    PVsystError,
    VAR_GROUPS,
    build_sfi,
    iter_result_csv,
    validate_report_pages,
)
from pvsyst_auto.project.circuit import circuit_nodes, inventory as circuit_inventory
from pvsyst_auto.project.paths import safe_filename, workspace_file, write_json
from pvsyst_auto.project.tracking import WRITABLE as TRACKING_WRITABLE
from pvsyst_auto.project.variant_updates import ALLOWED_ORIENTATION
from pvsyst_auto.results import (
    annual_summary,
    fingerprint,
    verify_native_csv_context,
    verify_pdf_header,
)
from pvsyst_auto.scene.reader import module_layout_state, shading_state
from pvsyst_auto.validation import CLI_TRACKING_BUILDS
from pvsyst_auto.weather.preparation import inspect_met_calendar
from pvsyst_auto.workflows.repower_ops import (
    apply_repower_to_variant_lines,
)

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
    for sub in subarrays_meta:
        for kind, field_name in (("PAN", "target_pan"), ("OND", "target_ond")):
            comp_name = sub[field_name]
            key = (kind, comp_name.casefold())
            if key in seen_components:
                continue
            seen_components.add(key)
            asset, _ = _resolve_component_asset(store, kind, comp_name, comp_cache)
            if asset is None:
                db_refs.append({"kind": kind, "name": comp_name, "resolution": "native_database_uninspected"})
            else:
                assets[f"{kind}:{comp_name}"] = asset
    return assets, db_refs


def _parse_component_targets(store, changes: dict, subarrays: list[dict], lines: list[str], comp_cache: dict) -> dict[int, dict]:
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
        _, pan_meta = _resolve_component_asset(store, "PAN", tgt_pan, comp_cache)
        _, ond_meta = _resolve_component_asset(store, "OND", tgt_ond, comp_cache)
        if tgt_pan != src_pan and pan_meta.get("asset") is None:
            raise FileNotFoundError(f"Target PAN component not found in workspace or builtin library: {tgt_pan}")
        if tgt_ond != src_ond and ond_meta.get("asset") is None:
            raise FileNotFoundError(f"Target OND component not found in workspace or builtin library: {tgt_ond}")
        _, src_pan_meta = _resolve_component_asset(store, "PAN", src_pan, comp_cache)
        targets[sid] = {
            "source_pan": src_pan, "source_ond": src_ond, "comment": src_comment,
            "target_pan": tgt_pan, "target_ond": tgt_ond,
            "pan_meta": pan_meta, "ond_meta": ond_meta, "source_pan_meta": src_pan_meta,
        }
    return targets


def _run_suggest_sizing_with_fallback(
    store, *, pan_name: str, ond_name: str, target_dc_kw: float, auto_cfg: dict, allow_asymmetric: bool,
    max_modules: int | None = None,
) -> dict:
    base_kwargs: dict[str, Any] = dict(
        pan_name=pan_name, ond_name=ond_name,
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


def _plan_repower(
    store, lines: list[str], parameters: dict, changes: dict, nominal_dc_power_kw: float,
    comp_cache: dict, cli_version: str | None = None,
) -> dict:
    """Validate brownfield changes, compute sizing & 3D guards, and dry-run validate candidate .VC0."""
    subarrays = parameters["subarrays"]
    orientations = parameters["orientations"]
    orient_by_id = {o["id"]: o for o in orientations}
    scene_info = inspect_scene_limits(lines)
    policy = changes.get("scene_conflict_policy", "block")
    if policy not in ("block", "keep_with_warning", "strip_module_layout"):
        raise ValueError("scene_conflict_policy must be 'block', 'keep_with_warning', or 'strip_module_layout'")
    if "subarray_sizing" in changes and "auto_resize" in changes:
        raise ValueError("Specify either subarray_sizing or auto_resize, not both in one repower request")

    if "tilt" in changes:
        lo, hi = ALLOWED_ORIENTATION["FieldTilt"]
        v = changes["tilt"]
        if type(v) is bool or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"tilt must be a finite number in [{lo}, {hi}]")
    if "azimuth" in changes:
        lo, hi = ALLOWED_ORIENTATION["FieldAzim"]
        v = changes["azimuth"]
        if type(v) is bool or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"azimuth must be a finite number in [{lo}, {hi}]")
    if any(k in changes for k in ("tilt", "azimuth")):
        if scene_info["shading_active"]:
            raise ValueError("Tilt/azimuth edits are blocked on active 3D shading scenes to prevent table-angle desynchronization")
        if any((o.get("values") or {}).get("FieldType") != "FixedPlane" for o in orientations):
            raise ValueError("Tilt/azimuth edits require FixedPlane orientations")
    if "tracking" in changes:
        if scene_info["shading_active"]:
            raise ValueError("Tracking controls cannot be modified while an active 3D shading scene is attached")
        if cli_version is not None and cli_version not in CLI_TRACKING_BUILDS:
            raise ValueError("Tracking revision requires a verified PVsystCLI build: " + ", ".join(CLI_TRACKING_BUILDS))
        if not any((o.get("values") or {}).get("FieldType") in TRACKING_WRITABLE for o in orientations):
            raise ValueError("Tracking updates require a tracked orientation (e.g. UnlimTracking, TrackHorizNSAxis)")

    comp_targets = _parse_component_targets(store, changes, subarrays, lines, comp_cache)
    arrays, _ = store._sections(lines)
    circ_inv = circuit_inventory(lines, arrays)
    inv_groups_by_sub: dict[int, list[dict]] = {}
    for g in circ_inv.get("inverter_groups", []):
        if g.get("subarray_id") is not None:
            inv_groups_by_sub.setdefault(int(g["subarray_id"]), []).append(g)
    inv_sub_by_id = {int(row["id"]): row for row in circ_inv.get("subarrays", [])}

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

    # Check single-group exclusive inverter constraint whenever sizing/auto_resize alters branches.
    for sid in set(sizing_ovr) | target_ids:
        inv_row = inv_sub_by_id.get(sid, {})
        ps_id = int((next(s for s in subarrays if s["id"] == sid)["values"]).get("PowerSharingInverterId") or -1)
        if ps_id >= 0 or inv_row.get("shared_inverter_lines") or len(inv_groups_by_sub.get(sid, [])) != 1:
            raise ValueError(
                f"Subarray {sid}: resizing requires an exclusive single InverterNode branch "
                "(shared-inverter or multi-group branches cannot be resized automatically)"
            )

    # Reconcile source DC kWp across readable & unreadable (database-only) PAN subarrays.
    src_dc_by_sub: dict[int, float | None] = {}
    src_mods_by_sub: dict[int, int] = {}
    for sub in subarrays:
        sid = sub["id"]
        mods = int(sub["values"]["NModSerie"]) * int(sub["values"]["NStringCh"])
        src_mods_by_sub[sid] = mods
        src_w = comp_targets[sid]["source_pan_meta"].get("pnom_w")
        src_dc_by_sub[sid] = (mods * float(src_w) / 1000.0) if src_w else None

    unknown_sids = [sid for sid, val in src_dc_by_sub.items() if val is None]
    if unknown_sids:
        known_dc = sum(val for val in src_dc_by_sub.values() if val is not None)
        rem_dc = float(nominal_dc_power_kw) - known_dc
        if rem_dc <= 0:
            raise ValueError(
                f"Readable source subarrays total {known_dc:.2f} kWp >= nominal_dc_power_kw ({nominal_dc_power_kw:g} kWp), "
                "leaving no capacity for database-only PAN subarray(s)"
            )
        unknown_mods = max(1, sum(src_mods_by_sub[sid] for sid in unknown_sids))
        for sid in unknown_sids:
            src_dc_by_sub[sid] = rem_dc * (src_mods_by_sub[sid] / unknown_mods)
    total_src_dc = sum(float(v) for v in src_dc_by_sub.values())

    targeted_src_dc = max(1e-6, sum(float(src_dc_by_sub[sid]) for sid in target_ids)) if target_ids else total_src_dc
    req_target_dc = auto_cfg.get("target_dc_kw") if auto_cfg else None
    dc_by_orient: dict[int, float] = {}
    for sub in subarrays:
        oid = int(sub["values"]["NoOrientation"])
        dc_by_orient[oid] = dc_by_orient.get(oid, 0.0) + float(src_dc_by_sub[sub["id"]])

    has_transformers = any(
        node.kind == "TransformerNode"
        for root_n in circuit_nodes(lines)
        for node in _walk_nodes(root_n)
    )

    planned_subs: list[dict] = []
    warnings: list[str] = []
    split_asym_spec: dict | None = None

    for sub in subarrays:
        sid = sub["id"]
        vals = sub["values"]
        oid = int(vals["NoOrientation"])
        comp = comp_targets[sid]
        old_series, old_strings = int(vals["NModSerie"]), int(vals["NStringCh"])
        old_inv, old_mppt = int(vals["NInverter"]), int(vals["NInvMPPT"])
        old_pnom_mppt = float(vals.get("PNomAC_InMPPT") or 0.0)
        independent = bool(vals.get("Flags") and int(vals["Flags"][1:], 16) & 0x0400)

        new_series, new_strings, new_inv, new_mppt = old_series, old_strings, old_inv, old_mppt
        new_pnom_mppt = old_pnom_mppt
        ond_ports = comp["ond_meta"].get("nb_mppt")
        if comp["target_ond"] != comp["source_ond"]:
            ond_ac = comp["ond_meta"].get("pnom_ac_kw")
            if ond_ac:
                new_pnom_mppt = round(float(ond_ac) / max(1, ond_ports or 1), 3)

        split_dc_override: float | None = None
        if sid in sizing_ovr:
            ovr = sizing_ovr[sid]
            new_series = ovr.get("n_mod_serie") or old_series
            new_strings = ovr.get("n_string_ch") or old_strings
            new_inv = ovr.get("n_inverter") or old_inv
            if not independent:
                if ovr.get("n_inv_mppt") not in (None, 1):
                    raise ValueError(f"Subarray {sid}: ordinary mode (Flags bit $0400 clear) requires n_inv_mppt=1")
                new_mppt = 1
            elif ovr.get("n_inv_mppt") is not None:
                new_mppt = int(ovr["n_inv_mppt"])
            elif ovr.get("n_inverter") is not None or comp["target_ond"] != comp["source_ond"]:
                ports = ond_ports or max(1, round(old_mppt / max(1, old_inv)))
                new_mppt = max(new_inv, new_inv * int(ports))
        elif sid in target_ids and auto_cfg is not None:
            share = float(src_dc_by_sub[sid]) / targeted_src_dc
            sub_target_dc = (float(req_target_dc) * share) if req_target_dc is not None else float(src_dc_by_sub[sid])
            mod_area, mod_w = comp["pan_meta"].get("area_m2"), comp["pan_meta"].get("pnom_w")
            orient_area = scene_info["collector_area_by_orient_m2"].get(oid, 0.0)
            if orient_area <= 0 and scene_info["collector_area_m2"] > 0 and len(orientations) == 1:
                orient_area = scene_info["collector_area_m2"]
            sub_area_limit = orient_area * (float(src_dc_by_sub[sid]) / max(1e-6, dc_by_orient.get(oid, float(src_dc_by_sub[sid]))))
            max_mods_limit: int | None = None
            if scene_info["shading_active"] and sub_area_limit > 0 and mod_area and mod_w and auto_cfg.get("fit_3d_area"):
                max_mods_limit = max(1, math.floor(sub_area_limit / mod_area))
                max_dc = max_mods_limit * (float(mod_w) / 1000.0)
                if sub_target_dc > max_dc + 1e-6:
                    warnings.append(
                        f"Subarray {sid}: auto_resize capped target DC from {sub_target_dc:.2f} kWp "
                        f"to {max_dc:.2f} kWp ({max_mods_limit} modules) inside 3D collector area ({sub_area_limit:.2f} m2)."
                    )
                    sub_target_dc = max_dc

            can_split_asym = (
                independent
                and bool(auto_cfg.get("allow_asymmetric_mppt", True))
                and len(subarrays) == 1
                and not scene_info["shading_active"]
                and not has_transformers
                and orient_by_id[oid]["values"].get("FieldType") != "Dome"
            )
            sized = _run_suggest_sizing_with_fallback(
                store, pan_name=comp["target_pan"], ond_name=comp["target_ond"],
                target_dc_kw=sub_target_dc, auto_cfg=auto_cfg, allow_asymmetric=can_split_asym, max_modules=max_mods_limit,
            )
            rec = sized["recommended"]
            new_series = int(rec["series_modules"])
            new_strings = int(rec["string_count"])
            new_inv = int(rec["inverter_count"])
            new_mppt = (int(rec["inverter_count"]) * int(rec["mppt_per_inverter"])) if independent else 1
            if rec.get("asymmetric_mppt"):
                split_asym_spec = {"subarray_id": sid, "recommended": rec, "comp": comp, "vals": vals}
                split_dc_override = float(rec["installed_dc_kw"])
        elif comp["target_ond"] != comp["source_ond"] and independent and ond_ports is not None:
            expected_mppt = new_inv * int(ond_ports)
            if expected_mppt != old_mppt:
                if new_strings % expected_mppt == 0:
                    new_mppt = expected_mppt
                else:
                    raise ValueError(
                        f"Subarray {sid}: replacement OND {comp['target_ond']} has {ond_ports} MPPT inputs per inverter "
                        f"({expected_mppt} total), which does not evenly divide {new_strings} strings; pass auto_resize or subarray_sizing"
                    )

        # Verify circuit divisibility right here in planning
        if not independent and new_strings % new_inv != 0:
            raise ValueError(f"Subarray {sid}: NStringCh ({new_strings}) must be divisible by NInverter ({new_inv})")
        if independent and (new_mppt % new_inv != 0 or new_strings % new_mppt != 0):
            raise ValueError(
                f"Subarray {sid}: NInvMPPT ({new_mppt}) must be divisible by NInverter ({new_inv}) "
                f"and divide NStringCh ({new_strings})"
            )

        new_mods = new_series * new_strings
        mod_area, mod_w = comp["pan_meta"].get("area_m2"), comp["pan_meta"].get("pnom_w")
        est_dc_kw = (
            split_dc_override if split_dc_override is not None
            else (round(new_mods * float(mod_w) / 1000.0, 4) if mod_w else round(float(src_dc_by_sub[sid]), 4))
        )
        planned_subs.append({
            "id": sid,
            "comment": comp.get("comment") or sub.get("comment") or f"Subarray {sid}",
            "orientation_id": oid,
            "orientation_id_2": int(vals["NoOrientation2"]) if vals.get("NoOrientation2") else None,
            "before": {
                "pan": comp["source_pan"], "ond": comp["source_ond"],
                "n_mod_serie": old_series, "n_string_ch": old_strings,
                "n_inverter": old_inv, "n_inv_mppt": old_mppt,
                "modules": old_series * old_strings, "dc_kw": round(float(src_dc_by_sub[sid]), 4),
            },
            **comp,
            "n_mod_serie": new_series, "n_string_ch": new_strings, "n_inverter": new_inv,
            "n_inv_mppt": new_mppt, "pnom_ac_in_mppt": new_pnom_mppt, "independent_mppt": independent,
            "modules": new_mods,
            "area_m2": (new_mods * float(mod_area)) if mod_area else None,
            "dc_kw": est_dc_kw,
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
            if len(known_areas) == len(planned_subs) and sum(known_areas) > scene_info["collector_area_m2"] * 1.005:
                raise ValueError(
                    f"Revised PV module area ({sum(known_areas):.2f} m2) exceeds existing 3D shading collector area "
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
            warnings.append("Stripped pvModuleLayout and disabled ShdElec electrical-shading flags ($20000100) after PAN/string geometry repowering.")
        else:
            warnings.append("Retained pvModuleLayout despite PAN/string geometry change (scene_conflict_policy='keep_with_warning'); inspect 3D partition alignment.")

    if scene_info["strict_table_bindings"] and module_count_changed and not strip_ml:
        if policy == "block":
            raise ValueError(
                "Existing 3D Dome / PVCollada table scene tightly binds module count per table. "
                "Preserve module counts (e.g. OND/transformer/loss swap) or set changes.scene_conflict_policy='keep_with_warning'."
            )
        warnings.append("Module count changed on a Dome/PVCollada 3D scene; verify 3D table partition alignment in the PVsyst report.")

    total_new_dc = sum(s["dc_kw"] for s in planned_subs)
    plan = {
        "subarrays": planned_subs, "split_asym_spec": split_asym_spec, "scene": scene_info,
        "strip_module_layout": strip_ml, "module_geometry_changed": module_geo_changed, "warnings": warnings,
        "revised_nominal_dc_kw": round(total_new_dc, 4) if total_new_dc > 0 else float(nominal_dc_power_kw),
        "baseline_nominal_dc_kw": round(total_src_dc, 4),
    }
    # In-memory full candidate synthesis & structural check right in preflight (dry_run=True safety).
    _, dry_warnings = apply_repower_to_variant_lines(store, list(lines), changes, plan)
    for w in dry_warnings:
        if w not in plan["warnings"]:
            plan["warnings"].append(w)
    return plan


def check_baseline_csv_binding(
    store, baseline_csv_name: str, *, source_project: str, source_variant: str, site_name: str, meteo_name: str
) -> dict[str, Any]:
    """Verify imported baseline CSV context headers and check if a bound engineering run manifest exists."""
    from pvsyst_auto.workflows.revision import load_engineering_run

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


def build_baseline_comparison(
    cli, store, *, source_project: str, source_variant: str, new_project: str, new_variant: str,
    year: int, site_name: str, meteo_name: str, baseline_dc_kw: float, revised_dc_kw: float,
    revised_metrics: dict, baseline_csv_name: str | None = None, economics: dict | None = None,
    variables: list[str] | None = None,
) -> dict[str, Any]:
    """Compare baseline annual yield (existing CSV or simulated source inside new_project) vs revised."""
    comp_warnings: list[str] = []
    if baseline_csv_name:
        binding = check_baseline_csv_binding(
            store, baseline_csv_name,
            source_project=source_project, source_variant=source_variant,
            site_name=site_name, meteo_name=meteo_name,
        )
        base_csv = binding["csv_path"]
        base_metrics = annual_summary(base_csv, year, baseline_dc_kw)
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
        base_source = {"mode": "simulated_in_isolated_project", "csv": str(base_csv), "pdf": str(base_pdf), "historical_input_binding_verified": True}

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

    if economics is not None:
        fin = dict(economics["financial"])
        if economics.get("capex_per_kw_dc") is not None and "capex_per_kw_dc" not in fin:
            fin["capex_per_kw_dc"] = economics["capex_per_kw_dc"]
        base_capex = float(economics.get("baseline_remaining_capex", 0.0))
        if economics.get("repower_capex_total") is not None:
            rev_capex = float(economics["repower_capex_total"])
        elif fin.get("capex_per_kw_dc") is not None:
            rev_capex = float(fin["capex_per_kw_dc"]) * revised_dc_kw
        elif fin.get("capex_per_kw") is not None:
            rev_capex = float(fin["capex_per_kw"]) * revised_dc_kw
        else:
            raise ValueError("economics requires repower_capex_total, capex_per_kw_dc, or financial.capex_per_kw")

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
        inc_capex = rev_capex - base_capex
        inc_y1_benefit = float(by_lbl["Revised"]["financials"]["year1_net_benefit"]) - float(by_lbl["Baseline"]["financials"]["year1_net_benefit"])
        comp["economics_comparison"] = {
            **econ,
            "incremental": {
                "incremental_capex": round(inc_capex, 2),
                "annual_yield_gain_kwh": round(r_grid - b_grid, 2),
                "year1_incremental_net_benefit": round(inc_y1_benefit, 2),
                "incremental_npv": round(float(by_lbl["Revised"]["financials"]["npv"]) - float(by_lbl["Baseline"]["financials"]["npv"]), 2),
                "simple_payback_on_incremental_capex_years": (round(inc_capex / inc_y1_benefit, 2) if (inc_capex > 0 and inc_y1_benefit > 0) else None),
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
        "schema_version": 1, "operation": "engineering_revision", "scope": "brownfield_repowering",
        "dry_run": dry_run, "status": "blocked", "stage": "preflight",
        "native_consumption_verified": False, "issues": [], "warnings": [], "changes": [],
    }
    comp_cache: dict[tuple[str, str], tuple[dict | None, dict]] = {}
    with store.lock:
        try:
            if type(dry_run) is not bool:
                raise ValueError("Use a strict dry_run boolean")
            if type(compare_with_baseline) is not bool:
                raise ValueError("compare_with_baseline must be a strict boolean")
            if economics is not None and not compare_with_baseline:
                raise ValueError("economics requires compare_with_baseline=True")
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
            if next(b for b in blocks if not b.path).one("PRCorrTemp")[1] != "False":
                raise ValueError("Standard annual grid PR requires PRCorrTemp=False")

            for opt in ("input-sfi-file", "start-date", "end-date", "time-step", "site", "input-met-file"):
                cli._require("run-simulation", opt)
            license_state = cli.license_info()
            if license_state.get("status") == "TRIAL" and license_state.get("remaining_executions") == 0:
                raise ValueError("PVsystCLI reports no remaining trial executions")
            version = cli.version()

            plan = _plan_repower(store, lines, parameters, changes, float(nominal_dc_power_kw), comp_cache, cli_version=version)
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

            assets, db_refs = _collect_source_assets(store, original, source_project, source_variant, plan["subarrays"], comp_cache)
            calendar = inspect_met_calendar(_asset_path(store, "Meteo", assets["meteo"]["name"], "workspace"), year)
            if calendar["issues"]:
                raise ValueError("Weather calendar: " + "; ".join(calendar["issues"]))
            record["warnings"].extend(calendar["warnings"])
            record["input_assets"], record["database_references"] = assets, db_refs

            prefix = f"{Path(new_project).stem}_engineering_{year}"
            paths = {
                kind: workspace_file(store.workspace, folder, prefix + extension, extension)
                for kind, folder, extension in (("manifest", "Results", ".json"), ("csv", "Results", ".csv"),
                                                ("pdf", "Results", ".pdf"), ("sfi", "Models", ".SFI"))
            }
            if any(p.exists() for p in paths.values()):
                raise FileExistsError("An engineering output already exists; choose a new project name")
            if baseline_csv_name:
                b_check = check_baseline_csv_binding(
                    store, baseline_csv_name,
                    source_project=source_project, source_variant=source_variant,
                    site_name=assets["site"]["name"], meteo_name=assets["meteo"]["name"],
                )
                if b_check["warning"]:
                    record["warnings"].append(b_check["warning"])
            elif compare_with_baseline:
                stem = Path(new_project).stem
                if any(p.exists() for p in (
                    workspace_file(store.workspace, "Models", f"{stem}_baseline_{year}.SFI", ".SFI"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.csv", ".csv"),
                    workspace_file(store.workspace, "Results", f"{stem}_baseline_{year}.pdf", ".pdf"),
                )):
                    raise FileExistsError("Baseline comparison artifact already exists; choose a new project name")

            record.update(
                status="ready", source_project=source_project, source_variant=source_variant,
                working_project=new_project, working_variant=new_variant, year=year, objective=objective,
                nominal_dc_power_kw=plan["revised_nominal_dc_kw"], baseline_nominal_dc_kw=plan["baseline_nominal_dc_kw"],
                power_source=power_source, requested_changes=changes, repower_plan=plan,
                source_handoff=source_handoff, source_files=original["files"],
                artifacts={kind: str(p) for kind, p in paths.items()}, cli_version=version,
                license=license_state, report_pages=report_pages,
            )
            if db_refs:
                record["warnings"].append("Inherited native database model contents are uninspected.")
        except (ValueError, OSError, KeyError, TypeError, ArithmeticError, InvalidOperation, PVsystError, subprocess.TimeoutExpired) as exc:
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
            store._replace_checked(target_vc, raw_vc, prefix + out_text.encode("utf-8"))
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
            count, headers = 0, []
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
                for w in record["baseline_vs_revised"].get("warnings", []):
                    if w not in record["warnings"]:
                        record["warnings"].append(w)

            record.update(stage="completed", native_consumption_verified=True, hourly_rows=count, numeric_columns=headers[1:])
            unverified_base = (
                bool(compare_with_baseline)
                and record.get("baseline_vs_revised", {}).get("source", {}).get("historical_input_binding_verified") is False
            )
            review = (
                record["database_references"] or run.get("warnings") or calendar["warnings"]
                or record["metrics"].get("diagnostic_flags")
                or source_handoff.get("review_items") or source_handoff.get("missing_items")
                or unverified_base
            )
            record["status"] = "needs_review" if review else "completed"
        except (ValueError, OSError, KeyError, TypeError, ArithmeticError, InvalidOperation, PVsystError, subprocess.TimeoutExpired) as exc:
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
