"""Calendar settlement shared by the PV baseline and storage screening."""
from __future__ import annotations

from array import array
import math

from pvsyst_auto.engineering._economics_monthly import monthly_metrics
from pvsyst_auto.engineering._economics_monthly_tou import load_curves
from pvsyst_auto.workflows.bess_dispatch import compute_demand_charge_savings


def settle_pv(timeline, financial, settlement, path, workspace, dc_kw, capex, include,
              *, load_series=None):
    """Use the evaluator's month-end cashflows, including coincident load and billed peaks."""
    profiles = {}
    if load_series is not None:
        step = load_series["dt_hours"]
        samples = [(stamp, pv * step, load * step) for stamp, pv, load in zip(
            load_series["pv_stamps"], load_series["pv_kw"], load_series["load_kw"], strict=True)]
        energy = [0.] * 12
        for stamp, generated, _ in samples:
            energy[stamp.month - 1] += generated
        profiles["external"] = samples, energy, math.fsum(row[2] for row in samples)
        profiles["curves"] = [load_curves(samples, phase) for phase in timeline["plan"]]
        timeline = dict(timeline, load_profile_csv="load_profile")
    metrics = monthly_metrics(
        timeline, {}, settlement, [path], settlement["year1_energy_kwh"], financial, dc_kw, capex,
        dc_kw * financial["opex_per_kw_year"], financial["opex_pct_capex"], financial["replacement_events"],
        None, include, [], workspace=workspace, tou_profiles=profiles, _skip_roots=True,
    )
    summary = metrics["calendar_summary"]
    metrics["phase_breakdown"] = summary["phase_breakdown"]
    for phase in metrics["phase_breakdown"]:
        phase.setdefault("demand_savings", 0.)
    if "load_profile_summary" in summary:
        metrics["self_consumption_pct"] = summary["load_profile_summary"]["year1_self_consumption_pct"]
    if "demand_charge_summary" in summary:
        metrics["avg_monthly_peak_reduction_kw"] = summary["demand_charge_summary"]["avg_monthly_peak_reduction_kw"]
    return metrics


def storage_blocker(timeline, series):
    """The annual dispatch kernel has no SOC handoff between tariff regimes."""
    active = [phase for phase in timeline["plan"] if phase["mode"] != "feed_in"]
    if not active:
        return None
    if any(phase["start"] % 12 or (phase["stop"] + 1) % 12 for phase in active) or timeline["start"] % 12:
        return "partial_year_storage_dispatch"
    if not series["has_load"] or not timeline.get("load_profile_csv"):
        return "storage_requires_aligned_calendar_load"
    if timeline.get("demand_charge", {}).get("billing_mode") == "compare":
        return "storage_compare_billing_not_reconciled"
    if series["months"][0] != 1 or series["months"][-1] != 12:
        return "storage_requires_calendar_year_series"
    return None


def dispatch_months(sweep, series, phase, timeline, financial, **kwargs):
    """Difference causal dispatch prefixes, keeping annual peaks and dispatch windows fixed.

    Both legacy Rust sweep kernels advance SOC forward without a terminal adjustment.
    A look-ahead or terminal-SOC strategy cannot use this settlement method.
    """
    boundaries = [index for index, month in enumerate(series["months"], 1)
                  if index == len(series["months"]) or series["months"][index] != month]
    if len(boundaries) != 12:
        raise ValueError("Calendar storage requires twelve consecutive months")
    schedules = [{} for _ in kwargs["jobs"]]
    previous_scale = None
    for january in range(phase["start"], phase["stop"] + 1, 12):
        year_index = (january - timeline["start"]) // 12
        scale = ((1 - financial["first_year_degradation_pct"] / 100)
                 * (1 - financial["annual_degradation_pct"] / 100) ** year_index)
        if scale == previous_scale:
            for schedule in schedules:
                for offset in range(12):
                    schedule[january + offset] = schedule[january + offset - 12]
            continue
        previous_scale = scale
        generation = array("d", (power * scale for power in series["pv_kw"]))
        previous = [0.] * len(schedules)
        for month, stop in enumerate(boundaries, 1):
            prefix = dict(series, pv_kw=generation[:stop])
            for key in ("months", "hours", "day_keys", "weekends", "load_kw", "imp_rates", "exp_rates"):
                prefix[key] = series[key][:stop]

            def bill_month(config, has_load, baseline, actual):
                if not config or month not in config["months"]:
                    return 0., 0.
                return compute_demand_charge_savings(dict(config, months=[month]), has_load, baseline, actual)

            batch = sweep(series=prefix, compute_demand_charge_savings=bill_month, **kwargs)
            for index, (schedule, result) in enumerate(zip(schedules, batch, strict=True)):
                cumulative = result["year1_energy_benefit"]
                schedule[january + month - 1] = cumulative - previous[index], result["year1_demand_savings"]
                previous[index] = cumulative
    return schedules
