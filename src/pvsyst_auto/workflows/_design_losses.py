"""Shared design loss validation, native VC0 routing (soiling, unavailability, DC wiring), and baseline disclosure."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
from typing import Any

from pvsyst_auto.energy.ageing import normalize_ageing_spec
from pvsyst_auto.energy.dc import _dc_profile, _format_res, _resolve_pan_stc, replace_soiling, soiling_state
from pvsyst_auto.energy.unavailability import (
    _materialize_random_periods,
    _validate_periods,
    _validate_random_settings,
    replace_system_unavailability,
    system_unavail_state,
)
from pvsyst_auto.pvobject import objects, replace_value
from pvsyst_auto.validation import is_finite_number as _is_number
from pvsyst_auto.workflows._pv_thermal import thermal_scope
from pvsyst_auto.workflows._wind_native import read_native_thermal, thermal_pair, write_native_thermal
from pvsyst_auto.workflows._dc_wiring import (
    apply_dc_wiring_resistance, normalize_dc_wiring,
)

CORE_LOSS_KEYS = frozenset(("LIDLoss", "PMismMPP", "ModuleQualityLoss", "UFactor", "wind_factor", "ageing"))
EXTENDED_LOSS_KEYS = frozenset(("soiling", "unavailability", "dc_wiring_loss_pct", "dc_wiring"))
DESIGN_LOSS_KEYS = CORE_LOSS_KEYS | EXTENDED_LOSS_KEYS


def _check_decimal_step(val: Any, label: str, *, minimum: float, maximum: float, inclusive_max: bool, quantum: str) -> float:
    if not _is_number(val):
        raise ValueError(f"{label} must be a strict finite number")
    fval = float(val)
    if fval < minimum or (fval > maximum if inclusive_max else fval >= maximum):
        bound = f"[{minimum:g}, {maximum:g}]" if inclusive_max else f"[{minimum:g}, {maximum:g})"
        raise ValueError(f"{label} must be within {bound}")
    try:
        dec = Decimal(str(val))
        if dec != dec.quantize(Decimal(quantum)):
            raise ValueError(f"{label} must use at most {quantum} increments")
    except InvalidOperation as exc:
        raise ValueError(f"{label} must be a finite decimal number") from exc
    return fval


def normalize_design_losses(losses: Any, *, allow_extended: bool = True) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Validate and normalize design losses into native update payloads and (field, message) issues."""
    parsed: dict[str, Any] = {
        "subarray_updates": {},
        "main_array_updates": {},
        "wind_factor": None,
        "ageing": None,
        "soiling": None,
        "unavailability": None,
        "dc_wiring_loss_pct": None,
        "dc_wiring": None,
        "explicit_keys": set(),
    }
    issues: list[tuple[str, str]] = []
    if losses is None:
        return parsed, issues
    if not isinstance(losses, dict):
        issues.append(("losses", "Provide an explicit supported loss object"))
        return parsed, issues
    allowed = DESIGN_LOSS_KEYS if allow_extended else CORE_LOSS_KEYS
    for key in sorted(set(losses) - allowed):
        issues.append((f"losses.{key}", "Unsupported loss parameter"))
    if allow_extended and losses.get("dc_wiring") is not None and losses.get("dc_wiring_loss_pct") is not None:
        issues.append(("losses.dc_wiring", "Choose either losses.dc_wiring or losses.dc_wiring_loss_pct"))
    for key, value in losses.items():
        if key not in allowed:
            continue
        parsed["explicit_keys"].add(key)
        if key == "wind_factor":
            try:
                _, wind = thermal_pair(losses.get("UFactor"), value)
                parsed["wind_factor"] = parsed["main_array_updates"][key] = wind
            except ValueError as exc:
                issues.append(("losses.wind_factor", str(exc)))
        elif key == "ageing":
            try:
                parsed["ageing"] = normalize_ageing_spec(value)
            except ValueError as exc:
                issues.append(("losses.ageing", str(exc)))
        elif key == "soiling":
            if isinstance(value, list):
                if len(value) != 12:
                    issues.append(("losses.soiling", "Monthly soiling requires exactly 12 percentage values (Jan..Dec)"))
                else:
                    try:
                        months = [_check_decimal_step(v, "losses.soiling", minimum=0.0, maximum=100.0, inclusive_max=True, quantum="0.1") for v in value]
                        parsed["soiling"] = {"mode": "monthly", "monthly_loss_pct": months}
                    except ValueError as exc:
                        issues.append(("losses.soiling", str(exc)))
            elif _is_number(value):
                try:
                    pct = _check_decimal_step(value, "losses.soiling", minimum=0.0, maximum=100.0, inclusive_max=True, quantum="0.1")
                    parsed["soiling"] = {"mode": "constant", "yearly_loss_pct": pct}
                except ValueError as exc:
                    issues.append(("losses.soiling", str(exc)))
            else:
                issues.append(("losses.soiling", "Provide a scalar percentage (0..100) or 12 monthly percentages"))
        elif key == "unavailability":
            if not isinstance(value, dict) or value.get("mode") not in ("none", "periods", "random"):
                issues.append(("losses.unavailability", "Provide unavailability with mode='none', 'periods', or 'random'"))
            else:
                mode = value["mode"]
                try:
                    if mode == "none":
                        if not set(value) <= {"mode", "periods"} or value.get("periods") is not None:
                            raise ValueError("Unavailability mode='none' does not accept periods or extra fields")
                        parsed["unavailability"] = {"mode": "none"}
                    elif mode == "periods":
                        if not set(value) <= {"mode", "periods"}:
                            raise ValueError("Unknown field in losses.unavailability")
                        _validate_periods(value.get("periods"))
                        parsed["unavailability"] = dict(value)
                    else:
                        cfg = _validate_random_settings(value)
                        _materialize_random_periods(cfg)
                        parsed["unavailability"] = dict(value)
                except ValueError as exc:
                    issues.append(("losses.unavailability", str(exc)))
        elif key == "dc_wiring":
            try:
                parsed["dc_wiring"] = normalize_dc_wiring(value)
            except ValueError as exc:
                issues.append(("losses.dc_wiring", str(exc)))
        elif key == "dc_wiring_loss_pct":
            try:
                parsed["dc_wiring_loss_pct"] = _check_decimal_step(
                    value, "losses.dc_wiring_loss_pct", minimum=0.0, maximum=99.0, inclusive_max=False, quantum="0.01"
                )
            except ValueError as exc:
                issues.append(("losses.dc_wiring_loss_pct", str(exc)))
        elif not _is_number(value):
            issues.append((f"losses.{key}", "Require a supported finite numeric loss parameter"))
        elif key == "UFactor":
            try:
                parsed["main_array_updates"][key] = _check_decimal_step(
                    value, "losses.UFactor", minimum=15, maximum=100, inclusive_max=True,
                    quantum="0.001" if "wind_factor" in losses else "0.1",
                )
            except ValueError as exc:
                issues.append(("losses.UFactor", str(exc)))
        else:
            parsed["subarray_updates"][key] = value
    return parsed, issues


def _find_section_bounds(lines: list[str], object_type: str) -> tuple[int, int] | None:
    for block in objects("".join(lines)):
        if block.object_type == object_type and block.line >= 1 and block.end_line >= block.line:
            return (block.line - 1, block.end_line - 1)
    return None


def apply_dc_wiring_loss_to_vc0_lines(
    lines: list[str],
    *,
    store: Any,
    loss_pct: float,
    require_readable_pan: bool = True,
    update_flags: bool = False,
    pan_name_override: str | None = None,
    capacity_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Rewrite RSCablagePC and PAN/string-derived RSCablageCh on every subarray in-place."""
    if update_flags:
        _, layout, nodes_by_sub = _dc_profile(store, lines)
        main, subs_by_id = layout[0], layout[1]
        sub_blocks = [subs_by_id[sid] for sid in sorted(subs_by_id)]
        main_flags_idx, main_flags_val = main.one("Flags")
        main_flags_int = int(main_flags_val[1:], 16) | 0x01800000
    else:
        parsed_blocks = objects("".join(lines))
        sub_blocks = [b for b in parsed_blocks if b.object_type == "pvSubArray"]
        nodes_by_sub = {}
        main_flags_idx = main_flags_int = None
    if not sub_blocks:
        raise ValueError("Variant contains no pvSubArray blocks for dc_wiring_loss_pct")

    comps = getattr(store, "components", None)
    pan_cache: dict[str, dict | None] = {}
    edits: list[tuple[int, int, list[str]]] = []
    if update_flags and main_flags_idx is not None and main_flags_int is not None:
        edits.append((main_flags_idx, main_flags_idx + 1, [replace_value(lines[main_flags_idx], f"${main_flags_int:08X}")]))
    sub_results: list[dict[str, Any]] = []
    pct_dec = Decimal(str(loss_pct)).quantize(Decimal("0.01"))
    for idx_sub, sub in enumerate(sub_blocks, start=1):
        sid = int(sub.one("SubArrayId")[1]) if "SubArrayId" in sub.fields else idx_sub
        n_mod = int(capacity_plan["series_modules"]) if (capacity_plan and len(sub_blocks) == 1) else int(float(sub.one("NModSerie")[1]))
        n_str = int(capacity_plan["string_count"]) if (capacity_plan and len(sub_blocks) == 1) else int(float(sub.one("NStringCh")[1]))
        pan_name = pan_name_override or sub.one("PVModule")[1]
        if pan_name not in pan_cache:
            pan_cache[pan_name] = _resolve_pan_stc(comps, pan_name) if comps is not None else None
        pinfo = pan_cache[pan_name]
        if pinfo is None:
            if require_readable_pan:
                raise ValueError(f"dc_wiring_loss_pct requires readable .PAN STC Vmp/Imp for {pan_name!r}")
            continue
        r_stc_mohm = (n_mod * pinfo["vmp_stc"] / (n_str * pinfo["imp_stc"])) * 1000.0
        res_dec = Decimal("0") if pct_dec == 0 else Decimal(f"{(float(pct_dec) / 100.0) * r_stc_mohm:.12g}")
        ch_str, pc_str = f"{res_dec:.3f}", f"{pct_dec:.2f}"
        if update_flags:
            sf_idx, sf_val = sub.one("Flags")
            sf_int = int(sf_val[1:], 16) | 0x01800005
            edits.append((sf_idx, sf_idx + 1, [replace_value(lines[sf_idx], f"${sf_int:08X}")]))
        rc_idx = sub.one("RSCablageCh")[0]
        rp_idx = sub.one("RSCablagePC")[0]
        edits.append((rc_idx, rc_idx + 1, [replace_value(lines[rc_idx], ch_str)]))
        edits.append((rp_idx, rp_idx + 1, [replace_value(lines[rp_idx], pc_str)]))
        if update_flags and sid in nodes_by_sub:
            res_str = _format_res(res_dec)
            for item in nodes_by_sub[sid]:
                if item["res_line"] is not None:
                    edits.append((item["res_line"], item["res_line"] + 1, [replace_value(lines[item["res_line"]], f"{res_str} m\u03a9")]))
        sub_results.append({"subarray_id": sid, "loss_pct": float(pct_dec), "resistance_mohm": round(float(res_dec), 3)})
    for start, end, repl in sorted(edits, key=lambda x: x[0], reverse=True):
        lines[start:end] = repl
    return {"loss_pct": float(pct_dec), "subarrays": sub_results}


def apply_design_losses_to_vc0_text(
    vc0_text: str,
    *,
    store: Any,
    parsed_losses: dict[str, Any],
    update_dc_flags: bool = False,
    pan_name_override: str | None = None,
    capacity_plan: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Apply extended native design losses to VC0 text in memory."""
    has_bom = vc0_text.startswith("\ufeff")
    body = vc0_text[1:] if has_bom else vc0_text
    lines = body.splitlines(keepends=True)
    meta: dict[str, Any] = {}
    if parsed_losses.get("wind_factor") is not None:
        pair = parsed_losses["main_array_updates"]
        body = write_native_thermal(body, u_factor=pair["UFactor"], wind_factor=pair["wind_factor"])
        lines = body.splitlines(keepends=True)
        meta["thermal"] = {"UFactor": pair["UFactor"], "UVFactor": pair["wind_factor"],
                           "effect_verified": False, **thermal_scope()}
    if parsed_losses.get("soiling") is not None:
        main_bounds = _find_section_bounds(lines, "pvMainArray")
        if main_bounds is None:
            raise ValueError("Synthesized variant lacks pvMainArray for soiling")
        meta["soiling"] = replace_soiling(lines, main_bounds, parsed_losses["soiling"])
    if parsed_losses.get("unavailability") is not None:
        sys_bounds = _find_section_bounds(lines, "pvSystem")
        if sys_bounds is None:
            raise ValueError("Synthesized variant lacks pvSystem for system unavailability")
        meta["unavailability"] = replace_system_unavailability(lines, sys_bounds, parsed_losses["unavailability"])
    if parsed_losses.get("dc_wiring") is not None:
        meta["dc_wiring"] = apply_dc_wiring_resistance(
            lines, store=store, resistances=parsed_losses["dc_wiring"],
            pan_name_override=pan_name_override, capacity_plan=capacity_plan,
        )
    elif parsed_losses.get("dc_wiring_loss_pct") is not None:
        meta["dc_wiring"] = apply_dc_wiring_loss_to_vc0_lines(
            lines, store=store, loss_pct=float(parsed_losses["dc_wiring_loss_pct"]),
            require_readable_pan=True, update_flags=update_dc_flags,
            pan_name_override=pan_name_override, capacity_plan=capacity_plan,
        )
    body = "".join(lines)
    if parsed_losses.get("dc_wiring") is not None:
        from pvsyst_auto.project.variant_updates import resolve_bom_prefix
        has_bom = bool(resolve_bom_prefix(store, vc0_text.encode("utf-8"), body))
    return ("\ufeff" if has_bom else "") + body, meta


def apply_template_dc_wiring_loss(
    store: Any, project: str, variant: str, expected_sha256: str, loss_pct: float | None,
    *, resistances: dict[str, Decimal] | None = None, expected_dc_wiring: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update DC wiring on a working template variant with SHA, cache-strip, and backup."""
    from pvsyst_auto.native.variant_cache import strip_result_cache

    path = store._path(project, variant)
    raw = store._read(path)
    before_sha = hashlib.sha256(raw).hexdigest()
    if before_sha != expected_sha256:
        raise ValueError("Working variant changed before applying DC wiring losses")
    prefix = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    _, lines = store._text(raw)
    if resistances is not None:
        if loss_pct is not None:
            raise ValueError("Choose one DC wiring loss mode")
        meta = apply_dc_wiring_resistance(lines, store=store, resistances=resistances)
        if expected_dc_wiring is not None and meta != expected_dc_wiring:
            raise ValueError("Configured DC resistance differs from the accepted preflight")
    elif loss_pct is not None:
        meta = apply_dc_wiring_loss_to_vc0_lines(lines, store=store, loss_pct=loss_pct, require_readable_pan=True, update_flags=True)
    else:
        raise ValueError("Choose one DC wiring loss mode")

    lines, cache_clear = strip_result_cache(lines)
    body = "".join(lines)
    if resistances is not None:
        from pvsyst_auto.project.variant_updates import resolve_bom_prefix
        prefix = resolve_bom_prefix(store, raw, body)
    candidate = prefix + body.encode("utf-8")
    store._text(candidate)
    backup = store._replace_checked(path, raw, candidate, prepare=lambda: store._backup(path, raw))
    new_sha = hashlib.sha256(candidate).hexdigest()
    return {
        "status": "updated",
        "before_sha256": before_sha,
        "sha256": new_sha,
        "backup_name": backup,
        **({"derived_cache": cache_clear} if cache_clear and any(cache_clear.values()) else {}),
        "dc_wiring": meta,
    }


def build_loss_baseline_disclosure(
    *,
    vc0_text: str | None = None,
    explicit_losses: dict[str, Any] | None = None,
    dc_wiring_readback: dict[str, Any] | None = None,
    origin: str = "synthesized",
) -> dict[str, Any]:
    """Build a compact disclosure of effective soiling, unavailability, ageing, and DC wiring losses from VC0 text."""
    exp = explicit_losses if isinstance(explicit_losses, dict) else {}
    wind = {"wind_source": "not_explicit", "effect_verified": False, **thermal_scope()}
    if "wind_factor" in exp:
        requested = thermal_pair(exp.get("UFactor"), exp["wind_factor"])
        if not vc0_text or read_native_thermal(vc0_text) != requested:
            raise ValueError("Native UFactor/UVFactor do not match the explicit thermal model")
        wind.update(wind_factor_w_m2_k_per_m_s=requested[1], wind_factor=requested[1], wind_source="explicit",
                    native_fields={"UFactor": requested[0], "UVFactor": requested[1]})
    elif "UFactor" in exp and not vc0_text:
        raise ValueError("Explicit UFactor requires native main-array readback")
    if not vc0_text:
        return {
            "soiling": {"mode": "unknown", "source": "unknown"},
            "unavailability": {"configured": None, "mode": "unknown", "source": "unknown"},
            "ageing": {"enabled": None, "source": "unknown"},
            "dc_wiring": {"loss_pct": None, "resistance_mohm": None, "source": "unknown"},
        }
    body = vc0_text[1:] if vc0_text.startswith("\ufeff") else vc0_text
    lines = body.splitlines(keepends=True)
    parsed_objs = objects("".join(lines))
    main_b = next(((b.line - 1, b.end_line - 1) for b in parsed_objs if b.object_type == "pvMainArray" and b.line >= 1 and b.end_line >= b.line), None)
    sys_b = next(((b.line - 1, b.end_line - 1) for b in parsed_objs if b.object_type == "pvSystem" and b.line >= 1 and b.end_line >= b.line), None)

    soil_raw = soiling_state(lines, main_b) if main_b is not None else {"mode": "unknown"}
    soil_src = "explicit" if "soiling" in exp else ("unknown" if soil_raw.get("mode") in (None, "unknown") or soil_raw.get("issue") else origin)
    soil_out: dict[str, Any] = {k: v for k, v in soil_raw.items() if k in ("mode", "yearly_loss_pct", "monthly_loss_pct")}
    soil_out["source"] = soil_src
    soil_is_zero = (
        soil_raw.get("mode") == "none"
        or (soil_raw.get("mode") == "constant" and float(soil_raw.get("yearly_loss_pct") or 0.0) == 0.0)
        or (soil_raw.get("mode") == "monthly" and all(float(v) == 0.0 for v in (soil_raw.get("monthly_loss_pct") or ())))
    )

    unav_raw = system_unavail_state(lines, sys_b) if sys_b is not None else {"configured": None}
    unav_src = "explicit" if "unavailability" in exp else ("unknown" if unav_raw.get("issue") or unav_raw.get("configured") is None else origin)
    periods = unav_raw.get("periods") if isinstance(unav_raw.get("periods"), list) else []
    sched_h = round(sum(float(p.get("duration") if p.get("duration") is not None else (p.get("duration_hours") or 0.0)) for p in periods if isinstance(p, dict)), 3)
    req_unav = exp.get("unavailability") if isinstance(exp.get("unavailability"), dict) else {}
    unav_mode = (
        "none" if unav_raw.get("configured") is False
        else ("random" if req_unav.get("mode") == "random" else ("periods" if unav_raw.get("configured") else "unknown"))
    )
    unav_out: dict[str, Any] = {
        "configured": unav_raw.get("configured"),
        "mode": unav_mode,
        "period_count": len(periods),
        "scheduled_hours": sched_h,
        "source": unav_src,
    }
    if req_unav.get("mode") == "random":
        unav_out["random_seed"] = req_unav.get("random_seed", 7)
        unav_out["time_fraction_note"] = "Scheduled unavailable time fraction does not equal lost energy percentage."
    unav_is_zero = unav_raw.get("configured") is False or len(periods) == 0

    age_blk = next((b for b in parsed_objs if b.object_type == "pvAgeing"), None)
    age_src = "explicit" if "ageing" in exp else origin
    if "ageing" in exp and isinstance(exp.get("ageing"), dict):
        req_age = exp["ageing"]
        age_enabled = bool(req_age.get("enabled", True))
        age_out: dict[str, Any] = {"enabled": age_enabled, "source": "explicit"}
        if age_enabled:
            age_out["simulation_year"] = int(req_age.get("simulation_year", 1))
    else:
        age_out = {"enabled": age_blk is not None, "source": age_src}
        if age_blk is not None and "Year" in age_blk.fields:
            try:
                age_out["simulation_year"] = int(float(age_blk.one("Year")[1]))
            except (ValueError, TypeError):
                pass

    subs = [b for b in parsed_objs if b.object_type == "pvSubArray"]
    pcts, ress = [], []
    for sb in subs:
        if "RSCablagePC" in sb.fields:
            try:
                pcts.append(round(float(sb.one("RSCablagePC")[1]), 2))
            except (ValueError, TypeError):
                pass
        if "RSCablageCh" in sb.fields:
            try:
                ress.append(round(float(sb.one("RSCablageCh")[1]), 3))
            except (ValueError, TypeError):
                pass
    dc_src = "explicit" if "dc_wiring_loss_pct" in exp or "dc_wiring" in exp else ("unknown" if not pcts and not ress else origin)
    dc_out: dict[str, Any] = {
        "loss_pct": pcts[0] if len(set(pcts)) == 1 else (pcts if pcts else None),
        "resistance_mohm": ress[0] if len(set(ress)) == 1 else (ress if ress else None),
        "source": dc_src,
    }

    modes = []
    for sub in subs:
        try:
            modes.append("percent" if int(sub.one("Flags")[1].removeprefix("$"), 16) & 1 else "resistance")
        except (ValueError, KeyError):
            modes.append("unknown")
    dc_out["saved_mode"] = modes[0] if len(set(modes)) == 1 else modes or None
    if "dc_wiring_loss_pct" in exp:
        dc_out["requested_mode"] = "percent"
        dc_out["conversion_basis"] = "PAN one-diode STC MPP, or nominal STC when solving the MPP is unavailable"
    if dc_wiring_readback is not None:
        dc_out.update(dc_wiring_readback)
        dc_out["requested_mode"] = "resistance"

    from pvsyst_auto.energy.system import ac_cabling_state
    from pvsyst_auto.project.circuit_core import transformer_state
    thermal = [float(b.one("UFactor")[1]) for b in parsed_objs if b.object_type == "pvMainArray" and "UFactor" in b.fields]
    if "UFactor" in exp and (not _is_number(exp["UFactor"]) or thermal != [exp["UFactor"]]):
        raise ValueError("Native UFactor differs from the explicit thermal model")
    if "wind_factor" not in exp and any(block.object_type == "pvMainArray" and "UVFactor" in block.fields
                                        for block in parsed_objs):
        saved_uc, saved_uv = read_native_thermal(vc0_text)
        wind.update(wind_factor_w_m2_k_per_m_s=saved_uv, wind_factor=saved_uv, wind_source=origin,
                    native_fields={"UFactor": saved_uc, "UVFactor": saved_uv})
    sub_losses = []
    for index, sub in enumerate(subs, 1):
        entries = {k: float(sub.one(k)[1]) for k in ("PMismMPP", "LIDLoss", "PQualityModU", "PQualityModI",
                   "PQualityModP", "RSCablagePC", "RSCablageCh") if k in sub.fields}
        iams = [b.one("IAMMode")[1] for b in parsed_objs if b.object_type == "pvIAM" and "IAMMode" in b.fields
                and sub.line < b.line < sub.end_line]
        sub_losses.append({"subarray": index, "fields": entries, "iam_mode": iams[0] if len(iams) == 1 else None,
                           "source": {k: "explicit" if ("ModuleQualityLoss" if k.startswith("PQuality") else k) in exp
                                      else dc_src if k.startswith("RSCablage") else origin for k in entries},
                           "iam_source": origin if iams else "unknown"})
    disclosure: dict[str, Any] = {
        "basis": "native_variant_fields", "effect_verified": False,
        "thermal": {**wind, "scope": "main_array", "u_factor_w_m2_k": thermal[0] if len(thermal) == 1 else None,
                    "source": "explicit" if "UFactor" in exp else origin if thermal else "unknown"},
        "subarrays": sub_losses, "field_units": {"PMismMPP":"%", "PQualityModU":"%", "PQualityModI":"%",
            "PQualityModP":"%", "LIDLoss":"%", "RSCablagePC":"%", "RSCablageCh":"mOhm"},
        "ac_cabling": {"source": origin, "scope":"inverter_output", **ac_cabling_state(lines)},
        "transformers": {"source": origin, "scope":"grid_connection", **transformer_state(lines)},
        "soiling": soil_out,
        "unavailability": unav_out,
        "ageing": age_out,
        "dc_wiring": dc_out,
    }
    if soil_is_zero and unav_is_zero:
        disclosure["note"] = "Soiling is 0% and no system outages are scheduled."
    return disclosure
