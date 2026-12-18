"""Native AC system controls: grid storage system builder, AC cabling, power factor, grid limits, auxiliaries, and inverter temperature."""
from __future__ import annotations

import csv
import math
import re
from decimal import Decimal

from pvsyst_auto.pvobject import ASSIGNMENT, direct_fields, finite, has_object, objects, one, read_flat_grid_system, replace_value
from pvsyst_auto.energy.cable_sections import ac_subarray_edits, section_index
from pvsyst_auto.energy.profiles import PEAK_SHAVING_LOAD_ERROR, hourly_load_block, load_snapshot, native_availability, upsert_load_block
from pvsyst_auto.energy.storage import (
    APPARENT, CONTROL_UPDATE_KEYS, ENABLED, INJECTION, NUMERIC_FIELDS, STRATEGIES, _system_grid_limit,
    decimal_text, has_user_load, render_grid_storage_block, resolve_storage_controls, set_grid_export,
    set_system_grid_limit, storage_state, validate_storage, warn_schedule_quantization,
)
from pvsyst_auto.native.variant_cache import strip_result_cache
from pvsyst_auto.native.load_records import grid_limit_state, replace_grid_limit
from pvsyst_auto.project.circuit import circuit_nodes, positive_integer
from pvsyst_auto.project.paths import battery_reference_name
from pvsyst_auto.project.tracking import _decimal, _require_scope
from pvsyst_auto.project.transactions import run_new_variant_transaction
from pvsyst_auto.validation import NATIVE_TEXT, NATIVE_TEXT_OR_SEED, TEXT_LABEL
from pvsyst_auto.energy._system_controls import (
    _HEX_FLAG, _apply_system_fields, _system_eol_indent, _step_limit, _native_parse, _TEMP_FIELDS,
    _TEMP_KNOWN, _TEMP_FLAGS, _temp_limit, _read_inverter_temp, inverter_temperature_state,
    replace_inverter_temperature, _PF_FIELDS, _PF_KNOWN, _PF_BITS, _PNOM_BITS, _tan, _read_pf,
    power_factor_state, replace_power_factor, _AUX_POWER_FIELDS, _AUX_PROFILE_FIELDS, _AUX_OWNED,
    _AUX_STEPS, _coupled_p50, _profile_family, _read_aux, auxiliary_state, replace_auxiliaries,
    _PWR_COMMON, _PWR_PF_OWN, _PWR_GRID_OWN, _PWR_ORDER, _PWR_PF_BITS, _PWR_PF_MODE_BITS, _PWR_LEGAL,
    _pwr_owning, _masked_view, _own_lines, _coupling, _pwr_parts, power_controls_state,
    replace_power_controls,
)


# --- Per-inverter AC cabling ---

AC_FLAG = 0x200000
AC_FIELDS = ("ACWireNoSect", "ACWireLength", "ACWireMetal")
METALS = ("Copper", "Aluminium")
SECTIONS = tuple("ISO60228_" + v for v in ("10", "16", "25", "35", "50", "70", "95", "120"))


def _ac_length(raw):
    value = _decimal(str(raw), "AC length_m")
    try:
        stepped = value.quantize(Decimal("0.1"))
    except ArithmeticError:
        raise ValueError("AC length is outside the supported decimal range") from None
    if not 0 < value <= 100000 or value != stepped:
        raise ValueError("AC length must be positive, at most 100000 m and in exact 0.1 m steps")
    return value


def _header_cable(lines, node):
    stack, spans = [], []
    for index in range(node.line, node.end_line - 1):
        match = ASSIGNMENT.fullmatch(lines[index].rstrip("\r\n"))
        if not match:
            if lines[index].strip():
                raise ValueError("Unexpected inverter header record")
            continue
        key, value = match[2], match[4]
        if key == "Children" and value == "Start" and not stack:
            break
        if value == "Start":
            if key == "CableDefinition" and stack:
                raise ValueError("AC cable must be directly owned by its inverter")
            stack.append((key, index))
        elif value == "End":
            if not stack or stack[-1][0] != key:
                raise ValueError("Unmatched inverter metadata")
            name, start = stack.pop()
            if name == "CableDefinition":
                spans.append((start, index))
    if stack or len(spans) > 1:
        raise ValueError("Ambiguous or incomplete inverter AC cable")
    if not spans:
        return None
    start, end = spans[0]
    tokens = [line.strip() for line in lines[start:end + 1]]
    if (len(tokens) != 8 or tokens[0] != "CableDefinition=Start" or tokens[1] != "CustomResistance=False"
            or tokens[3] != "CableType=Start" or tokens[6:] != ["CableType=End", "CableDefinition=End"]):
        raise ValueError("Only the recorded native noncustom AC cable shape is supported")
    length, metal, section = re.fullmatch(r"Length=(.+) m", tokens[2]), re.fullmatch(r"Material=(\w+)", tokens[4]), re.fullmatch(r"StdCrossSect=(\w+)", tokens[5])
    if not length or not metal or not section or metal[1] not in METALS or section[1] not in SECTIONS:
        raise ValueError("Unknown AC cable units, conductor or section")
    return {"length": _ac_length(length[1]), "metal": metal[1], "section": section[1], "start": start, "end": end}


def _layout(lines):
    blocks = objects("".join(lines))
    mains = [b for b in blocks if b.object_type == "pvMainArray"]
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    circuits = [b for b in blocks if b.object_type == "pvCircuit"]
    if (len(mains) != 1 or mains[0].path != "PVObject_PVMainArray" or not mains[0].end_line
            or len(subs) != 1 or not subs[0].end_line or subs[0].path != "PVObject_PVMainArray/PVObject_"
            or len(circuits) != 1 or circuits[0].path != "PVObject_PVMainArray/PVObject_SystemCircuit" or not circuits[0].end_line):
        raise ValueError("Requires one complete owning main array, subarray and native circuit")
    main, sub = mains[0], subs[0]
    raw_flags = main.one("Flags")[1]
    if not _HEX_FLAG.fullmatch(raw_flags):
        raise ValueError("Main array flags must be native hex")
    active = bool(int(raw_flags[1:], 16) & AC_FLAG)
    nodes, transformers = [], []

    def walk(node):
        if node.kind == "InverterNode":
            nodes.append(node)
        if node.kind == "TransformerNode":
            transformers.append(node)
        for child in node.children:
            walk(child)

    for root in circuit_nodes(lines):
        walk(root)
    if not nodes:
        raise ValueError("Requires native inverter nodes")
    cables = [_header_cable(lines, node) for node in nodes]
    declared = [name in main.fields for name in AC_FIELDS]
    if active:
        if not all(declared) or any(cable is None for cable in cables):
            raise ValueError("Enabled AC requires all main and per-inverter cable declarations")
        length, metal = _ac_length(sub.one("ACWireLength")[1]), main.one("ACWireMetal")[1]
        if main.one("ACWireNoSect")[1] != "0" or main.one("ACWireLength")[1] != "0.0":
            raise ValueError("Only the recorded per-inverter AC summary form is supported")
        section = cables[0]["section"]
        if any((c["length"], c["metal"], c["section"]) != (length, metal, section) for c in cables):
            raise ValueError("Source AC inverter cables and subarray summary must agree; no mixed override")
    else:
        if any(declared) or any(c is not None for c in cables) or _decimal(sub.one("ACWireLength")[1], "ACWireLength") != 0:
            raise ValueError("Inactive AC must not carry partial or dormant cable declarations")
        length = metal = section = None
    state = {"mode": "active" if active else "none", "length_m": float(length) if active else None,
             "metal": metal, "section": section, "inverter_groups": len(nodes),
             "inverter_count": sum(positive_integer(n.one("NElements", "1"), "inverter count") for n in nodes)}
    return state, main, sub, nodes, cables, transformers, circuits[0]


def ac_cabling_state(lines):
    try:
        state, _, sub, *_ = _layout(lines)
        if state['mode'] == 'active' and sub.one('ACWireNoSect')[1] != section_index(state['section']):
            raise ValueError('ACWireNoSect differs from the inverter cable. Reapply the AC section on a new variant')
        return state
    except (ValueError, TypeError, KeyError, StopIteration) as exc:
        return {"mode": "unsupported", "issues": [str(exc)]}


def _ac_profile(store, lines):
    arrays, system = store._sections(lines)
    _require_scope(store, lines, arrays, system, main_flags=("$01900400", "$01B00400"), system_flags=("$00",))
    store._ordinary_fixed_plane(lines, store._orientation(lines, 1))
    layout = _layout(lines)
    if layout[5] or layout[1].one("MVNbTransfos")[1] != "0":
        raise ValueError("AC edits with MV/HV references are outside the verified profile")
    if layout[6].one("Version")[1] not in NATIVE_TEXT or layout[6].one("Flags")[1] != "$00":
        raise ValueError(f"Requires native {TEXT_LABEL} circuit Flags=$00")
    return layout


def create_ac_cabling_variant(store, *, project, source_variant, new_variant, ac,
                              dry_run=True, variant_name=None, add_utf8_bom=False):
    parsed = {}

    def preflight():
        if not isinstance(ac, dict) or set(ac) - {"length_m", "metal", "section"} or "length_m" not in ac:
            raise ValueError("Declare AC length_m and optional metal/section only")
        if type(ac["length_m"]) is bool or not isinstance(ac["length_m"], (int, float)):
            raise ValueError("AC length_m must be a strict finite number")
        parsed["length"] = _ac_length(ac["length_m"])

    def build(*, text, lines, **_):
        length = parsed["length"]
        state, main, sub, nodes, cables, _, _ = _ac_profile(store, lines)
        metal = ac.get("metal", state["metal"] if state["mode"] == "active" else "Copper")
        section = ac.get("section", state["section"] if state["mode"] == "active" else "ISO60228_10")
        if metal not in METALS or section not in SECTIONS:
            raise ValueError("Use recorded native metal and standard section identifiers")
        newline = "\r\n" if "\r\n" in text else "\n"
        edits = [
            (main.one("Flags")[0], main.one("Flags")[0] + 1, [replace_value(lines[main.one("Flags")[0]], "$01B00400")]),
            *ac_subarray_edits(lines, sub, length, section),
        ]
        if state["mode"] == "active":
            idx = main.one("ACWireMetal")[0]
            edits.append((idx, idx + 1, [replace_value(lines[idx], metal)]))
        else:
            anchor_field = next((k for k in ("UFAverEffic", "MVNbTransfos", "Flags2", "Flags") if k in main.fields), None)
            if anchor_field is None:
                raise ValueError("Main array lacks an anchor field for AC cable declarations")
            idx = main.one(anchor_field)[0] + 1
            indent = re.match(r"\s*", lines[idx - 1]).group(0)
            edits.append((idx, idx, [f"{indent}{k}={v}{newline}" for k, v in (("ACWireNoSect", "0"), ("ACWireLength", "0.0"), ("ACWireMetal", metal))]))
        for node, cable in zip(nodes, cables):
            if "NElements" in node.field_lines:
                anchor, = node.field_lines["NElements"]
                indent = re.match(r"[ \t]*", lines[anchor]).group(0)
            elif node.field_lines:
                anchor = max(idx for indices in node.field_lines.values() for idx in indices)
                indent = re.match(r"[ \t]*", lines[anchor]).group(0)
            else:
                anchor = node.line - 1
                indent = re.match(r"[ \t]*", lines[anchor]).group(0) + "  "
            replacement = [indent + line + newline for line in (
                "CableDefinition=Start", "    CustomResistance=False", f"    Length={format(length.normalize(), 'f')} m",
                "    CableType=Start", f"        Material={metal}", f"        StdCrossSect={section}",
                "    CableType=End", "CableDefinition=End")]
            start, end = (cable["start"], cable["end"] + 1) if cable else (anchor + 1, anchor + 1)
            edits.append((start, end, replacement))
        candidate_lines = list(lines)
        for start, end, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
            candidate_lines[start:end] = replacement

        def verify(checked, _, res):
            verified = ac_cabling_state(checked)
            if verified != dict(state, mode="active", length_m=float(length), metal=metal, section=section):
                raise ValueError("Candidate AC owners did not read back the declared values")
            res["ac"] = verified
            res["warnings"].append("AC section and length verified in the variant. Inspect EACOhmL in the native output to verify losses.")

        return {"candidate_lines": candidate_lines, "verify": verify}

    return run_new_variant_transaction(
        store, project=project, source_variant=source_variant, new_variant=new_variant,
        dry_run=dry_run, add_utf8_bom=add_utf8_bom, variant_name=variant_name, preflight=preflight,
        build=build, source_changed_error="AC source changed before creation",
        write_failure_warning="A partial new artifact may remain; inspect its disclosed path. Source retained.",
        extra_exceptions=(ArithmeticError,),
    )


# --- Create AC grid storage system ---

def create_grid_storage_system(store, *, project, source_variant, new_variant, battery,
                               storage, load_manifest_name=None, dry_run=True,
                               availability=None, allow_grid_export=None):
    parsed = {}

    def preflight():
        req_batt = {"file_name", "monthly_temperature_c", "cycle_sow", "static_sow"}
        opt_batt = {"library", "series_count", "parallel_count", "target_usable_kwh", "target_nominal_kwh", "target_pack_voltage_v"}
        if not isinstance(battery, dict) or not req_batt <= set(battery) or set(battery) - (req_batt | opt_batt):
            raise ValueError("Complete explicit battery declaration is required")
        battery_reference_name(battery["file_name"])
        batt_lib = battery.get("library", "workspace")
        if batt_lib not in ("workspace", "builtin"):
            raise ValueError("battery.library must be 'workspace' or 'builtin'")
        if not isinstance(storage, dict):
            raise ValueError("Complete explicit native storage declaration is required")
        coupling = storage.get("coupling")
        if coupling is not None and coupling != "ac_coupled":
            raise ValueError("PVsyst 8.1.7 only implements Common AC Bus grid storage (pvGridStorage); DC-coupled hybrid battery ports and DC clipping recovery are unsupported (use equivalent AC charger/inverter efficiencies with coupling='ac_coupled')")
        storage_clean = {k: v for k, v in storage.items() if v is not None and k != "coupling"}
        if not (set(NUMERIC_FIELDS) | {"strategy"}) <= set(storage_clean) or set(storage_clean) - (set(NUMERIC_FIELDS) | CONTROL_UPDATE_KEYS):
            raise ValueError("Complete explicit battery and native storage declarations are required")
        has_counts = battery.get("series_count") is not None or battery.get("parallel_count") is not None
        has_target = battery.get("target_usable_kwh") is not None or battery.get("target_nominal_kwh") is not None
        if has_counts == has_target:
            raise ValueError("Provide either explicit series_count+parallel_count or target_usable_kwh/target_nominal_kwh, not both")
        if has_counts:
            if battery.get("target_pack_voltage_v") is not None:
                raise ValueError("target_pack_voltage_v requires target_usable_kwh or target_nominal_kwh")
            for key in ("series_count", "parallel_count"):
                if type(battery.get(key)) is not int or not 1 <= battery[key] <= 10000:
                    raise ValueError(key + " must be a bounded positive integer")
        elif battery.get("target_usable_kwh") is not None and battery.get("target_nominal_kwh") is not None:
            raise ValueError("Provide only one of target_usable_kwh or target_nominal_kwh")
        temps = battery["monthly_temperature_c"]
        if not isinstance(temps, list) or len(temps) != 12:
            raise ValueError("Declare all twelve battery monthly temperatures")
        temps = [finite(value, "monthly battery temperature", -50, 80) for value in temps]
        cycle, static = finite(battery["cycle_sow"], "cycle_sow", 0, 1, positive=True), finite(battery["static_sow"], "static_sow", 0, 1, positive=True)
        strat_key = storage_clean.get("strategy")
        if strat_key not in STRATEGIES:
            raise ValueError("Use a verified native self_consumption, weak_grid, peak_shaving, or power_shift strategy")
        weak = strat_key == "weak_grid"
        if (availability is not None) != weak:
            raise ValueError("Supply complete availability exactly when creating WeakGrid")
        if strat_key in ("self_consumption", "weak_grid") and not load_manifest_name:
            raise ValueError(f"{strat_key} requires an explicit load_manifest_name")
        if strat_key == "peak_shaving" and load_manifest_name is not None:
            raise ValueError(PEAK_SHAVING_LOAD_ERROR)
        preview = resolve_storage_controls(storage_clean, inherited_limit={"grid_limit_kw": 1.0})
        state = {k: preview[k] for k in ("strategy", "charging_strategy", "discharging_strategy")}
        for name, (_, low, high) in NUMERIC_FIELDS.items():
            state[name] = finite(storage_clean[name], name, low, high if high is not None else math.inf, positive=name.endswith(("kw", "pct")))
        validate_storage({**state, **preview}, allow_weak=weak)
        parsed.update(temperatures=temps, cycle=cycle, static=static, weak=weak, batt_lib=batt_lib, storage_clean=storage_clean, base_state=state)

    def build(*, text, lines, result, **_):
        temps, cycle, static = parsed["temperatures"], parsed["cycle"], parsed["static"]
        weak, batt_lib, storage_clean, base_state = parsed["weak"], parsed["batt_lib"], parsed["storage_clean"], parsed["base_state"]
        _, system = store._sections(lines)
        first_child = next(i for i, line in enumerate(lines[1:], 1) if line.strip().startswith("PVObject_"))
        root_fields = direct_fields(lines, (0, first_child))
        if one(root_fields, "Version")[1] not in NATIVE_TEXT_OR_SEED or system is None:
            raise ValueError("A complete verified-version PV-only Grid template is required")
        system_fields = direct_fields(lines, system)
        if one(system_fields, "SystemType")[1] != "Grid":
            raise ValueError("SystemType must be Grid")
        if any("PVObject_GridStorage=" in line for line in lines) or any(k in system_fields for k in ("BatteryFile", "NBattSerie", "NBattParall")):
            raise ValueError("Use the existing-storage editor for a template that already declares battery/storage hardware")
        if weak and any(line.strip().startswith("PVObject_GridUnavail=") for line in lines):
            raise ValueError("Preserve the source's existing grid-unavailability object instead of adding a duplicate")
        if base_state["strategy"] == "PeakShaving" and has_user_load(lines):
            raise ValueError(PEAK_SHAVING_LOAD_ERROR)
        inherited_limit = _system_grid_limit(system_fields) if base_state["strategy"] == "PeakShaving" and "grid_limit_kw" not in storage_clean else None
        controls = resolve_storage_controls(storage_clean, inherited_limit=inherited_limit)
        state = {**base_state, **controls}
        validate_storage(state, allow_weak=weak)
        effective_btr_text: str | None = None
        ws_btr_path = store.components._path("BTR", battery["file_name"])
        if batt_lib == "workspace":
            btr_text = store.components._read(ws_btr_path)
            store.components._require_valid(store.components._inspect("BTR", btr_text), complete=True)
            effective_btr_text = btr_text
            battery_artifact = str(ws_btr_path)
        else:
            if ws_btr_path.is_file():
                # PVsystCLI resolves ComposPV/Batteries/<name> in workspace before DataRO builtin;
                # validate power limits against the exact file PVsyst will load at runtime.
                effective_btr_text = store.components._read(ws_btr_path)
                store.components._require_valid(store.components._inspect("BTR", effective_btr_text), complete=True)
            if store.components.builtin is not None and (bp := store.components._path("BTR", battery["file_name"], "builtin")).is_file():
                btr_text = store.components._read(bp)
                store.components._require_valid(store.components._inspect("BTR", btr_text), complete=True)
                if effective_btr_text is None:
                    effective_btr_text = btr_text
            battery_artifact = f"builtin:{battery['file_name']}"
        from pvsyst_auto.native.builtin_btr import assess_btr_compatibility, check_battery_power_limits, compute_battery_bank_summary, lookup_builtin_btr, parse_btr_electrical
        btr_info = parse_btr_electrical(effective_btr_text) if effective_btr_text is not None else lookup_builtin_btr(battery["file_name"])
        btr_compat_warnings = assess_btr_compatibility(btr_info, battery_name=battery["file_name"], soc_min=state.get("soc_min"), soc_max=state.get("soc_max"))
        auto_sp_summary = None
        if battery.get("series_count") is None:
            from pvsyst_auto.energy._bess_auto_sp import resolve_bess_pack_counts
            eff_series, eff_parallel, auto_sp_summary = resolve_bess_pack_counts(
                btr_info, file_name=battery["file_name"],
                target_usable_kwh=battery.get("target_usable_kwh"),
                target_nominal_kwh=battery.get("target_nominal_kwh"),
                target_pack_voltage_v=battery.get("target_pack_voltage_v"),
                soc_min=state["soc_min"], soc_max=state["soc_max"],
                max_charge_ac_kw=state.get("max_charge_ac_kw"), max_discharge_ac_kw=state.get("max_discharge_ac_kw"),
            )
        else:
            eff_series, eff_parallel = battery["series_count"], battery["parallel_count"]
        check_battery_power_limits(
            btr_info, battery_name=battery["file_name"],
            series_count=eff_series, parallel_count=eff_parallel,
            max_charge_ac_kw=state.get("max_charge_ac_kw"), max_discharge_ac_kw=state.get("max_discharge_ac_kw"),
        )
        bank_summary = compute_battery_bank_summary(
            btr_info, file_name=battery["file_name"],
            series_count=eff_series, parallel_count=eff_parallel,
            soc_min=state.get("soc_min"), soc_max=state.get("soc_max"),
        )
        newline = "\r\n" if "\r\n" in text else "\n"
        load_record, load_profile, load_values = load_snapshot(store.workspace, load_manifest_name) if load_manifest_name is not None else (None, None, None)
        grid_profile = ""
        if weak:
            grid_profile, grid_metadata = native_availability(store.workspace, availability, newline)
            if grid_metadata["year"] != load_record["year"] or grid_metadata["utc_offset_hours"] != load_record["utc_offset_hours"]:
                raise ValueError("Grid availability and prepared load must match year and standard UTC offset")
            result["grid_availability"] = grid_metadata
        root_index, root_flags = one(root_fields, "Flags")
        system_index, system_flags = one(system_fields, "Flags")
        for flags in (root_flags, system_flags):
            if not _HEX_FLAG.fullmatch(flags):
                raise ValueError("Owning flags must be unambiguous hexadecimal values")
        if load_record is not None:
            lines[root_index] = replace_value(lines[root_index], f"${int(root_flags[1:], 16) | 0x00080000:08X}")
        lines[system_index] = replace_value(lines[system_index], f"${int(system_flags[1:], 16) | 0x10000040:08X}")
        set_grid_export(lines, system, allow_grid_export)
        if "grid_limit_kw" in storage_clean:
            set_system_grid_limit(lines, system, controls["grid_limit_kw"])
            _, system = store._sections(lines)
            system_fields = direct_fields(lines, system)
        additions = {
            "BatteryFile": battery["file_name"], "NBattSerie": str(eff_series), "NBattParall": str(eff_parallel),
            "CycleSOWBeg": decimal_text(cycle), "StaticSOWBeg": decimal_text(static), "TypeTempBatt": "1",
            "TempBattRef": decimal_text(temps[0]), "TempBattMois": ",".join(decimal_text(v) for v in temps) + ",",
        }
        new_fields = []
        for key, value in additions.items():
            if existing := one(system_fields, key, False):
                lines[existing[0]] = replace_value(lines[existing[0]], value)
            else:
                new_fields.append(f"    {key}={value}{newline}")
        lines[system[1]:system[1]] = new_fields
        strip_result_cache(lines)
        candidate_text = "".join(lines)
        load, encoding = "", None
        if load_record is not None:
            load, encoding = hourly_load_block(load_profile, load_values, load_record["year"], newline)
            candidate_text, replaced = upsert_load_block(candidate_text, load)
            if replaced:
                load = ""
        storage_lines = render_grid_storage_block(state, grid_profile.splitlines() if grid_profile else None)
        closing = candidate_text.rfind("\n", 0, candidate_text.rindex("End of PVObject pvVCalcul")) + 1
        candidate_text = candidate_text[:closing] + load + newline.join(storage_lines) + newline + candidate_text[closing:]

        def verify(checked, _, res):
            configured, _, _ = storage_state(checked, store._sections(checked)[1])
            validate_storage(configured, allow_weak=weak)
            warn_schedule_quantization(state, configured, res["warnings"])
            artifacts = {"battery": battery_artifact, **({"load_csv": str(load_profile)} if load_profile is not None else {})}
            res.update(artifacts=artifacts, battery_library=batt_lib, battery_bank=bank_summary,
                       configuration=configured, battery_temperature_monthly_c=temps, cycle_sow=cycle, static_sow=static)
            if auto_sp_summary is not None:
                res["battery_auto_sizing"] = auto_sp_summary
                if auto_sp_summary.get("voltage_warning"):
                    res["warnings"].append(auto_sp_summary["voltage_warning"])
            res["warnings"].extend(btr_compat_warnings)
            if encoding is not None:
                res.update(load_encoding=encoding, year=load_record["year"], utc_offset_hours=load_record["utc_offset_hours"])
            if batt_lib == "builtin":
                res["warnings"].append("Builtin BTR model is resolved from PVsyst's embedded database at simulation time; verify with pvsyst_run_simulation.")

        return {"candidate_text": candidate_text, "verify": verify}

    return run_new_variant_transaction(
        store, project=project, source_variant=source_variant, new_variant=new_variant,
        dry_run=dry_run, bom_display_target=new_variant, preflight=preflight, build=build,
        initial_fields={"backend": "pvsyst_native_ac_coupled"}, exists_prefix="Choose a new storage system variant: ",
        source_changed_error="A source battery/load/template changed before creation",
        write_failure_warning="Inspect the disclosed new variant artifact before retrying; original PV template and input files remain preserved.",
        extra_exceptions=(csv.Error,), uppercase_variant=False, max_diff_chars=4000,
    )
