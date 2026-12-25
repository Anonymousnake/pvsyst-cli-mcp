"""Compare signed AC boundaries without altering the native energy series."""
from __future__ import annotations

import csv
from decimal import Context, Decimal, localcontext
import hashlib
import math
from pathlib import Path

from ._handover_monthly import aggregate_stream


_COLUMNS = ('inverter_kwh', 'native_grid_kwh', 'collection_loss_kwh', 'service_kwh',
            'owner_grid_kwh', 'native_minus_owner_kwh')
_LIMITATION = ('Arithmetic comparison only. Native E_Grid is not verified owner settlement. '
               'Confirm the loss law, service demand and inverter behavior before relying on delivery.')


def validate_settlement(terms):
    required = {'source', 'loss_basis', 'loss_fraction', 'service_kw'}
    if not isinstance(terms, dict) or not required <= terms.keys() <= required | {'reference_kw'}:
        raise ValueError('Supply the owner source, loss_basis, loss_fraction and continuous service_kw.')
    source = terms['source']
    if not isinstance(source, str) or not 1 <= len(source.strip()) <= 500:
        raise ValueError('Identify the owner settlement clause.')
    basis = terms['loss_basis']
    if basis not in ('forward_linear', 'forward_squared', 'signed_squared'):
        raise ValueError('Specify the hourly collection loss law and import treatment.')
    for field in ('loss_fraction', 'service_kw', 'reference_kw'):
        value = terms.get(field)
        if field == 'reference_kw' and value is None and basis == 'forward_linear':
            continue
        if type(value) not in (float, int) or not 0 <= value <= 1e308:
            raise ValueError(f'Supply finite nonnegative {field} from the owner terms.')
    if terms['loss_fraction'] >= 1:
        raise ValueError('Use a loss fraction below one, not a percentage.')
    if basis != 'forward_linear' and not terms['reference_kw']:
        raise ValueError('Squared losses need positive reference_kw, not an inferred plant limit.')


def _totals(values):
    result = dict(zip(_COLUMNS, map(float, values), strict=True))
    if not all(math.isfinite(value) for value in result.values()):
        raise ValueError('Settlement outside numeric range')
    return result


def settlement_schedule(hourly, details, terms):
    """Use only the complete hourly schedule from the run-bound AC aggregator."""
    validate_settlement(terms)
    basis = terms['loss_basis']
    fraction = Decimal(str(terms['loss_fraction']))
    service = Decimal(str(terms['service_kw']))
    reference = Decimal(str(terms['reference_kw'])) if basis != 'forward_linear' else None
    months = [[Decimal(0)] * len(_COLUMNS) for month in range(12)]
    output = ['timestamp,' + ','.join(_COLUMNS)]
    with localcontext(Context(prec=40)):
        for row in csv.DictReader(hourly.decode('ascii').splitlines()):
            stamp = row['timestamp']
            inverter, grid = Decimal(row['EOutInv_kWh']), Decimal(row['E_Grid_kWh'])
            loading = inverter if basis == 'signed_squared' else max(Decimal(0), inverter)
            loss = fraction * loading if reference is None else fraction * loading ** 2 / reference
            owner = inverter - loss - service
            values = (inverter, grid, loss, service, owner, grid - owner)
            bucket = months[int(stamp[5:7]) - 1]
            for index, amount in enumerate(values):
                bucket[index] += amount
            output.append(stamp + ',' + ','.join(format(value, 'f') for value in values))
        annual = _totals(map(sum, zip(*months)))
    data = ('\n'.join(output) + '\n').encode('ascii')
    check = {'status': 'comparison_only', 'native_settlement_verified': False, 'issues': [_LIMITATION],
             'year': details['year'], 'rows': details['rows'], 'csv_sha256': details['source_sha256'],
             'schedule_sha256': hashlib.sha256(data).hexdigest(), 'annual': annual,
             'monthly': {str(index): _totals(month) for index, month in enumerate(months, 1)},
             'terms': {key: value for key, value in terms.items() if key != 'source'},
             'source_reference_sha256': hashlib.sha256(terms['source'].encode()).hexdigest()}
    return data, check


def audit_settlement(csv_path, year, terms, expected_hash=None):
    try:
        with Path(csv_path).open('rb') as stream:
            (_, _, hourly, details), digest = aggregate_stream(stream, year, {}, {})
        if expected_hash is not None and digest != expected_hash:
            raise ValueError('Changed native CSV')
        return settlement_schedule(hourly, dict(details, year=year, source_sha256=digest), terms)[1]
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, csv.Error):
        return {'status': 'unverified', 'native_settlement_verified': False,
                'issues': ['Verify the owner terms and complete signed EOutInv and E_Grid from this run.']}


def handover_settlement(result, spec, hourly, bound):
    terms = result.get('owner_settlement')
    recorded = result.get('owner_settlement_check')
    if terms is None and recorded is None and spec.get('owner_settlement') is None:
        return None
    data, details = hourly
    if (bound and data is not None and terms is not None and spec.get('owner_settlement', terms) == terms
            and result.get('native_consumption_verified') is True):
        try:
            schedule, check = settlement_schedule(data, details, terms)
            if check == recorded:
                return schedule, {'source_csv': details['source_csv'], 'source_sha256': details['source_sha256'], **check}
        except (ValueError, TypeError, KeyError, ArithmeticError, csv.Error):
            pass
    return None, {'status': 'unverified', 'native_settlement_verified': False,
                  'reason': 'Reconcile the owner clause, recorded comparison and run-bound hourly AC schedule.'}
