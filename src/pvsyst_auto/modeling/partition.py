"""Coupling-aware multi-variant auto-sharding for independent PV plant zones."""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, Callable

from pvsyst_auto.modeling.aggregate import aggregate_shard_csvs
from pvsyst_auto.modeling.diagnostics import BACKEND_UNSUPPORTED, PHYSICAL_INFEASIBLE, ModelingDiagnostic
from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.workflows.utility_validation import UTILITY_SCOPES

_MAX_ORIENTS_PER_VARIANT = 8
_COUPLING_MARKER_KEYS = frozenset(
    (
        "shared_inverter",
        "shared_dc",
        "inverter_group_id",
        "cross_zone_shading",
        "shading_coupled",
        "shared_ac_bess",
        "grid_ac_limit_kw",
    )
)
_ALLOWED_ZONE_KEYS = frozenset(
    (
        "name",
        "scope",
        "target_dc_kw",
        "tilt",
        "azimuth",
        "sizing_mode",
        "auto_sizing",
        "module",
        "inverter",
        "capacity",
        "electrical_design",
        "losses",
        "ground_layout",
        "bifacial",
        "subarrays",
        "shade_aware_mppt",
        "shade_mppt_groups",
        "horizon",
        *_COUPLING_MARKER_KEYS,
    )
)


def _poly_bbox(poly: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(poly, list) or len(poly) < 3:
        return None
    xs, ys = [], []
    for pt in poly:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        x, y = pt[0], pt[1]
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return None
        xs.append(float(x))
        ys.append(float(y))
    return (min(xs), min(ys), max(xs), max(ys))


def _bboxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _check_coupling(spec: dict[str, Any], zones: list[dict[str, Any]]) -> list[ModelingDiagnostic]:
    """Strictly refuse electrical, shading, or AC-coupled multi-zone designs under independent sharding."""
    diags: list[ModelingDiagnostic] = []
    # Even a single zone declaring unmodeled AC grid cap / shared AC BESS must refuse rather than silently strip it.
    for idx, z in enumerate(zones):
        zname = str(z.get("name") or f"zone_{idx + 1}")
        if z.get("shared_ac_bess") or z.get("grid_ac_limit_kw") is not None:
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    f"zones[{idx}]",
                    f"Zone {zname!r} declares shared AC BESS or plant grid AC limit coupling, which requires composite AC evaluation (not independent sum).",
                )
            )
    if len(zones) <= 1:
        return diags

    # 1. Shared AC transformer / standalone / plant-level AC BESS or grid limit
    if spec.get("transformers") is not None:
        diags.append(
            ModelingDiagnostic(
                BACKEND_UNSUPPORTED,
                "transformers",
                "Shared plant-level MV/HV transformer losses couple zones nonlinearly and cannot be split under "
                "variant_policy='independent'; run as a single variant or remove shared transformers.",
            )
        )
    if spec.get("standalone") is not None:
        diags.append(
            ModelingDiagnostic(
                BACKEND_UNSUPPORTED,
                "standalone",
                "Off-grid standalone battery/genset dispatch couples zones and is not supported under variant_policy='independent'.",
            )
        )
    if spec.get("p50_p90") is not None:
        diags.append(
            ModelingDiagnostic(
                BACKEND_UNSUPPORTED,
                "p50_p90",
                "Plant-level P50/P90 uncertainty cannot be summed across independent shard variants.",
            )
        )

    # 2. Shared DC / shared inverter across zones or subarrays
    root_subs = spec.get("subarrays") or []
    if any(
        isinstance(s, dict)
        and s.get("power_sharing_inverter_id") is not None
        and not isinstance(s.get("power_sharing_inverter_id"), bool)
        and int(s["power_sharing_inverter_id"]) >= 0
        for s in root_subs
    ):
        diags.append(
            ModelingDiagnostic(
                BACKEND_UNSUPPORTED,
                "subarrays",
                "Shared inverters (power_sharing_inverter_id >= 0) couple subarrays on the DC/inverter bus and "
                "cannot be split across independent variants.",
            )
        )

    root_gl = spec.get("ground_layout") if isinstance(spec.get("ground_layout"), dict) else {}
    seen_inv_groups: dict[Any, int] = {}
    seen_ps_ids: dict[int, int] = {}
    seen_scene_subsets: dict[tuple[str, str], dict[str, int]] = {}
    zone_bboxes: list[tuple[int, str, tuple[float, float, float, float]]] = []
    for idx, z in enumerate(zones):
        zname = str(z.get("name") or f"zone_{idx + 1}")
        for sub in (z.get("subarrays") or ()):
            if isinstance(sub, dict):
                ps_raw = sub.get("power_sharing_inverter_id")
                if ps_raw is not None and not isinstance(ps_raw, bool) and int(ps_raw) >= 0:
                    ps_id = int(ps_raw)
                    if ps_id in seen_ps_ids and seen_ps_ids[ps_id] != idx:
                        diags.append(
                            ModelingDiagnostic(
                                BACKEND_UNSUPPORTED,
                                f"zones[{idx}].subarrays",
                                f"Zones {seen_ps_ids[ps_id]} and {idx} reuse power_sharing_inverter_id={ps_id}; shared inverters cannot be split independently.",
                            )
                        )
                    else:
                        seen_ps_ids[ps_id] = idx
        if z.get("shared_inverter") or z.get("shared_dc"):
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    f"zones[{idx}]",
                    f"Zone {zname!r} declares shared DC or shared inverter coupling, which cannot be split across independent variants.",
                )
            )
        if z.get("inverter_group_id") is not None:
            gid = z["inverter_group_id"]
            if gid in seen_inv_groups:
                diags.append(
                    ModelingDiagnostic(
                        BACKEND_UNSUPPORTED,
                        f"zones[{idx}].inverter_group_id",
                        f"Zones {seen_inv_groups[gid]} and {idx} share inverter_group_id={gid!r}; shared inverters cannot be split independently.",
                    )
                )
            else:
                seen_inv_groups[gid] = idx
        if z.get("cross_zone_shading") or z.get("shading_coupled"):
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    f"zones[{idx}]",
                    f"Zone {zname!r} declares cross-zone shading coupling; mutually shaded zones must be modeled in one 3D scene.",
                )
            )
        z_gl = z.get("ground_layout") if isinstance(z.get("ground_layout"), dict) else {}
        eff_gl = {**root_gl, **z_gl}
        if (bbox := _poly_bbox(eff_gl.get("site_polygon"))) is not None:
            for prev_idx, prev_name, prev_box in zone_bboxes:
                if _bboxes_overlap(prev_box, bbox):
                    diags.append(
                        ModelingDiagnostic(
                            BACKEND_UNSUPPORTED,
                            f"zones[{idx}].ground_layout.site_polygon",
                            f"Zone {zname!r} site_polygon overlaps zone {prev_name!r} (index {prev_idx}); overlapping zones have cross-zone shading and cannot be sharded independently.",
                        )
                    )
            zone_bboxes.append((idx, zname, bbox))
        for skey in ("pvc_name", "dxf_name", "gis_name"):
            sval = eff_gl.get(skey)
            if isinstance(sval, str) and sval.strip():
                subset_tag = str(eff_gl.get("pvc_subset") or "") if skey == "pvc_name" else ""
                file_key = (skey, sval.strip().casefold())
                prev_map = seen_scene_subsets.setdefault(file_key, {})
                conflict_idx = (
                    prev_map.get(subset_tag)
                    if subset_tag in prev_map
                    else (prev_map.get("") if "" in prev_map else (next(iter(prev_map.values())) if (subset_tag == "" and prev_map) else None))
                )
                if conflict_idx is not None:
                    diags.append(
                        ModelingDiagnostic(
                            BACKEND_UNSUPPORTED,
                            f"zones[{idx}].ground_layout.{skey}",
                            f"Zones {conflict_idx} and {idx} reference overlapping {skey}={sval!r}; shared site geometry cannot be sharded independently.",
                        )
                    )
                else:
                    prev_map[subset_tag] = idx

    return diags


def analyze_and_partition(spec: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, list[ModelingDiagnostic], dict[str, Any]]:
    """Validate variant_policy & coupling rules and split into independent single-variant shard specs."""
    diags: list[ModelingDiagnostic] = []
    policy = spec.get("variant_policy", "single")
    if policy not in ("single", "independent"):
        diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "variant_policy", f"variant_policy must be 'single' or 'independent', got {policy!r}."))
        return None, diags, {}

    raw_zones = spec.get("zones")
    new_project = str(spec.get("new_project") or "ShardedPlant.PRJ")
    stem = Path(new_project).stem or "ShardedPlant"

    if raw_zones is not None:
        if not isinstance(raw_zones, list) or not (1 <= len(raw_zones) <= 16):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "zones", "zones must be a list of 1..16 zone specifications."))
            return None, diags, {}
        if policy == "single" and len(raw_zones) > 1:
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    "variant_policy",
                    f"Multi-zone design ({len(raw_zones)} zones) requires variant_policy='independent' (got 'single').",
                )
            )
            return None, diags, {}
        if spec.get("edit") is not None or spec.get("expected_design_digest") is not None:
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    "edit" if spec.get("edit") is not None else "expected_design_digest",
                    "edit and expected_design_digest are not supported on multi-zone sharded specs; omit them or run per-zone single variants.",
                )
            )
            return None, diags, {}
        root_gl = spec.get("ground_layout") if isinstance(spec.get("ground_layout"), dict) else {}
        for idx, z in enumerate(raw_zones):
            if not isinstance(z, dict):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"zones[{idx}]", "Each zone must be an object."))
                continue
            unknown = set(z) - _ALLOWED_ZONE_KEYS
            if unknown:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"zones[{idx}]", f"Unknown zone keys: {sorted(unknown)}."))
            z_scope = z.get("scope", spec.get("scope"))
            if z_scope not in UTILITY_SCOPES:
                diags.append(
                    ModelingDiagnostic(
                        BACKEND_UNSUPPORTED,
                        f"zones[{idx}].scope",
                        f"Sharded zone scope must be one of {sorted(UTILITY_SCOPES)}, got {z_scope!r}.",
                    )
                )
            eff_z_gl = {**root_gl, **(z.get("ground_layout") if isinstance(z.get("ground_layout"), dict) else {})}
            z_sub_o = eff_z_gl.get("sub_orientations")
            if isinstance(z_sub_o, list) and len(z_sub_o) > _MAX_ORIENTS_PER_VARIANT:
                diags.append(
                    ModelingDiagnostic(
                        BACKEND_UNSUPPORTED,
                        f"zones[{idx}].ground_layout.sub_orientations",
                        f"Zone {idx} declares {len(z_sub_o)} orientations (> {_MAX_ORIENTS_PER_VARIANT} PVsyst limit); split into separate zones of <= {_MAX_ORIENTS_PER_VARIANT} orientations.",
                    )
                )
        if diags:
            return None, diags, {}

        coupling_diags = _check_coupling(spec, raw_zones)
        if coupling_diags:
            return None, coupling_diags, {}

        shard_specs: list[dict[str, Any]] = []
        base_shared = {
            k: copy.deepcopy(v)
            for k, v in spec.items()
            if k not in ("zones", "variant_policy", "new_project", "expected_design_digest", "edit")
        }
        for idx, z in enumerate(raw_zones, start=1):
            z_clean = {k: copy.deepcopy(v) for k, v in z.items() if k != "name" and k not in _COUPLING_MARKER_KEYS}
            merged = {**base_shared, **z_clean}
            if isinstance(root_gl, dict) and isinstance(z_clean.get("ground_layout"), dict):
                merged["ground_layout"] = {**copy.deepcopy(root_gl), **z_clean["ground_layout"]}
            merged["new_project"] = f"{stem}_z{idx:02d}.PRJ"
            merged["variant_policy"] = "single"
            merged.pop("zones", None)
            shard_specs.append({"zone_name": str(z.get("name") or f"zone_{idx}"), "spec": merged})
        return shard_specs, [], {"trigger": "explicit_zones", "shard_count": len(shard_specs)}

    # Auto-sharding trigger #2: >8 sub_orientations in ground_layout under variant_policy='independent'
    gl = spec.get("ground_layout") if isinstance(spec.get("ground_layout"), dict) else {}
    sub_orients = gl.get("sub_orientations")
    if isinstance(sub_orients, list) and len(sub_orients) > _MAX_ORIENTS_PER_VARIANT:
        if policy != "independent":
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    "ground_layout.sub_orientations",
                    f"{len(sub_orients)} orientations exceed PVsyst's 8-orientation single-variant ceiling; "
                    "set variant_policy='independent' to auto-shard into independent sub-variants.",
                )
            )
            return None, diags, {}
        if spec.get("edit") is not None or spec.get("expected_design_digest") is not None:
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    "edit" if spec.get("edit") is not None else "expected_design_digest",
                    "edit and expected_design_digest are not supported when auto-sharding >8 orientations.",
                )
            )
            return None, diags, {}
        if any(spec.get(k) is not None for k in ("capacity", "electrical_design", "subarrays")):
            diags.append(
                ModelingDiagnostic(
                    BACKEND_UNSUPPORTED,
                    "subarrays",
                    "Auto-sharding >8 sub_orientations requires sizing_mode='auto_from_components' without fixed root capacity, electrical_design, or subarrays (or use explicit zones).",
                )
            )
            return None, diags, {}
        coupling_diags = _check_coupling(spec, [{"name": "chunk_1"}, {"name": "chunk_2"}])
        if coupling_diags:
            return None, coupling_diags, {}

        n_chunks = math.ceil(len(sub_orients) / _MAX_ORIENTS_PER_VARIANT)
        weights = [
            float(o["target_dc_kw"]) if (isinstance(o, dict) and o.get("target_dc_kw") is not None)
            else (float(o.get("weight", 1.0)) if isinstance(o, dict) else 1.0)
            for o in sub_orients
        ]
        tot_w = sum(weights) or float(len(sub_orients))
        root_target = spec.get("target_dc_kw")
        shard_specs = []
        base_shared = {
            k: copy.deepcopy(v)
            for k, v in spec.items()
            if k not in ("zones", "variant_policy", "new_project", "expected_design_digest", "edit")
        }
        for ci in range(n_chunks):
            chunk = copy.deepcopy(sub_orients[ci * _MAX_ORIENTS_PER_VARIANT : (ci + 1) * _MAX_ORIENTS_PER_VARIANT])
            chunk_w = sum(weights[ci * _MAX_ORIENTS_PER_VARIANT : (ci + 1) * _MAX_ORIENTS_PER_VARIANT])
            merged = copy.deepcopy(base_shared)
            merged["new_project"] = f"{stem}_z{ci + 1:02d}.PRJ"
            merged["variant_policy"] = "single"
            merged_gl = dict(merged.get("ground_layout") or {})
            merged_gl["sub_orientations"] = chunk
            merged["ground_layout"] = merged_gl
            if root_target is not None:
                merged["target_dc_kw"] = round(float(root_target) * (chunk_w / tot_w), 4)
            shard_specs.append({"zone_name": f"orient_group_{ci + 1}", "spec": merged})
        return shard_specs, [], {"trigger": "sub_orientations_gt_8", "shard_count": len(shard_specs)}

    # Single-variant passthrough when variant_policy='independent' but no split is needed
    single_spec = {k: copy.deepcopy(v) for k, v in spec.items() if k not in ("zones", "variant_policy")}
    single_spec["variant_policy"] = "single"
    return [{"zone_name": "zone_1", "spec": single_spec}], [], {"trigger": "single_passthrough", "shard_count": 1}


def run_sharded_design(
    cli,
    store,
    spec: dict[str, Any],
    *,
    dry_run: bool = True,
    prepare_only: bool = False,
    runner: Callable[..., dict[str, Any]],
    allow_window_creation: bool | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """Execute a coupling-checked multi-variant sharded design and time-aligned hourly aggregation."""
    result: dict[str, Any] = {
        "operation": "simulate_design",
        "status": "blocked",
        "stage": "partition",
        "dry_run": dry_run,
        "issues": [],
        "warnings": [],
        "artifacts": {},
        "native_consumption_verified": False,
    }
    if prepare_only:
        diag = ModelingDiagnostic(
            BACKEND_UNSUPPORTED,
            "variant_policy",
            "prepare_design_project does not support multi-variant sharding; use simulate_design.",
        )
        result["modeling_diagnostics"] = [diag.to_dict()]
        result["issues"].append(diag.to_issue())
        return result

    shards, diags, meta = analyze_and_partition(spec)
    if diags or not shards:
        result["modeling_diagnostics"] = [d.to_dict() for d in diags]
        result["issues"].extend(d.to_issue() for d in diags)
        return result

    if len(shards) == 1 and meta.get("trigger") == "single_passthrough":
        return runner(
            cli,
            store,
            shards[0]["spec"],
            dry_run,
            prepare_only=False,
            allow_window_creation=allow_window_creation,
            verbose=verbose,
        )

    new_project = str(spec.get("new_project") or "ShardedPlant.PRJ")
    stem = Path(new_project).stem or "ShardedPlant"
    year = int(spec.get("year") or 2024)
    merged_csv_path = workspace_file(store.workspace, "Results", f"{stem}_sharded_{year}.csv", ".csv")
    if not dry_run and merged_csv_path.exists():
        result["issues"].append(f"Merged sharded CSV already exists: {merged_csv_path.name}; choose a new_project.")
        return result

    # On live runs, preflight every shard first so bad specs fail before any weather download or disk write.
    if not dry_run:
        for entry in shards:
            pf = runner(
                cli, store, copy.deepcopy(entry["spec"]), True,
                prepare_only=False, allow_window_creation=allow_window_creation, verbose=False,
            )
            if pf.get("status") not in ("ready", "ready_for_weather"):
                result["status"] = "blocked"
                result["stage"] = f"preflight:{entry['zone_name']}"
                result["issues"].append(f"Shard {entry['zone_name']!r} preflight blocked: {pf.get('issues') or pf.get('status')}")
                return result

    # On live runs, prepare shared remote/csv weather ONCE so all shards share the exact same SIT/MET.
    shared_weather_override: dict[str, Any] | None = None
    weather = spec.get("weather") if isinstance(spec.get("weather"), dict) else {}
    if not dry_run and weather.get("mode") not in (None, "existing", "synthetic_from_site"):
        from pvsyst_auto.weather.shared import prepare_shared_weather as _prepare_shared_weather
        try:
            shared_weather_override, w_warnings, _ = _prepare_shared_weather(
                cli,
                project_prefix=stem,
                year=year,
                weather=weather,
                allow_window_creation=allow_window_creation,
            )
            result["warnings"].extend(w_warnings)
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            result["status"] = "failed"
            result["stage"] = "weather"
            result["issues"].append(f"Shared weather preparation failed: {exc}")
            return result

    shard_summaries: list[dict[str, Any]] = []
    agg_inputs: list[dict[str, Any]] = []
    any_review = False
    all_native_verified = True
    total_dc_kw = 0.0
    total_ac_kw = 0.0

    for entry in shards:
        zname = entry["zone_name"]
        zspec = copy.deepcopy(entry["spec"])
        if shared_weather_override is not None:
            zspec["weather"] = copy.deepcopy(shared_weather_override)
        s_res = runner(
            cli,
            store,
            zspec,
            dry_run,
            prepare_only=False,
            allow_window_creation=allow_window_creation,
            verbose=verbose,
        )
        ok_states = ("ready", "ready_for_weather") if dry_run else ("completed", "needs_review")
        if s_res.get("status") not in ok_states:
            result["status"] = "failed" if s_res.get("status") == "failed" else "blocked"
            result["stage"] = f"shard:{zname}"
            result["issues"].append(f"Shard {zname!r} ({zspec['new_project']}) stopped: {s_res.get('issues') or s_res.get('status')}")
            result["sharding_summary"] = {
                "variant_policy": "independent",
                "coupling_check": "independent_verified",
                "trigger": meta.get("trigger"),
                "shard_count": len(shards),
                "shards": shard_summaries,
            }
            return result

        if s_res.get("status") == "needs_review":
            any_review = True
        if not dry_run and not bool(s_res.get("native_consumption_verified")):
            all_native_verified = False
        for w in s_res.get("warnings") or ():
            tag = f"[{zname}] {w}"
            if tag not in result["warnings"]:
                result["warnings"].append(tag)

        ds = s_res.get("design_summary") or {}
        us = s_res.get("utility_summary") or {}
        uc = (s_res.get("preview") or {}).get("utility_capacity") or {}
        s_metrics = s_res.get("metrics") or {}
        dc_kw = float(
            s_metrics.get("nominal_dc_power_kw")
            or ds.get("wired_dc_kw")
            or uc.get("installed_dc_kw")
            or (zspec.get("target_dc_kw") if dry_run else 0.0)
            or 0.0
        )
        ac_kw = float(ds.get("installed_ac_kw") or uc.get("installed_ac_kw") or 0.0)
        ds_orients = ds.get("orientations") or ()
        if ds_orients and all(
            isinstance(o, dict) and isinstance(o.get("collector_area_m2"), (int, float)) and float(o["collector_area_m2"]) > 0.0
            for o in ds_orients
        ):
            area_m2 = sum(float(o["collector_area_m2"]) for o in ds_orients)
        elif uc.get("module_count") and us.get("module_width_m") and us.get("module_length_m"):
            area_m2 = float(uc["module_count"]) * float(us["module_width_m"]) * float(us["module_length_m"])
        else:
            area_m2 = 0.0
        total_dc_kw += dc_kw
        total_ac_kw += ac_kw

        sim_art = (s_res.get("artifacts") or {}).get("simulate") or {}
        csv_str = sim_art.get("csv")
        shard_item: dict[str, Any] = {
            "zone": zname,
            "project": zspec["new_project"],
            "scope": zspec.get("scope"),
            "status": s_res.get("status"),
            "dc_kw": round(dc_kw, 4),
            "ac_kw": round(ac_kw, 4),
            **({"design_digest": s_res["design_digest"]} if s_res.get("design_digest") else {}),
        }
        if not dry_run:
            if not csv_str or not math.isfinite(dc_kw) or dc_kw <= 0.0:
                result["status"] = "failed"
                result["stage"] = f"shard:{zname}"
                result["issues"].append(
                    f"Shard {zname!r} completed without both an hourly result CSV and positive installed DC capacity."
                )
                return result
            shard_item.update(
                csv=csv_str,
                grid_energy_kwh=s_metrics.get("grid_energy_kwh"),
                pr_percent=s_metrics.get("pr_percent"),
            )
            agg_inputs.append(
                {
                    "zone": zname,
                    "csv": csv_str,
                    "dc_kw": dc_kw,
                    "ac_kw": ac_kw,
                    **({"collector_area_m2": round(area_m2, 3)} if area_m2 > 0.0 else {}),
                }
            )
        shard_summaries.append(shard_item)

    sharding_summary: dict[str, Any] = {
        "variant_policy": "independent",
        "coupling_check": "independent_verified",
        "trigger": meta.get("trigger"),
        "shard_count": len(shards),
        "total_dc_kw": round(total_dc_kw, 4),
        "total_ac_kw": round(total_ac_kw, 4),
        "shards": shard_summaries,
    }

    if dry_run:
        result.update(
            status="ready",
            stage="preflight",
            sharding_summary=sharding_summary,
            artifacts={"merged_csv": str(merged_csv_path)},
        )
        return result

    try:
        agg = aggregate_shard_csvs(agg_inputs, merged_csv_path=merged_csv_path, year=year, project_label=stem)
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        result.update(status="failed", stage="aggregation", native_consumption_verified=False, sharding_summary=sharding_summary)
        result["issues"].append(f"Sharded hourly aggregation failed: {exc}")
        return result
    if agg.get("partial_clipping_loss"):
        result["warnings"].append("One or more shards omitted IL_Pmax; merged IL_Pmax reflects only shards that reported clipping loss.")
    sharding_summary.update(
        merged_csv=agg["merged_csv"],
        hourly_rows=agg["hourly_rows"],
        capacity_weighted_globinc_kwh_m2=agg["capacity_weighted_globinc_kwh_m2"],
        **({"area_weighted_globinc_kwh_m2": agg["area_weighted_globinc_kwh_m2"]} if "area_weighted_globinc_kwh_m2" in agg else {}),
        **({"partial_clipping_loss": True} if agg.get("partial_clipping_loss") else {}),
        plant_pr_percent=agg["plant_pr_percent"],
    )
    result.update(
        status="needs_review" if any_review else "completed",
        stage="completed",
        native_consumption_verified=all_native_verified,
        metrics=agg["metrics"],
        sharding_summary=sharding_summary,
        artifacts={
            "merged_csv": agg["merged_csv"],
            "shards": [{"zone": s["zone"], "project": s["project"], "csv": s["csv"]} for s in shard_summaries],
        },
    )
    return result
