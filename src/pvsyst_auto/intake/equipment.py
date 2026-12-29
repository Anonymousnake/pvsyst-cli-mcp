"""Bind field semantics to explicit model, condition and subject axes."""

from dataclasses import dataclass, replace
import re

from ..domain import FIELD_SPECS, require
from .commercial import PRICE_UNIT, tariff
from .tokens import Token, cited, key, measurement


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
            normalized = measurement(item.field, value.value, units)
        token = cited(value, heading, basis, local.condition, local.unit, local.period, local.scope,
                      local.applicability)
        book.add(token, item.field, normalized, condition, scope, target, column)
    except ValueError as error:
        book.issue(value, str(error))
