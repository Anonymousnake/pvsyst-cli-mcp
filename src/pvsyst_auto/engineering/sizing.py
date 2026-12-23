"""Uniform-MPPT capacity planning, manufacturer design envelopes, and PAN/OND sizing estimates."""
from __future__ import annotations
from typing import Any

from functools import partial
import math
from pathlib import Path
import re
from pvsyst_auto.engineering._sizing_basis import sizing_basis, provenance

from pvsyst_auto.pvobject import objects, pan_validation_fields, replace_value, root_block
from pvsyst_auto.components.store import electrical_inventory
from pvsyst_auto.engineering.asymmetric_sizing import search_asymmetric_mppt
from pvsyst_auto.engineering.component_limits import (
    DEFAULT_BETA_VOC_PCT_PER_C, DEFAULT_BETA_VMP_PCT_PER_C, DEFAULT_ALPHA_ISC_PCT_PER_C,
    _inspect_ond_mppt_limits, _resolve_loose_component, _infer_beta_voc_pct,
)
from pvsyst_auto.project.circuit import circuit_nodes, inventory, positive_integer, resize_capacity
from pvsyst_auto.validation import (
    append_issue as _issue, append_warning as _warn, finite_number as _finite,
    is_finite_number as _is_number, is_printable_text,
)
from pvsyst_auto.validation import NATIVE_TEXT_OR_SEED

from pvsyst_auto.engineering._sizing_helpers import (
    NUMBERS, CAPACITY_NUMBERS, _CRYSTALLINE_PAN, _SUPPORTED_EXPLICIT_PAN, _capacity_technology,
    VOLTAGE_UNITS, CURRENT_UNITS, MIN_TEMPERATURE_C, MAX_TEMPERATURE_C, MIN_PCT_SLOPE,
    MIN_VOLT_SLOPE_PER_DEGC, MAX_TEXT, REQUEST_KEYS, TEMPERATURE_KEYS, ENVELOPE_KEYS,
    IRRADIANCE_KEYS, MODULE_STC, INVERTER_REFERENCE, COEFFICIENT_KEYS, LIMIT_KEYS, FORMULAS,
    _is_text, DECLARATION_KEYS, LIMIT_UNITS, ENVELOPE_UNITS, _declaration, _check_number,
    _check_source, _coefficient, _max_temperature_factor, _declared_limit, _read_declared,
    _req_positive, prepare_design_envelope,
)


def _require_crystalline_estimate(pan_fields):
    technologies = pan_fields.get("Technol", [])
    if technologies == ["mtCIS"]:
        raise ValueError("mtCIS requires a full explicit capacity envelope: cold Voc, cold/hot Vmp, "
                         "module and per-MPPT operating/short-circuit currents, temperatures and voltage standard")
    if len(technologies) != 1 or technologies[0] not in _CRYSTALLINE_PAN:
        raise ValueError("Automatic envelope estimation requires a PAN declaring mtSiMono or mtSiPoly")


def _candidate_inverter_counts(ideal: float, *, need_even_count: bool) -> set[int]:
    if not need_even_count:
        return {min(10000, max(1, math.floor(ideal))), min(10000, max(1, math.ceil(ideal)))}
    lo = max(2, (math.floor(ideal) // 2) * 2)
    hi = min(10000, max(2, math.ceil(ideal / 2.0) * 2))
    return {lo, hi}


def plan_capacity(store, lines, array_id, pan, inverter, request, *, require_even_strings: bool = False):
    """Plan uniform MPPT series/parallel/inverter counts against declared bounds."""
    result = {"status": "blocked", "issues": []}
    def issue(field, message):
        result["issues"].append({"field": "capacity." + field, "message": message})
    allowed = {*NUMBERS, "min_dc_ac_ratio", "capacity_tolerance_pct", "voltage_standard", "design_basis", "allow_asymmetric_mppt"}
    if not isinstance(request, dict):
        issue("request", "Use a capacity object")
        return result
    for key in request.keys() - allowed:
        issue(key, "Unknown capacity input")
    for name in (*NUMBERS, "voltage_standard", "design_basis"):
        if request.get(name) is None or request.get(name) == "":
            issue(name, "Required design input is missing; no value is inferred")
    values = {**request, "capacity_tolerance_pct": request.get("capacity_tolerance_pct", 5)}
    allow_asym_raw = values.get("allow_asymmetric_mppt", False)
    allow_asym = False if allow_asym_raw is None else allow_asym_raw
    if type(allow_asym) is not bool:
        issue("allow_asymmetric_mppt", "Use a strict boolean for allow_asymmetric_mppt")
    for name in (*NUMBERS, "capacity_tolerance_pct"):
        value = values.get(name)
        if value is None and name == "capacity_tolerance_pct":
            issue(name, "Use a finite strict numeric tolerance, not null")
        elif value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            issue(name, "Use a finite strict numeric value")
    min_ratio = values.get("min_dc_ac_ratio")
    if min_ratio is not None and (isinstance(min_ratio, bool) or not isinstance(min_ratio, (int, float)) or not math.isfinite(min_ratio) or min_ratio <= 0):
        issue("min_dc_ac_ratio", "Use a positive finite numeric min_dc_ac_ratio")
    if result["issues"]:
        return result
    for name in NUMBERS:
        if not name.startswith("design_") and values[name] <= 0:
            issue(name, "Design magnitudes must be positive")
    if min_ratio is not None and min_ratio > values["max_dc_ac_ratio"]:
        issue("min_dc_ac_ratio", "min_dc_ac_ratio must not exceed max_dc_ac_ratio")
    if not 0 <= values["capacity_tolerance_pct"] <= 20:
        issue("capacity_tolerance_pct", "Use 0..20 percent")
    if values["voltage_standard"] not in ("IEC", "UL"):
        issue("voltage_standard", "Explicitly choose IEC or UL")
    basis = values["design_basis"]
    if not isinstance(basis, str) or not basis.strip() or len(basis) > 2000 or not basis.isprintable():
        issue("design_basis", "Provide a printable source/method for the declared design envelope, up to 2000 characters")
    if not (-100 <= values["design_min_temperature_c"] <= values["design_min_operating_temperature_c"] <= values["design_max_operating_temperature_c"] <= 150):
        issue("design_min_temperature_c", "Require -100 <= ambient minimum <= operating minimum <= operating maximum <= 150 degC")
    if not values["hot_vmp_v"] <= values["cold_vmp_v"] <= values["cold_voc_v"]:
        issue("cold_voc_v", "Require positive hot Vmp <= cold operating Vmp <= minimum-temperature Voc")
    if values["module_max_short_circuit_current_a"] < values["module_max_operating_current_a"]:
        issue("module_max_short_circuit_current_a", "Short-circuit envelope must cover operating-current envelope")
    if values["mppt_max_short_circuit_current_a"] < values["mppt_max_operating_current_a"]:
        issue("mppt_max_short_circuit_current_a", "Short-circuit rating must cover operating-current rating")
    if result["issues"]:
        return result
    try:
        arrays, system = store._sections(lines)
        if len(arrays) != 1 or array_id not in arrays:
            raise ValueError("Capacity planning requires one subarray")
        store._require_no_geometry(lines, require_shading_section=True)
        bounds = arrays[array_id]
        root = root_block(lines, bounds)
        raw_flags = root.one("Flags")[1]
        if not re.fullmatch(r"\$[0-9a-fA-F]{1,8}", raw_flags):
            raise ValueError("Require explicit hexadecimal subarray Flags")
        flags = int(raw_flags[1:], 16)
        types = store._field_indices(lines, system, "SystemType") if system is not None else []
        if len(types) != 1 or lines[types[0]].split("=", 1)[1].strip() != "Grid":
            raise ValueError("Capacity planning requires a Grid system")
        if (root.one("NStrOrient1")[1] != root.one("NStringCh")[1]
                or any(k.startswith("NStrOrient") and k != "NStrOrient1" and root.one(k)[1] != "0" for k in root.fields)):
            raise ValueError("Require all strings in the common fixed plane")
        if (root.one("Version")[1] not in NATIVE_TEXT_OR_SEED or not flags & 0x400
                or flags & 0x100 or root.one("PowerSharingInverterId")[1] != "-1"):
            raise ValueError("Require verified independent MPPT mode with disabled power sharing")
        plane = positive_integer(root.one("NoOrientation")[1], "NoOrientation")
        store._ordinary_fixed_plane(lines, store._orientation(lines, plane))
        if inventory(lines, arrays)["counts_valid"] is not True:
            raise ValueError("Require complete consistent grid counts")

        def walk(node):
            yield node
            for child in node.children:
                yield from walk(child)

        groups = [node for top in circuit_nodes(lines) for node in walk(top) if node.kind == "InverterNode"]
        if len(groups) != 1 or len(groups[0].children) != 1 or groups[0].children[0].kind != "MPPTNode":
            raise ValueError("Require one exclusive homogeneous inverter group and one repeatable MPPT branch")
        group, port = groups[0], groups[0].children[0]
        if len(port.children) != 1 or port.children[0].kind != "StringNode":
            raise ValueError("Require one homogeneous parallel-string leaf per MPPT")
        leaf = port.children[0]
        if "SEIsHeterogeneousString" in root.fields and root.one("SEIsHeterogeneousString")[1].rstrip(",") != "False":
            raise ValueError("Heterogeneous/optimizer string declarations require separate design handling")
        if any(inverter.get("modes", {}).get(k) != v for k, v in (("ModeOper", "MPPT"), ("CompPMax", "Lim"), ("CompVMax", "Lim"))):
            raise ValueError("Require explicitly declared MPPT operation and Lim voltage/power modes")
        ports = positive_integer(port.one("NElements", "1"), "MPPT multiplicity")
        old_inv = positive_integer(group.one("NElements", "1"), "Inverter multiplicity")
        old_leaf = positive_integer(leaf.one("NElements", "1"), "String multiplicity")
        old_series = positive_integer(root.one("NModSerie")[1], "Series modules")

        def declared(name):
            item = inverter["fields"][name]
            if item["status"] != "declared":
                raise ValueError(f"Require a positive declared inverter {name}")
            return item["value"]

        if ports != declared("NbMPPT"):
            raise ValueError("Template must populate every hardware MPPT; partial power budgets are not inferred")
        voltage_min, voltage_max, absolute_max = (declared(n) for n in ("VMppMin", "VMPPMax", "VAbsMax"))
        ac_kw = declared("PNomConv")
        technologies = pan.get("Technol", [])
        _capacity_technology(technologies[0] if len(technologies) == 1 else None)
        if (len(pan.get("GRef", [])) != 1 or len(pan.get("TRef", [])) != 1
                or float(pan["GRef"][0]) != 1000 or float(pan["TRef"][0]) != 25):
            raise ValueError("Require PAN with GRef=1000 W/m2 and TRef=25 degC")
        module_limit_values = pan.get("VMax" + values["voltage_standard"], [])
        if len(module_limit_values) != 1:
            raise ValueError("Require one PAN module-system voltage rating for the selected standard")
        module_limit, module_kw = float(module_limit_values[0]), float(pan["PNom"][0]) / 1000
        if not all(math.isfinite(v) and v > 0 for v in (module_limit, module_kw)):
            raise ValueError("Require finite positive module-system voltage and power")
        if (values["design_min_operating_temperature_c"] <= 25 <= values["design_max_operating_temperature_c"]
                and not values["hot_vmp_v"] <= float(pan["Vmp"][0]) <= values["cold_vmp_v"]):
            raise ValueError("Declared operating-voltage envelope must cover PAN reference Vmp when TRef is in range")
        if values["design_min_temperature_c"] <= 25 <= values["design_max_operating_temperature_c"] and values["cold_voc_v"] < float(pan["Voc"][0]):
            raise ValueError("Declared maximum Voc must cover PAN reference Voc")
        if values["module_max_operating_current_a"] < float(pan["Imp"][0]) or values["module_max_short_circuit_current_a"] < float(pan["ISC"][0]):
            raise ValueError("Declared module current envelopes must cover PAN reference-point currents")
        max_leaf = int(min(100, values["mppt_max_operating_current_a"] / values["module_max_operating_current_a"],
                           values["mppt_max_short_circuit_current_a"] / values["module_max_short_circuit_current_a"]))
        candidates = []
        for series in range(1, 101):
            if (series * values["hot_vmp_v"] < voltage_min or series * values["cold_vmp_v"] > voltage_max
                    or series * values["cold_voc_v"] > min(absolute_max, module_limit)):
                continue
            for parallel in range(1, max_leaf + 1):
                if "NElements" not in leaf.fields and parallel != old_leaf:
                    continue
                per_inverter = series * ports * parallel * module_kw
                if (not math.isfinite(per_inverter) or per_inverter <= 0 or per_inverter / ac_kw > values["max_dc_ac_ratio"]
                        or (min_ratio is not None and per_inverter / ac_kw < min_ratio)):
                    continue
                ideal = min(10000, max(1, values["target_dc_kw"] / per_inverter))
                for count in _candidate_inverter_counts(ideal, need_even_count=require_even_strings and (ports * parallel) % 2 != 0):
                    if "NElements" not in group.fields and count != old_inv:
                        continue
                    if require_even_strings and (count * ports * parallel) % 2 != 0:
                        continue
                    power = per_inverter * count
                    error = abs(power - values["target_dc_kw"]) / values["target_dc_kw"] * 100
                    if error <= values["capacity_tolerance_pct"] + 1e-9:
                        candidates.append(((round(error, 9), count, abs(series - old_series), series, parallel), series, parallel, count, power))
        if not candidates:
            feasible_s = [
                s for s in range(1, 101)
                if (s * values["hot_vmp_v"] >= voltage_min and s * values["cold_vmp_v"] <= voltage_max
                    and s * values["cold_voc_v"] <= min(absolute_max, module_limit))
            ]
            asym = (
                search_asymmetric_mppt(
                    target_dc_kw=values["target_dc_kw"], tol=values["capacity_tolerance_pct"], module_kw=module_kw,
                    ac_kw=ac_kw, ports=ports, feasible_series=feasible_s, max_parallel=max_leaf, min_ratio=min_ratio,
                    max_ratio=values["max_dc_ac_ratio"], ref_series=old_series,
                )
                if allow_asym and "NElements" in leaf.fields and "NElements" in group.fields
                else None
            )
            if asym is not None and require_even_strings and asym["total_strings"] % 2 != 0:
                asym = None
            if asym is None:
                raise ValueError("No supported integral plan meets the declared voltage/current/ratio/tolerance bounds; explicit editable node counts may be required")
            s_win, c_win, tot_str, max_s, inst_dc = asym["series"], asym["count"], asym["total_strings"], asym["max_strings_per_mppt"], asym["installed_dc"]
            result.update(
                status="ready", design=values, asymmetric_mppt=True, subarray_allocations=asym["allocations"],
                series_modules=s_win, parallel_strings_per_mppt=None, mppt_per_inverter=ports, inverter_count=c_win,
                string_count=tot_str, module_count=tot_str * s_win, installed_dc_kw=inst_dc,
                installed_ac_kw=asym["installed_ac"], dc_ac_ratio=asym["ratio"],
                capacity_error_pct=(inst_dc - values["target_dc_kw"]) / values["target_dc_kw"] * 100 + 0.0, steps=[],
                checks={"hot_string_vmp_v": s_win * values["hot_vmp_v"], "cold_string_vmp_v": s_win * values["cold_vmp_v"],
                        "cold_string_voc_v": s_win * values["cold_voc_v"], "inverter_absolute_max_v": absolute_max,
                        "module_system_max_v": module_limit, "mppt_operating_current_a": max_s * values["module_max_operating_current_a"],
                        "mppt_short_circuit_current_a": max_s * values["module_max_short_circuit_current_a"]},
                search_bounds={"series_modules": [1, 100], "parallel_strings_per_mppt": [1, 100], "inverter_count": [1, 10000]},
                selection="asymmetric MPPT remainder fallback: capacity error rounded to 1e-9 percent, then fewer inverters, then series closest to template",
            )
            return result
        _, series, parallel, count, power = min(candidates)
        strings, candidate, steps = count * ports * parallel, lines.copy(), []
        if count != old_inv:
            resize_capacity(candidate, arrays, array_id, target_inverters=count)
            steps.append({"NInverter": count})
        if strings != old_leaf * ports * count:
            resize_capacity(candidate, arrays, array_id, target_strings=strings)
            steps.append({"NStringCh": strings})
        if series != old_series:
            index, = store._field_indices(candidate, bounds, "NModSerie")
            candidate[index] = replace_value(candidate[index], str(series))
            steps.append({"NModSerie": series})
        final = inventory(candidate, arrays)
        if final["counts_valid"] is not True or final["subarrays"][0]["declared_module_count"] != strings * series:
            raise ValueError("Planned serialized counts do not match the intended capacity")
        result.update(status="ready", design=values, series_modules=series, parallel_strings_per_mppt=parallel,
            mppt_per_inverter=ports, inverter_count=count, string_count=strings, module_count=strings * series,
            installed_dc_kw=power, installed_ac_kw=count * ac_kw, dc_ac_ratio=power / (count * ac_kw),
            capacity_error_pct=(power - values["target_dc_kw"]) / values["target_dc_kw"] * 100 + 0.0, steps=steps,
            checks={"hot_string_vmp_v": series * values["hot_vmp_v"], "cold_string_vmp_v": series * values["cold_vmp_v"],
                    "cold_string_voc_v": series * values["cold_voc_v"], "inverter_absolute_max_v": absolute_max,
                    "module_system_max_v": module_limit, "mppt_operating_current_a": parallel * values["module_max_operating_current_a"],
                    "mppt_short_circuit_current_a": parallel * values["module_max_short_circuit_current_a"]},
            search_bounds={"series_modules": [1, 100], "parallel_strings_per_mppt": [1, 100], "inverter_count": [1, 10000]},
            selection="capacity error rounded to 1e-9 percent, then fewer inverters, then series closest to template")
    except (ValueError, KeyError) as exc:
        issue("template_or_components", str(exc))
    return result

# --------------------------------------------------------------------- sizing assistant
_OPTIONAL_PAN_TEMP_WARNINGS = frozenset({
    "Missing verified field: MuISC",
    "Missing verified field: muVocSpec",
})


def _resolve_sizing_component(components, kind: str, filename: str) -> tuple[Path, str, str]:
    try:
        return _resolve_loose_component(components, kind, filename)
    except ValueError as exc:
        if kind != "PAN" or not str(exc).startswith("Incomplete template: ") or components is None:
            raise
        for library in ("workspace", "builtin"):
            if library == "builtin" and getattr(components, "builtin", None) is None:
                continue
            path = components._path("PAN", filename, library)
            if not path.is_file():
                continue
            raw = components._read(path)
            info = components._inspect("PAN", raw)
            warnings = info.get("warnings") or []
            if (
                info.get("format") == "text"
                and not info.get("structural_errors")
                and not info.get("known_value_errors")
                and warnings
                and set(warnings) <= _OPTIONAL_PAN_TEMP_WARNINGS
            ):
                return path, library, raw.decode("utf-8-sig")
            raise
        raise


def _infer_alpha_isc_pct(
    pan_fields: dict, isc: float, caller_pct: float | None, assumptions: list[str],
) -> tuple[float, str]:
    if caller_pct is not None:
        val = _finite(caller_pct, "alpha_isc_pct_per_c", minimum=0.0, maximum=0.3)
        assumptions.append(f"alpha_isc={val:.3f} %/degC (caller-supplied)")
        return val, "caller"
    raw_list = pan_fields.get("MuISC")
    if raw_list is None:
        raw_list = pan_fields.get("muISC") or []
    if len(raw_list) == 1 and math.isfinite(isc) and isc > 0:
        try:
            raw_val = float(raw_list[0])
            if math.isfinite(raw_val) and raw_val > 0:
                pct_ma = (raw_val / (1000.0 * isc)) * 100.0
                pct_a = (raw_val / isc) * 100.0
                if 0.005 <= pct_ma <= 0.30:
                    note = f"alpha_isc={pct_ma:.3f} %/degC derived from PAN MuISC={raw_val} (mA/degC) / ISC={isc:.2f} A"
                    assumptions.append(note)
                    return pct_ma, note
                if 0.005 <= pct_a <= 0.30:
                    note = f"alpha_isc={pct_a:.3f} %/degC derived from PAN MuISC={raw_val} (A/degC) / ISC={isc:.2f} A"
                    assumptions.append(note)
                    return pct_a, note
        except ValueError:
            pass
    assumptions.append(
        f"alpha_isc={DEFAULT_ALPHA_ISC_PCT_PER_C:.3f} %/degC (standard c-Si default; PAN MuISC absent or out of range)"
    )
    return DEFAULT_ALPHA_ISC_PCT_PER_C, "standard_c_si_default"


def _sizing_provenance(
    basis, assumptions, beta_voc_caller, beta_vmp_caller, alpha_isc_caller, alpha_isc_source: str,
) -> dict[str, Any]:
    prov = provenance(basis, assumptions, beta_voc_caller, beta_vmp_caller, alpha_isc_caller)
    prov["temperature_coefficient_sources"]["alpha_isc"] = alpha_isc_source
    return prov


def inspect_pan_ond_envelope(
    store, *, pan_name: str, ond_name: str, voltage_standard: str = "IEC",
    min_ambient_c: float = -10.0, min_operating_c: float = 0.0, max_operating_c: float = 65.0,
    max_dc_ac_ratio: float = 1.6, beta_voc_pct_per_c: float | None = None,
    beta_vmp_pct_per_c: float | None = None, alpha_isc_pct_per_c: float | None = None,
    electrical_basis=None,
) -> dict[str, Any]:
    """Check PAN/OND voltage envelope and MPPT current limits without requiring a target DC/AC sizing fit."""
    env: dict[str, Any] = {"status": "blocked", "issues": []}
    assumptions: list[str] = []

    def _issue(field: str, msg: str) -> dict[str, Any]:
        env["issues"].append({"field": field, "message": msg})
        return env

    try:
        basis = sizing_basis(electrical_basis, voltage_standard, min_ambient_c, min_operating_c, max_operating_c)
        voltage_standard = basis.voltage_standard
        t_min, t_op_min, t_op_max = basis.min_ambient_temp_c, basis.winter_oper_temp_c, basis.summer_oper_temp_c
        max_ratio = _finite(max_dc_ac_ratio, "max_dc_ac_ratio", minimum=0.5, maximum=2.5)
        pan_path, pan_lib, pan_text = _resolve_sizing_component(store.components, "PAN", pan_name)
        ond_path, ond_lib, ond_text = _resolve_loose_component(store.components, "OND", ond_name)
        pan_elec, ond_elec, pan_fields = electrical_inventory("PAN", pan_text), electrical_inventory("OND", ond_text), pan_validation_fields(pan_text)
        _require_crystalline_estimate(pan_fields)
        _req = lambda inv, name, kind: float(inv["fields"][name]["value"]) if isinstance((inv.get("fields") or {}).get(name), dict) and inv["fields"][name].get("status") == "declared" else (_ for _ in ()).throw(ValueError(f"{kind} does not declare a valid positive {name}"))
        pnom_w, voc, vmp, imp, isc, v_max_mod = (_req(pan_elec, k, "PAN") for k in ("PNom", "Voc", "Vmp", "Imp", "ISC", basis.rating_key))
        pnom_ac, vmpp_min, vmpp_max, vabs_max = (_req(ond_elec, k, "OND") for k in ("PNomConv", "VMppMin", "VMPPMax", "VAbsMax"))
        nb_mppt_f = (ond_elec.get("fields") or {}).get("NbMPPT") or {}
        nb_mppt = max(1, int(nb_mppt_f["value"]) if nb_mppt_f.get("status") == "declared" else 1)
        beta_voc = _infer_beta_voc_pct(pan_fields, voc, beta_voc_pct_per_c, assumptions)
        beta_vmp = _finite(beta_vmp_pct_per_c, "beta_vmp_pct_per_c", minimum=-1.0, maximum=-0.05) if beta_vmp_pct_per_c is not None else DEFAULT_BETA_VMP_PCT_PER_C
        alpha_isc, alpha_isc_source = _infer_alpha_isc_pct(pan_fields, isc, alpha_isc_pct_per_c, assumptions)
    except (ValueError, OSError) as exc:
        return _issue("envelope", str(exc))
    cold_voc, cold_vmp = round(max(voc, voc * (1.0 + (beta_voc / 100.0) * (t_min - 25.0))), 3), round(max(vmp, vmp * (1.0 + (beta_vmp / 100.0) * (t_op_min - 25.0))), 3)
    hot_vmp = round(min(vmp, vmp * (1.0 + (beta_vmp / 100.0) * (t_op_max - 25.0))), 3)
    if hot_vmp <= 0 or not (hot_vmp <= cold_vmp <= cold_voc):
        return _issue("voltage_envelope", "Derived temperature-adjusted voltage envelope is not monotonic/positive")
    mod_op_a = round(max(imp, imp * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0))), 3)
    mod_sc_a = round(max(isc, isc * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0))), 3)
    mppt_issues, uniform_isc = _inspect_ond_mppt_limits(ond_text)
    if mppt_issues:
        for msg in mppt_issues:
            _issue("mppt_limits", msg)
        return env
    idc_f = (ond_elec.get("fields") or {}).get("IDCMax") or {}
    if idc_f.get("status") == "declared" and float(idc_f["value"]) > 0:
        mppt_op_a = round(float(idc_f["value"]) / nb_mppt, 3)
    else:
        mppt_op_a = round(max(mod_op_a * 2.0, (pnom_ac * 1000.0 * max_ratio) / (nb_mppt * max(vmpp_min, 0.5 * (vmpp_min + vmpp_max)))), 3)
    mppt_sc_a = round(uniform_isc, 3) if (uniform_isc is not None and uniform_isc < mppt_op_a * 1.25) else round(mppt_op_a * 1.25, 3)
    v_abs = min(vabs_max, v_max_mod)
    min_s, max_s = max(1, math.ceil(vmpp_min / hot_vmp)), min(100, math.floor(min(vmpp_max / cold_vmp, v_abs / cold_voc)))
    if min_s > max_s:
        return _issue("voltage_window", f"No feasible series count: hot Vmp requires >= {min_s} modules (VMppMin={vmpp_min} V) but cold Voc/Vmp caps at <= {max_s} modules (Vmax={v_abs} V, VMPPMax={vmpp_max} V)")
    if (max_par := int(min(100, mppt_op_a / mod_op_a, mppt_sc_a / mod_sc_a))) < 1:
        return _issue("current_window", f"Module current ({mod_op_a} A / {mod_sc_a} A) exceeds MPPT limit ({mppt_op_a} A)")
    return {**_sizing_provenance(basis, assumptions, beta_voc_pct_per_c, beta_vmp_pct_per_c, alpha_isc_pct_per_c, alpha_isc_source), "status": "ready", "feasible_series_range": [min_s, max_s], "max_parallel_per_mppt": max_par, "issues": []}


def suggest_sizing(
    store, *, pan_name: str, ond_name: str, target_dc_kw: float, voltage_standard: str = "IEC",
    min_ambient_c: float = -10.0, min_operating_c: float = 0.0, max_operating_c: float = 65.0,
    min_dc_ac_ratio: float = 0.85, max_dc_ac_ratio: float = 1.25, capacity_tolerance_pct: float = 8.0,
    beta_voc_pct_per_c: float | None = None, beta_vmp_pct_per_c: float | None = None, alpha_isc_pct_per_c: float | None = None,
    allow_asymmetric_mppt: bool = True, require_even_strings: bool = False,
    electrical_basis=None,
) -> dict:
    """Estimate a safe electrical capacity envelope and recommended string/inverter layout from PAN/OND."""
    result = {"status": "blocked", "estimated": True, "requires_review": True, "issues": [], "assumptions": [], "recommended": None, "capacity": None}
    assumptions: list[str] = result["assumptions"]

    def issue(field: str, message: str) -> None:
        result["issues"].append({"field": field, "message": message})

    try:
        target = _finite(target_dc_kw, "target_dc_kw", minimum=0.0, strict_min=True)
        if type(allow_asymmetric_mppt) is not bool:
            raise ValueError("allow_asymmetric_mppt must be a strict boolean")
        basis = sizing_basis(electrical_basis, voltage_standard, min_ambient_c, min_operating_c, max_operating_c)
        voltage_standard = basis.voltage_standard
        t_min, t_op_min, t_op_max = basis.min_ambient_temp_c, basis.winter_oper_temp_c, basis.summer_oper_temp_c
        min_ratio, max_ratio = _finite(min_dc_ac_ratio, "min_dc_ac_ratio", minimum=0.5, maximum=2.0), _finite(max_dc_ac_ratio, "max_dc_ac_ratio", minimum=0.5, maximum=2.5)
        if not (min_ratio <= max_ratio):
            raise ValueError("min_dc_ac_ratio must be <= max_dc_ac_ratio")
        tol = _finite(capacity_tolerance_pct, "capacity_tolerance_pct", minimum=0.0, maximum=20.0)
    except ValueError as exc:
        issue("inputs", str(exc))
        return result

    try:
        pan_path, pan_lib, pan_text = _resolve_sizing_component(store.components, "PAN", pan_name)
        ond_path, ond_lib, ond_text = _resolve_loose_component(store.components, "OND", ond_name)
        pan_elec, ond_elec, pan_fields = electrical_inventory("PAN", pan_text), electrical_inventory("OND", ond_text), pan_validation_fields(pan_text)
    except (ValueError, OSError) as exc:
        issue("components", str(exc))
        return result

    try:
        _require_crystalline_estimate(pan_fields)
    except ValueError as exc:
        issue("module.Technol", str(exc))
        return result

    def _req(inv: dict, name: str, kind: str) -> float:
        entry = (inv.get("fields") or {}).get(name)
        if not isinstance(entry, dict) or entry.get("status") != "declared":
            raise ValueError(f"{kind} does not declare a valid positive {name}")
        return float(entry["value"])

    try:
        pnom_w, voc, vmp, imp, isc, v_max_mod = (_req(pan_elec, k, "PAN") for k in ("PNom", "Voc", "Vmp", "Imp", "ISC", basis.rating_key))
        pnom_ac, vmpp_min, vmpp_max, vabs_max = (_req(ond_elec, k, "OND") for k in ("PNomConv", "VMppMin", "VMPPMax", "VAbsMax"))
        nb_mppt_field = (ond_elec.get("fields") or {}).get("NbMPPT") or {}
        nb_mppt = max(1, int(nb_mppt_field["value"]) if nb_mppt_field.get("status") == "declared" else 1)
    except ValueError as exc:
        issue("components", str(exc))
        return result

    try:
        beta_voc = _infer_beta_voc_pct(pan_fields, voc, beta_voc_pct_per_c, assumptions)
        beta_vmp = _finite(beta_vmp_pct_per_c, "beta_vmp_pct_per_c", minimum=-1.0, maximum=-0.05) if beta_vmp_pct_per_c is not None else DEFAULT_BETA_VMP_PCT_PER_C
        assumptions.append(f"beta_vmp={beta_vmp:.3f} %/degC ({'caller-supplied' if beta_vmp_pct_per_c is not None else 'standard c-Si default'})")
        alpha_isc, alpha_isc_source = _infer_alpha_isc_pct(pan_fields, isc, alpha_isc_pct_per_c, assumptions)
    except ValueError as exc:
        issue("coefficients", str(exc))
        return result

    assumptions.append(f"Design temperatures: min_ambient={t_min:g} degC, min_operating={t_op_min:g} degC, max_operating={t_op_max:g} degC")
    cold_voc, cold_vmp = round(max(voc, voc * (1.0 + (beta_voc / 100.0) * (t_min - 25.0))), 3), round(max(vmp, vmp * (1.0 + (beta_vmp / 100.0) * (t_op_min - 25.0))), 3)
    hot_vmp = round(min(vmp, vmp * (1.0 + (beta_vmp / 100.0) * (t_op_max - 25.0))), 3)
    if hot_vmp <= 0 or not (hot_vmp <= cold_vmp <= cold_voc):
        issue("voltage_envelope", "Derived temperature-adjusted voltage envelope is not monotonic/positive")
        return result
    mod_op_a = round(max(imp, imp * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0))), 3)
    mod_sc_a = round(max(isc, isc * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0))), 3)
    mppt_asymmetry_issues, declared_uniform_isc_a = _inspect_ond_mppt_limits(ond_text)
    if mppt_asymmetry_issues:
        for msg in mppt_asymmetry_issues:
            issue("mppt_limits", msg)
        return result

    idc_field = (ond_elec.get("fields") or {}).get("IDCMax") or {}
    if idc_field.get("status") == "declared" and float(idc_field["value"]) > 0:
        total_idc = float(idc_field["value"])
        mppt_op_a, mppt_sc_a = round(total_idc / nb_mppt, 3), round(round(total_idc / nb_mppt, 3) * 1.25, 3)
        assumptions.append(f"MPPT current limit derived from OND IDCMax={total_idc:g} A / NbMPPT={nb_mppt} (operating={mppt_op_a:g} A, short-circuit={mppt_sc_a:g} A)")
    else:
        v_ref_dc = max(vmpp_min, 0.5 * (vmpp_min + vmpp_max))
        mppt_op_a = round(max(mod_op_a * 2.0, (pnom_ac * 1000.0 * max_ratio) / (nb_mppt * v_ref_dc)), 3)
        mppt_sc_a = round(max(mod_sc_a * 2.0, mppt_op_a * 1.25), 3)
        assumptions.append(f"OND IDCMax not declared; estimated per-MPPT current limit from PNomConv={pnom_ac:g} kW at Vref={v_ref_dc:g} V (operating={mppt_op_a:g} A, short-circuit={mppt_sc_a:g} A)")
    if declared_uniform_isc_a is not None and declared_uniform_isc_a < mppt_sc_a:
        mppt_sc_a = round(declared_uniform_isc_a, 3)
        assumptions.append(f"Capped per-MPPT short-circuit limit to declared OND IscMax={mppt_sc_a:g} A")

    result.update(_sizing_provenance(basis, assumptions, beta_voc_pct_per_c, beta_vmp_pct_per_c, alpha_isc_pct_per_c, alpha_isc_source))
    assumptions.append("Provisional MPPT current limits estimated from converter; verify against datasheet.")
    v_abs_limit = min(vabs_max, v_max_mod)
    min_series, max_series = max(1, math.ceil(vmpp_min / hot_vmp)), min(100, math.floor(min(vmpp_max / cold_vmp, v_abs_limit / cold_voc)))
    if min_series > max_series:
        issue("voltage_window", f"No feasible series count: hot Vmp requires >= {min_series} modules (VMppMin={vmpp_min} V) but cold Voc/Vmp caps at <= {max_series} modules (Vmax={v_abs_limit} V, VMPPMax={vmpp_max} V)")
        return result
    if (max_parallel := int(min(100, mppt_op_a / mod_op_a, mppt_sc_a / mod_sc_a))) < 1:
        issue("current_window", f"Module current ({mod_op_a} A / {mod_sc_a} A) exceeds MPPT limit ({mppt_op_a} A)")
        return result

    module_kw, mid_series, preferred_ratio, candidates = pnom_w / 1000.0, 0.5 * (min_series + max_series), min(max_ratio, max(min_ratio, 1.10)), []
    for series in range(min_series, max_series + 1):
        for parallel in range(1, max_parallel + 1):
            per_inv_kw = series * nb_mppt * parallel * module_kw
            ratio = per_inv_kw / pnom_ac
            if not (min_ratio <= ratio <= max_ratio + 1e-9):
                continue
            ideal = min(10000, max(1, target / per_inv_kw))
            for count in _candidate_inverter_counts(ideal, need_even_count=require_even_strings and (nb_mppt * parallel) % 2 != 0):
                if count < 1 or (require_even_strings and (count * nb_mppt * parallel) % 2 != 0):
                    continue
                if (err_pct := abs((installed_dc := per_inv_kw * count) - target) / target * 100.0) <= tol + 1e-9:
                    candidates.append(((round(err_pct, 4), round(abs(ratio - preferred_ratio), 4), count, abs(series - mid_series), series, parallel), series, parallel, count, installed_dc, ratio, err_pct))
    asym = (
        None if candidates or not allow_asymmetric_mppt else
        search_asymmetric_mppt(
            target_dc_kw=target, tol=tol, module_kw=module_kw, ac_kw=pnom_ac, ports=nb_mppt,
            feasible_series=list(range(min_series, max_series + 1)), max_parallel=max_parallel,
            min_ratio=min_ratio, max_ratio=max_ratio, preferred_ratio=preferred_ratio, ref_series=mid_series,
        )
    )
    if asym is not None and require_even_strings and asym["total_strings"] % 2 != 0:
        asym = None
    if not candidates and asym is None:
        even_note = " and even string count" if require_even_strings else ""
        issue("sizing", f"No integral configuration{even_note} meets target_dc_kw={target:g} kW (+/-{tol:g}%) with DC/AC in [{min_ratio:g}, {max_ratio:g}], series in [{min_series}, {max_series}], and parallel/MPPT in [1, {max_parallel}]")
        return result

    capacity_payload = {
        "target_dc_kw": target, "min_dc_ac_ratio": min_ratio, "max_dc_ac_ratio": max_ratio, "capacity_tolerance_pct": tol,
        "voltage_standard": voltage_standard, "cold_voc_v": cold_voc, "cold_vmp_v": cold_vmp, "hot_vmp_v": hot_vmp,
        "module_max_operating_current_a": mod_op_a, "module_max_short_circuit_current_a": mod_sc_a,
        "mppt_max_operating_current_a": mppt_op_a, "mppt_max_short_circuit_current_a": mppt_sc_a,
        "design_min_temperature_c": t_min, "design_min_operating_temperature_c": t_op_min, "design_max_operating_temperature_c": t_op_max,
        "design_basis": f"Auto-estimated from {pan_path.name} ({pan_lib}) and {ond_path.name} ({ond_lib}): T=[{t_min:g}, {t_op_min:g}, {t_op_max:g}] degC, beta_voc={beta_voc:.2f}%/C, beta_vmp={beta_vmp:.2f}%/C, alpha_isc={alpha_isc:.3f}%/C, DC/AC in [{min_ratio:g}, {max_ratio:g}]",
    }
    if candidates:
        _, series, parallel, count, installed_dc, ratio, err_pct = min(candidates)
        strings, installed_ac = count * nb_mppt * parallel, count * pnom_ac
        rec_extra = {"parallel_strings_per_mppt": parallel}
    else:
        assert asym is not None
        series, count, strings = asym["series"], asym["count"], asym["total_strings"]
        installed_dc, installed_ac, ratio = asym["installed_dc"], asym["installed_ac"], asym["ratio"]
        capacity_payload["allow_asymmetric_mppt"] = True
        assumptions.append(asym["description"])
        rec_extra = {"parallel_strings_per_mppt": None, "asymmetric_mppt": True, "subarray_allocations": asym["allocations"]}
    result.update(status="ready", recommended={
        "series_modules": series, **rec_extra, "mppt_per_inverter": nb_mppt,
        "inverter_count": count, "string_count": strings, "module_count": strings * series,
        "installed_dc_kw": round(installed_dc, 4), "installed_ac_kw": round(installed_ac, 4), "dc_ac_ratio": round(ratio, 4),
        "capacity_error_pct": round((installed_dc - target) / target * 100.0, 4) + 0.0,
        "feasible_series_range": [min_series, max_series], "max_parallel_strings_per_mppt": max_parallel,
        "voltage_checks": {"hot_string_vmp_v": round(series * hot_vmp, 2), "cold_string_vmp_v": round(series * cold_vmp, 2),
                           "cold_string_voc_v": round(series * cold_voc, 2), "inverter_vmpp_range_v": [vmpp_min, vmpp_max], "system_vmax_v": v_abs_limit},
    }, capacity=capacity_payload, components={"PAN": {"name": pan_path.name, "library": pan_lib}, "OND": {"name": ond_path.name, "library": ond_lib}})
    return result
