"""Reconcile an explicitly scoped, hourly inverter-to-grid balance at native print precision."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from pvsyst_auto.native.cli import _iter_result_cells, result_units
from pvsyst_auto.results import fingerprint, interval_energy_factor, is_full_result_year, native_result_interval

LOSSES = ('EACOhmL', 'EMVOhmL', 'EMVTrfL', 'EHVOhmL', 'EHVTrfL')


def reconcile_ac(path, losses):
    """Require a declared set of downstream terms. Never substitute zeros for omitted columns."""
    if len(set(losses)) != len(losses) or not set(losses) <= set(LOSSES):
        raise ValueError('Select distinct AC loss variables')
    digest = fingerprint(path)
    period, declared = native_result_interval(path)
    if period != 'hourly values':
        raise ValueError('AC reconciliation requires an hourly native SFI export')
    units = result_units(path, strict=True)
    columns = ('EOutInv', 'E_Grid', *losses)
    missing = sorted(set(columns) - units.keys())
    extra = sorted((set(LOSSES) & units.keys()) - set(losses))
    report = {'scope': 'declared_grid_only', 'loss_columns': list(losses), 'missing': missing,
              'unselected_losses': extra, 'sha256': digest, 'step_minutes': 60}
    if missing or extra:
        return {**report, 'status': 'not_comparable', 'reason': 'Required AC terms missing or additional loss columns present'}
    factors = [interval_energy_factor(units[k], 60) for k in columns]
    if None in factors:
        raise ValueError('Unsupported AC loss or boundary units')
    scales = [Decimal(str(v)) for v in factors]
    sums = [Decimal(0)] * len(columns)
    nonzero = [0] * len(columns)
    count = exceeded = 0
    first = previous = None
    residual = largest = Decimal(0)
    examples = []
    for headers, stamp, cells in _iter_result_cells(path, strict=True):
        if count == 0:
            if len(headers) != len(set(headers)):
                raise ValueError('Duplicate column names in AC balance')
            first = stamp
            indices = [headers.index(k) - 1 for k in columns]
        if stamp.minute or stamp.second or (previous is not None and stamp - previous != timedelta(hours=1)):
            raise ValueError('AC balance requires contiguous hourly intervals')
        previous = stamp
        bound = delta = Decimal(0)
        for i, idx in enumerate(indices):
            raw = cells[idx].strip()
            try:
                value = Decimal(raw)
            except InvalidOperation:
                raise ValueError(f'Missing or invalid {columns[i]} at {stamp}') from None
            if not value.is_finite() or len(raw) > 48 or abs(value.as_tuple().exponent) > 100:
                raise ValueError(f'Invalid decimal in {columns[i]} at {stamp}')
            energy = value * scales[i]
            sums[i] += energy
            nonzero[i] += int(value != 0)
            bound += Decimal(5).scaleb(value.as_tuple().exponent - 1) * scales[i]
            delta += energy if i == 0 else -energy
        residual += delta
        largest = max(largest, abs(delta))
        if abs(delta) > bound:
            exceeded += 1
            if len(examples) < 5:
                examples.append({'time': stamp.isoformat(), 'residual_kwh': float(delta), 'bound_kwh': float(bound)})
        count += 1
    if declared and (first, previous + timedelta(hours=1)) != declared:
        raise ValueError('AC export does not cover its declared period')
    if fingerprint(path) != digest:
        raise ValueError('AC export changed while reading')
    report.update(status='outside_precision' if exceeded else 'within_print_precision',
                  totals_kwh={k: float(v) for k,v in zip(columns,sums)}, rows=count,
                  complete_year=is_full_result_year(first, previous, 60),
                  all_zero_loss_columns=[k for k, n in zip(columns, nonzero) if k in losses and not n],
                  inverter_minus_grid_kwh=float(sums[0] - sums[1]), residual_kwh=float(residual),
                  max_abs_hourly_residual_kwh=float(largest), rows_above_rounding_bound=exceeded,
                  rounding='Sum of half the last printed increment of each term in each interval', examples=examples)
    return report
