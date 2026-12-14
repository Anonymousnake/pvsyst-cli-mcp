"""Device evidence remains separate from manufacturer authenticity and project performance."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
import threading

from pvsyst_auto.components.qualification import diagnostic_wiring, module_check, refit_candidate, select_pair
from pvsyst_auto.project.paths import is_reparse_point, publish_new, safe_filename, workspace_file
from pvsyst_auto.workflows._device_probe import evaluate_probe, run_probe

_CACHE = OrderedDict()
_LOCK = threading.Lock()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(',',':')).encode()).hexdigest()


def _identity(executable):
    version = None
    if os.name == 'nt':
        from pvsyst_auto.native._winlaunch import _file_version
        version = '.'.join(map(str, _file_version(executable) or ()))
    hashes = {}
    for file in (executable, executable.with_name('version.dll')):
        if file.is_file():
            digest = hashlib.sha256()
            with file.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1048576), b''):
                    digest.update(chunk)
            hashes[file.name] = digest.hexdigest()
    if executable.name not in hashes:
        raise ValueError('Native executable is not available')
    return {'file_version':version, 'sha256':hashes}


def _targets(store, name):
    path = store._path('PAN', safe_filename(name, '.PAN', 180))
    meta = workspace_file(store.workspace, 'Results', name+'.sources.json', '.json')
    if store.builtin and store._path('PAN',name,'builtin').exists():
        raise ValueError('A refit must not shadow a library PAN')
    if is_reparse_point(store.workspace/'Results') or is_reparse_point(store.workspace/'Results'/meta.name):
        raise ValueError('Refit metadata requires a regular Results directory')
    for target in (path, meta):
        if target.exists() or is_reparse_point(target) or any(p.name.casefold()==target.name.casefold() for p in target.parent.glob('*')):
            raise ValueError('Refit target already exists. Choose a distinct PAN name')
    return path, meta


def _publish(store, raw, refit, key):
    with store.lock:
        path, meta = _targets(store, refit['name'])
        record = {**refit, 'probe_key':key, 'source_evidence':{'classification':'unverified',
                  'artifact_origin':'synthesis', 'engineering_grade_eligible':False,
                  'field_status':{k:'fitted' for k in refit['changes']},
                  'limitations':['Silicon fit from caller-cited STC and coefficients. Confirm manufacturer data.']}}
        contents = json.dumps(record, indent=2, allow_nan=False).encode()
        meta.parent.mkdir(exist_ok=True)
        path.parent.mkdir(exist_ok=True)
        publish_new(meta, contents)
        try:
            publish_new(path, raw)
        except BaseException:
            if not is_reparse_point(meta) and meta.read_bytes() == contents:
                meta.unlink()
            raise
        refit.update(published=True, evidence=meta.name)


def _run(cli, components, spec, options, dry_run, result):
    selected, files, fields = select_pair(components, spec, options)
    originals = dict(selected)
    tolerance = options['stc_tolerance_pct']
    module = module_check(files['PAN'], fields['PAN'], selected['PAN']['model'], tolerance)
    result.update(selected=selected, module=module)
    refit = None
    if name := options.get('refit_pan_name'):
        _targets(components, name)
        if spec.get('purpose')=='as_built' or selected['PAN']['origin'] in ('series_proxy','generic'):
            raise ValueError('Locked or substitute equipment cannot be refitted')
        candidate, changes = refit_candidate(files['PAN'],fields['PAN'],module)
        info = components._inspect('PAN',candidate)
        components._require_valid(info,complete=True)
        refit = dict(name=name, parent=selected['PAN']['name'], parent_sha256=selected['PAN']['sha256'],
                     sha256=info['sha256'], basis=options['refit_basis'], changes=changes, published=False)
        files['PAN'] = candidate
        selected['PAN'] = {**selected['PAN'],'name':name,'sha256':info['sha256'],'library':'candidate',
                           'origin':'datasheet','source_claim':None,'reconstructed':True}
        module = module_check(candidate, fields['PAN'],selected['PAN']['model'],tolerance)
        result.update(refit=refit,original_module=result['module'],module=module)
    circuit = diagnostic_wiring(fields['PAN'],fields['OND'],options)
    runtime = _identity(cli.cli) if options['mode']!='inspect' else None
    key = _digest(['pvqual-1',runtime,selected,refit,circuit,tolerance])
    result.update(circuit=circuit, key=key, runtime=runtime, cache_hit=False,
                  scope='Front-side DC / AC diagnostic fixture. Unobserved limits and field yield are outside this check.')
    if options.get('expected_key',key)!=key:
        raise ValueError('Equipment, conditions or runtime differ from expected_key')
    issues = list(module['issues'])
    if options['mode']=='inspect' or dry_run:
        result['status'] = 'inspected' if options['mode']=='inspect' else 'planned'
    else:
        # Bounded private cache. No caller-supplied result, shared disk state or writable workspace can attest a pass.
        address = (str(components.workspace), key)
        with _LOCK:
            cached = _CACHE.get(address) if options['cache'] else None
        raw = cached if cached is not None else run_probe(cli,selected,files,circuit)
        result['cache_hit'] = cached is not None
        probe = evaluate_probe(raw,circuit,fields['PAN'],selected['OND']['specs'],tolerance)
        result['native'] = probe
        issues += probe['issues']
        if _identity(cli.cli) != runtime or select_pair(components,spec,options)[0] != originals:
            raise ValueError('Device source or runtime changed during qualification')
        if not issues:
            if refit:
                _publish(components,files['PAN'],refit,key)
            if options['cache'] and len(raw)<=1048576:
                with _LOCK:
                    _CACHE[address] = raw
                    _CACHE.move_to_end(address)
                    if len(_CACHE)>32:
                        _CACHE.popitem(last=False)
            result.update(status='qualified', native_verified=True)
    if issues:
        result.update(status='blocked',issues=[{'field':'device_check','message':s} for s in issues])


def qualify(cli, store, spec, options, dry_run):
    result = {'status':'blocked','stage':'device_check','mode':options['mode'],'issues':[],
              'dry_run':dry_run,'native_verified':False}
    try:
        if options['mode']=='require' and (spec.get('zones') or spec.get('scope')=='stand_alone' or
                                          spec.get('variant_policy')=='independent'):
            raise ValueError('Require the exact pair separately for each grid design')
        _run(cli, store.components,spec,options,dry_run,result)
    except (ValueError, KeyError, OSError, RuntimeError, ArithmeticError, UnicodeError) as exc:
        result.update(status='blocked',issues=[{'field':'device_check', 'message':str(exc)}])
    return result


def bind_check(store, spec, report, check):
    if report is None:
        from pvsyst_auto.workflows.design_facts import resolve_design_facts
        _, report = resolve_design_facts(store.workspace,{})
    pair = check['selected']
    for role, kind in (('module','PAN'),('inverter','OND')):
        spec[role] = {'file_name':pair[kind]['name']}
    report['device_check'] = {'key':check['key'], 'sha256':{k:v['sha256'] for k,v in pair.items()}}
    report['binding_sha256'] = _digest([report.get('binding_sha256'),report['device_check']])
    if any(v['origin'] in ('generic','series_proxy','unverified','datasheet') for v in pair.values()):
        report['review_required'] = True
    return report
