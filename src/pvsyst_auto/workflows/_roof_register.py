"""Review installed roof registers without selecting or applying a design."""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass

from ._constraint_text import SourceText, _cells
from ._roof_register_layout import read_layout, setout_header
from ._roof_register_options import planning_header, planning_roof, review_options
from ._roof_register_wiring import read_wiring, termination_header
from .design_facts import _MAX_FACTS, _add_fact, _issue, _key, _question


_EXCLUDED = re.compile(r'\b(?:obsolete|superseded|draft|example|proposed|illustrative|discarded|not for use|withdrawn)\b', re.I)
_PARTIAL = re.compile(r'\b(?:excerpt|incomplete|partial|sample|truncated|selected rows)\b', re.I)
_ARTICLE = {'field tag or extent', 'article', 'serial or lot', 'state'}
_KINDS = {'design', 'layout', 'schedule', 'single_line'}
_INSTALLED_TABLES = {'setout', 'terminations', 'articles'}


@dataclass(frozen=True)
class _Table:
    text: SourceText
    index: int
    separator: str | None
    columns: list[str]

    def cite_header(self, review, kind):
        header = self.text.lines[self.index]
        source = self.text.evidence(self.index)
        source.update(text=header, **self.text.source.metadata())
        review.explicit('register_header', header, source, {'register': kind})

    def rows(self, review):
        header = self.text.lines[self.index]
        for offset in range(self.index + 1, len(self.text.lines)):
            line = self.text.lines[offset]
            if not line.strip():
                if self.text.source.format == 'csv':
                    continue
                break
            evidence = self.text.evidence(offset)
            evidence.update(text=line, header_line=self.index + 1, header_text=header, **self.text.source.metadata())
            try:
                values = _cells(line, self.separator)
            except csv.Error:
                values = []
            if len(values) != len(self.columns):
                review.ask('register', f"Check the incomplete row in {evidence['source_id']} at line {offset + 1}.")
                continue
            yield dict(zip(self.columns, values)), evidence


def _tables(texts):
    for text in texts:
        for index, line in enumerate(text.lines):
            if not re.search(r'\b(?:line|device|inverter|bay|zone|item|unit|branch|lot|position)\b|serial', line, re.I):
                continue
            outside = re.sub(r'\([^()]*\)', '', line)
            separator = next((char for char in ('\t', '|', ';', ',') if char in outside), None)
            try:
                columns = _cells(line, separator)
            except csv.Error:
                continue
            names = [name if re.match(r'(?:tracker|mppt)\s', name, re.I)
                     else re.sub(r'[_\s-]+', ' ', name).lower() for name in columns]
            if setout_header(names):
                kind = 'setout'
            elif termination_header(names):
                kind = 'terminations'
            elif _ARTICLE.issubset(names):
                kind = 'articles'
            else:
                kind = planning_header(names)
            if kind:
                yield kind, _Table(text, index, separator, names)


class _Review:
    def __init__(self, report, group):
        self.report = report
        self.scope = {'group': group} if group else {}
        self.complete = not any(item['field'].startswith('design_sources') for item in report['issues'])
        self.questions = set()

    def ask(self, field, message):
        self.complete = False
        if field not in self.questions:
            _question(self.report, 'roof.' + field, message)
            self.questions.add(field)

    def issue(self, field, message):
        self.complete = False
        _issue(self.report, 'roof.' + field, message)

    def explicit(self, field, value, source, scope=None, *, unit='', raw=None, column=None,
                 selectable=False, raw_unit=None, depends=()):
        if column:
            source = {**source, 'column': column}
        fact = _add_fact(self.report, 'roof.' + field, value, status='selectable' if selectable else source['kind'],
                         source=source, raw=value if raw is None else raw, depends=depends,
                         unit=unit if raw_unit is None else raw_unit, canonical_unit=unit,
                         scope={**self.scope, **(scope or {})})
        return fact['id']

    def derived(self, field, value, dependencies, unit, scope=None):
        fact = _add_fact(self.report, 'roof.' + field, value, status='derived', canonical_unit=unit,
                         depends=list(dict.fromkeys(dependencies)), scope={**self.scope, **(scope or {})})
        return fact['id']


def _review(texts, tables, review, installed):
    selected = {}
    for kind, table in tables:
        if (kind in _INSTALLED_TABLES) != installed:
            continue
        context = '\n'.join(table.text.lines[:table.index])
        if _PARTIAL.search(context) or _EXCLUDED.search(context):
            review.ask(kind, 'Provide the complete, current roof register before combining records.')
        if kind in selected or len(set(table.columns)) != len(table.columns):
            if kind in selected:
                selected[kind].cite_header(review, kind)
            table.cite_header(review, kind)
            review.issue(kind, 'Identify one controlling roof register with unambiguous columns.')
            return
        selected[kind] = table
    if not installed:
        review_options(review, texts, selected)
        return
    runs, proof = read_layout(review, texts, selected['setout'])
    read_wiring(review, texts, runs, proof, selected.get('terminations'), selected.get('articles'))


def _in_scope(entry, group):
    return (entry.get('kind', 'design') in _KINDS
            and (not group or not entry.get('group') or _key(entry['group']) == _key(group)))


def _missing_sources(config, loaded, group):
    return [entry['id'] for entry in config.get('sources', ()) if _in_scope(entry, group)
            and entry.get('id') and entry['id'] not in loaded
            and (entry.get('text') is not None or str(entry.get('path', '')).lower().endswith(('.txt', '.csv')))]


def review_roof(documents, config, spec, report):
    """Keep physical runs distinct from tracker inputs and from requested scope."""
    group = config.get('group') or report.get('selection', {}).get('group')
    texts = []
    loaded = set()
    for source, block in documents:
        if source.format not in ('text', 'txt', 'csv') or not _in_scope(source.entry, group):
            continue
        loaded.add(source.entry['id'])
        if _EXCLUDED.search(block.text.split('\n', 1)[0]):
            continue
        text = SourceText(source, block)
        text.text = block.text
        texts.append(text)
    tables = list(_tables(texts))
    installed = any(kind == 'setout' for kind, table in tables)
    planning = planning_roof(texts, tables)
    if not installed and not planning:
        return
    groups = {_key(text.source.entry['group']): text.source.entry['group'] for text in texts
              if text.source.entry.get('group')}
    report['review_required'] = True
    if len(groups) > 1:
        _question(report, 'roof.register', 'Select one roof group before linking set-out and termination records.')
        return
    review = _Review(report, group or next(iter(groups.values()), None))
    if installed and planning:
        review.issue('register', 'Separate the installed set-out from proposed roof occupancy before reviewing either design.')
        return
    if missing := _missing_sources(config, loaded, group):
        review.ask('source_coverage', f'Check the extraction of {missing[0]} before using roof totals; a declared source is unavailable.')
    start = len(report['facts'])
    try:
        _review(texts, tables, review, installed)
    except ValueError:
        if len(report['facts']) < _MAX_FACTS:
            raise
        del report['facts'][start:]
        _issue(report, 'roof.register', 'Roof evidence exceeds the 1,000-fact limit; narrow the source set.')
