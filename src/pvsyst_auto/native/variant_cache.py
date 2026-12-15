"""Erase stale simulation data from native variant records before editing."""
import re
from pvsyst_auto.pvobject import objects, replace_value


def _fail(cond, message):
    if cond:
        raise ValueError(message)

_PLOT_SAMPLES = {f"Values{axis}{suffix}" for axis in "XYZU" for suffix in ("", "_contd")}

def _simul_plots(lines, root, blocks):
    """Yield only the variant's pvSimulPlot records inside its SimulPlots list."""
    if "SimulPlots" not in root.fields:
        return
    start, value = root.one("SimulPlots")
    if value != "Start":
        raise ValueError("Invalid SimulPlots start")
    by_start = {b.line - 1: b for b in blocks if b.object_type == "pvSimulPlot" and "/" not in b.path}
    index = start + 1
    while index < root.end_line - 1:
        tag = lines[index].strip()
        if tag in ("EndTags", "End of List SimulPlots"):
            return
        if not tag:
            index += 1
        elif plot := by_start.get(index):
            yield plot
            index = plot.end_line
        else:
            break
    raise ValueError("Unclosed or malformed SimulPlots list")

def _result_histograms(owners, blocks):
    """Return histograms directly owned by this root or its simulation plots."""
    return [b for b in blocks if b.object_type == "THistogramme"
            and any(b.path.rpartition("/")[0] == o.path and o.line < b.line < b.end_line < o.end_line for o in owners)]

def strip_result_cache(lines):
    """Clear saved VarList, histograms, plot sample rows/counts and root Flags bit 0 in place."""
    blocks = objects("\n".join(line.rstrip("\r\n") for line in lines), include_private=True)
    root = next((b for b in blocks if not b.path), None)
    _fail(root is None or root.object_type != "pvVCalcul", "Expected a root pvVCalcul object")
    plots = list(_simul_plots(lines, root, blocks))
    report = {"var_list_removed": False, "histograms_removed": 0,
              "plot_sample_rows_removed": 0, "plot_counts_cleared": 0, "root_simulation_bit_cleared": False}
    remove, replace = set(), {}
    for plot in plots:
        for key in _PLOT_SAMPLES & plot.fields.keys():
            remove.update(index for index, _ in plot.fields[key])
        for key in ("NValAcc", "NValRes"):
            if key in plot.fields:
                index, value = plot.one(key)
                _fail(not re.fullmatch(r"[0-9]+", value), f"Invalid plot {key} value")
                if value != "0":
                    replace[index] = replace_value(lines[index], "0")
    report["plot_sample_rows_removed"], report["plot_counts_cleared"] = len(remove), len(replace)
    histograms = _result_histograms([root, *plots], blocks)
    for h in histograms:
        remove.update(range(h.line - 1, h.end_line))
    report["histograms_removed"] = len(histograms)
    # VarList is an unwrapped root list, not a parsed PVObject.
    children = {b.line - 1: b.end_line for b in blocks if b.path and "/" not in b.path}
    start, index = None, root.line
    while index < root.end_line - 1:
        tag = lines[index].strip()
        if index in children and start is None:
            index = children[index]
            continue
        if tag.startswith("VarList, list of="):
            _fail(start is not None or report["var_list_removed"] or not re.fullmatch(r"VarList, list of=[0-9]+\s+TVarSimul", tag), "Malformed or duplicate VarList")
            start = index
        elif tag == "End of the List VarList":
            _fail(start is None, "Unmatched VarList closing tag")
            remove.update(range(start, index + 1))
            report["var_list_removed"], start = True, None
        elif start is not None and (index in children or tag in ("EndTags", "SimulPlots=Start", "Histogram=THistogramme")):
            raise ValueError("Unclosed VarList")
        index += 1
    _fail(start is not None, "Unclosed VarList")
    if "Flags" in root.fields or any(report.values()):
        index, flags = root.one("Flags")
        _fail(not re.fullmatch(r"\$[0-9A-Fa-f]+", flags), "Invalid root Flags value")
        value = int(flags[1:], 16)
        if value & 0x1:
            replace[index] = replace_value(lines[index], f"${value & ~0x1:0{len(flags) - 1}X}")
            report["root_simulation_bit_cleared"] = True
    lines[:] = [replace.get(index, line) for index, line in enumerate(lines) if index not in remove]
    return lines, report
