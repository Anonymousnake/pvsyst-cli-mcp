"""Physical inverter inventory for rooftop circuit and capacity summaries."""
from __future__ import annotations

from collections import Counter


def physical_inverters(subarrays):
    shared = set()
    for row in subarrays:
        if not isinstance(row, dict):
            continue
        group = int(row.get("power_sharing_inverter_id", -1))
        if group >= 0:
            if group in shared:
                continue
            shared.add(group)
        yield row


def inverter_capacity(subarrays, default_ond, installed_dc_kw, read_limits):
    counts = Counter()
    for row in physical_inverters(subarrays):
        counts[row.get("ond_name") or default_ond] += row.get("n_inverter") or 1
    if not counts:
        return {}
    summary = {"inverter_count": sum(counts.values())}
    installed_ac_kw = 0.0
    for name, count in counts.items():
        limits = read_limits(name)
        if not limits or not limits.get("pnom_ac_kw"):
            return summary
        installed_ac_kw += count * limits["pnom_ac_kw"]
    summary["installed_ac_kw"] = round(installed_ac_kw, 3)
    if installed_dc_kw is not None:
        summary["dc_ac_ratio"] = round(installed_dc_kw / installed_ac_kw, 4)
    return summary
