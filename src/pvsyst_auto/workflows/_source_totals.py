"""Cross-check aggregate plant schedules without treating each subarray as a whole plant."""


def mppt_totals(count, mppts, strings, *, tentative=False):
    prefix = 'If per inverter' if tentative else 'Per inverter'
    return (f'; {prefix}: {mppts} MPPTs, {strings} strings; group of {count}: {count * mppts} MPPTs, '
            f'{count * strings} strings')


def mppt_scope(row):
    count = row.get('n_inverter', 1)
    if type(count) is not int or count < 2:
        return ''
    vector = row.get('strings_per_mppt')
    if isinstance(vector, list) and vector and all(type(value) is int and value > 0 for value in vector):
        mppts, strings = len(vector), sum(vector)
    else:
        mppts, strings = row.get('n_inv_mppt'), row.get('n_string_ch')
    if type(mppts) is not int or type(strings) is not int:
        return ''
    group_vector = (mppts % count == strings % count == 0
                    and row.get('n_inv_mppt', mppts) in (mppts, mppts // count)
                    and row.get('n_string_ch') in (strings, strings // count))
    if group_vector:
        mppts, strings = mppts // count, strings // count
    return (mppt_totals(count, mppts, strings, tentative=not group_vector)
            + '. Use group totals and one strings_per_mppt entry per group MPPT; share power only within each physical inverter')


def subarray_totals(rows, layout, *, allow_missing_mppt=False):
    units = {}
    totals = {'module_count':0,'string_count':0,'used_mppt_count':0}
    for index, row in enumerate(rows):
        group = row.get('power_sharing_inverter_id',-1)
        key = ('shared',group) if group>=0 else ('dedicated',index)
        count = row.get('n_inverter',1)
        if units.setdefault(key,count)!=count:
            raise ValueError('Conflicting physical inverter count within the same sharing group')
        totals['module_count'] += row['n_mod_serie']*row['n_string_ch']
        totals['string_count'] += row['n_string_ch']
        mppts = row.get('n_inv_mppt')
        if mppts is None:
            if not allow_missing_mppt or 'strings_per_mppt' in layout:
                raise ValueError(f'Confirm used MPPTs for subarray {index+1}')
            totals.pop('used_mppt_count', None)
        elif 'used_mppt_count' in totals:
            totals['used_mppt_count'] += mppts
        if 'modules_per_string' in layout and layout['modules_per_string'] != row['n_mod_serie']:
            raise ValueError(f'Source string length conflicts with subarray {index+1}')
        if 'strings_per_mppt' in layout and layout['strings_per_mppt']*mppts != row['n_string_ch']:
            raise ValueError(f'Source port loading conflicts with subarray {index+1}')
    totals['inverter_count'] = sum(units.values())
    return totals


def verify_source_totals(rows, layout, report):
    totals = subarray_totals(rows, layout)
    report['verified_totals'] = totals
    for key,value in totals.items():
        if key in layout and layout[key]!=value:
            report['issues'].append({'field':key,'message':f'Documented {layout[key]} differs from the {value} allocated across subarrays'})
    if layout.get('mppt_allocation') and len(rows) > 1 and not layout.get('plane_groups'):
        report['questions'].append({'field':'physical_endpoints','message':'Verify individual string endpoints with network before accepting the grouped native model'})
