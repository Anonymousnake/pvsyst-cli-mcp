"""Conservative source-backed envelope for one ordinary, unshared OND bank."""
from __future__ import annotations

from decimal import Context, Decimal, localcontext
import re

from pvsyst_auto.components.source_evidence import read_sources_sidecar
from pvsyst_auto.project.paths import safe_filename
from pvsyst_auto.pvobject import objects


_SHA = re.compile(r"[0-9a-f]{64}")
_FLAG = re.compile(r"\$[0-9a-fA-F]{1,8}")
_ACTIVE_MAXIMUM = re.compile(
    r"(?:PMaxOUT|Max(?:imum)?\.? (?:active AC|AC active|active|AC) (?:output )?power)"
    r"\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)\s*kW", re.I | re.ASCII)
_NOMINAL = re.compile(
    r"(?:PNomConv|(?:Rated|Nominal|Continuous) (?:active )?AC (?:output )?power)"
    r"\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)\s*kW", re.I | re.ASCII)


def _flags(raw):
    if not _FLAG.fullmatch(raw):
        raise ValueError("Unknown native flags")
    return int(raw[1:], 16)


def _node(nodes, kind, count, identifier):
    node, = nodes
    expected_id = str(identifier) if identifier is not None else None
    if (node["kind"] != kind or node["nelements"] != {"present": True, "value": str(count)}
            or node["subarray_id"] != {"present": identifier is not None, "value": expected_id}
            or node["fields"]["NElements"] != [str(count)]
            or node["fields"].get("SubArrayId") != ([expected_id] if expected_id else None)):
        raise ValueError("Contradictory physical inverter circuit")
    return node["children"]


def _bank(parameters):
    system = parameters["system_parameters"]
    controls = parameters["power_controls"]
    factor = controls["power_factor"]
    direct = parameters["power_factor"]
    if (parameters["source_metadata"]["stored_source_values"] is not True
            or not _SHA.fullmatch(parameters["sha256"]) or system["SystemType"] != "Grid"
            or parameters.get("grid_storage") is not None or controls["mode"] != "configured"
            or _flags(system["Flags"]) & ~0x07000000
            or {"TempFixed", "TempShift", "TanPhi", "TanPhiM"}.intersection(system)
            or factor != {"mode": "none", "tan_phi": None, "monthly_tan_phi": None, "pnom_limit": "native"}
            or (direct != factor and not (direct.get("issue") and direct.get("mode") is None
                                          and "pnom_limit" not in direct and "PLimGrid" in system))):
        raise ValueError("Require an unambiguous PV-only active-power boundary")
    array, = parameters["subarrays"]
    state, values, identifier = array["inverter_state"], array["values"], array["id"]
    count = state["NInverter"]
    if (type(identifier) is not int or identifier < 1 or type(count) is not int or not 1 <= count <= 10000
            or values["NInverter"] != str(count) or values["NInvMPPT"] != "1"
            or type(state["NInvMPPT"]) is not int or state["NInvMPPT"] != 1
            or type(state["PowerSharingInverterId"]) is not int or state["PowerSharingInverterId"] != -1
            or _flags(values["Flags"]) & ~0x00140000 != 0x000A0002):
        raise ValueError("Shared, independent or ambiguous inverter counts")
    topology = parameters["topology"]
    if topology["present"] is not True or topology["issues"] != []:
        raise ValueError("Need the stored circuit tree")
    nodes = _node(topology["roots"], "InjectionPointNode", 1, None)
    strings = _node(nodes, "InverterNode", count, identifier)
    total = int(values["NStringCh"])
    per_unit, remainder = divmod(total, count)
    if (values["NStringCh"] != str(total) or per_unit < 1 or remainder
            or _node(strings, "StringNode", per_unit, identifier) != []):
        raise ValueError("Require direct, equally populated inverter strings")
    name = state["GInverter"]
    safe_filename(name, ".OND")
    return name, count


def _cited_kw(info, record, converter, field):
    item = info["electrical"]["fields"][field]
    citation, = (row for row in record["provenance"] if row["field"] == field)
    raw = converter.one(field)[1]
    if (info["source_evidence"]["field_status"][field] != "cited_exact_model"
            or field in record["defaulted_fields"] or item["status"] != "declared"
            or item["path"] != "Converter" or item["source_key"] != field or item["unit"] != "kW"
            or citation["kind"] != "manufacturer" or citation["reference_match"] is not True
            or citation["model"] != info["model"] or citation["unit"] != "kW" or citation["source_unit_text"] != "kW"
            or not citation["sourceID"].strip() or not citation["locator"].strip()
            or type(citation["value"]) not in (int, float) or not re.fullmatch(r"[0-9]{1,8}\.[0-9]{3}", raw)):
        raise ValueError("Require one manufacturer-cited active kW value")
    value = Decimal(raw)
    if value <= 0 or any(Decimal(str(number)) != value for number in (
            item["value"], citation["value"], citation["source_value_text"], record["requested_fields"][field])):
        raise ValueError("Native and supplied ratings differ")
    label = _ACTIVE_MAXIMUM if field == "PMaxOUT" else _NOMINAL
    match = label.fullmatch(" ".join(citation["excerpt"].split()))
    if not match or Decimal(match[1]) != value:
        raise ValueError("Active output ratings must be explicit, not inferred from another rating")
    return value


def _check_profile(blocks, converter, maximum):
    """Reject contradictory stored W/W points; this does not verify the supplier curve."""
    profile, = (block for block in blocks if block.object_type == "TCubicProfile")
    size = int(profile.one("NPtsEff")[1])
    wake = Decimal(converter.one("PSeuil")[1])
    if (profile.path != "Converter/ProfilPIO" or profile.one("Mode")[1] != "1"
            or not 4 <= size <= 11 or not 0 < wake < maximum * 1000):
        raise ValueError("Unsupported native conversion profile")
    previous = None
    for index in range(1, size + 1):
        input_w, output_w = map(Decimal, profile.one(f"Point_{index}")[1].split(","))
        if (not input_w.is_finite() or not 0 <= output_w <= min(input_w, maximum * 1000)
                or (previous is None and (input_w != wake or output_w != 0))
                or (previous is not None and (input_w <= previous or output_w <= 0))):
            raise ValueError("Contradictory threshold or conversion profile")
        previous = input_w


def _maximum(info, record):
    evidence = info["source_evidence"]
    if (info["type"] != "OND" or info["format"] != "text" or info["library"] != "workspace"
            or info["lines_truncated"] or info["structural_errors"] or info["known_value_errors"]
            or not _SHA.fullmatch(info["sha256"]) or record["sha256"] != info["sha256"]
            or record["identity"] != {"manufacturer": info["manufacturer"], "model": info["model"]}
            or record["source_evidence"] != evidence or record["issues"] or record["synthesized"] is not True
            or record["synthesized_metadata"].get("thermal_derating") is not None
            or evidence["classification"] != "exact_model_reconstruction" or evidence["artifact_origin"] != "synthesis"):
        raise ValueError("Require a complete, source-bound workspace OND")
    blocks = objects("\n".join(info["lines"]))
    root, = (block for block in blocks if not block.path)
    converter, = (block for block in blocks if block.path == "Converter" and block.object_type == "TConverter")
    if (root.one("Version")[1] != "8.1.7" or _flags(root.one("Flags")[1]) != 0x0570
            or converter.one("CompPMax")[1] != "Lim" or converter.one("ModeOper")[1] != "MPPT"
            or {"IsHybrid", "PLim1", "PLimAbs", "TPLimAbs"}.intersection(converter.fields)):
        raise ValueError("Unsupported inverter mode, overload or thermal derating")
    maximum = _cited_kw(info, record, converter, "PMaxOUT")
    if maximum != _cited_kw(info, record, converter, "PNomConv"):
        raise ValueError("Do not infer permission for overload from the two ratings")
    _check_profile(blocks, converter, maximum)
    return maximum


def native_inverter_limit(parameters, components):
    """Return a dumped InverterLimit or None, never an approval or a nominal fallback.

    Pass the unmodified result of VariantStore.inspect_parameters(project, variant,
    include_topology=True) and the same workspace's ComponentStore. Bind both to
    the actual run before use; re-read after each revision. Only one ordinary
    unshared grid bank and a full, hash-bound 8.1.7 synthesized workspace OND
    with independently manufacturer-cited, equal PMaxOUT and PNomConv in kW
    qualify. Requires simple explicit English rating excerpts (or native key
    labels), the ordinary single-voltage Mode 1 curve and no thermal/overload
    flags. No maximum is derived from apparent power, grid limits or MPPT data.
    The source is a plant-wide upper envelope, not a per-device, temperature,
    startup or low-load assessment. For conditional overload, other circuits,
    or missing evidence require a separately documented applicable plant cap.
    """
    try:
        name, count = _bank(parameters)
        with components.lock:
            info = components.inspect("OND", name, library="workspace", limit=200)
            record = read_sources_sidecar(components, name)
        with localcontext(Context(prec=32)):
            maximum = _maximum(info, record)
            total = maximum * count
        if Decimal(str(float(total))) != total:
            return None
        return {"max_active_kw": float(total),
                "source": f"Plant envelope: {count} x manufacturer-cited PMaxOUT {maximum} kW; "
                          f"OND sha256 {info['sha256']}; variant sha256 {parameters['sha256']}"}
    except (KeyError, TypeError, AttributeError, ValueError, OSError, ArithmeticError):
        return None
