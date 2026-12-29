"""Publish a checked study once and export its original evidence without native work."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import os
import re
from zipfile import ZIP_DEFLATED, ZipFile

from pvsyst_auto.contracts.decision import Ledger, Native, Plan, Row, Study, Usage, Verdict
from ._handover_files import Workspace, delivery_filename
from ._run_receipt import canonical, checksum, document, load_record, paths_by_role, publish, verify_assets


def _token(value):
    if not re.fullmatch('[a-z][a-z0-9_]{0,23}', value):
        raise ValueError('Invalid study or candidate identifier')
    return value


def ledger_runs(ledger):
    study, verdict = ledger['study'], ledger['verdict']
    plan = study['plan']
    request = plan['request']
    if (set(ledger) != Ledger.__required_keys__ or ledger['schema'] != 'decision.v1'
            or set(study) != Study.__required_keys__ or study['phase'] != 'executed'
            or set(plan) != Plan.__required_keys__ or set(study['usage']) != Usage.__required_keys__
            or study['plan_sha256'] != checksum(plan) or plan['baseline_id'] != 'base'
            or set(verdict) != Verdict.__required_keys__
            or (verdict['selected_id'] is not None) != (verdict['status'] == 'recommended')):
        raise ValueError('Invalid executed decision ledger')
    expected = ['base', *[trial['candidate_id'] for trial in request['authorized_variables']]]
    if (len(set(expected)) != len(expected) or [row['candidate_id'] for row in study['candidates']] != expected
            or sorted(plan['order']) != sorted(expected)):
        raise ValueError('Decision rows differ from the authorized alternatives')
    runs, used = {}, set()
    patches = [None, *[trial['changes'] for trial in request['authorized_variables']]]
    for row, patch in zip(study['candidates'], patches):
        key = _token(row['candidate_id'])
        native = row['native']
        if (set(row) != Row.__required_keys__ or row['baseline_id'] != 'base'
                or canonical(row['changes']) != canonical(patch)
                or native is None and row['state'] in ('verified_eligible', 'verified_ineligible')):
            raise ValueError('Missing or inconsistent candidate evidence')
        if native is not None:
            receipt = native['receipt']
            if (set(native) != Native.__required_keys__ or receipt['run_id'] in used
                    or receipt['cli_build'] != plan['cli_build']):
                raise ValueError('Stale or repeated native receipt')
            used.add(receipt['run_id'])
            runs[key] = native
    return runs


def match_record(native, record):
    if (checksum(record) != native['receipt_sha256']
            or canonical(record['receipt']) != canonical(native['receipt'])):
        raise ValueError('Ledger refers to a different historical run record')


def _records(workspace, runs):
    records = {}
    for key, native in runs.items():
        receipt = native['receipt']
        record = load_record(workspace, receipt['manifest_name'])
        match_record(native, record)
        records[key] = record
    return records


def save_ledger(store, *, ledger: Ledger) -> str:
    workspace = Workspace(store.workspace)
    name = delivery_filename(_token(ledger['study']['plan']['request']['study_id']) + '.decision.json', '.json')
    with store.lock:
        runs = ledger_runs(ledger)
        data = canonical(ledger)
        if (workspace.root / 'Results' / name).exists():
            existing, _ = workspace.scan('Results/' + name)
            if existing.sha256 != sha256(data).hexdigest():
                raise ValueError('A different decision is already sealed under this study identifier')
            _records(workspace, runs)
        else:
            publish(workspace, name, data, lambda: _records(workspace, runs))
    return name


def recompute(ledger, csv_paths, observations):
    from pvsyst_auto.engineering.decision import adjudicate

    study = deepcopy(ledger['study'])
    for row in study['candidates']:
        row.update(economics=None, deltas=None)
        if row['candidate_id'] in observations:
            native = row['native']
            for field, observed in observations[row['candidate_id']].items():
                if field in ('peak_kw', 'grid_kwh') and abs(native[field] - observed) <= 1e-6:
                    continue
                native[field] = observed
    return adjudicate(study=study, csv_paths=csv_paths)


def projections(ledger):
    from pvsyst_auto.engineering._decision_report import render_decision

    markdown, table = render_decision(ledger=ledger)
    return {'decision.json': canonical(ledger), 'decision.md': markdown.encode(), 'decision.csv': table.encode()}


def package_inventory(ledger, records, documents):
    runs, assets = [], {}
    for key, record in records.items():
        prefix = f'runs/{key}/'
        data = documents[prefix + 'receipt.json'] = canonical(record)
        runs.append(dict(candidate_id=key, prefix=prefix, receipt_sha256=sha256(data).hexdigest()))
        for item in record['receipt']['files']:
            assets[prefix + item['relative']] = item
    files = [dict(item, relative=member) for member, item in assets.items()]
    files.extend(dict(role='dependency', relative=member, sha256=sha256(data).hexdigest(), bytes=len(data))
                 for member, data in documents.items())
    package = dict(schema='decision.package.v1', ledger_sha256=checksum(ledger), runs=runs,
                   files=sorted(files, key=lambda item: item['relative']))
    documents['package.json'] = canonical(package)
    sums = {item['relative']: item['sha256'] for item in files}
    sums['package.json'] = checksum(package)
    documents['SHA256SUMS'] = ''.join(f'{value}  {name}\n' for name, value in sorted(sums.items())).encode()
    return assets


def _archive(workspace, parent, directory, filename, documents, assets, verify):
    with workspace.staging(parent, directory) as (stage, stream):
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as archive:
            for name, data in documents.items():
                archive.writestr(name, data)
            for member, item in assets.items():
                with archive.open(member, 'w', force_zip64=item['bytes'] >= 2**31) as sink:
                    snap, _ = workspace.scan(item['relative'], sink=sink)
                if snap.sha256 != item['sha256'] or snap.size != item['bytes']:
                    raise ValueError('Bound file changed during export')
        stream.flush()
        os.fsync(stream.fileno())
        size = stream.tell()
        stream.seek(0)
        hasher = sha256()
        while chunk := stream.read(1 << 20):
            hasher.update(chunk)
        stream.close()
        verify()
        workspace.publish(parent, directory, stage, filename)
        return {'sha256': hasher.hexdigest(), 'bytes': size}


def _decision_zip(workspace, manifest, filename, dry_run):
    snap, data = workspace.scan('Results/' + manifest, keep_bytes=True)
    ledger = document(data)
    runs = ledger_runs(ledger)
    if not runs or manifest != _token(ledger['study']['plan']['request']['study_id']) + '.decision.json':
        raise ValueError('Expected an executed study with verified native evidence')
    records = _records(workspace, runs)
    paths = {}
    for key, native in runs.items():
        roles = paths_by_role(native['receipt'])
        if not {'pan', 'ond'} <= roles.keys():
            raise ValueError('Decision replay requires workspace PAN and OND files')
        paths[key] = workspace.root / roles['csv']
    if canonical(recompute(ledger, paths, {})) != data:
        raise ValueError('Decision no longer agrees with the original evidence')
    documents = projections(ledger)
    assets = package_inventory(ledger, records, documents)

    def verify():
        workspace.scan(snap.relative, expected=snap)
        for record in records.values():
            receipt = record['receipt']
            current, _ = workspace.scan('Results/' + receipt['manifest_name'])
            if current.sha256 != checksum(record):
                raise ValueError('Run receipt changed during export')
            verify_assets(workspace, receipt)

    result = dict(package_kind='decision.package.v1', replay_cli_supported=True, package_complete=True,
                  included_files=[*documents, *assets], summary_markdown=documents['decision.md'].decode())
    with workspace.directory('Results') as (parent, directory):
        workspace.require_new(parent, directory, filename)
        if dry_run:
            verify()
        else:
            result.update(_archive(workspace, parent, directory, filename, documents, assets, verify))
    return result


def decision_export(store, manifest_name, output_name, dry_run, *, overrides):
    if not manifest_name.casefold().endswith(('.decision.json', '.run.json')):
        return None
    if overrides:
        raise ValueError('A receipt or decision export cannot accept handover, pricing or attachment overrides')
    filename = delivery_filename(output_name, '.zip')
    workspace = Workspace(store.workspace)
    if manifest_name.endswith('.run.json'):
        from .engineering_delivery import from_receipt

        record = load_record(workspace, manifest_name)
        result = from_receipt(store, workspace, record, filename, dry_run)
        if result['status'] == 'blocked':
            return result
        result['included_files'] = [item['relative'] for item in result['files']]
    else:
        result = _decision_zip(workspace, manifest_name, filename, dry_run)
    return dict(result, status='ready' if dry_run else 'exported', source_manifest=manifest_name,
                native_consumption_verified=True, task_native_consumption_verified=True,
                artifact={'zip': 'Results/' + filename})
