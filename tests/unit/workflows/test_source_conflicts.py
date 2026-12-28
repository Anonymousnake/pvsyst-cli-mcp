import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs, summarize_sources


_REGISTER = """Project;Inverter_ID;Inverter_model;MPPT;Strings;Modules_per_string;Module_model;Plane
Mill;U01;AC-20;1;2;12;PV-500;East
Mill;U01;AC-20;2;2;12;PV-500;West
"""
_LOT = "Accepted lot: 48 modules PV-500 from Solar, 1 converter AC-20 from Power. Required total DC 24 kWp, continuous AC 20 kW."
_SUPPLY = """| Module model | PV-480 | PV-500 |
| Nominal power W | 480 | 500 |
| Vmpp V | 40 | 40 |
| Impp A | 12 | 12.5 |
Converter manufacturer: Power. Model: AC-20. Three phase.
Continuous AC active power 20 kW. Maximum AC active power 20 kW.
Independent MPPT count: 2. String sockets per tracker: 2. DC absolute maximum: 1000 V."""
_SURVEY = "The register is signed as of 4 May 2024 at 18:30 local time. Assign sockets alphabetically from A.\nAll sockets in the register occupied and live."
_TERMINAL = "Signed terminal test. At 2024-05-04 18:30 U01 MPPT 2 socket B had its 12-module string disconnected and capped. All other strings were live."
_RIDER = "Mill | Utility | issued / 2024\nAccount M-9. Meter M is downstream of D and L. N=G-D-L. The sole payable export is max(N,0)."
_DEED = "Signed deed for account M-9, valid throughout 2024. The sole payable export is the positive part of G before the service load and delivery fee. Neither document supersedes the other."


class SourceConflicts(unittest.TestCase):
    def test_original_register_requires_proven_per_unit_sharing_on_both_routes(self):
        header = 'inverter_id;inverter_model;mppt;terminal;string_id;modules_per_string;module_model;plane;tilt_deg;azimuth_deg;status\n'
        register = header + ''.join(f'INV-{unit};AC-20;{port};{socket};S{unit}{port}{socket};12;PV-500;A;8;-17;required\n'
                                    for unit in (1, 2) for port in (1, 2) for socket in (1, 2))
        device = ('Manufacturer: Power\nModel: AC-20\nIndependent MPPTs per inverter: 2. '
                  'Two parallel direct inputs per MPPT, one fused string per terminal.')
        mandate = ('new_design | mono | calendar year 2025.\nBuy list: 96 physical modules, Solar PV-500 (500 W, see lot.PAN); '
                   '2 converters, Power AC-20 (20 kW AC each).\n0 deg azimuth south, positive west, negative east.\n'
                   'Plane A: tilt 8 deg, azimuth -17 deg.\nAll inverters to A.')
        sharing = device + '\nPowerSharing: enabled within each physical inverter only.'
        for report in self.reports(register, mandate, sharing):
            self.assertFalse(report['issues'], report['issues'])
            applied = report['applied']
            self.assertEqual((applied['purpose'], applied['target_dc_kw'], applied['azimuth']), ('new_design', 48, -17))
            rows = applied['subarrays']
            self.assertEqual(len(rows), 2)
            self.assertEqual(sum(row['n_string_ch'] for row in rows), 8)
            self.assertEqual({row['power_sharing_inverter_id'] for row in rows}, {0, 1})
        for schedule, supply in [(register, device), (register.replace('required', 'open', 1), sharing),
                                 (register.replace('S121', 'S111'), sharing), (register, sharing + '\nPowerSharing: disabled.')]:
            for report in self.reports(schedule, mandate, supply):
                self.assertNotIn('subarrays', report['applied'])
                self.assertTrue(report['review_required'])
                self.assertTrue(any(question['field'] in {'power_sharing_inverter_id', 'subarrays', 'power_sharing'}
                                    for question in report['questions']))

    def test_loose_pan_is_cited_text_never_a_native_file(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'UserData' / 'vendor.PAN'
            path.parent.mkdir()
            raw = b'Format=Supplier loose text\nManufacturer=Solar\nModel=PV-500\nPNom=500 W\nVmp=40 V\nImp=12.5 A\n'
            path.write_bytes(raw)
            request = {'design_sources': {'sources': [{'id': 'supply', 'kind': 'datasheet', 'path': 'UserData/vendor.PAN'}],
                                          'module_model': 'PV-500', 'inspect_only': True}}
            for resolver in (resolve_project_inputs, resolve_house_design_sources):
                result, report = resolver(SimpleNamespace(workspace=root), request)
                self.assertFalse(report['issues'], report['issues'])
                self.assertNotIn('pan_name', result)
                self.assertNotIn('module.file_name', report['resolved'])
                fact = next(item for item in report['facts'] if item['id'] == report['resolved']['module.pnom_wp'])
                self.assertEqual((fact['scope']['model'], fact['value'], fact['source']['line']), ('PV-500', 500, 4))
                self.assertEqual(fact['source']['sha256'], hashlib.sha256(raw).hexdigest())
                self.assertEqual(report['sources'][0]['component_origin'], 'supplier_text')
            path.write_bytes(b'PVObject_=pvModule\n' + raw)
            self.assertTrue(resolve_project_inputs(SimpleNamespace(workspace=root), request)[1]['issues'])

    def reports(self, register=_REGISTER, lot=_LOT, supply=_SUPPLY, **terms):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'UserData').mkdir()
            (root / 'UserData' / 'ports.csv').write_bytes(register.encode())
            sources = [{'id': 'ports', 'kind': 'schedule', 'path': 'UserData/ports.csv'},
                       {'id': 'lot', 'kind': 'design', 'text': lot},
                       {'id': 'supply', 'kind': 'datasheet', 'text': supply}]
            for name, text in terms.items():
                kind = 'tariff' if name == 'rider' else 'grid_approval' if name == 'deed' else 'design'
                sources.append({'id': name, 'kind': kind, 'text': text})
            request = {'design_sources': {'sources': sources, 'inspect_only': True}}
            for resolver in (resolve_project_inputs, resolve_house_design_sources):
                with self.subTest(route=resolver.__name__):
                    result, report = resolver(SimpleNamespace(workspace=root), request)
                    if report['conflicts']:
                        self.assertNotIn('subarrays', result)
                        self.assertNotIn('subarrays', report['applied'])
                    yield report

    def test_complete_register_keeps_original_cells_and_selected_supplier_column(self):
        for report in self.reports(survey=_SURVEY, rider=_RIDER):
            self.assertFalse(report['issues'], report['issues'])
            self.assertEqual(report['topology']['mppt_allocation'], {'u01/1': 2, 'u01/2': 2})
            self.assertEqual(report['topology']['module_count'], 48)
            facts = {fact['id']: fact for fact in report['facts']}
            for field, value, line, column in [('module.pnom_wp', 500, 2, 'PV-500'), ('inverter.mppt_count', 2, 7, 'AC-20')]:
                rating = facts[report['resolved'][field]]
                source = rating['source']
                self.assertEqual((rating['value'], source['line'], source['column']), (value, line, column))
                self.assertEqual(source['sha256'], hashlib.sha256(_SUPPLY.encode()).hexdigest())
            ports = facts[report['resolved']['mppt_allocation']]['depends_on']
            self.assertEqual([facts[ref]['source']['line'] for ref in ports], [2, 3])

    def test_named_socket_merge_and_true_overlap_or_inventory_disagreement(self):
        table = 'Inverter_ID,MPPT,Socket,Modules_per_string\nU01,1,A,12\nU01,1,B,12\nU01,2,A,12\nU01,2,B,12\n'
        for report in self.reports(register=table):
            self.assertFalse(report['issues'], report['issues'])
            self.assertEqual(report['topology']['string_count'], 4)
        for field, changes in [('feeder_summary', {'register': table + 'u01,02,b,12\n'}),
                               ('module_count', {'lot': _LOT.replace('48 modules', '49 modules')}),
                               ('inverter_count', {'lot': _LOT.replace('1 converter', '2 converters')}),
                               ('module.model', {'register': _REGISTER.replace('PV-500', 'PV-500B')}),
                               ('inverter.model', {'supply': _SUPPLY.replace('AC-20', 'AC-20X')})]:
            with self.subTest(field=field):
                for report in self.reports(**changes):
                    found = [item for item in report['conflicts'] if item['field'] == field]
                    self.assertTrue(found, report['issues'])
                    self.assertGreaterEqual(len(found[0]['facts']), 2)

    def test_terminal_conflict_distinguishes_installed_and_energized(self):
        for report in self.reports(survey=_SURVEY, terminal=_TERMINAL):
            decision = summarize_sources(report)['top_decision_question']
            self.assertEqual(decision['field'], 'wiring_status')
            self.assertIn('U01 MPPT 2 socket B', decision['message'])
            scenarios = decision['impact_scenarios']
            self.assertEqual({(item['source_id'], item['installed_modules'], item['energized_modules'], item['energized_dc_kw'])
                              for item in scenarios}, {('survey', 48, 48, 24), ('terminal', 48, 36, 18)})
            self.assertEqual({(item['register_source_id'], item['register_line']) for item in scenarios}, {('ports', 3)})
            self.assertFalse(report['applied'] or report['topology'] or report['decisions'])

    def test_energized_counts_are_compared_only_at_the_same_instant(self):
        first = 'At 2024-05-04 18:30, 48 modules installed. Energized module count: 36.'
        second = 'At 4 May 2024, 18:30, 48 modules energized.'
        for report in self.reports(survey=first, terminal=second):
            top = report['top_decision_question']
            self.assertEqual(top['field'], 'wiring_status')
            self.assertEqual({item['energized_modules'] for item in top['impact_scenarios']}, {36, 48})
        for report in self.reports(survey=first, terminal=second.replace('4 May', '5 May')):
            self.assertFalse(report['conflicts'])

    def test_effective_inventory_and_exclusive_account_block_both_routes(self):
        signed = 'Signed as-built, effective 2025-01-01.\nDesign minimum temperature: -15 C\n'
        line = signed + ('Energized strings: 4. Energized modules: 48. Connected DC capacity: 24 kWp.\n'
                         'Energized terminals: 4. Every numbered terminal is energized, including S04.')
        test = signed + ('Installed modules: 48. Energized modules: 36. Energized strings: 3. Energized terminals: 3.\n'
                         'Disconnected strings: S04. U01 MPPT 2 input 2 is locked open.\nConnected DC capacity: 18 kWp.')
        owner = 'Signed owner settlement contract, effective 2025-01-01, exclusive full-year energy account.\n'
        meter = owner + ('Settlement boundary: grid injection (E_Grid). Use E_Grid only. Station service already included; '
                         'no further deductions. EOutInv is not a permitted settlement input.')
        output = owner + ('Settlement boundary: inverter output (EOutInv). Use EOutInv only. Native E_Grid is separate.\n'
                          'Loss basis: forward_squared; f = 0.012; service = 0.25 kW 24/7; R = 20 kW.')
        for report in self.reports(survey=line, terminal=test, rider=meter, deed=output):
            impacts = {item['field']: item for item in report['conflict_impacts']}
            self.assertEqual({item['field'] for item in report['conflicts']}, {'wiring_status', 'settlement_boundary'})
            self.assertFalse(report['applied'] or report['topology'] or report['decisions'])
            wiring = impacts['wiring_status']
            self.assertEqual({(item['source_id'], item['line']) for item in wiring['impact_scenarios']},
                             {('survey', 4), ('terminal', 4)})
            self.assertEqual(wiring['metrics'], dict(delta_strings=1, delta_modules=12, delta_terminals=1, delta_dc_kw=6))
            self.assertIn('S04', wiring['summary'])
            terms = impacts['settlement_boundary']['impact_scenarios']
            self.assertEqual({(item['source_id'], item['line'], item['value']) for item in terms},
                             {('rider', 2, 'E_Grid'), ('deed', 2, 'EOutInv')})
            service = next(item for item in terms if item['source_id'] == 'deed')
            self.assertEqual((service['service_line'], service['service_kwh_per_year']), (3, 2190))
            self.assertIn('hourly', impacts['settlement_boundary']['resolution'])
        for clause in ('Service = 0.3 kW.', 'Station service already included.'):
            for report in self.reports(rider=output + '\nSettlement boundary: EOutInv. ' + clause):
                self.assertEqual({item['line'] for item in report['top_decision_question']['impact_scenarios']}, {2, 4})
        for alternative in (meter, output.replace('exclusive', 'non-exclusive'), 'Project: Other\n' + output,
                            owner + 'Settlement boundary: E_Grid. Optional service = 1 kW.', 'settlement_boundary: EOutInv'):
            for report in self.reports(survey=line, terminal=test.replace('2025-', '2024-'), rider=meter, deed=alternative):
                self.assertFalse(report['conflicts'])

    def test_locked_open_requires_the_same_effective_circuit_or_terminal(self):
        signed = 'Signed acceptance, effective 2025-04-01. '
        for address, other in [('Circuit PA-36', 'Circuit PA-37'), ('U01 MPPT 2 input 1', 'U01 MPPT 2 input 2')]:
            for endpoint in (address, other):
                for report in self.reports(survey=signed + address + ' is energized.',
                                           terminal=signed + endpoint + ' is locked open.'):
                    self.assertEqual([item['field'] for item in report['conflicts']],
                                     ['wiring_status'] if address == endpoint else [])

    def test_only_effective_terms_with_the_same_scope_block_both_routes(self):
        for report in self.reports(rider=_RIDER, deed=_DEED):
            top = report['top_decision_question']
            self.assertEqual((top['field'], top['priority']), ('settlement_boundary', 'blocker'))
            self.assertEqual({(item['source_id'], item['value'], item['account'], item['period'])
                              for item in top['impact_scenarios']}, {('rider', 'net downstream', 'M-9', '2024'),
                                                                    ('deed', 'gross upstream', 'M-9', '2024')})
            self.assertFalse(report['applied'] or report['decisions'])
        for changes in ({'terminal': _TERMINAL.replace('18:30', '18:31')},
                        {'terminal': _TERMINAL.replace('socket B', 'socket C')},
                        {'terminal': _TERMINAL.replace('disconnected and capped', 'energized')},
                        {'terminal': 'At 2024-05-04 18:30, 48 modules installed, 36 energized.'},
                        {'deed': _DEED.replace('M-9', 'M-91')}, {'deed': _DEED.replace('2024', '2023')},
                        {'deed': 'Draft: ' + _DEED}, {'deed': _DEED.replace('Neither document', 'This deed')},
                        {'deed': _DEED.replace('sole payable export', 'upstream measurement')}):
            for report in self.reports(survey=_SURVEY, rider=_RIDER, **changes):
                self.assertFalse(report['conflicts'], (changes, report['conflicts']))
