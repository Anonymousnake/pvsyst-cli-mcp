"""Bind field semantics to explicit model, condition and subject axes."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
import re

from ..domain import FIELD_SPECS, require
from .commercial import PRICE_UNIT, tariff
from .tokens import NUMBER, Token, cited, key, measurement, scaled


@dataclass(frozen=True, slots=True)
class Axes:
    model: Token | None = None
    condition: Token | None = None
    role: str = ''
    plane: Token | None = None
    string: Token | None = None
    tracker: Token | None = None
    unit: Token | None = None
    period: Token | None = None
    scope: Token | None = None
    applicability: Token | None = None
    state: str = ''


@dataclass(frozen=True, slots=True)
class Label:
    field: str
    name: str
    unit: str = ''
    condition: str = ''
    scope: str = ''


ALIASES = {key(name): spec.key for spec in FIELD_SPECS.values() for name in (spec.key, *spec.aliases)}
NAMES = (
    ('rated_power', 'maximum power|peak power|module power|nameplate|maximum power pmax|power at mpp|'
                    'nominal maximum power|front peak|front peak power|pnom'),
    ('operating_voltage', 'mpp voltage|voltage at maximum power|voltage at pmax|voltage at mpp|maximum power voltage'),
    ('operating_current', 'impp|mpp current|current at maximum power|current at pmax|current at mpp|maximum power current'),
    ('short_circuit_current', 'short circuit|short circuit current isc'),
    ('open_circuit_voltage', 'open circuit|open circuit voltage voc'),
    ('mppt_count', 'independent trackers|independent mppts|mppts|number of mppts|number of mppt trackers|'
                   'tracker count|mppt per inverter|independent mppts per inverter'),
    ('terminal_count', 'inputs|dc inputs|input terminals|ports|sockets|number of inputs|total terminals|'
                       'parallel strings|parallel inputs'),
    ('total_quantity', 'total module count|total number of modules|project total modules|modules total'),
    ('local_quantity', 'modules per plane|modules per mppt|modules per run|frames per run'),
    ('approved_capacity', 'approved ac capacity|permitted capacity|grid approved capacity|grid approval capacity'),
    ('export_limit', 'export cap|grid export limit|maximum export|approved export limit|grid injection limit'),
    ('equipment', 'module model|inverter model|pv module|module|inverter|module code|inverter code'),
    ('site', 'site id|site name'),
    ('geometry', 'plane geometry|boundary|polygon'),
    ('roof_section', 'section|section id|roof section id'),
    ('tariff', 'energy rate|energy price|energy tariff|rate|price|import rate|export rate|import tariff|'
               'export tariff|feed in tariff|purchase price|sale price'),
)
ALIASES.update((alias, field) for field, names in NAMES for alias in names.split('|'))
CONDITIONS = {
    'stc': 'STC', 'front stc': 'STC', 'stc front': 'STC', 'standard test conditions': 'STC',
    'front side stc': 'STC', 'stc front side': 'STC',
    'operating': 'operating', 'operation': 'operating', 'installed': 'installed',
    'declared': 'declared', 'approved': 'approved', 'study only': 'study_only',
}
TEST = re.compile(r'\b(?:stc|nmot|noct|ptc|bstc|bnpi|operating|rear|bifacial)\b', re.I)
UNIT = re.compile(r'(?:[kM]?Wp?|[mk]?[VA]|mm|cm|m|count|pcs|id|kVA|%|[a-z]+/[a-z]+)', re.I)
RATINGS = {'rated_power', 'operating_voltage', 'open_circuit_voltage', 'operating_current', 'short_circuit_current'}


def split_unit(text):
    match = re.search(r'[_\s(\[]([^_\s()\[\]]+)[)\]]?$', text)
    if match and match.start() and (UNIT.fullmatch(match[1]) or PRICE_UNIT.fullmatch(match[1])):
        unit = match[1]
        if unit in ('kw', 'kwp', 'wp', 'w', 'v', 'a'):
            unit = {'kw': 'kW', 'kwp': 'kWp', 'wp': 'Wp'}.get(unit, unit.upper())
        return text[:match.start()].strip(' (_['), unit
    return text, ''


def label(text):
    cleaned = text.strip().rstrip(':')
    status = {'installed modules': 'installed', 'required modules': 'declared'}.get(key(cleaned))
    if status:
        return Label('total_quantity', key(cleaned), condition=status)
    name, unit = split_unit(cleaned)
    if unit.casefold() == 'count' and (key(cleaned) in ALIASES or key(name) in ('module', 'inverter')):
        name, unit = cleaned, ''
    if key(cleaned) in ('export kw', 'approved kw'):
        name, unit = cleaned, 'kW'
    name = key(re.sub(r'[()\[\]]', ' ', name))
    if name == 'module stc power':
        name = 'stc module power'
    scope = ''
    if name.endswith((' per mppt', ' per tracker')) and name != 'modules per mppt':
        scope = 'mppt'
        name = re.sub(r'^(?:max\.?|maximum) ', '', name.rsplit(' per ', 1)[0])
        name = {'short circuit input current': 'short circuit current',
                'operating input current': 'operating current'}.get(name, name)
    condition = ''
    if name not in ALIASES:
        found = re.search(r'^(front stc|stc|installed|declared|operating) | (?:at |@ )?(stc|operating|installed)$', name)
        if found:
            condition = CONDITIONS[found[1] or found[2]]
            name = (name[:found.start()] + name[found.end():]).strip()
    field = ALIASES.get(name)
    if not field:
        return None
    if field == 'equipment':
        scope = 'inverter' if 'inverter' in name else 'module' if 'module' in name else ''
    return Label(field, name, unit, condition, scope)


def model_name(token):
    require(token and token.value, 'missing_model')
    require(not token.value.endswith(('-', '/', '+')), 'incomplete_model')
    require(token.key not in {'model', 'unit', 'value', 'notes', 'basis', 'all', 'both', 'n/a', 'unknown', 'tbd', 'null', 'none'},
            'ambiguous_model')
    require(not re.search(r'\b(?:or|and|except|excluding)\b', token.key), 'ambiguous_model')
    require(not TEST.search(token.value) and re.fullmatch(r'[\w.+/()-]+(?: [\w.+/()-]+)*', token.value),
            'ambiguous_model')
    require(any(char.isalpha() for char in token.value), 'ambiguous_model')
    return token.value


def context(item, axes):
    spec = FIELD_SPECS[item.field]
    explicit = None
    if axes.condition:
        explicit = CONDITIONS.get(axes.condition.key)
        require(explicit, 'unsupported_condition')
    require(not (item.condition and explicit and item.condition != explicit), 'ambiguous_condition')
    condition = item.condition or explicit
    if not condition and item.field in RATINGS:
        if item.field == 'operating_current' and item.scope == 'mppt' and item.name == 'operating current':
            return 'operating'
        raise ValueError('missing_condition')
    if not condition:
        condition = 'declared' if 'declared' in spec.conditions else spec.conditions[0]
    require(condition in spec.conditions, 'unsupported_condition')
    return condition


def local_subject(item, axes):
    if item.name in ('modules per string', 'modules per run', 'frames per run'):
        target, scope = axes.string, 'string'
    elif item.name == 'modules per mppt':
        target, scope = axes.tracker, 'mppt'
    elif item.name == 'modules per plane':
        target, scope = axes.plane, 'plane'
    else:
        targets = [(token, scope) for token, scope in ((axes.string, 'string'), (axes.plane, 'plane'),
                                                       (axes.tracker, 'mppt')) if token]
        require(len(targets) == 1, 'ambiguous_quantity_scope')
        target, scope = targets[0]
    require(target and target.value, 'missing_quantity_scope')
    return scope, target


def explicit_axes(axes):
    if not axes.scope or not axes.applicability:
        return axes
    targets = {'string': 'string', 'plane': 'plane', 'mppt': 'tracker'}
    attribute = targets.get(axes.scope.key)
    if attribute and not getattr(axes, attribute):
        return replace(axes, **{attribute: axes.applicability})
    return axes


def subject(book, item, value, axes):
    spec = FIELD_SPECS[item.field]
    if item.field == 'equipment':
        role = item.scope or axes.role
        require(role in spec.scopes and (not axes.role or role == axes.role), 'ambiguous_equipment_role')
        return role, model_name(value), None
    if item.field == 'local_quantity':
        scope, target = local_subject(item, axes)
        return scope, target.value, target
    if spec.scopes == ('plane',):
        require(axes.plane and axes.plane.value, 'missing_plane')
        return 'plane', axes.plane.value, axes.plane
    if spec.authority == 'manufacturer':
        scope = item.scope or (axes.scope.key if axes.scope else spec.scopes[0])
        role = 'module' if scope == 'module' else 'inverter'
        require(not axes.role or role == axes.role, 'wrong_equipment_role')
        require(scope in spec.scopes, 'wrong_field_scope')
        return scope, model_name(axes.model), axes.model
    return spec.scopes[0], book.project, None


def observe(book, heading, value, axes=Axes()):
    item = label(heading.value)
    if not item:
        book.issue(heading, 'unknown_field')
        return
    try:
        require(value.value, 'missing_value')
        local = explicit_axes(axes)
        scope, target, basis = subject(book, item, value, local)
        require(not local.scope or local.scope.key == scope, 'wrong_field_scope')
        require(not local.applicability or local.applicability.value == target, 'wrong_applicability')
        condition = context(item, local)
        units = tuple(unit for unit in (item.unit, local.unit.value if local.unit else '') if unit)
        column = target if FIELD_SPECS[item.field].authority == 'manufacturer' else item.field
        if item.field == 'tariff':
            period = local.period.value if local.period else ''
            normalized, column = tariff(value.value, units, item.name, period)
        else:
            normalized = _rating_value(item.field, value.value, units)
        token = cited(value, heading, basis, local.condition, local.unit, local.period, local.scope,
                      local.applicability)
        book.add(token, item.field, normalized, condition, scope, target, column)
    except ValueError as error:
        book.issue(value, str(error))


CERTIFICATE = re.compile(
    r"(?:(?:signed|issued|certified|final|draft|unsigned|revoked|expired) )*"
    r"(?:(?:manufacturer(?:'s|’s)?|oem|supplier|technical|electrical|equipment|pv|module|inverter|component|"
    r"product|supply|test|compliance|ratings?|limits?|safety|performance|operating|input|dc|stc) )+"
    r"(?:certificate|certification|declaration of ratings|certified limits|data sheet|datasheet)"
    r"(?: (?:for (?:(?:module|inverter) )?(?:model )?|(?:[–—-] )?model )([\w.+/()-]+))?", re.I)
UNCERTAINTY = re.compile(
    r"(?:(?:signed|issued|certified|final|draft|unsigned|revoked|expired|independent) )*"
    r"(?:(?:tie|decision|comparison|measurement|study) )?(?:uncertainty|tolerance) "
    r"(?:certificate|statement|record|note|notice|report|declaration)"
    r"(?:(?:(?: (?:for )?project\s*[:=]?\s+)|(?:\s*[–—|·•,/-]\s*(?:project\s*[:=]?\s+)?))([\w.-]+)"
    r"|\s*\[([\w.-]+)\]|\s*\(([\w.-]+)\))?", re.I)
UNCERTAINTY_BASIS = {'basis', 'rationale', 'basis of uncertainty', 'basis for uncertainty', 'uncertainty basis',
                     'uncertainty rationale', 'tolerance basis', 'tolerance rationale', 'decision basis'}
TOLERANCES = {f'{kind} {qualifier}{label}': kind + '_tolerance'
              for kind in ('relative', 'absolute') for qualifier in ('', 'tie ', 'decision ')
              for label in ('tolerance', 'uncertainty', 'threshold', 'band')}
BARE_TOLERANCES = {prefix + label for prefix in ('', 'tie ', 'decision ') for label in ('uncertainty', 'tolerance')}
PERCENT_TOLERANCES = {name + suffix for name in BARE_TOLERANCES for suffix in (' pct', ' percent', ' percentage')}
TOLERANCES.update(dict.fromkeys(BARE_TOLERANCES))
TOLERANCES.update(dict.fromkeys(PERCENT_TOLERANCES, 'relative_tolerance'))
UNSPECIFIED = re.compile(r'(?:n/?a|none|null|unknown|unspecified|tbd|not (?:provided|available|applicable|signed|specified)|'
                         r'to be (?:confirmed|determined|signed)|missing|pending|no(?: uncertainty)? basis|unavailable|'
                         r'unsigned|yes|no|true|false|signed|draft|anonymous)', re.I)
CERT_MODELS = {'model': '', 'model number': '', 'model id': '', 'product model': '', 'component model': '',
               'module': 'module', 'module model': 'module', 'pv module': 'module', 'pv module model': 'module',
               'panel model': 'module', 'inverter': 'inverter', 'inverter model': 'inverter', 'pv inverter model': 'inverter'}
CERT_CONDITIONS = {'condition', 'conditions', 'test conditions', 'test condition', 'rating basis', 'test basis',
                   'test point', 'rating condition', 'operating point', 'operating conditions'}
CERT_PROJECT = {'project', 'project id', 'project scope', 'scope', 'project reference', 'project code'}
CERT_REVISION = {'revision', 'rev', 'document revision'}
ISSUE_DATES = {'date', 'issued', 'issued on', 'issue date', 'date issued'}
SIGNATURE_DATES = {'signed on', 'signature date'}
CERT_DATES = ISSUE_DATES | SIGNATURE_DATES | {'test date'}
ATTESTATIONS = {'signed by', 'custodian', 'certified by', 'verified by'}
CERT_PROOF = CERT_PROJECT | CERT_REVISION | CERT_DATES | ATTESTATIONS | {
    'document id', 'certificate number', 'certificate id', 'certificate reference', 'manufacturer', 'issuer',
    'issued by', 'signature', 'prepared by', 'status', 'certificate status', 'signatory', 'issuer role'}
WINDOWS = {
    **dict.fromkeys(('mppt voltage range', 'mppt voltage window', 'mppt operating voltage range', 'mppt window',
                     'mppt operating window', 'mppt operating voltage window', 'tracking voltage window',
                     'mppt range', 'tracking voltage range'), ('mppt_min_voltage', 'mppt_max_voltage')),
    **dict.fromkeys(('cell temperatures', 'cell temperature range', 'cell temperature limits', 'design cell temperatures',
                     'design cell temperature range', 'design cell temperature limits', 'cell temperature window',
                     'cell temperature envelope', 'operating cell temperature range'), ('cell_min_temperature', 'cell_max_temperature')),
}
LIMIT_NAMES = {
    'terminal_current': ('terminal operating current', 'terminal current limit', 'maximum current per terminal',
                         'operating current per terminal', 'input current per terminal', 'max operating current per terminal',
                         'maximum operating current per terminal', 'per terminal operating current', 'per terminal current',
                         'terminal current rating', 'operating current limit per terminal', 'max current per terminal',
                         'per terminal maximum operating current', 'per terminal operating current limit'),
    'terminal_short_circuit': ('terminal isc', 'terminal short circuit current', 'isc per terminal', 'per terminal isc',
                               'short circuit current per terminal', 'maximum short circuit current per terminal',
                               'max short circuit current per terminal', 'per terminal short circuit current',
                               'maximum isc per terminal', 'terminal isc limit', 'per terminal short circuit limit',
                               'short circuit current limit per terminal', 'per terminal maximum short circuit current'),
    'mppt_min_voltage': ('minimum mppt voltage', 'mppt minimum voltage', 'mppt voltage minimum', 'min mppt voltage',
                         'mppt voltage min', 'mppt lower voltage limit', 'minimum tracking voltage'),
    'mppt_max_voltage': ('maximum mppt voltage', 'mppt maximum voltage', 'mppt voltage maximum', 'max mppt voltage',
                         'mppt voltage max', 'mppt upper voltage limit', 'maximum tracking voltage'),
    'absolute_voltage': ('absolute maximum voltage', 'maximum dc voltage', 'maximum input voltage', 'absolute dc voltage',
                         'absolute voltage limit', 'absolute maximum dc voltage', 'max dc voltage', 'dc voltage limit',
                         'maximum dc input voltage', 'absolute max dc voltage', 'absolute input voltage',
                         'absolute maximum dc input voltage', 'absolute dc input voltage', 'absolute max voltage'),
    'cell_min_temperature': ('minimum cell temperature', 'min cell temperature', 'cell temperature minimum',
                             'cell temperature min', 'cold cell temperature', 'design minimum cell temperature'),
    'cell_max_temperature': ('maximum cell temperature', 'max cell temperature', 'cell temperature maximum',
                             'cell temperature max', 'hot cell temperature', 'design maximum cell temperature'),
}


def _certificate_ratings():
    ratings = {}
    for name, field in ALIASES.items():
        if field in RATINGS:
            ratings[name] = (field, 'module', '')
            for stc in (f'stc {name}', f'{name} at stc', f'{name} stc', f'module stc {name}', f'{name} (stc)'):
                ratings[stc] = (field, 'module', 'STC')
            if 'operating' in FIELD_SPECS[field].conditions:
                for point in (f'operating {name}', f'{name} operating', f'{name} at operating point', f'{name} (operating)'):
                    ratings[point] = (field, 'module', 'operating')
        elif field in ('mppt_count', 'terminal_count', 'module_width') and name != 'parallel strings':
            ratings[name] = (field, FIELD_SPECS[field].scopes[0], 'declared')
    for field, names in LIMIT_NAMES.items():
        for name in (*names, key(field)):
            ratings[name] = (field, FIELD_SPECS[field].scopes[0], 'declared')
    for tracker in ('mppt', 'tracker'):
        for name in ('terminals', 'inputs', 'dc inputs', 'input terminals', 'terminal count', 'dc terminals'):
            ratings[f'{name} per {tracker}'] = ('terminal_count', 'mppt', 'declared')
        for field, condition, terms in (
                ('operating_current', 'operating', ('operating current', 'operating input current', 'input current', 'current',
                                                     'operating current limit', 'current limit', 'imp')),
                ('short_circuit_current', 'STC', ('short circuit current', 'short circuit input current', 'isc', 'stc isc',
                                                   'short circuit current limit', 'isc limit'))):
            for term in terms:
                for prefix in ('', 'maximum ', 'max '):
                    for name in (f'{prefix}{term} per {tracker}', f'{prefix}{tracker} {term}', f'per {tracker} {prefix}{term}',
                                 f'{tracker} {prefix}{term}'):
                        ratings[name] = (field, 'mppt', condition)
    return ratings


CERT_RATINGS = _certificate_ratings()
CERTIFICATE_FIELDS = (set(CERT_RATINGS) | set(WINDOWS) | set(CERT_MODELS) | CERT_PROOF | CERT_CONDITIONS
                      | UNCERTAINTY_BASIS | set(TOLERANCES))
PROPERTY_NAMES = set(CERT_RATINGS) | set(WINDOWS) | set(TOLERANCES) | UNCERTAINTY_BASIS
PROPERTY = re.compile(r'(?:the |a |an )?(' + '|'.join(re.escape(name).replace(r'\ ', r'[ -]')
                      for name in sorted(PROPERTY_NAMES, key=lambda name: (-len(name), name)))
                      + r')(?:\s*[:=]\s*|\s+)(?:(?:is set at|is limited to|is|are|of|at|equals|ranges? from|from) )?(.+)', re.I)
MODEL = re.compile(r'(?:for )?(?:the )?((?:pv )?(?:module|inverter|panel)(?: model)?|model)\s+'
                   r'([\w.+/()-]+)(?: at (STC))?(?:(?:,\s*|\s+(?:has|provides|supports|with|is rated for)\s+)(.+))?', re.I)
RATING_BREAK = re.compile(r',\s*(?:and )?|\s+(?:and|with)\s+', re.I)


def certificate_title(token):
    return bool(CERTIFICATE.fullmatch(token.value) or UNCERTAINTY.fullmatch(token.value))


def _rating_value(field, raw, units=()):
    if FIELD_SPECS[field].unit != 'degC':
        return measurement(field, raw, units)
    match = NUMBER.fullmatch(raw.replace('−', '-'))
    require(match, 'invalid_number')
    supplied = {unit for unit in (*units, match[2]) if unit}
    require(supplied and supplied <= {'°C', 'degC', 'C', 'degrees C', '° C'}, 'incompatible_units: expect cell temperature in degC')
    return scaled(match[1], '1')


def _window(fields, token):
    number = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)'
    match = re.fullmatch(rf'({number})\s*([a-zA-Z°]*)\s*(?:to|through|\.\.|…|–|—|-)\s*({number})\s*([a-zA-Z°]*)',
                         token.value.replace('−', '-'))
    require(match, 'specify lower and upper limits with units')
    lower = _rating_value(fields[0], match[1], (match[2] or match[4],))
    upper = _rating_value(fields[1], match[3], (match[4] or match[2],))
    require(lower < upper, 'reversed or empty certified range')
    return lower, upper


def _certificate_proof(book, entries):
    proof = [token for name, token in entries if name in CERT_PROOF or not name and certificate_title(token)]
    require(any(certificate_title(token) for name, token in entries if not name), 'identify the technical certificate')
    for name, token in entries:
        if name in CERT_PROJECT:
            require(token.value == book.project, 'project_scope_mismatch at ' + token.locator)
        if name in CERT_REVISION:
            require(token.value == book.source.revision, 'certificate revision mismatch at ' + token.locator)
        if name in CERT_DATES:
            require(date.fromisoformat(token.value).isoformat() == token.value, 'expected ISO certificate date at ' + token.locator)
        if name in {'status', 'certificate status'}:
            require(token.key in {'signed', 'issued', 'certified', 'final', 'valid', 'approved'}, 'unconfirmed certificate status')
        if name in {'issuer', 'issuer role', 'issued by', 'signed by'}:
            require(not re.search(r'\b(?:owner|utility|surveyor|installer|grid operator)\b', token.key),
                    'identify the technical issuer at ' + token.locator)
    for token in proof:
        require(token.value and not re.search(r'\b(?:draft|unsigned|invalid|expired|revoked|withdrawn|pending|unverified|not certified|not signed)\b',
                                              token.key), 'unconfirmed certificate at ' + token.locator)
    return proof


def _independent_signature(heading, entries):
    signers = ATTESTATIONS | {'signature', 'signatory'}
    issuers = {'issuer', 'issued by'}
    names = {name for name, token in entries}
    signed = 'signed' in heading.key.split() or any(name in {'status', 'certificate status'} and token.key == 'signed'
                                                    for name, token in entries)
    require(names & signers or signed and names & issuers, 'missing signed independent certificate issuer')
    require('manufacturer' not in names, 'identify an independent issuer')
    for name, token in entries:
        if name in signers | issuers | {'issuer role'}:
            require(not re.search(r'\b(?:owner|utility|installer|manufacturer|vendor|supplier|not independent)\b', token.key),
                    'identify an independent issuer at ' + token.locator)
        if name in signers | issuers | UNCERTAINTY_BASIS:
            require(any(char.isalpha() for char in token.value) and not UNSPECIFIED.fullmatch(token.key),
                    'missing certificate ' + name + ' at ' + token.locator)


def _uncertainty_proof(book, entries, proof):
    headings = [token for name, token in entries if not name and certificate_title(token)]
    require(len(headings) == 1, 'identify one independent uncertainty certificate')
    heading = headings[0]
    project = next((value for value in UNCERTAINTY.fullmatch(heading.value).groups() if value), None)
    require(not project or project == book.project, 'project_scope_mismatch at ' + heading.locator)
    require(project or any(name in CERT_PROJECT for name, token in entries), 'missing certificate project')
    dates = {token.value for name, token in entries if name in ISSUE_DATES}
    signatures = {token.value for name, token in entries if name in SIGNATURE_DATES}
    require(len(dates) <= 1 and len(signatures) <= 1, 'conflicting certificate dates')
    require(dates or signatures or any(name in ATTESTATIONS for name, token in entries), 'missing certificate issue date')
    _independent_signature(heading, entries)
    basis = [token for name, token in entries if name in UNCERTAINTY_BASIS]
    require(basis, 'missing uncertainty basis')
    return (*proof, *basis)


def _tolerance_value(name, token):
    text = re.sub(r'^(?:±|\+/-)\s*', '', token.value)
    match = NUMBER.fullmatch(text)
    require(match, 'invalid tolerance at ' + token.locator)
    unit = match[2]
    percentages = {'%', 'percent', 'pct', 'percentage'}
    relative = {**dict.fromkeys(percentages, -2), 'fraction': 0, 'p.u.': 0, '': 0}
    absolute = {'Wh': -3, 'kWh': 0, 'MWh': 3, 'objective': 0, 'objective units': 0, '': 0}
    field = TOLERANCES[name]
    if name in PERCENT_TOLERANCES:
        require(not unit or unit in percentages, 'incompatible_units for percentage at ' + token.locator)
        unit = '%'
    if not field:
        require(unit, 'identify relative or absolute tolerance at ' + token.locator)
        field = 'relative_tolerance' if unit in relative else 'absolute_tolerance'
    powers = relative if field == 'relative_tolerance' else absolute
    require(unit in powers, 'incompatible_units for ' + field + ' at ' + token.locator)
    exponent = powers[unit]
    value = scaled(match[1], f'1e{exponent}')
    require(value > 0 and (field != 'relative_tolerance' or value <= 1), 'invalid positive ' + field + ' at ' + token.locator)
    require(Decimal(str(value)).scaleb(-exponent) == Decimal(match[1]), 'inexact tolerance at ' + token.locator)
    return field, value


def _uncertainty_certificate(book, entries, proof):
    evidence = _uncertainty_proof(book, entries, proof)
    values = {}
    for name, token in entries:
        if name in CERT_PROOF | UNCERTAINTY_BASIS or not name and certificate_title(token):
            continue
        require(name in TOLERANCES, 'unknown_material_clause: clarify ' + (name or token.value) + ' at ' + token.locator)
        field, value = _tolerance_value(name, token)
        require(field not in values or values[field][0] == value, 'conflicting ' + field + ' at ' + token.locator)
        if field in values:
            token = cited(token, values[field][1])
        values[field] = value, token
    require(values, 'missing independent tolerance')
    for field, (value, token) in values.items():
        book.add(cited(token, *evidence), field, value, 'approved', 'project', book.project, 'project')


def _property(part, scope):
    count = re.fullmatch(r'(\d+) ((?:independent )?(?:MPPTs|trackers)|(?:DC )?(?:inputs|terminals)(?: per MPPT)?)', part, re.I)
    if count:
        name, value = key(count[2]), count[1]
    elif current := re.fullmatch(r'([\d.]+\s*(?:mA|A|kA)) (operating|short[ -]circuit)(?: current)?', part, re.I):
        name, value = key(current[2]) + ' current', current[1]
    elif match := PROPERTY.fullmatch(part):
        name, value = key(match[1]), match[2]
    else:
        return '', part
    if suffix := re.fullmatch(r'(.+) per (terminal|MPPT|tracker)', value, re.I):
        require(not scope, 'ambiguous current or terminal scope')
        scope, value = key(suffix[2]), suffix[1]
    if scope:
        name += ' per ' + scope
    return name, value


def _prose_ratings(token, text):
    if basis := PROPERTY.fullmatch(text):
        if key(basis[1]) in UNCERTAINTY_BASIS:
            yield key(basis[1]), cited(token.part(basis[2]), token)
            return
    if point := re.fullmatch(r'(?:at |under )(STC|standard test conditions)[, :]\s*(.+)', text, re.I):
        yield 'condition', cited(token.part(point[1]), token)
        text = point[2]
    if model := MODEL.fullmatch(text):
        name = key(model[1]).removeprefix('pv ')
        yield 'module model' if name.startswith('panel') else name, cited(token.part(model[2]), token)
        if model[3]:
            yield 'condition', cited(token.part(model[3]), token)
        if not model[4]:
            return
        text = model[4]
    if point := re.fullmatch(r'(?:at |under )(STC|standard test conditions)[, :]\s*(.+)', text, re.I):
        yield 'condition', cited(token.part(point[1]), token)
        text = point[2]
    scope = ''
    if group := re.fullmatch(r'per (MPPT|tracker|terminal)[,:]\s*(.+)', text, re.I):
        scope = key(group[1])
        text = group[2]
    for part in RATING_BREAK.split(text):
        if group := re.fullmatch(r'(?:each|per) (MPPT|tracker|terminal)(?:,|:| is rated for| supports| has| allows)? (.+)', part, re.I):
            scope = key(group[1])
            part = group[2]
        if point := re.fullmatch(r'(.+) at STC', part, re.I):
            yield 'condition', cited(token.part('STC'), token)
            part = point[1]
        name, value = _property(part, scope)
        yield name, cited(token.part(value), token)


def _certificate_clauses(entries):
    for name, token in entries:
        if not name and re.fullmatch(r'(?:the )?uncertainty basis is .+|(?:we )?compared duplicate (?:revenue )?meter traces after aligning (?:the )?interval clocks|treat (?:the )?boundary itself as a tie', token.value, re.I):
            yield 'uncertainty basis', token
            continue
        tolerance = re.fullmatch(r'(?:for this scope )?(?:we )?certify an absolute tolerance of (.+?) on (?:the )?difference in annual grid energy', token.value, re.I)
        if not name and tolerance:
            yield 'absolute tolerance', cited(token.part(tolerance[1]), token)
            continue
        if name.endswith(' project') and UNCERTAINTY.fullmatch(name + ': ' + token.value):
            yield '', cited(token.part(name + ': ' + token.value), token)
            continue
        if not name and (match := re.fullmatch(r'(custodian|certified by|verified by) (.+)', token.value, re.I)):
            name, token = key(match[1]), cited(token.part(match[2]), token)
        if name in ATTESTATIONS | {'issued by'} and (match := re.fullmatch(r'(.+) on (\d\S*)', token.value, re.I)):
            yield name, cited(token.part(match[1]), token)
            yield 'issue date' if name == 'issued by' else 'signed on', cited(token.part(match[2]), token)
        elif not name and (match := re.fullmatch(r'issued (?:on )?(\d{4}-\d\d-\d\d) by (.+)', token.value, re.I)):
            yield 'issue date', cited(token.part(match[1]), token)
            yield 'issued by', cited(token.part(match[2]), token)
        elif not name and not certificate_title(token):
            if token.key in ('stc', 'standard test conditions', 'operating', 'operating point') or re.match(
                    r'^(?:stc|operating(?: point)?)\s+[(\d@]', token.value, re.I):
                yield 'condition', token
            else:
                yield from _prose_ratings(token, token.value)
        elif name in CERT_MODELS and re.search(r'\s(?:has|provides|supports|with|is rated for)\s', token.value, re.I):
            yield from _prose_ratings(token, name + ' ' + token.value)
        elif name in PROPERTY_NAMES and name not in UNCERTAINTY_BASIS and RATING_BREAK.search(token.value):
            yield from _prose_ratings(token, name + ' ' + token.value)
        else:
            yield name, token


def _point_condition(token):
    if token.key in ('operating', 'operation', 'operating point', 'operating conditions'):
        return 'operating'
    if CONDITIONS.get(token.key) == 'STC':
        return 'STC'
    match = re.fullmatch(r'(STC|standard test conditions|operating(?: point| conditions)?)\s*(?:at |@ |: )?(.+)',
                         token.value.rstrip('.'), re.I)
    require(match, 'unsupported_condition: identify STC or an operating point')
    details = match[2].strip()
    if details.startswith('(') and details.endswith(')'):
        details = details[1:-1]
    values = {}
    for part in re.split(r'\s*(?:,\s*(?:and )?|\b(?:and|at)\b|@|\s+/\s+)\s*', details, flags=re.I):
        if flux := re.fullmatch(r'(\d+(?:\.\d+)?)\s*W/m[²2]', part):
            name, value = 'irradiance', scaled(flux[1], '1')
        elif temp := re.fullmatch(r'(?:cell(?: temperature)?\s*[:=]?\s*)?([+-]?\d+(?:\.\d+)?)\s*(?:°|deg)?C(?: cell)?', part, re.I):
            name, value = 'temperature', scaled(temp[1], '1')
        else:
            require(re.fullmatch(r'AM\s*1\.5G?', part, re.I), 'unsupported_condition: clarify test point')
            name, value = 'spectrum', 'AM1.5'
        require(name not in values, 'ambiguous_condition: duplicate ' + name)
        values[name] = value
    require(values.get('irradiance', 0) > 0 and values.get('temperature', -274) >= -273.15,
            'incomplete_condition: state irradiance and cell temperature')
    if match[1].casefold().startswith('operating'):
        return 'operating'
    require(values['irradiance'] == 1000 and values['temperature'] == 25, 'ambiguous_condition: contradicts STC')
    return 'STC'


def _certified_values(name, token, condition):
    if name in WINDOWS:
        fields = WINDOWS[name]
        return [(field, FIELD_SPECS[field].scopes[0], 'declared', value)
                for field, value in zip(fields, _window(fields, token))]
    require(name in CERT_RATINGS, 'unknown_material_clause: clarify ' + (name or token.value))
    field, scope, basis = CERT_RATINGS[name]
    if scope == 'module' and field in RATINGS:
        explicit = condition.part(_point_condition(condition)) if condition else None
        basis = context(Label(field, name, condition=basis), Axes(condition=explicit))
    return [(field, scope, basis, _rating_value(field, token.value))]


def _certified_role(heading):
    roles = set(re.findall(r'\b(module|inverter)\b', heading.value.casefold()))
    return next(iter(roles)) if len(roles) == 1 else ''


def _certificate_model(heading, name, token):
    require(heading, 'identify the certificate before its model')
    title = CERTIFICATE.fullmatch(heading.value)
    require(not title[1] or title[1] == token.value, 'model differs from named certificate')
    role = _certified_role(heading)
    require(not role or not CERT_MODELS[name] or role == CERT_MODELS[name], 'model contradicts certificate role')
    model_name(token)
    return CERT_MODELS[name] or role


def _certificate_axes(axes, name, token, heading, default, rated):
    if name in CERT_MODELS:
        role = _certificate_model(heading, name, token)
        if not rated and axes.model:
            require(axes.model.value == token.value and not (role and axes.role and role != axes.role),
                    'ambiguous_model: competing model declarations at ' + axes.model.locator)
            token = cited(token, axes.model)
            role = role or axes.role
        return Axes(model=token, role=role, condition=default if rated else axes.condition)
    if name in {'operating point', 'operating conditions'}:
        token = cited(token.part('Operating point ' + token.value), token)
    basis = _point_condition(token)
    require(not default or _point_condition(default) == basis, 'ambiguous_condition: contradicts certificate heading')
    if not rated and axes.condition and axes.condition != default:
        require(axes.condition.value.casefold() == token.value.casefold(),
                'ambiguous_condition: competing test points at ' + axes.condition.locator)
        token = cited(token, axes.condition)
    return replace(axes, condition=token)


def _record_ratings(book, name, token, axes, proof, seen):
    require(name in CERT_RATINGS or name in WINDOWS, 'unknown_material_clause: clarify ' + (name or token.value))
    column = model_name(axes.model)
    evidence = cited(token, axes.model, axes.condition, *proof)
    for field, scope, basis, value in _certified_values(name, token, axes.condition):
        expected = 'module' if scope == 'module' else 'inverter'
        require(not axes.role or axes.role == expected, 'wrong_equipment_role for ' + column)
        require(seen.setdefault(column, expected) == expected, 'conflicting equipment roles for ' + column)
        book.add(evidence, field, value, basis, scope, book.project, column)


def certificate(book, entries):
    entries = tuple(_certificate_clauses(entries))
    proof = _certificate_proof(book, entries)
    if any(not name and UNCERTAINTY.fullmatch(token.value) for name, token in entries):
        _uncertainty_certificate(book, entries, proof)
        return
    heading = default_condition = None
    axes = Axes()
    rated = False
    seen = {}
    before = len(book.facts)
    for name, token in entries:
        if name in CERT_PROOF:
            continue
        try:
            if not name and (title := CERTIFICATE.fullmatch(token.value)):
                heading = token
                model = cited(token.part(title[1]), token) if title[1] else None
                default_condition = cited(token.part('STC'), token) if 'stc' in token.key.split() else None
                axes = Axes(model=model, role=_certified_role(token), condition=default_condition)
                rated = False
                continue
            if name in CERT_MODELS or name in CERT_CONDITIONS:
                axes = _certificate_axes(axes, name, token, heading, default_condition, rated)
                rated = False
                continue
            require(heading, 'identify the certificate before its technical properties')
            rated = name in CERT_RATINGS or name in WINDOWS
            _record_ratings(book, name, token, axes, proof, seen)
        except ValueError as error:
            if name in CERT_MODELS or name in CERT_CONDITIONS:
                axes = Axes(condition=default_condition)
            book.issue(token, str(error))
    if before == len(book.facts) and not book.diagnostics:
        book.issue(proof[0], 'provide a model and certified electrical properties')
