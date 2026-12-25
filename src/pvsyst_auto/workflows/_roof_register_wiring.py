"""Reconcile installed articles, individual home runs and physical input pairs."""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from ._constraint_text import COUNT, count
from ._roof_register_layout import TAG, claim, clauses, valid_tag
from .design_facts import _question, _topology_blocked


_TRACKER = re.compile(rf'(?:tracker|mppt)\s+({TAG})\s*\(\s*({TAG})\s*,\s*({TAG})\s*\)', re.I)
_EXTENT = re.compile(rf'(?:lines? )?({TAG}) (?:through|to) ({TAG}) (?:west and east|east and west) runs', re.I)


def termination_header(names):
    return bool({'device', 'inverter'}.intersection(names)) and any(
        re.match(r'(?:tracker|mppt)\s', name, re.I) for name in names)


def _tracker_columns(review, table, shared):
    trackers = {}
    if 'inverter' in table.columns and 'device' in table.columns:
        review.issue('string_connection', 'Identify the controlling device column for each termination.')
    identifiers = set()
    for column in table.columns:
        if column in ('inverter', 'device', 'ac way'):
            continue
        match = _TRACKER.fullmatch(column)
        if not match:
            review.ask('string_connection', 'Identify the tracker and ordered input pairs in every termination column.')
            continue
        tracker, first, second = match.groups()
        labels = {first.casefold(), second.casefold()}
        if tracker.casefold() in identifiers or len(labels) != 2:
            review.issue('string_connection', 'Resolve duplicate trackers or input labels in the termination header.')
            continue
        identifiers.add(tracker.casefold())
        if shared and labels != {label.casefold() for label in shared[0]}:
            review.issue('shared_tracker', 'The tracker input labels disagree with the stated pair assignment.')
        trackers[tracker] = column, (first, second)
    return trackers


def _connections(review, table, shared):
    connections = defaultdict(list)
    devices = Counter()
    if not table:
        review.ask('string_connection', 'Supply the device, tracker and ordered input pairs for every run.')
        return {}, set()
    trackers = _tracker_columns(review, table, shared)
    for row, evidence in table.rows(review):
        device = row.get('device') or row.get('inverter')
        if not device or not valid_tag(device):
            review.ask('string_connection', 'Identify the inverter on each termination row.')
            continue
        devices[device] += 1
        if row.get('ac way'):
            review.explicit('ac_way', row['ac way'], evidence, {'device': device}, column='ac way')
        for tracker, (column, ports) in trackers.items():
            tags = [part.strip() for part in row[column].split(',')]
            if len(tags) != len(ports):
                review.ask('string_connection', f'Confirm the input order for {device}, tracker {tracker}.')
                continue
            for tag, port in zip(tags, ports):
                if not valid_tag(tag):
                    review.ask('string_connection', f'Identify the run on {device}, tracker {tracker}, input {port}.')
                    continue
                scope = {'device': device, 'tracker': tracker, 'port': port, 'circuit': tag}
                reference = review.explicit('string_connection', tag, evidence, scope, column=column)
                connections[tag].append((scope, reference))
    folded = Counter(device.casefold() for device in devices.elements())
    if any(count > 1 for count in folded.values()):
        review.issue('string_connection', 'Resolve duplicate inverter rows in the roof terminations.')
    if any(len(links) > 1 for links in connections.values()):
        review.issue('string_connection', 'A physical run is assigned to more than one input pair.')
    unique = {tag: links[0] for tag, links in connections.items()
              if len(links) == 1 and folded[links[0][0]['device'].casefold()] == 1}
    return unique, set(devices)


def _line_order(line):
    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold()) for part in re.split(r'(\d+)', line))


def _compare_tags(review, field, expected, observed, label):
    missing = sorted(expected - observed)
    extra = sorted(observed - expected)
    if missing and extra:
        review.issue(field, f'Conflicting {label} tags: {missing[0]} is absent from the terminations and {extra[0]} is unexpected.')
    elif missing or extra or not expected:
        review.ask(field, f'Reconcile the complete {label} tag list with the termination sheet.')


def _installed(review, table, runs, devices):
    if not table:
        review.ask('installed_article', 'Provide the installed run extent and inverter tags with article and serial or lot records.')
        return []
    lines = sorted({run.line for run in runs.values()}, key=_line_order)
    covered = False
    references = []
    installed = set()
    device_keys = set()
    serials = set()
    installed_items = set()
    inactive_items = {}
    for row, evidence in table.rows(review):
        extent, article, serial = row['field tag or extent'], row['article'], row['serial or lot']
        state = row['state'].casefold()
        identity = (extent.casefold(), serial.casefold())
        if state in ('not installed', 'removed', 'returned', 'withdrawn', 'replaced'):
            inactive_items[identity] = row, evidence
        if state != 'installed':
            continue
        installed_items.add(identity)
        span = _EXTENT.fullmatch(extent)
        if not extent or not valid_tag(article) or not valid_tag(serial):
            review.ask('installed_article', 'Confirm each installed article, tag or extent and serial or lot.')
            continue
        scope = {'extent': extent, 'state': row['state']}
        if row.get('supplier'):
            scope['supplier'] = row['supplier']
        if span:
            if covered or (lines and span.groups() != (lines[0], lines[-1])):
                review.issue('installed_article', 'The installed module extent does not uniquely match the roof lines.')
            covered = True
        elif valid_tag(extent):
            if extent.casefold() in device_keys or serial.casefold() in serials:
                review.issue('installed_serial_or_lot', 'Resolve duplicate installed device tags or serials.')
            installed.add(extent)
            device_keys.add(extent.casefold())
            serials.add(serial.casefold())
            if extent in devices:
                scope['device'] = extent
        else:
            review.ask('installed_article', 'Match the installed extent to the set-out and termination identifiers.')
        references.append(review.explicit('installed_article', article, evidence, scope, column='article'))
        references.append(review.explicit('installed_serial_or_lot', serial, evidence, {**scope, 'article': article},
                                          column='serial or lot'))
    for identity, (row, evidence) in inactive_items.items():
        if identity in installed_items:
            scope = {'extent': row['field tag or extent'], 'serial_or_lot': row['serial or lot']}
            review.explicit('inactive_state', row['state'], evidence, scope, column='state')
            review.issue('installed_serial_or_lot', 'The same item is reported installed and inactive. Confirm the governing installation record.')
    if not covered:
        review.ask('installed_article', 'Confirm the full installed west and east run extent.')
    _compare_tags(review, 'installed_serial_or_lot', installed, devices, 'installed device')
    return references


def _lengths(review, runs, proof, series, connections):
    coverage, fitted = proof['coverage'], proof['fitted']
    if not (series and coverage and fitted):
        return []
    if series[0] != coverage[0]:
        review.issue('run_series', 'The series rule and surveyed roof set-out name different registers.')
        return []
    references = []
    for tag, run in runs.items():
        depends = [*run.references, fitted[1], coverage[1], series[1]]
        scope = run.scope
        if tag in connections:
            endpoint, reference = connections[tag]
            scope.update(endpoint)
            depends.append(reference)
        references.append(review.derived('run_modules_per_string', run.frames, depends, 'modules/string', scope))
    return references


def _totals(review, runs, connections, references, series, shared):
    if _topology_blocked(review.report):
        review.ask('register', 'Resolve the existing array count or connection conflict before using roof totals.')
        return
    ports = defaultdict(list)
    for endpoint, reference in connections.values():
        ports[endpoint['device'], endpoint['tracker']].append(reference)
    lengths = {run.frames for run in runs.values()}
    loads = {len(links) for links in ports.values()}
    totals = [('module_count', sum(run.frames for run in runs.values()), 'modules'),
              ('string_count', len(runs), 'strings'), ('used_mppt_count', len(ports), 'trackers'),
              ('inverter_count', len({device for device, tracker in ports}), 'inverters')]
    if len(lengths) == 1:
        totals.append(('modules_per_string', next(iter(lengths)), 'modules/string'))
    if len(loads) == 1:
        totals.append(('strings_per_mppt', next(iter(loads)), 'strings/tracker'))
    prior = {fact['id']: fact['value'] for fact in review.report['facts']}
    resolved = review.report.get('resolved', {})
    if len(lengths) > 1 and ('modules_per_string' in resolved or prior.get(resolved.get('uniform_strings')) == 1):
        review.issue('modules_per_string', 'The installed runs differ in length, contrary to the resolved uniform string length.')
    allocation = {f'{device}/{tracker}'.casefold(): len(links) for (device, tracker), links in ports.items()}
    if 'mppt_allocation' in resolved and prior.get(resolved['mppt_allocation']) != allocation:
        review.issue('mppt_allocation', 'Reconcile the resolved device and tracker allocation with the physical roof terminations.')
    for field, value, unit in totals:
        if field in resolved and prior.get(resolved[field]) != value:
            review.issue(field, f'The installed roof register gives {value} {unit}, contrary to the resolved design. Confirm scope and revision.')
    if not review.complete:
        return
    counts = []
    for (device, tracker), links in ports.items():
        counts.append(review.derived('mppt_string_count', len(links), [*links, series, shared], 'strings',
                                     {'device': device, 'tracker': tracker}))
    dependencies = references + counts
    for field, value, unit in totals:
        review.derived(field, value, dependencies, unit)
    _question(review.report, 'roof.register', 'Confirm the reconciled roof runs and physical input allocation before modelling.')


def read_wiring(review, texts, runs, proof, terminations, articles):
    series = claim(review, texts, 'run_series',
                   rf'\b(?:each|every) (?:home )?run in ({TAG}) (?:is|forms) (?:one|a single) '
                   r'(?:series circuit|string) (?:of|using) all (?:the )?modules in (?:its own|that|the) run\b',
                   'Confirm which set-out has one series string containing every fitted module in its own run.')
    shared = claim(review, texts, 'shared_tracker',
                   rf'\bpair ({TAG}) and pair ({TAG}) share (?:one|a single) (?:independent )?(?:tracker|mppt)\b',
                   'Confirm which input pairs share an independent tracker.')
    connections, devices = _connections(review, terminations, shared)
    _compare_tags(review, 'string_connection', runs.keys(), connections.keys(), 'roof circuit')
    installed = _installed(review, articles, runs, devices)
    lengths = _lengths(review, runs, proof, series, connections)
    if review.complete and lengths:
        _totals(review, runs, connections, [*lengths, *installed, proof['pair'][1]], series[1], shared[1])


_BAY_WIRING = (
    rf'(?m)^[^\S\r\n]*({TAG}) (?:bay|zone) strings (?:->|→) cabinets? ([^\r\n]{{1,180}}?) (?:->|→) '
    r'individual ([1-9][0-9]{0,5}(?:\.[0-9]+)?) A ways? ([^\r\n]{1,180})(?=\r?$)'
)


def _tag_list(raw):
    if raw.strip().casefold() == 'n/a':
        return ['']
    return [tag.strip() for tag in re.split(r'\s*(?:,\s*(?:and\s+)?|/|\band\b)\s*', raw, flags=re.I)]


def bay_wiring(review, texts, bays):
    routed = set()
    cabinets = set()
    ways = set()
    for match, evidence in clauses(texts, _BAY_WIRING):
        name, raw_tags, rating, raw_ways = match.groups()
        tags = _tag_list(raw_tags)
        labels = _tag_list(raw_ways)
        if not all(valid_tag(tag) for tag in tags + labels):
            review.ask('cabinet_tags', f'Confirm the cabinet and way tags assigned to {name}.')
            continue
        scope = {'bay': name}
        review.explicit('cabinet_tags', tags, evidence, scope, raw=raw_tags)
        review.explicit('ac_way_tags', labels, evidence, scope, raw=raw_ways)
        review.explicit('way_current_limit_a', float(rating), evidence, scope, raw=rating, unit='A')
        if name.casefold() in routed or len(tags) != len(labels):
            review.issue('cabinet_tags', f'Check duplicate routes and the number of individual cabinet ways in {name}.')
        routed.add(name.casefold())
        for assigned, identifiers in ((cabinets, tags), (ways, labels)):
            for identifier in identifiers:
                if identifier.casefold() in assigned:
                    review.issue('cabinet_tags', f'Confirm the repeated cabinet or way assignment {identifier}.')
                assigned.add(identifier.casefold())
    if bays - routed and routed - bays:
        review.issue('cabinet_tags', 'Reconcile the bay names in the roof and electrical schedules.')
    elif not routed or bays != routed:
        review.ask('cabinet_tags', 'Confirm the permitted cabinet routes and dedicated ways for every roof bay.')


def branch_wiring(review, table):
    if not table:
        review.ask('branch_ways', 'Provide the required and optional branch schedule and production board limit.')
        return
    references = []
    branch_ids = set()
    board = None
    board_seen = False
    required = optional = 0
    for row, evidence in table.rows(review):
        name, current, release = row['branch schedule'], row['individual way'], row['release']
        if name.casefold() == 'production board':
            limit = re.fullmatch(r'([1-9][0-9]{0,5}(?:\.[0-9]+)?) A continuous', current, re.I)
            if board_seen:
                review.issue('board_current_limit_a', 'Identify one controlling production board duty.')
            board_seen = True
            if limit and release.casefold() == 'combined line duty':
                board = review.explicit('board_current_limit_a', float(limit[1]), evidence, {'basis': release},
                                        raw=limit[1], column='individual way', unit='A')
            continue
        tags = _tag_list(name)
        rating = re.fullmatch(r'([1-9][0-9]{0,5}(?:\.[0-9]+)?) A', current, re.I)
        rule = re.fullmatch(rf'(fit|optional) {COUNT} blocks?( each)?', release, re.I)
        ambiguous = any(re.fullmatch(r'[a-z]*\d+-[a-z]*\d+', tag, re.I) for tag in tags)
        if (not rating or not rule or not count(rule[2]) or ambiguous or not all(valid_tag(tag) for tag in tags)
                or len(tags) > 1 and not rule[3]):
            review.ask('branch_ways', 'Confirm the individual current and released number of blocks on each branch.')
            continue
        quantity = count(rule[2])
        selectable = rule[1].lower() == 'optional'
        for tag in tags:
            if tag.casefold() in branch_ids:
                review.issue('branch_ways', f'Branch {tag} has more than one release entry.')
            branch_ids.add(tag.casefold())
            scope = {'branch': tag, 'release': rule[1].lower()}
            review.explicit('branch_current_limit_a', float(rating[1]), evidence, scope, raw=rating[1],
                            column='individual way', unit='A')
            references.append(review.explicit('blocks_per_branch', [0, quantity] if selectable else quantity,
                                               evidence, scope, raw=release, column='release', unit='blocks/branch',
                                               selectable=selectable))
            if selectable:
                optional += quantity
            else:
                required += quantity
    if not board or not references:
        review.ask('branch_ways', 'Verify the full list of branch releases and combined board line duty.')
    elif review.complete:
        scope = {'basis': 'listed branches'}
        if required:
            review.derived('required_branch_blocks', required, references, 'blocks', scope)
        if optional:
            review.derived('optional_branch_blocks', optional, references, 'blocks', scope)
