"""Extract energy prices, not demand charges, bills or settlement estimates."""

from collections import defaultdict
from decimal import Decimal
import re

from ..domain import require
from .tokens import NUMBER, Token, cited, scaled


PRICE_UNIT = re.compile(r'(currency|[A-Z]{3}|[$€£¢]|cents?)/(Wh|kWh|MWh)')


def settlement_terms(book, text):
    lines = [Token(line, f'line:{index}') for index, line in enumerate(text.splitlines(), 1)]
    contracts = [line for line in lines if line.value.startswith('Signed owner settlement contract ')]
    if len(contracts) != 1:
        return
    contract = contracts[0]
    accounts = re.findall(r'Exclusive account ([\w.-]+), effective (\d{4})-01-01, full calendar year\.', contract.value)
    if len(accounts) != 1:
        book.issue(contract, 'missing_or_ambiguous_settlement_scope')
        return
    account, period = accounts[0]
    column = f'account={account}|period={period}'
    for line in lines:
        for field, value, clause in _instructions(line.value):
            book.add(cited(line.part(clause), contract), field, value, 'declared', 'commercial', book.project, column)


def _instructions(text):
    boundaries = {'inverter output (EOutInv)': 'EOutInv', 'grid injection (E_Grid)': 'E_Grid'}
    for description, channel in boundaries.items():
        clause = f'Settlement boundary: {description}. Use {channel} only'
        if text.startswith(clause):
            yield 'settlement_boundary', channel, clause
    terms = {'Service and losses are already included; deduct nothing.': 'included',
             'Service is external to the native model; deduct once each hour.': 'deduct_external_service'}
    for clause, value in terms.items():
        if clause in text:
            yield 'settlement_deduction', value, clause


def tariff(raw, units, heading, period):
    match = NUMBER.fullmatch(raw)
    require(match, 'invalid_tariff')
    number, suffix = match.groups()
    supplied = {unit for unit in (*units, suffix) if unit}
    require(supplied, 'missing_unit')
    require(len(supplied) == 1, 'incompatible_units')
    unit = PRICE_UNIT.fullmatch(supplied.pop())
    require(unit, 'incompatible_units: provide price per energy')
    currency, energy = unit.groups()
    cents = currency in ('cent', 'cents', '¢')
    exponent = {'Wh': 3, 'kWh': 0, 'MWh': -3}[energy] - (2 if cents else 0)
    channel = re.sub(r'\b(?:tariff|rate|price|energy)\b', '', heading).strip()
    denomination = 'currency' if cents else currency
    column = ':'.join(part for part in ('tariff', channel, period, denomination) if part)
    return scaled(number, f'1e{exponent}'), column


def _decimal(token):
    require(len(token.value) <= 64 and re.fullmatch(r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', token.value),
            'invalid_band_number')
    return Decimal(token.value)


def _period(row):
    month = row['month'].value
    require(re.fullmatch(r'[0-9]{1,2}', month) and 1 <= int(month) <= 12, 'invalid_band_month')
    if 'start hour' in row:
        start, end = row['start hour'].value, row['end hour'].value
        require(re.fullmatch(r'[0-9]{1,2}', start) and re.fullmatch(r'[0-9]{1,2}', end), 'invalid_band_window')
        require(0 <= int(start) < int(end) <= 24, 'invalid_band_window')
        return int(month), (int(start), int(end)), f'h{int(start)}-{int(end)}'
    ceiling = row['up to kwh']
    if not ceiling.value:
        return int(month), None, 'tier:unlimited'
    limit = _decimal(ceiling)
    require(limit > 0, 'invalid_band_tiers')
    text = format(limit, 'f')
    return int(month), limit, 'tier:' + (text.rstrip('0').rstrip('.') if '.' in text else text)


def _terms(row):
    site = row['site id'].value if 'site id' in row else ''
    require('site id' not in row or site, 'missing_band_site')
    currency = row['currency'].value
    require(re.fullmatch(r'[A-Z]{3}', currency), 'invalid_currency')
    if 'loss fraction' not in row:
        return site, currency
    loss, service, reference = (_decimal(row[name]) for name in ('loss fraction', 'service kw', 'reference kw'))
    require(loss < 1 and reference > 0, 'invalid_band_terms')
    return site, currency, loss, service, reference


def _coverage(book, header, periods, windows):
    if set(periods) != set(range(1, 13)):
        book.issue(header, 'incomplete_band_year')
    for month, bands in periods.items():
        if windows:
            cursor = 0
            for start, end in sorted(bands):
                if start != cursor:
                    break
                cursor = end
            else:
                if cursor == 24:
                    continue
            book.issue(header, f'incomplete_band_day: month {month}')
        elif bands[-1] is not None or None in bands[:-1] or bands[:-1] != sorted(set(bands[:-1])):
            book.issue(header, f'invalid_band_tiers: month {month}')


def commercial(book, rows):
    headers = rows[0]
    names = tuple(token.key for token in headers)
    require(len(set(names)) == len(names) and all(names), 'ambiguous_headers')
    require({'month', 'price per kwh', 'currency'} <= set(names), 'missing_band_columns')
    axes = set(names) & {'start hour', 'end hour', 'up to kwh'}
    require(axes in ({'start hour', 'end hour'}, {'up to kwh'}), 'ambiguous_band_axis')
    terms = {'loss fraction', 'service kw', 'reference kw'}
    require(not terms.intersection(names) or terms.issubset(names), 'incomplete_band_terms')
    periods = defaultdict(list)
    metadata = set()
    candidates = []
    for cells in rows[1:]:
        try:
            require(len(cells) == len(headers), 'incomplete_row')
            row = {name: cited(value, head) for name, value, head in zip(names, cells, headers)}
            month, band, label = _period(row)
            current = _terms(row)
            value = row['price per kwh']
            price, column = tariff(value.value, (f'{current[1]}/kWh',), 'tariff', f'm{month}:{label}')
            metadata.add(current)
            proof = cited(value, *(token for name, token in row.items() if name != 'price per kwh'))
            if band is None:
                proof = cited(proof, headers[names.index('up to kwh')])
            candidates.append((proof, price, column))
            periods[month].append(band)
        except ValueError as error:
            book.issue(cells[0], str(error))
    _coverage(book, headers[names.index('month')], periods, 'start hour' in axes)
    require(len(metadata) <= 1, 'inconsistent_band_terms')
    for proof, price, column in candidates:
        book.add(proof, 'tariff', price, 'declared', 'commercial', book.project, column)
