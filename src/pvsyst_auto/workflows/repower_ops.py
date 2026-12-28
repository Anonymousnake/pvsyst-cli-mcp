"""Low-level .VC0 line mutators for brownfield repowering (circuit, cabling, losses, 3D flags)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any

from pvsyst_auto.pvobject import ObjectBlock, finite, objects, replace_value
from pvsyst_auto.energy.ageing import replace_ageing_enabled, replace_ageing_model
from pvsyst_auto.energy.dc import _format_res, _number, _resolve_pan_stc
from pvsyst_auto.energy.system import AC_FLAG, METALS as AC_METALS, SECTIONS as AC_SECTIONS, _ac_length
from pvsyst_auto.energy.transformers import apply_transformers_to_variant_lines
from pvsyst_auto.energy.cable_sections import ac_subarray_edits, section_by_subarray, section_index
from pvsyst_auto.native.variant_cache import strip_result_cache
from pvsyst_auto.native.profile import SHADING_ELEC_STRIP_MASK, VC_ROOT_SHADING_ELEC_MASK
from pvsyst_auto.project.bifacial import pan_is_bifacial, replace_bifacial
from pvsyst_auto.project.circuit import circuit_nodes
from pvsyst_auto.project.circuit_branches import validate_structure_lines
from pvsyst_auto.project.tracking import WRITABLE as TRACKING_WRITABLE, tracking_values
from pvsyst_auto.project.variant_updates import ALLOWED_ORIENTATION

LOSS_FIELDS = frozenset({"LIDLoss", "PMismMPP", "ModuleQualityLoss", "UFactor", "ageing"})
# Removing pvModuleLayout returns verified $20100900 detailed ShdElec shading to linear $20000100.


def extract_cable_def_lines(lines: list[str], node) -> list[str]:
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


def _extract_existing_node_cables(lines: list[str]) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
    dc_cables: dict[int, list[str]] = {}
    ac_cables: dict[int, list[str]] = {}
    for root in circuit_nodes(lines):
        stack = [root]
        while stack:
            node = stack.pop()
            if node.kind in ("StringNode", "InverterNode"):
                sid_raw = node.one("SubArrayId")
                if sid_raw and sid_raw.isdigit():
                    cable = extract_cable_def_lines(lines, node)
                    if cable:
                        (dc_cables if node.kind == "StringNode" else ac_cables).setdefault(int(sid_raw), cable)
            stack.extend(node.children)
    return dc_cables, ac_cables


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


def _render_inverter_node(s: dict, *, indent: str, eol: str, ac_cable: list[str] | None, dc_cable: list[str] | None) -> list[str]:
    sid, cmt = s["id"], s["comment"]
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


def _apply_asym_split_to_lines(lines: list[str], split_spec: dict, eol: str) -> list[str]:
    """Replace single subarray + InverterNode with power-sharing asymmetric MPPT subarrays."""
    from pvsyst_auto.project.synthesize import synthesize_circuit_and_subarrays

    dc_cables, ac_cables = _extract_existing_node_cables(lines)
    rec = split_spec["recommended"]
    comp = split_spec["comp"]
    orig_vals = split_spec["vals"]
    allocs = rec["subarray_allocations"]
    blocks_src = objects("".join(ln.rstrip("\r\n") + "\n" for ln in lines))
    src_sid = int(split_spec.get("subarray_id") or 1)
    src_sub_blk = next(
        (b for b in blocks_src if b.object_type == "pvSubArray" and "SubArrayId" in b.fields and int(b.one("SubArrayId")[1]) == src_sid),
        None,
    )
    raw_sub = lambda k: src_sub_blk.one(k)[1] if (src_sub_blk is not None and k in src_sub_blk.fields) else orig_vals.get(k)
    old_flags_raw = raw_sub("Flags") or "$001E0402"
    old_flags = int(old_flags_raw[1:], 16) if old_flags_raw.startswith("$") else 0x001E0402
    pmism_exp = not bool(old_flags & 0x00040000)
    pqual_exp = not bool(old_flags & 0x00100000)
    orig_oid = int(raw_sub("NoOrientation") or orig_vals["NoOrientation"])
    orig_dc = dc_cables.get(src_sid)
    orig_ac = ac_cables.get(src_sid)

    synth_subs = [
        {
            "subarray_id": int(alloc.get("subarray_id") or (idx + 1)),
            "orientation_id": orig_oid,
            "comment": alloc.get("comment") or f"PV Array Part {idx + 1}",
            "pan_name": comp["target_pan"],
            "ond_name": comp["target_ond"],
            "n_mod_serie": int(alloc.get("n_mod_serie") or rec["series_modules"]),
            "n_string_ch": int(alloc["n_string_ch"]),
            "n_inverter": int(alloc.get("n_inverter") or rec["inverter_count"]),
            "n_inv_mppt": int(alloc["n_inv_mppt"]),
            "independent_mppt": True,
            "power_sharing_inverter_id": int(alloc.get("power_sharing_inverter_id", 0)),
            "pnom_ac_in_mppt": float(alloc["pnom_ac_in_mppt"]),
            "lid_loss": float(raw_sub("LIDLoss") or 0.0),
            "pmism_mpp": float(raw_sub("PMismMPP") or 2.0),
            "pmism_mpp_explicit": pmism_exp,
            "module_quality_loss": float(raw_sub("PQualityModU") or 3.0),
            "module_quality_loss_explicit": pqual_exp,
            "dc_wiring_loss_pct": float(raw_sub("RSCablagePC") or 1.5),
            "dc_wiring_resistance_mohm": float(raw_sub("RSCablageCh") or 0.0),
        }
        for idx, alloc in enumerate(allocs)
    ]
    circ_lines, sub_lines, _ = synthesize_circuit_and_subarrays(
        subarrays=synth_subs, default_pan=comp["target_pan"], default_ond=comp["target_ond"]
    )
    # Preserve raw .VC0 subarray scalar fields AND pvIAM / TWiringResistance blocks across split subarrays
    for field in ("LightSoaking", "PMismUFixe", "VDiodeSerie", "PQualityModI", "PQualityModP", "RSCablageCh", "RSCablagePC", "ACWireNoSect", "ACWireLength"):
        raw_v = raw_sub(field)
        if raw_v is not None:
            sub_lines = [
                f"      {field}={raw_v}" if ln.strip().startswith(f"{field}=") else ln
                for ln in sub_lines
            ]
    if src_sub_blk is not None:
        src_slice = [ln.rstrip("\r\n") for ln in lines[src_sub_blk.line:src_sub_blk.end_line + 1]]

        def _extract_subblock(key_name: str, obj_val: str, end_exact: str) -> list[str] | None:
            pat = re.compile(rf"^{re.escape(key_name)}\s*=\s*{re.escape(obj_val)}\b")
            for idx_s, raw_l in enumerate(src_slice):
                if pat.match(raw_l.strip()):
                    for idx_e in range(idx_s + 1, len(src_slice)):
                        if src_slice[idx_e].strip() == end_exact:
                            return src_slice[idx_s:idx_e + 1]
            return None

        src_iam = _extract_subblock("PVObject_IAM", "pvIAM", "End of PVObject pvIAM")
        src_wir = _extract_subblock("WiringResistance", "TWiringResistance", "EndTags")
        if src_iam or src_wir:
            rebuilt_sub: list[str] = []
            i_s = 0
            while i_s < len(sub_lines):
                cur = sub_lines[i_s].strip()
                if src_iam and cur.startswith("PVObject_IAM=pvIAM"):
                    rebuilt_sub.extend(src_iam)
                    while i_s < len(sub_lines) and sub_lines[i_s].strip() != "End of PVObject pvIAM":
                        i_s += 1
                    i_s += 1
                    continue
                if src_wir and cur.startswith("WiringResistance=TWiringResistance"):
                    rebuilt_sub.extend(src_wir)
                    while i_s < len(sub_lines) and sub_lines[i_s].strip() != "EndTags":
                        i_s += 1
                    i_s += 1
                    continue
                rebuilt_sub.append(sub_lines[i_s])
                i_s += 1
            sub_lines = rebuilt_sub
    # Re-inject inherited InverterNode AC and StringNode DC cable definitions into synthesized circuit
    if orig_ac or orig_dc:
        injected_circ: list[str] = []
        i = 0
        while i < len(circ_lines):
            ln = circ_lines[i]
            injected_circ.append(ln)
            if orig_ac and ln.strip() == "InverterNode Start;" and i + 1 < len(circ_lines) and circ_lines[i + 1].strip().startswith("NElements="):
                injected_circ.append(circ_lines[i + 1])
                ind = re.match(r"[ \t]*", circ_lines[i + 1]).group(0)
                injected_circ.extend(ind + c.strip() for c in orig_ac)
                i += 2
                continue
            if orig_dc and ln.strip() == "StringNode Start;" and i + 1 < len(circ_lines) and circ_lines[i + 1].strip().startswith("NElements="):
                injected_circ.append(circ_lines[i + 1])
                ind = re.match(r"[ \t]*", circ_lines[i + 1]).group(0)
                injected_circ.extend(ind + c.strip() for c in orig_dc)
                i += 2
                continue
            i += 1
        circ_lines = injected_circ

    circuits = [b for b in blocks_src if b.object_type == "pvCircuit"]
    if len(circuits) != 1 or src_sub_blk is None:
        raise ValueError("Asymmetric split requires one circuit and an identifiable source subarray")
    circuit = circuits[0]
    sub_start = next((i for i, ln in enumerate(lines) if ln.strip() == "SubArrays=Start"), None)
    # Skip any EndTags inside the source subarray, e.g. WiringResistance.
    sub_end = next((i for i in range(src_sub_blk.end_line, len(lines)) if lines[i].strip() == "EndTags"), None)
    if sub_start is None or sub_end is None or not sub_start < src_sub_blk.line - 1 < sub_end:
        raise ValueError("Missing or invalid SubArrays section for asymmetric split")
    edits = [(sub_start, sub_end + 1, sub_lines), (circuit.line - 1, circuit.end_line, circ_lines)]
    if not (circuit.end_line <= sub_start or sub_end < circuit.line - 1):
        raise ValueError("Overlapping circuit and SubArrays sections for asymmetric split")
    cand = list(lines)
    for start, end, replacement in sorted(edits, reverse=True):
        cand[start:end] = [ln + eol for ln in replacement]
    return cand


def replace_inverter_branches(lines: list[str], sub_plan: list[dict], split_asym_spec: dict | None, eol: str) -> list[str]:
    """Update pvSubArray blocks and rebuild InverterNode subtrees inside InjectionPoint/Transformer parents."""
    dc_cables, ac_cables = _extract_existing_node_cables(lines)
    candidate = list(lines)

    if split_asym_spec is not None:
        return _apply_asym_split_to_lines(candidate, split_asym_spec, eol)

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
        power = s["pnom_ac_in_mppt"]
        if power is not None and power > 0 and "PNomAC_InMPPT" in blk.fields:
            if float(blk.one("PNomAC_InMPPT")[1]) != power:
                updates["PNomAC_InMPPT"] = f"{power:.2f}"
        if "NStrOrient1" in blk.fields and s["n_string_ch"] != s["before"]["n_string_ch"]:
            if s.get("orientation_id_2") is not None:
                if s["n_string_ch"] < 2:
                    raise ValueError(f"Subarray {sid}: mixed orientation requires at least 2 strings (got {s['n_string_ch']})")
                old_o1 = int(blk.one("NStrOrient1")[1])
                old_tot = max(2, s["before"]["n_string_ch"])
                n1 = max(1, min(s["n_string_ch"] - 1, round(s["n_string_ch"] * (old_o1 / old_tot))))
                updates["NStrOrient1"] = str(n1)
            else:
                updates["NStrOrient1"] = str(s["n_string_ch"])
        for field, val in updates.items():
            if field in blk.fields:
                idx = blk.one(field)[0]
                replacements.append((idx, replace_value(candidate[idx], val)))
    for idx, new_line in replacements:
        candidate[idx] = new_line

    # Series-only edits (n_mod_serie changed with unchanged string/inverter/MPPT counts) keep circuit topology & cables verbatim.
    changed_sids = {
        s["id"] for s in sub_plan
        if (
            s["n_string_ch"] != s["before"]["n_string_ch"]
            or s["n_inverter"] != s["before"]["n_inverter"]
            or s["n_inv_mppt"] != s["before"]["n_inv_mppt"]
        )
    }
    if not changed_sids:
        return candidate

    edits: list[tuple[int, int, list[str]]] = []

    def walk(node):
        if node.kind == "InverterNode":
            sid_raw = node.one("SubArrayId")
            if sid_raw and sid_raw.isdigit() and int(sid_raw) in changed_sids:
                sid_num = int(sid_raw)
                # Guard against silently flattening unequal child MPPT/String branches or distinct per-branch DC cables
                child_counts = {c.one("NElements") for c in node.children}
                if len(child_counts) > 1:
                    raise ValueError(
                        f"Subarray {sid_num}: source InverterNode contains unequal MPPT/string child branches that cannot be safely rewritten"
                    )
                str_cables = [
                    tuple(ln.strip() for ln in extract_cable_def_lines(candidate, st))
                    for ch in node.children
                    for st in ([ch] if ch.kind == "StringNode" else [g for g in ch.children if g.kind == "StringNode"])
                ]
                if len({c for c in str_cables if c}) > 1:
                    raise ValueError(
                        f"Subarray {sid_num}: source branches define distinct DC cable definitions that would be lost by topology rebuild"
                    )
                s = plan_by_id[sid_num]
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

    for root in circuit_nodes(candidate):
        walk(root)
    for start, end, rep in sorted(edits, key=lambda item: item[0], reverse=True):
        candidate[start:end] = rep
    return candidate


def apply_dc_cabling_multi(lines: list[str], store, dc_cfg: dict, warnings: list[str]) -> list[str]:
    mode = dc_cfg["mode"]
    if mode not in ("percent", "resistance"):
        raise ValueError("dc_cabling.mode must be 'percent' or 'resistance'")
    try:
        value = _number(dc_cfg["value"])
        if mode == "percent" and (value >= 99 or value != value.quantize(Decimal("0.01"))):
            raise ValueError("DC loss percent must be in [0, 99) with at most 0.01 precision")
        if mode == "resistance" and (value > Decimal("1000000") or value != value.quantize(Decimal("0.001"))):
            raise ValueError("DC resistance (mOhm) must be in [0, 1000000] with at most 0.001 precision")
    except (InvalidOperation, ArithmeticError):
        raise ValueError("DC cabling value is outside supported numeric precision") from None

    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    main = next(b for b in blocks if b.object_type == "pvMainArray")
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    eol = "\r\n" if cand and cand[0].endswith("\r\n") else "\n"

    sub_res: dict[int, tuple[str, str, str]] = {}
    for sub in subs:
        sid = int(sub.one("SubArrayId")[1])
        n_mod, n_str = int(sub.one("NModSerie")[1]), int(sub.one("NStringCh")[1])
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
                owner = node.one("SubArrayId")
                if not owner or not owner.isdecimal() or int(owner) not in sub_res:
                    raise ValueError(f"StringNode at line {node.line}: missing or unknown SubArrayId={owner!r}")
                res_str = sub_res[int(owner)][0]
                res_line = next((i for i in range(node.line, node.end_line - 1) if cand[i].strip().startswith("Resistance=")), None)
                if res_line is not None:
                    edits.append((res_line, res_line + 1, [replace_value(cand[res_line], f"{res_str} m\u03a9")]))
                else:
                    anchor = node.field_lines["SubArrayId"][0]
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


def _parse_existing_ac_props(lines: list[str], node) -> tuple[str | None, str | None, str | None, int | None, int | None]:
    cab_start = next((i for i in range(node.line, node.end_line - 1) if lines[i].strip() == "Children=Start"), node.end_line - 1)
    c_open = next((i for i in range(node.line, cab_start) if lines[i].strip() == "CableDefinition=Start"), None)
    c_close = next((i for i in range(c_open + 1, cab_start) if lines[i].strip() == "CableDefinition=End"), None) if c_open is not None else None
    if c_open is None or c_close is None:
        return None, None, None, None, None
    mat = sec = custom_res = None
    for i in range(c_open + 1, c_close):
        s = lines[i].strip()
        if s.startswith("Material="):
            mat = s.split("=", 1)[1].strip()
        elif s.startswith("StdCrossSect="):
            sec = s.split("=", 1)[1].strip()
        elif s.startswith("CustomResistance="):
            custom_res = s.split("=", 1)[1].strip()
    return mat, sec, custom_res, c_open, c_close + 1


def apply_ac_cabling_multi(lines: list[str], ac_cfg: dict) -> list[str]:
    try:
        length = _ac_length(ac_cfg["length_m"])
    except (InvalidOperation, ArithmeticError):
        raise ValueError("AC cabling length_m is outside supported decimal precision") from None
    req_metal = ac_cfg.get("metal")
    req_section = ac_cfg.get("section")
    if req_metal is not None and req_metal not in AC_METALS:
        raise ValueError("Invalid AC cabling metal")
    if req_section is not None and req_section not in AC_SECTIONS:
        raise ValueError("Invalid AC cabling ISO60228 section")

    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    main = next(b for b in blocks if b.object_type == "pvMainArray")
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    eol = "\r\n" if cand and cand[0].endswith("\r\n") else "\n"
    main_flags = int(main.one("Flags")[1][1:], 16) | AC_FLAG
    default_metal = req_metal or (main.one("ACWireMetal")[1] if "ACWireMetal" in main.fields else "Copper")
    if default_metal not in AC_METALS:
        default_metal = "Copper"
    default_section = req_section or "ISO60228_10"

    inv_nodes: list[tuple[Any, str, str, int | None, int | None]] = []
    for root in circuit_nodes(cand):
        stack = [root]
        while stack:
            node = stack.pop()
            if node.kind == "InverterNode":
                ex_mat, ex_sec, ex_custom, cs, ce = _parse_existing_ac_props(cand, node)
                if ex_custom and ex_custom.casefold() == "true" and (req_metal is None or req_section is None):
                    raise ValueError(
                        "Source AC CableDefinition uses CustomResistance=True; provide both ac_cabling.metal and ac_cabling.section explicitly to replace it"
                    )
                mat = req_metal or (ex_mat or default_metal)
                sec = req_section or (ex_sec or default_section)
                inv_nodes.append((node, mat, sec, cs, ce))
            stack.extend(node.children)

    summary_metal = req_metal or (inv_nodes[0][1] if inv_nodes else default_metal)
    edits: list[tuple[int, int, list[str]]] = [
        (main.one("Flags")[0], main.one("Flags")[0] + 1, [replace_value(cand[main.one("Flags")[0]], f"${main_flags:08X}")])
    ]
    if "ACWireMetal" in main.fields:
        idx = main.one("ACWireMetal")[0]
        edits.append((idx, idx + 1, [replace_value(cand[idx], summary_metal)]))
    else:
        anchor_key = next((k for k in ("UFAverEffic", "MVNbTransfos", "Flags2", "Flags") if k in main.fields), "Flags")
        idx = main.one(anchor_key)[0] + 1
        ind = re.match(r"\s*", cand[idx - 1]).group(0)
        edits.append((idx, idx, [f"{ind}{k}={v}{eol}" for k, v in (("ACWireNoSect", "0"), ("ACWireLength", "0.0"), ("ACWireMetal", summary_metal))]))
    sections = section_by_subarray(inv_nodes, subs)
    for sub, section in zip(subs, sections, strict=True):
        edits.extend(ac_subarray_edits(cand, sub, length, section))

    for node, mat, sec, c_start, c_end in inv_nodes:
        anchor = node.field_lines["NElements"][0] if "NElements" in node.field_lines else node.line
        ind = re.match(r"[ \t]*", cand[anchor]).group(0)
        rep = [ind + ln + eol for ln in (
            "CableDefinition=Start",
            "    CustomResistance=False",
            f"    Length={format(length.normalize(), 'f')} m",
            "    CableType=Start",
            f"        Material={mat}",
            f"        StdCrossSect={sec}",
            "    CableType=End",
            "CableDefinition=End",
        )]
        start, end = (c_start, c_end) if (c_start is not None and c_end is not None) else (anchor + 1, anchor + 1)
        edits.append((start, end, rep))

    for start, end, rep in sorted(edits, key=lambda item: item[0], reverse=True):
        cand[start:end] = rep
    saved = [b for b in objects("".join(cand)) if b.object_type == "pvSubArray"]
    for sub, section in zip(saved, sections, strict=True):
        if sub.one("ACWireNoSect")[1] != section_index(section) or _ac_length(sub.one("ACWireLength")[1]) != length:
            raise ValueError("AC loss settings differ from the declared section or length")
    return cand


def _required_loss_field(block: ObjectBlock, key: str) -> tuple[int, str]:
    field = block.one(key) if key in block.fields else None
    if field is None:
        raise ValueError(f"Cannot apply losses: missing {key} in {block.object_type} at line {block.line}")
    return field


def apply_losses_multi(lines: list[str], losses: dict) -> list[str]:
    if not isinstance(losses, dict) or set(losses) - LOSS_FIELDS:
        raise ValueError("Unsupported losses field; allowed: LIDLoss, PMismMPP, ModuleQualityLoss, UFactor, ageing")
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    if "UFactor" in losses:
        uval = finite(losses["UFactor"], "UFactor", 5.0, 60.0)
        mains = [b for b in blocks if b.object_type == "pvMainArray"]
        if len(mains) != 1:
            raise ValueError("UFactor requires exactly one pvMainArray")
        idx, _ = _required_loss_field(mains[0], "UFactor")
        cand[idx] = replace_value(cand[idx], f"{uval:.3f}")

    updates = {}
    clear_mask = 0
    for name, minimum, fields, mask in (
        ("LIDLoss", 0.0, ("LIDLoss",), 0),
        ("PMismMPP", 0.0, ("PMismMPP",), 0x00040000),
        ("ModuleQualityLoss", -10.0, ("PQualityModU", "PQualityModI", "PQualityModP"), 0x00100000),
    ):
        if name in losses:
            value = finite(losses[name], name, minimum, 20.0)
            updates.update(dict.fromkeys(fields, f"{value:.3f}"))
            clear_mask |= mask
    subs = [b for b in blocks if b.object_type == "pvSubArray"]
    if updates and not subs:
        raise ValueError("Subarray losses require a pvSubArray")
    for sub in subs:
        for key, rendered in updates.items():
            idx, _ = _required_loss_field(sub, key)
            cand[idx] = replace_value(cand[idx], rendered)
        if clear_mask:
            idx, raw = _required_loss_field(sub, "Flags")
            if not re.fullmatch(r"\$[0-9a-fA-F]{1,8}", raw):
                raise ValueError("Subarray loss updates require hexadecimal Flags")
            flags = int(raw[1:], 16)
            if flags & clear_mask:
                cand[idx] = replace_value(cand[idx], f"${flags & ~clear_mask:0{len(raw) - 1}X}")
    return cand


def apply_ageing(lines: list[str], age_cfg: dict) -> list[str]:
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


def apply_bifacial(lines: list[str], store, bif_cfg: dict) -> list[str]:
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    orients = [b for b in blocks if b.object_type == "pvOrient"]
    if not orients:
        raise ValueError("Bifacial editing requires pvOrient blocks (unsupported on pvDomeOrient)")
    if bif_cfg.get("enabled", True) is not False:
        for sub in blocks:
            if sub.object_type == "pvSubArray" and "PVModule" in sub.fields:
                pan_name = sub.one("PVModule")[1]
                if pan_is_bifacial(store.components, pan_name) is False:
                    raise ValueError(
                        f"Selected PAN {pan_name} is monofacial (pvModule Flags lacks bifacial bit 23 / $00800000); "
                        "PVsystCLI ignores pvBiFacial unless the .PAN module declares bifaciality"
                    )
    for ori in reversed(orients):
        replace_bifacial(cand, (ori.line - 1, ori.end_line - 1), bif_cfg)
    return cand


def apply_orientation_or_tracking(lines: list[str], changes: dict) -> list[str]:
    cand = list(lines)
    blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
    orients = [b for b in blocks if b.object_type == "pvOrient"]
    if "tilt" in changes:
        t_val = changes["tilt"]
        lo, hi = ALLOWED_ORIENTATION["FieldTilt"]
        if type(t_val) is bool or not isinstance(t_val, (int, float)) or not math.isfinite(t_val) or not lo <= t_val <= hi:
            raise ValueError(f"tilt must be a finite number in [{lo}, {hi}]")
    if "azimuth" in changes:
        a_val = changes["azimuth"]
        lo, hi = ALLOWED_ORIENTATION["FieldAzim"]
        if type(a_val) is bool or not isinstance(a_val, (int, float)) or not math.isfinite(a_val) or not lo <= a_val <= hi:
            raise ValueError(f"azimuth must be a finite number in [{lo}, {hi}]")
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


def strip_module_layout_and_shdelec(lines: list[str]) -> list[str]:
    cand = list(lines)
    start = next((i for i, ln in enumerate(cand) if ln.strip() == "PVObject_ModuleLayout=pvModuleLayout"), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(cand)) if cand[i].strip() == "End of PVObject pvModuleLayout"), None)
        if end is None:
            raise ValueError("Unclosed PVObject_ModuleLayout block")
        del cand[start:end + 1]
    for blk_type, mask in (("pvVCalcul", VC_ROOT_SHADING_ELEC_MASK), ("pvShading", SHADING_ELEC_STRIP_MASK)):
        blocks = objects("".join(ln.rstrip("\r\n") + "\n" for ln in cand))
        for blk in blocks:
            if blk.object_type == blk_type and "Flags" in blk.fields:
                idx, raw = blk.one("Flags")
                if re.fullmatch(r"\$[0-9a-fA-F]{1,8}", raw):
                    cleaned = int(raw[1:], 16) & ~mask
                    cand[idx] = replace_value(cand[idx], f"${cleaned:08X}")
    return cand


def apply_repower_to_variant_lines(store, lines: list[str], changes: dict, plan: dict) -> tuple[list[str], list[str]]:
    """Apply all planned brownfield repower edits onto cloned .VC0 lines and verify integrity."""
    cand = list(lines)
    eol = "\r\n" if cand and cand[0].endswith("\r\n") else "\n"
    extra_warnings = list(plan.get("warnings") or [])

    if "components" in changes or "subarray_sizing" in changes or "auto_resize" in changes:
        cand = replace_inverter_branches(cand, plan["subarrays"], plan.get("split_asym_spec"), eol)
    if "dc_cabling" in changes:
        cand = apply_dc_cabling_multi(cand, store, changes["dc_cabling"], extra_warnings)
    if "ac_cabling" in changes:
        cand = apply_ac_cabling_multi(cand, changes["ac_cabling"])
    if "transformers" in changes:
        tr_spec = changes["transformers"]
        if tr_spec == "remove":
            cand, tr_meta = apply_transformers_to_variant_lines(
                cand, remove_transformers=True, default_ref_power_kw=plan["revised_nominal_dc_kw"], components=store.components
            )
        elif isinstance(tr_spec, dict):
            cand, tr_meta = apply_transformers_to_variant_lines(
                cand, mv=tr_spec.get("mv"), hv=tr_spec.get("hv"),
                default_ref_power_kw=plan["revised_nominal_dc_kw"], components=store.components,
            )
        else:
            raise ValueError("transformers must be an object or 'remove'")
        extra_warnings.extend(tr_meta.get("warnings") or [])
    if "losses" in changes:
        if "ageing" in changes and isinstance(changes["losses"], dict) and changes["losses"].get("ageing") is not None:
            raise ValueError("Specify ageing in either changes.ageing or changes.losses.ageing, not both")
        cand = apply_losses_multi(cand, changes["losses"])
        if changes["losses"].get("ageing") is not None:
            cand = apply_ageing(cand, changes["losses"]["ageing"])
    if "ageing" in changes:
        cand = apply_ageing(cand, changes["ageing"])
    if "bifacial" in changes:
        cand = apply_bifacial(cand, store, changes["bifacial"])
    if any(k in changes for k in ("tilt", "azimuth", "tracking")):
        cand = apply_orientation_or_tracking(cand, changes)
    if plan.get("strip_module_layout"):
        cand = strip_module_layout_and_shdelec(cand)

    cand, _ = strip_result_cache(cand)
    validation = validate_structure_lines(store, cand)
    if validation.get("valid") is not True:
        issues = "; ".join(validation.get("issues") or ["unknown structural error"])
        raise ValueError("Revised brownfield variant failed native structure check: " + issues)
    return cand, extra_warnings
