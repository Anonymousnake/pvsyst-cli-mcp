"""Capture native provenance once, without reconstructing a request from today's defaults."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import get_args

from pvsyst_auto.contracts.decision import FileRef, Operation, Receipt, Role, RunRecord
from pvsyst_auto.project.paths import variant_id
from pvsyst_auto.results import RegularResultCsv
from ._handover_files import Workspace, delivery_filename, digest
from ._handover_inputs import Inventory, collect_run
from ._input_resolution import binding_digest
from ._job_targets import receipt_name
from ._native_revision_inputs import _unique_object


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def checksum(value):
    return sha256(canonical(value)).hexdigest()


def document(data):
    value = json.loads(data, object_pairs_hook=_unique_object)
    if not isinstance(value, dict) or canonical(value) != data:
        raise ValueError('Expected a canonical decision document')
    return value


def publish(workspace, name, data, verify):
    with workspace.directory('Results') as (parent, directory):
        workspace.require_new(parent, directory, name)
        with workspace.staging(parent, directory) as (stage, stream):
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            verify()
            workspace.publish(parent, directory, stage, name)


def _pointers(value, path=''):
    if isinstance(value, (list, dict)):
        for key, item in (enumerate(value) if isinstance(value, list) else value.items()):
            pointer = path + '/' + str(key).replace('~', '~0').replace('/', '~1')
            yield pointer
            yield from _pointers(item, pointer)


def _binding(source):
    if source is None:
        return None
    if (set(source) != {'base', 'extension'} or not isinstance(source['base'], list) or len(source['base']) != 8
            or source['extension'] is not None and (
                not isinstance(source['extension'], list) or len(source['extension']) != 3)):
        raise ValueError('Invalid original source binding')
    return binding_digest(source)


def paths_by_role(receipt):
    paths, seen = {}, set()
    for item in receipt['files']:
        relative, role = item['relative'], item['role']
        if (set(item) != FileRef.__required_keys__ or relative.casefold() in seen or role not in get_args(Role)
                or any(delivery_filename(part, '') != part for part in relative.split('/'))
                or '/' not in relative or type(item['bytes']) is not int or item['bytes'] <= 0):
            raise ValueError('Invalid native file reference')
        if role not in ('source', 'dependency'):
            folder, suffix = _LOCATIONS[role]
            if relative.rsplit('/', 1)[0] != folder or not relative.lower().endswith(suffix):
                raise ValueError('Unexpected native asset location')
        digest(item['sha256'])
        seen.add(relative.casefold())
        if role in ('project', 'variant', 'sfi', 'csv', 'manifest', 'met', 'sit', 'pdf', 'scene') and role in paths:
            raise ValueError('Ambiguous native file role')
        paths[role] = relative
    project = receipt['project']
    variant = variant_id(receipt['variant'])
    if (paths['project'] != 'Projects/' + project or paths['variant'] != f'Projects/{project[:-4]}.{variant}'
            or not {'sfi', 'csv', 'manifest', 'met', 'sit'} <= paths.keys()):
        raise ValueError('Missing or inconsistent native run identity')
    return paths


_LOCATIONS = {'project': ('Projects', '.prj'), 'variant': ('Projects', ''), 'sit': ('Sites', '.sit'),
              'sfi': ('Models', '.sfi'), 'csv': ('Results', '.csv'), 'manifest': ('Results', '.json'),
              'met': ('Meteo', '.met'), 'scene': ('UserData', '.pvc2'), 'pdf': ('Results', '.pdf'),
              'pan': ('ComposPV/PVmodules', '.pan'), 'ond': ('ComposPV/Inverters', '.ond')}


def verify_record(record, name):
    receipt = record['receipt']
    original, effective = record['original_request'], record['effective_request']
    if (set(record) != RunRecord.__required_keys__ or set(receipt) != Receipt.__required_keys__
            or receipt['schema'] != 'decision.run.v1' or receipt['operation'] not in ('design', 'house', 'revision')
            or receipt['manifest_name'] != name or receipt_name(receipt['project']) != name
            or receipt['run_id'] + '.run.json' != name or receipt['association_verified'] is not True
            or receipt['native_consumption_verified'] is not True or not isinstance(receipt['cli_build'], str)
            or not receipt['cli_build'].strip() or not isinstance(original, dict) or not isinstance(effective, dict)
            or type(receipt['year']) is not int or effective['new_project'] != receipt['project']
            or effective['year'] != receipt['year'] or original.get('new_project', receipt['project']) != receipt['project']
            or original.get('year', receipt['year']) not in (None, receipt['year'])
            or receipt['request_sha256'] != checksum(original) or receipt['resolved_sha256'] != checksum(effective)
            or receipt['binding_sha256'] != _binding(record['source_binding'])
            or record['supplied_fields'] != sorted(_pointers(original))
            or receipt['input_sha256'] != checksum({key: val for key, val in receipt.items() if key != 'input_sha256'})):
        raise ValueError('Invalid or stale native receipt')
    if receipt['design_digest'] is not None:
        digest(receipt['design_digest'])
    return paths_by_role(receipt)


def verify_assets(workspace, receipt):
    for item in receipt['files']:
        snap, _ = workspace.scan(item['relative'])
        if (snap.sha256, snap.size) != (item['sha256'], item['bytes']):
            raise ValueError('Changed receipt asset: ' + snap.relative)


def load_record(workspace, name):
    if not re.fullmatch(r'[a-z][a-z0-9_]{0,23}\.run\.json', name):
        raise ValueError('Expected a bare run receipt filename')
    _, data = workspace.scan('Results/' + name, keep_bytes=True)
    record = document(data)
    verify_record(record, name)
    verify_assets(workspace, record['receipt'])
    return record


def load_receipt(store, *, manifest_name: str) -> Receipt:
    try:
        with store.lock:
            return load_record(Workspace(store.workspace), manifest_name)['receipt']
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError('Missing or invalid native run receipt') from exc


def _inventory(store, workspace, result, effective, operation):
    inventory = Inventory(workspace)
    artifacts = result.get('artifacts') or {}
    locator = artifacts.get('simulate', artifacts).get('manifest')
    snap, data = inventory.add('manifest', 'Results', locator, '.json', capture=True)
    if not snap:
        raise ValueError('Missing original run manifest')
    if operation == 'revision':
        from .revision import load_engineering_run
        native = load_engineering_run(store, Path(locator).name, project=effective['new_project'],
                                      variant=effective['new_variant'])
        if native['operation'] != 'engineering_revision':
            raise ValueError('Expected a completed native revision')
    else:
        native = json.loads(data, object_pairs_hook=_unique_object)
    if any(run.get('native_consumption_verified') is not True or run.get('status') not in ('completed', 'needs_review')
           or run.get('dry_run') for run in (result, native)):
        raise ValueError('Require a verified completed native execution')
    request = native.get('request', {})
    if operation == 'house':
        effective = request
    project = native.get('working_project') or request['new_project']
    variant = native.get('working_variant') or native.get('variant') or request['variant']
    model = {**native, 'working_project': project, 'working_variant': variant}
    if operation == 'design':
        model['selected'] = result.get('selected', {})
    identity, _, _, _, _ = collect_run(inventory, model, effective)
    aliases = {'native_variant': 'variant', 'site': 'sit', 'meteo': 'met', 'PAN': 'pan', 'OND': 'ond',
               'source_variant': 'dependency', 'component_source': 'source'}
    files = []
    for entry in inventory.coverage:
        if entry['state'] not in ('included', 'source_projected'):
            continue
        asset, _ = inventory.snapshots[entry['relative'].casefold()]
        role = aliases.get(entry['role'], entry['role'])
        files.append(dict(role=role, relative=asset.relative, sha256=asset.sha256, bytes=asset.size))
        if role == 'csv':
            if result['metrics']['sha256'] != asset.sha256:
                raise ValueError('Native CSV association differs from the original execution')
            next(RegularResultCsv(workspace.root / asset.relative).iter_rows())
    if identity['historical_binding_status'] != 'verified_run_hashes':
        raise ValueError('Missing original project, variant or CSV fingerprints')
    return identity, native, effective, files


def save_receipt(store, *, operation: Operation, original: dict, effective: dict, result: dict,
                 source_binding: dict | None) -> Receipt:
    workspace = Workspace(store.workspace)
    with store.lock:
        identity, native, effective, files = _inventory(store, workspace, result, effective, operation)
        report = (native.get('design_evidence') or {}).get('source_report') or {}
        if report.get('binding_sha256') and not report.get('device_check'):
            if report['binding_sha256'] != _binding(source_binding):
                raise ValueError('Original source binding differs from the executed design')
        if source_binding:
            base = source_binding['base']
            known = {item['relative'].casefold(): item for item in files}
            for source in [base[1], *base[6]]:
                if not source or not source.get('path'):
                    continue
                path = source['path'].replace('\\', '/')
                if any(delivery_filename(part, '') != part for part in path.split('/')):
                    raise ValueError('Invalid source path')
                snap, _ = workspace.scan(path)
                if snap.sha256 != source['sha256']:
                    raise ValueError('Original design source changed')
                if path.casefold() not in known:
                    known[path.casefold()] = dict(role='source', relative=path, bytes=snap.size, sha256=snap.sha256)
            files = list(known.values())
        name = receipt_name(identity['project'])
        receipt = dict(schema='decision.run.v1', operation=operation, run_id=name[:-9], manifest_name=name,
                       project=identity['project'], variant=identity['variant'], year=effective['year'],
                       cli_build=native.get('cli_version') or result.get('cli_version'), files=files,
                       request_sha256=checksum(original), resolved_sha256=checksum(effective),
                       binding_sha256=_binding(source_binding), design_digest=identity['design_digest'],
                       native_consumption_verified=True, association_verified=True)
        receipt['input_sha256'] = checksum(receipt)
        record = dict(receipt=receipt, original_request=original, effective_request=effective,
                      source_binding=source_binding, supplied_fields=sorted(_pointers(original)))
        verify_record(record, name)
        if (workspace.root / 'Results' / name).exists():
            if canonical(load_record(workspace, name)) != canonical(record):
                raise ValueError('Receipt already belongs to a different execution')
        else:
            publish(workspace, name, canonical(record), lambda: verify_assets(workspace, receipt))
        return receipt


def record_success(store, cli, operation, spec, effective, result, report):
    if result.get('native_consumption_verified') is not True or result.get('status') not in ('completed', 'needs_review'):
        return
    if 'artifacts' not in result and result.get('stage') != 'completed' and not (result.get('metrics') or {}).get('sha256'):
        return
    build = result.get('cli_version') or result.get('preview', {}).get('native', {}).get('version')
    original = spec.model_dump(mode='json', exclude_unset=True)
    receipt = save_receipt(store, operation=operation, original=original, effective=effective,
                           result={**result, 'cli_version': build or cli.version()},
                           source_binding=getattr(report, 'source_binding', None))
    result['run_receipt'] = receipt['manifest_name']
