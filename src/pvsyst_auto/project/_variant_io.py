"""Read saved results, economics and array/orientation records from native text."""
from __future__ import annotations

import re

from pvsyst_auto.components.store import FIELD
from pvsyst_auto.pvobject import objects

VAR_LIST_HEADER = re.compile(r"^\s*VarList,\s*list of=([0-9]+)\s+TVarSimul\s*$")
VAR_SIMUL_OPEN = re.compile(r"^\s*VarSimul_([0-9]+)=(.*?)\s*$")
VAR_SIMUL_CLOSE = re.compile(r"^\s*End of VarSimul=(.*?)\s*$")


def _declared_numbers(text: str) -> list[float] | None:
    values = []
    for item in text.split(","):
        if not (item := item.strip()):
            continue
        try:
            values.append(float(item))
        except ValueError:
            return None
    return values or None


def saved_results(text: str, lines: list[str]) -> dict:
    """Read recognized saved-result records and the separate output-file configuration."""
    from pvsyst_auto.native.variant_cache import _PLOT_SAMPLES, _result_histograms, _simul_plots

    issues = []
    try:
        blocks = objects(text, include_private=True)
    except ValueError as exc:
        blocks, issues = [], [f"native result-cache objects unreadable: {exc}"]
    root = next((b for b in blocks if not b.path), None)
    root_flags = root.fields["Flags"][0][1] if root and len(root.fields.get("Flags", [])) == 1 else None
    if root_flags is None:
        issues.append("root Flags missing or duplicated")
    pv_simul_file = None
    if (simul := next((b for b in blocks if b.object_type == "pvSimulFile"), None)) is not None:
        pv_simul_file = {
            "file_name_written": simul.fields.get("FileNameWr", [[None, None]])[0][1],
            "var_idents_written": [x.strip() for x in simul.fields.get("VarIdentWr", [[None, ""]])[0][1].split(",") if x.strip()],
            "native_unit_codes": [x.strip() for x in simul.fields.get("Units", [[None, ""]])[0][1].split(",") if x.strip()],
            "type_val_written": simul.fields.get("TypeValW", [[None, None]])[0][1],
        }
    var_list_start = next((i for i, ln in enumerate(lines) if VAR_LIST_HEADER.match(ln)), None)
    declared_count, var_list_closed, entries = None, False, []
    if var_list_start is not None:
        declared_count = int(VAR_LIST_HEADER.match(lines[var_list_start])[1])
        var_list_end = next((i for i in range(var_list_start + 1, len(lines)) if lines[i].strip() == "End of the List VarList"), None)
        if var_list_end is None:
            issues.append("VarList missing 'End of the List VarList'")
        var_list_closed, end_scan, i = var_list_end is not None, (len(lines) if var_list_end is None else var_list_end), var_list_start + 1
        while i < end_scan:
            if not (m := VAR_SIMUL_OPEN.match(lines[i])):
                i += 1
                continue
            index, ident, close_line, fields, day_lines, j = int(m[1]), m[2], None, {}, [], i + 1
            while j < end_scan:
                stripped = lines[j].strip()
                if close_m := VAR_SIMUL_CLOSE.match(stripped):
                    close_line = j
                    break
                if VAR_SIMUL_OPEN.match(lines[j]):
                    break
                if f := FIELD.fullmatch(stripped):
                    (day_lines.append((f[1], f[2])) if f[1].startswith("Day_") else fields.setdefault(f[1], []).append(f[2]))
                j += 1
            if close_line is None:
                issues.append(f"VarSimul_{index}={ident} missing closing tag")
                i = j
                continue
            if close_m[1] != ident:
                issues.append(f"VarSimul_{index}={ident} closed as {close_m[1]}")
            one = lambda k: (fields.get(k, [])[0] if len(fields.get(k, [])) == 1 else None)
            raw_months, raw_factor = one("ValMonth"), one("StoredWeighted")
            values = _declared_numbers(raw_months) if raw_months is not None else None
            try:
                stored_factor = float(raw_factor) if raw_factor is not None else None
            except ValueError:
                stored_factor = None
            entries.append({
                "index": index, "ident": ident, "native_ident": one("VarIdent"), "declared_type": one("VarType"),
                "accumulator": one("TypeAccum"), "mode_ss": one("ModeSS"), "date_beg": one("DateBeg"), "unit": None,
                "unit_source": "not_declared_in_varlist", "values": values, "values_scope": "month" if values is not None else None,
                "day_rows": len(day_lines), "stored_weighted_factor": stored_factor,
                "value_declaration": ("\n".join(f"{k}={v}" for k, v in day_lines) if day_lines else (raw_months if values is None else None)),
            })
            i = close_line + 1
    if declared_count is not None and len(entries) != declared_count:
        issues.append(f"VarList declares {declared_count} TVarSimul but {len(entries)} parsed")
    missing_indices = sorted(set(range(1, declared_count + 1)) - {e["index"] for e in entries}) if declared_count is not None else []
    plots = []
    if root is not None:
        try:
            plots = list(_simul_plots(lines, root, blocks))
        except ValueError as exc:
            issues.append(str(exc))
    histograms = len(_result_histograms([root, *plots], blocks)) if root else 0
    return {
        "present": var_list_start is not None or histograms > 0 or any(_PLOT_SAMPLES & p.fields.keys() for p in plots),
        "root_flags": root_flags, "pv_simul_file": pv_simul_file,
        "var_list": {"present": var_list_start is not None, "closed": var_list_closed, "declared_count": declared_count,
                     "parsed_count": len(entries), "missing_indices": missing_indices, "entries": entries},
        "histogram_count": histograms, "issues": issues,
    }


def economic_block(lines: list[str]) -> dict:
    """Read an optional root ``EconomicEval=TEcoEvaluation`` block."""
    starts = [i for i, line in enumerate(lines) if line.strip() == "EconomicEval=TEcoEvaluation"]
    if not starts:
        return {"present": False}
    if len(starts) != 1:
        raise ValueError("Multiple EconomicEval sections")
    terminator = "End of TEcoEvaluation"
    if (end := next((i for i in range(starts[0] + 1, len(lines)) if lines[i].strip() == terminator), None)) is None:
        raise ValueError("Unclosed EconomicEval section")
    block, opens, closes, lists, scalars = lines[starts[0] + 1:end], 0, 0, {}, {}
    list_open, list_close = re.compile(r"^\s*([A-Za-z0-9_]+),\s*list of=([0-9]+)\s+([A-Za-z0-9_]+)\s*$"), re.compile(r"^\s*End of List\b")
    for line in block:
        stripped = line.strip()
        if list_close.match(stripped):
            closes += 1
        elif lst := list_open.match(stripped):
            opens += 1
            if opens == closes + 1:
                lists[lst.group(1)] = {"type": lst.group(3), "declared_count": int(lst.group(2))}
        elif opens == closes and (field := FIELD.fullmatch(stripped)):
            scalars.setdefault(field.group(1), []).append(field.group(2))
    if opens != closes:
        raise ValueError(f"EconomicEval list structure is unbalanced: {opens} 'list of=' but {closes} 'End of List'")
    return {"present": True, "owner": "TEcoEvaluation", "terminator": terminator, "native_type": "TEcoEvaluation",
            "raw": "".join(block), "scalars": scalars, "lists": lists, "native_consumption_verified": False}


def main_array(lines: list[str]) -> tuple[int, int] | None:
    starts = [i for i, line in enumerate(lines) if line.strip() == "PVObject_PVMainArray=pvMainArray"]
    ends = [i for i, line in enumerate(lines) if line.strip() == "End of PVObject pvMainArray"]
    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise ValueError("Variant must have one complete main array")
    return starts[0], ends[0]


def orientation(lines: list[str], number: int) -> tuple[int, int]:
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("orientation_id must be a positive integer")
    groups, start, close_tag = [], None, None
    for index, line in enumerate(lines):
        value = line.strip()
        if value in ("PVObject_=pvOrient", "PVObject_=pvDomeOrient"):
            if start is not None:
                raise ValueError("Nested orientations")
            start = index
            close_tag = "End of TOrientGroup" if value == "PVObject_=pvOrient" else "End of TDomeOrientGroup"
        elif value in ("End of TOrientGroup", "End of TDomeOrientGroup") and start is not None:
            if value != close_tag:
                raise ValueError("Mismatched orientation closing tag")
            groups.append((start, index))
            start = close_tag = None
    if start is not None:
        raise ValueError("Unclosed orientation")
    matches = [b for b in groups if any((m := FIELD.fullmatch(lines[i].rstrip("\r\n"))) and m[1] == "NoOrient" and m[2] == str(number) for i in range(b[0] + 1, b[1]))]
    if len(matches) != 1:
        raise ValueError("Orientation ID must occur exactly once")
    return matches[0]


def orientation_list(store, lines):
    headers = [(i, re.fullmatch(r"Orientations, list of=([0-9]+) TOrientGroup", line.strip())) for i, line in enumerate(lines) if line.strip().startswith("Orientations, list of=")]
    ends = [i for i, line in enumerate(lines) if line.strip() == "End of Orientations"]
    if len(headers) != 1 or not headers[0][1] or len(ends) != 1 or headers[0][0] >= ends[0]:
        raise ValueError("Expected one counted TOrientGroup orientation list")
    header, match = headers[0]
    open_tags = {"PVObject_=pvOrient": "End of TOrientGroup", "PVObject_=pvDomeOrient": "End of TDomeOrientGroup"}
    starts = [i for i in range(header + 1, ends[0]) if lines[i].strip() in open_tags]
    closings = [i for i in range(header + 1, ends[0]) if lines[i].strip() in ("End of TOrientGroup", "End of TDomeOrientGroup")]
    if len(starts) != sum(line.strip() in open_tags for line in lines):
        raise ValueError("Only listed TOrientGroup orientation records are supported")
    if not starts or len(starts) != len(closings) or int(match[1]) != len(starts):
        raise ValueError("Orientation list count differs from its records")
    groups, dome_meta = [], {}
    for pos, (first, last) in enumerate(zip(starts, closings)):
        if first >= last or (pos and closings[pos - 1] >= first):
            raise ValueError("Overlapping orientation records")
        if lines[last].strip() != open_tags[lines[first].strip()]:
            raise ValueError("Mismatched orientation record closing tag")
        if len(ids := store._field_indices(lines, (first, last), "NoOrient")) != 1:
            raise ValueError("Orientation requires one ID")
        if not (raw := FIELD.fullmatch(lines[ids[0]].rstrip("\r\n"))[2]).isdigit() or not 1 <= int(raw) <= 2147483647:
            raise ValueError("Orientation ID must be a positive 32-bit integer")
        gid = int(raw)
        if store._orientation(lines, gid) != (first, last):
            raise ValueError("Orientation is outside its declared list")
        if lines[first].strip() == "PVObject_=pvDomeOrient":
            ft_idx = store._field_indices(lines, (first, last), "FieldType")
            pr_idx = store._field_indices(lines, (first, last), "NoPairOrient")
            mn_idx = store._field_indices(lines, (first, last), "IsMainOrient")
            if len(ft_idx) != 1 or len(pr_idx) != 1 or len(mn_idx) != 1:
                raise ValueError("pvDomeOrient requires FieldType, NoPairOrient, and IsMainOrient")
            ft_val = FIELD.fullmatch(lines[ft_idx[0]].rstrip("\r\n"))[2]
            pr_val = FIELD.fullmatch(lines[pr_idx[0]].rstrip("\r\n"))[2]
            mn_val = FIELD.fullmatch(lines[mn_idx[0]].rstrip("\r\n"))[2]
            expected_main = "True" if ft_val == "Dome" else "False" if ft_val == "DomeBackfaces" else None
            if expected_main is None or mn_val != expected_main or not pr_val.isdigit():
                raise ValueError("Invalid pvDomeOrient FieldType, IsMainOrient, or NoPairOrient")
            dome_meta[gid] = (int(pr_val), ft_val)
        groups.append((first, last, gid))
    for gid, (pair_id, ft_val) in dome_meta.items():
        if pair_id == gid or pair_id not in dome_meta or dome_meta[pair_id][0] != gid or {ft_val, dome_meta[pair_id][1]} != {"Dome", "DomeBackfaces"}:
            raise ValueError(f"Dome orientation {gid} lacks a valid paired partner")
    arrays, _ = store._sections(lines)
    identifiers, referenced = {gid for _, _, gid in groups}, set()
    for first, last in arrays.values():
        block = next(b for b in objects("".join(lines[first:last + 1])) if not b.path)
        raw = block.one("NoOrientation")[1]
        if not raw.isdigit() or int(raw) not in identifiers:
            raise ValueError("Subarray references an orientation outside its declared list")
        referenced.add(int(raw))
        if "NoOrientation2" in block.fields:
            raw2 = block.one("NoOrientation2")[1]
            if not raw2.isdigit() or int(raw2) not in identifiers or int(raw2) == int(raw):
                raise ValueError("Subarray NoOrientation2 must reference another declared orientation")
            referenced.add(int(raw2))
    if unused := identifiers - referenced:
        raise ValueError(f"Orientation has no assigned subarray: {sorted(unused)}")
    return header, groups
