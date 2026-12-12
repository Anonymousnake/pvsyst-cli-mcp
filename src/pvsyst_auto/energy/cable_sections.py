"""Keep PVsyst circuit cable definitions and the loss model's subarray scalars consistent."""
from __future__ import annotations

import re

from pvsyst_auto.pvobject import replace_value

ISO60228_SECTIONS = dict(zip((10, 16, 25, 35, 50, 70, 95, 120, 150, 185, 240, 300, 400, 500, 630, 800, 1000, 1200), range(5, 23)))
_SECTION_IDS = {f'ISO60228_{k}': str(v) for k, v in ISO60228_SECTIONS.items()}


def section_index(section):
    if section not in _SECTION_IDS:
        raise ValueError(f'Unknown AC section {section!r}. Supply an explicit ISO60228 section')
    return _SECTION_IDS[section]


def ac_subarray_edits(lines, sub, length, section):
    """A CableDefinition alone does not activate AC loss when ACWireNoSect is zero."""
    idx = sub.one('ACWireLength')[0]
    edits = [(idx, idx+1, [replace_value(lines[idx], f'{length:.1f}')])]
    code = section_index(section)
    if 'ACWireNoSect' in sub.fields:
        pos = sub.one('ACWireNoSect')[0]
        edits.append((pos, pos+1, [replace_value(lines[pos], code)]))
    else:
        indent = re.match(r'[ \t]*', lines[idx]).group()
        eol = '\r\n' if lines[idx].endswith('\r\n') else '\n'
        edits[0][2].insert(0, f'{indent}ACWireNoSect={code}{eol}')
    return edits


def section_by_subarray(inverters, subs):
    """Preserve heterogeneous sections only where each electrical owner is unambiguous."""
    if not inverters or not subs:
        raise ValueError('AC wiring requires inverter and subarray records')
    if len({metal for _,metal,*_ in inverters}) != 1:
        raise ValueError('Mixed AC metals cannot share ACWireMetal. Specify one metal explicitly')
    choices = {sec for _,_,sec,*_ in inverters}
    if len(choices) == 1:
        return [next(iter(choices))] * len(subs)
    mapped = {}
    for node, _, section, *_ in inverters:
        pending = [node]
        while pending:
            item = pending.pop()
            pending.extend(item.children)
            sid = item.one('SubArrayId')
            if sid not in (None, '0', '-1') and mapped.setdefault(sid, section) != section:
                raise ValueError(f'Conflicting AC sections for subarray {sid}')
    ids = [sub.one('SubArrayId')[1] for sub in subs]
    if set(ids) != set(mapped) or len(set(ids)) != len(ids):
        raise ValueError('Cannot match AC sections to subarrays. Supply a common section explicitly')
    return [mapped[sid] for sid in ids]
