"""Synchronous, metered native studies. Only the adjudicator decides the outcome."""
from __future__ import annotations

from copy import deepcopy
import json
import math
from subprocess import TimeoutExpired

from pvsyst_auto.contracts.decision import Execute, Reason, Receipt, Request, Route, Study
from pvsyst_auto.engineering._decision_losses import (
    EvidenceError, checked_path, digest, inspect_history, intervals, verify_files,
)
from pvsyst_auto.native._budget import LaunchJournal, simulation_budget
from pvsyst_auto.native.errors import PVsystError
from pvsyst_auto.project.paths import is_reparse_point, project_path
from pvsyst_auto.results import fingerprint
from ._decision_plan import assess, check_locks, confirm_prediction, saved_facts, targets


def _row(trial):
    return dict(candidate_id=trial['candidate_id'] if trial else 'base', baseline_id='base',
                changes=trial['changes'] if trial else None, derived_changes=[], state='screened_only',
                screen=dict(method='baseline' if not trial else 'geometry', rank=None, estimate_kwh=None,
                            basis='Existing native reference' if not trial else 'Awaiting preflight'),
                native=None, economics=None, deltas=None, constraint_checks=[], launch_ids=[], reason_codes=[],
                evidence_refs=[trial['basis']] if trial else [])


def _check(row, kind, field, observed, required, source=None, status='passed'):
    row['constraint_checks'].append(dict(kind=kind, field=field, observed=str(observed)[:500],
                                         required=str(required)[:500], source=source, status=status))


def _stop(study, row, reason):
    if reason not in study['blockers']:
        study['blockers'].append(reason)
    row['reason_codes'].append(reason)
    if not row['native'] and row['state'] != 'failed':
        row['state'] = 'not_comparable'


def _saved(store, target, grid, year, watch):
    try:
        return saved_facts(store, target, grid, year, watch)
    except (KeyError, TypeError) as error:
        raise EvidenceError('required_channel_missing') from error


def _read(store, study, row, receipt, target, year, watch, predictions, actual, metrics=None):
    plan = study['plan']
    request = plan['request']
    grid = request['grid_evidence']
    ident = row['candidate_id']
    if (receipt['project'], receipt['variant'], receipt['year'], receipt['cli_build']) != (*target, year, plan['cli_build']):
        raise EvidenceError('history_unbound')
    record_hash, files = verify_files(store.workspace, receipt)
    if files['variant'] != project_path(store.workspace, *target) or files['project'] != project_path(store.workspace, target[0]):
        raise EvidenceError('history_unbound')
    for ref in receipt['files']:
        watch[store.workspace / ref['relative']] = ref['sha256']
    if plan['route'] == 'design':
        for role, key in (('sit', 'sit_name'), ('met', 'met_name'), ('pan', 'PAN'), ('ond', 'OND')):
            if role in ('sit', 'met') and files[role].name.casefold() != predictions[ident]['/weather/' + key].casefold():
                raise EvidenceError('evidence_changed')
            if fingerprint(files[role]) != predictions[ident]['/inputs/' + key]:
                raise EvidenceError('evidence_changed')
    watch[store.workspace / 'Results' / f"{receipt['run_id']}.run.json"] = record_hash
    observed = _saved(store, target, grid, year, watch)
    if ident in predictions:
        confirm_prediction(plan['route'], request, predictions[ident], observed, actual.get('base'))
    else:
        check_locks(request, observed)
    actual[ident] = observed
    native = intervals(files, grid, request['signal'])
    if metrics and (not metrics.get('complete_year') or metrics.get('step_minutes') != 60
                    or metrics.get('rows') != native['rows'] or metrics.get('sha256') != fingerprint(files['csv'])
                    or not math.isclose(native['grid_kwh'], metrics.get('grid_energy_kwh', math.nan), rel_tol=1e-9, abs_tol=1e-6)):
        raise EvidenceError('inconsistent_results')
    base = study['candidates'][0]['native']
    if base:
        for key in ('weather_sha256', 'timebase_sha256'):
            if base[key] != native[key]:
                raise EvidenceError('inconsistent_results')
        for role in ('met', 'sit'):
            if next(ref['sha256'] for ref in base['receipt']['files'] if ref['role'] == role) != fingerprint(files[role]):
                raise EvidenceError('evidence_changed')
    native.update(receipt=receipt, receipt_sha256=record_hash, dc_kwp=observed['/installed_dc_kw'],
                  ac_kw=observed['/installed_ac_kw'])
    row.update(native=native, state='verified_eligible')
    _check(row, 'native', 'saved wiring and controls', digest(observed), 'bound native readback')
    kind = 'grid_injection' if grid['point'] == 'injection' else 'grid_terminal'
    _check(row, kind, native['register'], native['peak_kw'], grid['limit_kw'], grid['approval'],
           'failed' if native['excess_hours'] else 'passed')
    if native['excess_hours']:
        row['state'] = 'verified_ineligible'
        raise EvidenceError('ac_excess')
    if ident == 'base' and not any(loss['signal'] == request['signal'] and loss['channel'] != 'EGrdLim'
                                   and loss['value'] > 0 for loss in native['losses']):
        raise EvidenceError('inconsistent_results')


def _preview(store, outer, execute, study, names, predictions, watch, actual):
    request = study['plan']['request']
    trials = [None, *request['authorized_variables']]
    before = actual.get('base')
    ranked = []
    for trial, row in zip(trials, study['candidates']):
        ident = row['candidate_id']
        if not trial and before:
            predictions[ident] = before
            continue
        target = names[ident]
        if project_path(store.workspace, target[0]).exists() or project_path(store.workspace, *target).exists():
            raise EvidenceError('plan_mismatch')
        preview, _ = execute(*target, deepcopy(row['changes']), True)
        if preview.get('status') != 'ready':
            issues = str(preview.get('issues') or preview.get('stage') or 'Preflight blocked')
            hard = ('must be divisible', 'exceeds inverter VAbsMax', 'exceeds module VMaxIEC', 'overlapping collectors')
            exclusion = next((message for message in hard if message in issues), None)
            if trial and exclusion:
                row.update(state='infeasible')
                row['screen']['basis'] = 'Native preflight: ' + exclusion
                ranked.append((True, 0, row))
                continue
            _stop(study, row, 'grid_conflict' if 'limit' in issues.lower() else 'unsupported_scope')
            if not trial:
                return
            ranked.append((True, 0, row))
            continue
        try:
            facts = predictions[ident] = assess(store, outer, request, trial, row, preview, before, watch)
        except EvidenceError as error:
            _stop(study, row, str(error))
            if not trial:
                return
            ranked.append((True, 0, row))
            continue
        if not trial:
            before = facts
            continue
        _check(row, 'permission', 'changes', 'exact patch', 'authorized leaves', trial['basis'])
        score = row['screen']['estimate_kwh']
        if score is None and request['signal'] in ('IL_Pmax', 'IL_Imax'):
            score = -facts['/dc_ac_ratio']
        if row['screen']['method'] == 'electrical':
            _check(row, 'electrical', 'DC/AC', facts['/dc_ac_ratio'], 'Voltage, terminals and integer loading')
        ranked.append((False, -(score or 0), row))
    ordered = sorted(ranked, key=lambda item: item[:2])
    for rank, (_, _, row) in enumerate(ordered, 1):
        row['screen']['rank'] = rank
    study['plan']['order'] = ['base', *(row['candidate_id'] for _, _, row in ordered)]


def run_study(store, cli, *, route: Route, outer: dict, request: Request, baseline: Receipt | None,
              execute: Execute, preflight: list[Reason], dry_run: bool) -> Study:
    request = deepcopy(request)
    expected = request.pop('expected_plan_sha256', None)
    request.setdefault('baseline_receipt', None)
    request.setdefault('cost_evidence', None)
    rows = [_row(None), *map(_row, request['authorized_variables'])]
    by_id = {row['candidate_id']: row for row in rows}
    limit = request['max_native_simulations']
    usage = dict(limit=limit, launches=0, remaining=limit, attempts=[], reused_run_ids=[], verified_count=0,
                 usable_count=0, operator_active_minutes=None, machine_wait_minutes=None)
    blockers = list(preflight)
    plan = dict(route=route, request=request, outer_sha256=digest(outer), baseline_id='base',
                baseline_sha256=None, cli_build=cli.version(), evidence_hashes=[], order=list(by_id))
    study = dict(phase='preview' if dry_run else 'executed', plan=plan, candidates=rows, usage=usage, blockers=blockers)
    watch, predictions, actual = {}, {}, {}
    row = rows[0]
    grid = request['grid_evidence']
    if not grid:
        blockers.append('grid_unproven')
    elif outer.get('inverter_limit') and (grid['point'] != 'inverter' or
                                         outer['inverter_limit']['max_active_kw'] != grid['limit_kw']):
        blockers.append('grid_conflict')
    if len(rows) == 1:
        blockers.append('authorization_missing')
    if baseline and (route != 'revision' or request['baseline_receipt'] != f"{baseline['run_id']}.run.json"):
        blockers.append('history_unbound')
    if route == 'revision' and not baseline:
        blockers.append('history_unbound' if request['baseline_receipt'] else 'baseline_pending')
    for lock in request['locked_constraints']:
        row['evidence_refs'].append(lock['basis'])
    if grid:
        row['evidence_refs'].append(grid['approval'])

    journal = None

    def guard(project=None):
        if dry_run or 'plan_sha256' not in study:
            raise EvidenceError('unreconciled_launch')
        if digest(plan) != expected or cli.version() != plan['cli_build']:
            raise EvidenceError('plan_mismatch')
        if journal and (is_reparse_point(journal.path) or json.loads(journal.path.read_bytes()) != journal.record):
            raise EvidenceError('unreconciled_launch')
        if any(is_reparse_point(path) or fingerprint(path) != value for path, value in watch.items()):
            raise EvidenceError('evidence_changed')
        if project and project == target[0]:
            observed = _saved(store, target, grid, outer['year'], {})
            confirm_prediction(route, request, predictions[ident], observed, actual.get('base'))

    names = targets(route, outer, request)
    with store.lock, simulation_budget(limit) as budget:
        budget['guard'] = guard
        try:
            stem = f"Results/{request['study_id']}"
            journal_path = checked_path(store.workspace, stem + '.attempts.json')
            ledger_path = checked_path(store.workspace, stem + '.decision.json')
            if journal_path.exists() or ledger_path.exists():
                if dry_run or blockers:
                    raise EvidenceError('unreconciled_launch')
                try:
                    return inspect_history(store.workspace, journal_path, ledger_path, expected, outer,
                                           request, route, plan['cli_build'])
                except (KeyError, TypeError, json.JSONDecodeError) as error:
                    raise EvidenceError('unreconciled_launch') from error
            if not blockers and baseline:
                _read(store, study, row, baseline, names['base'], outer['year'], watch, predictions, actual)
                usage['reused_run_ids'].append(baseline['run_id'])
                plan['baseline_sha256'] = row['native']['receipt_sha256']
                if not math.isclose(outer['nominal_dc_power_kw'], row['native']['dc_kwp'], abs_tol=.0005):
                    raise EvidenceError('inconsistent_results')
            if not blockers:
                _preview(store, outer, execute, study, names, predictions, watch, actual)
            planned = [(item['derived_changes'], item['screen'], item['state']) for item in rows]
            plan['outer_sha256'] = digest([outer, names, predictions, planned])
            plan['evidence_hashes'] = sorted(set(watch.values()))
            study['plan_sha256'] = digest(plan)
            if dry_run:
                blockers.append('preview_only')
            elif not blockers and expected != study['plan_sha256']:
                blockers.append('plan_mismatch')
            if not blockers:
                guard()
                journal = LaunchJournal(journal_path, expected, usage, budget)
                for ident in plan['order']:
                    row = by_id[ident]
                    if row['native'] or row['state'] == 'infeasible':
                        continue
                    if budget['launches'] >= limit:
                        blockers.append('budget_exhausted')
                        break
                    guard()
                    journal.row = row
                    target = names[ident]
                    try:
                        result, receipt = execute(*target, deepcopy(row['changes']), False)
                    except (PVsystError, TimeoutExpired):
                        journal.finish(target[0], False)
                        raise
                    guard()
                    journal.finish(target[0], bool(receipt))
                    if (not row['launch_ids'] and receipt) or any(item['outcome'] == 'unknown' for item in usage['attempts']):
                        raise EvidenceError('unreconciled_launch')
                    if not receipt:
                        row['state'] = 'failed'
                        _check(row, 'native', 'stage', result.get('stage'), 'completed native run', status='failed')
                        raise EvidenceError('run_failed')
                    if result.get('status') not in ('completed', 'needs_review') or receipt['operation'] != route:
                        raise EvidenceError('history_unbound')
                    _read(store, study, row, receipt, target, outer['year'], watch, predictions, actual, result.get('metrics'))
                    guard()
        except EvidenceError as error:
            _stop(study, row, str(error))
        except (PVsystError, TimeoutExpired):
            row['state'] = 'failed'
            _stop(study, row, 'run_failed')
        except (OSError, json.JSONDecodeError):
            _stop(study, row, 'evidence_changed')
        except ValueError:
            _stop(study, row, 'inconsistent_results')
        if any(item['outcome'] == 'unknown' for item in usage['attempts']) and 'unreconciled_launch' not in blockers:
            blockers.append('unreconciled_launch')
        study.setdefault('plan_sha256', digest(plan))
        usage['launches'] = budget['launches']
        usage['remaining'] = limit - usage['launches']
        usage['verified_count'] = sum(item['native'] is not None for item in rows)
        usage['usable_count'] = sum(item['state'] == 'verified_eligible' for item in rows[1:])
        if journal and 'unreconciled_launch' not in blockers and 'evidence_changed' not in blockers:
            journal.seal(digest(study), digest(outer))
        return study
