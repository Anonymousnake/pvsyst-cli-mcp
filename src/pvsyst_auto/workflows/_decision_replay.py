"""Validate a closed decision bundle, then replay all of its native rows in clean workspaces."""
from __future__ import annotations

from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import stat

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.contracts.decision import ReplayResult
from pvsyst_auto.engineering.comparison import compare_replay_outputs
from pvsyst_auto.project.paths import create_isolated_workspace
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import RegularResultCsv, fingerprint, verify_native_csv_context
from ._decision_delivery import ledger_runs, match_record, package_inventory, projections, recompute
from ._design_grid_limit import verify_saved_limit
from ._handover_files import Workspace, delivery_filename
from ._native_revision_inputs import require_completed_dispatch, sfi_definition
from ._run_receipt import canonical, checksum, document, paths_by_role, verify_assets, verify_record


def _read(archive, name):
    if name not in archive.namelist() or archive.getinfo(name).file_size > 32 * 1024 * 1024:
        raise ValueError('Missing or oversized decision metadata')
    return document(archive.read(name))


def _verify(archive):
    seen = set()
    for info in archive.infolist():
        name = info.filename
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (name.casefold() in seen or info.orig_filename != name or kind not in (0, stat.S_IFREG)
                or info.external_attr & 0x410 or any(delivery_filename(part, '') != part for part in name.split('/'))):
            raise ValueError('Ambiguous or unsafe decision package member')
        seen.add(name.casefold())
    package = _read(archive, 'package.json')
    ledger = _read(archive, 'decision.json')
    runs = ledger_runs(ledger)
    if package.get('schema') != 'decision.package.v1' or not runs:
        raise ValueError('Require a decision package with native runs')
    records = {}
    for key, native in runs.items():
        record = _read(archive, f'runs/{key}/receipt.json')
        match_record(native, record)
        roles = verify_record(record, native['receipt']['manifest_name'])
        if not {'pan', 'ond'} <= roles.keys():
            raise ValueError('Missing native component files')
        records[key] = record
    documents = projections(ledger)
    assets = package_inventory(ledger, records, documents)
    if set(archive.namelist()) != documents.keys() | assets.keys():
        raise ValueError('Decision archive has missing or unrecorded files')
    for name, data in documents.items():
        if archive.getinfo(name).file_size != len(data) or archive.read(name) != data:
            raise ValueError('Decision projection or inventory mismatch: ' + name)
    for member, item in assets.items():
        hasher = sha256()
        with archive.open(member) as source:
            while chunk := source.read(1 << 20):
                hasher.update(chunk)
        if hasher.hexdigest() != item['sha256'] or archive.getinfo(member).file_size != item['bytes']:
            raise ValueError('Changed decision asset: ' + member)
    return ledger, runs, records


def check_decision(archive, path):
    ledger, runs, _ = _verify(archive)
    return dict(status='intact', files_checked=len(archive.namelist()) - 1, runs=len(runs),
                ledger_sha256=checksum(ledger), archive_sha256=fingerprint(path))


def _saved_facts(store, manifest, record):
    receipt, spec = record['receipt'], record['effective_request']
    project, variant = receipt['project'], receipt['variant']
    if receipt['operation'] != 'design':
        from pvsyst_auto.engineering.comparison import build_project_handoff
        from ._revision_delivery import _saved_inputs_match

        handoff = manifest['input_handoff']
        current = build_project_handoff(store, project=project, variant=variant, declarations=handoff.get('declarations'))
        if current['status'] == 'blocked' or not _saved_inputs_match(current['saved'], handoff['saved']):
            raise ValueError('Replayed project differs from the saved native handoff')
        return
    evidence = manifest.get('design_evidence') or {}
    saved = evidence.get('saved_readback')
    if saved is None:
        return
    pan, ond = (evidence['components'][kind]['name'] for kind in ('PAN', 'OND'))
    plan = manifest['capacity_plan']
    if spec['scope'] == 'ground_sheds':
        from ._spatial_evidence import ground_readback
        actual = ground_readback(store, project, variant, spec, plan, manifest['utility_summary'], pan, ond)
    else:
        from ._fixed_design import check_fixed_readback
        checked = {}
        rows = plan.get('subarray_allocations')
        if rows is None:
            rows = [dict(n_mod_serie=plan['series_modules'], n_string_ch=plan['string_count'],
                         n_inverter=plan['inverter_count'], n_inv_mppt=plan['inverter_count'] * plan['mppt_per_inverter'])]
        check_fixed_readback(store, project, variant, tilt=spec['tilt'], azimuth=spec['azimuth'], pan=pan, ond=ond,
                             rows=rows, losses=spec.get('losses') or {}, evidence=checked,
                             albedo=spec.get('monthly_albedo'), planes=spec.get('fixed_planes'))
        actual = checked['saved_readback']
    if actual != saved:
        raise ValueError('Native readback differs from the recorded design')


def _prepare(archive, root, key, native, clock, record):
    receipt = native['receipt']
    roles = paths_by_role(receipt)
    workspace = create_isolated_workspace(root / key)
    for item in receipt['files']:
        relative = item['relative']
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(f'runs/{key}/{relative}') as source, target.open('xb') as output:
            shutil.copyfileobj(source, output)
    paths = {role: workspace / path for role, path in roles.items()}
    manifest = json.loads(paths['manifest'].read_bytes())
    metrics = manifest['metrics']
    request = manifest.get('request', {})
    project = manifest.get('working_project') or request.get('new_project')
    variant = manifest.get('working_variant') or manifest.get('variant') or request.get('variant')
    if (manifest['status'] not in ('completed', 'needs_review') or manifest['stage'] != 'completed'
            or manifest['native_consumption_verified'] is not True
            or project != receipt['project'] or variant != receipt['variant'] or manifest.get('dry_run')
            or any(manifest['working_files'][paths[role].name] != fingerprint(paths[role])
                   for role in ('project', 'variant'))
            or metrics['sha256'] != fingerprint(paths['csv']) or metrics['complete_year'] is not True
            or metrics.get('rows', native['rows']) != native['rows']
            or abs(metrics['grid_energy_kwh'] - native['grid_kwh']) > 1e-6
            or abs(metrics.get('nominal_dc_power_kw', native['dc_kwp']) - native['dc_kwp']) > 1e-6
            or manifest.get('cli_version', receipt['cli_build']) != receipt['cli_build']):
        raise ValueError('Original run disposition or native evidence differs')
    definition = sfi_definition(paths['sfi'].read_bytes(), paths['sfi'].name)
    year = clock(paths['csv'], definition)
    recorded = manifest.get('output_definition', {})
    calendar = manifest.get('meteo_calendar') or manifest.get('plan', {}).get('meteo_calendar') or {}
    generic = recorded.get('generic_reference', calendar.get('coverage') == 'generic_reference')
    if receipt['operation'] == 'house' and receipt['year'] == 1990:
        generic = False
    if (type(generic) is not bool or definition['step_minutes'] != 60 or native['step_minutes'] != 60
            or recorded.get('sha256', definition['sha256']) != definition['sha256']
            or year != (1990 if generic else receipt['year']) or metrics['year'] != year):
        raise ValueError('Native annual clock differs from the receipt')
    context = {'Project': receipt['project'], 'Simulation variant': paths['variant'].name,
               'Geographical Site': paths['sit'].name, 'Weather data': paths['met'].name}
    verify_native_csv_context(paths['csv'], context)
    store = VariantStore(workspace, ComponentStore(workspace))
    requested = {'point': native['point'], 'limit_kw': native['limit_kw']}
    verify_saved_limit(store, receipt['project'], receipt['variant'], {'requested': requested})
    _saved_facts(store, manifest, record)
    verify_assets(Workspace(workspace), receipt)
    request = dict(sfi=paths['sfi'], site=paths['sit'], met=paths['met'], time_step=definition['time_step'],
                   start_date=None if generic else f'{year}.01.01', end_date=None if generic else f'{year}.12.31',
                   report_language='en', log_level=3)
    dispatch = manifest['runs'][-1]['native'] if receipt['operation'] == 'house' else manifest.get('run', {})
    require_completed_dispatch(dispatch)
    return workspace, paths['csv'], context, request, bool(dispatch.get('warnings'))


def _measure(path, native):
    reader = RegularResultCsv(path)
    register = {'injection': 'E_Grid', 'inverter': 'EOutInv'}[native['point']]
    if register != native['register'] or not {'E_Grid', register} <= reader.units.keys():
        raise ValueError('Missing point-specific hourly output')
    grid, peak, excess = [], -math.inf, 0
    for _, row, _ in reader.iter_rows():
        value = reader.cell_kwh_opt(row, 'E_Grid', 1)
        power = reader.cell_kwh_opt(row, register, 1)
        if value is None or power is None:
            raise ValueError('Missing hourly power or grid energy')
        grid.append(value)
        peak = max(peak, power)
        excess += power > native['limit_kw'] + 1e-9
    return dict(rows=len(grid), step_minutes=int(reader.step_minutes), grid_kwh=math.fsum(grid),
                peak_kw=peak, excess_hours=excess)


def replay_decision(archive, root, cli_path, cli_type, clock) -> ReplayResult:
    ledger, runs, records = _verify(archive)
    prepared = {}
    approval = ledger['study']['plan']['request']['grid_evidence']
    for key, native in runs.items():
        if any(native[field] != approval[field] for field in ('point', 'limit_kw')):
            raise ValueError('Recorded control differs from the approved grid point')
        workspace, expected, context, request, warned = _prepare(archive, root, key, native, clock, records[key])
        if (workspace / 'Results' / 'decision_replay.csv').exists():
            raise ValueError('Replay output collides with a recorded file')
        cli = cli_type(cli_path, workspace, max_transient_retries=0)
        if cli.version() != native['receipt']['cli_build']:
            raise ValueError('Receiver CLI build differs from the original execution')
        prepared[key] = workspace, cli, expected, context, request, warned
    results, issues, paths, observations = [], [], {}, {}
    for key, native in runs.items():
        workspace, cli, expected, context, request, warned = prepared[key]
        receipt = native['receipt']
        observed = workspace / 'Results' / 'decision_replay.csv'
        response = cli.run_simulation(receipt['project'], receipt['variant'], out_csv=observed, **request)
        require_completed_dispatch(response)
        verify_assets(Workspace(workspace), receipt)
        verify_native_csv_context(observed, context)
        comparison = compare_replay_outputs(expected, observed)
        values = _measure(observed, native)
        sent, actual = native['grid_kwh'], values['grid_kwh']
        delta = actual - sent
        relative = 100 * abs(delta) / abs(sent) if sent else None
        matched = (comparison['exact_match'] and bool(response.get('warnings')) == warned
                   and values['rows'] == native['rows']
                   and values['step_minutes'] == native['step_minutes'] and values['excess_hours'] == 0
                   and native['excess_hours'] == 0 and abs(values['peak_kw'] - native['peak_kw']) <= 1e-6
                   and abs(delta) <= 1e-6 and (round(relative, 4) == 0 if sent else delta == 0))
        if not matched:
            issues.append(f'{key}: native output or limit differs')
        results.append(dict(candidate_id=key, matched=matched, grid_kwh=actual, delta_kwh=delta,
                            relative_error_pct=relative, excess_hours=values['excess_hours']))
        paths[key] = observed
        observations[key] = values
    rebuilt = recompute(ledger, paths, observations)
    verdict_matched = canonical(rebuilt) == canonical(ledger)
    if not verdict_matched:
        issues.append('Recomputed decision rows, economics or verdict differ')
    return dict(matched=not issues, ledger_sha256=checksum(ledger), runs=results,
                verdict_matched=verdict_matched, replay_launches=len(results), issues=issues)
