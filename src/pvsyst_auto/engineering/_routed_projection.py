"""Project only loss-equivalent scopes into the existing native input contracts."""
from __future__ import annotations

from collections import defaultdict
import math

from pvsyst_auto.energy.system import SECTIONS
from pvsyst_auto.engineering._routed_ac import AC_KINDS


def project_dc(rows, inventory, coverage, ledger):
    result = dict(status='report_only', reason=None, subarrays=[], reference_condition=(
        'Equal instantaneous current per string within each native subarray, fixed conductor resistance, '
        'and all combiner members scaling with that subarray current.'))
    dc_records = [record for record in ledger.values() if record['kind'] not in AC_KINDS]
    if not dc_records:
        result['reason'] = 'dc_cables_not_declared'
        return None, result
    if not coverage['complete']:
        result['reason'] = 'incomplete_dc_inventory_or_routes'
        return None, result
    if not rows or inventory.unmapped_rows or coverage['mppts_without_native_subarray']:
        result['reason'] = 'incomplete_native_subarray_mapping'
        return None, result

    by_row = defaultdict(list)
    for item in dc_records:
        by_row[item['subarray_id']].append(item)
    for sid, row in enumerate(rows, 1):
        records = by_row[sid]
        branch_currents = [item['current_a'] for item in records if item['kind'] == 'dc_string']
        nominal = branch_currents[0]
        detail = {'subarray_id': sid, 'string_count': row['n_string_ch'], 'reason': None}
        result['subarrays'].append(detail)
        if any(not math.isclose(current, nominal, rel_tol=1e-9) for current in branch_currents):
            detail['reason'] = 'unequal_string_currents_in_native_subarray'
            continue
        total_current = math.fsum(branch_currents)
        loss = math.fsum(item['loss_w'] for item in records)
        raw = 1000 * math.fsum(item['resistance_ohm'] * (item['string_count'] / row['n_string_ch'])**2
                               for item in records)
        native = round(raw, 3)
        detail.update(reference_total_current_a=total_current, routed_loss_w=loss, equivalent_mohm_unrounded=raw,
                      equivalent_mohm=native, native_minus_routed_w=(native - raw) * total_current**2 / 1000)
        if native <= 0 or abs(native - raw) > 0.005 * raw:
            detail['reason'] = 'native_resistance_resolution'
    if any(detail['reason'] for detail in result['subarrays']):
        result['reason'] = 'one_or_more_native_subarrays_unrepresentable'
        return None, result
    payload = {'mode': 'resistance', 'by_subarray': [{'label': rows[detail['subarray_id'] - 1].get('label')
                                                   or str(detail['subarray_id']),
                                                   'equivalent_mohm': detail['equivalent_mohm']}
                                                  for detail in result['subarrays']]}
    labels = [entry['label'] for entry in payload['by_subarray']]
    native_ids = {str(i) for i in range(1, len(rows) + 1)}
    if (len(set(labels)) != len(labels) or any(not label or label.strip() != label or len(label) > 120
                                               or not label.isprintable() for label in labels)
            or any(label in native_ids and label != str(i) for i, label in enumerate(labels, 1))):
        result['reason'] = 'ambiguous_or_invalid_native_subarray_labels'
        return None, result
    for record in dc_records:
        record['projection'] = 'native'
    result.update(status='projected', projected_cable_count=len(dc_records),
                  estimated_geometry=any(record['length_basis'] == 'estimated' for record in dc_records))
    return payload, result


def _independent_native_inverters(rows, inventory, sources):
    if not inventory.ports or len(sources) != len(rows):
        return False
    by_inverter = defaultdict(set)
    for port in inventory.ports.values():
        by_inverter[port.inverter_id.casefold()].add(port.subarray_id)
    if any(len(ids) != 1 for ids in by_inverter.values()):
        return False
    mapped = {next(iter(ids)) for ids in by_inverter.values()}
    return (mapped == set(range(1, len(rows) + 1)) and
            all(row.get('n_inverter', 1) == 1 and row.get('power_sharing_inverter_id', -1) == -1 for row in rows))


def project_ac(request, rows, inventory, sources, ledger):
    result = dict(status='report_only', reason=None, scope='per_inverter_lv_branch', basis=None,
                  projected_cable_count=0, report_only_ac_cable_count=0)
    base = [record for record in ledger.values() if record['kind'] == 'lv_ac' and record['source']['kind'] == 'inverter_ac']
    ac_count = sum(record['kind'] in AC_KINDS for record in ledger.values())
    result['report_only_ac_cable_count'] = ac_count
    native = request.native_ac_basis
    if not base:
        reason = 'inverter_lv_cables_not_declared'
    elif native is None:
        reason = 'native_ac_voltage_and_resistivity_not_confirmed'
    elif not _independent_native_inverters(rows, inventory, sources):
        reason = 'native_per_inverter_circuit_mapping_unverified'
    elif len(base) != len(sources) or any(record['resistance_ohm'] is None for record in base):
        reason = 'incomplete_inverter_lv_routes'
    elif any(not record['reaches_grid'] for record in base):
        reason = 'inverter_lv_routes_do_not_reach_grid'
    else:
        reason = None
    if reason:
        result['reason'] = reason
        return None, result
    result['basis'] = native.model_dump()
    first = base[0]
    section = f"ISO60228_{first['section_mm2']:g}"
    raw_length = first['one_way_m']
    length = round(raw_length, 1)
    if section not in SECTIONS or not 0 < length <= 100_000 or abs(raw_length - length) > 1e-8:
        result['reason'] = 'native_ac_section_or_length_step_unrepresentable'
        return None, result
    for record in base:
        same_geometry = (record['metal'] == first['metal'] and record['section_mm2'] == first['section_mm2'] and
                         abs(record['one_way_m'] - length) <= 1e-8 and record['parallel'] == 1)
        same_electrical = (record['voltage_v'] == native.voltage_v and
                           math.isclose(record['rho_ohm_mm2_m'], native.rho_ohm_mm2_m, rel_tol=1e-9))
        if not same_geometry or not same_electrical:
            result['reason'] = ('inverter_lv_routes_not_uniform_native_geometry' if not same_geometry else
                                'native_ac_voltage_or_resistivity_mismatch')
            return None, result
    for record in base:
        record['projection'] = 'native'
    result.update(status='projected', projected_cable_count=len(base), report_only_ac_cable_count=ac_count - len(base),
                  estimated_geometry=any(record['length_basis'] == 'estimated' for record in base))
    return {'length_m': length, 'metal': first['metal'], 'section': section}, result
