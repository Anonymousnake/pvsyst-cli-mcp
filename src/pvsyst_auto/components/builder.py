"""Component synthesis, commercial form editing, and guarded BTR capacity-curve editing."""
from __future__ import annotations
from typing import Any

import difflib
import json
import re
from pvsyst_auto.components._builder_metadata import (
    BTR_CURVE_ALIASES, BTR_KNOWN_TAGS, CAPACITY_ALIAS, CAPACITY_PATHS, CAPACITY_TAG,
    COMMERCIAL_PATH, FORM, MAX_REMARKS, MAX_TEXT, RATIO_RANGE, _btr_control,
    _btr_profile_errors, _commercial_blocks, _commercial_value, _remarks,
    battery_curve_inventory, build_datasheet_web_queries, capacity_ratio,
    commercial_inventory, replace_battery_curve, replace_commercial,
)
from pvsyst_auto.components.editor import PAN_ALIASES, curve_inventory, objects, replace_value
from pvsyst_auto.components._physics_calib import extract_advanced_physics_kwargs
from pvsyst_auto.components.source_evidence import cited_pan_technology, reconstruction_evidence
from pvsyst_auto.components.single_diode import (
    CISSynthesisBlocked,
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components._ond_topology import derive_bound_topology
from pvsyst_auto.project.paths import publish_new, workspace_file
from pvsyst_auto.validation import NATIVE_TEXT, TEXT_LABEL

SCALAR_UNITS = {
    "PAN": {
        "PNom": ("W",), "ISC": ("A",), "Voc": ("V",), "Imp": ("A",), "Vmp": ("V",),
        "NCelS": ("count", "cells"), "NCelP": ("count", "strings"), "NDiode": ("count",),
        "BifacialityFactor": ("ratio", "%"), "VMaxIEC": ("V",), "VMaxUL": ("V",),
        "MuISC": ("mA/degC", "mA/C", "A_per_degC", "pct_per_degC"),
        "muVocSpec": ("mV/degC", "mV/C", "V_per_degC", "pct_per_degC"),
        "muPmpReq": ("pct_per_degC",),
    },
    "OND": {
        "PNomConv": ("kW",), "PMaxOUT": ("kW",), "VMppMin": ("V",), "VMPPMax": ("V",), "VAbsMax": ("V",),
        "EfficMax": ("%",), "EfficEuro": ("%",), "VOutConv": ("V",), "NbMPPT": ("count",),
        "NbInputs": ("count",), "IDCMax": ("A",), "PSeuil": ("W",), "Night_Loss": ("W",), "phases": ("count",),
        "VNomEff1": ("V",), "VNomEff2": ("V",), "VNomEff3": ("V",),
        "EfficMaxV1": ("%",), "EfficMaxV2": ("%",), "EfficMaxV3": ("%",),
        "EfficEuroV1": ("%",), "EfficEuroV2": ("%",), "EfficEuroV3": ("%",),
    },
    "BTR": {
        "CapNomC10": ("Ah",), "EnergyKWh": ("kWh",), "VNom": ("V",),
        "NCellSerie": ("count", "cells"), "NCellParall": ("count", "strings"),
        "ResInterne": ("mOhm", "Ohm"), "EfficI": ("ratio", "%"),
        "IMaxCharge": ("A",), "IMaxDischarge": ("A",), "CycleLife80DOD": ("count", "cycles"),
        "SOHEOL": ("ratio", "%"), "DureeVie20": ("years", "yr"),
    },
}
_PAN_PERCENT_PER_K = ("%/K", "% / K")
_PAN_TEMPERATURE_FIELDS = ("MuISC", "muVocSpec", "muPmpReq")
DIMENSION_UNITS = {"Width": ("m", "mm"), "Height": ("m", "mm"), "Depth": ("m", "mm"), "Weight": ("kg",)}
_HALF_CUT_MODEL_RE = re.compile(
    r"(?i)(?:half[- ]?(?:cut|cell)|(?<![a-z])(?:hc|hl)(?![a-z])|(?<!\d)(?:108|120|132|144|156)(?!\d|\s*wp?\b))"
)


def _build_zero_template_candidate(
    component_type, *, manufacturer, model, values, source_note, chemistry="LFP",
    cell_technology="auto", iam_preset="auto", advanced_physics=None, pan_technol="mtSiMono",
    derived_idc_max: tuple[float, str] | None = None,
):
    """Synthesize a complete PVsyst 8.1.7 PAN, OND, or BTR directly from cited datasheet values."""
    conversions = []
    parsed: dict[str, tuple[float, str]] = {}
    for key, entries in values.items():
        entry, = entries
        val, unit = float(entry["value"]), entry["unit"]
        if key in DIMENSION_UNITS and unit == "mm":
            val /= 1000.0
            conversions.append({"field": key, "from": "mm", "to": "m", "factor": 0.001})
            unit = "m"
        elif key in ("BifacialityFactor", "EfficI", "SOHEOL") and unit == "%":
            val /= 100.0
            conversions.append({"field": key, "from": "%", "to": "ratio", "factor": 0.01})
            unit = "ratio"
        elif component_type == "PAN" and key in _PAN_TEMPERATURE_FIELDS and unit in _PAN_PERCENT_PER_K:
            conversions.append({"field": key, "from": unit, "to": "pct_per_degC", "factor": 1.0})
            unit = "pct_per_degC"
        elif key == "ResInterne" and unit == "Ohm":
            val *= 1000.0
            conversions.append({"field": key, "from": "Ohm", "to": "mOhm", "factor": 1000.0})
            unit = "mOhm"
        parsed[key] = (val, unit)

    def req(key: str) -> float:
        if key not in parsed:
            raise ValueError(f"Zero-template {component_type} synthesis requires declared field: {key}")
        return parsed[key][0]

    opt = lambda key, default=None: parsed[key][0] if key in parsed else default
    def opt_int(key, default=None):
        if key not in parsed:
            return default
        value = parsed[key][0]
        if not value.is_integer():
            raise ValueError(f"{key} must be a whole count")
        return int(value)
    defaulted: dict[str, dict[str, Any]] = {}

    def _mark_default(field: str, value: Any, unit: str, impact: str, reason: str) -> None:
        if field not in parsed:
            defaulted[field] = {"value": value, "unit": unit, "impact": impact, "reason": reason}

    adv_kwargs = extract_advanced_physics_kwargs(component_type, advanced_physics)

    if component_type == "BTR":
        text, meta = synthesize_btr_from_datasheet(
            manufacturer=manufacturer, model=model, chemistry=chemistry,
            capacity_ah=opt("CapNomC10"), energy_kwh=opt("EnergyKWh"), nominal_voltage_v=opt("VNom"),
            n_cells_s=opt_int("NCellSerie"), n_cells_p=opt_int("NCellParall", 1),
            internal_resistance_mohm=opt("ResInterne"), coulombic_efficiency=opt("EfficI"),
            max_charge_current_a=opt("IMaxCharge"), max_discharge_current_a=opt("IMaxDischarge"),
            cycle_life_80dod=opt_int("CycleLife80DOD"), soh_eol=opt("SOHEOL", 0.80),
            lifetime_years_20c=opt("DureeVie20"), width_m=opt("Width", 0.60), height_m=opt("Height", 0.25),
            depth_m=opt("Depth", 0.55), weight_kg=opt("Weight", 85.0), source_note=source_note,
            **adv_kwargs,
        )
        _mark_default("VNom", meta["nominal_voltage_v"], "V", "electrical", "derived from cell count x nominal cell voltage")
        _mark_default("NCellSerie", meta["n_cells_s"], "count", "electrical", "derived from VNom or default module series count")
        _mark_default("NCellParall", meta["n_cells_p"], "count", "electrical", "default 1 parallel cell string")
        _mark_default("ResInterne", round(meta["internal_resistance_ohm"] * 1000.0, 3), "mOhm", "electrical", "chemistry default I10 IR drop")
        _mark_default("EfficI", meta["coulombic_efficiency"], "ratio", "electrical", f"{meta['chemistry']} default coulombic efficiency")
        _mark_default("IMaxCharge", meta["max_charge_current_a"], "A", "electrical", "default 0.5C charge current ceiling")
        _mark_default("IMaxDischarge", meta["max_discharge_current_a"], "A", "electrical", "default 1.0C discharge current ceiling")
        _mark_default("CycleLife80DOD", meta["cycle_life_80dod"], "cycles", "electrical", f"{meta['chemistry']} default cycle life at 80% DOD")
        _mark_default("SOHEOL", 0.80, "ratio", "electrical", "default 80% end-of-life SOH")
        _mark_default("DureeVie20", 15.0 if meta["chemistry"] == "LFP" else 12.0, "years", "electrical", "chemistry default calendar lifetime")
        for f, v, u in (("Width", 0.60, "m"), ("Height", 0.25, "m"), ("Depth", 0.55, "m"), ("Weight", 85.0, "kg")):
            _mark_default(f, v, u, "mechanical", "default battery module physical envelope")
    elif component_type == "PAN":
        isc, voc = req("ISC"), req("Voc")
        def _temp_coeff(key, target_unit, scale_pct, ref_val):
            if key not in parsed:
                return None
            val, unit = parsed[key]
            if unit == "pct_per_degC":
                conversions.append({"field": key, "from": unit, "to": target_unit, "factor": ref_val * 10.0})
                return ref_val * (val / 100.0) * 1000.0
            if unit in scale_pct:
                conversions.append({"field": key, "from": unit, "to": target_unit, "factor": 1000.0})
                return val * 1000.0
            return val

        cis = pan_technol == "mtCIS"
        cdte = pan_technol == "mtCdTe"
        pnom = req("PNom")
        default_ncels = (
            None if cis
            else max(1, min(500, int(round(voc / 0.85)))) if cdte
            else 72
        )
        ncels = opt_int("NCelS", default_ncels)
        legacy_aliases = ("al_bsf", "mono_full", "poly_full")
        # The public API uses 'auto' for an omitted technology.
        tech = str(cell_technology or "").strip().lower()
        is_half_cut_hint = (ncels is not None and ncels >= 96) or bool(_HALF_CUT_MODEL_RE.search(model))
        legacy_small = (not cis and not cdte) and pnom <= 340 and ncels <= 66
        legacy_poly = (not cis and not cdte) and pan_technol == "mtSiPoly" and ncels <= 72 and pnom <= 385
        legacy_72_low_isc = (not cis and not cdte) and ncels <= 72 and pnom <= 385 and isc < 10.5
        legacy = (
            not cis
            and not cdte
            and tech in ("", "auto", *legacy_aliases)
            and not is_half_cut_hint
            and (legacy_small or legacy_poly or legacy_72_low_isc)
        )
        family = (
            "legacy full-cell silicon (PNom <= 340 W, NCelS <= 66)"
            if legacy_small
            else "legacy full-cell polycrystalline silicon (NCelS <= 72, PNom <= 385 W)"
            if legacy_poly
            else "legacy full-cell silicon (NCelS <= 72, PNom <= 385 W, ISC < 10.5 A)"
        )
        ncelp = opt_int("NCelP", 1 if (cdte or legacy) else 2)
        ndiode = opt_int("NDiode", 1 if cdte else 3)
        coeff_voc = _temp_coeff("muVocSpec", "mV/degC", ("V_per_degC",), voc)
        if coeff_voc is None:
            if cdte:
                coeff_voc = round(-0.28 * voc * 10.0, 2)
            elif legacy:
                coeff_voc = round(-0.32 * voc * 10.0, 2)
        vmax_iec = opt("VMaxIEC", opt("VMaxUL", 1500.0))
        vmax_ul = opt("VMaxUL", opt("VMaxIEC", 1500.0))
        text, meta = synthesize_pan_from_datasheet(
            manufacturer=manufacturer, model=model, pnom_w=pnom, isc_a=isc, voc_v=voc,
            imp_a=req("Imp"), vmp_v=req("Vmp"),
            width_m=opt("Width") if cis else req("Width"), height_m=opt("Height") if cis else req("Height"),
            depth_m=opt("Depth", 0.035), weight_kg=opt("Weight", 28.0),
            n_cells_s=ncels, n_cells_p=ncelp, n_diode=ndiode,
            mu_isc_ma_per_c=_temp_coeff("MuISC", "mA/degC", ("A_per_degC",), isc),
            mu_voc_mv_per_c=coeff_voc,
            mu_pmp_pct_per_c=opt("muPmpReq", None if cis else -0.29 if cdte else -0.42 if legacy else -0.32),
            bifaciality_factor=opt("BifacialityFactor"),
            vmax_iec_v=vmax_iec, vmax_ul_v=vmax_ul,
            technol=pan_technol, cell_technology="auto" if tech in legacy_aliases else cell_technology,
            iam_preset=iam_preset, source_note=source_note,
            **adv_kwargs,
        )
        _mark_default(
            "NCelS", ncels, "count", "electrical",
            f"CdTe thin-film: derived {ncels} monolithic series cells from Voc / 0.85 V"
            if cdte
            else f"{family}: default 72 series cells"
            if legacy
            else "default 72 series cells per half-cut string",
        )
        _mark_default(
            "NCelP", ncelp, "count", "electrical",
            "CdTe thin-film: default 1 monolithic series string"
            if cdte
            else family + ": assumed one full-cell string"
            if legacy
            else "default 2 parallel twin half-cell strings",
        )
        _mark_default(
            "NDiode", ndiode, "count", "electrical",
            "CdTe thin-film: default 1 bypass diode" if cdte else "default 3 bypass diodes",
        )
        _mark_default("MuISC", meta["mu_isc_ma_per_c"], "mA/degC", "electrical", "default +0.045%/degC Isc temperature coefficient")
        _mark_default(
            "muVocSpec", meta["mu_voc_mv_per_c"], "mV/degC", "electrical",
            "CdTe thin-film: assumed -0.28%/degC of Voc"
            if cdte
            else family + ": assumed -0.32%/degC of Voc"
            if legacy
            else "default -0.26%/degC of Voc",
        )
        _mark_default(
            "muPmpReq", meta["mu_pmp_pct_per_c"], "pct_per_degC", "electrical",
            "CdTe thin-film: assumed -0.29%/degC Pmp"
            if cdte
            else family + ": assumed -0.42%/degC Pmp"
            if legacy
            else "default -0.32%/degC Pmp",
        )
        for key, other, voltage in (("VMaxIEC", "VMaxUL", vmax_iec), ("VMaxUL", "VMaxIEC", vmax_ul)):
            reason = (f"mirrored {other}; not separately cited" if other in parsed
                      else "default 1500 V; neither system voltage rating was declared")
            _mark_default(key, voltage, "V", "electrical", reason)
        for f, v, u in (("Depth", 0.035, "m"), ("Weight", 28.0, "kg")):
            _mark_default(f, v, u, "mechanical", "default PV module mechanical thickness/weight")
    else:
        def tri(prefix):
            fields = [f"{prefix}{i}" for i in (1, 2, 3)]
            supplied = [parsed[field][0] for field in fields if field in parsed]
            if supplied and len(supplied) != len(fields):
                raise ValueError(f"OND three-voltage synthesis requires the full input group: {', '.join(fields)}")
            return tuple(supplied) if supplied else None
        pnom_kw = req("PNomConv")
        points = adv_kwargs.pop("input_output_points_w", None)
        eff_max = opt("EfficMax", 98.5)
        idc_default, idc_reason = derived_idc_max or (0.0, "0 A (no DC current clipping limit declared)")
        text, meta = synthesize_ond_from_datasheet(
            manufacturer=manufacturer, model=model, pnom_ac_kw=pnom_kw, pmax_ac_kw=opt("PMaxOUT"),
            vmpp_min_v=req("VMppMin"), vmpp_max_v=req("VMPPMax"), vabs_max_v=req("VAbsMax"),
            effic_max_pct=eff_max, effic_euro_pct=opt("EfficEuro"), vout_ac_v=opt("VOutConv"),
            phases=opt_int("phases", 3), nb_mppt=opt_int("NbMPPT", 2), nb_inputs=opt_int("NbInputs"),
            idc_max_a=opt("IDCMax", idc_default), p_seuil_w=opt("PSeuil"), night_loss_w=opt("Night_Loss"),
            width_m=opt("Width", 0.70), height_m=opt("Height", 0.65), depth_m=opt("Depth", 0.35),
            weight_kg=opt("Weight", 75.0), three_voltage_voltages=tri("VNomEff"),
            three_voltage_effic_max=tri("EfficMaxV"), three_voltage_effic_euro=tri("EfficEuroV"),
            source_note=source_note, **adv_kwargs,
        )
        if points is not None:
            from ._ac_ceiling import bind_input_output_curve
            text, meta = bind_input_output_curve(text, meta, points, wake=req("PSeuil"),
                                                 maximum_kw=req("PMaxOUT"))
        pnom_w = pnom_kw * 1000.0
        _mark_default("PMaxOUT", pnom_kw, "kW", "electrical", "defaulted equal to PNomConv")
        _mark_default("EfficMax", eff_max, "%", "electrical", "default 98.5% peak inverter efficiency")
        _mark_default("EfficEuro", round(eff_max - 0.3, 2), "%", "electrical", "default EfficMax - 0.3% European efficiency")
        _mark_default("VOutConv", meta["vout_ac_v"], "V", "electrical", "default nominal AC grid voltage by power/phase")
        _mark_default("phases", 3, "count", "electrical", "default 3-phase inverter")
        _mark_default("NbMPPT", meta["nb_mppt"], "count", "electrical", "default 2 MPPT trackers")
        _mark_default("NbInputs", meta["nb_inputs"], "count", "electrical", "default 2 DC inputs per MPPT")
        _mark_default("IDCMax", idc_default, "A", "electrical", idc_reason)
        _mark_default("PSeuil", round(max(5.0, 0.005 * pnom_w), 2), "W", "electrical", "default 0.5% PNom startup threshold")
        _mark_default("Night_Loss", round(max(1.0, 0.0001 * pnom_w), 2), "W", "electrical", "default 0.01% PNom standby night loss")
        for f, v, u in (("Width", 0.70, "m"), ("Height", 0.65, "m"), ("Depth", 0.35, "m"), ("Weight", 75.0, "kg")):
            _mark_default(f, v, u, "mechanical", "default inverter physical envelope (0.70x0.65x0.35 m, 75 kg)")
    return text, meta, conversions, {k: str(v[0]) for k, v in parsed.items()}, defaulted


def _validate_candidate_bytes(store, component_type: str, candidate: str, *, bom: bool) -> tuple[bytes, dict, dict]:
    data = (b"\xef\xbb\xbf" if bom else b"") + candidate.encode("utf-8")
    validation = store._inspect(component_type, data)
    store._require_valid(validation, complete=True)
    from pvsyst_auto.components.store import electrical_inventory
    electrical = electrical_inventory(component_type, candidate)
    if electrical["status"] != "readable":
        raise ValueError("Candidate electrical fields are unreadable: " + "; ".join(electrical["issues"]))
    return data, validation, electrical


def _commit_sourced_component(
    store, component_type: str, new_name: str, data: bytes, manifest, result: dict, *,
    acknowledge_inherited_model: bool, ack_message: str, dry_run: bool, issue, before_commit=None,
    verbose: bool = False,
) -> dict:
    from pvsyst_auto._response_compact import compact_component_response

    if dry_run:
        if not acknowledge_inherited_model:
            result["requires_acknowledgement"] = True
            result["next_step"] = "Re-run with dry_run=false and acknowledge_inherited_model=true to create the component."
            result["warnings"].append({
                "field": "acknowledge_inherited_model",
                "message": f"{ack_message} (pass acknowledge_inherited_model=true when calling with dry_run=false).",
            })
        preview = result
        if not verbose and "source_evidence" in result and len(result.get("diff", "")) > 288:
            preview = {**result, "diff": result["diff"][:288], "diff_truncated": True}
        return compact_component_response(preview, dry_run=True, verbose=verbose)
    if not acknowledge_inherited_model:
        issue("acknowledge_inherited_model", ack_message)
        result["status"] = "blocked"
        return compact_component_response(result, dry_run=False, verbose=verbose)
    import hashlib
    record = {k: v for k, v in result.items() if k not in ("diff", "stage", "component_created", "dry_run")}
    record["sha256"] = hashlib.sha256(data).hexdigest()
    encoded_record = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False)
    encoded_record_bytes = encoded_record.encode("utf-8")
    with store.lock:
        if _new_paths(store, component_type, new_name)[1] != manifest:
            raise ValueError("Source record location changed")
        if before_commit is not None:
            before_commit()
        manifest.parent.mkdir(parents=True, exist_ok=True)
        result["stage"] = "creation"
        publish_new(manifest, encoded_record_bytes)
        try:
            store._new(component_type, new_name, data)
        except BaseException:
            manifest.unlink(missing_ok=True)
            raise
    result["artifacts"] = {
        **result.get("artifacts", {}),
        "component_sha256": record["sha256"],
        "source_record_sha256": hashlib.sha256(encoded_record_bytes).hexdigest(),
    }
    result.update(stage="created", component_created=True)
    notes = list(result.get("notes") or ())
    notes.append("If PVsyst GUI is currently open, restart PVsyst GUI to detect newly created ComposPV/ components.")
    result["notes"] = notes
    return compact_component_response(result, dry_run=False, verbose=verbose)


def _new_paths(store, component_type, new_name):
    target = store._path(component_type, new_name)
    manifest = workspace_file(store.workspace, "Results", new_name + ".sources.json", ".json")
    for path in (target, manifest):
        if path.exists() or (path.parent.exists() and any(m.name.casefold() == path.name.casefold() for m in path.parent.iterdir())):
            raise FileExistsError("Choose new component and source-record names; already exists: " + path.name)
    return target, manifest


def _binding_fields(component_type, template_name=None):
    fields = {k: (u, ("scalar", k)) for k, u in SCALAR_UNITS[component_type].items()}
    if component_type == "PAN" and not template_name:
        for key in _PAN_TEMPERATURE_FIELDS:
            fields[key] = (SCALAR_UNITS["PAN"][key] + _PAN_PERCENT_PER_K, ("scalar", key))
    fields.update({k: (u, ("commercial", k)) for k, u in DIMENSION_UNITS.items()})
    return fields


_DERATING_KEYS = ("p_lim1_kw", "p_lim_abs_kw", "tp_lim1_c", "tp_lim_abs_c", "tp_max_c", "tp_nom_c")


def _declaration_example(binding, declarations, sources, fields, identity, model, strict_lexer):
    from ._citation_spans import rating_example
    from .source_binding import DECLARATION_KEYS, bind_source_values

    registered = binding.get("registered_source_ids", [])
    for record in binding["provenance"]:
        if record["reference_match"] and record["field"] in binding["values"]:
            return {"source_id": record["sourceID"],
                    **{key: record[key] for key in DECLARATION_KEYS if record.get(key) is not None}}
    for source_id in registered:
        source = sources[source_id]
        examples = [{**item, "source_id": source_id} for item in declarations
                    if item.get("source_id") not in registered and isinstance(item.get("excerpt"), str)
                    and item["excerpt"] in source["text"]]
        examples.append(rating_example(source_id, source, fields))
        for example in examples:
            if not example:
                continue
            checked = bind_source_values(manufacturer_model=identity, component_model=model,
                                         sources={source_id: source}, declarations=[example],
                                         field_specs=fields, strict_lexer=strict_lexer)
            if not checked["issues"]:
                return example
    return None


def _component_preflight(component_type, template_name, manufacturer, model, sources, declarations,
                         advanced_physics, *, strict_lexer=False, required=(), conflicts=()):
    from .source_binding import bind_source_values

    fields = _binding_fields(component_type, template_name)
    identity = f"{manufacturer} {model}"
    binding = bind_source_values(manufacturer_model=identity, sources=sources, declarations=declarations,
                                 field_specs=fields, strict_lexer=strict_lexer, component_model=model)
    issues = binding["issues"]
    issues.extend(conflicts)
    values = binding["values"]
    if not declarations:
        issues.append({"field": "declarations", "message": "Supply at least one cited numeric field"})
    try:
        extract_advanced_physics_kwargs(component_type, advanced_physics)
    except ValueError as exc:
        issues.append({"field": "advanced_physics", "message": str(exc)})
    if not isinstance(advanced_physics, dict):
        advanced_physics = {}
    derating = advanced_physics.get("thermal_derating")
    bad_keys = []
    if component_type == "OND" and derating is not None:
        if not isinstance(derating, dict):
            issues.append({"field": "advanced_physics.thermal_derating", "message": "thermal_derating must be an object"})
        else:
            bad_keys = sorted(str(key) for key in derating.keys() - _DERATING_KEYS)
            if bad_keys:
                issues.append({"field": "advanced_physics.thermal_derating", "message":
                               "thermal_derating contains unsupported key(s): " + ", ".join(bad_keys)})
    needed = list(required)
    if not template_name:
        if component_type == "PAN":
            needed.extend(("PNom", "Vmp", "Imp", "Voc", "ISC"))
            if "Width" not in values or "Height" not in values:
                material, _ = cited_pan_technology(binding["provenance"], sources, model)
                if material != "mtCIS":
                    needed.extend(("Width", "Height"))
        elif component_type == "OND":
            needed.extend(("PNomConv", "VMppMin", "VMPPMax", "VAbsMax"))
            for prefix in ("VNomEff", "EfficMaxV", "EfficEuroV"):
                group = [prefix + str(index) for index in (1, 2, 3)]
                if any(key in values for key in group):
                    needed.extend(group)
            if advanced_physics.get("input_output_points_w") is not None:
                needed.extend(("PSeuil", "PMaxOUT"))
        elif not {"EnergyKWh", "CapNomC10"}.intersection(values):
            issues.append({"field": "declarations", "message": "Declare CapNomC10 or EnergyKWh"})
    missing = [key for key in dict.fromkeys(needed) if key not in values]
    if missing:
        issues.append({"field": "declarations", "message": "Missing required fields: " + ", ".join(missing)})
    if not issues:
        return binding, {}
    registered = binding.get("registered_source_ids", [])
    items = [item for item in declarations if isinstance(item, dict)] if isinstance(declarations, list) else []
    bad_sources = sorted({item["source_id"] for item in items if isinstance(item.get("source_id"), str)
                          and item["source_id"] not in registered})
    bad_fields = sorted({item["field"] for item in items if isinstance(item.get("field"), str)
                         and item["field"] not in fields})
    details = {"allowed_fields": {key: list(spec[0]) for key, spec in sorted(fields.items())},
               "registered_source_ids": registered, "unknown_source_ids": bad_sources,
               "unsupported_fields": bad_fields, "missing_required_fields": missing,
               "next_step": "Supply declarations using registered source IDs, supported fields and verbatim citations."}
    if component_type == "OND":
        details.update(allowed_derating_keys=list(_DERATING_KEYS), unsupported_derating_keys=bad_keys)
        if bad_fields:
            details["field_guidance"] = (
                "Use phases=1 or 3 (native Converter.MonoTri) and VNomEff1/VNomEff2/VNomEff3 for the voltage vector. "
                "IDCMax is the Converter.IDCMax clipping limit. Native IMaxDC is a separate rating. "
                "IMaxDC and per-MPPT fields such as IscMaxMain/IscMaxSec have no sourced synthesis input."
            )
    example = _declaration_example(binding, items, sources, fields, identity, model, strict_lexer)
    if example:
        details["declaration_template"] = example
    return binding, details


def build_sourced_component(store, *, component_type, new_name, manufacturer, model, sources, declarations,
                            template_name=None, chemistry="LFP", source_library="workspace",
                            dry_run=True, acknowledge_inherited_model=False, strict_lexer=False,
                            cell_technology="auto", iam_preset="auto", advanced_physics=None, verbose=False,
                            derived_idc_max: tuple[float, str] | None = None):
    """Preview or create a new component from cited values (template-derived or zero-template)."""
    result = {"status": "blocked", "stage": "preflight", "dry_run": dry_run, "issues": [], "warnings": [],
              "provenance": [], "component_created": False, "artifacts": {}, "model_refitted": False}

    def issue(field, message):
        result["issues"].append({"field": field, "message": str(message)})

    if not isinstance(component_type, str) or component_type not in SCALAR_UNITS:
        issue("component_type", "Use PAN, OND, or BTR")
    for name, value in (("manufacturer", manufacturer), ("model", model)):
        if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable() or len(value.encode("utf-8")) > 80:
            issue(name, "Use 1..80 UTF-8 bytes of single-line printable text without surrounding spaces")
    if type(dry_run) is not bool or type(acknowledge_inherited_model) is not bool or type(verbose) is not bool:
        issue("options", "Use strict booleans")
    if result["issues"]:
        return result

    binding, details = _component_preflight(component_type, template_name, manufacturer, model, sources,
                                           declarations, advanced_physics, strict_lexer=strict_lexer)
    result.update(issues=binding["issues"], warnings=binding["warnings"], provenance=binding["provenance"])
    if details:
        result.update(details)
        return result
    if component_type == "OND":
        topology = derive_bound_topology(
            sources=sources, declarations=declarations, binding=binding, component_model=model,
        )
        if topology:
            result["topology_derivation"] = topology
            if topology["status"] == "ambiguous":
                issue("NbInputs", "; ".join(topology["issues"]))
                return result
        if topology and "NbInputs" not in binding["values"]:
            source_record = next(
                (record for record in binding["provenance"]
                 if record.get("field") == "NbMPPT" and record.get("sourceID") == topology["source_id"]),
                {},
            )
            binding["values"]["NbInputs"] = [{
                "value": topology["value"], "unit": "count", "target": ("scalar", "NbInputs"),
                "source_id": topology["source_id"], "source_kind": "derived", "page": source_record.get("page"),
                "label": source_record.get("locator"), "derivation": topology["derivation"],
            }]
            binding["provenance"].append({
                **{key: value for key, value in source_record.items() if key not in ("value_span", "unit_span", "unit_binding")},
                "field": "NbInputs", "value": topology["value"], "unit": "count",
                "source_value_text": None, "source_unit_text": None, "derived": True,
                "derivation": topology["derivation"], "reference_match": True,
            })

    try:
        with store.lock:
            target, manifest = _new_paths(store, component_type, new_name)
            if template_name:
                original_path = store._path(component_type, template_name, source_library)
                original = store._read(original_path)
        source_ids = sorted({item["sourceID"] for item in result["provenance"]})

        pan_technol, technology_source_ids = None, []
        if component_type == "PAN":
            from pvsyst_auto.components._pan_text import select_pan

            material_sources = dict(sources)
            for source_id in source_ids:
                source = sources[source_id]
                if source["kind"] != "manufacturer":
                    continue
                scoped = select_pan(source["text"], model).material_text
                if scoped is not None:
                    material_sources[source_id] = {**source, "title": "", "text": scoped}
            pan_technol, technology_source_ids = cited_pan_technology(result["provenance"], material_sources, model)
        if not template_name:
            if (component_type != "OND" or "IDCMax" in binding["values"] or "NbMPPT" not in binding["values"]
                    or binding["values"]["NbMPPT"][0]["source_kind"] == "assumption"):
                derived_idc_max = None
            source_note = "Zero-template datasheet synthesis; "
            if derived_idc_max:
                source_note += "IDCMax derived from NbMPPT x A per MPPT; "
                idc_disclosure = f"IDCMax={derived_idc_max[0]:g} A {derived_idc_max[1]}."
                result["warnings"].append({"field": "IDCMax", "message": idc_disclosure})
            source_note = (source_note + "cited " + ", ".join(source_ids))[:1000]
            if component_type == "PAN" and pan_technol is None:
                issue("Technol", "Cite unambiguous manufacturer material evidence for the exact PAN model "
                      "(monocrystalline silicon, polycrystalline silicon, CdTe thin-film, or CIS/CIGS)")
                return result
            candidate, synth_meta, conversions, requested, defaulted_fields = _build_zero_template_candidate(
                component_type, manufacturer=manufacturer, model=model, values=binding["values"],
                source_note=source_note, chemistry=chemistry,
                cell_technology=cell_technology, iam_preset=iam_preset,
                advanced_physics=advanced_physics, pan_technol=pan_technol,
                derived_idc_max=derived_idc_max,
            )
            if component_type == "PAN" and not technology_source_ids:
                defaulted_fields["Technol"] = {"value": pan_technol, "unit": None, "impact": "electrical",
                    "reason": "No material supplied. Provisional silicon proxy requires explicit review and acknowledgement"}
            bom = not candidate.isascii()
            data, validation, electrical = _validate_candidate_bytes(store, component_type, candidate, bom=bom)
            diff = "".join(difflib.unified_diff([], candidate.splitlines(keepends=True), fromfile="<zero-template>", tofile=new_name))
            curves = battery_curve_inventory(candidate) if component_type == "BTR" else curve_inventory(component_type, candidate)
            elec_defaults = [f"{k}={v['value']} {v['unit'] or ''}".rstrip() for k, v in defaulted_fields.items() if v["impact"] == "electrical"]
            mech_defaults = [f"{k}={v['value']} {v['unit']}" for k, v in defaulted_fields.items() if v["impact"] == "mechanical"]
            if elec_defaults:
                result["warnings"].append({
                    "field": "defaulted_fields",
                    "message": (
                        f"Electrical parameters were not declared and auto-filled with defaults: {', '.join(elec_defaults)}. "
                        "Proactively search the official manufacturer datasheet online and supply cited values before final engineering sign-off."
                    ),
                })
            for key in ("NCelS", "NCelP", "NDiode", "muVocSpec", "muPmpReq", "VMaxIEC", "VMaxUL"):
                reason = defaulted_fields.get(key, {}).get("reason", "")
                if reason.startswith(("legacy full-cell", "CdTe thin-film", "mirrored")):
                    result["warnings"].append({"field": key, "message": reason})
            if mech_defaults:
                result["warnings"].append({
                    "field": "defaulted_fields",
                    "message": f"Mechanical dimensions/weight were not declared and auto-filled with defaults: {', '.join(mech_defaults)}.",
                })
            if component_type == "OND" and "VOutConv" in defaulted_fields:
                result["warnings"].append({
                    "field": "VOutConv",
                    "message": (
                        f"Critical AC grid voltage VOutConv was NOT declared and was only defaulted to "
                        f"{defaulted_fields['VOutConv']['value']} V for preview. Declare cited VOutConv from the "
                        "official datasheet (e.g., 400 V LV vs 800 V MV) before engineering design."
                    ),
                })
            missing_critical = (
                [field for field in ("VOutConv", "IDCMax") if field in defaulted_fields
                 and not (field == "IDCMax" and derived_idc_max and defaulted_fields[field]["value"] > 0)]
                if component_type == "OND" else []
            )
            web_queries = (
                build_datasheet_web_queries(component_type, manufacturer, model, list(defaulted_fields.keys()))
                if defaulted_fields else []
            )
            result.update(
                status="needs_review", stage="preview", model_refitted=(component_type == "PAN"),
                synthesized=True, synthesized_metadata=synth_meta,
                **({"advanced_physics": advanced_physics} if advanced_physics else {}),
                defaulted_fields=defaulted_fields,
                **({"missing_critical_fields": missing_critical} if missing_critical else {}),
                **({"recommended_web_queries": web_queries} if web_queries else {}),
                artifacts={"component": str(target), "source_record": str(manifest)},
                template=None, requested_fields=requested, identity={"manufacturer": manufacturer, "model": model},
                unit_conversions=conversions, utf8_bom=bom, acknowledgement=acknowledge_inherited_model,
                inherited_fields={}, inherited_curves=curves,
                validation={k: validation[k] for k in ("structural_errors", "warnings", "known_value_errors")},
                diff=diff[:4000], diff_truncated=len(diff) > 4000, diff_lines=len(diff.splitlines()),
            )
            if component_type in ("PAN", "OND"):
                result["source_evidence"] = reconstruction_evidence(
                    component_type, model, result, electrical, technology_source_ids)
                if synth_meta.get("curve_basis"):
                    limitations = result["source_evidence"]["limitations"]
                    result["source_evidence"]["limitations"] = [
                        item for item in limitations if item != "Model curves are synthesized from selected parameters."
                    ] + [synth_meta["curve_basis"]]
                    result["warnings"].append({"field": "input_output_points_w", "message": synth_meta["curve_basis"]})
                if (component_type == "OND" and "PMaxOUT" in requested
                        and float(requested["PMaxOUT"]) > float(requested["PNomConv"])
                        and not (synth_meta.get("thermal_derating") or {}).get("overload_enabled")):
                    message = ("PMaxOUT exceeds PNomConv but native overload is not enabled. Do not assume "
                               "extended duty without documented temperature conditions and EOutInv verification.")
                    result["warnings"].append({"field": "PMaxOUT", "message": message})
                    result["source_evidence"]["limitations"].append(message)
                if derived_idc_max:
                    result["source_evidence"]["limitations"].append(idc_disclosure)
            return _commit_sourced_component(
                store, component_type, new_name, data, manifest, result,
                acknowledge_inherited_model=acknowledge_inherited_model,
                ack_message="Preview the synthesized model and set acknowledge_inherited_model=true before creation",
                dry_run=dry_run, issue=issue, verbose=verbose,
            )

        if advanced_physics:
            raise ValueError("advanced_physics is only supported in zero-template synthesis (omit template_name)")
        text = store._text(component_type, original)[1]
        if text is None:
            raise ValueError("This entry requires a complete UTF-8 text template, not legacy binary PAN")
        store._require_valid(store._inspect(component_type, original), complete=True)
        blocks = objects(text)
        root, = [b for b in blocks if not b.path]
        if component_type == "PAN" and (pan_technol is None or (technology_source_ids and root.one("Technol")[1] != pan_technol)):
            raise ValueError("Template PAN technology conflicts with cited material for the exact target model")
        if len({b.path for b in blocks}) != len(blocks):
            raise ValueError("Repeated owning object path in template")
        commercial = [b for b in blocks if b.path == COMMERCIAL_PATH]
        if len(commercial) > 1:
            raise ValueError("Ambiguous commercial object")
        for key in ("Manufacturer", "Model", "DataSource"):
            for block in (root, *commercial):
                if len(block.fields.get(key, [])) > 1:
                    raise ValueError("Repeated owning identity field: " + key)
            identities = [vals[0][1] for block in (root, *commercial) if (vals := block.fields.get(key))]
            if key != "DataSource" and len(set(identities)) > 1:
                raise ValueError("Root and commercial identity disagree: " + key)

        source_note = ("User-defined from " + template_name + "; cited " + ", ".join(source_ids)
                       + "; inherited physics/curves, not refitted")[:1000]
        identity = {"Manufacturer": manufacturer, "Model": model, "DataSource": source_note}
        scalar, form, conversions = {}, {}, []
        for key, entries in binding["values"].items():
            entry, = entries
            value = entry["value"]
            if key in ("muVocSpec", "muPmpReq"):
                if value >= 0:
                    raise ValueError(key + " must be negative")
            elif value <= 0:
                raise ValueError(key + " must be positive")
            if key in ("EfficMax", "EfficEuro") and value > 100:
                raise ValueError(key + " must be a percentage in (0,100]")
            if key in DIMENSION_UNITS:
                if entry["unit"] == "mm":
                    value /= 1000
                    conversions.append({"field": key, "from": "mm", "to": "m", "factor": 0.001})
                form[key] = str(value)
            else:
                scalar[key] = str(value)
        candidate = store._replace_fields(component_type, text, scalar) if scalar else text
        if commercial and root.one("Version")[1] in NATIVE_TEXT:
            candidate = replace_commercial(component_type, candidate, {**form, **identity})
            lines = candidate.splitlines(keepends=True)
            edited_root, = [b for b in objects(candidate) if not b.path]
            for key, value in identity.items():
                if key in edited_root.fields:
                    lines[edited_root.one(key)[0]] = replace_value(lines[edited_root.one(key)[0]], value)
            candidate = "".join(lines)
        else:
            if form:
                raise ValueError(f"Dimension edits require the verified {TEXT_LABEL} commercial form; use an eligible template")
            candidate = store._replace_fields(component_type, candidate, identity)
            lines = candidate.splitlines(keepends=True)
            if "Comment" in root.fields:
                index, comment = root.one("Comment")
                if len(comment.split("\t")) >= 2:
                    lines[index] = replace_value(lines[index], f"{manufacturer}\t{model}\tUser-defined template model")
            candidate = "".join(lines)

        bom = original.startswith(b"\xef\xbb\xbf") or not candidate.isascii()
        data, validation, electrical = _validate_candidate_bytes(store, component_type, candidate, bom=bom)
        declared = electrical["fields"]
        if component_type == "PAN":
            for key in ("ISC", "Voc", "Imp", "Vmp"):
                if declared[key]["status"] != "declared":
                    raise ValueError("Candidate has invalid reference-point field: " + key)
            if declared["Vmp"]["value"] >= declared["Voc"]["value"] or declared["Imp"]["value"] >= declared["ISC"]["value"]:
                raise ValueError("Require Vmp < Voc and Imp < Isc at the reference point")
        elif component_type == "OND":
            for key in ("PNomConv", "PMaxOUT", "VMppMin", "VMPPMax", "VAbsMax"):
                if declared[key]["status"] != "declared":
                    raise ValueError("Candidate has invalid converter field: " + key)
            if not declared["VMppMin"]["value"] < declared["VMPPMax"]["value"] <= declared["VAbsMax"]["value"]:
                raise ValueError("Require VMppMin < VMPPMax <= VAbsMax")
            if declared["PMaxOUT"]["value"] < declared["PNomConv"]["value"]:
                raise ValueError("Require PMaxOUT >= PNomConv")
            converter, = [b for b in objects(candidate) if b.path == "Converter"]
            if "EfficEuro" in converter.fields and float(converter.one("EfficEuro")[1]) > float(converter.one("EfficMax")[1]):
                raise ValueError("Require EfficEuro <= EfficMax")
        elif component_type == "BTR":
            if declared["CapNomC10"]["status"] != "declared":
                raise ValueError("Candidate has invalid battery capacity: CapNomC10")

        edited_fields = {"Manufacturer", "Model", "DataSource", *scalar, *form}
        if component_type == "PAN":
            edited_fields.update(alias for key in scalar for alias in PAN_ALIASES.get(key, (key,)))
            edited_fields.update({"LargApp"} if "Width" in form else set())
            edited_fields.update({"LongApp"} if "Height" in form else set())
        candidate_blocks = {b.path: b for b in objects(candidate)}
        curves = battery_curve_inventory(text) if component_type == "BTR" else curve_inventory(component_type, text)
        result.update(
            status="needs_review", stage="preview",
            artifacts={"component": str(target), "source_record": str(manifest)},
            template={"name": template_name, "library": source_library, "version": root.one("Version")[1]},
            requested_fields={**scalar, **form}, identity={"manufacturer": manufacturer, "model": model},
            unit_conversions=conversions, utf8_bom=bom, acknowledgement=acknowledge_inherited_model,
            inherited_fields={
                b.path or "root": {k: [v[:256] for _, v in entries] for k, entries in b.fields.items()
                                   if k not in edited_fields
                                   and [v for _, v in entries] == [v for _, v in candidate_blocks[b.path].fields.get(k, [])]}
                for b in blocks
            },
            inherited_curves=curves,
            validation={k: validation[k] for k in ("structural_errors", "warnings", "known_value_errors")},
        )
        diff = "".join(difflib.unified_diff(text.splitlines(keepends=True), candidate.splitlines(keepends=True),
                                            fromfile=template_name, tofile=new_name))
        result.update(diff=diff[:4000], diff_truncated=len(diff) > 4000, diff_lines=len(diff.splitlines()))

        def _ensure_unchanged():
            if store._read(original_path) != original:
                raise ValueError("Template changed while preparing the component")

        result["source_evidence"] = reconstruction_evidence(component_type, model, result, electrical, technology_source_ids)
        return _commit_sourced_component(
            store, component_type, new_name, data, manifest, result,
            acknowledge_inherited_model=acknowledge_inherited_model,
            ack_message="Preview the inherited model and explicitly acknowledge it before creation",
            dry_run=dry_run, issue=issue, before_commit=_ensure_unchanged, verbose=verbose,
        )
    except CISSynthesisBlocked as exc:
        issue("Technol", exc)
        result["synthesis_diagnostics"] = exc.diagnostics
        result["technology_source_ids"] = technology_source_ids
    except (ValueError, OSError, TypeError) as exc:
        issue("component", exc)
        result["status"] = "failed" if result["stage"] == "creation" else "blocked"
        if result["status"] == "failed":
            result["warnings"].append({"field": "recovery", "message":
                "Creation failed; no source record from this attempt is retained and no existing file "
                "was overwritten. Inspect the reported paths before retrying."})
    from pvsyst_auto._response_compact import compact_component_response
    return compact_component_response(result, dry_run=dry_run, verbose=verbose)
