"""Meter-side bill reconciliation for three aligned, caller-supplied AC import traces."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.results import fingerprint


_SCENARIOS = ('no_storage', 'solar_charge', 'grid_enabled')
_BILL_FIELDS = ('import_kwh', 'peak_kw', 'total_charge')


def _number(value, field, *, signed=False):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f'Invalid {field}: {value!r}') from None
    if not number.is_finite() or (number < 0 and not signed) or abs(number) > 10**15:
        raise ValueError(f'Invalid {field}: {value!r}')
    return number


def _money(amount):
    return amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _rows(path, config, required):
    with path.open('r', encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        headers = reader.fieldnames or []
        required = {'meter_id', 'tariff_version', *required}
        if len(headers) != len(set(headers)) or not required.issubset(headers):
            raise ValueError(f'{path.name}: duplicate or missing columns {sorted(required.difference(headers))}')
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f'{path.name}: incomplete row {reader.line_num}')
            for key in ('meter_id', 'tariff_version'):
                if row[key] != config[key]:
                    raise ValueError(f'{path.name}: {key} mismatch at row {reader.line_num}')
            yield row


def _read_cycles(path, config, tariff, lookup, step, window, day):
    cycles = []
    expected = end = None
    exports = {name + '_export_kw' for name in _SCENARIOS}
    for row in _rows(path, config, ['timestamp', *(name + '_kw' for name in _SCENARIOS)]):
        if len(row['timestamp']) < 16:
            raise ValueError('Use ISO local date and time for interval starts')
        stamp = datetime.fromisoformat(row['timestamp'])
        if stamp.tzinfo or stamp.second or stamp.microsecond or (expected is not None and stamp != expected):
            raise ValueError(f'Expected consecutive local interval starts at {expected}, got {stamp}')
        if expected is None or stamp == end:
            if stamp.day != day or stamp.hour or stamp.minute or len(cycles) >= 12:
                raise ValueError('Supply up to 12 complete billing cycles starting at midnight on cycle_start_day')
            end = stamp.replace(year=stamp.year + (stamp.month == 12), month=stamp.month % 12 + 1)
            totals = {key: dict.fromkeys(('import_kwh', 'export_kwh', 'cost', 'credit', 'peak_kw', 'window'), Decimal(0))
                      for key in _SCENARIOS}
            cycles.append({'start': str(stamp.date()), 'end_exclusive': str(end.date()), 'scenarios': totals})
            count = 0
            if exports.intersection(row) and not exports.issubset(row):
                raise ValueError('Provide export kW columns for all three scenarios or omit all of them')
        _, buy, sell = lookup(stamp, tariff)
        count += step
        for name, values in totals.items():
            power = _number(row[name + '_kw'], name + '_kw')
            export = _number(row.get(name + '_export_kw', 0), name + '_export_kw')
            imported, exported = power * step / 60, export * step / 60
            values['import_kwh'] += imported
            values['export_kwh'] += exported
            values['cost'] += imported * Decimal(str(buy))
            values['credit'] += exported * Decimal(str(sell))
            values['window'] += power * step
            if count % window == 0:
                values['peak_kw'] = max(values['peak_kw'], values['window'] / window)
                values['window'] = Decimal(0)
        expected = stamp + timedelta(minutes=step)
    if not cycles or expected != end:
        raise ValueError(f'Meter data must cover complete billing cycles through {end} exclusive')
    return cycles, exports.issubset(row)


def _charges(cycles, dc):
    mode = dc['billing_mode'] if dc else 'energy_only'
    if mode == 'compare' and len(cycles) != 12:
        raise ValueError('Annual tariff comparison requires 12 complete billing cycles')
    for name in _SCENARIOS:
        demand = capacity = Decimal(0)
        for period in cycles:
            values = period['scenarios'][name]
            active = dc and int(period['start'][5:7]) in dc['months']
            values['demand_charge'] = _money(values['peak_kw'] * Decimal(str(dc['demand_rate_per_kw_month']))) if active else Decimal(0)
            values['capacity_charge'] = (_money(Decimal(str(dc['contract_capacity_kva'])) * Decimal(str(dc['capacity_rate_per_kva_month'])))
                                         if active and mode in ('capacity', 'compare') else Decimal(0))
            demand += values['demand_charge']
            capacity += values['capacity_charge']
        chosen = ('demand' if demand <= capacity else 'capacity') if mode == 'compare' else mode
        for period in cycles:
            values = period['scenarios'][name]
            values.pop('window')
            values['billing_mode'] = chosen
            demand_cost = values.pop('demand_charge')
            capacity_cost = values.pop('capacity_charge')
            values['basic_charge'] = capacity_cost if chosen == 'capacity' else demand_cost
            values['import_charge'] = _money(values.pop('cost'))
            values['export_credit'] = _money(values.pop('credit'))
            values['total_charge'] = values['import_charge'] + values['basic_charge'] - values['export_credit']
            for key in ('peak_kw', 'import_kwh', 'export_kwh'):
                values[key] = values[key].quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
    for period in cycles:
        base, solar, grid = (period['scenarios'][s] for s in _SCENARIOS)
        period['solar_charge_savings'] = float(base['total_charge'] - solar['total_charge'])
        period['grid_incremental_savings'] = float(solar['total_charge'] - grid['total_charge'])
        period['total_savings'] = float(base['total_charge'] - grid['total_charge'])


def _check_bills(path, config, cycles):
    periods = {(p['start'], p['end_exclusive']): p for p in cycles}
    status = 'matched'
    for row in _rows(path, config, ['start', 'end_exclusive', 'scenario', *_BILL_FIELDS]):
        period = periods.pop((row['start'], row['end_exclusive']), None)
        name = row['scenario']
        if not period or name not in _SCENARIOS:
            raise ValueError('Unknown or duplicate billing period or scenario')
        observed = {k: _number(row[k], k, signed=k == 'total_charge') for k in _BILL_FIELDS}
        delta = {k: float(period['scenarios'][name][k] - v) for k, v in observed.items()}
        if any(delta.values()):
            status = 'needs_review'
        period['bill'] = {'scenario': name, 'observed': {k: float(v) for k, v in observed.items()}, 'calculated_minus_bill': delta}
    if periods:
        raise ValueError('Missing customer bill for a supplied billing period')
    return status


def settle_meter(workspace, config, tariff, lookup):
    if workspace is None or not isinstance(config, dict):
        raise ValueError('meter_settlement requires a workspace and configuration')
    for key in ('meter_csv', 'meter_id', 'tariff_version'):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError(f'meter_settlement.{key} is required')
    step, window, day = (config.get('step_minutes', 15), config.get('demand_window_minutes', 15), config.get('cycle_start_day', 1))
    if (any(type(x) is not int for x in (step, window, day)) or step not in (5, 10, 15, 30, 60)
            or window not in (15, 30, 60) or window % step or not 1 <= day <= 28):
        raise ValueError('Use an aligned demand window divisible by the meter step and a cycle_start_day in 1..28')
    if tariff['mode'] not in ('tou', 'self_consumption_flat') or tariff['self_consumption_ratio'] is not None or tariff['spot_price']:
        raise ValueError('Meter settlement requires flat or TOU rates and directly measured imports')
    paths = {key: workspace_file(workspace, 'Results', config[key], '.csv')
             for key in ('meter_csv', 'bills_csv') if key in config}
    digests = {k: fingerprint(p) for k, p in paths.items()}
    cycles, has_exports = _read_cycles(paths['meter_csv'], config, tariff, lookup, step, window, day)
    _charges(cycles, tariff['demand_charge'])
    check = _check_bills(paths['bills_csv'], config, cycles) if 'bills_csv' in paths else 'not_provided'
    if any(fingerprint(p) != digests[k] for k, p in paths.items()):
        raise ValueError('Meter or invoice data changed during settlement')
    for period in cycles:
        for item in period['scenarios'].values():
            item.update({k: float(v) for k, v in item.items() if isinstance(v, Decimal)})
    return {'status': 'needs_review' if check == 'needs_review' else 'ok', 'bill_check': check,
            'meter_id': config['meter_id'], 'tariff_version': config['tariff_version'], 'input_sha256': digests,
            'meter_step_minutes': step, 'demand_window_minutes': window, 'export_included': has_exports,
            'scope': 'caller_supplied_meter_scenarios', 'monthly': cycles}
