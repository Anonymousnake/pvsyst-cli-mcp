"""Extract energy prices, not demand charges, bills or settlement estimates."""

import re

from ..domain import require
from .tokens import NUMBER, scaled


PRICE_UNIT = re.compile(r'(currency|[A-Z]{3}|[$€£¢]|cents?)/(Wh|kWh|MWh)')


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
