"""Cross-check aggregate plant schedules without treating each subarray as a whole plant."""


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
    if layout.get('mppt_allocation') and len(rows) > 1:
        report['questions'].append({'field':'physical_endpoints','message':'Verify individual string endpoints with network before accepting the grouped native model'})
