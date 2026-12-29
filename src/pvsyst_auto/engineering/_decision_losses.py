"""Read signed native intervals independently of annual summaries and screen scores."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
from pathlib import PurePosixPath

from pvsyst_auto.project.paths import is_reparse_point, safe_filename
from pvsyst_auto.results import IRRAD_UNIT_KIND, fingerprint, interval_energy_factor, iter_result_csv, result_units


class EvidenceError(ValueError):
    """A failed evidence gate with a decision reason code."""


def digest(value):
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return sha256(text.encode()).hexdigest()


def checked_path(root, relative):
    name = PurePosixPath(relative)
    if name.is_absolute() or name.as_posix() != relative or not name.parts:
        raise EvidenceError('evidence_changed')
    path = root
    for part in name.parts:
        path /= safe_filename(part, '')
        if is_reparse_point(path):
            raise EvidenceError('evidence_changed')
    return path


def verify_files(root, receipt):
    if not receipt['association_verified'] or not receipt['native_consumption_verified']:
        raise EvidenceError('history_unbound')
    files, seen = {}, set()
    for ref in receipt['files']:
        path = checked_path(root, ref['relative'])
        key = ref['relative'].casefold()
        if key in seen or path.stat().st_size != ref['bytes'] or fingerprint(path) != ref['sha256']:
            raise EvidenceError('evidence_changed')
        seen.add(key)
        files.setdefault(ref['role'], []).append(path)
    if not files.get('pan') or not files.get('ond'):
        raise EvidenceError('history_unbound')
    if any(len(files.get(role, ())) != 1 for role in ('csv', 'sfi', 'variant', 'met', 'sit', 'manifest', 'project')):
        raise EvidenceError('history_unbound')
    record = checked_path(root, f"Results/{receipt['run_id']}.run.json").read_bytes()
    document = json.loads(record)
    if document.get('receipt') != receipt or digest(document) != sha256(record).hexdigest():
        raise EvidenceError('history_unbound')
    return sha256(record).hexdigest(), {role: paths[0] for role, paths in files.items()}


def inspect_history(root, journal, ledger, expected, outer, request, route, build):
    if expected and ledger.is_file() and journal.is_file():
        saved = json.loads(journal.read_bytes())
        study = json.loads(ledger.read_bytes())['study']
        plan = study['plan']
        for row in study['candidates']:
            row.update(economics=None, deltas=None)
        if (saved.get('study_sha256') == digest(study) and saved.get('outer_sha256') == digest(outer)
                and saved['limit'] == study['usage']['limit'] == request['max_native_simulations']
                and saved['plan_sha256'] == expected == digest(plan) == study['plan_sha256']
                and plan['route'] == route and plan['request'] == request and plan['cli_build'] == build
                and saved['attempts'] == study['usage']['attempts']
                and all(item['outcome'] != 'unknown' for item in saved['attempts'])):
            for row in study['candidates']:
                native = row['native']
                if native and verify_files(root, native['receipt'])[0] != native['receipt_sha256']:
                    raise EvidenceError('evidence_changed')
            return study
    raise EvidenceError('unreconciled_launch')


def _diagnoses(totals, signal):
    losses = []

    def add(kind, channel, value, unit, denominator, finding):
        losses.append(dict(signal=kind, channel=channel, value=value, unit=unit,
                           denominator=denominator, finding=finding))

    for key in ('IL_Pmax', 'IL_Imax', 'OhmLoss'):
        if key in totals and 'EArray' in totals:
            denominator = totals['EArray'] + totals[key]
            if denominator <= 0 or totals[key] < 0:
                raise EvidenceError('inconsistent_results')
            kind = 'dc_ohmic' if key == 'OhmLoss' else key
            add(kind, key, 100 * totals[key] / denominator, '%', f'EArray+{key}',
                f"{totals[key]:.12g} kWh of {denominator:.12g} kWh; excludes grid curtailment")
    if 'GlobShd' in totals:
        reference = 'GlobHrz' if 'GlobHrz' in totals else 'GlobInc'
        if totals.get(reference, 0) > 0:
            add('shading', 'GlobShd', 100 * (1 - totals['GlobShd'] / totals[reference]), '%', reference,
                'Near shading' if reference == 'GlobHrz' else 'Combined horizon and near shading')
    if signal == 'tilt' and 'GlobInc' in totals:
        add('tilt', 'GlobInc', totals['GlobInc'], 'kWh/m²', None, 'Plane-of-array irradiation')
    if not any(item['signal'] == signal for item in losses):
        raise EvidenceError('required_channel_missing')
    if 'EGrdLim' in totals:
        add(signal, 'EGrdLim', totals['EGrdLim'], 'kWh', None, 'Grid curtailment, not inverter clipping')
    return losses


def intervals(files, grid, signal):
    path = files['csv']
    units = result_units(path, strict=True)
    register = 'E_Grid' if grid['point'] == 'injection' else 'EOutInv'
    required = {'GlobHor', 'E_Grid', register}
    if signal in ('IL_Pmax', 'IL_Imax'):
        required.update(('IL_Pmax', 'IL_Imax', 'EArray'))
        lines = files['sfi'].read_text(encoding='utf-8-sig').splitlines()
        variables = [line.split('=', 1)[1].split(',') for line in lines if line.strip().startswith('VarIdentWr=')]
        if len(variables) != 1 or not {'viIL_Pmax', 'viIL_Imax'} <= set(variables[0]):
            raise EvidenceError('required_channel_missing')
    if not required <= units.keys():
        raise EvidenceError('required_channel_missing')
    scales = {}
    for key in units.keys() & (required | {'IL_Pmax', 'IL_Imax', 'EArray', 'OhmLoss', 'EGrdLim',
                                          'GlobShd', 'GlobHrz', 'GlobInc', 'EOutInv'}):
        unit = units[key]
        factor = IRRAD_UNIT_KIND.get(unit, (None,))[0] if key.startswith('Glob') else interval_energy_factor(unit, 60)
        if not factor:
            raise EvidenceError('required_channel_missing')
        scales[key] = factor
    totals = dict.fromkeys(scales, 0.0)
    clock, weather = sha256(), sha256()
    peak, excess, count = -math.inf, 0, 0
    for headers, row in iter_result_csv(path, strict=True):
        if not count:
            indices = {key: headers.index(key) for key in scales}
            expected = datetime(row[0].year, 1, 1)
            end = datetime(row[0].year + 1, 1, 1)
        if row[0] != expected:
            raise EvidenceError('inconsistent_results')
        clock.update(expected.isoformat().encode())
        expected += timedelta(hours=1)
        for key, index in indices.items():
            if not isinstance(row[index], (float, int)) or not math.isfinite(row[index]):
                raise EvidenceError('required_channel_missing')
            totals[key] += row[index] * scales[key]
        weather.update(float(row[indices['GlobHor']] * scales['GlobHor']).hex().encode() + b'\n')
        power = row[indices[register]] * scales[register]
        peak = max(peak, power)
        excess += power > grid['limit_kw'] + 1e-9
        count += 1
    if not count or expected != end:
        raise EvidenceError('required_channel_missing')
    if not all(math.isfinite(value) for value in totals.values()):
        raise EvidenceError('inconsistent_results')
    return dict(rows=count, step_minutes=60, grid_kwh=totals['E_Grid'], peak_kw=peak, excess_hours=excess,
                point=grid['point'], register=register, limit_kw=grid['limit_kw'], timebase_sha256=clock.hexdigest(),
                weather_sha256=weather.hexdigest(), losses=_diagnoses(totals, signal))
