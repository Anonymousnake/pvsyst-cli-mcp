"""Check an engineering delivery or independently rerun a grid revision in a temporary workspace."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
import tempfile
import zipfile

from pvsyst_auto.native.cli import PVsystCLI, PVsystError, result_units
from pvsyst_auto.project.paths import create_isolated_workspace, project_name, variant_id, workspace_file
from pvsyst_auto.results import annual_summary, compare_results, fingerprint, verify_native_csv_context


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
    info = json.loads(archive.read('replay.json'))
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
        info = _check(archive)
        return {'status': 'intact', 'files_checked': len(archive.namelist()) - 1,
                'runs': len(info['runs']), 'archive_sha256': fingerprint(Path(path))}


def _copy_member(archive, ws, folder, name, suffix):
    target = workspace_file(ws, folder, name, suffix)
    with archive.open(folder + '/' + name) as src, target.open('xb') as dst:
        shutil.copyfileobj(src, dst)
    return target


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
    names = [c for c in ('E_Grid', 'EArray', 'GlobInc', 'IL_Pmax', 'EMVTrfL', 'EHVTrfL', 'GlobShd', 'ShdElec') if c in columns]
    changes = compare_results(expected_file, observed_file, names)['summary']
    samples = {k: {f: v[f] for f in ('unit', 'max_abs_delta', 'max_abs_delta_at', 'missing_pairs')} for k, v in changes.items()}
    matched = (all(v is not None and abs(v) <= 1e-6 for v in deltas.values())
               and all(v['complete'] and v['max_abs_delta'] <= 1e-6 for v in changes.values()))
    return {'matched': matched, 'annual_deltas': deltas, 'interval_differences': samples,
            'observed_sha256': actual['sha256'], 'expected_sha256': ref['sha256']}


def replay_package(path, *, cli_path=None, workspace=None, reference_csv=None, reference_build=None,
                   reference_role='baseline', run_index=0):
    """Compare an independent same-build reference or execute the selected grid run. No files are imported in place."""
    if bool(cli_path) == bool(reference_csv) or reference_role not in ('baseline', 'revised'):
        raise ValueError('Select one native CLI or one independent reference CSV and a valid role')
    with zipfile.ZipFile(path) as archive, tempfile.TemporaryDirectory(prefix='pvsyst-replay-') as tmp:
        info = _check(archive)
        if not 0 <= run_index < len(info['runs']):
            raise ValueError('Unknown run index')
        run = info['runs'][run_index]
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
            if not workspace or not run.get('output_definition'):
                raise ValueError('Provide the workspace containing the original site, weather and component files')
            site, met = _dependencies(run, Path(workspace), ws)
            cli = PVsystCLI(cli_path, ws)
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
                definition = run['output_definition']
                sfi = _copy_member(archive, ws, 'Models', run['baseline_sfi'] if base else definition['name'], '.SFI')
                observed = ws / 'Results' / f'replayed_{role}.csv'
                year = metrics['year']
                generic = definition['generic_reference']
                response = cli.run_simulation(project, variant, sfi=sfi, out_csv=observed, met=met, site=site,
                    time_step='hour', start_date=None if generic else f'{year}.01.01',
                    end_date=None if generic else f'{year}.12.31', report_language='en', log_level=3)
                warnings = response.get('warnings') or []
                verify_native_csv_context(observed, {'Project': project, 'Simulation variant': vc,
                                                    'Geographical Site': site.name, 'Weather data': met.name})
            output.append({'role': role, 'warnings': warnings, **_compare(expected, observed, metrics)})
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
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, zipfile.BadZipFile, PVsystError) as exc:
        result = {'status': 'blocked', 'error': str(exc)}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return {'intact': 0, 'matched': 0, 'different': 1, 'blocked': 2}[result['status']]


if __name__ == '__main__':
    raise SystemExit(main())
