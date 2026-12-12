"""Budgeted, isolated one-at-a-time comparisons against one unchanged native baseline."""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import hashlib
import math
from pathlib import Path

from pvsyst_auto.native.cli import iter_result_csv, result_units
from pvsyst_auto.results import IRRAD_UNIT_KIND, fingerprint, interval_energy_factor

_FIELDS = {'u_factor': ('losses', 'UFactor'), 'soiling_pct': ('losses', 'soiling'), 'tilt': (None, 'tilt'),
           'ground_albedo': ('bifacial', 'ground_albedo'), 'backtracking': ('ground_layout', 'backtracking')}
_SOURCES = {'u_factor': 'Confirm mounting, ventilation and the thermal design basis.',
            'soiling_pct': 'Obtain site soiling measurements and the cleaning schedule.',
            'tilt': 'Check the surveyed plane angle and mounting drawings.',
            'ground_albedo': 'Measure ground reflectance below the bifacial rows.',
            'backtracking': 'Confirm the tracker controller settings and row geometry.'}


def _incompatible(spec):
    if spec.get('scope') == 'stand_alone' or spec.get('variant_policy') == 'independent' or any(
            spec.get(k) is not None for k in ('zones', 'variant', 'template_project', 'edit')):
        return 'Use a single new grid project without edits, templates or sharding'
    if spec.get('scope', 'fixed_unshaded_grid') == 'fixed_unshaded_grid' and not spec.get('subarrays'):
        return 'Lock fixed-plane strings with subarrays or wiring before comparing alternatives'
    if (spec.get('weather') or {}).get('mode', 'existing') != 'existing':
        return 'Prepare the weather once and supply existing SIT and MET files to all trials'
    if ((spec.get('ground_layout') or {}).get('terrain') or {}).get('auto_dem'):
        return 'Freeze terrain inputs before running a comparison'
    if ((spec.get('losses') or {}).get('unavailability') or {}).get('mode') == 'random':
        return 'Use deterministic unavailability periods for a controlled comparison'
    return None


def _alternative(spec, trial, number):
    parameter = trial['parameter']
    if parameter == 'tilt' and spec.get('fixed_planes'):
        raise ValueError('Choose a specific plane for a tilt comparison in a separate design')
    part, key = _FIELDS[parameter]
    alternative = deepcopy(spec)
    alternative.pop('expected_design_digest', None)
    parent = alternative.get(part, {}) if part else alternative
    trial['baseline_value'] = parent.get(key)
    if key not in parent or isinstance(parent[key], list):
        raise ValueError('Declare one scalar baseline value for this parameter')
    if parameter == 'ground_albedo' and not parent.get('enabled', True):
        raise ValueError('A ground albedo trial requires a bifacial model')
    if parameter == 'tilt' and (spec.get('scope') not in ('fixed_unshaded_grid', 'ground_sheds') or
            any((spec.get('ground_layout') or {}).get(k) for k in ('sub_orientations','pvc_name','dxf_name','gis_name'))):
        raise ValueError('Tilt trials require a single fixed orientation without imported geometry')
    if parameter == 'backtracking' and spec.get('scope') != 'ground_tracker':
        raise ValueError('Backtracking requires a single-axis tracker')
    if trial['value'] == parent[key]:
        raise ValueError('Alternative equals baseline')
    parent[key] = trial['value']
    alternative['new_project'] = f"{Path(spec['new_project']).stem}_s{number:02d}.PRJ"
    return alternative


def _identity(result):
    simulation = result['preview']['simulation']
    hashes = {k: simulation['inputs'][k]['sha256'] for k in ('PAN', 'OND', 'site_name', 'met_name')}
    hashes.update((k,v['sha256']) for k,v in simulation['inputs'].items() if k.startswith(('circuit','equivalent')))
    plan = simulation['capacity_plan']
    circuit = {k: plan.get(k) for k in ('module_count', 'inverter_count', 'series_modules', 'string_count',
               'mppt_per_inverter', 'subarray_allocations', 'physical_inverters')}
    return {'input_hashes': hashes, 'electrical_design': circuit}


def _monthly(result):
    metrics = result['metrics']
    if not result.get('native_consumption_verified') or not metrics['complete_year'] or metrics['step_minutes'] != 60:
        raise ValueError('Annual hourly native verification is incomplete')
    path = Path(result['artifacts']['simulate']['csv'])
    units = result_units(path, strict=True)
    scales = {}
    for key in ('E_Grid', 'EArray', 'EOutInv', 'IL_Pmax', 'ShdElec', 'EACOhmL', 'EMVOhmL', 'EMVTrfL'):
        if key in units:
            scales[key] = interval_energy_factor(units[key], 60)
    for key in ('GlobHor', 'GlobInc', 'GlobEff', 'GlobShd', 'GlobBak', 'SlgLoss'):
        if key in units:
            scales[key] = IRRAD_UNIT_KIND[units[key]][0]
    if not {'GlobHor', 'E_Grid'} <= scales.keys() or any(v is None for v in scales.values()):
        raise ValueError('Comparison requires known native units and hourly weather')
    months = {key: [0.] * 12 for key in scales}
    trace = hashlib.sha256()
    previous = None
    count = 0
    for headers, row in iter_result_csv(path, strict=True):
        if not count:
            indices = {k: headers.index(k) for k in scales}
        if previous is not None and row[0] != previous + timedelta(hours=1):
            raise ValueError('Missing or duplicate interval')
        previous = row[0]
        trace.update(f"{row[0].isoformat()}/{row[indices['GlobHor']]}\n".encode())
        for k, i in indices.items():
            if not math.isfinite(row[i]):
                raise ValueError(f'Incomplete comparison variable {k}')
            months[k][previous.month - 1] += row[i] * scales[k]
        count += 1
    if (count != metrics['rows'] or fingerprint(path) != metrics['sha256'] or
            not math.isclose(sum(months['E_Grid']), metrics['grid_energy_kwh'], rel_tol=1e-9, abs_tol=1e-6)):
        raise ValueError('Native outputs changed or monthly totals do not match the annual run')
    return trace.hexdigest(), months


def _changes(base, current):
    if base[0] != current[0]:
        raise ValueError('Hourly weather or timestamps differ from baseline')
    if base[1].keys() != current[1].keys():
        raise ValueError('Native variables differ from baseline')
    changes = {}
    for key, values in current[1].items():
        delta = [b-a for a,b in zip(base[1][key], values)]
        changes[key] = {'unit': 'kWh/m2' if key.startswith('Glob') or key=='SlgLoss' else 'kWh',
                        'annual_delta': round(math.fsum(delta), 8), 'monthly_delta': [round(x, 8) for x in delta]}
    grid = changes.pop('E_Grid')
    return {'grid_energy_delta_kwh': grid['annual_delta'], 'monthly_grid_delta_kwh': grid['monthly_delta'],
            'affected_months': [i for i,v in enumerate(grid['monthly_delta'], 1) if v], 'physical_changes': changes}


def _record_run(record, result):
    simulation = (result.get('preview') or {}).get('simulation') or {}
    record.update(design_digest=result.get('design_digest'), stage=result.get('stage'),
                  native_status=result.get('status'), artifacts=(result.get('artifacts') or {}).get('simulate', {}))
    if result.get('issues'):
        record['issues'] = result['issues']
    if result.get('metrics'):
        record['grid_energy_kwh'] = result['metrics'].get('grid_energy_kwh')
    return simulation.get('annual_attempts', 0)


def run_sensitivity(flow, cli, store, spec, dry_run, **kwargs):
    from pvsyst_auto.engineering.design_trials import DesignSensitivity
    spec = dict(spec)
    options = DesignSensitivity.model_validate(spec.pop('sensitivity')).model_dump()
    if reason := _incompatible(spec):
        return {'status': 'blocked', 'stage': 'sensitivity', 'dry_run': dry_run, 'warnings': [],
                'issues': [{'field': 'sensitivity', 'message': reason}]}
    baseline = flow(cli, store, deepcopy(spec), dry_run, **kwargs)
    report = baseline['sensitivity'] = {'budget': options['budget'], 'baseline': {}, 'trials': options['trials'],
        'additional_native_runs': 0, 'priority': [], 'scope': 'One-at-a-time scenarios only. No probability distribution.'}
    report['baseline_native_runs'] = _record_run(report['baseline'], baseline) if not dry_run else 0
    if dry_run:
        report['baseline']['design_digest'] = baseline.get('design_digest')
    valid_status = ('ready',) if dry_run else ('completed', 'needs_review')
    try:
        if baseline.get('status') not in valid_status:
            raise ValueError('Resolve baseline feasibility and input issues first')
        identity = _identity(baseline)
        report['baseline']['input_hashes'] = identity['input_hashes']
        if not dry_run:
            reference = _monthly(baseline)
            report['baseline']['monthly_grid_kwh'] = reference[1]['E_Grid']
    except (KeyError, TypeError, ValueError, OSError) as exc:
        report.update(status='unavailable', reason=str(exc), resolve_first=baseline.get('issues', []),
                      uncovered=list(range(1, len(report['trials']) + 1)))
        for trial in report['trials']:
            trial.update(status='skipped', reason='baseline_unavailable')
        return baseline
    args = {**kwargs, 'preview_scene_out': None}
    seen = set()
    submitted = 0
    for i, trial in enumerate(report['trials'], 1):
        trial['native_runs'] = 0
        key = trial['parameter'], trial['value']
        if key in seen:
            trial.update(status='skipped', reason='duplicate_trial')
            continue
        seen.add(key)
        if submitted >= options['budget']:
            trial.update(status='skipped', reason='budget_exhausted')
            continue
        try:
            candidate = _alternative(spec, trial, i)
            trial['project'] = candidate['new_project']
            trial_args = dict(args)
            if (args.get('input_report') or {}).get('loss_decisions'):
                copied = trial_args['input_report'] = deepcopy(args['input_report'])
                copied['loss_decisions']['scenario_override'] = {k:trial[k] for k in ('parameter','value','basis')}
                copied['loss_decisions']['baseline_parameters'] = copied['loss_decisions'].pop('parameters')
            preview = flow(cli, store, deepcopy(candidate), True, **trial_args)
            if preview.get('status') != 'ready':
                trial.update(status='blocked', reason='preflight', issues=preview.get('issues', []))
                continue
            if identity != _identity(preview):
                raise ValueError('Equipment, weather or electrical design changed during planning')
            if preview.get('design_digest'):
                candidate['expected_design_digest'] = preview['design_digest']
            submitted += 1
            if dry_run:
                trial.update(status='planned', design_digest=preview.get('design_digest'))
                continue
            trial['status'] = 'submitted'
            executed = flow(cli, store, candidate, False, **trial_args)
            trial['native_runs'] = _record_run(trial, executed)
            report['additional_native_runs'] += trial['native_runs']
            if executed.get('status') not in ('completed', 'needs_review'):
                trial.update(status='failed', reason='execution')
                continue
            if identity != _identity(executed):
                raise ValueError('Equipment, weather or electrical design changed during execution')
            trial.update(status='compared', **_changes(reference, _monthly(executed)))
            from pvsyst_auto.workflows._effects import control_effects
            control_effects(baseline, executed, trial)
        except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
            trial.update(status='not_comparable' if trial.get('status') == 'submitted' else 'blocked', reason=str(exc))
    report['planned_trials' if dry_run else 'submitted_trials'] = submitted
    report['status'] = 'planned' if dry_run else 'completed'
    report['uncovered'] = [i for i,t in enumerate(report['trials'],1) if t['status'] not in ('planned', 'compared')]
    if report['uncovered']:
        report['status'] = 'partial'
    feasible = [(i,t) for i,t in enumerate(report['trials'],1) if t['status'] == 'compared']
    for i,t in sorted(feasible, key=lambda x: -abs(x[1]['grid_energy_delta_kwh'])):
        report['priority'].append({'trial': i, 'parameter': t['parameter'], 'action': _SOURCES[t['parameter']],
                                   'absolute_grid_change_kwh': abs(t['grid_energy_delta_kwh'])})
    report['resolve_first'] = [{'trial':i, 'action':_SOURCES[t['parameter']], 'reason': t.get('reason')}
                               for i,t in enumerate(report['trials'],1) if t['status'] == 'blocked']
    return baseline
