"""Signed native boundary observations, deliberately separate from causal attribution."""
from __future__ import annotations

from collections import Counter
import math


class GenerationBoundaries:
    def __init__(self):
        self.samples = Counter()
        self.nonpositive = Counter()
        self.timestamps = {}
        self.coincident = self.paired = self.ac_only = 0
        self.losses = Counter()
        self.negative = Counter()

    def observe(self, stamp, row, indices):
        def read(name):
            value = row[indices[name]] if name in indices else None
            return value if isinstance(value,(float,int)) and math.isfinite(value) else None
        for name in ('EArray','EOutInv','E_Avail','E_Grid'):
            value = read(name)
            if value is None:
                continue
            self.samples[name] += 1
            if value <= 1e-6:
                self.nonpositive[name] += 1
                examples = self.timestamps.setdefault(name,[])
                if len(examples)<5:
                    examples.append(str(stamp))
        dc, ac = read('EArray'), read('EOutInv')
        if dc is not None and ac is not None:
            self.paired += 1
            self.coincident += int(dc<=1e-6 and ac<=1e-6)
            self.ac_only += int(dc>1e-6 and ac<=1e-6)
        if ac is not None and ac<=1e-6:
            for col in ('IL_Vmin','IL_Pmin','IL_Pmax','IL_Imax','IL_Vmax'):
                if (read(col) or 0)>0:
                    self.losses[col] += 1
        for col in ('EArray','IL_Oper','InvLoss'):
            if (read(col) or 0)<0:
                self.negative[col] += 1

    def summary(self, threshold, interval, units):
        return {'globinc_min_w_m2':threshold,'nonpositive_threshold_native':1e-6,
                'columns':{k:{'valid_samples':n,'nonpositive_samples':self.nonpositive[k],
                    'hours':round(self.nonpositive[k]*interval,6),'unit':units.get(k),
                    'examples':self.timestamps.get(k,[])} for k,n in self.samples.items()},
                'paired_dc_ac_samples':self.paired, 'both_nonpositive_samples':self.coincident if self.paired else None,
                'positive_dc_nonpositive_ac_samples':self.ac_only if self.paired else None,
                'concurrent_inverter_losses':dict(self.losses), 'negative_samples':dict(self.negative),
                'limitation':'Concurrent loss columns can overlap and cannot prove an outage. E_Grid is net export.'}


def inverter_label(variant, first):
    if not first:
        return ''
    rows = variant.get('subarrays',[])
    by_group = {}
    for i,row in enumerate(rows):
        values = row.get('inverter_state') or row.get('values',{})
        count = values.get('NInverter')
        group = values.get('PowerSharingInverterId',-1)
        if type(count) not in (int,float) or count<=0 or not float(count).is_integer() or type(group) not in (int,float):
            return f" (first subarray NInverter={first.get('NInverter')}, NModSerie={first.get('NModSerie')})"
        key = ('dedicated',i) if group<0 else ('shared',group)
        if by_group.setdefault(key,int(count))!=count:
            return ' (inconsistent inverter groups)'
    return f" (project NInverter={sum(by_group.values())}, first subarray NModSerie={first.get('NModSerie')})"


def report_zero_output(add, record_coverage, cfg, idx, units, step_hours, has_local_use, local_use_in_csv,
                       has_planned_unavail, usable_gen_col, zero_out_count, zero_out_stamps, generation_columns, to_w_m2):
    if "GlobInc" not in idx:
        record_coverage("HIGH_IRRADIANCE_ZERO_OUTPUT", False, ["GlobInc"], reason="missing_column")
    elif to_w_m2(1.0, units.get("GlobInc", ""), step_hours) is None:
        record_coverage("HIGH_IRRADIANCE_ZERO_OUTPUT", False, ["GlobInc"], reason="unrecognized_unit")
    elif usable_gen_col is None:
        missing_out = list(generation_columns) + ([] if (has_local_use or local_use_in_csv) else ["E_Grid"])
        record_coverage("HIGH_IRRADIANCE_ZERO_OUTPUT", False, missing_out, reason="missing_column")
    else:
        record_coverage("HIGH_IRRADIANCE_ZERO_OUTPUT", True, ["GlobInc", usable_gen_col])
    zero_out_hours = zero_out_count * step_hours
    if zero_out_hours > cfg["zero_output_max_hours"]:
        sev = "info" if has_planned_unavail else ("critical" if zero_out_hours > 200 else "high")
        hint = (
            "Planned SystemUnavail periods are active in .VC0; verify timestamps match scheduled outages."
            if has_planned_unavail else
            "Review voltage windows, input limits and the separate DC and inverter-output observations. These samples alone cannot establish the cause."
        )
        add("HIGH_IRRADIANCE_ZERO_OUTPUT", sev, "time_series", "zero_output_hours", zero_out_hours, cfg["zero_output_max_hours"], "hours",
            f"{zero_out_hours:.1f} hours had GlobInc >= {cfg['zero_output_irrad_min_w_m2']:g} W/m2 with nonpositive {usable_gen_col} output.", hint,
            ["Inspect sample_timestamps in the result CSV alongside IL_Vmax, IL_Vmin, and SystemUnavail."],
            affected_samples=zero_out_count, sample_timestamps=zero_out_stamps)
