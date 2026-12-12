"""Map exact design DC resistances to native subarrays and their circuit records."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from pvsyst_auto.energy.dc import _HEX_FLAG, _resolve_pan_stc, _state
from pvsyst_auto.pvobject import replace_value
from pvsyst_auto.validation import is_finite_number, is_printable_text

_DC_ENABLED = 0x01800000
_PERCENT_BITS = 0x00000005


def normalize_dc_wiring(value: Any) -> dict[str, Decimal]:
    if not isinstance(value, dict) or set(value) != {"mode", "by_subarray"} or value["mode"] != "resistance":
        raise ValueError("losses.dc_wiring requires mode='resistance' and by_subarray")
    entries = value["by_subarray"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("losses.dc_wiring.by_subarray must be a nonempty list")
    result = {}
    for index, entry in enumerate(entries):
        field = f"losses.dc_wiring.by_subarray[{index}]"
        if not isinstance(entry, dict) or set(entry) != {"label", "equivalent_mohm"}:
            raise ValueError(f"{field} requires label and equivalent_mohm")
        label, value = entry["label"], entry["equivalent_mohm"]
        if not is_printable_text(label):
            raise ValueError(f"{field}.label must be nonempty printable text")
        label = label.strip()
        if label in result:
            raise ValueError(f"Duplicate DC wiring subarray label {label!r}")
        if not is_finite_number(value) or value < 0:
            raise ValueError(f"{field}.equivalent_mohm must be a finite nonnegative number")
        resistance = Decimal(str(value))
        try:
            quantized = resistance.quantize(Decimal("0.001"))
        except InvalidOperation as exc:
            raise ValueError(f"{field}.equivalent_mohm cannot be represented at 0.001 mΩ precision") from exc
        if resistance != quantized:
            raise ValueError(f"{field}.equivalent_mohm must use at most three decimal places")
        result[label] = abs(quantized)
    return result


def _match_subarrays(subs, resistances, capacity_plan):
    allocations = (capacity_plan or {}).get("subarray_allocations") or ()
    comments = {sid: sub.one("Comment")[1] for sid, sub in subs.items() if "Comment" in sub.fields}
    if allocations:
        labels = {item["subarray_id"]: item["comment"] for item in allocations}
        if len(labels) != len(allocations) or labels != comments:
            raise ValueError("DC wiring planned subarray IDs and labels do not match the generated VC0")
        if len(set(labels.values())) != len(labels):
            raise ValueError("DC wiring requires unique planned subarray labels")
    matched = {}
    for label, resistance in resistances.items():
        candidates = {sid for sid in subs if label in (str(sid), comments.get(sid))}
        if len(subs) == 1 and label == "1":
            candidates.add(next(iter(subs)))
        if not candidates:
            raise ValueError(f"Unknown DC wiring subarray label or ID {label!r}")
        if len(candidates) != 1:
            raise ValueError(f"Ambiguous DC wiring subarray label or ID {label!r}: {sorted(candidates)}")
        sid = candidates.pop()
        if sid in matched:
            raise ValueError(f"Duplicate DC wiring assignment for subarray {sid}")
        matched[sid] = label, resistance
    if missing := subs.keys() - matched.keys():
        raise ValueError(f"Missing DC wiring resistance for subarray IDs {sorted(missing)}")
    return matched


def _flags(block):
    index, raw = block.one("Flags")
    if not _HEX_FLAG.fullmatch(raw):
        raise ValueError(f"Invalid native DC flags in {block.object_type}")
    return index, int(raw[1:], 16)


def verify_dc_wiring_resistance(lines: list[str], expected: dict[str, Any]) -> None:
    state, (main, subs, _, _), _ = _state(lines)
    by_id = ({item["subarray_id"]: item for item in state["subarrays"]}
             if state.get("multi_subarray") else {next(iter(subs)): state})
    if _flags(main)[1] & _DC_ENABLED != _DC_ENABLED or len(by_id) != len(expected["subarrays"]):
        raise ValueError("Native DC resistance readback failed for the main array")
    for item in expected["subarrays"]:
        sid = item["subarray_id"]
        label = item["label"]
        native = by_id.get(sid, {})
        ordinal = label == str(sid) or (len(subs) == 1 and label == "1")
        if native and not ordinal and subs[sid].one("Comment")[1] != label:
            raise ValueError(f"Native DC resistance label changed for subarray {sid} ({label!r})")
        resistance = Decimal(str(item["resistance_mohm"]))
        if (native.get("mode") != "resistance" or native.get("issues") or not native.get("cable_definition_present")
                or _flags(subs[sid])[1] & (_DC_ENABLED | _PERCENT_BITS) != _DC_ENABLED
                or Decimal(native["resistance_mohm"]) != resistance
                or Decimal(native["circuit_resistance_mohm"]) != resistance
                or Decimal(native["loss_percent"]) != Decimal(str(item["loss_pct"]))):
            raise ValueError(f"Native DC resistance readback failed for subarray {sid} ({item['label']!r})")


def apply_dc_wiring_resistance(
    lines: list[str], *, store: Any, resistances: dict[str, Decimal],
    capacity_plan: dict[str, Any] | None = None, pan_name_override: str | None = None,
) -> dict[str, Any]:
    """Write each subarray equivalent in mΩ and derive its STC percentage field."""
    _, (main, subs, _, _), nodes_by_sub = _state(lines)
    matched = _match_subarrays(subs, resistances, capacity_plan)
    edits = []

    def replace(index: int, value: str) -> None:
        edits.append((index, [replace_value(lines[index], value)]))

    index, flags = _flags(main)
    replace(index, f"${flags | _DC_ENABLED:08X}")
    pan_cache = {}
    result = {"mode": "resistance", "subarrays": []}
    for sid, sub in sorted(subs.items()):
        label, resistance = matched[sid]
        series, parallel = int(sub.one("NModSerie")[1]), int(sub.one("NStringCh")[1])
        if pan_name_override and capacity_plan and len(subs) == 1:
            series, parallel = capacity_plan["series_modules"], capacity_plan["string_count"]
        if series < 1 or parallel < 1:
            raise ValueError(f"DC wiring subarray {sid} requires positive series and parallel counts")
        pan_name = pan_name_override or sub.one("PVModule")[1]
        if pan_name not in pan_cache:
            components = getattr(store, "components", None)
            pan_cache[pan_name] = _resolve_pan_stc(components, pan_name) if components is not None else None
        if (pan := pan_cache[pan_name]) is None:
            raise ValueError(f"losses.dc_wiring requires readable .PAN STC Vmp/Imp for {pan_name!r}")
        # R[mΩ] × Imp_array[A] / Vmp_array[V] / 10 gives % STC loss.
        loss_pct = float(resistance) * (parallel * pan["imp_stc"]) / (series * pan["vmp_stc"] * 10)
        pct_text = f"{loss_pct:.2f}"
        if not 0 <= loss_pct < 99 or float(pct_text) >= 99:
            raise ValueError(f"DC wiring subarray {sid} ({label!r}) requires STC DC loss below 99%")
        resistance_text = f"{resistance:.3f}"
        index, flags = _flags(sub)
        replace(index, f"${(flags | _DC_ENABLED) & ~_PERCENT_BITS:08X}")
        replace(sub.one("RSCablageCh")[0], resistance_text)
        replace(sub.one("RSCablagePC")[0], pct_text)
        for node in nodes_by_sub[sid]:
            if node["res_line"] is not None:
                replace(node["res_line"], f"{resistance_text} mΩ")
            else:
                index = node["sub_id_line"]
                anchor = lines[index]
                indent = anchor[:len(anchor) - len(anchor.lstrip(" \t"))]
                newline = anchor[len(anchor.rstrip("\r\n")):]
                edits.append((index, [f"{indent}CableDefinition=Start{newline}",
                                      f"{indent}    Resistance={resistance_text} mΩ{newline}",
                                      f"{indent}CableDefinition=End{newline}", anchor]))
        result["subarrays"].append({"subarray_id": sid, "label": label,
                                    "resistance_mohm": float(resistance), "loss_pct": float(pct_text)})
    candidate = list(lines)
    for index, replacement in sorted(edits, reverse=True):
        candidate[index:index + 1] = replacement
    verify_dc_wiring_resistance(candidate, result)
    lines[:] = candidate
    return result
