"""Materialize fixed-plant facts and authorize exact changes before any submission."""
from copy import deepcopy
from pathlib import Path

from pvsyst_auto.engineering._decision_losses import EvidenceError, digest
from pvsyst_auto.project.paths import project_name, variant_id
from ._design_grid_limit import bound_limit, verify_saved_limit
from ._iteration_screen import decision_score, valid_loading
from .house_auto import read_ond_electrical_limits
from .repower_baseline import _resolve_component_asset


def targets(route, outer, request):
    project = project_name(outer['new_project'])
    variant = variant_id(outer.get('new_variant') or outer.get('variant') or 'VC0')
    base = project, variant
    if route == 'revision':
        base = project_name(outer['source_project']), variant_id(outer['source_variant'])
    result = {'base': base}
    for number, trial in enumerate(request['authorized_variables'], 1):
        name = project_name(f'{Path(project).stem}_d{number:02d}.PRJ')
        result[trial['candidate_id']] = name, variant
    return result


def leaves(value, prefix=''):
    if isinstance(value, (dict, list)):
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in items:
            token = str(key).replace('~', '~0').replace('/', '~1')
            yield from leaves(child, f'{prefix}/{token}')
    else:
        yield prefix, value


def check_locks(request, facts):
    for lock in request['locked_constraints']:
        path = lock['path']
        if path not in facts or digest(facts[path]) != lock['value_sha256']:
            raise EvidenceError('locked_field_changed')


def _capacity(store, facts, watch, electrical=False):
    modules, dc, ac = 0, 0.0, 0.0
    groups, cache = set(), {}
    for path in list(facts):
        if not path.startswith('/subarrays/') or not path.endswith('/pan_name'):
            continue
        prefix = path[:-8]
        series, strings, count, trackers = (facts[prefix + field] for field in
                                            ('n_mod_serie', 'n_string_ch', 'n_inverter', 'n_inv_mppt'))
        ond = facts[prefix + 'ond_name']
        pan_file, panel = _resolve_component_asset(store, 'PAN', facts[path], cache)
        ond_file, inverter = _resolve_component_asset(store, 'OND', ond, cache)
        if not panel.get('pnom_w') or not inverter.get('pnom_ac_kw') or min(series, strings, count, trackers) <= 0:
            raise EvidenceError('required_channel_missing')
        for asset, kind in ((pan_file, 'PAN'), (ond_file, 'OND')):
            watch[store.components._path(kind, asset['name'], asset['library'])] = asset['sha256']
        group = facts[prefix + 'sharing']
        if group < 0 or group not in groups:
            ac += count * inverter['pnom_ac_kw']
            groups.add(group)
        modules += series * strings
        dc += series * strings * panel['pnom_w'] / 1000
        if electrical:
            limits = read_ond_electrical_limits(store.components, ond)
            independent = facts[prefix + 'independent']
            if (not limits or not limits['nb_inputs_declared'] or not panel.get('vmp_stc') or
                    not all(inverter.get(field) for field in ('vabs_max', 'vmpp_min', 'vmpp_max'))):
                raise EvidenceError('required_channel_missing')
            if group >= 0 or not valid_loading(limits, panel, inverter, series, strings, count, trackers, independent):
                raise EvidenceError('unsupported_scope')
    if min(dc, ac) <= 0:
        raise EvidenceError('required_channel_missing')
    facts.update({'/module_count': modules, '/installed_dc_kw': round(dc, 4),
                  '/installed_ac_kw': round(ac, 4), '/dc_ac_ratio': round(dc / ac, 9)})


def saved_facts(store, target, grid, year, watch):
    try:
        verify_saved_limit(store, *target, {'requested': grid})
    except ValueError as error:
        raise EvidenceError('grid_conflict') from error
    params = store.inspect_parameters(*target)
    if params['system_parameters']['SystemType'] != 'Grid':
        raise EvidenceError('unsupported_scope')
    facts = {'/year': year}
    for field in ('system_parameters', 'power_controls', 'ac_cabling', 'main_array', 'horizon', 'ageing'):
        facts.update(dict(leaves(params.get(field), '/' + field)))
    if facts.get('/ac_cabling/mode') == 'none':
        facts.pop('/ac_cabling/inverter_count', None)
    for plane in params['orientations']:
        values = plane['values']
        if values['FieldType'] not in ('FixedPlane', 'Sheds', 'RegularSheds'):
            raise EvidenceError('unsupported_scope')
        prefix = f"/orientations/{plane['id']}/"
        facts[prefix + 'type'] = values['FieldType']
        facts[prefix + 'tilt'] = float(values['FieldTilt'])
        facts[prefix + 'azimuth'] = float(values['FieldAzim'])
        if 'Pitch' in values:
            facts[prefix + 'pitch_m'] = float(values['Pitch'])
    cable = params['dc_cabling']
    if cable.get('issues'):
        raise EvidenceError('inconsistent_results')
    for sub in params['subarrays']:
        values, state = sub['values'], sub['inverter_state']
        prefix = f"/subarrays/{sub['id']}/"
        fields = dict(n_mod_serie=int(values['NModSerie']), n_string_ch=int(values['NStringCh']),
                      n_inverter=int(values['NInverter']), n_inv_mppt=int(values['NInvMPPT']),
                      independent=bool(int(values['Flags'][1:], 16) & 0x0400), pan_name=state['PVModule'],
                      ond_name=state['GInverter'], sharing=state.get('PowerSharingInverterId', -1),
                      orientation=int(values['NoOrientation']), orientation2=int(values.get('NoOrientation2', 0)),
                      split=int(values['NStrOrient1']) if values.get('NoOrientation2') else 0)
        facts.update(dict(leaves(fields, prefix[:-1])))
        wiring = next((item for item in cable.get('subarrays', []) if item['subarray_id'] == sub['id']), cable)
        if wiring['mode'] in ('resistance', 'percent'):
            facts[prefix + 'dc_cabling/mode'] = wiring['mode']
            key = 'loss_percent' if wiring['mode'] == 'percent' else 'resistance_mohm'
            facts[prefix + 'dc_cabling/value'] = float(wiring[key])
    _capacity(store, facts, watch)
    return facts


def _revision(store, outer, before, patch, preview, watch):
    after, direct = before.copy(), {}
    if 'tilt' in patch:
        declarations = outer.get('declarations') or {}
        wired = {value for key, value in before.items() if key.endswith(('/orientation', '/orientation2')) and value}
        for plane in declarations.get('tilt_planes', wired):
            key = f'/orientations/{plane}/tilt'
            increment = declarations.get('tilt_mode') == 'per_slope_increment'
            direct[key] = round(patch['tilt'] + (before[key] if increment else 0), 3)
    elif 'dc_cabling' in patch:
        cable = patch['dc_cabling']
        for field in ('mode', 'value'):
            direct[f"/subarrays/{cable['subarray_id']}/dc_cabling/{field}"] = cable[field]
    else:
        plan = preview['repower_plan']
        if plan['strip_module_layout'] or plan['split_asym_spec']:
            raise EvidenceError('locked_field_changed')
        if plan['module_geometry_changed'] and ('subarray_sizing' not in patch or any(
                plan['scene'][key] for key in ('module_layout_present', 'strict_table_bindings', 'shading_active'))):
            raise EvidenceError('locked_field_changed')
        for item in patch.get('subarray_sizing', []):
            for field, value in item.items():
                if field != 'subarray_id':
                    direct[f"/subarrays/{item['subarray_id']}/{field}"] = value
        for sub in plan['subarrays']:
            prefix = f"/subarrays/{sub['id']}/"
            if 'components' in patch:
                direct[prefix + 'ond_name'] = patch['components']['ond_name']
            for field in ('n_mod_serie', 'n_string_ch', 'n_inverter', 'n_inv_mppt'):
                after[prefix + field] = sub[field]
            after[prefix + 'ond_name'] = sub['target_ond']
            if sub['orientation_id_2']:
                after[prefix + 'split'] = sub['n_str_orient_1']
        _capacity(store, after, watch, electrical=True)
        if after['/module_count'] > before['/module_count']:
            raise EvidenceError('unsupported_scope')
        if (before['/installed_dc_kw'] != plan['baseline_nominal_dc_kw'] or
                after['/installed_dc_kw'] != plan['revised_nominal_dc_kw'] or
                any(after.get(key) != value for key, value in direct.items())):
            raise EvidenceError('inconsistent_results')
    after.update(direct)
    return after, direct


def assess(store, outer, request, trial, row, preview, before, watch):
    patch = row['changes'] or {}
    score = None
    if 'source_project' in outer:
        after, direct = _revision(store, outer, before, patch, preview, watch)
        method = 'geometry' if 'tilt' in patch else 'resistance' if 'dc_cabling' in patch else 'electrical'
        basis = 'Native revision preflight: saved planes, circuit, equipment and site constraints'
    else:
        evidence = preview.get('design_evidence') or {}
        try:
            limit = bound_limit(evidence)
        except ValueError as error:
            raise EvidenceError('grid_conflict') from error
        if not limit:
            raise EvidenceError('grid_unproven')
        if any(limit['requested'].get(key) != request['grid_evidence'][key] for key in ('point', 'limit_kw', 'quantity')):
            raise EvidenceError('grid_conflict')
        simulation = preview['preview']['simulation']
        inputs = dict(simulation['inputs'])
        if 'site_name' in inputs and 'sit_name' not in inputs:
            inputs['sit_name'] = inputs.pop('site_name')
        required = ('sit_name', 'met_name', 'PAN', 'OND')
        if 'site_name' in inputs or not all(inputs.get(key, {}).get('sha256') for key in required):
            raise EvidenceError('required_channel_missing')
        for item in inputs.values():
            if isinstance(item, dict) and item.get('path') and item.get('sha256'):
                watch[Path(item['path'])] = item['sha256']
        capacity = simulation['capacity_plan']
        spec = deepcopy(outer)
        target = spec['ground_layout'] if 'pitch_m' in patch else spec
        target.update(patch)
        after = dict(leaves(spec))
        after.update({'/inputs/' + key: inputs[key]['sha256'] for key in required})
        after.update(dict(leaves(capacity, '/capacity')))
        for key in ('installed_dc_kw', 'installed_ac_kw', 'module_count', 'dc_ac_ratio'):
            if key in capacity:
                after['/' + key] = capacity[key]
        direct = {'/tilt', '/ground_layout/pitch_m'}
        score = decision_score(store, spec, capacity)
        method, basis = 'bvh', 'Clear-sky BVH estimate for submission order only'
    check_locks(request, after)
    if trial:
        changed = {key for key in after if after[key] != before.get(key)}
        derived = sorted(changed.difference(direct))
        if not changed or after.keys() != before.keys() or not set(derived) <= set(trial['permitted_dependencies']):
            raise EvidenceError('locked_field_changed')
        row['derived_changes'] = [dict(path=key, before=str(before[key]), after=str(after[key])) for key in derived]
        row['screen'].update(method=method, estimate_kwh=score, basis=basis)
    return after


def confirm_prediction(route, request, expected, observed, base):
    if route == 'revision':
        if expected != observed:
            raise EvidenceError('locked_field_changed')
        return
    for field in ('installed_dc_kw', 'installed_ac_kw', 'module_count'):
        if expected.get('/capacity/' + field, observed['/' + field]) != observed['/' + field]:
            raise EvidenceError('inconsistent_results')
    if base and observed.keys() != base.keys():
        raise EvidenceError('locked_field_changed')
    merged = {**expected, **observed}
    for key, value in observed.items():
        if key.endswith('/tilt'):
            merged['/tilt'] = value
        elif key.endswith('/pitch_m'):
            merged['/ground_layout/pitch_m'] = value
        elif base and base.get(key) != value:
            raise EvidenceError('locked_field_changed')
    for key in ('/tilt', '/ground_layout/pitch_m'):
        if key in expected and merged[key] != expected[key]:
            raise EvidenceError('locked_field_changed')
    check_locks(request, merged)
