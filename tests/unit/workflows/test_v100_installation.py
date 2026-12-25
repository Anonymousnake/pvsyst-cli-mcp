from pathlib import Path
import unittest

from pvsyst_auto.workflows.design_facts import resolve_design_facts


class InstallationTests(unittest.TestCase):
    def inspect(self, ledger, **kwargs):
        sources = [{'id': 'ledger', 'kind': 'schedule', 'text': ledger},
                   {'id': 'sheet', 'kind': 'datasheet', 'text': 'Model,STC_W,Voc_V\nNM8,412,44\nNM8-G,425,46\n'}]
        return resolve_design_facts(Path('.'), {'design_sources': {'sources': sources, **kwargs}})[1]

    def test_registered_suffix_selects_only_the_installed_column(self):
        for ledger in ('field_tag_or_extent,article,state\nRow 9,NM8-G,installed\nRow 8,NM8-G,installed',
                       'Installed item    Type / order line    Allocation\nPV panel    North NM8-G / 19    All rows'):
            report = self.inspect(ledger)
            self.assertEqual('NM8-G', report['selection']['module'])
            powers = [fact['value'] for fact in report['facts'] if fact['field'] == 'module.pnom_wp']
            self.assertEqual([425], powers)
            self.assertTrue(any(fact['source'].get('installed') for fact in report['facts'] if fact['field'] == 'module.model'))

    def test_negation_missing_catalogue_and_mixed_ledgers_cannot_select(self):
        for row in ('NM8,not installed', 'NM8,never installed', 'NM8,received', 'NM8,proposed',
                    'NM8-X,installed', 'NM8,installed\nNM8-G,installed'):
            report = self.inspect('article,state\n' + row)
            self.assertIsNone(report['selection']['module'])
            self.assertNotIn('module.pnom_wp', report['resolved'])
        report = self.inspect('article,state\nNM8,installed', module_model='NM8-G')
        self.assertIn('module.model', {item['field'] for item in report['conflicts']})

    def test_installed_power_ratings_do_not_substitute_apparent_power(self):
        sources = [{'id': 'register', 'kind': 'schedule', 'text': 'article,state\nMM7,installed\nDX8,commissioned'},
                   {'id': 'pv', 'kind': 'datasheet', 'text': 'Model    MM6    MM7\nSTC rated DC W    320    335\nVoc V    42    43'},
                   {'id': 'ac', 'kind': 'datasheet', 'text': 'Model    DX7    DX8\nNominal active kW    32    35\n'
                    'Continuous active ceiling kW    33    36\nMaximum apparent kVA    37    38'}]
        _, report = resolve_design_facts(Path('.'), {'design_sources': {'sources': sources}})
        ratings = {fact['field']: fact['value'] for fact in report['facts']}
        self.assertEqual(335, ratings['module.pnom_wp'])
        self.assertEqual(35, ratings['inverter.nominal_ac_kw'])
        self.assertEqual(36, ratings['inverter.max_ac_kw'])
        self.assertEqual(38, ratings['inverter.max_apparent_kva'])
