"""Stateless semantic model patching with stale-digest refusal and engineering diff summaries."""
from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any

from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE, ModelingDiagnostic

_MAX_OPS = 32
_ALLOWED_OPS: dict[str, set[str]] = {
    "set_module": {"op", "module_id"},
    "set_inverter": {"op", "inverter_id"},
    "set_target_dc_kw": {"op", "target_dc_kw"},
    "set_tilt": {"op", "tilt_deg"},
    "set_azimuth": {"op", "azimuth_deg"},
    "set_row_pitch": {"op", "pitch_m"},
    "set_gcr": {"op", "gcr"},
    "set_slot_policy": {"op", "slot_policy"},
    "set_wiring_mode": {"op", "wiring_mode"},
    "set_obstacle_height": {"op", "obstacle", "height_m"},
    "remove_obstacle": {"op", "obstacle"},
    "add_obstacle": {"op", "obstacle"},
}
_OPTIONAL_KEYS: dict[str, set[str]] = {
    "set_tilt": {"table"},
    "set_azimuth": {"table"},
}


def _is_strict_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def compute_house_design_digest(request: dict[str, Any], plan: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest covering house geometry, obstacles, wiring, and equipment."""
    payload = {
        "schema": "house_design_v1",
        "house": request.get("house"),
        "layout": request.get("layout"),
        "obstacles": [o.get("spec") for o in (plan.get("obstacles") or ())],
        "shading_mode": plan.get("shading_mode"),
        "wiring_mode": plan.get("wiring_mode", "existing"),
        "string_layout": request.get("string_layout"),
        "component_references": plan.get("component_references"),
        "nominal_dc_kw": round(float(plan.get("nominal_dc_kw", 0.0)), 4),
        "orientations": request.get("orientations"),
        "subarrays": request.get("subarrays"),
    }
    if routes := (request.get("roof_evidence") or {}).get("string_routes"):
        payload["string_routes"] = routes
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def validate_edit_payload(edit: Any) -> tuple[str | None, list[dict[str, Any]], list[ModelingDiagnostic]]:
    """Strictly validate an edit object and detect conflicting operations before mutation."""
    diags: list[ModelingDiagnostic] = []
    if not isinstance(edit, dict) or set(edit) != {"expected_design_digest", "ops"}:
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "edit",
                "invalid_edit: edit must be an object with exactly 'expected_design_digest' and 'ops'.",
            )
        )
        return None, [], diags
    digest = edit.get("expected_design_digest")
    if not _is_nonempty_str(digest):
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "edit.expected_design_digest",
                "invalid_edit: expected_design_digest must be a non-empty string.",
            )
        )
        return None, [], diags
    ops = edit.get("ops")
    if not isinstance(ops, list) or not (1 <= len(ops) <= _MAX_OPS):
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "edit.ops",
                f"invalid_edit: ops must be a list of 1..{_MAX_OPS} edit operations.",
            )
        )
        return None, [], diags

    seen_targets: dict[tuple[str, str], int] = {}
    removed_obstacles: dict[str, int] = {}
    touched_obstacles: dict[str, int] = {}
    seen_pitch_or_gcr: int | None = None

    for idx, raw in enumerate(ops):
        path = f"edit.ops[{idx}]"
        if not isinstance(raw, dict) or not _is_nonempty_str(raw.get("op")):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "invalid_edit: each op requires a string 'op' field."))
            continue
        op_name = raw["op"]
        if op_name not in _ALLOWED_OPS:
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    f"{path}.op",
                    f"invalid_edit: unsupported op {op_name!r}; supported ops: {sorted(_ALLOWED_OPS)}.",
                )
            )
            continue
        req = _ALLOWED_OPS[op_name]
        opt = _OPTIONAL_KEYS.get(op_name, set())
        keys = set(raw)
        if not req.issubset(keys) or not keys.issubset(req | opt):
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    path,
                    f"invalid_edit: op {op_name!r} requires keys {sorted(req)} (optional: {sorted(opt)}), got {sorted(keys)}.",
                )
            )
            continue

        # Type & range checks
        if op_name == "set_module" and not _is_nonempty_str(raw["module_id"]):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.module_id", "invalid_edit: module_id must be a non-empty string."))
        elif op_name == "set_inverter" and not _is_nonempty_str(raw["inverter_id"]):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.inverter_id", "invalid_edit: inverter_id must be a non-empty string."))
        elif op_name == "set_target_dc_kw" and (not _is_strict_num(raw["target_dc_kw"]) or float(raw["target_dc_kw"]) <= 0):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.target_dc_kw", "invalid_edit: target_dc_kw must be a finite positive number."))
        elif op_name == "set_tilt":
            if not _is_strict_num(raw["tilt_deg"]) or not (0.0 <= float(raw["tilt_deg"]) <= 90.0):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.tilt_deg", "invalid_edit: tilt_deg must be in [0, 90]."))
            if "table" in raw and not _is_nonempty_str(raw["table"]):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.table", "invalid_edit: table must be a non-empty string."))
        elif op_name == "set_azimuth":
            if not _is_strict_num(raw["azimuth_deg"]) or not (-180.0 <= float(raw["azimuth_deg"]) <= 180.0):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.azimuth_deg", "invalid_edit: azimuth_deg must be in [-180, 180]."))
            if "table" in raw and not _is_nonempty_str(raw["table"]):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.table", "invalid_edit: table must be a non-empty string."))
        elif op_name == "set_row_pitch" and (not _is_strict_num(raw["pitch_m"]) or float(raw["pitch_m"]) <= 0):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.pitch_m", "invalid_edit: pitch_m must be a finite positive number."))
        elif op_name == "set_gcr" and (not _is_strict_num(raw["gcr"]) or not (0.1 < float(raw["gcr"]) < 0.95)):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.gcr", "invalid_edit: gcr must be in (0.1, 0.95)."))
        elif op_name == "set_slot_policy" and raw["slot_policy"] not in ("auto", "locked", "allow_empty_slots"):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.slot_policy", "invalid_edit: slot_policy must be auto, locked, or allow_empty_slots."))
        elif op_name == "set_wiring_mode" and raw["wiring_mode"] not in ("existing", "shade_aware_native"):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.wiring_mode", "invalid_edit: wiring_mode must be existing or shade_aware_native."))
        elif op_name == "set_obstacle_height":
            if not _is_nonempty_str(raw["obstacle"]):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.obstacle", "invalid_edit: obstacle name must be a non-empty string."))
            if not _is_strict_num(raw["height_m"]) or float(raw["height_m"]) <= 0:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.height_m", "invalid_edit: height_m must be a finite positive number."))
        elif op_name == "remove_obstacle" and not _is_nonempty_str(raw["obstacle"]):
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.obstacle", "invalid_edit: obstacle name must be a non-empty string."))
        elif op_name == "add_obstacle":
            if not isinstance(raw["obstacle"], dict) or not _is_nonempty_str(raw["obstacle"].get("name")):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.obstacle", "invalid_edit: add_obstacle requires an obstacle object with a non-empty 'name'."))
                continue

        # Conflict checks
        if op_name in ("set_row_pitch", "set_gcr"):
            if seen_pitch_or_gcr is not None:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        f"conflicting_ops: {op_name} conflicts with edit.ops[{seen_pitch_or_gcr}] (cannot set pitch/gcr twice).",
                    )
                )
            else:
                seen_pitch_or_gcr = idx
        elif op_name in ("set_obstacle_height", "remove_obstacle", "add_obstacle"):
            oname = raw["obstacle"]["name"] if op_name == "add_obstacle" else raw["obstacle"]
            if not _is_nonempty_str(oname):
                continue  # Already diagnosed above; invalid names are not conflict targets.
            if oname in removed_obstacles or (op_name == "remove_obstacle" and oname in touched_obstacles):
                prev = removed_obstacles.get(oname, touched_obstacles.get(oname))
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        f"conflicting_ops: {op_name} on obstacle {oname!r} conflicts with edit.ops[{prev}].",
                    )
                )
            elif (op_name, oname) in seen_targets:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        f"conflicting_ops: duplicate {op_name} on obstacle {oname!r} (first set at edit.ops[{seen_targets[(op_name, oname)]}]).",
                    )
                )
            else:
                seen_targets[(op_name, oname)] = idx
                touched_obstacles[oname] = idx
                if op_name == "remove_obstacle":
                    removed_obstacles[oname] = idx
        else:
            scope_key = str(raw.get("table", "*"))
            if (op_name, scope_key) in seen_targets:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        f"conflicting_ops: duplicate {op_name} on target {scope_key!r} (first set at edit.ops[{seen_targets[(op_name, scope_key)]}]).",
                    )
                )
            else:
                seen_targets[(op_name, scope_key)] = idx

    return (digest.strip() if isinstance(digest, str) else None), ops, diags


def _normalize_azim(deg: float) -> float:
    val = float(deg)
    return -180.0 if abs(val - 180.0) < 1e-9 else val


def apply_ops_to_ground_spec(
    base_spec: dict[str, Any],
    ops: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[ModelingDiagnostic]]:
    """Apply validated semantic edit ops to a deep copy of a simulate_design spec."""
    patched = copy.deepcopy(base_spec)
    patched.pop("edit", None)
    patched.pop("expected_design_digest", None)
    diags: list[ModelingDiagnostic] = []

    for idx, op in enumerate(ops):
        path = f"edit.ops[{idx}]"
        kind = op["op"]
        if kind == "set_module":
            mod = dict(patched.get("module") or {})
            mod["file_name"] = op["module_id"].strip()
            mod.pop("manufacturer", None)
            mod.pop("model", None)
            patched["module"] = mod
        elif kind == "set_inverter":
            inv = dict(patched.get("inverter") or {})
            inv["file_name"] = op["inverter_id"].strip()
            inv.pop("manufacturer", None)
            inv.pop("model", None)
            patched["inverter"] = inv
        elif kind == "set_target_dc_kw":
            patched["target_dc_kw"] = float(op["target_dc_kw"])
        elif kind == "set_tilt":
            if "table" in op:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        f"{path}.table",
                        "setting_not_editable: ground simulate_design does not support per-table tilt overrides; omit 'table' to edit field tilt.",
                    )
                )
                continue
            gl_cur = patched.get("ground_layout") or {}
            if gl_cur.get("pvc_name"):
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        "setting_not_editable: tilt cannot be patched on an imported .pvc 3D scene.",
                    )
                )
                continue
            if patched.get("scope") == "ground_tracker":
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        "setting_not_editable: set_tilt is not applicable to single-axis tracker fields.",
                    )
                )
                continue
            patched["tilt"] = float(op["tilt_deg"])
        elif kind == "set_azimuth":
            if "table" in op:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        f"{path}.table",
                        "setting_not_editable: ground simulate_design does not support per-table azimuth overrides; omit 'table' to edit field azimuth.",
                    )
                )
                continue
            gl_cur = patched.get("ground_layout") or {}
            if gl_cur.get("pvc_name"):
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        "setting_not_editable: azimuth cannot be patched on an imported .pvc 3D scene.",
                    )
                )
                continue
            if patched.get("scope") == "ground_tracker":
                gl = dict(patched.get("ground_layout") or {})
                gl["axis_azimuth_deg"] = _normalize_azim(float(op["azimuth_deg"]))
                patched["ground_layout"] = gl
            else:
                patched["azimuth"] = _normalize_azim(float(op["azimuth_deg"]))
        elif kind == "set_row_pitch":
            gl = dict(patched.get("ground_layout") or {})
            if gl.get("pvc_name"):
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        path,
                        "setting_not_editable: row pitch cannot be patched on an imported .pvc 3D scene.",
                    )
                )
                continue
            gl["pitch_m"] = float(op["pitch_m"])
            patched["ground_layout"] = gl
        elif kind == "set_gcr":
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    path,
                    "setting_not_editable: ground simulate_design uses ground_layout.pitch_m; use set_row_pitch instead of set_gcr.",
                )
            )
        elif kind == "set_slot_policy":
            auto_sz = dict(patched.get("auto_sizing") or {})
            auto_sz["slot_policy"] = op["slot_policy"]
            patched["auto_sizing"] = auto_sz
        else:
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    path,
                    f"setting_not_editable: op {kind!r} is only supported on rooftop house tasks, not ground simulate_design.",
                )
            )
    if diags:
        return None, diags
    return patched, []


def apply_ops_to_house_request(
    base_req: dict[str, Any],
    ops: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[ModelingDiagnostic]]:
    """Apply validated semantic edit ops to a deep copy of a run_house_task request."""
    patched = copy.deepcopy(base_req)
    patched.pop("edit", None)
    diags: list[ModelingDiagnostic] = []

    base_obstacles = list(base_req.get("obstacles") or [])
    new_obstacles = copy.deepcopy(base_obstacles)

    def _find_obstacle_idx(name: str, path: str) -> int | None:
        matches = [i for i, item in enumerate(new_obstacles) if isinstance(item, dict) and item.get("name") == name]
        if not matches:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.obstacle", f"target_not_found: no obstacle named {name!r}."))
            return None
        if len(matches) > 1:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.obstacle", f"target_ambiguous: {len(matches)} obstacles match {name!r}."))
            return None
        return matches[0]

    for idx, op in enumerate(ops):
        path = f"edit.ops[{idx}]"
        kind = op["op"]
        if kind == "set_module":
            if patched.get("source_project") is not None:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: set_module requires zero-template house synthesis (cannot override source_project PAN)."))
                continue
            patched["pan_name"] = op["module_id"].strip()
        elif kind == "set_inverter":
            if patched.get("source_project") is not None:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: set_inverter requires zero-template house synthesis (cannot override source_project OND)."))
                continue
            patched["ond_name"] = op["inverter_id"].strip()
        elif kind == "set_wiring_mode":
            patched["wiring_mode"] = op["wiring_mode"]
            if op["wiring_mode"] == "shade_aware_native":
                patched.pop("string_layout", None)
        elif kind == "set_obstacle_height":
            oi = _find_obstacle_idx(op["obstacle"], path)
            if oi is None:
                continue
            obs = new_obstacles[oi]
            okind = obs.get("kind")
            if okind in ("wall", "building"):
                obs["height_m"] = float(op["height_m"])
            elif okind == "tree":
                obs["top_height_m"] = float(op["height_m"])
            else:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, f"setting_not_editable: cannot edit height_m on obstacle kind {okind!r}."))
        elif kind == "remove_obstacle":
            oi = _find_obstacle_idx(op["obstacle"], path)
            if oi is not None:
                new_obstacles.pop(oi)
        elif kind == "add_obstacle":
            obs = copy.deepcopy(op["obstacle"])
            oname = obs["name"]
            if any(isinstance(x, dict) and x.get("name") == oname for x in new_obstacles):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.obstacle", f"conflicting_ops: obstacle {oname!r} already exists."))
                continue
            new_obstacles.append(obs)
        elif kind in ("set_tilt", "set_azimuth", "set_row_pitch", "set_gcr", "set_target_dc_kw"):
            if "table" in op:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f"{path}.table", f"setting_not_editable: per-table {kind} is not supported on house auto_layout; omit 'table'."))
                continue
            auto_l = patched.get("auto_layout")
            if not isinstance(auto_l, dict):
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, f"setting_not_editable: {kind} on house tasks requires auto_layout (explicit mesh roof tables inherit fixed roof geometry)."))
                continue
            is_flush = auto_l.get("mode") == "roof_flush"
            if kind == "set_tilt":
                if is_flush:
                    diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: flush-mounted roof tables cannot be tilted independently of the roof."))
                    continue
                auto_l["tilt_deg"] = float(op["tilt_deg"])
            elif kind == "set_azimuth":
                if is_flush:
                    diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: flush-mounted roof tables inherit roof azimuth."))
                    continue
                if auto_l.get("auto_optimize_azimuth") is True:
                    diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: set_azimuth conflicts with auto_layout.auto_optimize_azimuth=true."))
                    continue
                auto_l["azimuth_deg"] = _normalize_azim(float(op["azimuth_deg"]))
            elif kind == "set_row_pitch":
                if is_flush:
                    diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: row pitch is not applicable to roof_flush layout."))
                    continue
                auto_l["pitch_m"] = float(op["pitch_m"])
                auto_l.pop("gcr", None)
            elif kind == "set_gcr":
                if is_flush:
                    diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, "setting_not_editable: GCR is not applicable to roof_flush layout."))
                    continue
                auto_l["gcr"] = float(op["gcr"])
                auto_l.pop("pitch_m", None)
            elif kind == "set_target_dc_kw":
                auto_l["target_dc_kw"] = float(op["target_dc_kw"])
        else:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, path, f"setting_not_editable: op {kind!r} is not supported on house tasks."))

    if diags:
        return None, diags
    if new_obstacles:
        patched["obstacles"] = new_obstacles
    else:
        patched.pop("obstacles", None)
    return patched, []


def build_engineering_diff(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    ops_applied: list[int],
    orientation_changes: list[dict[str, Any]] | None = None,
    obstacle_changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a compact, concrete PV engineering diff comparing solved before vs after states."""
    return {
        "before": before,
        "after": after,
        "changed": before.get("design_digest") != after.get("design_digest"),
        "orientation_changes": list(orientation_changes or ()),
        "obstacle_changes": list(obstacle_changes or ()),
        "ops_applied": list(ops_applied),
    }


def diff_obstacles(before_obs: list[dict[str, Any]], after_obs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare obstacle specs by exact name and return sorted list of added/removed/modified entries."""
    b_map = {str(o["name"]): o for o in before_obs if isinstance(o, dict) and "name" in o}
    a_map = {str(o["name"]): o for o in after_obs if isinstance(o, dict) and "name" in o}
    changes: list[dict[str, Any]] = []
    for name in sorted(set(b_map) | set(a_map)):
        if name not in a_map:
            changes.append({"obstacle": name, "change": "removed", "before": b_map[name].get("height_m", b_map[name].get("top_height_m")), "after": None})
        elif name not in b_map:
            changes.append({"obstacle": name, "change": "added", "before": None, "after": a_map[name].get("height_m", a_map[name].get("top_height_m"))})
        elif b_map[name] != a_map[name]:
            changes.append({
                "obstacle": name,
                "change": "modified",
                "before": b_map[name].get("height_m", b_map[name].get("top_height_m")),
                "after": a_map[name].get("height_m", a_map[name].get("top_height_m")),
            })
    return changes
