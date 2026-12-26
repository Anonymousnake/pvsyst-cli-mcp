"""Locate effective acceptance and payment clauses, not merely equipment or meter mentions."""
from __future__ import annotations

from datetime import date
import re

from ._design_facts_extract import _Record, _TAG, _key
from ._equipment_text import superseded


_MONTHS = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
_INSTANT = re.compile(
    r'\b(?:(\d{4})-(\d\d)-(\d\d)|(\d{1,2}) ([a-z]{3,9}) (\d{4}))'
    r'(?:T|,?\s+(?:at\s+)?)([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(Z|[+-]\d\d:\d\d| UTC)?\b', re.I)
_ADDRESS = re.compile(rf'\b({_TAG})[\s/,]+MPPT\s*#?\s*(\d{{1,3}})[\s/,]+(?:socket|port|terminal)\s*#?\s*([a-z0-9]+)\b', re.I)
_STATE = re.compile(r'\b(not (?:live|connected|energi[sz]ed)|de[- ]?energi[sz]ed|disconnected|capped|isolated|'
                    r'live|connected|energi[sz]ed)\b', re.I)
_ALL_LIVE = re.compile(r'\ball (?:\d+ )?(?:registered |scheduled |installed )?(?:sockets|strings|circuits|modules)'
                       r'(?: in (?:the )?(?:register|schedule))? (?:are |were |remain )?(?:occupied and )?(?:live|energi[sz]ed|connected)\b', re.I)
_ENERGIZED = re.compile(r'\b(?:(\d{1,8}) (?:modules (?:are |were )?energi[sz]ed|energi[sz]ed modules)|'
                        r'energi[sz]ed module(?:s| count)\s*[:=]\s*(\d{1,8}))\b', re.I)
_ACCOUNT = re.compile(r'\baccount(?: (?:id|number|no\.?))?(?:\s*[:=#]\s*|\s+)([\w-]+(?:\.[\w-]+)*)', re.I)
_PERIOD = re.compile(r'(?:\b(?:valid|effective|throughout|during|year|period|term|for|in)\b\s*[:=]?\s*|/\s*)'
                     r'((?:19|20)\d{2}(?:-\d\d(?:-\d\d)?|[ -]Q[1-4])?(?:\s*(?:to|through|–)\s*\d{4}(?:-\d\d(?:-\d\d)?)?)?)\b', re.I)
_PAYABLE = re.compile(r'\b(?:payable export|paid export|export payable|settlement boundary|pay(?:ment)? (?:is )?(?:on|for))'
                      r'\s*(?:is|=|:)?\s*([^.;\n]{1,220})', re.I)
_GROSS = re.compile(r'\b(?:gross|upstream|before (?:the )?(?:service|load|fee|deduction)|positive part of G)\b|max\s*\(\s*G\s*,\s*0\s*\)', re.I)
_NET = re.compile(r'\b(?:net|downstream|after (?:the )?(?:service|load|fee|deduction))\b|max\s*\(\s*(?:N|G\s*[-−]\s*D\s*[-−]\s*L)\s*,\s*0\s*\)', re.I)
_INACTIVE = re.compile(r'\b(?:draft|non[- ]binding|unsigned|not binding|obsolete|withdrawn|superseded by|for illustration only)\b', re.I)
_PRECEDENCE = re.compile(r'\b(?:supersedes|overrides|takes precedence over|prevails over)\b', re.I)


def _instant(match):
    year, month, day, day_text, month_text, year_text, hour, minute, second, zone = match.groups()
    try:
        if day_text:
            month = _MONTHS.index(month_text[:3].lower()) + 1
            year, day = year_text, day_text
        stamp = date(int(year), int(month), int(day))
    except ValueError:
        return None
    return f'{stamp} {int(hour):02}:{minute}:{second or "00"}{zone or ""}'


def _states(text):
    for address in _ADDRESS.finditer(text):
        clause = re.split(r'[.;]', text[address.end():address.end() + 120], maxsplit=1)[0]
        state = _STATE.search(clause)
        if state:
            inverter, mppt, socket = address.groups()
            scope = {'inverter_id': inverter, 'mppt': str(int(mppt)), 'socket': socket.upper()}
            if length := re.search(r'\b(\d{1,3})[- ]modules?\b', clause, re.I):
                scope['modules_per_string'] = int(length[1])
            live = state[0].lower() in {'connected', 'live', 'energized', 'energised'}
            yield 'energized' if live else 'disconnected', scope
    if _ALL_LIVE.search(text):
        yield 'energized', {'coverage': 'all'}
    elif match := _ENERGIZED.search(text):
        yield 'energized', {'energized_modules': int(match[1] or match[2])}


def term_records(source, block, retired):
    entry = source.entry
    if (source.format not in {'txt', 'text', 'md'} or entry.get('kind') not in {
            'design', 'single_line', 'schedule', 'layout', 'grid_approval', 'tariff'} or superseded(entry)
            or _INACTIVE.search(entry.get('revision', ''))):
        return
    lines = [(number, text.strip()) for number, text in enumerate(block.text.splitlines(), 1) if number not in retired]
    active = '\n'.join(text for _, text in lines)
    if _INACTIVE.search(active) or any(not re.search(r'\b(?:neither|does not)\b[^.\n]{0,50}$', active[max(0, match.start() - 60):match.start()], re.I)
                                       for match in _PRECEDENCE.finditer(active)):
        return
    instant = account = period = None
    project = _key(lines[0][1].split('|')[0]) if lines and lines[0][1].count('|') == 2 and ' / ' in lines[0][1] else None
    group = entry.get('group')
    for number, text in lines:
        for statement in re.split(r'(?<=[.;])\s+', text):
            if match := _INSTANT.search(statement):
                instant = _instant(match)
            if instant:
                for value, scope in _states(statement):
                    scope.update(instant=instant, project=project)
                    yield _Record('wiring_status', value, block, number, group, None, original=statement,
                                  quantity_scope=tuple(scope.items()))
        if match := _ACCOUNT.search(text):
            if _key(match[1]) not in {'and', 'values', 'is', 'boundary', 'for'}:
                account = match[1]
        if match := _PERIOD.search(text):
            period = _key(match[1])
        if not account or not period:
            continue
        for match in _PAYABLE.finditer(text):
            clause = match[1]
            gross, net = bool(_GROSS.search(clause)), bool(_NET.search(clause))
            if gross == net or re.search(r'\b(?:not|either|optional|or)\b', clause, re.I):
                continue
            yield _Record('settlement_boundary', 'gross upstream' if gross else 'net downstream', block, number,
                          group, None, original=text, quantity_scope=(('account', account), ('period', period)))
