import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.scene._author_profiles import module_profile
from pvsyst_auto.workflows.house_auto import hydrate_house_auto_layout
from pvsyst_auto.workflows._house_sources import resolve_house_design_sources
from pvsyst_auto.workflows._input_resolution import resolve_project_inputs
from pvsyst_auto.workflows._design_facts_extract import _PdfPage
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.components.single_diode import synthesize_ond_from_datasheet, synthesize_pan_from_datasheet
from tests._fixtures import init_workspace, write_utf8_crlf


MODULES = """property,unit,AX-380,AX-400
Pmp,Wp,380,400
Vmp,V,38,40
Imp,A,10,10
Voc,V,45,48
Isc,A,11,11
relative efficiency at 200 W/m2,% of STC,97,98
"""
DRIVES = """Order code  BX-20  BX-30
Nominal active kW  20  30
Continuous maximum active kW  22  33
Maximum apparent kVA  24  36
MPPT range V  160 to 920  170 to 930
Independent MPPT count  2  3
Tracker operating / short-circuit A  26/36  28/38
"""
RECEIPT = """Item,Maker,Order_code,Accepted,Quantity,Quantity_scope,Location
PV module,Sun,AX-400,yes,14,per A run in every row,all
PV module,Sun,AX-400,yes,14,per B run in every row,all
String inverter,Grid,BX-20,yes,1,at this position,D1
String inverter,Grid,BX-20,yes,1,at this position,D2
"""
WIRING = """Each run is one series circuit through all occupied slots.
Position  MPPT 1  MPPT 2
D1  R1A R1B  R2A R2B
D2  R3A R3B  R4A R4B
"""


class DocumentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'UserData').mkdir()

    def resolve(self, *docs, **options):
        sources = []
        for index, text in enumerate(docs):
            suffix = 'csv' if ',' in text.splitlines()[0] else 'txt'
            path = f'UserData/source{index}.{suffix}'
            (self.root / path).write_text(text, encoding='utf-8')
            sources.append(dict(id=f'source{index}', path=path, kind='design'))
        store = SimpleNamespace(workspace=self.root)
        spec = {'design_sources': dict(sources=sources, inspect_only=True, **options)}
        _, report = resolve_project_inputs(store, spec)
        _, roof = resolve_house_design_sources(store, spec)
        for key in ('selection', 'topology', 'resolved', 'conflicts', 'facts'):
            self.assertEqual(report[key], roof[key], key)
        bound = {item['field']: item for item in report['facts'] if report['resolved'].get(item['field']) == item['id']}
        return report, bound

    def test_selected_model_keeps_common_ratings_only_with_local_identity(self):
        store = SimpleNamespace(workspace=self.root)
        ratings = 'MPPT voltage range: 120 to 900 V\nNominal AC power: 30 kW per inverter\nTilt: 15 deg'
        for resolve in (resolve_project_inputs, resolve_house_design_sources):
            for model in ('BX-30', None, 'BX-20'):
                with self.subTest(entrypoint=resolve.__name__, model=model):
                    identity = f'Inverter model: {model}\n' if model else ''
                    sources = [dict(id='order', kind='design', text='Inverter model: BX-30'),
                               dict(id='drive', kind='datasheet', equipment='inverter', text=identity + ratings)]
                    config = dict(sources=sources, inspect_only=True, inverter_model='BX-30')
                    _, report = resolve(store, {'design_sources': config})
                    facts = {fact['field']: fact for fact in report['facts']}
                    self.assertEqual(facts['tilt']['value'], 15)
                    self.assertEqual(facts['inverter.model']['value'], 'BX-30')
                    if model == 'BX-30':
                        self.assertFalse(report['issues'], report['issues'])
                        self.assertEqual(facts['inverter.nominal_ac_kw']['value'], 30)
                        self.assertEqual(facts['inverter.mppt_min_v']['value'], 120)
                        source = facts['inverter.mppt_max_v']['source']
                        self.assertEqual((source['source_id'], source['line']), ('drive', 2))
                    else:
                        self.assertNotIn('inverter.nominal_ac_kw', facts)
                        self.assertNotIn('inverter.mppt_min_v', facts)
                        if not model:
                            self.assertTrue(any('drive, line 1' in item['message'] for item in report['questions']))

    def test_receipt_and_port_register_bind_exact_models_and_station_counts(self):
        report, facts = self.resolve(MODULES, DRIVES, RECEIPT, WIRING)
        self.assertFalse(report['issues'])
        for key, value in {'module.pnom_wp': 400, 'inverter.mppt_min_v': 160, 'inverter.max_apparent_kva': 24,
                           'inverter.mppt_max_short_circuit_current_a': 36, 'inverter.total_continuous_ac_kw': 44,
                           'inverter.total_nominal_ac_kw': 40, 'modules_per_string': 14, 'string_count': 8,
                           'module_count': 112, 'inverter_count': 2}.items():
            self.assertEqual(facts[key]['value'], value, key)
        self.assertEqual(facts['module.pnom_wp']['source']['column'], 'AX-400')
        self.assertEqual(facts['modules_per_string']['source']['series_source']['line'], 1)
        self.assertEqual(len(facts['string_count']['depends_on']), 8)

    def inspect_bins(self, order, *, units=True, models=('AX-390', 'AX-400', 'AX-410'), pages=1, heading='STC',
                     legend='Units: Pmax in W; Vmp, Voc and system voltage in V; Imp, Isc and series fuse in A.'):
        rows = [('Model', 'Unit', *models), ('Pmax', 'W', '390', '400', '410'), ('Vmp', 'V', '40', '40', '40'),
                ('Imp', 'A', '9.75', '10', '10.25'), ('Voc', 'V', '47', '48', '49'), ('Isc', 'A', '11', '12', '13')]
        lines = [heading, *['| ' + ' | '.join(row if units else (row[0], *row[2:])) + ' |' for row in rows]]
        if not units:
            lines.append(legend)
        blocks = [_PdfPage('\n'.join(lines), page, line_numbers=list(range(2, 2 * len(lines) + 1, 2)))
                  for page in range(1, pages + 1)]
        sources = [{'id': 'bins', 'kind': 'datasheet', 'path': 'UserData/bins.pdf'},
                   {'id': 'release', 'kind': 'design', 'text': order}]
        spec = {'design_sources': {'sources': sources, 'inspect_only': True}}
        (self.root / 'UserData/bins.pdf').write_bytes(b'%PDF-1.4')
        with patch('pvsyst_auto.workflows._design_facts_extract._verified_pdf_blocks', return_value=blocks):
            _, report = resolve_project_inputs(SimpleNamespace(workspace=self.root), spec)
        bound = {item['field']: item for item in report['facts'] if report['resolved'].get(item['field']) == item['id']}
        return report, bound

    def test_signed_model_binds_only_its_stc_column_and_cites_units(self):
        for units, model, power, current, position in ((True, 'AX-400', 400, 10, 4), (False, 'AX-410', 410, 10.25, 4),
                                                       (False, 'AX-390', 390, 9.75, 2)):
            with self.subTest(model=model):
                order = f'Signed single-line release S2.\nModule model: {model}. Inverter model: AC-20.'
                report, facts = self.inspect_bins(order, units=units)
                self.assertFalse(report['issues'] or report['warnings'])
                self.assertEqual(facts['module.pnom_wp']['value'], power)
                self.assertEqual(facts['module.imp_a']['value'], current)
                source = facts['module.imp_a']['source']
                self.assertEqual((source['page'], source['header_line'], source['line'], source['unit_line']),
                                 (1, 4, 10, 10 if units else 16))
                self.assertEqual((source['column'], source['column_index']), (model, position))
                table, = report['decision_summary']['model_tables']
                self.assertEqual((table['selected'], table['equipment']), (model, 'module'))
                self.assertEqual(table['order_sources'], [{'source_id': 'release', 'line': 2, 'model': model}])
                self.assertEqual(table['candidates'], ['AX-390', 'AX-400', 'AX-410'])
                questions = {row['field']: row['message'] for row in report['questions']}
                self.assertNotIn('module.imp_a', questions)
                self.assertIn('manufacturer for ' + model, questions['module'])

    def test_column_ambiguities_never_fall_back_to_the_first_or_nearest_bin(self):
        signed = 'Signed purchase order S2.\nModule model: AX-400'
        for order, options in ((signed + 'B', {}), (signed.replace('Signed', 'Unsigned'), {}),
                               ('Physical inventory: 20 Sun AX-400 modules at 400 W (ordered bin in bins.pdf).', {}),
                               (signed, {'models': ('AX-400', 'AX-400', 'AX-410')}), (signed, {'pages': 2}),
                               (signed, {'units': False, 'legend': ''}), (signed, {'heading': 'STC / NMOT'})):
            with self.subTest(order=order, options=options):
                report, facts = self.inspect_bins(order, **options)
                self.assertNotIn('module.pnom_wp', facts)
                self.assertNotIn('module.imp_a', facts)
                questions = [row for row in report['questions'] if row['field'].startswith('module')]
                self.assertEqual(len(questions), 1, questions)
                self.assertIn('page 1, table at line 4', questions[0]['message'])
                self.assertIn('AX-400', questions[0]['message'])
        report, facts = self.inspect_bins(signed + '\nModule model: AX-390')
        self.assertNotIn('module.pnom_wp', facts)
        self.assertIn('module.model', {issue['field'] for issue in report['issues']})
        self.assertEqual([row['field'] for row in report['questions'] if row['field'].startswith('module')], ['module.model'])

    def test_multiplane_inspection_keeps_missing_routes_and_scopes_tracker_limits(self):
        planes = ('Orientation schedule\nFixed PV | PVsyst azimuth: south zero, west positive, east negative.\n'
                  'Plane A: tilt 17 deg, azimuth -90 deg.\nPlane B: tilt 17 deg, azimuth 90 deg.')
        drive = ('Inverter model: BX-30\nEach tracker accepts two parallel inputs, with a 25 A fuse. '
                 'Maximum operating current per MPPT: 36 A. Maximum short circuit current per MPPT: 46 A. '
                 'Terminal rating: 26 A.\nDC totals per inverter: 216 A operating, 276 A short circuit, maximum connected power 100 kWp.')
        report, facts = self.resolve(planes, drive)
        self.assertFalse(report['issues'])
        for scope, limits in [('mppt', (36, 46)), ('unit', (216, 276))]:
            for label, value in zip(('operating', 'short_circuit'), limits):
                key = f'inverter.{scope}_max_{label}_current_a'
                self.assertEqual(facts[key]['value'], value)
                self.assertEqual(report['decision_summary']['equipment_evidence'][key]['line'], 2 if scope == 'mppt' else 3)
        self.assertEqual(facts['inverter.port_max_operating_current_a']['value'], 26)
        self.assertEqual([(row['plane'], row['line'], row['azimuth']) for row in report['plane_evidence']],
                         [('A', 3, -90), ('B', 4, 90)])
        questions = {row['field'] for row in report['questions']}
        self.assertFalse({'tilt', 'azimuth'} & questions)
        self.assertNotIn('azimuth', facts)
        self.assertIn('dc_wire_length_m', questions)
        report, facts = self.resolve(planes.split('Plane B')[0], drive.replace('Maximum operating', 'Measured operating'))
        self.assertEqual((facts['tilt']['value'], facts['azimuth']['value']), (17, -90))
        self.assertNotIn('inverter.mppt_max_operating_current_a', facts)
        self.assertIn('inverter.mppt_max_operating_current_a', {row['field'] for row in report['questions']})
        report, facts = self.resolve(planes.replace('azimuth 90 deg', 'azimuth pending'))
        self.assertNotIn('azimuth', facts)
        self.assertIn('fixed_planes', {issue['field'] for issue in report['issues']})

    def test_partial_and_duplicate_terminations_never_establish_station_totals(self):
        for wiring in (WIRING.split('D2')[0], WIRING.replace('R3A', 'R2A')):
            report, facts = self.resolve(MODULES, DRIVES, RECEIPT, wiring)
            self.assertTrue(report['issues'])
            self.assertNotIn('string_count', facts)

    def test_station_and_per_inverter_are_independent_and_conflicts_block(self):
        text = 'Strings per inverter: 6\nInverter count: 3\nModules in series: 15\n'
        report, facts = self.resolve(text)
        self.assertEqual(facts['module_count']['value'], 270)
        report, facts = self.resolve(text + 'Station strings: 6\n')
        self.assertNotIn('string_count', facts)
        self.assertTrue(any(item['field'] == 'string_count' for item in report['conflicts']))
        report, facts = self.resolve('Strings per inverter: 6\n')
        self.assertNotIn('string_count', facts)
        self.assertTrue(report['issues'])

    def test_unselected_columns_and_wrong_units_do_not_supply_limits(self):
        report, facts = self.resolve(DRIVES)
        self.assertNotIn('inverter.max_ac_kw', facts)
        self.assertEqual(len(report['equipment_options']), 2)
        report, facts = self.resolve(DRIVES.replace('maximum active kW', 'maximum active kVA'), inverter_model='BX-20')
        self.assertTrue(report['issues'])
        self.assertNotIn('inverter.max_ac_kw', facts)

    def test_scoped_long_ratings_and_explicit_source_choice(self):
        sheet = 'article,scope,characteristic,unit,value\nCX-1,bridge,nominal active,kW,45\nCX-1,input,working maximum,A,18\n'
        report, facts = self.resolve(sheet, sheet.replace('45', '46'), inverter_model='CX-1')
        self.assertTrue(report['conflicts'])
        self.assertNotIn('inverter.nominal_ac_kw', facts)
        report, facts = self.resolve(sheet, sheet.replace('45', '46'), inverter_model='CX-1', inverter_rating_source='source1')
        self.assertEqual(facts['inverter.nominal_ac_kw']['value'], 46)
        self.assertEqual(facts['inverter.port_max_operating_current_a']['value'], 18)
        self.assertTrue(report['conflicts'][0]['selected'])

    def test_bay_totals_need_complete_coverage_and_series_evidence(self):
        register = ('record,row,tables_in_bay,courses_per_table,columns_per_table,converter_tag\n'
                    'S8,West,3,2,16,A1\nS8,East,3,2,16,A2\n')
        note = ('Layout S8\nAll tables are fully populated. No unused positions.\n'
                'Each course, all positions in series. Two inputs are parallel on one independent tracker per table.')
        _, facts = self.resolve(register)
        self.assertNotIn('string_count', facts)
        report, facts = self.resolve(register, note)
        self.assertFalse(report['issues'])
        self.assertEqual(facts['module_count']['value'], 192)
        self.assertEqual(facts['inverter_count']['value'], 2)
        self.assertEqual(facts['used_mppt_count']['value'], 6)
        self.assertEqual(facts['modules_per_string']['source']['wiring_sources']['coverage']['line'], 2)

    def test_plate_and_continuous_duty_do_not_promote_an_unconfirmed_option(self):
        module = ('Sun AB-380 | module data\n Pmp  Imp  Vmp  Voc  Isc\n'
                  'Plate  380 W  10 A  38 V  46 V  11 A\nChange  -1 W  1 mA  -1 mV  -1 mV  2 mA')
        inverter = 'Grid / TD-25 / converter\nAC plate 25 kW nominal; high duty 27 kW maximum continuous active.'
        report, facts = self.resolve(module, inverter)
        self.assertNotIn('module.pnom_wp', facts)
        self.assertEqual(len(report['equipment_options']), 2)
        report, facts = self.resolve(module, inverter, module_model='AB-380', inverter_model='TD-25')
        self.assertEqual(facts['module.pnom_wp']['value'], 380)
        self.assertEqual(facts['inverter.max_ac_kw']['value'], 27)

    def test_row_export_keeps_count_distinct_from_ports(self):
        sheet = 'Code,Nominal_kW,Continuous_max_kW,Max_kVA,MPPT_count,Ports_each\nDX-4,40,43,46,4,2\n'
        _, facts = self.resolve(sheet, inverter_model='DX-4')
        self.assertEqual(facts['inverter.max_ac_kw']['value'], 43)
        self.assertEqual(facts['inverter.mppt_count']['value'], 4)
        self.assertEqual(facts['inverter.ports_per_mppt']['value'], 2)
        self.assertNotIn('string_count', facts)

    def test_shuffled_model_columns_keep_each_units_and_exact_variant(self):
        sheet = ('property,unit,INV-540,INV-410\n'
                 'Pmp,Wp,540,410\nVmp,V,41,40\nImp,A,13.2,10.25\n'
                 'Voc,V,49,48\nIsc,A,14,11\n')
        report, facts = self.resolve(sheet, module_model='INV-410')
        self.assertFalse(report['issues'])
        self.assertEqual(facts['module.pnom_wp']['value'], 410)
        self.assertEqual(facts['module.vmp_v']['value'], 40)
        self.assertEqual(facts['module.imp_a']['value'], 10.25)
        self.assertEqual(facts['module.model']['value'], 'INV-410')
        with self.assertRaisesRegex(ValueError, 'model_name'):
            module_profile(
                {'Model': ['INV-540'], 'Manufacturer': ['Other'], 'Width': ['1'], 'Height': ['2'], 'PNom': ['540']},
                {'name': 'Other_INV-410.PAN', 'nom_power': 410, 'width_m': 1, 'length_m': 2, 'depth_m': .03,
                 'pan_filename': 'Other_INV-540.PAN'},
            )

    def test_project_scopes_do_not_pool_contradictory_quantity_rows(self):
        first = 'group North | Inverter count: 2\ngroup North | Strings per inverter: 4\ngroup North | Modules in series: 15\n'
        second = 'group South | Inverter count: 3\ngroup South | Strings per inverter: 5\ngroup South | Modules in series: 12\n'
        report, facts = self.resolve(first, second, group='North')
        self.assertFalse(report['issues'])
        self.assertEqual(facts['string_count']['value'], 8)
        self.assertEqual(facts['module_count']['value'], 120)
        self.assertNotIn('South', str(facts['string_count']['source']))
        conflict = 'group North | Station strings: 9\n'
        report, facts = self.resolve(first, conflict, group='North')
        self.assertTrue(any(item['field'] == 'string_count' for item in report['conflicts']))
        self.assertNotIn('string_count', facts)

    def test_pan_geometry_accepts_qualified_name_not_near_variants(self):
        fields = {'Model': ['AX-400B'], 'Manufacturer': ['Sun'], 'Width': ['1'], 'Height': ['2'], 'PNom': ['400']}
        given = dict(name='sun_AX_400B.PAN', width_m=1, length_m=2, depth_m=0.03, nom_power=400)
        self.assertEqual(module_profile(fields, given)['name'], 'AX-400B')
        for variant in ('AX-400', 'AX-400C', 'AX-400B-EU', 'AX400B', 'Other_AX_400B.PAN'):
            with self.assertRaisesRegex(ValueError, 'model_name'):
                module_profile(fields, dict(given, name=variant))
        with self.assertRaisesRegex(ValueError, 'width_m'):
            module_profile(fields, dict(given, width_m=1.1))

    def test_roof_caller_uses_verified_pan_filename_for_qualified_model_only(self):
        workspace = init_workspace(self.root / 'PVsyst8.1_Data')
        pan = synthesize_pan_from_datasheet(
            manufacturer='RoofLab', model='RL450', pnom_w=450.0, isc_a=11.5, voc_v=49.5,
            imp_a=10.8, vmp_v=41.7, width_m=1.134, height_m=1.722,
        )[0]
        ond = synthesize_ond_from_datasheet(
            manufacturer='RoofInv', model='RI50K', pnom_ac_kw=50.0, pmax_ac_kw=55.0,
            vmpp_min_v=400.0, vmpp_max_v=1000.0, vabs_max_v=1100.0, nb_mppt=4,
            nb_inputs=8, idc_max_a=140.0, effic_max_pct=98.5, effic_euro_pct=98.1,
        )[0]
        write_utf8_crlf(workspace / 'ComposPV' / 'PVmodules' / 'RoofLab_RL450.PAN', pan)
        write_utf8_crlf(workspace / 'ComposPV' / 'Inverters' / 'RoofInv_50kW.OND', ond)
        components = ComponentStore(workspace)
        variants = VariantStore(workspace, components)
        base = {
            'pan_name': 'RoofLab_RL450.PAN', 'ond_name': 'RoofInv_50kW.OND',
            'auto_layout': {
                'mode': 'roof_flat_tilted',
                'roof': {'length_m': 32.0, 'width_m': 22.0, 'eave_height_m': 5.0},
                'tilt_deg': 15.0, 'pitch_m': 2.3, 'modules_per_string': 12,
            },
            'module_geometry': {
                'model_name': 'RoofLab_RL450.PAN', 'nom_power_wp': 450.0,
                'width_m': 1.134, 'length_m': 1.722, 'geometry_depth_m': 0.03,
            },
        }
        hydrated, _ = hydrate_house_auto_layout(variants, components, base)
        self.assertEqual(hydrated['subarrays'][0]['n_mod_serie'], 12)
        for bad_name in ('RoofLab_RL450C.PAN', '../RoofLab_RL450.PAN', r'C:\tmp\RoofLab_RL450.PAN'):
            with self.assertRaisesRegex(ValueError, 'model_name'):
                hydrate_house_auto_layout(variants, components, {**base, 'module_geometry': {**base['module_geometry'], 'model_name': bad_name}})
        for key, value in (('nom_power_wp', 451.0), ('width_m', 1.2), ('length_m', 1.8)):
            with self.assertRaisesRegex(ValueError, key):
                hydrate_house_auto_layout(variants, components, {**base, 'module_geometry': {**base['module_geometry'], key: value}})

    def test_roof_caller_does_not_let_untrusted_name_or_filename_override_pan_identity(self):
        fields = {'Model': ['RL450'], 'Manufacturer': ['RoofLab'], 'Width': ['1.134'], 'Height': ['1.722'], 'PNom': ['450']}
        geometry = {'name': 'RoofLab_RL450.PAN', 'nom_power': 450.0, 'width_m': 1.134, 'length_m': 1.722, 'depth_m': 0.03}
        for filename in ('Other_RL450.PAN', '../RoofLab_RL450.PAN', r'C:\unsafe\RoofLab_RL450.PAN'):
            with self.assertRaisesRegex(ValueError, 'model_name'):
                module_profile(fields, {**geometry, 'name': filename, 'pan_filename': 'RoofLab_RL450.PAN'})
        with self.assertRaisesRegex(ValueError, 'model_name'):
            module_profile({**fields, 'Model': ['RL450C']}, {**geometry, 'pan_filename': 'RoofLab_RL450.PAN'})
