"""Compare signed AC boundaries without altering the native energy series."""
from __future__ import annotations

import csv
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
import hashlib
import json
import math
from pathlib import Path
import re

from ._handover_monthly import aggregate_stream
from ._source_terms import _ACCOUNT, _BOUNDARY, _INACTIVE, _SERVICE
from .attachments import read_attachment


_COLUMNS = ('inverter_kwh', 'native_grid_kwh', 'collection_loss_kwh', 'service_kwh',
            'owner_grid_kwh', 'native_minus_owner_kwh')
_LIMITATION = ('Arithmetic comparison only. Native E_Grid is not verified owner settlement. '
               'Confirm the loss law, service demand and inverter behavior before relying on delivery.')
_ROUNDING = {
    'precision': 40, 'mode': ROUND_HALF_EVEN,
    'hourly': 'Apply the loss law and continuous service once per integrated hour. No fixed-place rounding.',
    'monthly': 'Sum signed hourly kWh by native calendar month before conversion to binary64.',
    'annual': 'Sum the decimal monthly totals before conversion to binary64, not the displayed monthly values.',
    'billing': 'No tariff, currency or contractual billing rounding is specified by these energy terms.',
}
_BILLING = ('Signed owner_grid_kwh × local hourly rate in currency/kWh. Progressive tiers count monthly '
            'positive exports only; imports use tier one. A crossing hour shows its blended rate. '
            'Sum unrounded hourly credits by month and unrounded months by year; independently round each '
            'period to 0.01 using ROUND_HALF_EVEN, never sum displayed cents.')
_PRICE_COLUMNS = ('currency', 'tariff_basis', 'rate_per_kwh', 'credit_unrounded')
_PRICING = ContextVar('settlement_pricing', default=None)


def _decimal(value):
    if type(value) not in (str, int, float) or not re.fullmatch(
            r'-?(?:\d{1,12}|\d{0,12}\.\d{1,18})(?:[eE]-?\d{1,2})?', str(value), re.ASCII):
        raise ValueError('Supply a finite decimal tariff rate or tier boundary.')
    number = Decimal(str(value))
    if number.adjusted() > 11 or number.as_tuple().exponent < -18:
        raise ValueError('Tariff value outside supported precision.')
    text = format(number, 'f') if number else '0'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _month_rates(row):
    if row.keys() == {'month', 'rate_per_kwh'}:
        return {'rate_per_kwh': _decimal(row['rate_per_kwh'])}
    if row.keys() == {'month', 'periods'}:
        periods = row['periods']
        if not isinstance(periods, list) or not 1 <= len(periods) <= 24:
            raise ValueError('Specify all 24 hours in explicit tariff periods.')
        result, start = [], 0
        for period in periods:
            if (not isinstance(period, dict) or period.keys() != {'start_hour', 'end_hour', 'rate_per_kwh'}
                    or type(period['start_hour']) is not int or type(period['end_hour']) is not int
                    or period['start_hour'] != start or not start < period['end_hour'] <= 24):
                raise ValueError('Tariff periods must cover 0–24 in order without gaps or overlaps.')
            start = period['end_hour']
            result.append(dict(period, rate_per_kwh=_decimal(period['rate_per_kwh'])))
        if start != 24:
            raise ValueError('Missing tariff hours at end of day.')
        return {'periods': result}
    if row.keys() == {'month', 'tiers'}:
        tiers = row['tiers']
        if not isinstance(tiers, list) or not 1 <= len(tiers) <= 100:
            raise ValueError('Specify progressive tariff tiers.')
        result, previous = [], Decimal(0)
        for index, tier in enumerate(tiers):
            capped = index < len(tiers) - 1
            keys = {'rate_per_kwh', 'up_to_kwh'} if capped else {'rate_per_kwh'}
            if not isinstance(tier, dict) or tier.keys() != keys:
                raise ValueError('Only the final tariff tier must be uncapped.')
            entry = {'rate_per_kwh': _decimal(tier['rate_per_kwh'])}
            if capped:
                entry['up_to_kwh'] = _decimal(tier['up_to_kwh'])
                limit = Decimal(entry['up_to_kwh'])
                if limit <= previous:
                    raise ValueError('Tariff tier boundaries must increase strictly.')
                previous = limit
            result.append(entry)
        return {'tiers': result}
    raise ValueError('Use exactly one monthly rate_per_kwh, periods or tiers schedule.')


def normalize_tariff(tariff):
    if (not isinstance(tariff, dict) or tariff.keys() != {'account', 'year', 'currency', 'months'}
            or not isinstance(tariff['account'], str) or not re.fullmatch(r'[\w.-]{1,100}', tariff['account'], re.ASCII)
            or type(tariff['year']) is not int or not 1 <= tariff['year'] < 9999
            or not isinstance(tariff['currency'], str) or not re.fullmatch('[A-Z]{3}', tariff['currency'])):
        raise ValueError('Specify the tariff account, calendar year and three-letter currency.')
    rows = tariff['months']
    if not isinstance(rows, list) or len(rows) != 12:
        raise ValueError('Require exactly 12 months of contractual rates.')
    months = {}
    for row in rows:
        month = row.get('month') if isinstance(row, dict) else None
        if type(month) is not int or not 1 <= month <= 12 or month in months:
            raise ValueError('Missing, invalid or duplicate tariff month.')
        months[month] = {'month': month, **_month_rates(row)}
    return dict(tariff, months=[months[month] for month in range(1, 13)])


def _rates(month):
    if 'periods' in month:
        return 'tou', ';'.join(f"{part['start_hour']}-{part['end_hour']}:{part['rate_per_kwh']}" for part in month['periods'])
    if 'tiers' in month:
        return 'tiers', ';'.join(f"{part.get('up_to_kwh', '*')}:{part['rate_per_kwh']}" for part in month['tiers'])
    return 'flat', month['rate_per_kwh']


def _price(month, hour, energy, exported):
    if 'tiers' in month and energy > 0:
        remaining, credit = energy, Decimal(0)
        for tier in month['tiers']:
            amount = min(remaining, Decimal(tier['up_to_kwh']) - exported) if 'up_to_kwh' in tier else remaining
            if amount > 0:
                credit += amount * Decimal(tier['rate_per_kwh'])
                exported += amount
                remaining -= amount
            if not remaining:
                return credit / energy, credit
    if 'periods' in month:
        month = next(part for part in month['periods'] if hour < part['end_hour'])
    elif 'tiers' in month:
        month = month['tiers'][0]
    rate = Decimal(month['rate_per_kwh'])
    return rate, energy * rate


def _credit(currency, amount):
    return {'currency': currency, 'credit_unrounded': format(amount, 'f'),
            'credit': format(amount.quantize(Decimal('0.01')), 'f')}


def _one(values, label):
    unique = set(values)
    if len(unique) != 1:
        raise ValueError(f'Missing or conflicting {label} in Invoice.txt and Bands.csv.')
    return unique.pop()


def _invoice(text, terms):
    account = _one(_ACCOUNT.findall(text), 'account')
    year = int(_one(re.findall(r'(?<![\w.-])((?:19|20)\d\d)\b', text), 'calendar year'))
    if _INACTIVE.search(text) or any(boundary.lower() != 'eoutinv' for boundary in _BOUNDARY.findall(text)):
        raise ValueError('Invoice.txt must be active and consistent with the EOutInv settlement boundary.')
    laws = re.findall(r'\bloss[ _]basis\s*[:=]\s*([\w-]+)', text, re.I)
    for basis in laws + re.findall(r'\b(?:forward_linear|forward_squared|signed_squared)\b', text, re.I):
        if basis.lower() != terms['loss_basis']:
            raise ValueError('Invoice.txt contradicts the owner loss law.')
    fields = {'service_kw': [match[0] for match in _SERVICE.findall(text)],
              'loss_fraction': re.findall(r'\bf\s*=\s*([^\s,;]+)', text),
              'reference_kw': re.findall(r'\bR\s*=\s*([^\s,;]+)', text)}
    for key in ('loss_fraction', 'service_kw', 'reference_kw'):
        readings = re.findall(rf'\b{key.replace("_", "[ _]")}\s*[:=]\s*([^\s,;]+)', text, re.I)
        if any(key not in terms or Decimal(_decimal(value)) != Decimal(str(terms[key]))
               for value in readings + fields.get(key, [])):
            raise ValueError(f'Invoice.txt contradicts the owner {key}.')
    currencies = re.findall(r'\bcurrency\s*[:=]?\s*([A-Z]{3})\b', text, re.I)
    currencies += re.findall(r'\b([A-Z]{3})\s*(?:/|per\s+)\s*kWh\b', text, re.I)
    if re.search(r'\b[A-Z]{3}\s*(?:/|per\s+)\s*(?:MWh|Wh)\b', text, re.I):
        raise ValueError('Invoice rates must be in currency/kWh.')
    rates = re.findall(r'\b(?:price|rate)(?:[ _]per[ _]kWh)?\s*[:=]\s*([-+.\d][^\s,;]*)', text, re.I)
    rates += re.findall(r'(?<![\w.])(-?\d*\.?\d+)\s*[A-Z]{3}\s*(?:/|per\s+)\s*kWh\b', text, re.I)
    return account, year, {currency.upper() for currency in currencies}, {_decimal(value) for value in rates}


def _bands(text, invoice, terms):
    """Read one row per month, time period or progressive tier, never infer missing rates."""
    account, year, currencies, invoice_rates = _invoice(invoice, terms)
    lines = text.splitlines()
    if not lines:
        raise ValueError('Empty Bands.csv.')
    reader = csv.reader(lines, delimiter=';' if ';' in lines[0] else ',', strict=True)
    header = [re.sub(r'[ /-]+', '_', cell.strip().lower()) for cell in next(reader)]
    for index, name in enumerate(header):
        match = re.fullmatch(r'(?:(?:rate|price)_)?([a-z]{3})_(?:per_)?kwh', name)
        if match and match[1] != 'per':
            currencies.add(match[1].upper())
            header[index] = 'rate_per_kwh'
    columns = set(header)
    rate = _one(columns & {'rate_per_kwh', 'price_per_kwh', 'rate', 'price'}, 'rate column')
    bindings = columns & {'loss_fraction', 'service_kw', 'reference_kw'}
    dimensions = columns - {'account', 'site_id', 'year', 'month', 'currency', 'unit', rate} - bindings
    if (len(header) != len(columns) or 'month' not in columns
            or dimensions not in (set(), {'start_hour', 'end_hour'}, {'up_to_kwh'})):
        raise ValueError('Ambiguous or unsupported Bands.csv columns.')
    if rate in ('rate', 'price') and 'unit' not in columns and not re.search(r'(?:/|per\s+)\s*kWh\b', invoice, re.I):
        raise ValueError('Bands.csv must establish the rate per kWh.')
    months = {}
    for cells in reader:
        if len(cells) != len(header):
            raise ValueError('Incomplete Bands.csv row.')
        row = dict(zip(header, (cell.strip() for cell in cells)))
        if invoice_rates and invoice_rates != {_decimal(row[rate])}:
            raise ValueError('Invoice.txt rate conflicts with Bands.csv.')
        stamp = re.fullmatch(r'(?:(\d{4})-)?(\d{1,2})', row['month'])
        if (not stamp or stamp[1] not in (None, str(year)) or row.get('account', account) != account
                or row.get('year', str(year)) != str(year)):
            raise ValueError('Bands.csv account or calendar differs from Invoice.txt.')
        if 'site_id' in row and row['site_id'] != account.partition('-')[0]:
            raise ValueError('Bands.csv site does not match the invoice account.')
        for field in bindings:
            if field not in terms or _decimal(row[field]) != _decimal(terms[field]):
                raise ValueError(f'Bands.csv contradicts the owner {field}.')
        if 'currency' in row:
            currencies.add(row['currency'])
        if 'unit' in row:
            unit = re.fullmatch(r'(?:([A-Z]{3})/)?kWh', row['unit'])
            if not unit:
                raise ValueError('Bands.csv requires rates per kWh.')
            if unit[1]:
                currencies.add(unit[1])
        month = int(stamp[2])
        entry = months.setdefault(month, {'month': month})
        if 'start_hour' in row:
            entry.setdefault('periods', []).append(dict(start_hour=int(row['start_hour']), end_hour=int(row['end_hour']),
                                                        rate_per_kwh=row[rate]))
        elif 'up_to_kwh' in row:
            tier = {'rate_per_kwh': row[rate]}
            if row['up_to_kwh']:
                tier['up_to_kwh'] = row['up_to_kwh']
            entry.setdefault('tiers', []).append(tier)
        elif 'rate_per_kwh' in entry:
            raise ValueError('Duplicate Bands.csv month.')
        else:
            entry['rate_per_kwh'] = row[rate]
    return normalize_tariff(dict(account=account, year=year, currency=_one(currencies, 'currency'), months=list(months.values())))


@contextmanager
def settlement_export(workspace, tariff=None, settlement_sources=None):
    """Bind once when the run loads, before either native or replay documents are built."""
    def bind(run, spec=None):
        if spec is None:
            spec = run.get('parameters') or {}
        pricing = _delivery_tariff(run, spec, workspace, tariff, settlement_sources)
        _PRICING.set(pricing)
        return pricing[0] is not None

    token = _PRICING.set(None)
    try:
        yield bind
    finally:
        _PRICING.reset(token)


def _documents(workspace, result, spec, paths):
    names = {'invoice.txt': 'Invoice.txt', 'bands.csv': 'Bands.csv'}
    groups = [(spec.get('design_sources') or {}).get('sources', []),
              (result.get('design_facts') or {}).get('sources', []),
              ((result.get('design_evidence') or {}).get('source_report') or {}).get('sources', [])]
    if paths is not None:
        if (not isinstance(paths, list) or len(paths) != 2 or not all(isinstance(path, str) for path in paths)
                or {Path(path.replace('\\', '/')).name.lower() for path in paths} != names.keys()):
            raise ValueError('Supply Invoice.txt and Bands.csv workspace paths.')
        groups.append([{'path': path} for path in paths])
    documents, hashes, by_id = {}, {}, {}
    for group in groups:
        seen = set()
        for source in group:
            label = source.get('path') or source.get('locator') or source.get('id', '')
            filename = Path(label.replace('\\', '/')).name.lower()
            source_id = source.get('id')
            name = names.get(filename) or {'invoice': 'Invoice.txt', 'bands': 'Bands.csv'}.get(filename) or by_id.get(source_id)
            if not name:
                continue
            if source_id and by_id.setdefault(source_id, name) != name:
                raise ValueError('Conflicting contractual source identity.')
            if name in seen:
                raise ValueError(f'Duplicate {name} evidence.')
            seen.add(name)
            if source.get('path'):
                if filename not in names or workspace is None:
                    raise ValueError('Require confined Invoice.txt and Bands.csv files.')
                _, raw = read_attachment(workspace, source['path'], limit=1024**2)
            elif 'text' in source:
                raw = source['text'].encode()
            elif name not in hashes or source.get('sha256') != hashes[name]:
                raise ValueError(f'Unverifiable {name} evidence.')
            else:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if digest != source.get('sha256', digest) or digest != hashes.setdefault(name, digest):
                raise ValueError(f'Conflicting {name} source hash.')
            documents[name] = raw.decode('utf-8-sig')
    if documents and len(documents) != 2:
        raise ValueError('Supply both Invoice.txt and Bands.csv for contractual settlement.')
    return documents, hashes


def _delivery_tariff(result, spec, workspace=None, supplied=None, paths=None):
    terms = result.get('owner_settlement') or {}
    cited = ['UserData/Invoice.txt', 'UserData/Bands.csv']
    if paths is None and workspace and all(path in terms.get('source', '') for path in cited):
        paths = cited
    documents, hashes = _documents(workspace, result, spec, paths)
    request = spec.get('owner_settlement') or {}
    choices = [normalize_tariff(value) for value in (terms.get('tariff'), request.get('tariff'), supplied) if value is not None]
    if documents:
        if not terms:
            raise ValueError('Invoice pricing requires recorded owner settlement terms.')
        try:
            choices.append(_bands(documents['Bands.csv'], documents['Invoice.txt'], terms))
        except csv.Error as exc:
            raise ValueError('Invalid Bands.csv.') from exc
    if not choices:
        if (any(re.search(r'\b(?:invoice|bands\.csv|tariff|pricing|priced?|[A-Z]{3}/kWh)\b', item.get('source', ''), re.I)
                for item in (request, terms)) or (result.get('owner_settlement_check') or {}).get('tariff_sha256')):
            raise ValueError('Provide the cited Invoice.txt and Bands.csv evidence or a complete structured tariff.')
        return None, {}
    if any(choice != choices[0] for choice in choices):
        raise ValueError('Conflicting contractual tariff, account, currency or calendar.')
    if any(account != choices[0]['account'] for account in _ACCOUNT.findall(terms.get('source', ''))):
        raise ValueError('Owner account differs from the contractual tariff.')
    return choices[0], hashes


def _unverified(reason, *, issue=False):
    return {"status": "unverified", "native_settlement_verified": False,
            "issues" if issue else "reason": [reason] if issue else reason}


def validate_settlement(terms):
    required = {'source', 'loss_basis', 'loss_fraction', 'service_kw'}
    if not isinstance(terms, dict) or not required <= terms.keys() <= required | {'reference_kw', 'tariff'}:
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
    if 'tariff' in terms:
        return normalize_tariff(terms['tariff'])


def _totals(values):
    result = dict(zip(_COLUMNS, map(float, values), strict=True))
    if not all(math.isfinite(value) for value in result.values()):
        raise ValueError('Settlement outside numeric range')
    return result


def settlement_schedule(hourly, details, terms):
    """Use only the complete hourly schedule from the run-bound AC aggregator."""
    tariff = validate_settlement(terms)
    if tariff and tariff['year'] != details['year']:
        raise ValueError('Tariff calendar does not match the native hourly year.')
    basis = terms['loss_basis']
    fraction = Decimal(str(terms['loss_fraction']))
    service = Decimal(str(terms['service_kw']))
    reference = Decimal(str(terms['reference_kw'])) if basis != 'forward_linear' else None
    months = [[Decimal(0)] * len(_COLUMNS) for month in range(12)]
    monthly_rates = [_rates(month) for month in tariff['months']] if tariff else []
    credits, exports = [Decimal(0)] * 12, [Decimal(0)] * 12
    output = ['timestamp,' + ','.join(_COLUMNS + (_PRICE_COLUMNS if tariff else ()))]
    with localcontext(Context(prec=_ROUNDING['precision'], rounding=_ROUNDING['mode'])):
        for row in csv.DictReader(hourly.decode('ascii').splitlines()):
            stamp = row['timestamp']
            inverter, grid = Decimal(row['EOutInv_kWh']), Decimal(row['E_Grid_kWh'])
            loading = inverter if basis == 'signed_squared' else max(Decimal(0), inverter)
            loss = fraction * loading if reference is None else fraction * loading ** 2 / reference
            owner = inverter - loss - service
            values = (inverter, grid, loss, service, owner, grid - owner)
            position = int(stamp[5:7]) - 1
            bucket = months[position]
            for index, amount in enumerate(values):
                bucket[index] += amount
            output.append(stamp + ',' + ','.join(format(value, 'f') for value in values))
            if tariff:
                month = tariff['months'][position]
                rate, credit = _price(month, int(stamp[11:13]), owner, exports[position])
                exports[position] += max(owner, 0)
                credits[position] += credit
                output[-1] += f",{tariff['currency']},{monthly_rates[position][0]},{rate:f},{credit:f}"
        annual = _totals(map(sum, zip(*months)))
        monthly = {str(index): _totals(month) for index, month in enumerate(months, 1)}
        if tariff:
            annual.update(_credit(tariff['currency'], sum(credits)))
            for label, (kind, rates), amount in zip(monthly, monthly_rates, credits, strict=True):
                monthly[label].update(_credit(tariff['currency'], amount), tariff_basis=kind, rate_per_kwh=rates)
    data = ('\n'.join(output) + '\n').encode('ascii')
    check = {'status': 'comparison_only', 'native_settlement_verified': False, 'issues': [_LIMITATION],
             'year': details['year'], 'rows': details['rows'], 'csv_sha256': details['source_sha256'],
             'schedule_sha256': hashlib.sha256(data).hexdigest(), 'annual': annual,
             'monthly': monthly,
             'terms': {key: value for key, value in terms.items() if key != 'source'},
             'source_reference_sha256': hashlib.sha256(terms['source'].encode()).hexdigest()}
    if tariff:
        check['terms']['tariff'] = tariff
        digest = hashlib.sha256(json.dumps(tariff, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        kinds = sorted({row['tariff_basis'] for row in monthly.values()})
        check.update(currency=tariff['currency'], account=tariff['account'], tariff_basis='+'.join(kinds),
                     tariff_sha256=digest, rounding=dict(_ROUNDING, billing=_BILLING))
    return data, check


def audit_settlement(csv_path, year, terms, expected_hash=None):
    try:
        if not csv_path or type(year) is not int:
            raise ValueError('Missing native CSV or settlement year')
        with Path(csv_path).open('rb') as stream:
            (_, _, hourly, details), digest = aggregate_stream(stream, year, {}, {})
        if expected_hash is not None and digest != expected_hash:
            raise ValueError('Changed native CSV')
        return settlement_schedule(hourly, dict(details, year=year, source_sha256=digest), terms)[1]
    except (OSError, ValueError, ArithmeticError, csv.Error):
        return _unverified('Verify the owner terms and complete signed EOutInv and E_Grid from this run.', issue=True)


def handover_settlement(result, spec, hourly, bound):
    terms = result.get('owner_settlement')
    recorded = result.get('owner_settlement_check')
    tariff, hashes = _PRICING.get() or _delivery_tariff(result, spec)
    if not tariff and terms is None and recorded is None and spec.get('owner_settlement') is None:
        return None
    data, details = hourly
    request = spec.get('owner_settlement', terms)
    reason = 'Reconcile the owner clause, recorded comparison and run-bound hourly AC schedule.'
    try:
        if (not bound or data is None or not terms or not recorded or not request
                or dict(request, tariff=tariff) != dict(terms, tariff=tariff)
                or result.get('native_consumption_verified') is not True):
            raise ValueError(reason)
        schedule, check = settlement_schedule(data, details, terms)
        if check != recorded:
            raise ValueError(reason)
        if tariff:
            if 'tariff' not in terms:
                schedule, check = settlement_schedule(data, details, dict(terms, tariff=tariff))
            check['tariff_source_sha256'] = hashes
    except (ValueError, ArithmeticError) as exc:
        if tariff:
            raise ValueError(f'Cannot deliver contractual pricing. {reason}') from exc
        return None, _unverified(reason)
    return schedule, {'source_csv': details['source_csv'], 'source_sha256': details['source_sha256'],
                      'rounding': dict(_ROUNDING), **check}


def contractual_manifest(check, members):
    tariff, hashes = _PRICING.get() or (None, {})
    if tariff and (not check or not check.get('tariff_sha256') or check['terms']['tariff'] != tariff
                   or check.get('tariff_source_sha256') != hashes):
        raise ValueError('Missing or conflicting contractual settlement in the delivery inventory.')
    if not check or not check.get('tariff_sha256'):
        return {'contractual_complete': False, 'priced_artifacts': []}
    expected = {'owner_settlement': check['schedule_sha256']}
    expected.update((role, hashlib.sha256(data).hexdigest()) for role, data in settlement_periods(check))
    artifacts = []
    for role, digest in expected.items():
        path = f'engineering/{role}.csv'
        if members.get(path) != digest:
            raise ValueError(f'Missing or changed priced settlement member: {path}')
        artifacts.append(dict(role=role, relative=path, sha256=digest))
    fields = {key: check[key] for key in ('currency', 'tariff_basis', 'tariff_sha256', 'tariff_source_sha256', 'account')}
    return dict(fields, contractual_complete=True, priced_artifacts=artifacts)


def replay_settlement(run, path):
    year = run.get('simulated_year') or run['year']
    with path.open('rb') as stream:
        (_, _, hourly, details), digest = aggregate_stream(stream, year, {}, {})
    details.update(year=year, source_csv='Results/' + path.name, source_sha256=digest)
    bound = digest == run['result_files']['csv']
    schedule, check = handover_settlement(run, run.get('parameters') or {}, (hourly, details), bound)
    documents = {'engineering/owner_settlement.csv': schedule}
    documents.update({f'engineering/{role}.csv': data for role, data in settlement_periods(check)})
    return documents, check


def settlement_periods(check):
    """Export the reconciled run totals, not sums of rounded engineering AC values."""
    year = check['year']
    monthly = [(f'{year}-{month:02d}', check['monthly'][str(month)]) for month in range(1, 13)]
    for period, rows in (('monthly', monthly), ('annual', [(str(year), check['annual'])])):
        columns = _COLUMNS
        if check.get('tariff_sha256'):
            columns += _PRICE_COLUMNS + ('credit',) if period == 'monthly' else ('currency', 'credit_unrounded', 'credit')
        header = 'period,' + ','.join(columns) + '\n'
        body = ''.join(label + ',' + ','.join(str(values[key]) for key in columns) + '\n' for label, values in rows)
        yield 'owner_settlement_' + period, (header + body).encode('ascii')
