"""Review explicit engineering notes without turning them into simulation overrides."""
from __future__ import annotations

from collections import defaultdict
import re

from pvsyst_auto.workflows.design_facts import _MAX_FACTS, _add_fact, _conflict, _get, _issue, _key, _question
from pvsyst_auto.workflows._ground_register import review_ground
from pvsyst_auto.workflows._roof_register import review_roof
from pvsyst_auto.workflows._source_constraints import assess_constraints


_DECIMAL = r'\d{1,5}(?:\.\d{1,8})?'
_HEAT_UNIT = r'W\s*/\s*(?:\(m[2²]\s*K\)|m[2²]\s*/\s*K\b)'
_HEAT = re.compile(
    rf'\b(?:heat (?:transfer|rejection|removal|loss)|thermal loss)(?: coefficient)?'
    rf'(?: from cell to\s+air)?\s*(?::\s*(?:(?:base|still-air term)\s+)?)?'
    rf'(?:(?P<uc>{_DECIMAL})\s*{_HEAT_UNIT}|,\s*{_HEAT_UNIT}\s+(?P<table>{_DECIMAL})(?![\d.]))', re.I)
_WIND = re.compile(
    rf'\s*(?:(?:(?:still air|constant)\s+)?plus|;\s*add|[,;]\s*wind term)\s+'
    rf'(?P<wind>{_DECIMAL})\s*{_HEAT_UNIT}\s+per\s+m/s\s+(?:of\s+)?(?:supplied\s+)?wind\b', re.I)
_ZERO = re.compile(r'\s*(?:constant\s*)?(?:[,;]\s*|with\s+)(?:(?:zero|no) wind term|wind (?:term|coefficient) (?:zero|0(?:\.0+)?))(?=[.,;\s]|$)(?!\.\d)', re.I)
_SOILING = re.compile(
    rf'\b(?:uniform (?:optical )?soiling|surface soiling|all-month soiling(?:, optical)?|dust allowance)\s+(?P<pct>{_DECIMAL})\s*%', re.I)
_TILT = re.compile(
    rf'\b(?:module slope\s+|(?:fixed(?: inclination| at)?|rising north at|face true south at)\s+)'
    rf'(?P<tilt>{_DECIMAL})\s*deg(?:rees)?\s+(?:up from|above|from)\s+horizontal\b', re.I)
_YEAR = re.compile(r'\b(?:hourly |gridded )?weather,\s*calendar year (19\d\d|20\d\d)\b', re.I)
_CLOCK = re.compile(r'\b(?:local |fixed )?standard time,?\s+(?:fixed at )?UTC([+-])(\d\d?):([0-5]\d)\b', re.I)
_WIND_COLUMN = re.compile(r'(?im)^\s*([a-z][a-z0-9_]{0,40}):\s*wind speed(?: at \d+ m)?,\s*(m/s)(?=[.\s]|$)')
_EXCLUDED = re.compile(r'\b(?:not|do not use|ignore|example|illustration|superseded|obsolete|sensitivity|alternative|proposed change|discard)\b', re.I)


def _statements(text):
    for match in re.finditer(r'\S.*?(?:[.!?](?=\s|$)|\n[ \t]*\n|\Z)', text, re.S):
        statement = match.group()
        if len(statement) <= 2000 and not _EXCLUDED.search(statement):
            yield match.start(), statement


def _readings(text, report):
    for match in _HEAT.finditer(text):
        value = match['uc'] or match['table']
        if 0 < float(value) <= 100:
            yield 'losses.UFactor', float(value), 'W/(m² K)', match.start(), match.end()
        else:
            _issue(report, 'losses.UFactor', 'Check the stated heat transfer coefficient and units.')
        wind = _WIND.match(text, match.end())
        zero = _ZERO.match(text, match.end())
        if wind and float(wind['wind']) <= 50:
            yield 'losses.wind_factor', float(wind['wind']), 'W/(m² K)/(m/s)', match.start(), wind.end()
        elif zero:
            yield 'losses.wind_factor', 0.0, 'W/(m² K)/(m/s)', match.start(), zero.end()
        elif re.match(r'\s*(?:(?:still air|constant)\s+)?(?:plus\b|;\s*add\b|[,;]\s*(?:constant,\s*)?wind\b)', text[match.end():], re.I):
            _issue(report, 'losses.wind_factor', 'Confirm the wind coefficient in W/(m² K) per m/s or state a zero wind term.')
    for match in _SOILING.finditer(text):
        if float(match['pct']) <= 100:
            yield 'losses.soiling', float(match['pct']), '%', match.start(), match.end()
    for match in _TILT.finditer(text):
        if float(match['tilt']) <= 90:
            yield 'tilt', float(match['tilt']), '°', match.start(), match.end()
    for match in _YEAR.finditer(text):
        yield 'year', int(match[1]), '', match.start(), match.end()
    for match in _CLOCK.finditer(text):
        minutes = (int(match[2]) * 60 + int(match[3])) * (-1 if match[1] == '-' else 1)
        if -720 <= minutes <= 840:
            yield 'weather.utc_offset_minutes', minutes, 'min', match.start(), match.end()
    for match in _WIND_COLUMN.finditer(text):
        yield 'weather.wind_unit', match[2], '', match.start(), match.end()


def _declared(spec, field):
    value = _get(spec, field)
    if value is None and field.startswith('losses.'):
        alias = {'losses.UFactor': 'u_factor', 'losses.wind_factor': 'wind_factor', 'losses.soiling': 'soiling_pct'}[field]
        value = (spec.get('loss_model') or {}).get(alias)
    return value


def _review_constraints(documents, report):
    checks = assess_constraints(documents)
    if not checks:
        return
    report['review_required'] = True
    report['constraint_checks'] = checks
    for check in checks:
        field = check['field']
        if len(report['facts']) + len(check['evidence']) + 1 > _MAX_FACTS:
            _issue(report, field, 'Too many evidence lines. Narrow the source set before using this assessment.')
            continue
        citations = []
        for item in check['evidence']:
            citations.append(_add_fact(report, field + '.clause', item['quote'], status=item['kind'] or 'design',
                                       source={**item, 'text': item['quote']}, raw=item['quote']))
        decision = _add_fact(report, field, check['status'], status='derived',
                             depends=[item['id'] for item in citations])
        check['fact'] = decision['id']
        if check['status'] == 'compliant':
            continue
        message = check['message'] + ' ' + check['action']
        if check['status'] == 'blocked':
            _conflict(report, field, citations, message)
        else:
            _issue(report, field, message)
        report['conflict_impacts'].append({'field': field, 'rule': field, 'summary': check['message'],
                                           'resolution': check['action'], 'impact_scenarios': []})


def review_basis(documents, config, spec, report):
    """Keep note evidence separate from resolved values until an actual design matches it."""
    grouped = defaultdict(list)
    group = config.get('group') or report['selection'].get('group')
    relevant = [(source, block) for source, block in documents if not group or not source.entry.get('group')
                or _key(source.entry['group']) == _key(group)]
    _review_constraints(relevant, report)
    review_ground(relevant, config, spec, report)
    review_roof(relevant, config, spec, report)
    for source, block in documents:
        entry = source.entry
        if source.format not in ('text', 'txt') or entry.get('kind') in ('meter', 'tariff', 'datasheet'):
            continue
        if entry.get('group') and _key(entry['group']) != _key(group or ''):
            continue
        for offset, statement in _statements(block.text):
            for field, value, unit, start, end in _readings(statement, report):
                if len(report['facts']) >= _MAX_FACTS:
                    _issue(report, 'design_sources', 'Evidence exceeds the 1,000-fact limit; narrow the source set')
                    report['review_required'] = True
                    return
                quote = statement[start:end]
                line = block.text.count('\n', 0, offset + start) + 1
                evidence = {'source_id': entry['id'], 'sha256': source.sha256, 'kind': entry['kind'],
                            'line': line, 'end_line': line + quote.count('\n'), 'text': quote, **source.metadata()}
                grouped[field].append(_add_fact(
                    report, field, value, status=entry['kind'], raw=quote, canonical_unit=unit, source=evidence,
                    scope={'group': entry['group']} if entry.get('group') else None))
    for field, facts in grouped.items():
        value = facts[0]['value']
        prior = report['resolved'].get(field)
        compared = [item for item in report['facts'] if item['id'] == prior] + facts
        if any(item['value'] != value for item in compared):
            _conflict(report, field, compared, 'Engineering notes disagree. Confirm the governing revision and value.')
            continue
        specified = _declared(spec, field)
        if specified is None:
            state = 'needs_confirmation'
            if field in ('tilt', 'year') or field.startswith('losses.'):
                message = 'Confirm the documented value before simulation; it has not been applied automatically.'
                (_question if config.get('inspect_only') else _issue)(report, field, message)
        elif specified == value or (isinstance(specified, list) and specified == [value] * 12):
            state = 'matches_request'
        else:
            state = 'conflict'
            _conflict(report, field, facts, 'The requested value differs from the documented design basis. Resolve before use.')
        report.setdefault('source_basis', {})[field] = {
            'value': value, 'unit': facts[0]['unit'], 'facts': [fact['id'] for fact in facts], 'status': state,
        }
    if grouped:
        report['review_required'] = True
