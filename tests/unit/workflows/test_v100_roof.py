from __future__ import annotations

import hashlib
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from pvsyst_auto.workflows._design_facts_extract import _Block, _Source
from pvsyst_auto.workflows._project_intake import decision_brief
from pvsyst_auto.workflows._roof_register import review_roof
from pvsyst_auto.workflows.design_facts import _collect, resolve_design_facts


SURVEY = '''Accepted deck, 37.9 m east-west by 24.1 m north-south.
Setout schedule PL-64 lists every rack line.
Every line has a west run and an east run separated by a 2.13 m aisle.
Counts represent installed modules per run.'''
SET_OUT = '''line,east_circuit,low_Y_m,west_frames,west_X_m,west_circuit,east_frames
N8,BR-3,3.450,12,2.9,AP-5,12
N9,GB-1,8.900,12,3.1,PC-8,12'''
WIRING = '''Every run in PL-64 forms a single string using all
modules in that run. Pair x and pair y share one MPPT.

inverter  MPPT 6 (y,x)   MPPT 9 (x,y)   AC way
U-71      PC-8,BR-3      AP-5,GB-1      CB12'''
ASSETS = '''article,serial_or_lot,field_tag_or_extent,state,supplier
SE-5,B27,N8 to N9 east and west runs,installed,Ray Works
FD4,S-888,U-71,installed,Riverbank
FD6,S-002,U-72,received,Riverbank'''


def _facts(report, name):
    return [fact for fact in report['facts'] if fact['field'] == 'roof.' + name]


class InstalledRoofTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.workspace = Path(scratch.name)
        self.spec, self.report = resolve_design_facts(self.workspace, {'scope': 'ground_fixed'})

    def review_collected(self, additional, *, layout=SET_OUT):
        entries = [{'id': f'src{index}', 'kind': 'design', 'text': text}
                   for index, text in enumerate((SURVEY, layout, WIRING, ASSETS))]
        entries.append({'id': 'other', 'kind': 'schedule', **additional})
        config = {'sources': entries, 'inspect_only': True}
        initial = {'issues': [], 'warnings': [], 'questions': [], 'sources': []}
        documents = []
        rows = _collect(self.workspace, config, initial, document_blocks=documents)
        spec, report = resolve_design_facts(self.workspace, {'design_sources': config}, collected=(rows, initial['sources']))
        previous = deepcopy(report['resolved'])
        review_roof(documents, config, spec, report)
        self.assertEqual(previous, report['resolved'])
        return report, initial['issues']

    def review(self, *, survey=SURVEY, layout=SET_OUT, wiring=WIRING, assets=ASSETS, group=None,
               selection=None, report=None):
        sources = [('survey', 'layout', 'txt', survey), ('lines', 'schedule', 'csv', layout),
                   ('wires', 'single_line', 'text', wiring), ('devices', 'design', 'csv', assets)]
        documents = []
        for name, kind, form, text in sources:
            if not text:
                continue
            entry = {'id': name, 'kind': kind, 'revision': 'C2'}
            if group:
                entry['group'] = group.get(name, 'north')
            source = _Source(entry, hashlib.sha256(text.encode()).hexdigest(), form)
            documents.append((source, _Block(text)))
        result = deepcopy(report or self.report)
        config = {'group': selection} if selection else {}
        review_roof(documents, config, self.spec, result)
        return result

    def test_reconciles_by_tag_not_position_and_never_applies(self):
        report = self.review()
        self.assertTrue(report['review_required'])
        self.assertEqual([], report['issues'])
        self.assertEqual({'scope': 'ground_fixed'}, self.spec)
        for key in ('applied', 'resolved', 'selection', 'topology'):
            self.assertEqual({}, report[key])
        self.assertEqual(self.report.keys(), report.keys())
        for name, value in [('module_count', 48), ('string_count', 4), ('modules_per_string', 12),
                            ('inverter_count', 1), ('used_mppt_count', 2), ('strings_per_mppt', 2)]:
            total, = _facts(report, name)
            self.assertEqual((value, 'derived'), (total['value'], total['status']))
            self.assertTrue(total['depends_on'])
        lengths = {fact['scope']['circuit']: fact for fact in _facts(report, 'run_modules_per_string')}
        self.assertEqual({'line': 'N9', 'run': 'west', 'circuit': 'PC-8', 'device': 'U-71',
                          'tracker': '6', 'port': 'y'}, lengths['PC-8']['scope'])
        self.assertEqual('x', lengths['BR-3']['scope']['port'])
        self.assertEqual([2, 2], [fact['value'] for fact in _facts(report, 'mppt_string_count')])
        serials = _facts(report, 'installed_serial_or_lot')
        self.assertEqual(['B27', 'S-888'], [fact['value'] for fact in serials])
        self.assertEqual('U-71', serials[1]['scope']['device'])
        self.assertIn(serials[1]['id'], _facts(report, 'inverter_count')[0]['depends_on'])
        self.assertIn(_facts(report, 'string_connection')[0]['id'], lengths['PC-8']['depends_on'])
        decision_brief(self.spec, report)
        self.assertEqual('C', _facts(report, 'module_count')[0]['grade'])

    def test_preserves_source_coordinates_and_original_precision(self):
        report = self.review()
        first = _facts(report, 'low_y_m')[0]
        self.assertEqual((3.45, '3.450', 'm', 'schedule'), tuple(first[key] for key in ('value', 'raw_value', 'unit', 'status')))
        evidence = first['source']
        self.assertEqual((1, 2, SET_OUT.splitlines()[1], 'lines'),
                         tuple(evidence[key] for key in ('header_line', 'line', 'text', 'source_id')))
        self.assertEqual(hashlib.sha256(SET_OUT.encode()).hexdigest(), evidence['sha256'])
        rule = _facts(report, 'run_series')[0]['source']
        self.assertEqual((1, 2, 'C2'), (rule['line'], rule['end_line'], rule['revision']))
        self.assertIn('all\nmodules', rule['text'])
        self.assertEqual(2.13, _facts(report, 'walkway_m')[0]['value'])
        self.assertEqual(37.9, _facts(report, 'width_m')[0]['value'])

    def test_changed_fitted_count_does_not_imply_uniform_length(self):
        report = self.review(layout=SET_OUT.replace('12,2.9', '15,2.9'))
        self.assertEqual(51, _facts(report, 'module_count')[0]['value'])
        self.assertEqual([], _facts(report, 'modules_per_string'))
        lengths = {fact['scope']['circuit']: fact['value'] for fact in _facts(report, 'run_modules_per_string')}
        self.assertEqual({'AP-5': 15, 'BR-3': 12, 'PC-8': 12, 'GB-1': 12}, lengths)



    def assert_no_totals(self, report):
        for field in ('string_count', 'module_count', 'inverter_count', 'used_mppt_count', 'modules_per_string'):
            self.assertEqual([], _facts(report, field))
        self.assertTrue(report['issues'] or report['questions'])








    def test_physical_line_count_and_row_totals_are_independent_checks(self):
        survey = SURVEY.replace('every rack line', 'all two rack lines')
        header, first, second = SET_OUT.splitlines()
        layout = f'{header},total_frames\n{first},24\n{second},24'
        report = self.review(survey=survey, layout=layout)
        self.assertEqual(2, _facts(report, 'declared_line_count')[0]['value'])
        self.assertEqual([24, 24], [fact['value'] for fact in _facts(report, 'line_frames')])
        self.assertEqual(48, _facts(report, 'module_count')[0]['value'])
        for change in ({'survey': survey.replace('two', '3')}, {'layout': layout.replace('24', '22', 1)},
                       {'layout': SET_OUT.replace('8.900,12,3.1', '3.45,12,2.90')}):
            with self.subTest(change=change):
                invalid = self.review(**change)
                self.assert_no_totals(invalid)
                self.assertTrue(invalid['issues'])

    def test_duplicate_circuit_on_an_incomplete_row_is_not_a_unique_string(self):
        report = self.review(layout=SET_OUT.replace('PC-8,12', 'AP-5,12').replace('8.900,12', '8.900,'))
        self.assert_no_totals(report)
        self.assertNotIn('AP-5', {fact['scope']['circuit'] for fact in _facts(report, 'run_modules_per_string')})
        self.assertTrue(report['issues'])

    def test_unresolved_removal_invalidates_an_installed_serial(self):
        report = self.review(assets=ASSETS + '\nFD4,S-888,U-71,removed,Riverbank')
        self.assert_no_totals(report)
        self.assertIn('roof.installed_serial_or_lot', {issue['field'] for issue in report['issues']})
        evidence, = _facts(report, 'inactive_state')
        self.assertEqual(('removed', 5, 'S-888'), (evidence['value'], evidence['source']['line'], evidence['scope']['serial_or_lot']))


    def test_matching_total_but_different_tracker_allocation_is_a_conflict(self):
        prior = deepcopy(self.report)
        prior['facts'].append({'id': 'f1', 'field': 'mppt_allocation', 'value': {'u-71/6': 2, 'u-71/10': 2}})
        prior['resolved']['mppt_allocation'] = 'f1'
        report = self.review(report=prior)
        self.assert_no_totals(report)
        self.assertIn('roof.mppt_allocation', {issue['field'] for issue in report['issues']})

    def test_does_not_join_groups_or_process_unrelated_schedules(self):
        self.assertEqual(self.report, self.review(layout='rack,strip,panels\nR3,B1,42'))
        group = {'devices': 'south'}
        self.assert_no_totals(self.review(group=group))
        selected = self.review(group=group, selection='north')
        self.assert_no_totals(selected)
        self.assertFalse(_facts(selected, 'installed_article'))
        self.assertTrue(all(fact['scope']['group'] == 'north' for fact in selected['facts']))

    def test_failed_extraction_or_evidence_limit_cannot_publish_totals(self):
        previous = deepcopy(self.report)
        previous['issues'].append({'field': 'design_sources.sources.bad', 'message': 'Unusable source'})
        self.assert_no_totals(self.review(report=previous))
        previous['facts'] = [{'field': 'other'}] * 998
        report = self.review(report=previous)
        self.assertEqual(previous['facts'], report['facts'])
        self.assertIn('1,000-fact limit', report['issues'][-1]['message'])


BAYS = '''zone,seats_in_zone,X_min_m,X_max_m,seat_pitch_m,Y_max_m,Y_min_m,first_low_Y_m
Amber,3,1.5,19.5,4.2,14.3,1,2.1
Blue,4,24,42,3.6,14.9,1,2.3'''
DECK = '''Deck, 45 m east-west by 18 m north-south.
Each seat may be empty or carry one complete table. Seat pitch runs north.
Each table has three equal landscape courses. Leave 35 mm between columns.
Allow 1750 mm clear between occupied tables.
No DC circuit may cross the aisle. Continuous wiring inside each bay is allowed.'''
FEEDERS = '''Circuit choices
Amber zone strings -> cabinet VA -> individual 80 A way 11
Blue zone strings -> cabinets VB and VC -> individual 90 A ways 13 and 15
Cable -> 270 A collector
One converter per labelled cabinet, all cabinets required.
An occupied tracker accepts one or three equal strings. Unused trackers may be isolated.'''
LIMITS = '''We require 71.25 to 86.75 kWdc inclusive.
DC/AC ratio shall be between 1.01 and 1.24 inclusive per converter and for the plant.
Use one string length, equal strings per converter and one subarray.'''
LOTS = '''lot,supplier,released codes,allocation
Q,Foundry,QA-4 or QB-2,one type throughout'''
RAILS = '''Register dimensions are in millimeters.
item  X extent  Y extent  constraint
outside roof  0:62000  0:27700  deck
rail allocation  2000:60000  3300:25100  clear envelope
first bearing line  4000:58000  3800  datum
repeat bearing lines  4000:58000  step 3100 north  6 after first

unit  dimension or count  scope
frame joint  12 clear  inside one cassette
module frames  5 side by side  per cassette
complete cassettes  3 minimum, 7 maximum  per occupied line
continuous rail row  1  per occupied line
access depth  1300 minimum in plan  between occupied rows

Use a uniform cassette count on each occupied row.
Lay occupied rows in sequence from first bearing. Final bearing is optional.
Strings may cross cassette joints and row ends.'''
BRANCHES = '''Branch schedule  individual way  release
L2 / L4 / L6  85 A  fit one block each
L9  95 A  optional one block
Production board  310 A continuous  combined line duty

Each block is one complete converter. No parallel strings, shared trackers or combiners.
One positive/negative pair per occupied tracker. Equal populations across blocks.'''
MANDATE = '''DC range is 133 through 158 kWp inclusive.
Block DC loading is 1.07 through 1.18 times nominal AC inclusive.
Use all connected blocks identically. Keep one module type and one converter type.'''
RELEASE = '''position,item code,source,purchasing status
D2,PK-3,Works,dedicated module lot
D5,PK-4,Works,other contract only
S5,ZC-88,Plant,eligible block
S8,ZC-93,Plant,eligible block'''


class RoofChoiceTests(unittest.TestCase):
    def review(self, *notes):
        with TemporaryDirectory() as scratch:
            spec, report = resolve_design_facts(Path(scratch), {'scope': 'ground_fixed'})
        original = deepcopy(report)
        documents = []
        for index, text in enumerate(notes):
            form = 'csv' if text.startswith(('zone,', 'bay,', 'line,', 'position,', 'lot,')) else 'txt'
            entry = {'id': f'note{index}', 'kind': 'schedule' if form == 'csv' else 'design', 'revision': '7'}
            source = _Source(entry, hashlib.sha256(text.encode()).hexdigest(), form)
            documents.append((source, _Block(text)))
        review_roof(documents, {}, spec, report)
        self.assertEqual(original.keys(), report.keys())
        self.assertEqual({'scope': 'ground_fixed'}, spec)
        for key in ('applied', 'selection', 'resolved', 'topology'):
            self.assertEqual(original[key], report[key])
        for field in ('module_count', 'inverter_count', 'string_count', 'used_mppt_count', 'string_connection',
                      'installed_article', 'installed_serial_or_lot'):
            self.assertFalse(_facts(report, field))
        if report['facts']:
            self.assertTrue(report['review_required'])
            self.assertTrue(report['questions'] or report['issues'])
        return report


    def test_cabinet_routes_and_current_limits_belong_to_each_bay(self):
        report = self.review(BAYS, FEEDERS.replace('\n', '\r\n'))
        self.assertEqual([['VA'], ['VB', 'VC']], [fact['value'] for fact in _facts(report, 'cabinet_tags')])
        self.assertEqual([80, 90], [fact['value'] for fact in _facts(report, 'way_current_limit_a')])
        self.assertEqual(270, _facts(report, 'collector_current_limit_a')[0]['value'])
        self.assertEqual('Blue', _facts(report, 'ac_way_tags')[1]['scope']['bay'])
        self.assertEqual((2, FEEDERS.splitlines()[1]), tuple(_facts(report, 'cabinet_tags')[0]['source'][key]
                                                           for key in ('line', 'text')))
        self.assertTrue(_facts(report, 'strings_per_occupied_tracker')[0]['scope']['equal_strings'])
        for change in (FEEDERS.replace('VB', 'VA'), FEEDERS.replace('Amber', 'White')):
            self.assertTrue(self.review(BAYS, change)['issues'])

    def test_invalid_or_incomplete_bays_and_unapproved_target(self):
        for change in (BAYS.replace('Blue', 'Amber'), BAYS.replace('24,42', '42,24'), BAYS.replace('3.6,', '0,')):
            self.assertTrue(self.review(change)['issues'])
        report = self.review(BAYS.replace('Blue,4,', 'Blue,,'), 'Do not target 150 to 170 kWp inclusive.')
        self.assertFalse(_facts(report, 'dc_range_kwp'))
        self.assertEqual([3], [fact['value'] for fact in _facts(report, 'available_seats')])
        self.assertIn('roof.available_seats', {question['field'] for question in report['questions']})
        reversed_limit = self.review(BAYS, LIMITS.replace('71.25', '99.5'))
        self.assertTrue(reversed_limit['issues'])
        self.assertFalse(_facts(reversed_limit, 'dc_range_kwp'))











    def test_field_coordinates_and_bank_capacity_are_not_a_roof(self):
        land = ('Register dimensions in metres.\nitem  X extent  Y extent  constraint\n'
                'outer field  0:180  0:110  boundary\narray strip  4:176  6:86  lease limits')
        racks = 'bank,table,available_rows,first_low_Y_m,row_pitch_m\nSouth,F01,13,5.2,7.4'
        report = self.review(land, racks, LIMITS, BRANCHES)
        self.assertFalse(report['facts'] or report['issues'] or report['questions'] or report['review_required'])
