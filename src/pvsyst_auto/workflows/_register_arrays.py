"""Bind registered tracker terminals to fixed planes without pooling AC stages."""
from __future__ import annotations

from collections import Counter, defaultdict
import re

from ._design_facts_extract import _issue, _key, _question
from ._source_totals import mppt_totals, subarray_totals


def _angles(row):
    angles = {}
    for field, minimum, maximum in (('tilt', 0, 90), ('azimuth', -180, 180)):
        raw = row.get(field + '_deg')
        if raw is None:
            continue
        angle = float(raw) if re.fullmatch(r'[+-]?\d+(?:\.\d+)?', raw) else None
        if angle is None or not minimum <= angle <= maximum or round(angle, 3) != angle:
            raise ValueError(f"Plane {row['plane']}: invalid {field}_deg={raw!r}.")
        angles[field] = angle
    return angles


def _plan(sources, layout, rating, module):
    trackers = rating.get('value')
    model = rating.get('scope', {}).get('model')
    ports = layout.get('mppt_allocation', {})
    names = {source['register']['inverter_id'] for source in sources}
    uniform = layout.get('strings_per_mppt')
    if (not model or not trackers or trackers < 2 or rating['status'] == 'assumption' or not uniform
            or not names or not layout.get('modules_per_string') or len(sources) != layout.get('string_count')
            or len(ports) != len(names) * trackers
            or any(ports.get(f'{_key(name)}/{port}') != uniform for name in names for port in range(1, trackers + 1))):
        return None
    planes = {}
    assignments = defaultdict(list)
    for source in sources:
        row = source['register']
        if not all(row.get(field) for field in ('plane', 'socket', 'string_id', 'status', 'inverter_model')):
            return None
        if row['inverter_model'] != model or (module and row.get('module_model', module) != module):
            raise ValueError(f"{source['source_id']} line {source['line']}: register model does not match the exact equipment model.")
        plane = row['plane']
        angles = _angles(row)
        if planes.setdefault(plane, angles) != angles:
            raise ValueError(f"Conflicting tilt or azimuth on plane {row['plane']}.")
        assignments[row['inverter_id'], plane].append(source)
    if len(planes) > 8 or len(assignments) > 32:
        raise ValueError(f'Register needs {len(planes)} planes and {len(assignments)} subarrays; limits are 8 and 32.')
    if len(planes) > 1 and any(len(angles) != 2 for angles in planes.values()):
        raise ValueError('Supply tilt_deg and azimuth_deg for every registered plane.')
    orientations = {plane: index for index, plane in enumerate(sorted(planes, key=_key), 1)}
    sharing_ids = {name: index for index, name in enumerate(sorted(names, key=_key))}
    rows = []
    groups = {}
    for (name, plane), terminals in assignments.items():
        mppts = sorted({int(source['register']['mppt']) for source in terminals})
        count = len(mppts)
        if mppts[-1] - mppts[0] + 1 != count:
            raise ValueError(f'{name} plane {plane}: interleaved MPPTs {mppts} cannot be bound as one contiguous subarray.')
        unit = dict(n_inv_mppt=count, n_string_ch=count * uniform, strings_per_mppt=[uniform] * count)
        label = name if len(planes) == 1 else f'{name} / {plane}'
        row = dict(label=label, inverter_id=name, orientation_id=orientations[plane],
                   power_sharing_inverter_id=sharing_ids[name], independent_mppt=True,
                   n_inverter=1, n_mod_serie=layout['modules_per_string'], **unit)
        rows.append((sharing_ids[name], mppts[0], row))
        group = groups.setdefault((orientations[plane], count), dict(plane=plane, orientation_id=orientations[plane],
                                  power_sharing='within_inverter', mppt_ids={}, per_inverter=unit, source_lines={}))
        group['mppt_ids'][name] = mppts
        for source in terminals:
            group['source_lines'].setdefault(source['source_id'], []).append(source['line'])
    layout['plane_groups'] = [groups[key] for key in sorted(groups)]
    for group in layout['plane_groups']:
        for lines in group['source_lines'].values():
            lines.sort()
        size = len(group['mppt_ids'])
        total = size * group['per_inverter']['n_inv_mppt']
        group['group_total'] = dict(n_inverter=size, n_inv_mppt=total, n_string_ch=total * uniform,
                                    strings_per_mppt=[uniform] * total)
    return [planes[key] for key in orientations], [row for _, _, row in sorted(rows)]


def _verify_units(existing, groups):
    expected = {(name, port): plane for plane in groups for name, ports in plane['mppt_ids'].items() for port in ports}
    used = Counter()
    units = {}
    identifiers = {}
    for index, row in enumerate(existing):
        name = row.get('inverter_id')
        orientation = row.get('orientation_id', 1)
        group = row.get('power_sharing_inverter_id', -1)
        first = used[name] + 1
        plane = expected.get((name, first))
        if (not plane or row.get('n_inverter', 1) != 1 or group < 0 or row.get('independent_mppt') is False
                or identifiers.setdefault(name, group) != group or units.setdefault(group, name) != name):
            match = plane or next((item for item in groups if item['orientation_id'] == orientation), groups[0])
            raise ValueError(f'subarrays[{index}]: use the exact registered inverter_id, independent MPPTs and one '
                             f'power_sharing_inverter_id per physical inverter, never across units{_scope(match)}.')
        vector = row.get('strings_per_mppt')
        count = row.get('n_inv_mppt', len(vector or ()))
        loading = plane['per_inverter']['strings_per_mppt'][0]
        if (orientation != plane['orientation_id'] or count < 1 or expected.get((name, first + count - 1)) is not plane
                or row['n_string_ch'] != count * loading or vector is not None and vector != [loading] * count):
            raise ValueError(f"subarrays[{index}]: {name} MPPT {first} requires plane {plane['plane']} "
                             f"(orientation_id={plane['orientation_id']}), {loading} strings per MPPT{_scope(plane)}.")
        used[name] += count
    for (name, port), plane in expected.items():
        if used[name] < port:
            raise ValueError(f"Submitted rows: {len(existing)}. Unassigned {name} MPPT {port} on plane {plane['plane']}"
                             f"{_scope(plane)}.")


def _scope(plane):
    unit = plane['per_inverter']
    return mppt_totals(len(plane['mppt_ids']), unit['n_inv_mppt'], unit['n_string_ch'])


def apply_register(spec, report, values):
    from .design_facts import _put

    layout = report['topology']
    sharing = values.get('power_sharing', {})
    if sharing.get('value') == 'disabled':
        if any(row.get('power_sharing_inverter_id', -1) >= 0 for row in spec.get('subarrays') or ()):
            _issue(report, 'subarrays', 'PowerSharing is disabled in the source. Use dedicated inverters.')
        elif not spec.get('subarrays'):
            _question(report, 'subarrays', 'PowerSharing is disabled. Supply dedicated subarrays with power_sharing_inverter_id=-1.')
        return
    if sharing.get('value') != 'within_inverter' or sharing.get('status') == 'assumption':
        _question(report, 'power_sharing_inverter_id', 'Confirm whether PowerSharing is enabled within each physical '
                  'inverter. Supply a signed sharing scope and an inverter_id / MPPT / string register; do not infer it from parallel strings.')
        return
    rating = values.get('inverter.mppt_count', {})
    sources = [fact['source'] for fact in report['facts'] if fact['field'] == 'feeder_summary'
               and fact['status'] != 'assumption' and 'register' in fact['source']]
    try:
        plan = _plan(sources, layout, rating, values.get('module.model', {}).get('value'))
        if not plan:
            manual = spec.get('subarrays') and any('socket' in source['register'] for source in sources)
            notify = _issue if manual else _question
            notify(report, 'subarrays', f"Found {layout.get('inverter_count', 0)} inverter IDs, "
                   f"{layout.get('used_mppt_count', 0)} MPPTs, NbMPPT={rating.get('value')}. Supply the exact inverter "
                   'rating and active terminals with inverter_model, plane, unique string_id, uniform loading and '
                   'contiguous MPPTs 1..NbMPPT per inverter.')
            return
        planes, rows = plan
        if spec.get('subarrays'):
            _verify_units(spec['subarrays'], layout['plane_groups'])
    except ValueError as exc:
        _issue(report, 'subarrays', str(exc))
        return
    if len(planes) > 1:
        layout['fixed_plane_candidate'] = dict(fixed_planes=planes, subarrays=rows)
    if not spec.get('subarrays'):
        report['verified_totals'] = subarray_totals(rows, layout)
    if spec.get('scope') == 'roof_house' and len(planes) > 1:
        _question(report, 'physical_endpoints', 'Map the registered fixed-plane candidate to the roof orientations before 3D synthesis.')
        return
    if len(planes) > 1 or spec.get('fixed_planes'):
        _put(spec, report, 'fixed_planes', planes)
    for field, value in planes[0].items():
        _put(spec, report, field, value)
    if not report['issues'] and not spec.get('subarrays'):
        _put(spec, report, 'subarrays', rows)
