"""Source-local tokens, strict measurements and cited candidate construction."""

from dataclasses import dataclass
from decimal import Context, Decimal, DecimalException, localcontext
import math
import re

from ..domain import CandidateFact, ExtractionBatch, FIELD_SPECS, Source, fingerprint, require


@dataclass(frozen=True, slots=True)
class Token:
    text: str
    locator: str
    x: float = 0

    @property
    def value(self):
        return self.text.strip()

    @property
    def key(self):
        return key(self.text)

    def part(self, text):
        return Token(text, self.locator, self.x)

    def span(self, start: int, end: int):
        """Locate a substring within a single text line, preserving composite citations."""
        text = self.text[start:end]
        match = re.fullmatch(r'(line:\d+:char:)(\d+)', self.locator)
        if not match:
            return self.part(text)
        return Token(text, f'{match[1]}{int(match[2]) + start}', self.x)


def key(text):
    return text.strip().casefold()


def cited(token, *bases):
    parts = [token.locator]
    for basis in bases:
        if basis is not None and basis.value:
            parts.append(f'{basis.locator}={basis.value}')
    return Token(token.text, ' | '.join(parts), token.x)


class Evidence:
    def __init__(self, source, scope):
        require(type(source) is Source, 'expected source')
        require(type(scope) is str and scope.strip() == scope and scope, 'missing project scope')
        self.identity = fingerprint('intake.source', source, scope)
        self.source = source
        self.project = scope
        self.facts = []
        self.diagnostics = []

    def issue(self, token, code):
        self.diagnostics.append(f'{code} at {token.locator}')

    def add(self, token, field, normalized, condition, scope, subject, column=None):
        spec = FIELD_SPECS[field]
        values = (token.locator, self.source.source_id, self.source.revision, field, token.text,
                  normalized, spec.unit, column or field, condition, subject, scope)
        identity = fingerprint('intake.fact', self.identity, values)
        self.facts.append(CandidateFact(identity, *values))

    def batch(self):
        if not self.facts and not self.diagnostics:
            self.diagnostics.append('no_recognized_fields: provide labelled evidence')
        return ExtractionBatch((self.source,), tuple(self.facts), tuple(self.diagnostics))


DECIMAL = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
NUMBER = re.compile(rf'({DECIMAL.pattern})\s*([^\s]*)')
SCALES = {
    'm': {'mm': '0.001', 'cm': '0.01', 'm': '1'},
    'W': {'W': '1', 'Wp': '1', 'kW': '1000', 'kWp': '1000', 'MW': '1000000'},
    'kW': {'W': '0.001', 'kW': '1', 'MW': '1000'},
    'V': {'V': '1', 'mV': '0.001', 'kV': '1000'},
    'A': {'A': '1', 'mA': '0.001', 'kA': '1000'},
}


def measurement(field, raw, units):
    spec = FIELD_SPECS[field]
    if spec.value_type == 'text':
        require(not units or set(units) == {'id'}, 'incompatible_units')
        return raw
    match = NUMBER.fullmatch(raw)
    require(match, 'invalid_number')
    number, suffix = match.groups()
    supplied = {unit for unit in (*units, suffix) if unit}
    if spec.value_type == 'count':
        require(supplied <= {'count', 'pcs', 'modules', 'frames'}, 'incompatible_units')
        require(number.isdecimal(), 'invalid_count')
        return int(number)
    require(supplied, 'missing_unit')
    factors = {SCALES[spec.unit].get(unit) for unit in supplied}
    require(None not in factors and len(factors) == 1, 'incompatible_units')
    return scaled(number, factors.pop())


def scaled(number: str, factor: str) -> float:
    """Multiply two finite decimal literals exactly before the single float conversion."""
    for literal in (number, factor):
        require(type(literal) is str and len(literal) <= 64 and DECIMAL.fullmatch(literal), 'invalid_number')
    try:
        with localcontext(Context(prec=128)):
            value, multiplier = Decimal(number), Decimal(factor)
            require(all(-324 <= item.adjusted() <= 314 for item in (value, multiplier)), 'number_out_of_range')
            product = value * multiplier
            result = float(product)
    except DecimalException as error:
        raise ValueError('invalid_number') from error
    require(math.isfinite(result) and (result or not product), 'number_out_of_range')
    return result
