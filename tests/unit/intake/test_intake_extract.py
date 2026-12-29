"""Synthetic source evidence; no workspace, documents, external readers or simulator required."""

from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pvsyst_auto.domain import FIELD_SPECS, Source
from pvsyst_auto.intake import extract_leads
from pvsyst_auto.intake.extract import extract
from pvsyst_auto.intake.pdf import PositionedCell, extract_cells


def manifest(data=b'synthetic positioned document'):
    return Source('sheet', 'revision-A', sha256(data).hexdigest(), '1' * 64)


def parse(kind, text):
    data = text.encode()
    return extract(data, source=manifest(data), kind=kind, scope='campus')


def page(*rows, number=1):
    return tuple(PositionedCell(number, horizontal, vertical, text)
                 for vertical, cells in enumerate(rows, 1) for horizontal, text in cells)


def positioned(*rows):
    cells = tuple(replace(cell, y=cell.y * 12) for cell in page(*rows))
    return extract_cells(cells, source=manifest(), scope='campus')


def values(batch):
    return [(fact.field, fact.normalized) for fact in batch.facts]


def text_pdf():
    cells = ((10, 300, 'Model'), (150, 300, 'M1 STC'), (10, 280, 'Pmax [W]'), (150, 280, '440'))
    stream = ''.join(f'BT /F1 10 Tf 1 0 0 1 {left} {bottom} Tm ({text}) Tj ET\n'
                     for left, bottom, text in cells)
    objects = ('<</Type/Catalog/Pages 2 0 R>>', '<</Type/Pages/Kids[3 0 R]/Count 1>>',
               '<</Type/Page/Parent 2 0 R/MediaBox [0 0 400 400]/Resources <</Font <</F1 4 0 R>>>>/Contents 5 0 R>>',
               '<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>',
               f'<< /Length {len(stream)} >>\nstream\n{stream}endstream')
    data = '%PDF-1.4\n'
    offsets = []
    for index, content in enumerate(objects, 1):
        offsets.append(len(data))
        data += f'{index} 0 obj\n{content}\nendobj\n'
    xref = len(data)
    data += 'xref\n0 6\n0000000000 65535 f \n'
    data += ''.join(f'{offset:010d} 00000 n \n' for offset in offsets)
    return data + f'trailer\n<</Size 6/Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n'


class ByteAndTextTests(unittest.TestCase):
    def test_legend_and_unavailable_condition_section(self):
        batch = parse('text', 'Model: M1\nCondition: STC\nUnits: Pmax=W; Voc=V\nPmax: 380\nVoc: 46\n[NOCT]\nPmax: 310')
        self.assertEqual(values(batch), [('rated_power', 380), ('open_circuit_voltage', 46)])
        self.assertIn('unsupported_condition', batch.diagnostics[0])
        self.assertIn('line:3', batch.facts[0].locator)

    def test_binding_before_decoding_and_replay(self):
        data = b'Site: North\nSite: North'
        source = manifest(data)
        with TemporaryDirectory() as temporary:
            source_file = Path(temporary, 'synthetic.txt')
            source_file.write_bytes(data)
            result = extract(source_file.read_bytes(), source=source, kind='text', scope='campus')
            self.assertEqual(list(Path(temporary).iterdir()), [source_file])
            self.assertEqual(source_file.read_bytes(), data)
        self.assertEqual(result.sources, (source,))
        self.assertEqual(result, parse('text', data.decode()))
        self.assertEqual(len({fact.fact_id for fact in result.facts}), 2)
        for other in (replace(source, revision='revision-B'), replace(source, extraction_sha256='2' * 64)):
            changed = extract(data, source=other, kind='text', scope='campus')
            self.assertNotEqual(result.facts[0].fact_id, changed.facts[0].fact_id)
        for kind in ('text', 'csv', 'homeruns', 'offer', 'permit', 'roof', 'pdf', 'dxf', 'commercial'):
            with self.assertRaisesRegex(ValueError, 'sha256'):
                extract(data + b'!', source=source, kind=kind, scope='campus')

    def test_invalid_boundary(self):
        for raw, kind, scope in ((b'abc', 'unknown', 'campus'), (b'abc', 'csv', ''),
                                 (b'\xff', 'text', 'campus'), (b'\x00', 'csv', 'campus')):
            with self.assertRaises(ValueError):
                extract(raw, source=manifest(raw), kind=kind, scope=scope)
        with self.assertRaisesRegex(ValueError, 'invalid_csv'):
            parse('csv', 'field,value\nsite,"unclosed')
        self.assertTrue(parse('text', '').diagnostics)

    def test_raw_equivalents_and_conflicts_survive(self):
        batch = parse('text', 'Module model = PV-410\nCondition: STC\nPmax: 0.410 kW; Pmpp=410 W\n'
                              'Pmax: 415 W\nImp=12.1 A\nIsc: 12900 mA\nVoc: 0.048 kV\nVmp: 37 V')
        self.assertFalse(batch.diagnostics)
        self.assertEqual([fact.normalized for fact in batch.facts], ['PV-410', 410, 410, 415, 12.1, 12.9, 48, 37])
        first = batch.facts[1]
        self.assertEqual((first.source_id, first.revision, first.raw, first.unit), ('sheet', 'revision-A', '0.410 kW', 'W'))
        self.assertEqual((first.model_column, first.condition, first.applicability, first.scope),
                         ('PV-410', 'STC', 'PV-410', 'module'))
        self.assertIn('line:3:', first.locator)
        self.assertIn('Pmax', first.locator)
        self.assertNotEqual(first.fact_id, batch.facts[2].fact_id)

    def test_missing_or_invalid_measurements(self):
        for line, code in (('Pmax: 400 W', 'missing_model'), ('Model: A1; Pmax: 400 W', 'missing_condition'),
                           ('Model: A1; STC Pmax: 400', 'missing_unit'), ('Total modules: 0', 'below field'),
                           ('Total modules: 1.5', 'invalid_count'), ('Approved capacity: -12 kW', 'below field'),
                           ('Export limit: 1e309 kW', 'number_out_of_range'), ('Export limit: 10 kVA', 'incompatible'),
                           ('Roof section: A', 'missing_plane'), ('Modules per string: 20', 'missing_quantity')):
            with self.subTest(line=line):
                batch = parse('text', line)
                self.assertFalse(batch.facts)
                self.assertIn(code, ' '.join(batch.diagnostics))

    def test_authority_and_site_fields(self):
        batch = parse('text', 'site=Yard\nauthorization=Change-A\nzero_loss_comparison_basis=Basis-X\n'
                              'installed_wiring=Topology-ID\nplane=deck\nstudy_only_authority=Study-A')
        self.assertEqual([(fact.condition, fact.applicability) for fact in batch.facts],
                         [('declared', 'campus'), ('approved', 'campus'), ('approved', 'campus'),
                          ('installed', 'campus'), ('study_only', 'deck')])


class PositionedTests(unittest.TestCase):
    def test_table_local_legends_and_later_missing_unit(self):
        batch = positioned(((0, 'Model'), (100, 'AA-1 STC')), ((0, 'Pmax'), (100, '400')),
                           ((0, 'Legend: Pmax=W'),), ((0, 'Model'), (100, 'AA-2 STC')),
                           ((0, 'Pmax'), (100, '.45')), ((0, 'Legend: Pmax=kW'),),
                           ((0, 'Model'), (100, 'AA-3 STC')), ((0, 'Pmax'), (100, '410')))
        self.assertEqual([(fact.applicability, fact.normalized) for fact in batch.facts], [('AA-1', 400), ('AA-2', 450)])
        self.assertIn('y:36', batch.facts[0].locator)
        self.assertNotIn('y:72', batch.facts[0].locator)
        self.assertIn('y:72', batch.facts[1].locator)
        self.assertIn('missing_unit', batch.diagnostics[0])

    def test_condition_scoped_and_column_scoped_legends(self):
        batch = positioned(((0, 'Model'), (90, 'MX STC'), (150, 'MX Operating')),
                           ((0, 'Vmp'), (90, '40'), (150, '32000')),
                           ((0, 'Legend: STC Vmp=V; Operating Vmp=mV'),))
        self.assertEqual([(fact.condition, fact.normalized) for fact in batch.facts], [('STC', 40), ('operating', 32)])
        batch = positioned(((0, 'Model'), (90, 'MX STC'), (150, 'MY STC')),
                           ((0, 'Units'), (90, 'kW'), (150, 'W')), ((0, 'Pmax'), (90, '.42'), (150, '435')))
        self.assertEqual(values(batch), [('rated_power', 420), ('rated_power', 435)])
        self.assertIn('x:90:y:24', batch.facts[0].locator)
        self.assertNotIn('x:150:y:24', batch.facts[0].locator)

    def test_missing_column_and_ambiguous_legend_never_shift(self):
        for horizontal, expected in ((100, [('rated_power', 410)]), (130, []), (160, [])):
            with self.subTest(horizontal=horizontal):
                batch = positioned(((0, 'Model'), (100, 'P1 STC'), (160, 'P2 STC')),
                                   ((0, 'Units'), (horizontal, 'W')), ((0, 'Pmax'), (100, '410')))
                self.assertEqual(values(batch), expected)
                self.assertTrue(batch.diagnostics)
        batch = positioned(((0, 'Model'), (100, 'P1 STC'), (160, 'P2 STC')),
                           ((0, 'Pmax'), (99, 'W'), (160, '415')))
        self.assertFalse(batch.facts)

    def test_invalid_replacement_axis_clears_prior_bindings(self):
        replacements = (((0, 'Condition'), (100, 'Quantity'), (200, 'Unit')),
                        ((0, 'Condition'), (100, 'NOCT (rear)')),
                        ((0, 'Model'), (100, 'PV-')))
        for row in replacements:
            with self.subTest(row=row):
                batch = positioned(((0, 'Model'), (100, 'P1 STC')), ((0, 'Pmax [W]'), (100, '410')),
                                   row, ((0, 'Pmax [W]'), (100, '380')))
                self.assertEqual(values(batch), [('rated_power', 410)])
                self.assertTrue(batch.diagnostics)

    def test_no_duplicate_metadata_or_project_facts_from_model_matrix(self):
        for headers, cells in ((('Parameter', 'Unit', 'Unit', 'MX STC'), ('Pmax', 'W', 'kW', '.4')),
                               (('Model', 'MX', 'MY'), ('Total modules', '5', '6')),
                               (('Model', 'MX', 'MX STC'), ('STC Pmax (W)', '400', '420'))):
            with self.subTest(headers=headers):
                batch = positioned(tuple(enumerate(headers)), tuple(enumerate(cells)))
                self.assertFalse(batch.facts)
                self.assertTrue(batch.diagnostics)

    def test_compatible_unit_contradiction_and_missing_stc(self):
        batch = positioned(((0, 'Model'), (100, 'MX STC'), (180, 'MX operating')),
                           ((0, 'Vmp [V]'), (100, '38000 mV'), (180, '35')),
                           ((0, 'Pmax [W]'), (100, '400'), (180, '345')))
        self.assertEqual(values(batch), [('operating_voltage', 35), ('rated_power', 400)])
        self.assertIn('incompatible_units', batch.diagnostics[0])
        self.assertIn('unsupported_condition', batch.diagnostics[1])

    def test_small_coordinate_spacing_and_duplicate_values(self):
        cells = page(((0, 'Model'), (100, 'M1 STC')), ((0, 'Pmax (W)'), (100, '401')),
                     ((0, 'Voc (V)'), (100, '42'), (100, '44')))
        result = extract_cells(cells, source=manifest(), scope='campus')
        self.assertEqual(values(result), [('rated_power', 401)])
        self.assertIn('ambiguous_column', result.diagnostics[0])

    def test_conflicting_and_wrapped_model_headings(self):
        conflict = positioned(((0, 'Model'), (80, 'M1 NOCT')), ((0, 'Condition'), (80, 'STC')),
                              ((0, 'Pmax [W]'), (80, '410')))
        self.assertFalse(conflict.facts)
        self.assertIn('ambiguous_condition', conflict.diagnostics[0])
        batch = positioned(((0, 'Model'), (80, 'M-'), (160, 'N-')), ((80, '410'), (160, '430')),
                           ((0, 'STC Pmax'), (40, 'W'), (80, '410'), (160, '430')),
                           ((0, 'STC Voc'), (80, '45'), (160, '46')), ((0, 'Legend: Voc (V)'),))
        self.assertEqual([(fact.model_column, fact.normalized) for fact in batch.facts],
                         [('M-410', 410), ('N-430', 430), ('M-410', 45), ('N-430', 46)])
        self.assertFalse(batch.diagnostics)

    def test_one_model_with_condition_columns(self):
        batch = positioned(((0, 'Model: M1'),), ((0, 'Parameter'), (80, 'STC'), (160, 'Operating')),
                           ((0, 'Vmp (V)'), (80, '40'), (160, '34')))
        self.assertEqual([(fact.condition, fact.normalized) for fact in batch.facts], [('STC', 40), ('operating', 34)])
        self.assertTrue(all(fact.model_column == 'M1' for fact in batch.facts))

    def test_byte_reader_uses_text_operator_positions(self):
        if find_spec('pypdf') is None:
            with self.assertRaisesRegex(ValueError, 'pdf_reader_unavailable'):
                parse('pdf', text_pdf())
        else:
            batch = parse('pdf', text_pdf())
            self.assertEqual(values(batch), [('rated_power', 440)])
            self.assertIn('page:1:x:150.0:y:120.0', batch.facts[0].locator)

    def test_repeated_headers_reorder_and_page_isolation(self):
        rows = (((0, 'Parameter'), (50, 'Unit'), (120, 'X1'), (190, 'X2')),
                ((0, 'Condition'), (120, 'STC'), (190, 'STC')),
                ((0, 'Pmax'), (50, 'W'), (121, '400'), (190, '410')))
        again = (((0, 'Parameter'), (50, 'Unit'), (120, 'X2'), (190, 'X1')),
                 rows[1], ((0, 'Voc'), (50, 'V'), (190, '46')))
        cells = page(*rows) + page(*again, number=2) + page(rows[2], number=3)
        cells = tuple(replace(cell, y=cell.y * 10) for cell in reversed(cells))
        batch = extract_cells(cells, source=manifest(), scope='campus')
        self.assertEqual([(fact.applicability, fact.normalized) for fact in batch.facts],
                         [('X1', 400), ('X2', 410), ('X1', 46)])
        self.assertIn('page:2:x:190:y:30', batch.facts[-1].locator)
        self.assertIn('page:2:x:190:y:10=X1', batch.facts[-1].locator)
        self.assertTrue(any('page:3' in issue for issue in batch.diagnostics))

    def test_grouped_conditions_and_field_specific_legend(self):
        batch = positioned(((0, 'Model'), (125, 'P1'), (225, 'P2')),
                           ((100, 'STC'), (150, 'Operating'), (200, 'STC'), (250, 'Operating')),
                           ((0, 'Vmp'), (100, '38'), (150, '31'), (200, '40'), (250, '32')),
                           ((0, 'Pmax'), (100, '0.4'), (150, '0.3'), (200, '0.42'), (250, '0.32')),
                           ((0, 'Units: Vmp=V; Pmax=kW'),))
        self.assertEqual([(fact.model_column, fact.condition, fact.normalized) for fact in batch.facts],
                         [('P1', 'STC', 38), ('P1', 'operating', 31), ('P2', 'STC', 40),
                          ('P2', 'operating', 32), ('P1', 'STC', 400), ('P2', 'STC', 420)])
        self.assertEqual(len(batch.diagnostics), 2)
        self.assertIn('Pmax=kW', batch.facts[-1].locator)
        self.assertEqual(batch.facts[-1].raw, '0.42')

    def test_wrapped_labels_and_unambiguous_columns(self):
        batch = positioned(((0, 'Model'), (100, 'A1 STC'), (180, 'A2 STC')),
                           ((0, 'Open circuit'),), ((0, 'voltage (V)'), (180, '44.2')),
                           ((0, 'Imp (A)'), (140, '9')), ((0, 'Isc'), (100, '11')))
        self.assertEqual(values(batch), [('open_circuit_voltage', 44.2)])
        self.assertEqual(batch.facts[0].applicability, 'A2')
        self.assertTrue(any('ambiguous_column' in issue for issue in batch.diagnostics))
        self.assertTrue(any('missing_unit' in issue for issue in batch.diagnostics))

    def test_no_model_no_condition_or_conflicting_legend(self):
        for heading in ('STC', 'M1', 'M1 NOCT'):
            batch = positioned(((0, 'Model'), (80, heading)), ((0, 'Pmax (W)'), (80, '450')))
            self.assertFalse(batch.facts)
            self.assertTrue(batch.diagnostics)
        batch = positioned(((0, 'Model'), (80, 'M1 STC')), ((0, 'Pmax'), (80, '450')),
                           ((0, 'Legend: Pmax=W'),), ((0, 'Units: Pmax=kW'),))
        self.assertFalse(batch.facts)
        self.assertIn('ambiguous_unit_legend', ' '.join(batch.diagnostics))

    def test_validation_and_empty_layer(self):
        for args in ((0, 1, 1, 'A'), (1, float('inf'), 1, 'A'), (1, 1, float('nan'), 'A'), (1, 1, 1, ' ')):
            with self.assertRaises(ValueError):
                PositionedCell(*args)
        with self.assertRaises(FrozenInstanceError):
            PositionedCell(1, 5, 5, 'A').page = 2
        with self.assertRaises(ValueError):
            extract_cells([], source=manifest(), scope='campus')
        self.assertIn('missing_text_layer', extract_cells((), source=manifest(), scope='campus').diagnostics[0])
        with patch.dict(sys.modules, {'pypdf': None}):
            with self.assertRaisesRegex(ValueError, 'pdf_reader_unavailable'):
                parse('pdf', '%PDF-1.4')


class DocumentSchemaTests(unittest.TestCase):
    def test_register_legend_cannot_replace_long_or_wide_row_units(self):
        wide = 'Model,Condition,Unit,Vmp,Voc\nAlpha,STC,V,40,48'
        long = 'Field,Unit,Value,Model,Condition\nVmp,V,40,Alpha,STC\nVoc,V,48,Alpha,STC'
        for table in (wide, long):
            with self.subTest(header=table.splitlines()[0]):
                batch = parse('csv', table + '\nUnit legend: Vmp=kV')
                self.assertEqual(values(batch), [('open_circuit_voltage', 48)])
                self.assertIn('incompatible_units', batch.diagnostics[0])
                compatible = parse('csv', table + '\nUnit legend: Vmp=V')
                self.assertEqual(values(compatible), [('operating_voltage', 40), ('open_circuit_voltage', 48)])
                self.assertIn('Unit legend: Vmp=V', compatible.facts[0].locator)

    def test_repeated_headers_without_condition_rebind_each_register(self):
        batch = parse('homeruns', 'string_id,modules_per_string,inverter_id,terminal,mppt\n'
                                  'A,8,IV,R,1\nmppt,terminal,inverter_id,string_id,modules_per_string\n2,S,IV,B,11')
        self.assertEqual([(fact.applicability, fact.normalized) for fact in batch.facts
                          if fact.field == 'local_quantity'], [('A', 8), ('B', 11)])
        self.assertEqual([json.loads(fact.normalized) for fact in batch.facts if fact.field == 'installed_wiring'],
                         [['A', 'IV', '1', 'R'], ['B', 'IV', '2', 'S']])
        self.assertIn('line:3:column:5=modules_per_string', batch.facts[2].locator)
        self.assertNotIn('line:1:', batch.facts[2].locator)

    def test_unknown_and_conflicting_states_preserve_only_independent_models(self):
        header = 'string_id,module_model,inverter_model,inverter_id,mppt,terminal,modules_per_string,status,condition\n'
        for state in ('unknown', 'approved', 'required', 'active', 'locked open', ''):
            with self.subTest(state=state):
                batch = parse('homeruns', header + f'B,Blue-3,Drive-1,IV,1,L,11,{state},installed')
                self.assertEqual(values(batch), [('equipment', 'Blue-3'), ('equipment', 'Drive-1')])
                self.assertTrue(all(fact.condition == 'declared' for fact in batch.facts))
                self.assertIn('unconfirmed_register_state', batch.diagnostics[0])
        mixed = parse('text', 'Condition: installed\nRequired modules: 12')
        self.assertFalse(mixed.facts)
        self.assertIn('ambiguous_condition', mixed.diagnostics[0])

    def test_qualified_labelled_and_tabular_conditions_preserve_units_and_reject_mixtures(self):
        clause = 'STC 1000 W/m2, AM1.5, 25 C.'
        for kind, sheet in (('text', f'Model: L-42\nCondition: {clause}\noperating_voltage_kV=.042'),
                            ('csv', f'Model,Condition,operating_voltage_kV\nL-42,"{clause}",.042')):
            batch = parse(kind, sheet)
            self.assertEqual(values(batch), [('operating_voltage', 42)])
            self.assertIn('AM1.5', batch.facts[0].locator)
        for line in ('NOCT; ' + clause, clause + '; rear', 'STC; ' + clause):
            mixed = parse('text', f'Model: L-42\n{line}\nPmax=410 W')
            self.assertFalse(mixed.facts)
            self.assertIn('ambiguous_condition', mixed.diagnostics[0])
        self.assertFalse(parse('text', 'No inverter specified\nModel: L-42').facts)

    def test_contradictory_band_terms_never_select_the_first_currency(self):
        header = 'month,start_hour,end_hour,price_per_kWh,currency\n'
        first, second = '1,0,12,.25,CAD\n', '1,12,24,.09,USD\n'
        for rows in (first + second, second + first):
            batch = parse('commercial', header + rows)
            self.assertFalse(batch.facts)
            self.assertIn('inconsistent_band_terms', ' '.join(batch.diagnostics))
        invalid = parse('commercial', header + first.replace('.25', 'bad') + second)
        self.assertEqual(values(invalid), [('tariff', .09)])
        self.assertIn('invalid_tariff', ' '.join(invalid.diagnostics))

    def test_qualified_stc_keeps_the_full_condition_and_rejects_mixed_conditions(self):
        clause = 'STC 1000 W/m², AM1.5, 25 °C.'
        matrix = (((10, 'Model'), (130, 'Sky-3'), (240, 'Sky-4')),
                  ((10, 'Pmax (W)'), (130, '395'), (240, '405')))
        batch = positioned(((10, 'Front glass. ' + clause),), *matrix)
        self.assertEqual([(fact.model_column, fact.condition, fact.normalized) for fact in batch.facts],
                         [('Sky-3', 'STC', 395), ('Sky-4', 'STC', 405)])
        self.assertTrue(all('Front glass. ' + clause in fact.locator for fact in batch.facts))
        for invalid in ('NOCT. ' + clause, 'Rear. ' + clause, 'Not ' + clause, clause.replace('25', '28')):
            with self.subTest(invalid=invalid):
                self.assertFalse(positioned(((10, invalid),), *matrix).facts)

    def test_narrative_preserves_offsets_without_promoting_withstand_to_stc(self):
        line = ('Inverter model: Z-3. Inverter count: 5. MPPT per inverter: 3. '
                'Parallel strings per MPPT: 2. Maximum short circuit current per MPPT: 32 A.')
        batch = parse('text', line)
        self.assertEqual(values(batch), [('equipment', 'Z-3'), ('mppt_count', 3), ('terminal_count', 2)])
        self.assertIn(f'char:{line.index("MPPT per") + 1}', batch.facts[1].locator)
        self.assertIn('missing_condition', ' '.join(batch.diagnostics))
        self.assertFalse(parse('text', 'Do not use inverter model: Z-3.').facts)

    def test_register_status_cites_each_model_once_without_implying_installation(self):
        header = 'string_id,module_model,inverter_model,modules_per_string,inverter_id,mppt,terminal,status\n'
        for state in ('energized', 'required', 'disconnected', 'locked open'):
            with self.subTest(state=state):
                batch = parse('homeruns', header + 'L3,Panel-B,Drive-H,9,Z2,1,R,' + state)
                expected = [('equipment', 'Panel-B'), ('equipment', 'Drive-H'), ('local_quantity', 9)]
                if state != 'required':
                    expected.append(('string_state', 'energized' if state == 'energized' else 'disconnected'))
                self.assertCountEqual(values(batch), expected)
                self.assertTrue(all(fact.condition == 'declared' and state in fact.locator for fact in batch.facts))

    def test_priced_windows_bind_the_currency_and_each_local_period(self):
        header = 'site_id;month;end_hour;currency;start_hour;price_per_kWh;loss_fraction;service_kW;reference_kW\n'
        rows = ''.join(f'D;{month};{end};GBP;{start};{price};.02;0;75\n' for month in range(1, 13)
                       for start, end, price in ((12, 24, '-.025'), (0, 12, '.16')))
        batch = parse('commercial', header + rows)
        self.assertFalse(batch.diagnostics)
        self.assertEqual(len({fact.model_column for fact in batch.facts}), 24)
        first = batch.facts[0]
        self.assertEqual((first.model_column, first.normalized, first.unit),
                         ('tariff:m1:h12-24:GBP', -.025, 'currency/kWh'))
        for citation in ('column:4=currency=GBP', 'column:5=start_hour=12', 'column:3=end_hour=24', 'site_id=D'):
            self.assertIn(citation, first.locator)
        for before, after, code in ((';GBP;12;', ';GBP;11;', 'incomplete_band_day'),
                                    (';GBP;', ';JPY;', 'inconsistent_band_terms'),
                                    (';0;75', ';0;0', 'invalid_band_terms')):
            changed = parse('commercial', header + rows.replace(before, after, 1))
            self.assertIn(code, ' '.join(changed.diagnostics))

    def test_monthly_tiers_are_ordered_and_open_only_at_the_end(self):
        header = 'month,up_to_kwh,price_per_kWh,currency\n'
        rows = ''.join(f'{month},250.00,.08,JPY\n{month},,.11,JPY\n' for month in range(1, 13))
        batch = parse('csv', header + rows)
        self.assertFalse(batch.diagnostics)
        self.assertEqual([fact.model_column for fact in batch.facts[:2]],
                         ['tariff:m1:tier:250:JPY', 'tariff:m1:tier:unlimited:JPY'])
        for limits in (('250', '250', ''), ('', '200', ''), ('200', '100', ''), ('100', '200')):
            invalid = parse('commercial', header + ''.join(f'1,{limit},.04,JPY\n' for limit in limits))
            self.assertIn('invalid_band_tiers', ' '.join(invalid.diagnostics))
            self.assertIn('incomplete_band_year', ' '.join(invalid.diagnostics))
        mixed = parse('commercial', header.replace('month', 'month,start_hour,end_hour') + rows)
        self.assertFalse(mixed.facts)
        self.assertIn('ambiguous_band_axis', mixed.diagnostics[0])

    def test_leads_join_by_reference_and_destination_not_row_position(self):
        leads = ('destination;circuit_ref;positive_m;negative_m;area_mm²;metal;loop55_ohm;loop20_ohm\n'
                 'I3/2/Z;C9;7;8;4;Cu;.076;.067\nI4/1/B;C2;18;16;6;Cu;.115;.101').encode()
        runs = b'string_id,inverter_id,mppt,terminal\nC2,I4,1,B\nC9,I3,2,Z'
        first, second = extract_leads(leads, home_runs=runs)
        self.assertEqual((first.string_id, second.string_id, first.destination), ('C9', 'C2', 'I3/2/Z'))
        self.assertEqual((first.positive_m, first.negative_m, first.area_mm2, first.loop20_ohm, first.loop55_ohm),
                         (7, 8, 4, .067, .076))
        self.assertEqual((first.source_sha256, first.home_runs_sha256),
                         (sha256(leads).hexdigest(), sha256(runs).hexdigest()))
        self.assertFalse(parse('csv', leads.decode()).facts)
        for changed, code in ((leads.replace(b'I3/2/Z', b'I3/2/A'), 'lead_destination_mismatch'),
                              (leads.replace(b'C2', b'C9'), 'duplicate_lead'),
                              (leads.replace(b';4;', b';0;'), 'invalid_lead_number'),
                              (leads.rsplit(b'\n', 1)[0], 'incomplete_lead_coverage')):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                extract_leads(changed, home_runs=runs)


class RegisterTests(unittest.TestCase):
    def test_competing_quantity_columns_preserve_other_row_evidence(self):
        batch = parse('homeruns', 'String,Modules,Qty,Total modules,Inverter,Tracker,Terminal\nS1,18,19,36,I1,1,A')
        self.assertEqual([fact.normalized for fact in batch.facts if fact.field == 'local_quantity'], [18, 19])
        self.assertEqual([fact.normalized for fact in batch.facts if fact.field == 'total_quantity'], [36])
        self.assertEqual(len(set(fact.fact_id for fact in batch.facts)), 4)
        self.assertIn('column:2', batch.facts[0].locator)
        self.assertIn('column:3', batch.facts[1].locator)

    def test_no_proposed_setout_or_implicit_current_type(self):
        proposed = parse('roof', 'Line,West frames,West circuit,Condition\nL1,20,R1,proposed')
        self.assertFalse(proposed.facts)
        self.assertTrue(proposed.diagnostics)
        batch = parse('text', 'Inverter model: X1\nCurrent per MPPT: 20 A\nMaximum operating current per MPPT: 18 A')
        self.assertEqual(values(batch), [('equipment', 'X1'), ('operating_current', 18)])
        self.assertTrue(batch.diagnostics)

    def test_csv_matrix_not_shortened_or_reassigned(self):
        incomplete = parse('csv', 'Condition,Quantity,Unit,MX1,MX2\nSTC,Pmax,W,420')
        self.assertFalse(incomplete.facts)
        self.assertIn('incomplete_row', incomplete.diagnostics[0])
        explicit = parse('csv', 'Condition,Quantity,Unit,MX1,MX2\nSTC,Pmax,W,,420')
        self.assertEqual([(fact.model_column, fact.normalized) for fact in explicit.facts], [('MX2', 420)])
        self.assertTrue(explicit.diagnostics)

    def test_noninstalled_wiring_and_separate_register_blocks(self):
        proposed = parse('homeruns', 'String,Inverter,Tracker,Terminal,Condition\nS1,I1,1,A,proposed')
        self.assertFalse(proposed.facts)
        self.assertIn('unconfirmed_installed_wiring', proposed.diagnostics[0])
        blocks = parse('roof', 'Plane,Section\nEast,Section-E\n\nDevice,"MPPT 1 (A,B)"\nINV-A,"W1,E1"')
        self.assertEqual([fact.field for fact in blocks.facts], ['roof_section', 'installed_wiring', 'installed_wiring'])

    def test_long_form_explicit_axes_are_constraints(self):
        batch = parse('csv', 'field,value,unit,scope,condition,applicability,model_column\n'
                             'roof_section,Section-B,id,plane,installed,North,\n'
                             'Imp,15,A,inverter,STC,M1,M1\nImp,14,A,module,STC,M2,M1')
        self.assertEqual(values(batch), [('roof_section', 'Section-B')])
        self.assertEqual(batch.facts[0].applicability, 'North')
        self.assertEqual(len(batch.diagnostics), 2)
        permit = parse('permit', 'Permit ID,Approved capacity kW,Export limit kW\nGrid-A,300,200')
        self.assertEqual(values(permit), [('approved_capacity', 300), ('export_limit', 200)])
        self.assertIn('Grid-A', permit.facts[0].locator)

    def test_roof_setout_and_ordered_terminal_pairs(self):
        batch = parse('roof', 'Line,West X m,Low Y m,West frames,West circuit,East frames,East circuit,Total frames\n'
                              'L1,1,2,10,W1,11,E1,21')
        self.assertEqual([(fact.applicability, fact.normalized) for fact in batch.facts], [('W1', 10), ('E1', 11)])
        batch = parse('roof', 'Device,"MPPT 1 (A,B)"\nINV-A,"W1,E1"')
        self.assertEqual([json.loads(fact.normalized) for fact in batch.facts],
                         [['W1', 'INV-A', '1', 'A'], ['E1', 'INV-A', '1', 'B']])
        self.assertEqual(values(parse('homeruns', 'Run,Modules\nS1,18')), [('local_quantity', 18)])

    def test_incompatible_basis_never_authorizes_rating(self):
        batch = parse('offer', 'Item,Model,Field,Unit,Value,Condition,Basis\nModule,M1,Pmax,W,400,STC,NOCT')
        self.assertNotIn('rated_power', [fact.field for fact in batch.facts])
        self.assertTrue(batch.diagnostics)
        batch = parse('csv', 'Section,Duty,Unit,I1,Basis\nInput,Operating ceiling,A,25,per MPPT\n'
                             'Input,Operating ceiling,A,50,per unit')
        self.assertEqual(values(batch), [('operating_current', 25)])
        self.assertEqual(batch.facts[0].scope, 'mppt')
        self.assertTrue(batch.diagnostics)

    def test_condition_and_approval_do_not_leak(self):
        batch = parse('text', 'Model=M1; Condition=STC; Vmp=40 V\nModel=M2; Vmp=38 V')
        self.assertEqual(values(batch), [('operating_voltage', 40)])
        self.assertIn('missing_condition', batch.diagnostics[0])
        batch = parse('permit', 'Grid approval capacity: 300 kW\nGrid injection limit: 0 kW')
        self.assertEqual(values(batch), [('approved_capacity', 300), ('export_limit', 0)])

    def test_typed_long_and_matrix_tables(self):
        batch = parse('csv', '\ufeffItem,Manufacturer,Model,Field,Value,Unit,Condition\r\n'
                             'Module,"Maker, Inc",P1,Vmp,39,V,STC\r\nModule,M,P1,Vmp,32,V,operating')
        self.assertEqual([fact.normalized for fact in batch.facts if fact.field == 'operating_voltage'], [39, 32])
        self.assertIn('line:2:column:5', batch.facts[1].locator)
        batch = parse('csv', 'Condition;Quantity;Unit;P1;P2\nFront STC;Pmax;Wp;400;420\nNOCT;Pmax;W;310;330')
        self.assertEqual(values(batch), [('rated_power', 400), ('rated_power', 420)])
        self.assertEqual(len(batch.diagnostics), 2)

    def test_duplicate_headings_and_missing_cells(self):
        for data in ('Site,Site\nA,B', 'Model,A1,A1\nSTC Pmax (W),400,410',
                     'Plane,Geometry,Section\nA,missing', 'Quantity,Unit,Model\n40,count,P1'):
            batch = parse('csv', data)
            self.assertFalse(batch.facts)
            self.assertTrue(batch.diagnostics)

    def test_distinct_trackers_terminals_and_currents(self):
        batch = parse('offer', 'Model,MPPT count,Terminals per MPPT,Total terminals,'
                               'Maximum operating current per MPPT (A),STC Isc per MPPT (A)\nINV-A,3,2,6,25,35')
        self.assertEqual([(fact.field, fact.scope, fact.normalized) for fact in batch.facts],
                         [('mppt_count', 'inverter', 3), ('terminal_count', 'mppt', 2),
                          ('terminal_count', 'inverter', 6), ('operating_current', 'mppt', 25),
                          ('short_circuit_current', 'mppt', 35)])
        self.assertTrue(all(fact.model_column == 'INV-A' for fact in batch.facts))

    def test_offer_keeps_both_models_without_computing_totals(self):
        batch = parse('offer', 'Item,Model,Condition,Pmax (W),Quantity\nModule,P1,STC,400,24\nModule,P2,STC,420,24')
        self.assertEqual(values(batch), [('equipment', 'P1'), ('rated_power', 400),
                                         ('equipment', 'P2'), ('rated_power', 420)])
        self.assertTrue(all('ambiguous_quantity_scope' in issue for issue in batch.diagnostics))

    def test_home_runs_and_duplicate_quantities(self):
        batch = parse('homeruns', 'HomeRun,Modules,Inverter,MPPT,Terminal\nS1,18,I1,1,A\nS1,19,I1,1,B\nS2,18,I2,2,')
        counts = [fact for fact in batch.facts if fact.field == 'local_quantity']
        self.assertEqual([(fact.applicability, fact.normalized) for fact in counts], [('S1', 18), ('S1', 19), ('S2', 18)])
        self.assertTrue(all(fact.condition == 'installed' and fact.scope == 'string' for fact in counts))
        self.assertEqual(json.loads(batch.facts[1].normalized), ['S1', 'I1', '1', 'A'])
        self.assertIn('incomplete_termination', batch.diagnostics[0])
        self.assertNotIn('total_quantity', [fact.field for fact in batch.facts])

    def test_permit_separates_capacity_and_zero_export(self):
        batch = parse('permit', 'approved_kw=800; export_kw=0\nApproved capacity: 0.8 MW')
        self.assertEqual(values(batch), [('approved_capacity', 800), ('export_limit', 0), ('approved_capacity', 800)])
        self.assertTrue(all(fact.unit == 'kW' and fact.condition == 'approved' for fact in batch.facts))

    def test_roof_sections_and_local_scope(self):
        batch = parse('roof', 'Plane,Roof section,Geometry,Modules,Total modules\nWest,S1,G1,18,48\nEast,S2,G2,30,48')
        self.assertEqual([fact.applicability for fact in batch.facts if fact.field == 'roof_section'], ['West', 'East'])
        self.assertEqual([fact.normalized for fact in batch.facts if fact.scope == 'project'], [48, 48])
        self.assertFalse(batch.diagnostics)
        self.assertFalse(parse('roof', 'Roof section,Geometry\nS1,G1').facts)

    def test_commercial_no_demand_inference(self):
        batch = parse('commercial', 'Period,Tariff,Unit\nPeak,135,USD/MWh\nOff,-0.01,USD/kWh\nOther,0,USD/kWh\nDemand,10,USD/kW')
        self.assertEqual([fact.normalized for fact in batch.facts], [0.135, -0.01, 0])
        self.assertEqual(batch.facts[0].model_column, 'tariff:Peak:USD')
        self.assertTrue(all(fact.unit == FIELD_SPECS['tariff'].unit and fact.scope == 'commercial' for fact in batch.facts))
        self.assertIn('incompatible_units', batch.diagnostics[0])
        self.assertEqual(values(parse('commercial', 'Tariff: 12 cents/kWh')), [('tariff', 0.12)])


def drawing(vertices, *, flags=1, units=4, extra='', classic=False):
    header = f'0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n{units}\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n'
    entity = 'POLYLINE' if classic else 'LWPOLYLINE'
    prefix = f'0\n{entity}\n8\nDeck\n70\n{flags}\n'
    if not classic:
        prefix += f'90\n{len(vertices)}\n'
    points = ''.join(('0\nVERTEX\n' if classic else '') + f'10\n{east}\n20\n{north}\n' for east, north in vertices)
    close = '0\nSEQEND\n' if classic else ''
    return header + prefix + points + extra + close + '0\nENDSEC\n0\nEOF\n'


class GeometryTests(unittest.TestCase):
    def test_metric_plane_with_cited_original_coordinates(self):
        for classic in (False, True):
            batch = parse('dxf', drawing(((0, 0), (3500, 0), (0, 2000)), classic=classic))
            self.assertFalse(batch.diagnostics)
            fact, = batch.facts
            self.assertEqual((fact.field, fact.unit, fact.scope, fact.applicability), ('geometry', 'id', 'plane', 'Deck'))
            self.assertEqual(json.loads(fact.normalized), {'unit': 'm', 'vertices': [[0, 0], [3.5, 0], [0, 2]]})
            self.assertIn('3500', fact.raw)
            self.assertIn('$INSUNITS=4', fact.locator)

    def test_no_implicit_units_or_unsupported_geometry(self):
        triangle = ((0, 0), (1, 0), (0, 1))
        with self.assertRaisesRegex(ValueError, 'units'):
            parse('dxf', drawing(triangle, units=0))
        for data in (drawing(triangle, flags=0), drawing(triangle, extra='42\n0.1\n'),
                     drawing(((0, 0), (1, 0), (2, 0))), drawing(((0, 0), (3, 2), (0, 2), (2, 0))),
                     drawing(((0, 0), (1, 'NaN'), (0, 2)))):
            batch = parse('dxf', data)
            self.assertFalse(batch.facts)
            self.assertTrue(batch.diagnostics)
