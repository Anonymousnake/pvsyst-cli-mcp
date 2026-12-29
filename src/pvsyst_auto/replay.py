"""Check an engineering delivery or independently rerun a grid revision in a temporary workspace."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile

from pvsyst_auto.engineering.comparison import compare_replay_outputs
from pvsyst_auto.native.cli import PVsystCLI, PVsystError, result_units
from pvsyst_auto.project.paths import create_isolated_workspace, project_name, publish_new, variant_id, workspace_file
from pvsyst_auto.results import (
    SUPPORTED_ANNUAL_STEPS, RegularResultCsv, annual_summary, fingerprint, is_full_result_year, verify_native_csv_context,
)
from pvsyst_auto.workflows._native_revision_inputs import (
    _unique_object, check_sfi_columns, require_completed_dispatch, sfi_definition,
)


_COMPONENTS = {'ComposPV/PVmodules': '.pan', 'ComposPV/Inverters': '.ond', 'Sites': '.sit', 'Meteo': '.met'}


def _hash(stream):
    digest = hashlib.sha256()
    for buf in iter(lambda: stream.read(1 << 20), b''):
        digest.update(buf)
    return digest.hexdigest()


def _check(archive):
    names = archive.namelist()
    if len({n.casefold() for n in names}) != len(names) or 'replay.json' not in names:
        raise ValueError('Missing replay manifest or ambiguous archive members')
    if archive.getinfo('replay.json').file_size > 32 * 1024 * 1024:
        raise ValueError('Replay manifest exceeds 32 MiB')
    info = json.loads(archive.read('replay.json'), object_pairs_hook=_unique_object)
    if info.get('schema') != 2 or not info.get('runs'):
        raise ValueError('Require a schema 2 delivery with recorded runs')
    sources, attachments = info['source_artifacts_sha256'], info['attachment_sha256']
    expected = {**sources, **attachments}
    if (set(sources).intersection(attachments) or 'replay.json' in expected
            or set(names) != set(expected) | {'replay.json'}
            or not {'differences.md', 'summary.md', 'inputs.md'} <= set(attachments)):
        raise ValueError('Delivery contents do not match the manifest')
    for name, digest in expected.items():
        if '\\' in name or ':' in name or any(part in ('', '.', '..') for part in name.split('/')):
            raise ValueError('Invalid delivery member name')
        with archive.open(name) as stream:
            if _hash(stream) != digest:
                raise ValueError(f'Changed delivery file: {name}')
    for run in info['runs']:
        project, variant = project_name(run['project']), variant_id(run['variant'])
        for name in (project, f'{Path(project).stem}.{variant}'):
            if sources.get('Projects/' + name) != run['working_files_sha256'][name]:
                raise ValueError(f'Project binding mismatch: {name}')
        if definition := run.get('output_definition'):
            if sources.get('Models/' + definition['name']) != definition['sha256']:
                raise ValueError('Unbound output definition')
            for name in (definition['name'], run.get('baseline_sfi')):
                if name is None:
                    continue
                if 'Models/' + name not in sources:
                    raise ValueError('Missing recorded SFI')
                sfi = sfi_definition(archive.read('Models/' + name), name)
                if (sfi['time_step'] != definition.get('time_step', 'hour')
                        or sfi['variables'] != list(dict.fromkeys(definition['variables']))):
                    raise ValueError('Recorded SFI variables or time step differ from the delivered definition')
        if run.get('baseline_mode') == 'simulated_in_isolated_project':
            baseline = f"{Path(project).stem}.{variant_id(run['baseline_variant'])}"
            if (sources.get('Projects/' + baseline) != run['working_files_sha256'][baseline]
                    or sources.get('Results/' + run['baseline_csv']) != run['baseline_csv_sha256']):
                raise ValueError('Unbound baseline data')
        metrics = run.get('revised_metrics') or {}
        if metrics.get('sha256') and sources.get('Results/' + run['csv']) != metrics['sha256']:
            raise ValueError('Revised CSV disagrees with the run')
    return info


def check_archive(path):
    """Check every recorded byte. This does not authenticate the sender or prove a simulation ran."""
    with zipfile.ZipFile(path) as archive:
        if {'package.json', 'decision.json'} & set(archive.namelist()):
            from pvsyst_auto.workflows._decision_replay import check_decision
            return check_decision(archive, Path(path))
        if 'manifest.json' in archive.namelist():
            return _native_replay(archive)
        info = _check(archive)
        return {'status': 'intact', 'files_checked': len(archive.namelist()) - 1,
                'runs': len(info['runs']), 'archive_sha256': fingerprint(Path(path))}


def _copy_member(archive, ws, folder, name, suffix):
    target = workspace_file(ws, folder, name, suffix)
    with archive.open(folder + '/' + name) as src, target.open('xb') as dst:
        shutil.copyfileobj(src, dst)
    return target


def _inventory(archive):
    names = [item.filename for item in archive.infolist() if not item.is_dir()]
    if (len(set(map(str.casefold, names))) != len(names) or 'SHA256SUMS' not in names
            or archive.getinfo('manifest.json').file_size > 32 * 1024 * 1024):
        raise ValueError('Require an unambiguous handover manifest and SHA256SUMS')
    raw = archive.read('manifest.json')
    manifest = json.loads(raw, object_pairs_hook=_unique_object)
    if manifest['schema'] not in ('pvsyst.engineering_delivery.v1', 'pvsyst.native_revision_handover.v1'):
        raise ValueError('Require one native handover manifest')
    files = {item['relative']: item for item in manifest['files']}
    if (len(files) != len(manifest['files']) or set(names) != files.keys() | {'manifest.json', 'SHA256SUMS'}
            or files.keys() & {'manifest.json', 'SHA256SUMS'}):
        raise ValueError('Delivery members (including the supplied SFI) differ from the inventory')
    sums = {'manifest.json': hashlib.sha256(raw).hexdigest()}
    for name, item in files.items():
        if '\\' in name or ':' in name or any(part in ('', '.', '..') for part in name.split('/')):
            raise ValueError('Invalid handover member name')
        with archive.open(name) as stream:
            sums[name] = _hash(stream)
        if sums[name] != item['sha256'] or archive.getinfo(name).file_size != item['bytes']:
            raise ValueError(f'Changed handover file: {name}')
    expected = ''.join(f'{digest}  {name}\n' for name, digest in sorted(sums.items())).encode()
    if archive.read('SHA256SUMS') != expected:
        raise ValueError('Handover SHA256SUMS mismatch')
    roles = {}
    for entry in manifest['coverage']:
        role = entry['role']
        if role not in ('project', 'native_variant', 'sfi', 'site', 'meteo', 'csv', 'PAN', 'OND'):
            continue
        if entry['state'] == 'external_reference' and role in ('PAN', 'OND'):
            continue
        member = entry.get('relative')
        if (entry['state'] != 'included' or member not in files or entry.get('sha256') != sums[member]
                or entry.get('bytes') != files[member]['bytes']):
            raise ValueError(f'Missing or mismatched {role} inventory binding')
        roles.setdefault(role, []).append(member)
    for role in ('sfi', 'project', 'native_variant', 'csv', 'site', 'meteo'):
        if len(roles.get(role, ())) != 1:
            raise ValueError(f'Require exactly one included {role} role in the handover')
    if manifest['package_complete'] is not True or manifest['missing_required']:
        raise ValueError('Resolve missing required handover inputs before replay')
    return manifest, roles


def _recorded_clock(path, definition):
    reader = RegularResultCsv(path)
    check_sfi_columns(definition, reader.units)
    first = None
    for stamp, row, _ in reader.iter_rows():
        if first is None:
            first = stamp
            headers = reader.headers
            if (headers[1:] != list(reader.units) or len(set(map(str.casefold, headers))) != len(headers)
                    or not all(reader.units.values())):
                raise ValueError('Require unique native columns and explicit units')
        if not all(map(math.isfinite, row[1:])):
            raise ValueError('Missing or nonfinite delivered CSV samples')
    step = reader.step_minutes
    if step not in SUPPORTED_ANNUAL_STEPS or (step == 60) != (definition['time_step'] == 'hour'):
        raise ValueError('SFI time step differs from the delivered CSV')
    if not is_full_result_year(first, stamp, step):
        raise ValueError('Require a complete annual CSV for native replay')
    definition.update(columns=list(reader.units), units=reader.units, step_minutes=int(step))
    return first.year


def _native_plan(archive, workspace, manifest, roles):
    identity = manifest.get('design_identity', manifest)
    project, variant = project_name(identity['project']), variant_id(identity['variant'])
    selected = f'{Path(project).stem}.{variant}'
    if roles['project'] != ['Projects/' + project] or roles['native_variant'] != ['Projects/' + selected]:
        raise ValueError('Project or variant disagrees with the handover identity')
    paths = {}
    for role, folder, suffix in (('sfi', 'Models', '.SFI'), ('csv', 'Results', '.csv'), ('site', 'Sites', '.SIT'),
                                 ('meteo', 'Meteo', '.MET'), ('project', 'Projects', '.PRJ'),
                                 ('native_variant', 'Projects', '.' + variant), ('PAN', 'ComposPV/PVmodules', '.PAN'),
                                 ('OND', 'ComposPV/Inverters', '.OND')):
        for member in roles.get(role, ()):
            if not member.startswith(folder + '/'):
                raise ValueError(f'Invalid handover folder for {role}')
            paths[role] = _copy_member(archive, workspace, folder, member[len(folder) + 1:], suffix)
    definition = sfi_definition(paths['sfi'].read_bytes(), paths['sfi'].name)
    year = _recorded_clock(paths['csv'], definition)
    recorded = manifest.get('output_definition', {})
    generic = recorded.get('generic_reference', year == 1990)
    definition['generic_reference'] = generic
    if (type(generic) is not bool or generic and year != 1990 or year != identity.get('year', year)
            or any(recorded.get(key, value) != value for key, value in definition.items())):
        raise ValueError('SFI, units or simulation year differ from the recorded output definition')
    context = {'Project': project, 'Simulation variant': selected, 'Geographical Site': paths['site'].name,
               'Weather data': paths['meteo'].name}
    if verify_native_csv_context(paths['csv'], context) != manifest['native_csv_context']:
        raise ValueError('Delivered CSV context differs from the manifest')
    request = dict(project=project, variant=variant, sfi_name=definition['name'], time_step=definition['time_step'],
                   site_name=paths['site'].name, met_name=paths['meteo'].name,
                   start_date='' if generic else f'{year}.01.01', end_date='' if generic else f'{year}.12.31')
    return paths, definition, year, request


def _native_replay(archive, *, cli_path=None, reference_csv=None, output_csv=None, inverter_limit=None):
    result = {'status': 'blocked', 'stage': 'preflight', 'safe_to_correct': True, 'native_dispatched': False}
    try:
        manifest, roles = _inventory(archive)
        if manifest['run_status'] not in ('completed', 'needs_review') or manifest['native_consumption_verified'] is not True:
            return {**result, 'safe_to_correct': False,
                    'error': 'Unverified or pending source run; resolve its status before replay. Do not retry.'}
        with tempfile.TemporaryDirectory(prefix='pvsyst-handover-') as temporary:
            workspace = create_isolated_workspace(Path(temporary))
            paths, definition, year, request = _native_plan(archive, workspace, manifest, roles)
            result.update(replay_request=request, output_definition=definition, year=year,
                          files_checked=len(manifest['files']), archive_sha256=fingerprint(Path(archive.filename)))
            result['tilt_revision_inputs'] = {
                'source_project': request['project'], 'source_variant': request['variant'], 'year': year,
                'changes': {'tilt': 2}, 'declarations': {'tilt_mode': 'per_slope_increment',
                    'sfi_name': definition['name'], 'sfi_sha256': definition['sha256']}}
            limit = manifest.get('physical_checks', {}).get('inverter_output_check', {}).get('max_active_kw')
            if inverter_limit is None and limit is not None:
                inverter_limit = {'max_active_kw': limit, 'source': 'Checked handover inverter_output_check'}
            if inverter_limit is not None and 'EOutInv' not in definition['columns']:
                raise ValueError('A limit verdict requires recorded EOutInv; grid power is not a substitute')
            if not cli_path and not reference_csv:
                return {**result, 'status': 'intact', 'safe_to_correct': False}
            if reference_csv:
                observed = Path(reference_csv)
            else:
                if output_csv and Path(output_csv).exists():
                    raise ValueError('Choose a new replay CSV; never overwrite a previous run')
                observed = workspace / 'Results' / ('replay_' + paths['csv'].name)
                native = PVsystCLI(cli_path, workspace, max_transient_retries=0)
                build = native.version()
                if manifest.get('cli_version', build) != build:
                    raise ValueError('Native executable build differs from the recorded run')
                result.update(stage='simulation', safe_to_correct=False, native_dispatched=True, cli_build=build)
                response = native.run_simulation(request['project'], request['variant'], sfi=paths['sfi'],
                    out_csv=observed, site=paths['site'], met=paths['meteo'], time_step=request['time_step'],
                    start_date=request['start_date'] or None, end_date=request['end_date'] or None,
                    report_language='en', log_level=3)
                require_completed_dispatch(response)
                result['warnings'] = response.get('warnings') or []
                if fingerprint(paths['sfi']) != definition['sha256']:
                    raise ValueError('Delivered SFI changed during replay')
            result['stage'] = 'comparison'
            verify_native_csv_context(observed, manifest['native_csv_context'])
            result.update(compare_replay_outputs(paths['csv'], observed))
            if inverter_limit is not None:
                from pvsyst_auto.engineering.inverter_output import audit_inverter_output
                result['inverter_output_check'] = audit_inverter_output(observed, limit=inverter_limit, year=year)
            if output_csv:
                publish_new(Path(output_csv), observed.read_bytes())
                result['csv'] = str(output_csv)
            result.update(status='matched' if result['matched'] else 'different', stage='completed',
                          review_required=not result['matched'] or bool(result.get('warnings'))
                          or result.get('inverter_output_check', {}).get('status') not in (None, 'within_limit')
                          or manifest['run_status'] == 'needs_review')
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, csv.Error,
            zipfile.BadZipFile, PVsystError, subprocess.TimeoutExpired) as exc:
        result['error'] = str(exc)
        if result['native_dispatched']:
            result['recovery'] = 'Do not retry: native execution may have consumed a run. Review its evidence first.'
    return result


def _dependencies(run, workspace, ws):
    if run.get('unresolved_database_references'):
        raise ValueError('Unresolved native database references prevent independent replay')
    weather = {}
    for dep in run['inputs']:
        folder, name = dep['folder'], dep['name']
        if folder not in _COMPONENTS:
            raise ValueError(f'Unsupported grid dependency {folder}')
        source = workspace_file(workspace, folder, name, _COMPONENTS[folder])
        target = workspace_file(ws, folder, name, _COMPONENTS[folder])
        if not target.exists():
            shutil.copyfile(source, target)
        if fingerprint(target) != dep['sha256']:
            raise ValueError(f'Input digest mismatch: {name}')
        if folder in ('Sites', 'Meteo'):
            if folder in weather:
                raise ValueError('Ambiguous site or weather input')
            weather[folder] = target
    return weather['Sites'], weather['Meteo']


def _compare(expected_file, observed_file, metrics):
    year, dc = metrics['year'], metrics['nominal_dc_power_kw']
    ref = annual_summary(expected_file, year, dc)
    actual = annual_summary(observed_file, year, dc)
    keys = ('rows', 'grid_energy_kwh', 'array_energy_kwh', 'clipping_loss_kwh', 'pr_percent',
            'incident_irradiation_kwh_m2', 'mv_transformer_loss_kwh', 'hv_transformer_loss_kwh')
    deltas = {}
    for key in keys:
        if key in ref:
            if key not in metrics or not math.isclose(ref[key], metrics[key], abs_tol=1e-6, rel_tol=0):
                raise ValueError(f'Recorded {key} differs from the packaged CSV')
            deltas[key] = actual[key] - ref[key] if key in actual else None
    columns = result_units(expected_file, strict=True)
    names = [name for name in ('E_Grid', 'EOutInv', 'EArray', 'GlobInc', 'IL_Pmax', 'EMVTrfL', 'EHVTrfL',
                               'GlobShd', 'ShdElec') if name in columns]
    comparison = compare_replay_outputs(expected_file, observed_file, names)
    matched = comparison['matched'] and all(value is not None and abs(value) <= 1e-6 for value in deltas.values())
    return {**comparison, 'matched': matched, 'annual_deltas': deltas,
            'observed_sha256': actual['sha256'], 'expected_sha256': ref['sha256']}


def replay_package(path, *, cli_path=None, workspace=None, reference_csv=None, reference_build=None,
                   reference_role='baseline', run_index=0, output_csv=None, inverter_limit=None):
    """Compare an independent same-build reference or execute the selected grid run. No files are imported in place."""
    if bool(cli_path) == bool(reference_csv) or reference_role not in ('baseline', 'revised'):
        raise ValueError('Select one native CLI or one independent reference CSV and a valid role')
    with zipfile.ZipFile(path) as archive, tempfile.TemporaryDirectory(prefix='pvsyst-replay-') as tmp:
        if {'package.json', 'decision.json'} & set(archive.namelist()):
            if (not cli_path or workspace is not None or reference_build is not None or reference_role != 'baseline'
                    or run_index != 0 or output_csv is not None or inverter_limit is not None):
                raise ValueError('Decision replay requires only the original CLI build, without overrides')
            from pvsyst_auto.workflows._decision_replay import replay_decision
            return replay_decision(archive, Path(tmp), cli_path, PVsystCLI, _recorded_clock)
        if 'manifest.json' in archive.namelist() and run_index == 0:
            return _native_replay(archive, cli_path=cli_path, reference_csv=reference_csv,
                                  output_csv=output_csv, inverter_limit=inverter_limit)
        if output_csv or inverter_limit is not None:
            raise ValueError('Output copy and inverter checks require a single native handover ZIP')
        info = _check(archive)
        if not 0 <= run_index < len(info['runs']):
            raise ValueError('Unknown run index')
        run = info['runs'][run_index]
        if run.get('status') not in ('completed', 'needs_review') or run.get('native_output_checked') is not True:
            return {'status': 'blocked', 'stage': 'preflight', 'safe_to_correct': False, 'native_dispatched': False,
                    'error': 'Unverified or pending source run; resolve its status before replay. Do not retry.'}
        if not (run.get('revised_metrics') or {}).get('complete_year') or not run.get('cli_build'):
            raise ValueError('Independent replay requires an annual grid revision and a recorded CLI build')
        ws = create_isolated_workspace(Path(tmp))
        project = project_name(run['project'])
        paired = run.get('baseline_mode') == 'simulated_in_isolated_project'
        if reference_csv:
            if reference_build != run['cli_build']:
                raise ValueError('Reference build must equal the recorded CLI build')
            if reference_role == 'baseline' and not paired:
                raise ValueError('No bound baseline was simulated in this package')
            roles = [reference_role]
        else:
            if not run.get('output_definition') or paired and not run.get('baseline_sfi'):
                raise ValueError('Require the recorded SFI for every selected native run')
            if not workspace:
                raise ValueError('Provide the workspace containing the original site, weather and component files')
            site, met = _dependencies(run, Path(workspace), ws)
            cli = PVsystCLI(cli_path, ws, max_transient_retries=0)
            if cli.version() != run['cli_build']:
                raise ValueError('Native executable build differs from the recorded run')
            _copy_member(archive, ws, 'Projects', project, '.PRJ')
            roles = ['baseline', 'revised'] if paired else ['revised']
        output = []
        for role in roles:
            base = role == 'baseline'
            metrics = run[role + '_metrics']
            csv_name = run['baseline_csv' if base else 'csv']
            expected = _copy_member(archive, ws, 'Results', csv_name, '.csv')
            variant = variant_id(run['baseline_variant' if base else 'variant'])
            warnings = []
            definition = run['output_definition']
            name = run['baseline_sfi'] if base else definition['name']
            recorded = sfi_definition(archive.read('Models/' + name), name)
            units = result_units(expected, strict=True)
            recorded.update(columns=list(units), units=units)
            if reference_csv:
                observed = Path(reference_csv)
                context = {'Geographical Site' if a['folder'] == 'Sites' else 'Weather data': a['name']
                           for a in run['inputs'] if a['folder'] in ('Sites', 'Meteo')}
                if len(context) != 2:
                    raise ValueError('Missing site or weather binding')
                verify_native_csv_context(observed, context)
            else:
                vc = f'{Path(project).stem}.{variant}'
                _copy_member(archive, ws, 'Projects', vc, '.' + variant)
                sfi = _copy_member(archive, ws, 'Models', name, '.SFI')
                observed = ws / 'Results' / f'replayed_{role}.csv'
                year = metrics['year']
                generic = definition['generic_reference']
                response = cli.run_simulation(project, variant, sfi=sfi, out_csv=observed, met=met, site=site,
                    time_step=recorded['time_step'], start_date=None if generic else f'{year}.01.01',
                    end_date=None if generic else f'{year}.12.31', report_language='en', log_level=3)
                require_completed_dispatch(response)
                warnings = response.get('warnings') or []
                verify_native_csv_context(observed, {'Project': project, 'Simulation variant': vc,
                                                    'Geographical Site': site.name, 'Weather data': met.name})
            output.append({'role': role, 'warnings': warnings, 'output_definition': recorded,
                           **_compare(expected, observed, metrics)})
        return {'status': 'matched' if all(r['matched'] for r in output) else 'different',
                'mode': 'declared_reference' if reference_csv else 'isolated_native_run',
                'cli_build': run['cli_build'], 'run_index': run_index, 'comparisons': output,
                'review_required': bool(info['review_required'] or any(r['warnings'] or not r['matched'] for r in output))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--cli', type=Path, help='Run the installed PVsystCLI in a fresh temporary workspace')
    mode.add_argument('--reference-csv', type=Path, help='Compare a separately prepared native CSV')
    parser.add_argument('--workspace', type=Path)
    parser.add_argument('--reference-build')
    parser.add_argument('--reference-role', choices=('baseline', 'revised'), default='baseline')
    parser.add_argument('--run-index', type=int, default=0)
    args = parser.parse_args()
    try:
        if args.cli or args.reference_csv:
            result = replay_package(args.package, cli_path=args.cli, workspace=args.workspace, reference_csv=args.reference_csv,
                                    reference_build=args.reference_build, reference_role=args.reference_role, run_index=args.run_index)
        else:
            result = check_archive(args.package)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, csv.Error,
            subprocess.TimeoutExpired, zipfile.BadZipFile, PVsystError) as exc:
        result = {'status': 'blocked', 'error': str(exc)}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    if 'verdict_matched' in result:
        return 0 if result['matched'] else 1
    return {'intact': 0, 'matched': 0, 'different': 1, 'blocked': 2}[result['status']]


if __name__ == '__main__':
    raise SystemExit(main())
