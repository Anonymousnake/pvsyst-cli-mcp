"""Compare only native, annual, matched runs and keep rejected proposals visible."""
from __future__ import annotations

from copy import deepcopy
from pvsyst_auto.contracts.evidence import ITERATION_SOURCES
import math
from pathlib import Path

from pvsyst_auto.native._budget import simulation_budget
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._iteration_gaps import rank_gaps
from pvsyst_auto.workflows._iteration_screen import _baseline, digest, screen
from pvsyst_auto.workflows._sensitivity import _changes, _identity, _monthly

_ERRORS = (ValueError, KeyError, OSError, RuntimeError, ArithmeticError, TypeError)


def _check_identity(original, current, changes):
    if original['input_hashes'] != current['input_hashes']:
        raise ValueError('Device or weather files changed across candidates')
    if not (changes.keys() & {'modules_per_string','placement_id'}) and original['electrical_design'] != current['electrical_design']:
        raise ValueError('Unrequested electrical reassignment during trial')
    if 'modules_per_string' in changes:
        for key in ('module_count','inverter_count'):
            if current['electrical_design'][key] != original['electrical_design'][key]:
                raise ValueError('Rewiring changed installed equipment quantities')


def _native_score(result, monthly, options):
    metrics = result['metrics']
    grid, capacity = metrics['grid_energy_kwh'], metrics['nominal_dc_power_kw']
    if not (math.isfinite(grid) and math.isfinite(capacity) and capacity>0):
        raise ValueError('Invalid observed output or capacity')
    totals = {k:math.fsum(v) for k,v in monthly[1].items()}
    clipping, shade = None, None
    if 'IL_Pmax' in totals and totals.get('EArray',0)>0:
        clipping = 100*totals['IL_Pmax']/(totals['EArray']+totals['IL_Pmax'])
    if 'GlobShd' in totals and totals.get('GlobInc',0)>0:
        shade = 100*(1-totals['GlobShd']/totals['GlobInc'])
        if not -.01 <= shade <= 100.01:
            raise ValueError('Invalid native shading transmission')
        shade = max(0.,min(shade,100.))
    issues = []
    for field,observed in (('max_clipping_pct',clipping),('max_shading_pct',shade)):
        if field in options:
            if observed is None:
                issues.append({'field':field,'reason':'missing_native_channel'})
            elif observed>options[field]:
                issues.append({'field':field,'reason':'above_limit','observed_pct':observed,'limit_pct':options[field]})
    if options['objective']=='min_clipping' and clipping is None:
        issues.append({'field':'clipping','reason':'missing_native_channel'})
    if metrics.get('diagnostic_flags'):
        issues.append({'field':'native_diagnostics','reason':'unresolved_native_flags'})
    if grid<=0:
        issues.append({'field':'grid_energy','reason':'nonpositive_output'})
    return dict(grid_kwh=grid,nominal_dc_kw=capacity,specific_yield=grid/capacity,clipping_pct=clipping,
                shading_pct=shade,violations=issues,diagnostic_flags=metrics.get('diagnostic_flags',[]),
                csv_sha256=metrics['sha256'],hours=metrics['rows'],year=metrics['year'])


def _rank(row, objective):
    actual = row['native']
    score = -actual['clipping_pct'] if objective=='min_clipping' else actual[objective]
    return (-score,-actual['grid_kwh'],len(row['changes']),row['id'])


def _remedy(pending, source, levels):
    flags = {issue['field'] for issue in source['native']['violations'] if issue['reason']=='above_limit'}
    if not flags:
        return
    def priority(candidate):
        values = {**levels, **candidate['changes']}
        previous = {**levels, **source['changes']}
        single = sum(v != previous[k] for k,v in values.items())==1
        if 'max_shading_pct' in flags:
            return (not single, values.get('backtracking') is False, -values.get('pitch_m',0),candidate['estimate']['ShdBeamLoss_pred_pct'])
        return (not single, -abs(values.get('azimuth',0)), candidate['estimate']['E_Grid_pred_kwh'])
    if pending:
        candidate = min(pending,key=priority)
        pending.remove(candidate)
        candidate['repair'] = {'parent':source['id'],'reasons':sorted(flags),'basis':'Bounded alternative from the original declared grid'}
        pending.insert(0,candidate)


def _blocked(message,dry_run,report):
    return dict(status='blocked',stage='iteration',dry_run=dry_run,native_consumption_verified=False,
                issues=[dict(field='iteration',message=str(message))],iteration=report)


def _compare(store,store_cli,spec,options,run,dry_run,usage,report):
    _baseline(spec,options['axes'])
    preview = run(deepcopy(spec),True)
    if preview.get('status')!='ready':
        report.update(status='baseline_blocked',gaps=rank_gaps(spec,preview,[]))
        return {**preview,'iteration':report},spec
    original = _identity(preview)
    if not preview.get('design_digest'):
        raise ValueError('Baseline lacks a lockable native design digest')
    rows, projects, pending, levels, estimate = screen(store,spec,options,preview)
    from pvsyst_auto.workflows.device_check import _identity as runtime_identity
    runtime = runtime_identity(store_cli.cli)
    report['runtime'] = runtime
    key = digest(['native-iteration-v2',runtime,spec,{k:v for k,v in options.items() if k!='expected_plan_sha256'},
                  preview.get('design_digest'),original,[(r['id'],r.get('spec_sha256')) for r in rows]])
    report.update(metric_sources=dict(ITERATION_SOURCES), estimate_source='estimated_proxy',
                  plan_sha256=key,baseline_levels=levels,screening=estimate,candidates=rows,objective=options['objective'],
                  basis=options['basis'],units={'specific_yield':'kWh/kWp','grid_kwh':'kWh',
                  'clipping_pct':'100*IL_Pmax/(EArray+IL_Pmax)','shading_pct':'100*(1-GlobShd/GlobInc), horizon and near shading'},
                  input_hashes=original['input_hashes'],recommended=None,comparisons=[])
    if options.get('expected_plan_sha256',key)!=key:
        raise ValueError('Inputs, native design or candidate boundaries differ from expected_plan_sha256')
    if dry_run:
        for row in pending[:options['budget']]:
            row['status'] = 'planned'
        report.update(status='planned',gaps=rank_gaps(spec,preview,[]),
                      selection_scope='Only the baseline has native preflight. Alternatives require independent validation.')
        return {**preview,'iteration':report},spec
    winners, reference, baseline, failed, first = [], None, None, 0, None
    while pending and usage['launches']<usage['limit']:
        row = pending.pop(0)
        trial = deepcopy(projects[row['id']])
        before = usage['launches']
        try:
            plan = preview if row['id']=='i000' else run(deepcopy(trial),True)
            if plan.get('status')!='ready':
                row.update(status='blocked',stage=plan.get('stage'),issues=plan.get('issues',[]))
                failed += 1
                continue
            planned = _identity(plan)
            _check_identity(original,planned,row['changes'])
            if not plan.get('design_digest'):
                raise ValueError('Trial lacks a lockable native design digest')
            trial['expected_design_digest'] = plan['design_digest']
            projects[row['id']] = trial
            row.update(status='submitted',design_digest=plan['design_digest'])
            if row['id']!='i000' and any(other.get('design_digest')==row['design_digest'] for other in rows if other is not row):
                row.update(status='skipped',reason='duplicate_native_design')
                continue
            if runtime_identity(store_cli.cli)!=runtime:
                raise ValueError('Native runtime changed before candidate launch')
            result = run(deepcopy(trial),False)
            if first is None:
                first = result
            row.update(native_status=result.get('status'),stage=result.get('stage'))
            if result.get('status') not in ('completed','needs_review') or result.get('native_consumption_verified') is not True:
                row.update(status='failed',issues=result.get('issues',[]))
                failed += 1
                if row['id']=='i000':
                    break
                continue
            current = _identity(result)
            if planned!=current or result.get('design_digest')!=plan['design_digest']:
                raise ValueError('Native execution differs from the confirmed plan')
            monthly = _monthly(result)
            score = _native_score(result,monthly,options)
            row.update(native=score, status='verified' if not score['violations'] else 'outside_limits',
                       csv=Path(result['artifacts']['simulate']['csv']).name)
            if row['id']=='i000':
                baseline,reference = result,monthly
            else:
                if reference is None:
                    raise ValueError('No qualified reference run')
                row['delta'] = _changes(reference,monthly)
                if len(row['changes'])==1 and not row['changes'].keys() & {'placement_id','modules_per_string'}:
                    field, value = next(iter(row['changes'].items()))
                    controls = {k:v for k,v in levels.items() if k!=field}
                    report['comparisons'].append(dict(field=field,baseline_id='i000',trial_id=row['id'],
                        baseline_kwh=baseline['metrics']['grid_energy_kwh'],trial_kwh=score['grid_kwh'],verified=True,
                        control_sha256=digest([key,original,controls,field,monthly[0]]),from_value=levels[field],to_value=value))
            if not score['violations']:
                winners.append((row,result))
            elif options['allow_repairs']:
                _remedy(pending,row,levels)
        except _ERRORS as exc:
            row.update(status='not_comparable' if row['status']=='submitted' or row.get('native') else 'blocked',reason=str(exc))
            failed += 1
            if row['id']=='i000':
                break
        finally:
            row['native_launches'] = usage['launches']-before
    for row in pending:
        row.update(status='skipped',reason='budget_exhausted' if usage['launches']>=usage['limit'] else 'baseline_unavailable')
    report.update(gaps=rank_gaps(spec,baseline or first or preview,report['comparisons']),
                  eligible=len(winners),failed=failed,selection_scope='Best eligible verified native run among submitted alternatives including baseline')
    if runtime_identity(store_cli.cli)!=runtime:
        raise ValueError('Native runtime changed during comparison')
    if not winners:
        report['status'] = 'no_eligible_run'
        return _blocked('No comparable native design met all required limits',False,report),spec
    winners.sort(key=lambda pair:_rank(pair[0],options['objective']))
    for row in rows:
        if row['status'] in ('verified','outside_limits') and fingerprint(store.workspace/'Results'/row['csv'])!=row['native']['csv_sha256']:
            raise ValueError('Native evidence changed before selecting a design')
    row,result = winners[0]
    report.update(status='partial' if failed or pending else 'completed',recommended=row['id'],
                  verified_order=[r['id'] for r,_ in winners])
    return {**result,'iteration':report},projects[row['id']]


def iterate(store, store_cli, spec, options, *, run, dry_run):
    with store.lock, simulation_budget(0 if dry_run else options['budget']) as usage:
        report = {'status':'blocked','budget':options['budget'],'usage':usage,'dry_run':dry_run}
        try:
            return _compare(store,store_cli,spec,options,run,dry_run,usage,report)
        except _ERRORS as exc:
            return _blocked(exc,dry_run,report),spec
