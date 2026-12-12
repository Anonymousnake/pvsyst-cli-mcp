"""Attach a physical audit to an already-verified native result, preserving the raw output on failure."""
from __future__ import annotations

from pvsyst_auto.engineering.physical_effects import (
    audit_physical_effects, physical_effect_expectations, physical_effect_sfi_variables,
)


def planned_effects(spec, *, native=None):
    expected = physical_effect_expectations(spec, native=native)
    loss_plan = spec.get('loss_model') or {}
    if 'ac_cabling' in loss_plan:
        expected['lv_cable'] = {'configured':loss_plan['ac_cabling']['length_m']>0,'source':'loss_model.ac_cabling'}
    return expected


def effect_variables(variables, spec, *, native=None):
    expected = planned_effects(spec,native=native)
    if 'soiling' in expected:
        variables = [*variables,'viGlobSlg','viSlgLoss']
    return list(physical_effect_sfi_variables(expected,existing=tuple(variables)))


def record_effects(result, csv_path, spec, *, native=None, monofacial_nameplate_kw=None, saved_variant=None):
    """False means no additional review was requested. Unknown signals stay explicitly unverified."""
    try:
        if saved_variant:
            store, project, variant = saved_variant
            native = store.inspect_parameters(project, variant)
        expected = planned_effects(spec,native=native)
        audit = audit_physical_effects(csv_path, expectations=expected, monofacial_nameplate_kw=monofacial_nameplate_kw)
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
        result['physical_effects'] = {'status':'unavailable','reason':str(exc)}
        result.setdefault('warnings',[]).append('Physical response could not be verified. Inspect the original native export')
        return True
    active = audit['effects']
    suspects = [k for k,v in active.items() if v['status']=='suspect']
    unknown = [k for k,v in active.items() if v['status']=='unobservable' and expected.get(k,{}).get('configured') is True]
    nominal = (audit.get('nameplate_check') or {}).get('status')
    if nominal == 'suspect':
        suspects.append('nameplate_check')
    elif nominal == 'unobservable':
        unknown.append('nameplate_check')
    result['physical_effects'] = {**audit,'expectations':expected,'suspect':suspects,'unverified_active':unknown}
    if suspects:
        result.setdefault('warnings',[]).append('Review unexpected native responses for ' + ', '.join(suspects))
    # Missing observability is separate from a contradicted setting or a failed annual simulation.
    result['physical_effects']['verification'] = 'suspect' if suspects else 'incomplete' if unknown else 'checked'
    return bool(suspects)


def control_effects(baseline, candidate, trial):
    """The sensitivity workflow has already compared input fingerprints and electrical identity."""
    if trial['parameter'] != 'backtracking':
        return
    on, off = (candidate, baseline) if trial['value'] else (baseline, candidate)
    from pathlib import Path
    other = Path(off['artifacts']['simulate']['csv'])
    params = {'backtracking':{'configured':True,'control_csv_path':other}}
    report = audit_physical_effects(Path(on['artifacts']['simulate']['csv']), expectations=params)
    trial['paired_backtracking'] = report['effects']['backtracking']
