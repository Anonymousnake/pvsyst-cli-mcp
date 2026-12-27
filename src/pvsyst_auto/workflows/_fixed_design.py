"""Explicit fixed-plane design, identity binding and native file readback."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.modeling.contracts import SOLVER_VERSION, COMPILER_VERSION
from pvsyst_auto.modeling.electrical import build_physical_inverters
from pvsyst_auto.project.paths import workspace_file, project_path
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.temperatures import design_limits
from pvsyst_auto.pvobject import objects
from pvsyst_auto.results import fingerprint
from pvsyst_auto.validation import is_finite_number
from pvsyst_auto.workflows._design_facts_extract import _FIELDS, _NUMBER, _PdfPage, _Record, _TOPOLOGY, _issue, _key, _question
from pvsyst_auto.workflows._equipment_text import retired_sections, superseded
from pvsyst_auto.workflows._intake_records import collect_records
from pvsyst_auto.workflows._input_resolution import _source_minimum, as_built_issues


def disclose_design_losses(spec, result, input_report, *, completed=False):
    """Attach loss evidence and flag only executed as-built simulations for review."""
    report = input_report or {}
    sources = set(report.get("applied") or ()) | set(report.get("resolved") or ())
    if "dc_wiring_equivalent_mohm" in sources:
        sources.add("losses.dc_wiring")
    ledger = build_loss_provenance(spec, purpose=spec.get("purpose", "new_design"),
                                   metrics=result.get("metrics"), source_fields=sources)
    result["loss_provenance"] = ledger
    evidence = result.get("design_evidence")
    if isinstance(evidence, dict):
        evidence["loss_provenance"] = ledger
    if completed and ledger["as_built_loss_confirmation_required"]:
        result["status"] = "needs_review"
        if isinstance(result.get("warnings"), list):
            result["warnings"].append("Confirm as-built loss assumptions: " +
                                      ", ".join(ledger["defaulted_losses"] + ledger["zero_unmodeled_losses"]))


def _normalize_dome_wiring(spec, rows):
    """A native dome planner splits one uniform array across its reciprocal faces."""
    hint = ("ground_dome requires one combined total-array subarray with even n_string_ch; "
            "choose ground_layout.dome_wiring='mixed' or 'dual_mppt' (separate faces)")
    if len(rows) != 1:
        raise ValueError(hint)
    row = rows[0]
    n = row.get('n_string_ch')
    if type(n) is not int or n < 2 or n % 2:
        raise ValueError(hint + "; n_string_ch must be an even integer >= 2")
    if row.get('orientation_id', 1) != 1 or row.get('power_sharing_inverter_id', -1) != -1:
        raise ValueError(hint + "; omit per-face orientation and shared-inverter assignments")
    layout = spec.get('ground_layout')
    if not isinstance(layout, dict):
        return spec  # The ordinary utility validator handles invalid/missing geometry.
    layout = dict(layout)
    if layout.get('dome_wiring') == 'separate':
        layout['dome_wiring'] = 'dual_mppt'
    # Infer only the unique integer width consistent with the declared circuits and grid.
    series, sheds, height = row.get('n_mod_serie'), layout.get('shed_count'), layout.get('module_rows')
    if (layout.get('module_columns') is None and all(type(v) is int and v > 0 for v in (series, sheds, height))
            and not any(layout.get(k) is not None for k in ('pvc_name', 'dxf_name', 'gis_name', 'site_polygon'))):
        columns, rem = divmod(series * n, 2 * sheds * height)
        if rem or not columns:
            raise ValueError('Declared dome wiring does not fill equal rectangular faces; reconcile shed_count and module_rows')
        layout['module_columns'] = columns
    return {**spec, 'ground_layout': layout}


def dome_native_plan(plan, target, *, as_built):
    """Keep validated electrical totals; let the native dome compiler assign the two faces."""
    if len(plan.get('subarray_allocations') or ()) != 1:
        raise ValueError('A ground_dome needs one uniform total-array circuit; uneven MPPT groups cannot be remapped')
    if as_built and target is not None and abs(target - plan['installed_dc_kw']) > 0.00050001:
        raise ValueError(f"As-built dome wiring gives {plan['installed_dc_kw']} kWp, inconsistent with target_dc_kw={target}")
    return {k: v for k, v in plan.items() if k != 'subarray_allocations'}


def _original_records(block, source, effective, report):
    from .design_facts import _field

    if isinstance(block, _PdfPage) and effective.get('equipment') in (None, 'module') and effective.get('kind') == 'datasheet':
        labels = re.findall(r'^\| ([^|]+?) \|', block.text, re.M)
        if labels[:6] == ['Model', 'Pmax [W]', 'Vmp [V]', 'Imp [A]', 'Voc [V]', 'Isc [A]'] and 'STC' in block.text:
            block = replace(block, text=block.text.replace('| Model |', '| Module model |', 1))
    if source.format == 'csv':
        yield from _register_evidence(collect_records(block, source, effective, report), block)
        return
    if source.format not in {'txt', 'text', 'md'} or superseded(source.entry):
        yield from collect_records(block, source, effective, report)
        return
    retired = retired_sections(block.text)
    lines = {number: line.strip() for number, line in enumerate(block.text.splitlines(), 1) if number not in retired}
    units = [number for number, line in lines.items() if re.match(r'Units\s*:', line, re.I)]
    supplier = (str(source.entry.get('path', '')).lower().endswith('.pan') and len(units) == 1
                and re.match(r'Units:\s*W,\s*V,\s*A,\s*mm(?:\.|$)', lines[units[0]]))
    if (not effective.get('equipment') and any(re.match(r'Independent MPPTs per inverter:', line, re.I) for line in lines.values())
            and sum(bool(re.match(r'Model:', line, re.I)) for line in lines.values()) == 1):
        effective = {**effective, 'equipment': 'inverter'}
    for row in collect_records(block, source, effective, report):
        field = _field(row)
        if (supplier and row.line in lines and re.fullmatch(_NUMBER, row.value)
                and field in {'module.pnom_wp', 'module.vmp_v', 'module.imp_a', 'module.voc_v', 'module.isc_a'}):
            unit = 'W' if field == 'module.pnom_wp' else _FIELDS[field].unit
            row = replace(row, value=f'{row.value} {unit}', original=lines[row.line],
                          rating_evidence=(*row.rating_evidence, ('unit_line', units[0])))
        if field == 'inverter.mppt_count' and row.line in lines:
            match = re.fullmatch(r'(\d+)\.\s+(Two|\d+) parallel direct inputs per MPPT(?:, one fused string per terminal)?', row.value, re.I)
            if match:
                row = replace(row, value=match[1], original=lines[row.line])
                yield replace(row, label='inverter.ports_per_mppt', value='2' if _key(match[2]) == 'two' else match[2])
        if field == 'inverter.max_ac_kw' and row.line in lines:
            match = re.fullmatch(r'(\d+(?:\.\d+)? kW) continuous at unity PF(?:\. No overload)?', row.value, re.I)
            if match:
                row = replace(row, value=match[1], original=lines[row.line])
        yield row
    yield from _document_lines(block, source, lines)


def _apply_station(spec, report, values):
    from .design_facts import _put

    weather = spec['weather']
    source_id = values['weather.csv_name']['source']['source_id']
    source = next((item for item in report['sources'] if item['id'] == source_id), {})
    key = source.get('station_key')
    if not key or not source['header'].endswith(',station_id') or report['issues']:
        return
    clock = values.get('weather.time_basis', {}).get('source', {})
    offset = clock.get('utc_offset_minutes')
    if (clock.get('source_id') != key['source_id'] or offset is None or not -720 <= offset <= 720
            or not all(field in weather for field in ('site_label', 'country_code', 'latitude', 'longitude', 'altitude'))):
        _question(report, 'weather.source_format', 'Confirm station coordinates, country, fixed UTC offset and interval-start timing.')
        return
    channels = source['channel_mapping']
    site = dict(name=weather['site_label'], country=weather['country_code'], data_source=weather['csv_name'],
                latitude=weather['latitude'], longitude=weather['longitude'], altitude_m=weather['altitude'], utc_offset_minutes=offset)
    columns = dict(ghi=dict(column=channels['GHI'], unit='W/m2'), dhi=dict(column=channels['DHI'], unit='W/m2'),
                   temperature=dict(column=channels['Tamb'], unit='degC'))
    _put(spec, report, 'weather.source_format', dict(site=site, columns=columns, source_utc_offset_minutes=offset,
         timestamp_column=source['header'].split(',')[0], interval_label='start'))
    _put(spec, report, 'weather.wind_column', dict(column=channels['WindVel'], unit='m/s'))


def _register_evidence(records, block):
    from ._schedule_csv import read_schedule_csv

    details = None
    for record in records:
        register = record.metadata.get('register')
        if register:
            if details is None:
                _, rows = read_schedule_csv(block.text)
                fields = {index: _key(name) for index, name in enumerate(rows[0][1]) if _key(name) in {'status', 'string_id'}}
                details = {number: {name: cells[index] for index, name in fields.items()} for number, cells in rows[1:]}
            record = replace(record, rating_evidence=tuple({**record.metadata,
                             'register': {**register, **details[record.line]}}.items()))
        yield record


def _document_lines(block, source, lines):
    group = source.entry.get('group')
    south = any(re.search(r'0 deg azimuth south, positive west, negative east\b', line, re.I) for line in lines.values())
    station = any(re.match(r'Meteo/[^|]+\.csv\s*\|\s*(record_time|interval_start),', line, re.I) for line in lines.values())
    for number, line in lines.items():
        def reading(field, value, role=None, model=None, **evidence):
            return _Record(field, value, block, number, group, role, model, original=line, rating_evidence=tuple(evidence.items()))

        if match := re.match(r'(as_built|new_design)\s*\|[^|]+\|\s*calendar year (\d{4})\b', line, re.I):
            yield reading('year', match[2])
            yield reading('purpose', _key(match[1]))
        if line.lower().startswith('buy list:'):
            for item in re.finditer(r'(\d+) (physical modules|converters), ([^,;()]+?) ([\w./+-]+) \((\d+(?:\.\d+)?) (W|kW AC each)(?=[,)])', line, re.I):
                role = 'module' if item[2].lower() == 'physical modules' else 'inverter'
                rating = 'module.pnom_wp' if role == 'module' else 'inverter.nominal_ac_kw'
                yield reading(role + '_count', item[1])
                yield reading('model', item[4], role, item[4], installed=True, identity_register=1)
                yield reading('manufacturer', item[3], role, item[4])
                yield reading(rating, item[5] + ' ' + item[6].split()[0], role, item[4])
        if station:
            if site := re.match(r'Site ([^,]+), ([A-Z]{2})\. Latitude ', line):
                yield reading('weather.site_label', site[1])
                yield reading('weather.country_code', site[2])
            clock = re.match(r'(\d{4}) local standard time, UTC offset ([+-]?\d+) minutes (?:\([^()]+\), )?no DST\.', line, re.I)
            if clock and 'first interval begins January 1 at 00:00' in line:
                yield reading('year', clock[1])
                yield reading('weather.time_basis', 'local_standard_interval_start', utc_offset_minutes=int(clock[2]))
        for match in re.finditer(r'(?:^|[.;]\s*)Power\s*Sharing\s*:?\s*(enabled|disabled)\b([^.;]*)', line, re.I):
            scope = _key(match[2])
            mode = 'disabled' if _key(match[1]) == 'disabled' else 'unconfirmed'
            if mode != 'disabled' and scope in {"across each unit's mppts", 'within each physical inverter only',
                                                'within each inverter', 'within each inverter only'}:
                mode = 'within_inverter'
            yield reading('power_sharing', mode)
        totals = re.match(r'(Required|Energized) strings:\s*(\d+)\.\s*\1 modules:\s*(\d+)\.\s*'
                          r'\1 terminals:\s*(\d+)\.\s*Connected DC capacity:\s*(\d+(?:\.\d+)? kWp)\.', line, re.I)
        if totals:
            yield reading('string_count', totals[2])
            yield reading('module_count', totals[3])
            yield reading('target_dc_kw', totals[5])
        plane = re.fullmatch(r'Plane ([\w-]+): tilt (\d+(?:\.\d+)?) deg, azimuth ([+-]?\d+(?:\.\d+)?) deg\.', line, re.I)
        if plane and south and f'All inverters to {plane[1]}.' in lines.values():
            yield reading('tilt', plane[2] + ' deg')
            yield reading('azimuth', plane[3] + ' deg')


def _sharing_rows(report, values):
    layout = report['topology']
    ports = layout.get('mppt_allocation', {})
    sharing = values.get('power_sharing', {})
    rating = values.get('inverter.mppt_count', {})
    trackers = rating.get('value')
    uniform = layout.get('strings_per_mppt')
    registers = [fact['source']['register'] for fact in report['facts'] if fact['field'] == 'feeder_summary'
                 and fact['status'] != 'assumption' and 'register' in fact['source']]
    if sharing.get('value') == 'disabled':
        _question(report, 'subarrays', 'PowerSharing is disabled. Supply dedicated subarrays with power_sharing_inverter_id=-1.')
        return
    if sharing.get('value') != 'within_inverter' or sharing.get('status') == 'assumption':
        _question(report, 'power_sharing_inverter_id', 'Confirm whether PowerSharing is enabled within each physical '
                  'inverter. Supply a signed sharing scope and an inverter_id / MPPT / string register; do not infer it from parallel strings.')
        return
    names = {_key(row['inverter_id']): row['inverter_id'] for row in registers}
    planes = {(row.get('plane'), row.get('tilt_deg'), row.get('azimuth_deg')) for row in registers}
    strings = {_key(row.get('string_id', '')) for row in registers}
    model = rating.get('scope', {}).get('model')
    active = all(row.get('plane') and row.get('socket') and _key(row.get('status', '')) in {'required', 'energized', 'live', 'connected'}
                 and model and _key(row.get('inverter_model', '')) == _key(model) for row in registers)
    if (not active or not trackers or trackers < 2 or rating['status'] == 'assumption' or not uniform
            or not 1 <= len(names) <= 16 or len(planes) != 1 or not layout.get('modules_per_string')
            or len(registers) != layout.get('string_count') or '' in strings or len(strings) != len(registers)
            or ports != {f'{name}/{port}': uniform for name in names for port in range(1, trackers + 1)}):
        _question(report, 'subarrays', f'Found {len(names)} inverter IDs, {len(ports)} MPPTs, NbMPPT={trackers}. '
                  'Supply a single-plane register with inverter_model, terminal, unique string_id, active status, uniform loading '
                  'and contiguous MPPTs 1..NbMPPT per inverter, plus the exact inverter MPPT rating. For mixed wiring '
                  'supply explicit subarrays with one power_sharing_inverter_id per physical inverter.')
        return
    for field in ('tilt', 'azimuth'):
        angle = registers[0].get(field + '_deg')
        if angle is not None and field in values and (not re.fullmatch(r'[+-]?\d+(?:\.\d+)?', angle) or float(angle) != values[field]['value']):
            _issue(report, field, f"Register {field}_deg={angle} disagrees with source {field}={values[field]['value']}; reconcile the plane.")
            return
    return [dict(label=names[name], inverter_id=names[name], independent_mppt=True, power_sharing_inverter_id=index,
                 n_inverter=1, n_inv_mppt=trackers, strings_per_mppt=[uniform] * trackers,
                 n_string_ch=uniform * trackers, n_mod_serie=layout['modules_per_string'])
            for index, name in enumerate(sorted(names))]


def _apply_topology(spec, report, values):
    from .design_facts import _put, _same

    layout = {key: values[key]["value"] for key in sorted(_TOPOLOGY | {"mppt_allocation"}) if key in values}
    report["topology"] = layout
    length, strings, inverters, used, uniform = (layout.get(key) for key in (
        "modules_per_string", "string_count", "inverter_count", "used_mppt_count", "strings_per_mppt"))
    ports = layout.get("mppt_allocation", {})
    allocation = None
    if ports and inverters == 1:
        labels = [key.rsplit("/", 1)[1] for key in ports]
        if all(label == str(index) for index, label in enumerate(labels, 1)):
            allocation = list(ports.values())
        else:
            field = "physical_endpoints" if spec.get("subarrays") else "subarrays"
            _question(report, field, "Confirm physical MPPT order; input labels must run from 1 without gaps or ambiguity.")
    if spec.get("subarrays") is not None:
        existing = spec["subarrays"]
        if layout and existing:
            from pvsyst_auto.workflows._source_totals import verify_source_totals
            try:
                verify_source_totals(existing, layout, report)
            except (ValueError, KeyError, TypeError) as exc:
                _issue(report, 'subarrays', str(exc))
        if len(existing) == 1 and allocation is not None and existing[0].get('strings_per_mppt') is not None:
            if not _same(existing[0]['strings_per_mppt'], allocation):
                _issue(report, 'subarrays.0.strings_per_mppt', f"{_wiring_context(0, existing[0])}, "
                       f"strings_per_mppt={existing[0]['strings_per_mppt']!r}. Reconcile with source wiring {allocation!r}.")
        return
    if ports and inverters == 1 and allocation is None:
        return
    if not ports and any((fact.get("source") or {}).get("feeder") for fact in report["facts"]):
        _question(report, "subarrays", "Confirm the complete, unique feeder register before applying physical wiring.")
        return
    if any(spec.get(key) is not None for key in ("capacity", "electrical_design", "template_project")) or spec.get("sizing_mode") == "auto_from_components":
        if strings:
            _question(report, "subarrays", "Reconcile the solved or template wiring with the source topology.")
        return
    registered = any((fact.get('source') or {}).get('register') for fact in report['facts'])
    if spec.get('scope') in (None, 'fixed_unshaded_grid', 'roof_house') and (registered or 'power_sharing' in values):
        if any(spec.get(key) for key in ('network', 'wiring', 'fixed_planes', 'placement')):
            return
        if not report['issues'] and not report['conflicts'] and (rows := _sharing_rows(report, values)):
            _put(spec, report, 'subarrays', rows)
        return
    if spec.get("scope") not in (None, "fixed_unshaded_grid", "ground_sheds", "ground_tracker"):
        _question(report, "subarrays", "Map the extracted wiring manually for this design scope.")
        return
    if not all(item is not None for item in (length, strings, inverters, used)) or (not ports and uniform is None):
        _question(report, "subarrays", "Confirm string length, string and inverter counts, and wiring per used MPPT.")
        return
    if inverters != 1:
        _question(report, "subarrays", "Provide an explicit plan for the source's multi-inverter wiring.")
        return
    if used > 256 or strings > 100000:
        _issue(report,'subarrays','Split aggregate counts into explicit native subarrays or use a network')
        return
    if not ports:
        allocation = [uniform] * used
    if sum(allocation) != strings or len(allocation) != used:
        _issue(report, "subarrays", "MPPT allocation does not agree with the supported string and input counts")
        return
    if report['issues']:
        return
    _put(spec, report, "subarrays", [{"label": "Array 1", "n_mod_serie": length, "n_string_ch": strings,
                                      "n_inverter": inverters, "n_inv_mppt": used, "strings_per_mppt": allocation}])


def _wiring_context(index, row):
    label = row.get('label') or row.get('comment') or row.get('inverter_id')
    name = f'subarrays[{index}]' + (f' ({label})' if label else '')
    return (f"{name}: n_string_ch={row.get('n_string_ch')}, n_inv_mppt={row.get('n_inv_mppt')}, "
            f"n_inverter={row.get('n_inverter', 1)}, power_sharing_inverter_id={row.get('power_sharing_inverter_id', -1)}")


def _shared_port_rows(rows):
    """Represent a declared, uniformly wired shared bank as siblings of one native inverter node."""
    groups = Counter(row.get('power_sharing_inverter_id', -1) for row in rows)
    for index, row in enumerate(rows):
        group = row.get('power_sharing_inverter_id', -1)
        if group < 0 or groups[group] > 1:
            yield row
            continue
        count = row.get('n_inverter', 1)
        ports = row['n_inv_mppt']
        if (row.get('independent_mppt') is False or type(count) is not int or count < 1
                or ports % count or ports < count * 2):
            raise ValueError(f"{_wiring_context(index, row)}, independent_mppt={row.get('independent_mppt', True)}. "
                             'A shared power stage needs at least two independent MPPTs per inverter; '
                             'supply equal per-inverter MPPT counts or use -1 for a dedicated inverter.')
        first = (ports // count // 2) * count
        for quantity in (first, ports - first):
            member = dict(row, n_inv_mppt=quantity, n_string_ch=quantity * (row['n_string_ch'] // ports))
            if row.get('strings_per_mppt') is not None:
                member['strings_per_mppt'] = row['strings_per_mppt'][:quantity]
            yield member


def normalize_fixed(spec: dict) -> dict:
    """Preserve submitted physical circuits. Never repartition a locked connection."""
    fixed = spec.get('scope', 'fixed_unshaded_grid') == 'fixed_unshaded_grid'
    purpose = spec.get('purpose', 'new_design')
    if purpose not in ('new_design', 'as_built'):
        raise ValueError('Choose as_built or new_design')
    rows = spec.get('subarrays')
    planes = spec.get('fixed_planes')
    if planes is not None:
        if not fixed or not rows or not isinstance(planes,list) or not 1 <= len(planes) <= 8:
            raise ValueError('Use one to eight fixed planes with locked wiring')
        if {row.get('orientation_id',1) for row in rows} != set(range(1,len(planes)+1)):
            raise ValueError('Every plane must have a connected subarray with a valid orientation ID')
        for i, plane in enumerate(planes):
            for key, lo, hi in [('tilt',0,90),('azimuth',-180,180)]:
                value = plane.get(key) if isinstance(plane,dict) else None
                if not is_finite_number(value) or not lo <= value <= hi or round(value,3) != value:
                    raise ValueError(f'Invalid fixed plane {i+1} {key}')
                if i==0 and spec.get(key,value)!=value:
                    raise ValueError(f'{key} must match the first fixed plane')
        spec = {**spec, **planes[0]}
    if spec.get('monthly_albedo') is not None:
        months = spec['monthly_albedo']
        if fixed and not rows:
            raise ValueError('Fixed-plane monthly_albedo requires explicit subarrays')
        if not isinstance(months, list) or len(months) != 12 or any(
                not is_finite_number(v) or not 0 <= v <= 1 or round(v, 3) != v for v in months):
            raise ValueError('monthly_albedo requires 12 ratios in [0, 1] with at most 3 decimals')
    if fixed and rows and any(is_finite_number(spec.get(k)) and round(spec[k], 3) != spec[k] for k in ('tilt', 'azimuth')):
        raise ValueError('Fixed angles require at most three decimal places in the native project')
    if purpose == 'as_built':
        for field, message in as_built_issues(spec):
            raise ValueError(f'{field}: {message}')
    if not rows:
        return spec
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('subarrays must contain explicit objects')
    if spec.get('scope') == 'ground_dome':
        spec = _normalize_dome_wiring(spec, rows)
    if fixed and any(spec.get(k) for k in ('variant', 'template_project', 'shade_aware_mppt', 'shade_mppt_groups')):
        raise ValueError('Explicit fixed wiring uses a new unshaded project, without template or shade grouping')
    normalized = []
    groups = {}
    identities = {}
    for i, row in enumerate(rows, 1):
        row = dict(row)
        context = _wiring_context(i - 1, row)
        ports = row.get('strings_per_mppt')
        if ports is not None:
            if (not isinstance(ports, list) or not ports or any(type(n) is not int or n < 1 for n in ports)
                    or len(ports) != row.get('n_inv_mppt', len(ports)) or sum(ports) != row.get('n_string_ch')):
                raise ValueError(f'{context}, strings_per_mppt={ports!r}: supply one positive count per MPPT '
                                 'summing to n_string_ch.')
            if len(set(ports)) != 1:
                raise ValueError(f'{context}, strings_per_mppt={ports!r}. Unequal port loading needs separate '
                                 'uniform subarrays with a shared inverter group.')
            row['n_inv_mppt'] = len(ports)
        if 'independent_mppt' in row:
            if type(row['independent_mppt']) is not bool:
                raise ValueError(f"{context}: independent_mppt={row['independent_mppt']!r} must be a boolean")
            if not fixed:
                raise ValueError(
                    "independent_mppt is only accepted on scope='fixed_unshaded_grid'; "
                    "omit it on ground_sheds/ground_dome (MPPT mode is derived from n_inv_mppt)"
                )
        if fixed or purpose == 'as_built':
            if fixed and not planes and row.get('orientation_id', 1) != 1:
                raise ValueError('A fixed project uses orientation_id=1')
            n, m = row.get('n_string_ch'), row.get('n_inv_mppt')
            if type(n) is not int or type(m) is not int or m < 1 or n < 1 or n % m:
                raise ValueError(f'{context}. Locked strings must divide evenly per subarray. '
                                 'Declare separate uniform rows with the same sharing ID for unequal wiring.')
        group = row.get('power_sharing_inverter_id', -1)
        if type(group) is not int or group < -1:
            raise ValueError(f'{context}. Use -1 for dedicated inverters or a non-negative integer for each shared group.')
        physical = ('shared', group) if group >= 0 else ('dedicated', i)
        if 'inverter_id' in row:
            name = row['inverter_id']
            if not fixed or not isinstance(name, str) or not name.strip() or not name.isprintable() or name != name.strip():
                raise ValueError(f'{context}, inverter_id={name!r}: supply a nonblank fixed-plane equipment ID without surrounding spaces.')
            key = name.casefold()
            if groups.setdefault(physical, key) != key or identities.setdefault(key, physical) != physical:
                raise ValueError(f'{context}, inverter_id={name!r}: inverter_id must have a unique correspondence '
                                 'to the physical inverter group. Use the same ID only for siblings on that inverter.')
        normalized.append(row)
    if fixed:
        normalized = list(_shared_port_rows(normalized))
    return {**spec, 'scope': spec.get('scope', 'fixed_unshaded_grid'), 'subarrays': normalized}


def _check_mppt_capacity(rows, available):
    groups = {}
    for index, row in enumerate(rows):
        group = row.get('power_sharing_inverter_id', -1)
        key = ('shared', group) if group >= 0 else ('dedicated', index)
        groups.setdefault(key, []).append((index, row))
    for members in groups.values():
        count = members[0][1].get('n_inverter', 1)
        used = sum(row['n_inv_mppt'] for _, row in members)
        if (type(count) is not int or count < 1 or used != count * available
                or any(row.get('n_inverter', 1) != count or row['n_inv_mppt'] % count for _, row in members)):
            context = '; '.join(_wiring_context(index, row) for index, row in members)
            raise ValueError(f'{context}. Combined n_inv_mppt={used}, OND NbMPPT={available:g} per inverter. '
                             'Allocate all hardware MPPTs evenly across identical n_inverter counts; use a common '
                             'power_sharing_inverter_id only for rows on the same physical inverter bank.')


def fixed_capacity(store, spec, components, target, input_report=None):
    from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan, SUBARRAY_ENV_KEYS, _pan_float, _ond_field
    from pvsyst_auto.workflows.utility_validation import _pan_physical_fields, _ond_pnom_kw
    if (input_report or {}).get('networks'):
        from pvsyst_auto.workflows._network_design import fixed_network_capacity
        return fixed_network_capacity(store,spec,components,target,input_report, plan_circuit=fixed_capacity)
    pan, ond = components['PAN'], components['OND']
    env = {k: v for k, v in (spec.get('auto_sizing') or {}).items() if k in SUBARRAY_ENV_KEYS}
    capacity = spec.get('capacity')
    if capacity:
        env = dict(min_ambient_c=capacity['design_min_temperature_c'], min_operating_c=capacity['design_min_operating_temperature_c'],
                   max_operating_c=capacity['design_max_operating_temperature_c'], voltage_standard=capacity['voltage_standard'])
    minimum = _source_minimum({'conflicts': [], **(input_report or {})})
    if minimum is not None and env.setdefault('min_ambient_c', minimum) != minimum:
        raise ValueError('Locked cold Voc qualification conflicts with source design_min_temp_c')
    pf = _pan_physical_fields(store, pan)
    inv = ond['electrical']
    if (input_report or {}).get('wiring_search'):
        e = input_report['wiring_search']['equipment']
        ratings = input_report['wiring_constraints']
        capacity = dict(cold_voc_v=e['cold_voc'], hot_vmp_v=e['hot_vmp'], cold_vmp_v=e['cold_vmp'],
            module_max_operating_current_a=e['hot_imp'], module_max_short_circuit_current_a=e['hot_isc'],
            mppt_max_operating_current_a=e['i_mppt'], mppt_max_short_circuit_current_a=e['isc_mppt'],
            max_dc_ac_ratio=2.5, design_min_temperature_c=env.get('min_ambient_c',-10),
            design_min_operating_temperature_c=env.get('min_operating_c',0),
            design_max_operating_temperature_c=env.get('max_operating_c',65),
            design_basis=ratings.get('rating_reference') or 'Single-MPPT OND current limit')
    if capacity:
        from pvsyst_auto.engineering.wiring_search import check_declared_envelope
        check_declared_envelope(pan['electrical'], inv, capacity)
    elif pf.get('Technol') not in (['mtSiMono'], ['mtSiPoly']):
        raise ValueError('Fixed explicit wiring needs supported module coefficients. Use a verified electrical envelope for other technologies')
    if not all((_ond_field(pan['electrical'], k) or 0) > 0 for k in ('VMax'+env.get('voltage_standard', 'IEC'), 'Voc', 'Vmp', 'ISC', 'Imp')):
        raise ValueError('Missing module reference currents, voltages or system voltage for the selected standard')
    if not all((_ond_field(inv, k) or 0) > 0 for k in ('VMppMin', 'VMPPMax', 'VAbsMax', 'NbMPPT', 'IDCMax')):
        raise ValueError('Explicit fixed wiring requires inverter MPPT voltage, absolute voltage, port count and DC current data')
    _check_mppt_capacity(spec['subarrays'], _ond_field(inv, 'NbMPPT'))
    plan = build_explicit_subarrays_plan(store, pan, ond, spec['subarrays'], target_dc_kw=target,
                                         orientations_count=len(spec.get('fixed_planes') or [1]), enforce_mppt_window=True, declared_envelope=capacity, **env)
    if target and abs(target - plan['installed_dc_kw']) > 0.00050001:
        raise ValueError(f"Locked circuits give {plan['installed_dc_kw']} kWp, inconsistent with target_dc_kw={target}")
    if capacity and not capacity.get('min_dc_ac_ratio', 0) <= plan['installed_dc_kw']/plan['installed_ac_kw'] <= capacity['max_dc_ac_ratio']:
        raise ValueError('Declared DC/AC limits do not cover the locked wiring')
    for index, (source, row) in enumerate(zip(spec['subarrays'], plan['subarray_allocations'])):
        row['independent_mppt'] = source.get('independent_mppt', True)
        if row['independent_mppt'] is False and (plan['mppt_per_inverter'] != 1 or row['n_inv_mppt'] != 1 or row['power_sharing_inverter_id'] >= 0):
            raise ValueError(f'{_wiring_context(index, source)}, independent_mppt=False. Ordinary connection mode '
                             'requires one inverter with a single MPPT; confirm independent_mppt=True for multi-MPPT wiring.')
    checks = plan['electrical_checks']
    for key in ('beta_vmp_pct_per_c', 'alpha_isc_pct_per_c'):
        if not capacity and key not in env:
            checks['assumptions'].append(f'{key} uses the crystalline silicon design default')
    if checks['declared_uniform_mppt_isc_limit_a'] is None:
        checks['assumptions'].append('Per-MPPT short-circuit limit is not verified. Confirm the equipment rating')
    rows = plan['subarray_allocations']
    physical = build_physical_inverters(rows, ond_name=Path(ond['name']).name, pnom_ac_kw=_ond_pnom_kw(inv),
                                        mppt_per_inv=plan['mppt_per_inverter'], pnom_w=_pan_float(pf, 'PNom'))
    ledger = []
    for unit in physical:
        data = unit.to_dict()
        for i in unit.subarray_indices:
            if name := spec['subarrays'][i-1].get('inverter_id'):
                data['inverter_id'] = name
        if unit.used_mppt_total != unit.available_mppt_total:
            raise ValueError('Explicit fixed groups must account for all hardware MPPTs, including shared groups')
        data['port_groups'] = [{'subarray_id': i, 'mppt_count': rows[i-1]['n_inv_mppt'],
                                'strings_per_mppt': rows[i-1]['n_string_ch'] // rows[i-1]['n_inv_mppt']}
                               for i in unit.subarray_indices]
        ledger.append(data)
    if len({x['inverter_id'].casefold() for x in ledger}) != len(ledger):
        raise ValueError('Duplicate physical inverter identity')
    plan['physical_inverters'] = ledger
    return plan


def synthesize_fixed(store, spec, *, pan_name, ond_name, site_name, met_name, plan, allow_missing_site,
                     allow_missing_met, horizon):
    losses = spec.get('losses') or {}
    orientations = [{'id':i, 'field_type':'FixedPlane', 'tilt_deg':p['tilt'], 'azimuth_deg':p['azimuth']}
                    for i,p in enumerate(spec.get('fixed_planes', []),1)] or None
    rows = [dict(row, pan_name=row.get('pan_name',pan_name), ond_name=row.get('ond_name',ond_name),
                 lid_loss=losses.get('LIDLoss', 0), pmism_mpp=losses.get('PMismMPP'),
                 module_quality_loss=losses.get('ModuleQualityLoss')) for row in plan['subarray_allocations']]
    limits = design_limits(plan['design'])
    data = synthesize_project_and_variant(store, project_comment=Path(spec['new_project']).stem,
        site_name=site_name, met_name=met_name, tilt_deg=spec['tilt'], azimuth_deg=spec['azimuth'],
        subarrays=rows, orientations=orientations, u_factor=losses.get('UFactor', 29), ageing=losses.get('ageing'),
        p50_p90=spec.get('p50_p90'), horizon=horizon, limits=limits,
        allow_missing_site=allow_missing_site, allow_missing_met=allow_missing_met)
    data['utility_summary'] = {'field_type': 'FixedPlane', 'fixed_planes': orientations, 'bifacial_enabled': False, 'include_3d_scene': False,
        'physical_inverters': plan['physical_inverters'], 'subarray_allocations': plan['subarray_allocations'],
        'monthly_albedo': spec.get('monthly_albedo', [0.2]*12), 'module_count': plan['module_count'],
        'string_count': plan['string_count'], 'installed_dc_kw': plan['installed_dc_kw'], 'installed_ac_kw': plan['installed_ac_kw']}
    return {'limits': limits}, data


def bind_fixed_design(workspace, spec, plan, template, evidence, result):
    """Use content hashes rather than absolute paths. Exclude output location and requested digest."""
    inputs = {k: v for k, v in spec.items() if k not in ('expected_design_digest', 'new_project')}
    hashes = {k: evidence['components'][k]['sha256'] for k in ('PAN', 'OND')}
    if evidence.get('source_report'):
        hashes['design_sources'] = evidence['source_report']['binding_sha256']
    if not all(hashes.values()):
        if spec.get('expected_design_digest'):
            raise ValueError('Design digest mismatch. Unverifiable equipment identity')
        evidence['digest_unavailable'] = 'Missing equipment file hashes'
        return
    if template:
        for key, variant in (('project', None), ('variant', template['variant'])):
            path = project_path(workspace, template['project'], variant)
            hashes[key] = fingerprint(path)
    weather = spec['weather']
    for key, folder, ext in [('sit_name', 'Sites', '.SIT'), ('met_name', 'Meteo', '.MET'),
                             ('csv_name', 'Meteo', '.csv'), ('weather_manifest_name', 'Results', '.json')]:
        if weather.get(key) and weather['mode'] in ('existing', 'synthetic_from_site', 'csv'):
            path = workspace_file(workspace, folder, weather[key], ext)
            if path.is_file():
                hashes[key] = fingerprint(path)
    envelope = [2, SOLVER_VERSION, COMPILER_VERSION, inputs, hashes, plan]
    digest = hashlib.sha256(json.dumps(envelope, allow_nan=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    evidence.update(design_digest=digest, design_input_sha256=hashes, purpose=spec.get('purpose', 'new_design'))
    result['design_digest'] = digest
    expected = spec.get('expected_design_digest')
    if expected and expected.lower() != digest:
        raise ValueError('Design digest mismatch. Recheck device, template, weather, wiring, orientation and loss inputs before running')


def check_fixed_readback(store, project, variant, *, tilt, azimuth, pan, ond, rows, losses, evidence, albedo=None, planes=None):
    """Compare the saved fields independently of the writer and fail before simulating a divergent design."""
    text, _ = store._text(store._read(store._path(project, variant)))
    blocks = list(objects(text.lstrip('\ufeff')))
    subs = [b for b in blocks if b.object_type == 'pvSubArray']
    orientations = store.inspect_parameters(project, variant)['orientations']
    planes = planes or [{'tilt':tilt,'azimuth':azimuth}]
    if len(orientations) != len(planes) or len(subs) != len(rows):
        raise ValueError('Unexpected saved subarray or orientation count')
    values = orientations[0]['values']
    if values.get('FieldType') != 'FixedPlane':
        raise ValueError('Saved orientation is not the requested fixed plane')
    checked = {}
    def check(key, actual, expected, precision=1e-8):
        if isinstance(expected, str):
            matches = actual.casefold() == expected.casefold()
        else:
            matches = math.isclose(float(actual), expected, rel_tol=0, abs_tol=precision)
        if not matches:
            raise ValueError(f'Saved {key}={actual!r} differs from planned {expected!r}')
        checked[key] = actual
    for position, (actual, requested) in enumerate(zip(orientations,planes),1):
        values = actual['values']
        if values.get('FieldType') != 'FixedPlane':
            raise ValueError('Unexpected orientation type in native fixed project')
        prefix = f'{position}.' if len(planes)>1 else ''
        check(prefix+'FieldTilt', values['FieldTilt'], requested['tilt'], 0.00050001)
        check(prefix+'FieldAzim', values['FieldAzim'], requested['azimuth'], 0.00050001)
    for idx, (sub, row) in enumerate(zip(subs, rows), 1):
        if 'independent_mppt' in row and bool(int(sub.one('Flags')[1].lstrip('$'), 16) & 0x400) != row['independent_mppt']:
            raise ValueError('Saved MPPT mode differs from the declared wiring')
        required = {'PVModule': row.get('pan_name',pan), 'GInverter': row.get('ond_name',ond), 'NModSerie': row['n_mod_serie'],
                    'NStringCh': row['n_string_ch'], 'NInverter': row['n_inverter'], 'NInvMPPT': row['n_inv_mppt']}
        if 'power_sharing_inverter_id' in row:
            sharing = bool(int(sub.one('Flags')[1].lstrip('$'), 16) & 0x100)
            if sharing != (row['power_sharing_inverter_id'] >= 0):
                raise ValueError('Saved power sharing flag differs from the declared inverter group')
            if 'pnom_ac_in_mppt' in row:
                check(f'{idx}.PNomAC_InMPPT', sub.one('PNomAC_InMPPT')[1], float(f"{row['pnom_ac_in_mppt']:.2f}"))
            required['NoOrientation'] = row['orientation_id']
            required['SubArrayId'] = row['subarray_id']
            required['PowerSharingInverterId'] = row['power_sharing_inverter_id']
        for key, expected in required.items():
            check(f'{idx}.{key}', sub.one(key)[1], expected)
        for key, native in [('PMismMPP', 'PMismMPP'), ('ModuleQualityLoss', 'PQualityModU'),
                            ('ModuleQualityLoss', 'PQualityModI'), ('LIDLoss', 'LIDLoss')]:
            if key in losses:
                check(f'{idx}.{native}', sub.one(native)[1], losses[key], 0.0050001)
    if 'UFactor' in losses:
        targets = [b for b in blocks if 'UFactor' in b.fields]
        if len(targets) != 1:
            raise ValueError('Ambiguous thermal factor in saved design')
        check('UFactor', targets[0].one('UFactor')[1], losses['UFactor'], 0.00050001)
    if albedo is not None:
        from pvsyst_auto.workflows._spatial_evidence import read_project_albedo
        checked['monthly_albedo'] = read_project_albedo(store, project, albedo)
    evidence['saved_readback'] = {'verified': True, 'fields': checked, 'effect_verified': False}
