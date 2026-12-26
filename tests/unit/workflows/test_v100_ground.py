from copy import deepcopy
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.workflows._design_facts_extract import _Block, _Source
from pvsyst_auto.workflows._ground_register import review_ground
from pvsyst_auto.workflows.design_facts import _add_fact, _collect, resolve_design_facts


_RECORD = '''Field setout
Total rack rows: 2
Converter allocation: one per rack row
Uniform build across the field.
Rack details (dimensions in mm)
Two landscape courses up the slope; 11 modules across per course.
Frame gap along the course 13; clear joint between courses 19 on slope.
T001 onwards are complete tables, west to east.

At each T position the entire low course is one series circuit landed on D;
the entire high course is one series circuit landed on C.
Both land at the row unit, tracker number equal to T number.
C and D are separate sockets of that tracker.
No other landings, parallels or row transfers.'''
_ROWS = '''Row,West_E_m,Toe_N_m,Tables,Clear_EW_m,Unit_tag,Bank,Way
Q2,8.5,19.12,3,0.4,M-21,B3,2
Q1,6,8.11,2,0.6,M-39,B3,1'''

_BANKED_ROWS = '''Row,West_E_m,Toe_N_m,Tables,Clear_EW_m,Unit_tag,Bank,Way
A01,4,5,3,0.9,U02,North,1
A02,4,16,3,0.9,U03,North,2
A03,4,27,3,0.9,U01,South,1
A04,4,38,3,0.9,U04,South,2'''

_STRIPS = '''Surveyed strips. Local meters, site coordinates.
Rectangle 203 east by 99 north. All rows start at east 3.7.
Row within bank    1    2    3
Red northing     4.5    13.5    22.5
Blue northing    60.0    69.0    79.0

Lease option    Westmost bay    Last bay available    Permitted take-up
Blue            03              11                    06 or 07 bays
Red             01              08                    05 or 06 bays

Each bay spans all three rows of its own bank.
Per bay in each row: 2 cassettes abreast, west and east, 430 mm clear between.
Cassette order lines (portrait; long frame edge north-south)
Type    Courses up slope    Modules side by side per course
F4      2                   5
F6      4                   6'''

_BAYS = '''Select equipment for the two leased strips.
Use equal numbers of complete bays in each strip.
Connected module nameplate: 730 to 950 kWp inclusive.
DC nameplate divided by nominal AC: 1.08 to 1.22 inclusive for each conversion unit.
PV module    1 per frame opening
Inverter     1 per occupied bay within a bank
Each cassette in series as a single string.
In each bay connect west and east cassettes of each row to separate ports K
and J of the same-numbered tracker on the bay unit.'''

_LANES = '''Ground array for the two service blocks.
Meters east and north, east extent 140, north extent 78.
Block    First lane N    Lane count    Pitch N    Service lines N after block
Lake     5.35            2             9.20       21.0 / 27.0
Ridge    36.8            3             10.0       -

Lane positions are numbered south to north anew in each block.
Choose 3, 5 or 7 complete tables per lane.
Small bed Z5    Wide bed Z8
Frames across east      5       8
Levels up slope         5       5
Frame long axis         east-west    east-west
Clear east joint mm     9       10
Clear slope joint mm    17      18'''

_BEDS = '''Plant DC at STC between 0.82 and 1.01 MWp inclusive.
Each generator group behind one inverter between 1.18 and 1.42 kWp per nominal kW AC inclusive.
Inverter    ALP-79    one per lane
Laminate    SOL-01    every bed opening
Each bed uses its own tracker in west-to-east order from input 2 on the lane inverter.
Connect the three lowest levels as one series string on port A1 and
the upper two as a separate series string on port B5.
No inter-bed links, split strings or external joins.'''


class GroundRegisterTests(unittest.TestCase):
    def review(self, record=_RECORD, rows=_ROWS, ratings=None, groups=('', '')):
        documents = []
        for index, text in enumerate((record, rows)):
            entry = {'id': f'source{index}', 'kind': 'design', 'group': groups[index], 'revision': 'R8'}
            source = _Source(entry, hashlib.sha256(text.encode()).hexdigest(), 'text')
            documents.append((source, _Block(text)))
        report = {'facts': [], 'issues': [], 'questions': [], 'review_required': False,
                  'resolved': {}, 'selection': {}, 'applied': {}}
        for field, value in (ratings or {}).items():
            report['resolved'][field] = _add_fact(report, field, value, status='datasheet')['id']
        spec = {'scope': 'roof', 'tilt': 4}
        original = deepcopy((spec, report['resolved'], report['selection'], report['applied']))
        review_ground(documents, {}, spec, report)
        self.assertEqual(original, (spec, report['resolved'], report['selection'], report['applied']))
        prior = set()
        for fact in report['facts']:
            if fact['status'] == 'derived':
                self.assertTrue(fact['depends_on'])
                self.assertTrue(set(fact['depends_on']) <= prior)
            prior.add(fact['id'])
        self.report = report
        self.facts = {item['field']: item['value'] for item in report['facts']}

    def items(self, field):
        return [item for item in self.report['facts'] if item['field'] == 'ground.' + field]

    def test_nonuniform_setout_preserves_tags_coordinates_and_dependencies(self):
        self.review(ratings={'module.pnom_wp': 440, 'inverter.nominal_ac_kw': 22})
        self.assertFalse(self.report['issues'])
        self.assertTrue(self.report['review_required'])
        for field, expected in {'row_pitch_m': 11.01, 'module_count': 110, 'table_count': 5,
                                'string_count': 10, 'used_mppt_count': 5, 'modules_per_string': 11,
                                'installed_dc_kw': 48.4, 'installed_ac_kw': 44, 'frame_gap': 13}.items():
            self.assertEqual(expected, self.facts['ground.' + field])
        self.assertEqual(5, len(self.items('table')))
        self.assertAlmostEqual(1.1, self.facts['ground.dc_ac_ratio'])
        links = self.items('string_connection')
        self.assertEqual(10, len(links))
        last = links[-1]
        self.assertEqual(('Q1', 'T002', 'M-39', 2, 'C'), tuple(last['value'][key] for key in
                         ('row', 'table', 'unit_tag', 'mppt', 'port')))
        row = self.items('row_setout')[1]
        self.assertIn(row['id'], last['depends_on'])
        self.assertEqual((3, 'R8', _ROWS.splitlines()[2]), tuple(row['source'][key] for key in ('line', 'revision', 'text')))
        self.assertEqual(hashlib.sha256(_ROWS.encode()).hexdigest(), row['source']['sha256'])
        self.assertEqual('mm', self.items('frame_gap')[0]['unit'])
        self.assertIn('\n', self.items('course_ports')[0]['source']['text'])

    def test_changed_build_and_rows_recompute(self):
        self.review(_RECORD.replace('11 modules', '9 frames'), _ROWS.replace(',3,0.4', ',1,0.4'))
        self.assertEqual(54, self.facts['ground.module_count'])
        self.assertEqual(6, len(self.items('string_connection')))

    def test_capacity_requires_consistent_resolved_ratings(self):
        self.review(ratings={'module.pnom_wp': 400, 'target_dc_kw': 61, 'inverter.nominal_ac_kw': 25})
        self.assertTrue(self.report['issues'])
        self.assertFalse(self.items('installed_dc_kw'))
        self.assertFalse(self.items('dc_ac_ratio'))
        self.assertEqual(50, self.facts['ground.installed_ac_kw'])
        self.review()
        self.assertFalse(self.items('installed_ac_kw'))
        self.assertFalse(self.items('installed_dc_kw'))

    def test_incomplete_or_duplicate_rows_are_not_a_field_total(self):
        for rows in (_ROWS.rsplit('\n', 1)[0], _ROWS.replace('Q1', 'Q2'), _ROWS.replace('Q2', 'Q3'),
                     _ROWS.replace(',3,0.4', ',,0.4'), _ROWS.replace('8.11', 'NaN')):
            with self.subTest(rows=rows):
                self.review(rows=rows)
                self.assertTrue(self.report['issues'])
                self.assertTrue(self.items('row_setout'))
                self.assertFalse(self.items('module_count'))
                self.assertFalse(self.items('string_connection'))



    def test_bound_expansion_and_ignore_roof(self):
        self.review(rows=_ROWS.replace(',3,0.4', ',90000,0.4'))
        self.assertTrue(self.report['issues'])
        self.assertFalse(self.items('table'))
        self.review('Deck rows: 5. Roof rails and runs.', '')
        self.assertFalse(self.report['review_required'])
        self.assertFalse(self.report['facts'])


    def test_exhaustive_schedule_without_declared_row_count_and_partial_override(self):
        record = _RECORD.replace('Total rack rows: 2', 'Row schedule lists every row.')
        self.review(record)
        self.assertEqual([66, 44], [item['value'] for item in self.items('row_module_count')])
        self.assertEqual(10, len(self.items('string_connection')))
        self.review(record, 'Partial setout\n' + _ROWS)
        self.assertTrue(self.report['questions'])
        self.assertFalse(self.items('table_count'))
        self.assertEqual(2, len(self.items('row_setout')))



    def test_bank_quantities_remain_local_to_rows_and_occupied_bays(self):
        self.review(_STRIPS, _BAYS)
        self.assertFalse(self.report['issues'])
        self.assertEqual([3, 3], [fact['value'] for fact in self.items('bank_row_count')])
        pitch, = self.items('bank_row_pitch_m')
        self.assertEqual(('Red', 9), (pitch['scope']['bank'], pitch['value']))
        self.assertEqual(6, self.facts['ground.strings_per_bay'])
        self.assertEqual(3, self.facts['ground.trackers_per_bay'])
        self.assertEqual(6, len(self.items('bay_row_connection')))
        link = self.items('bay_row_connection')[-1]
        self.assertEqual({'mppt': 3, 'west_port': 'K', 'east_port': 'J'}, link['value'])
        self.assertEqual('Blue', link['scope']['bank'])
        self.assertEqual({'F4': 10, 'F6': 24}, {item['scope']['cassette']: item['value']
                                               for item in self.items('modules_per_string')})
        self.assertEqual({'F4': 60, 'F6': 144}, {item['scope']['cassette']: item['value']
                                                for item in self.items('modules_per_bay')})
        self.assertEqual({'Red': [5, 6], 'Blue': [6, 7]}, {item['scope']['bank']: item['value']['options']
                                                          for item in self.items('bays_per_bank')})
        self.assertEqual('per_inverter', self.items('dc_ac_ratio_range')[0]['scope']['basis'])
        self.assertEqual([730, 950], self.facts['ground.dc_capacity_range']['range'])
        for field in ('table_count', 'module_count', 'inverter_count', 'string_connection', 'string_count'):
            self.assertFalse(self.items(field))




    def test_ranges_are_not_discrete_counts_or_silent_selections(self):
        self.review(_LANES.replace('3, 5 or 7', '3 to 7'), _BEDS)
        self.assertEqual({'range': [3, 7]}, self.facts['ground.tables_per_lane'])
        self.assertEqual([2, 3], [fact['value'] for fact in self.items('lane_count')])
        self.assertFalse(self.items('table_count'))
        self.review(_STRIPS.replace('06 or 07', '03 to 07'), _BAYS)
        self.assertEqual({'range': [3, 7]}, self.items('bays_per_bank')[0]['value'])
        self.assertEqual(6, len(self.items('bank_row_northing_m')))
        self.assertFalse(self.report['issues'])
        self.review(_STRIPS.replace('06 or 07', '01 to 04'), _BAYS)
        self.assertTrue(self.report['issues'])
        self.assertFalse(self.items('bay_row_connection'))



    def test_csv_matrix_and_conflicting_per_inverter_conditions(self):
        matrix = ('Metric,Short bed A6,Long bed A9\nFrames across east,6,9\nLevels up slope,5,5')
        self.review(matrix, _BEDS)
        self.assertEqual([30, 45], [fact['value'] for fact in self.items('modules_per_bed')])
        self.review(_LANES, _BEDS + '\nDC nameplate divided by nominal AC: 1.03 to 1.17 inclusive for each conversion unit.')
        self.assertIn('ground.dc_ac_ratio_range', {item['field'] for item in self.report['issues']})
        self.assertFalse(self.items('modules_per_string'))









    def test_missing_field_schedules_leave_an_explicit_open_question(self):
        self.review('Surveyed strips. Local meters.\nEach bay spans all three rows of its own bank.', _BAYS)
        self.assertIn('ground.bank_rows', {item['field'] for item in self.report['questions']})
        self.assertFalse(self.items('bay_row_connection'))
        self.review('Ground array for the two service blocks.\nChoose 4 or 6 whole tables per lane.', _BEDS)
        self.assertIn('ground.block', {item['field'] for item in self.report['questions']})
        self.assertFalse(self.items('available_lane_count'))
        self.assertFalse(self.items('lane_northing_m'))

    def test_released_capacity_bounds_are_inclusive_and_not_installed_power(self):
        for target, conflict in ((819, True), (820, False), (1010, False), (1011, True)):
            with self.subTest(target=target):
                self.review(_LANES, _BEDS, {'target_dc_kw': target})
                issues = {item['field'] for item in self.report['issues']}
                self.assertEqual(conflict, 'ground.dc_capacity_range' in issues)
                self.assertFalse(self.items('installed_dc_kw'))
                self.assertEqual('selectable', self.items('dc_capacity_range')[0]['status'])

    def test_matching_quantities_do_not_replace_source_resolution(self):
        ratings = {'module_count': 110, 'inverter_count': 2, 'string_count': 10, 'modules_per_string': 11,
                   'used_mppt_count': 5, 'strings_per_mppt': 2}
        self.review(ratings=ratings)
        self.assertFalse(self.report['issues'])
        for field, expected in ratings.items():
            self.assertEqual(expected, self.facts['ground.' + field])
            self.assertNotEqual(self.report['resolved'][field], self.items(field)[0]['id'])
        self.review(_RECORD.replace('Total rack rows: 2', ''), _ROWS, ratings)
        self.assertFalse(self.items('row_count'))
        self.assertTrue(self.report['questions'])
