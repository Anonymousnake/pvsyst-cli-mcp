"""Meter-side bill reconciliation for three aligned AC scenarios."""
from __future__ import annotations

import calendar
from collections import deque
import csv
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from pvsyst_auto.project.paths import workspace_file
from pvsyst_auto.engineering._meter_dispatch import MeterDispatch
from pvsyst_auto.validation import finite_number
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


def _contract(config, dc):
    terms = config.get('contract', {})
    if not isinstance(terms, dict):
        raise ValueError('contract must be an object')
    def amount(key, default=0, minimum=0, maximum=1e12):
        value = finite_number(terms.get(key, default), 'contract.' + key, minimum=minimum, maximum=maximum)
        return Decimal(str(value))

    minimum = amount('minimum_demand_kw')
    limit = amount('contract_demand_kw')
    factor = amount('excess_rate_multiplier', 1, 1)
    if (factor != 1 and not limit) or (limit and minimum > limit):
        raise ValueError('Check minimum and contracted demand before applying an excess multiplier')
    if (minimum or limit) and (not dc or dc['billing_mode'] == 'capacity'):
        raise ValueError('Contract demand terms require demand or compare billing')
    return dict(minimum=minimum, limit=limit, factor=factor, fixed=amount('fixed_monthly_fee'),
                tax=amount('tax_pct', maximum=100) / 100)


def _read_cycles(path, config, tariff, lookup, step, window, day, dispatch):
    cycles = []
    expected = end = None
    exports = {name + '_export_kw' for name in _SCENARIOS}
    inputs = ['load_kw'] if dispatch else [name + '_kw' for name in _SCENARIOS]
    for row in _rows(path, config, ['timestamp', *inputs]):
        if len(row['timestamp']) < 16:
            raise ValueError('Use ISO local date and time for interval starts')
        stamp = datetime.fromisoformat(row['timestamp'])
        if stamp.tzinfo or stamp.second or stamp.microsecond or (expected is not None and stamp != expected):
            raise ValueError(f'Expected consecutive local interval starts at {expected}, got {stamp}')
        if expected is None or stamp == end:
            start_day = min(day, calendar.monthrange(stamp.year, stamp.month)[1])
            if stamp.day != start_day or stamp.hour or stamp.minute or len(cycles) >= 12:
                raise ValueError('Supply up to 12 complete billing cycles starting at midnight on cycle_start_day')
            year, month = stamp.year + (stamp.month == 12), stamp.month % 12 + 1
            end = stamp.replace(year=year, month=month, day=min(day, calendar.monthrange(year, month)[1]))
            totals = {key: dict.fromkeys(('import_kwh', 'export_kwh', 'cost', 'credit', 'peak_kw'), Decimal(0))
                      for key in _SCENARIOS}
            cycles.append({'start': str(stamp.date()), 'end_exclusive': str(end.date()), 'scenarios': totals})
            windows = {name: deque(maxlen=window // step) for name in _SCENARIOS}
            if exports.intersection(row) and not exports.issubset(row):
                raise ValueError('Provide export kW columns for all three scenarios or omit all of them')
        _, buy, sell = lookup(stamp, tariff)
        flows = dispatch.step(stamp, row, _number) if dispatch else None
        expected = stamp + timedelta(minutes=step)
        for name, values in totals.items():
            if flows:
                power, export, ledger = flows[name]
                for key, value in ledger.items():
                    if key == 'opening_usable_kwh':
                        values.setdefault(key, value)
                    elif key == 'closing_usable_kwh':
                        values[key] = value
                    else:
                        values[key] = values.get(key, 0) + value
            else:
                power = _number(row[name + '_kw'], name + '_kw')
                export = _number(row.get(name + '_export_kw', 0), name + '_export_kw')
            imported, exported = power * step / 60, export * step / 60
            values['import_kwh'] += imported
            values['export_kwh'] += exported
            values['cost'] += imported * Decimal(str(buy))
            values['credit'] += exported * Decimal(str(sell))
            samples = windows[name]
            samples.append(power)
            if len(samples) == samples.maxlen:
                mean_kw = sum(samples) / len(samples)
                if 'peak_start' not in values or mean_kw > values['peak_kw']:
                    values['peak_kw'] = mean_kw
                    values['peak_start'] = (expected - timedelta(minutes=window)).isoformat(timespec='minutes')
                if config.get('window_mode', 'block') == 'block':
                    samples.clear()
    if not cycles or expected != end:
        raise ValueError(f'Meter data must cover complete billing cycles through {end} exclusive')
    if dispatch:
        dispatch.finish()
    return cycles, bool(dispatch) or exports.issubset(row)


def _charges(cycles, dc, terms):
    mode = dc['billing_mode'] if dc else 'energy_only'
    if mode == 'compare' and len(cycles) != 12:
        raise ValueError('Annual tariff comparison requires 12 complete billing cycles')
    for name in _SCENARIOS:
        demand = capacity = Decimal(0)
        for period in cycles:
            values = period['scenarios'][name]
            active = dc and int(period['start'][5:7]) in dc['months']
            billable = max(values['peak_kw'], terms['minimum'])
            excess = max(0, billable - terms['limit']) if terms['limit'] else 0
            weighted = billable + excess * (terms['factor'] - 1)
            values['demand_charge'] = _money(weighted * Decimal(str(dc['demand_rate_per_kw_month']))) if active else Decimal(0)
            values['capacity_charge'] = (_money(Decimal(str(dc['contract_capacity_kva'])) * Decimal(str(dc['capacity_rate_per_kva_month'])))
                                         if active and mode in ('capacity', 'compare') else Decimal(0))
            values['billable_demand_kw'] = billable if active else 0
            values['excess_demand_kw'] = excess if active else 0
            demand += values['demand_charge']
            capacity += values['capacity_charge']
        chosen = ('demand' if demand <= capacity else 'capacity') if mode == 'compare' else mode
        for period in cycles:
            values = period['scenarios'][name]
            values['billing_mode'] = chosen
            demand_cost = values.pop('demand_charge')
            capacity_cost = values.pop('capacity_charge')
            values['basic_charge'] = capacity_cost if chosen == 'capacity' else demand_cost
            if chosen != 'demand':
                values['billable_demand_kw'] = values['excess_demand_kw'] = None
            values['import_charge'] = _money(values.pop('cost'))
            values['export_credit'] = _money(values.pop('credit'))
            values['fixed_charge'] = _money(terms['fixed'])
            subtotal = values['import_charge'] + values['basic_charge'] + values['fixed_charge']
            values['tax'] = _money(subtotal * terms['tax'])
            values['total_charge'] = subtotal + values['tax'] - values['export_credit']
            if 'opening_usable_kwh' in values:
                values['storage_loss_kwh'] = (values['opening_usable_kwh'] + values['solar_to_battery_kwh']
                    + values['grid_to_battery_kwh'] - values['battery_to_load_kwh'] - values['closing_usable_kwh'])
            for key, value in values.items():
                if key.endswith(('_kw', '_kwh')) and isinstance(value, Decimal):
                    values[key] = value.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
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
        if 'billing_mode' in row and row['billing_mode'] != period['scenarios'][name]['billing_mode']:
            raise ValueError('Bill and selected contract billing modes differ')
        optional = ('import_charge', 'basic_charge', 'export_credit', 'fixed_charge', 'tax', 'export_kwh')
        fields = [*_BILL_FIELDS, *(k for k in optional if k in row)]
        observed = {k: _number(row[k], k, signed=k == 'total_charge') for k in fields}
        delta = {k: float(period['scenarios'][name][k] - v) for k, v in observed.items()}
        if any(delta.values()):
            status = 'needs_review'
        period['bill'] = {'matched': not any(delta.values()), 'scenario': name, 'observed': {k: float(v) for k, v in observed.items()}, 'calculated_minus_bill': delta}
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
            or window not in (15, 30, 60) or window % step or not 1 <= day <= 31):
        raise ValueError('Use an aligned demand window divisible by the meter step and a cycle_start_day in 1..31')
    if tariff['mode'] not in ('tou', 'self_consumption_flat') or tariff['self_consumption_ratio'] is not None or tariff['spot_price']:
        raise ValueError('Meter settlement requires flat or TOU rates and interval data')
    paths = {key: workspace_file(workspace, 'Results', config[key], '.csv')
             for key in ('meter_csv', 'bills_csv') if key in config}
    if config.get('window_mode', 'block') not in ('block', 'rolling'):
        raise ValueError('window_mode must be block or rolling')
    dc = tariff['demand_charge']
    if 'bills_csv' in paths and dc and dc['billing_mode'] == 'compare':
        raise ValueError('Invoice reconciliation requires the actual billing_mode, not a hypothetical annual comparison')
    terms = _contract(config, dc)
    spec = config.get('dispatch')
    if spec is not None and not isinstance(spec, dict):
        raise ValueError('dispatch must be an object')
    if spec and spec.get('pv_csv') is not None:
        paths['pv_csv'] = workspace_file(workspace, 'Results', spec['pv_csv'], '.csv')
    digests = {k: fingerprint(p) for k, p in paths.items()}
    dispatch = MeterDispatch(spec, step, paths.get('pv_csv')) if spec is not None else None
    try:
        cycles, has_exports = _read_cycles(paths['meter_csv'], config, tariff, lookup, step, window, day, dispatch)
    finally:
        if dispatch and dispatch.pv_rows:
            dispatch.pv_rows.close()
    _charges(cycles, dc, terms)
    check = _check_bills(paths['bills_csv'], config, cycles) if 'bills_csv' in paths else 'not_provided'
    if any(fingerprint(p) != digests[k] for k, p in paths.items()):
        raise ValueError('Meter or invoice data changed during settlement')
    charges = {name: sum(p['scenarios'][name]['total_charge'] for p in cycles) for name in _SCENARIOS}
    totals = {'total_charges': {name: float(value) for name, value in charges.items()},
              'solar_charge_savings': float(charges['no_storage'] - charges['solar_charge']),
              'grid_incremental_savings': float(charges['solar_charge'] - charges['grid_enabled']),
              'total_savings': float(charges['no_storage'] - charges['grid_enabled'])}
    for period in cycles:
        for item in period['scenarios'].values():
            item.update({k: float(v) for k, v in item.items() if isinstance(v, Decimal)})
    disclosures = []
    if dispatch:
        disclosures.append('Battery operation is a calculated AC schedule, starting with zero usable energy. No terminal energy credit.')
        if any(v > Decimal('0.001') for v in dispatch.state.values()):
            disclosures.append('Ending energy is nonzero. Check the closing inventory before annualizing the savings.')
    if not has_exports:
        disclosures.append('Export flows were not supplied. Totals cover grid purchases and applicable charges only.')
    if check == 'not_provided':
        disclosures.append('No customer invoices were supplied for reconciliation.')
    rates = {k: v for k, v in tariff.items() if k in ('mode', 'import_tariff', 'feed_in_tariff')}
    rates['tou_schedule'] = [{k: sorted(v) if isinstance(v, frozenset) else v for k, v in item.items()}
                             for item in tariff['tou_schedule']]
    if dc:
        rates['demand_charge'] = {**dc, 'months': sorted(dc['months'])}
    return {'status': 'needs_review' if check == 'needs_review' else 'ok', 'bill_check': check,
            'disclosures': disclosures, 'tariff': rates,
            'meter_id': config['meter_id'], 'tariff_version': config['tariff_version'], 'input_sha256': digests,
            'meter_step_minutes': step, 'demand_window_minutes': window, 'export_included': has_exports,
            'window_mode': config.get('window_mode', 'block'), 'cycle_start_day': day,
            'contract': config.get('contract') or {}, 'dispatch': spec, 'period_totals': totals,
            'scope': 'generated_ac_dispatch' if dispatch else 'caller_supplied_meter_scenarios', 'monthly': cycles}
