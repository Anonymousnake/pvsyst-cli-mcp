import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from pvsyst_auto.workflows._input_resolution import resolve_project_inputs, summarize_sources


class SourceBasisTests(unittest.TestCase):
    def resolve(self, *notes, **spec):
        with TemporaryDirectory() as directory:
            sources = [{'id': f'note{index}', 'kind': 'design', 'text': text, 'revision': 'D'}
                       for index, text in enumerate(notes)]
            store = SimpleNamespace(workspace=Path(directory))
            return resolve_project_inputs(store, {**spec, 'design_sources': {'inspect_only': True, 'sources': sources}})

    def test_wrapped_heat_balance_and_soiling_keep_source_units_and_lines(self):
        text = ('Design allowances\nHeat rejection coefficient 28 W/(m2 K) still air plus 1.8 W/(m2 K)\n'
                'per m/s of wind.\nUniform soiling 1.35% of incident light.')
        project, report = self.resolve(text)
        facts = {fact['field']: fact for fact in report['facts']}
        self.assertEqual(28, facts['losses.UFactor']['value'])
        self.assertEqual(1.35, facts['losses.soiling']['value'])
        wind = facts['losses.wind_factor']
        self.assertEqual((1.8, 'W/(m² K)/(m/s)'), (wind['value'], wind['unit']))
        self.assertEqual((2, 3, 'D'), tuple(wind['source'][key] for key in ('line', 'end_line', 'revision')))
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), wind['source']['sha256'])
        self.assertIn('per m/s of wind', wind['source']['text'])
        self.assertNotIn('losses', project)
        self.assertTrue(report['review_required'])

    def test_annotated_site_elevation_preserves_datum_without_losing_other_fields(self):
        note = ('Site:  upland\nAltitude: 188.5 m above sea level, an approximate planning datum, not a\n'
                'weather station elevation.\nTilt: 22 deg')
        project, report = self.resolve(note)
        self.assertEqual([], report['issues'])
        altitude, = [fact for fact in report['facts'] if fact['field'] == 'weather.altitude']
        self.assertEqual((188.5, 'm', 2), (altitude['value'], altitude['unit'], altitude['source']['line']))
        self.assertIn('not a\nweather station elevation.', altitude['source']['text'])
        self.assertEqual(188.5, project['weather']['altitude'])
        self.assertEqual(22, project['tilt'])
        _, report = self.resolve('Elevation: -8 m above mean sea level.', 'Altitude: 31 m ASL')
        self.assertIn('weather.altitude', {item['field'] for item in report['conflicts']})

    def test_unrecognized_datum_and_conflicting_height_are_not_discarded(self):
        for value in ('17 ft above sea level', '19 m above roof', '21 m above sea level, revised to 23 m',
                      '9001 m above sea level', '17 m above sea level, not confirmed'):
            with self.subTest(value=value):
                project, report = self.resolve('Altitude: ' + value + '\nTilt: 20 deg')
                self.assertIn('weather.altitude', {item['field'] for item in report['issues']})
                self.assertNotIn('altitude', project['weather'])
                self.assertIn('tilt', {fact['field'] for fact in report['facts']})

    def test_design_heat_terms_keep_constants_and_wind_separate(self):
        for note, expected in (
            ('Effective heat transfer 31 W/(m2 K) plus 0.65 W/(m2 K) per m/s of\nsupplied wind.', 0.65),
            ('Heat removal: still-air term 31 W/(m² K), wind term\n1.45 W/(m² K) per m/s of supplied wind.', 1.45),
            ('Heat rejection from cell to\nair: base 31 W/m2/K; add 1.9 W/m2/K per m/s of wind.', 1.9),
            ('Cell to air heat transfer 31 W/m2/K constant plus 1.2 W/m2/K per m/s wind.', 1.2),
            ('Heat loss 31 W/m2/K with zero wind term.', 0),
            ('Heat removal coefficient 31 W/(m2 K), no wind term.', 0),
        ):
            with self.subTest(note=note):
                project, report = self.resolve(note)
                self.assertEqual([], report['issues'])
                self.assertNotIn('losses', project)
                self.assertEqual(31, report['source_basis']['losses.UFactor']['value'])
                self.assertEqual(expected, report['source_basis']['losses.wind_factor']['value'])
        _, report = self.resolve('Heat removal: still-air term 31 W/m2/K, wind term 1 W/m2/K per mph wind.')
        self.assertNotIn('losses.wind_factor', report['source_basis'])
        self.assertIn('losses.wind_factor', {issue['field'] for issue in report['issues']})

    def test_unsupported_wind_units_never_imply_zero_and_conflicting_design_blocks(self):
        _, report = self.resolve('Heat transfer 24 W/(m2 K), wind term zero.',
                                 'Heat transfer 24 W/(m2 K) plus 2 W/(m2 K) per km/h wind.')
        wind = [fact for fact in report['facts'] if fact['field'] == 'losses.wind_factor']
        self.assertEqual([0], [fact['value'] for fact in wind])
        self.assertTrue(any(issue['field'] == 'losses.wind_factor' for issue in report['issues']))
        _, report = self.resolve('Heat transfer 24 W/(m2 K).')
        self.assertNotIn('losses.wind_factor', {fact['field'] for fact in report['facts']})
        _, report = self.resolve('Heat transfer 24 W/(m2 K), zero wind term.', losses={'UFactor': 33})
        self.assertIn('losses.UFactor', {issue['field'] for issue in report['issues']})

    def test_two_different_values_retain_both_documents_and_block(self):
        _, report = self.resolve('Uniform soiling 1.35% of incident light.', 'Dust allowance 1.40% of incident light.')
        conflict, = [item for item in report['conflicts'] if item['field'] == 'losses.soiling']
        self.assertEqual({'note0', 'note1'}, {fact['source']['source_id'] for fact in report['facts']
                                             if fact['id'] in conflict['facts']})
        self.assertIn('losses.soiling', summarize_sources(report)['decision_summary']['unresolved'])

    def test_clock_and_geometry_evidence_is_not_a_weather_import_or_permission(self):
        project, report = self.resolve('Fixed inclination 13 degrees above horizontal.\n'
                                       'Weather, calendar year 2024. Local standard time, fixed at UTC-03:30.\n'
                                       'Wind_ms: wind speed at 10 m, m/s.')
        facts = {fact['field']: fact['value'] for fact in report['facts']}
        self.assertEqual(13, facts['tilt'])
        self.assertEqual(2024, facts['year'])
        self.assertEqual(-210, facts['weather.utc_offset_minutes'])
        self.assertEqual('m/s', facts['weather.wind_unit'])
        self.assertNotIn('roof_section', project)
        self.assertNotIn('met_name', project['weather'])

    def test_unrelated_text_and_negative_instructions_are_not_design_input(self):
        _, report = self.resolve('Do not use uniform soiling 6%.\nExample: heat transfer 21 W/(m2 K).\n'
                                 'Only for sensitivity: fixed at 19 degrees above horizontal.')
        self.assertEqual([], report['facts'])

    def test_document_evidence_limit_blocks_instead_of_accepting_a_partial_list(self):
        _, report = self.resolve('Uniform soiling 1.2%.\n' * 1001)
        self.assertTrue(any('1,000-fact limit' in issue['message'] for issue in report['issues']))
        self.assertNotIn('source_basis', report)

    def test_no_annual_substitution_by_monthly_averaging(self):
        _, report = self.resolve('Uniform soiling 1.35%.', losses={'soiling': [1.3, 1.4] * 6})
        self.assertEqual('conflict', report['source_basis']['losses.soiling']['status'])
        _, report = self.resolve('Uniform soiling 1.35%.', loss_model={'soiling_pct': 1.35})
        self.assertEqual('matches_request', report['source_basis']['losses.soiling']['status'])

    def test_account_separation_precedes_general_missing_inputs(self):
        from tests.unit.workflows.test_v099_constraints import LAYOUT, LIMITS, ORDER, OWNER

        heading = 'Textile mill | North dock | Purchase record\nCG-20 / release 8 | production ticket\n\n'
        _, report = self.resolve(OWNER, LAYOUT, heading + ORDER, LIMITS)
        check, = report['constraint_checks']
        self.assertEqual('blocked', check['status'])
        self.assertEqual('account_mppt_allocation', report['top_decision_question']['field'])
        self.assertEqual(check['action'], report['top_decision_question']['resolution'])
        facts = {item['id']: item for item in report['facts']}
        decision = facts[check['fact']]
        self.assertEqual('derived', decision['status'])
        self.assertGreater(len({facts[ref]['source']['source_id'] for ref in decision['depends_on']}), 1)
        compact = summarize_sources(report)['constraint_checks'][0]
        self.assertNotIn('evidence', compact)
        self.assertEqual(check['status'], compact['status'])
