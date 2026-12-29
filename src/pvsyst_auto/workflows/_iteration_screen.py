"""Enumerate only declared degrees of freedom and rank them before native submission."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import itertools
import json
import math
from pathlib import Path

from pvsyst_auto.project.paths import project_name, workspace_file
from pvsyst_auto.workflows._bvh_surrogate import prescreen_pv_candidates_bvh


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,allow_nan=False,separators=(',',':')).encode()).hexdigest()


def _baseline(spec, axes):
    project_name(spec['new_project'])
    scope = spec.get('scope','fixed_unshaded_grid')
    if (spec.get('purpose')=='as_built' or scope not in ('fixed_unshaded_grid','ground_sheds','ground_tracker')
            or spec.get('variant_policy','single')!='single' or any(spec.get(k) is not None for k in
            ('zones','edit','template_project','variant','sensitivity','fixed_planes','standalone'))):
        raise ValueError('Only single, new grid designs can be varied. Existing layouts and as-built facts are locked')
    if (spec.get('wiring') or {}).get('purpose')=='as_built' or (spec.get('design_sources') and spec.get('purpose')!='new_design'):
        raise ValueError('Documented projects require an explicit new-design purpose. As-built wiring stays locked')
    if (spec.get('device_check') or {}).get('mode','require') != 'require':
        raise ValueError('Complete a standalone device probe separately or require the exact pair')
    if (spec.get('loss_model') or {}).get('alternatives') or (spec.get('design_sources') or {}).get('inspect_only'):
        raise ValueError('Finish source intake or loss trials separately')
    weather = spec.get('weather') or {}
    if weather.get('mode','existing')!='existing' or not all(weather.get(k) for k in ('sit_name','met_name')):
        raise ValueError('Bind one existing SIT and MET pair before comparing designs')
    if ((spec.get('losses') or {}).get('unavailability') or {}).get('mode')=='random':
        raise ValueError('Freeze time-dependent loss inputs for all trials')
    layout = spec.get('ground_layout') or {}
    if any(layout.get(k) for k in ('sub_orientations','pvc_name','dxf_name','gis_name')) or (layout.get('terrain') or {}).get('auto_dem'):
        raise ValueError('Freeze one explicit parametric geometry before exploring alternatives')
    placement = spec.get('placement')
    if ('placement_id' in axes) != bool(placement):
        raise ValueError('Use placement_id alone for a placement search')
    if placement:
        ids = {c['id'] for c in placement['candidates']}
        if not set(axes['placement_id']) <= ids:
            raise ValueError('Unknown placement candidate identifier')
        return {'placement_id':None}
    levels = {}
    for field in axes:
        if field in ('tilt','azimuth') and scope!='ground_tracker':
            value = spec.get(field)
        elif field=='pitch_m' and scope!='fixed_unshaded_grid':
            value = layout.get(field)
        elif field=='backtracking' and scope=='ground_tracker':
            value = layout.get(field)
        elif field=='modules_per_string':
            rows = spec.get('subarrays') or []
            if (len(rows)!=1 or any(spec.get(k) for k in ('wiring','network','routed_network','design_sources')) or
                    rows[0].get('strings_per_mppt') or rows[0].get('inverter_id') or
                    rows[0].get('power_sharing_inverter_id',-1)>=0 or (spec.get('loss_model') or {}).get('string_routes') or
                    (spec.get('losses') or {}).get('dc_wiring')):
                raise ValueError('Rewiring needs one unlocked uniform row without assigned devices, routes or shared inputs')
            value = rows[0]['n_mod_serie']
        else:
            raise ValueError(f'{field} cannot vary on the selected architecture')
        if value is None:
            raise ValueError(f'Declare the baseline {field} before exploring alternatives')
        levels[field] = value
    return levels


def _variant(spec, changes, number):
    trial = deepcopy(spec)
    trial.pop('expected_design_digest',None)
    name = Path(spec['new_project']).stem
    trial['new_project'] = project_name(f'{name}_i{number:03d}.PRJ')
    for field,value in changes.items():
        if field in ('tilt','azimuth'):
            trial[field] = value
        elif field=='placement_id':
            cfg = trial['placement']
            cfg['candidates'] = [c for c in cfg['candidates'] if c['id']==value]
        elif field=='modules_per_string':
            row = trial['subarrays'][0]
            count, remainder = divmod(row['n_string_ch']*row['n_mod_serie'],value)
            if remainder or count % row['n_inv_mppt'] or count>100000:
                raise ValueError('Series length cannot conserve module count and uniform MPPT loading')
            row.update(n_string_ch=count,n_mod_serie=value)
        else:
            trial['ground_layout'][field] = value
    return trial


def _params(spec, capacity, placed):
    ground = spec.get('ground_layout') or {}
    candidate = None
    if spec.get('placement'):
        candidates = spec['placement']['candidates']
        candidate = candidates[0] if len(candidates)==1 else next((c for c in candidates if c['id']==placed.get('candidate_id')),None)
        if not candidate:
            raise ValueError('No selected placement geometry for screening')
    c = candidate or {}
    tracker = c.get('kind')=='tracker' or spec.get('scope')=='ground_tracker'
    width = ground.get('collector_width_m') or placed.get('chord_width_m') or 2.3
    pitch = c.get('pitch_m') or ground.get('pitch_m') or (width/c['gcr'] if c.get('gcr') else 1000)
    soil = (spec.get('losses') or {}).get('soiling',(spec.get('loss_model') or {}).get('soiling_pct',0))
    if isinstance(soil,list):
        soil = sum(soil)/len(soil)
    return {'tilt_deg':c.get('tilt_deg',spec.get('tilt',0)), 'azimuth_deg':c.get('azimuth_deg',spec.get('azimuth',0)),
            'pitch_m':pitch,'collector_width_m':width,'dc_ac_ratio':capacity['dc_ac_ratio'],
            'dc_kw':capacity['installed_dc_kw'],'soiling_pct':soil,'is_tracker':tracker,
            'backtracking':c.get('backtracking',ground.get('backtracking',True)),
            'phi_max_deg':c.get('max_phi_deg',ground.get('max_phi_deg',55)),
            'albedo':(spec.get('bifacial') or {}).get('ground_albedo',.2)}


def _latitude(store, spec):
    site = workspace_file(store.workspace, 'Sites', spec['weather']['sit_name'], '.sit')
    values = [float(line.split('=', 1)[1]) for line in site.read_text(encoding='utf-8-sig', errors='replace').splitlines()
              if line.strip().startswith('Latitude=')]
    if len(values) != 1 or not -90 < values[0] < 90:
        raise ValueError('Screening needs a valid SIT latitude')
    return values[0]


def decision_score(store, spec, capacity):
    candidate = _params(spec, capacity, {})
    scores, _ = prescreen_pv_candidates_bvh(latitude_deg=_latitude(store, spec), candidates=[candidate])
    if len(scores) != 1 or not math.isfinite(scores[0]['E_Grid_pred_kwh']):
        raise ValueError('Incomplete decision prescreen')
    return scores[0]['E_Grid_pred_kwh']


def valid_loading(limits, panel, inverter, series, strings, count, trackers, independent):
    voltage = series * panel['vmp_stc']
    if not inverter['vmpp_min'] <= voltage <= inverter['vmpp_max']:
        return False
    current = limits.get('idc_max_a')
    if current and (not panel.get('imp_stc') or strings * panel['imp_stc'] > count * current):
        return False
    if strings > count * limits['nb_inputs']:
        return False
    if independent:
        return (not trackers % count and not strings % trackers and trackers <= count * limits['nb_mppt']
                and strings <= trackers * limits['max_parallel_per_mppt'])
    return trackers == 1 and not strings % count


def screen(store,spec,options,preview):
    axes = options['axes']
    levels = _baseline(spec,axes)
    sources = preview.get('design_facts') or {}
    if (preview.get('design_evidence') or {}).get('purpose')=='as_built':
        raise ValueError('The resolved project is as-built and cannot be modified')
    if sources.get('issues') or (spec.get('design_sources') and any(k in sources.get('resolved',{}) for k in axes)):
        raise ValueError('Resolve the document locks before varying a source field')
    simulation = preview['preview']['simulation']
    plan = simulation['capacity_plan']
    placed = (sources.get('asset_summary') or {}).get('selected') or {}
    if 'placement_id' in levels:
        levels['placement_id'] = placed['candidate_id']
        if levels['placement_id'] not in axes['placement_id']:
            raise ValueError('The allowed placement IDs must include the resolved baseline')
    lat = _latitude(store, spec)
    grid = [list(dict.fromkeys([levels[k],*values])) for k,values in axes.items()]
    rows, valid, projects, inputs = [], [], {}, []
    for index,combination in enumerate(itertools.product(*grid)):
        changes = {k:v for k,v in zip(axes,combination) if v!=levels[k]}
        row = dict(id=f'i{index:03d}',changes=changes, status='screened',native_launches=0)
        rows.append(row)
        try:
            trial = _variant(spec,changes,index) if index else deepcopy(spec)
            item = _params(trial,plan,placed)
            row.update(project=trial['new_project'],spec_sha256=digest(trial))
            inputs.append(item)
            projects[row['id']] = trial
            valid.append(row)
        except ValueError as exc:
            row.update(status='infeasible',reason=str(exc))
    if not valid or valid[0]['id']!='i000':
        raise ValueError('Baseline could not be screened')
    if len(rows)<2:
        raise ValueError('Every declared alternative duplicates the baseline')
    scores,backend = prescreen_pv_candidates_bvh(latitude_deg=lat, candidates=inputs)
    if len(scores)!=len(valid):
        raise ValueError('Incomplete prescreen')
    for row,score in zip(valid,scores):
        row['estimate'] = {k:score[k] for k in ('E_Grid_pred_kwh','ShdBeamLoss_pred_pct','PR_pred')}
        if not all(math.isfinite(v) for v in row['estimate'].values()):
            raise ValueError('Nonfinite screening metric')
    ranked = sorted(valid[1:],key=lambda r:(-r['estimate']['E_Grid_pred_kwh'],len(r['changes']),r['id']))
    for n,row in enumerate(ranked,1):
        row['screen_rank'] = n
    return rows, projects, [valid[0],*ranked], levels, dict(backend=backend,latitude_deg=lat,candidates=len(scores),
        weather='deterministic_clear_sky_8760',basis='Baseline electrical capacity and simplified row geometry. Screen order only. Native runs use the bound MET file.')
