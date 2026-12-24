"""Native project albedo, spatial representation and saved electrical assignment evidence."""
from __future__ import annotations

from collections import Counter
import math

from pvsyst_auto.pvobject import objects, replace_value
from pvsyst_auto.project.bifacial import bifacial_state
from pvsyst_auto.workflows._installed_scene import fixed_scene_inventory, scene_limitation


def _project_albedo(text):
    roots = [b for b in objects(text.lstrip('\ufeff')) if not b.path and b.object_type == 'pvProject']
    if len(roots) != 1:
        raise ValueError('Expected one project-level albedo record')
    return roots[0].one('Albedo')


def apply_project_albedo(preview, months):
    text = preview['prj_text']
    index, _ = _project_albedo(text)
    lines = text.splitlines(keepends=True)
    lines[index] = replace_value(lines[index], ''.join(f'{v:.3f},' for v in months))
    preview['prj_text'] = ''.join(lines)
    preview['utility_summary']['monthly_albedo'] = months


def read_project_albedo(store, project, expected):
    text = store._read(store._path(project)).decode("utf-8-sig")
    _, raw = _project_albedo(text)
    saved = [float(v) for v in raw.rstrip(',').split(',')]
    if len(saved) != 12 or not all(0 <= x <= 1 for x in saved) or expected is not None and saved != expected:
        raise ValueError('Monthly project albedo did not survive serialization')
    return saved


def spatial_coverage(summary, plan, scope):
    finite = summary.get('include_3d_scene', False)
    fixed = scope == 'fixed_unshaded_grid'
    mode = 'fixed_plane' if fixed else ('finite_3d' if finite else 'unlimited_rows')
    omissions = []
    if fixed:
        omissions.append('No near shading, row pitch or local obstacles')
    elif not finite:
        omissions.append('No finite row ends, inter-zone geometry or local 3D obstacles')
    elif not summary.get('obstacle_count'):
        omissions.append('No separately declared obstacle inventory. Site obstructions remain unverified')
    if scope == 'ground_sheds' and finite:
        omissions.append(scene_limitation(summary))
    electrical = (summary.get('electrical_shading') or {}).get('mode')
    if not electrical:
        electrical = 'none' if fixed else 'orientation_settings'
    available = plan.get('reconciled_available_slots')
    installed = plan.get('module_count')
    inventory = summary.get('scene_inventory')
    cad = summary.get('cad_import') or {}
    if inventory and cad.get('format') == 'pvc_1.4.1':
        available = cad.get('available_slots') if cad.get('slot_basis') == 'table_grid_counts' else None
    return {'representation': mode, 'electrical_shading': electrical, 'native_module_layout': False,
            **({'table_count': inventory['table_count'], 'scene_module_slots': inventory['module_slots']} if inventory else {}),
            'declared_obstacles': summary.get('obstacle_count'), 'unmodeled': omissions,
            'installed_modules': installed, 'available_slots': available,
            'unused_slots': available - installed if available is not None and installed is not None else None,
            'layout_basis': 'synthesized_variant', 'site_geometry_verified': False}


def _numbers(obj, keys):
    return {k: float(obj.one(k)[1]) for k in keys if k in obj.fields}


def _check(label, stored, planned, tol=0.000501):
    if stored is None or not math.isclose(stored, planned, rel_tol=0, abs_tol=tol):
        raise ValueError(f'Saved {label}={stored!r} disagrees with design value {planned!r}')


def ground_readback(store, project, variant, spec, plan, summary, pan, ond):
    text, lines = store._text(store._read(store._path(project, variant)))
    blocks = list(objects(text.lstrip('\ufeff')))
    orient = [b for b in blocks if b.object_type in ('pvOrient', 'pvDomeOrient')]
    subs = [b for b in blocks if b.object_type == 'pvSubArray']
    if not orient or not subs:
        raise ValueError('Missing native orientation or subarray in saved ground design')
    scene_matches = None
    if spec['scope'] == 'ground_sheds' and summary.get('include_3d_scene'):
        saved_scene = fixed_scene_inventory(text, blocks, summary, spec, plan)
        if summary.get('scene_inventory') is not None:
            if saved_scene != summary['scene_inventory']:
                raise ValueError('Saved fixed-tilt scene or orientation differs from preflight')
            scene_matches = True
    layout = spec.get('ground_layout') or {}
    expected = summary.get('sub_orientations') or []
    if expected and len(expected) != len(orient):
        raise ValueError('Saved orientation count differs from resolved ground layout')
    axes, wiring = [], []
    for i, obj in enumerate(orient):
        values = _numbers(obj, ('NoOrient', 'FieldTilt', 'FieldAzim', 'AxisAzim', 'MinPhi', 'MaxPhi',
                                'Pitch', 'CollectorWidth', 'NSheds'))
        for k in ('FieldType', 'UsesBacktracking', 'UsesElectricalEffect'):
            if k in obj.fields:
                values[k] = obj.one(k)[1]
        if 'UsesBacktracking' in values:
            values['UsesBacktracking'] = values['UsesBacktracking'].casefold() == 'true'
        if spec['scope'] == 'ground_tracker':
            if values.get('UsesBacktracking') != layout.get('backtracking', True):
                raise ValueError('Saved backtracking differs from resolved design')
            for name, key in (('axis_azimuth_deg', 'AxisAzim'), ('min_phi_deg', 'MinPhi'), ('max_phi_deg', 'MaxPhi')):
                if name in layout:
                    _check(key, values.get(key), layout[name], 0.050001)
        if not expected and spec['scope'] == 'ground_sheds' and not summary.get('cad_import'):
            for key, field in (('FieldTilt', 'tilt'), ('FieldAzim', 'azimuth')):
                if field in spec:
                    _check(key, values.get(key), spec[field], 0.050001)
        if expected:
            for key, field in [('FieldTilt', 'tilt_deg'), ('FieldAzim', 'azimuth_deg'), ('NoOrient', 'orientation_id')]:
                _check(key, values.get(key), expected[i][field], 0.050001)
        if values.get('Pitch') and values.get('CollectorWidth') and not summary.get('dome'):
            target = expected[i] if expected else summary
            for key, field in (('Pitch','pitch_m'), ('CollectorWidth','collector_width_m')):
                if field in target:
                    _check(key, values[key], target[field])
            values['width_pitch_ratio'] = values['CollectorWidth'] / values['Pitch']
        axes.append(values)
    for sub in subs:
        for key, value in (('PVModule', pan), ('GInverter', ond)):
            if sub.one(key)[1].casefold() != value.casefold():
                raise ValueError(f'Saved {key} does not match selected equipment')
        wiring.append({k: int(sub.one(k)[1]) for k in ('NoOrientation', 'NModSerie', 'NStringCh', 'NInverter',
                       'NInvMPPT', 'PowerSharingInverterId') if k in sub.fields})
    modules = sum(row['NModSerie'] * row['NStringCh'] for row in wiring)
    _check('module count', modules, plan['module_count'])
    _check('string count', sum(row['NStringCh'] for row in wiring), plan['string_count'])
    groups = {}
    for i, row in enumerate(wiring):
        group = row.get('PowerSharingInverterId', -1)
        key = ('shared', group) if group >= 0 else ('separate', i)
        if groups.setdefault(key, row['NInverter']) != row['NInverter']:
            raise ValueError('Inconsistent physical inverter count in a power-sharing group')
    _check('physical inverters', sum(groups.values()), plan['inverter_count'])
    allocations = summary.get('subarray_allocations') or []
    if allocations:
        pairs = [('orientation_id','NoOrientation'), ('n_mod_serie','NModSerie'), ('n_string_ch','NStringCh'),
                 ('n_inverter','NInverter'), ('n_inv_mppt','NInvMPPT'), ('power_sharing_inverter_id','PowerSharingInverterId')]
        if Counter(tuple(x.get(k, -1) for k,_ in pairs) for x in allocations) != Counter(
                tuple(x.get(k, -1) for _,k in pairs) for x in wiring):
            raise ValueError('Saved orientation to string assignments differ from resolved subarrays')
    bifi = [bifacial_state(lines, (obj.line - 1, obj.end_line - 1)) for obj in orient]
    for saved in bifi:
        if saved.get('enabled') != summary.get('bifacial_enabled', False):
            raise ValueError('Saved bifacial configuration differs from resolved design')
        if saved['enabled']:
            for k in ('ground_albedo', 'height_above_ground_m', 'bifaciality_factor', 'rear_shading_factor', 'mismatch_loss_factor'):
                if k in (spec.get('bifacial') or {}):
                    _check('bifacial.' + k, saved.get(k), spec['bifacial'][k])
    return {'verified': True, 'effect_verified': False, 'site_geometry_verified': False,
            'scene_matches_preflight': scene_matches,
            'fields': {'monthly_albedo': read_project_albedo(store, project, spec.get('monthly_albedo')),
                       'orientations': axes, 'bifacial': bifi, 'subarrays': wiring, 'physical_inverters': sum(groups.values()),
                       'modules': modules, 'shading_objects': dict(Counter(b.object_type for b in blocks if b.object_type.startswith('pvShd')))}}
