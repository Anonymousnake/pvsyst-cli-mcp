"""Keep saved input readback, native output validation and observed A/B deltas separate."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path

from pvsyst_auto.results import fingerprint
from pvsyst_auto.project.paths import workspace_file


def _read(saved, field):
    parts = field.split('.')
    group, key = parts[0], parts[-1]
    if group == 'main_array':
        return (saved.get(group) or {}).get('values', {}).get(key)
    if group in ('subarrays', 'orientations'):
        rows = saved.get(group) or []
        if len(parts) == 3:
            rows = [r for r in rows if str(r.get('id')) == parts[1]]
        if len(rows) != 1:
            return None
        row = rows[0]
        if key == 'ModuleQualityLoss':
            vals = [row.get('values', {}).get(k) for k in ('PQualityModU', 'PQualityModI', 'PQualityModP')]
            vals = [v for v in vals if v is not None]
            return vals[0] if vals and all(_same(vals[0], v) for v in vals) else vals or None
        return row.get('values', {}).get(key, row.get('inverter_state', {}).get(key))
    if group == 'storage':
        return (saved.get(group) or {}).get(key)
    return None


def _same(a, b):
    if a is None or b is None:
        return False
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except InvalidOperation:
        return a == b


def _expand_changes(changes, saved):
    for row in changes:
        field = row.get('field')
        if field in ('tilt', 'azimuth'):
            key = 'FieldTilt' if field == 'tilt' else 'FieldAzim'
            for item in saved.get('orientations', []):
                yield dict(row, field=f"orientations.{item['id']}.{key}")
        elif field == 'losses' and isinstance(row.get('after'), dict):
            for key, value in row['after'].items():
                if key == 'UFactor':
                    yield dict(row, field='main_array.UFactor', after=value)
                elif key == 'ageing':
                    yield dict(row, field='ageing', after=value)
                else:
                    for item in saved.get('subarrays', []):
                        yield dict(row, field=f"subarrays.{item['id']}.{key}", after=value)
        else:
            yield row


def change_evidence(task):
    before = (task.get('source_handoff') or {}).get('saved') or {}
    after = task['input_handoff']['saved']
    changes = list(_expand_changes(task.get('changes') or [], after))
    comparison = task.get('baseline_vs_revised') or {}
    source = comparison.get('source') or {}
    deltas = comparison.get('deltas') or {}
    paired = (source.get('mode') == 'simulated_in_isolated_project' and source.get('historical_input_binding_verified') is True
              and task.get('native_consumption_verified') is True and task.get('cli_version')
              and not comparison.get('warnings') and not task.get('warnings') and deltas.get('delta_installed_dc_kw') == 0)
    rows = []
    for change in changes:
        field = str(change.get('field') or '')
        old, saved = _read(before, field), _read(after, field)
        readback = 'unavailable' if saved is None else ('matched' if _same(saved, change.get('after')) else 'mismatch')
        if field == 'transformers' and task.get('transformer_readback'):
            old, saved = (task['transformer_readback'][k] for k in ('source', 'saved'))
            readback = 'recorded' if not saved.get('issues') else 'unavailable'
        effect = 'unverified'
        if (paired and len(changes) == 1 and readback == 'matched' and old is not None and not _same(old, saved)
                and (change.get('before') == 'source' or _same(old, change.get('before'))) and deltas.get('delta_grid_energy_kwh') is not None):
            effect = 'paired_delta_observed' if deltas['delta_grid_energy_kwh'] else 'no_resolved_energy_delta'
        rows.append({'field': field, 'before': change.get('before'), 'requested': change.get('after'),
                     'source_readback': old, 'saved': saved, 'readback': readback, 'effect': effect})
    return rows


def baseline_files(store, run, result_path):
    """Only pair the isolated copy and annual CSV actually bound to this run."""
    comp = run.get('baseline_vs_revised') or {}
    source = comp.get('source') or {}
    if source.get('mode') != 'simulated_in_isolated_project':
        return []
    project = run['working_project']
    variant = store._path(project, run['source_variant'])
    csv = result_path(store, source['csv'], '.csv')
    if (csv.name != f"{Path(project).stem}_baseline_{run['year']}.csv"
            or fingerprint(csv) != comp['baseline']['metrics']['sha256']
            or fingerprint(variant) != run['working_files'][variant.name]):
        raise ValueError('Baseline differs from the recorded run')
    files = [('Projects', variant), ('Results', csv)]
    if source.get('sfi_sha256'):
        sfi = workspace_file(store.workspace, 'Models', source['sfi_name'], '.SFI')
        pdf = result_path(store, source['pdf'], '.pdf')
        if (sfi.stem != csv.stem or pdf.stem != csv.stem or fingerprint(sfi) != source['sfi_sha256']
                or fingerprint(pdf) != source.get('pdf_sha256')):
            raise ValueError('Baseline output definition or PDF changed since the run')
        files.extend([('Models', sfi), ('Results', pdf)])
    return files


def difference_table(bindings, table, cell):
    lines = ['# 工程方案差异表', '', '保存值来自运行时工程文件回读。单项对照仅记录同次隔离仿真的年并网电量差。'
             '多项修改的结果只归到整套方案，未单独验证的物理影响保留待复核。']
    for binding in bindings:
        task = binding['task']
        rows = change_evidence(task)
        comp = task.get('baseline_vs_revised') or {}
        lines.extend(['', '## ' + cell(binding['label']), '',
                      table(('CLI 构建', '工程', '变体', '年份', '输出校验', '任务状态'),
                            [(task.get('cli_version'), binding['project'], binding['variant'], task.get('year'),
                              task.get('native_consumption_verified'), task['status'])]), ''])
        if rows:
            labels = {'matched': '一致', 'unavailable': '未映射', 'mismatch': '不一致', 'recorded': '原生记录', 'unverified': '待复核',
                      'paired_delta_observed': '观测到电量变化', 'no_resolved_energy_delta': '未分辨出电量变化'}
            lines.append(table(('字段', '变更前记录', '目标值', '保存值', '回读', '单项影响'),
                               [(r['field'], r['source_readback'] if r['source_readback'] is not None else r['before'],
                                 r['requested'], r['saved'], labels[r['readback']], labels[r['effect']])
                                for r in rows]))
        else:
            lines.append('本次没有逐项变更记录。')
        if comp:
            base, revised = comp['baseline']['metrics'], comp['revised']['metrics']
            metrics = (('grid_energy_kwh', '并网电量 (kWh)'), ('array_energy_kwh', '阵列电量 (kWh)'),
                       ('clipping_loss_kwh', '逆变器限功率损耗 (kWh)'), ('pr_percent', 'PR (百分点差)'),
                       ('mv_transformer_loss_kwh', '中压变压器损耗 (kWh)'), ('hv_transformer_loss_kwh', '高压变压器损耗 (kWh)'))
            lines.extend(['', '基线来源为 ' + cell(comp['source']['mode']) + '。', '',
                          table(('原生输出汇总', '基线', '修改后', '差值'),
                                [(label, round(base[k], 3) if base.get(k) is not None else None,
                                  round(revised[k], 3) if revised.get(k) is not None else None, comp['deltas'].get('delta_' + k))
                                 for k, label in metrics if k in base or k in revised])])
            incremental = (comp.get('economics_comparison') or {}).get('incremental')
            if incremental:
                lines.extend(['', table(('财务模型计算项', '增量或回收期'), incremental.items())])
        else:
            lines.extend(['', '没有绑定基线仿真，无法确认单项影响。'])
        for warning in task.get('warnings') or []:
            lines.append('- ' + cell(warning))
    return '\n'.join(lines) + '\n'
