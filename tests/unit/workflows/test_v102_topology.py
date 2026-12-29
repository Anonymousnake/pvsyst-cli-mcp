import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.api import projects, simulation
from pvsyst_auto.components._ond_text import extract_ond
from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.paths import create_isolated_workspace
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._fixed_design import check_fixed_readback, normalize_fixed
from pvsyst_auto.workflows._source_totals import subarray_totals
from pvsyst_auto.workflows.design_facts import resolve_design_facts
from pvsyst_auto.workflows._schedule_csv import read_schedule_csv


OND_BASE = """Acme 69S
Nominal AC Power: 75 kW
Grid Voltage: 480 V 3-phase
MPPT Voltage Range: 295-500 V
Maximum DC Voltage: 600 V
Max Efficiency: 97.0%
"""


def ond_text(topology: str) -> str:
    return OND_BASE + topology + "\n"


class OndTopologyTests(unittest.TestCase):
    def preview(self, text: str):
        with tempfile.TemporaryDirectory() as root, patch.object(projects, "components", return_value=ComponentStore(Path(root))):
            return projects.pvsyst_build_sourced_component(
                "OND", "v102-topology.OND", "Acme", "69S", datasheet_text=text, verbose=True,
            )

    def test_semantic_one_socket_derives_bound_twelve_inputs(self):
        text = ond_text("Independent MPPTs per unit: 12, each with one socket")
        fields, metadata = extract_ond(text, "69S")
        self.assertEqual(fields["NbMPPT"][0], 12)
        self.assertEqual(metadata["topology"]["socket_count"], 1)
        draft = extract_datasheet_draft(component_type="OND", datasheet_text=text, manufacturer="Acme", model="69S")
        self.assertEqual({declaration["field"] for declaration in draft["declarations"]},
                         {"PNomConv", "VOutConv", "VMppMin", "VMPPMax", "VAbsMax", "EfficMax", "phases", "NbMPPT"})
        self.assertEqual(draft["metadata"]["derived_fields"]["NbInputs"]["value"], 12)
        built = self.preview(text)
        self.assertEqual(built["issues"], [], built)
        self.assertEqual(built["requested_fields"]["NbInputs"], "12.0")
        self.assertNotIn("NbInputs", built["defaulted_fields"])
        self.assertEqual(built["topology_derivation"]["derived_inputs"], 12)

    def test_alternate_model_does_not_steal_two_socket_column(self):
        text = ond_text(
            "Model | Other-69S | 69S\n"
            "Independent MPPTs per unit | 12, each with two sockets | 12, each with one socket"
        )
        fields, metadata = extract_ond(text, "69S")
        self.assertEqual(fields["NbMPPT"][0], 12)
        self.assertEqual(metadata["topology"]["socket_count"], 1)

    def test_selected_tracker_and_terminal_citations_are_not_total_inputs(self):
        self.assertEqual(self.preview(ond_text("12 trackers, two DC inputs per tracker"))["requested_fields"]["NbInputs"], "24.0")
        for clause in ("two DC inputs per tracker", "Each tracker accepts two DC inputs (15 A per terminal)"):
            with self.subTest(clause=clause):
                counts = "Independent MPPTs per inverter | 8 | 12"
                terminals = f"Connections | Each tracker accepts three DC inputs (20 A per terminal) | {clause}"
                text = ond_text(f"Model | Other-69S | 69S\n{counts}\n{terminals}")
                fields, meta = extract_ond(text, "69S")
                self.assertEqual(fields["NbMPPT"][2:4], (counts, "12"))
                self.assertNotIn("NbInputs", fields)
                derived = meta["derived_fields"]["NbInputs"]
                self.assertEqual((derived["value"], derived["socket_excerpt"]), (24, terminals))
                self.assertEqual(derived["socket_position"], {"line": 9, "column": 2})
                evidence = meta["metadata_only_fields"]
                self.assertEqual(evidence["inputs_per_mppt"]["source_value_text"], "two")
                if "15 A" in clause:
                    self.assertEqual(evidence["terminal_rating_a"]["source_value_text"], "15")
                else:
                    self.assertNotIn("terminal_rating_a", evidence)
                built = self.preview(text)
                self.assertFalse(built["issues"])
                self.assertEqual(built["requested_fields"]["NbInputs"], "24.0")

    def test_uncertain_or_conflicting_tracker_input_counts_cannot_be_derived(self):
        for clause in (
            "two or three DC inputs", "2–3 DC inputs", "two DC inputs except tracker 12 with one",
            "two DC inputs (15 A per terminal). Total DC inputs: 15",
            "two DC inputs. Each MPPT accepts three DC inputs",
        ):
            with self.subTest(clause=clause):
                text = ond_text(f"Independent MPPTs per inverter: 12. Each tracker accepts {clause}.")
                fields, meta = extract_ond(text, "69S")
                self.assertEqual(fields["NbMPPT"][0], 12)
                self.assertIn("NbInputs", meta["ambiguous_fields"])
                self.assertNotIn("NbInputs", fields)
                self.assertIsNone(meta["topology"]["derived_inputs"])

    def test_inline_rating_does_not_resolve_a_tracker_range(self):
        rated = "each with two DC inputs (15 A per terminal)"
        text = ond_text(f"Independent MPPTs per unit: 12, {rated}")
        self.assertEqual(self.preview(text)["requested_fields"]["NbInputs"], "24.0")
        fields, meta = extract_ond(text.replace("12,", "12 or 13,"), "69S")
        self.assertNotIn("NbMPPT", fields)
        self.assertIn("NbInputs", meta["ambiguous_fields"])

    def test_total_and_per_tracker_conflict_blocks_instead_of_defaulting(self):
        text = ond_text(
            "Independent MPPTs per unit: 12, each with two sockets\n"
            "Total DC inputs: 12 inputs"
        )
        fields, metadata = extract_ond(text, "69S")
        self.assertNotIn("NbInputs", fields)
        self.assertIn("NbInputs", metadata["ambiguous_fields"])
        built = self.preview(text)
        self.assertTrue(any("Total inputs disagree" in issue["message"] for issue in built["issues"]))
        self.assertNotIn("NbInputs", built.get("defaulted_fields", {}))

    def test_explicit_mppt_and_input_units_are_independent_citations(self):
        fields, _ = extract_ond(ond_text("12 MPPT / 12 inputs"), "69S")
        self.assertEqual(fields["NbMPPT"][4], "MPPT")
        self.assertEqual(fields["NbInputs"][4], "inputs")
        built = self.preview(ond_text("12 MPPT / 12 inputs"))
        self.assertFalse(built["issues"])
        for field in ("NbMPPT", "NbInputs"):
            self.assertEqual(float(built["requested_fields"][field]), 12)
            self.assertNotIn(field, built["defaulted_fields"])


class ScheduleCsvTests(unittest.TestCase):
    def test_semicolon_schedule_binds_through_design_sources(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        path = root / "UserData" / "schedule.csv"
        path.parent.mkdir(exist_ok=True)
        spec = {"design_sources": {"inspect_only": True, "sources": [
            {"id": "schedule", "kind": "schedule", "path": "UserData/schedule.csv"}
        ]}}
        source = 'field;value\nsite name;"West;Roof"\nlatitude;35 °\n'
        path.write_text(source, encoding="utf-8")
        report = resolve_design_facts(root, spec)[1]
        self.assertFalse(report["issues"], report["issues"])
        self.assertIn("West;Roof", [fact["value"] for fact in report["facts"]])
        for invalid, reason in (("field;value\nlatitude;35;extra\n", "row 2"),
                                ("field;note;value\nmode;ok;12\nbad;row\n", "row 3.*expected 3")):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    read_schedule_csv(invalid)
                path.write_text(invalid, encoding="utf-8")
                self.assertRegex(str(resolve_design_facts(root, spec)[1]["issues"]), reason)


class RegisterTopologyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = create_isolated_workspace(Path(directory.name))
        self.store = VariantStore(root, ComponentStore(root))
        self.path = root / 'UserData' / 'circuits.csv'
        self.path.parent.mkdir(exist_ok=True)

    def register(self, units=1, trackers=6, dual=True):
        lines = ['inverter_id,inverter_model,mppt,terminal,string_id,modules_per_string,module_model,plane,tilt_deg,azimuth_deg,status']
        for unit in range(1, units + 1):
            for tracker in range(1, trackers + 1):
                west = dual and (tracker > trackers // 2 if units == 1 else unit > units // 2)
                plane = 'B,17,90' if west else 'A,17,-90'
                for terminal in (1, 2):
                    lines.append(f'INV-{unit:02},AC-90,{tracker},{terminal},S{len(lines):03},19,PV-500,{plane},required')
        return '\n'.join(lines)

    def register_sources(self, text, trackers=6):
        self.path.write_text(text, encoding='utf-8-sig')
        return [dict(id='circuits', kind='schedule', path='UserData/circuits.csv'),
                dict(id='wiring', kind='single_line', text='PowerSharing enabled within each physical inverter only.'),
                dict(id='device', kind='datasheet', text=f'Model: AC-90\nIndependent MPPTs per inverter: {trackers}.')]

    def inspect(self, text, trackers=6, *, house=False, purpose='new_design', declaration=None, **fields):
        sources = self.register_sources(text, trackers)
        if declaration:
            sources.append(dict(id='brief', kind='design', text=declaration))
        if purpose is not None:
            fields['purpose'] = purpose
        return self.inspect_sources(sources, house=house, **fields)

    def inspect_sources(self, sources, *, house=False, **fields):
        model, run = ((simulation.HouseTaskRequest, simulation.pvsyst_run_house_task) if house else
                      (simulation.SingleDesignRequest, simulation.pvsyst_simulate_design))
        request = model(new_project='Plant.PRJ', year=2026,
                        design_sources=dict(inspect_only=True, sources=sources), **fields)
        with patch.multiple(simulation, variant_store=lambda: self.store, cli=lambda: self.store):
            return run(request)['design_facts']

    def test_inspection_distinguishes_proposed_and_installed_registers(self):
        proposal = 'new_design | industrial roof | 2026. Full reserved inventory.'
        for status, declaration, purpose, expected in (
                ('required', proposal, None, 'new_design'), ('required', None, None, 'new_design'),
                ('connected', None, None, 'as_built'), ('connected', None, 'new_design', 'new_design'),
                ('required', 'as_built | retrofit | 2026', None, 'as_built')):
            with self.subTest(status=status, declaration=declaration, purpose=purpose):
                text = self.register().replace('required', status)
                reports = [self.inspect(text, house=house, purpose=purpose, declaration=declaration)
                           for house in (False, True)]
                self.assertEqual(reports[0]['topology'], reports[1]['topology'])
                self.assertTrue(reports[0]['applied']['subarrays'])
                for report in reports:
                    self.assertFalse(report['issues'], report['issues'])
                    self.assertEqual(report['project_input']['purpose'], expected)
                    if declaration:
                        self.assertEqual(report['applied']['purpose'], expected)
                        self.assertIn('year', report['resolved'])

    def test_blocked_inspection_keeps_only_resolved_purpose_as_context(self):
        inventory = [dict(id='first', kind='design', text='At 2024-05-04 18:30, 48 modules installed. Energized module count: 36.'),
                     dict(id='second', kind='design', text='At 4 May 2024, 18:30, 48 modules energized.')]
        signed = dict(id='brief', kind='design', text='as_built | office | 2026.\nLatitude: 36 deg')
        proposal = dict(id='proposal', kind='design', text='new_design | office | calendar year 2026')
        for house in (False, True):
            for extra, expected in (([], None), ([signed], 'as_built'), ([signed, proposal], None)):
                with self.subTest(house=house, extra=extra):
                    report = self.inspect_sources(inventory + extra, house=house)
                    self.assertIn('wiring_status', {item['field'] for item in report['issues']})
                    self.assertEqual(report['project_input'].get('purpose'), expected)
                    self.assertFalse(report['applied'] or report['topology'] or report['decisions'])
            report = self.inspect_sources([signed], house=house, purpose='new_design')
            self.assertIn('purpose', {item['field'] for item in report['issues']})
            self.assertEqual(report['project_input']['purpose'], 'new_design')

    def test_house_execution_uses_resolved_purpose_before_equipment_selection(self):
        from pvsyst_auto.workflows._house_sources import resolve_house_design_sources

        sources = self.register_sources(self.register(dual=False).replace('required', 'connected'))
        for options, expected in (({}, 'as_built'), ({'purpose': 'new_design'}, 'new_design')):
            request = simulation.HouseTaskRequest(new_project='Plant.PRJ', year=2026, design_sources=dict(sources=sources), **options)
            out, report = resolve_house_design_sources(self.store, simulation._house_request(request))
            self.assertEqual(out['purpose'], expected)
            self.assertEqual(report['project_input']['purpose'], expected)
            self.assertEqual({issue['field'] for issue in report['issues']}, {'pan_name', 'ond_name'} if not options else set())

    def test_purpose_does_not_depend_on_generating_native_subarrays(self):
        schedule = 'Inverter count: 1. MPPT per inverter: 3. Parallel strings per MPPT: 2. Modules per string: 17.'
        for house in (False, True):
            for text, fields, expected in (('Latitude: 36 deg', {}, 'new_design'),
                                           ('Latitude: 36 deg', {'purpose': 'as_built'}, 'as_built'),
                                           (schedule, {}, 'as_built')):
                with self.subTest(house=house, text=text, fields=fields):
                    report = self.inspect_sources([dict(id='brief', kind='design', text=text)], house=house, **fields)
                    self.assertFalse(report['issues'], report['issues'])
                    self.assertEqual(report['project_input']['purpose'], expected)
        sources = [dict(id='brief', kind='design', text='as_built | Roof | calendar year 2026')]
        self.assertIn('explicit purpose', str(self.inspect_sources(sources, wiring={})['issues']))
        for fields in (dict(purpose='as_built', wiring={}), dict(wiring=dict(purpose='as_built'))):
            self.assertIn('module.file_name', str(self.inspect_sources(sources, **fields)['issues']))

    def test_one_plane_preserves_separate_inverters_and_mppts(self):
        planes = [dict(tilt=17, azimuth=-90)]
        report = self.inspect(self.register(units=17, trackers=7, dual=False), 7, fixed_planes=planes)
        self.assertFalse(report['issues'], report['issues'])
        rows = normalize_fixed(dict(subarrays=report['applied']['subarrays'], fixed_planes=planes))['subarrays']
        self.assertEqual(len({row['power_sharing_inverter_id'] for row in rows}), 17)
        self.assertEqual(subarray_totals(rows, report['topology']), dict(inverter_count=17, module_count=4522,
                         string_count=238, used_mppt_count=119))

    def test_layout_conflicts_identify_geometry_and_wiring_choices(self):
        planes = [dict(tilt=21, azimuth=0)]
        ground = dict(scope='ground_sheds', ground_layout=dict(shed_count=17, module_rows=2, module_columns=19), fixed_planes=planes)
        rows = [dict(n_mod_serie=19, n_string_ch=14, n_inv_mppt=7, power_sharing_inverter_id=index) for index in range(17)]
        network = dict(zones=[dict(id='field')], inverters=[dict(id=f'unit-{index}') for index in range(17)], rating_reference='sheet',
                       mppt_max_operating_current_a=30, mppt_max_short_circuit_current_a=45)
        cases = [(dict(wiring=dict(inverter_count=17), subarrays=rows), ('wiring.inverter_count=17', 'subarrays=17')),
                 (dict(subarrays=rows), ('subarrays=17',)), (dict(network=network), ('network.inverters=17',)),
                 (dict(network=dict(network, fixed_planes=planes)), ('network.fixed_planes=1', 'network.inverters=17'))]
        with patch.multiple(simulation, variant_store=lambda: self.store, cli=lambda: self.store):
            for options, detail in cases:
                with self.subTest(options=options):
                    request = simulation.SingleDesignRequest(new_project='Plant.PRJ', year=2026, **ground, **options)
                    result = simulation.pvsyst_simulate_design(request)
                    self.assertEqual(len(result['issues']), 1, result['issues'])
                    message = result['issues'][0]['message']
                    for part in ("scope='ground_sheds'", 'ground_layout.shed_count=17', 'fixed_planes=1', *detail,
                                 'fixed_unshaded_grid', 'omit', 'subarrays', 'network'):
                        self.assertIn(part, message)
            request = simulation.SingleDesignRequest(new_project='Plant.PRJ', year=2026, fixed_planes=planes,
                network=dict(network, fixed_planes=[dict(tilt=32, azimuth=0)]))
            message = simulation.pvsyst_simulate_design(request)['issues'][0]['message']
            for part in ('fixed_planes=', 'network.fixed_planes=', '21', '32'):
                self.assertIn(part, message)
            request = simulation.SingleDesignRequest(new_project='Plant.PRJ', year=2026, fixed_planes=planes,
                network=dict(network, fixed_planes=planes))
            self.assertIn('PAN and OND', simulation.pvsyst_simulate_design(request)['issues'][0]['message'])
        self.assertEqual(normalize_fixed(dict(scope='ground_sheds', ground_layout=ground['ground_layout'],
                                              subarrays=rows))['subarrays'], rows)

    def test_required_terminals_bind_by_inverter_plane_and_tracker(self):
        for separator in (',', ';'):
            for dual in (False, True):
                with self.subTest(separator=separator, dual=dual):
                    text = self.register(dual=dual).replace(',', separator)
                    header, *records = text.splitlines()
                    text = '\n'.join([header, *reversed(records)])
                    report = self.inspect(text)
                    self.assertFalse(report['issues'], report['issues'])
                    applied = report['applied']
                    rows = applied['subarrays']
                    self.assertEqual([row['n_string_ch'] for row in rows], [6, 6] if dual else [12])
                    self.assertEqual({row['inverter_id'] for row in rows}, {'INV-01'})
                    self.assertEqual({row['power_sharing_inverter_id'] for row in rows}, {0})
                    self.assertEqual([row['orientation_id'] for row in rows], [1, 2] if dual else [1])
                    self.assertEqual(report['verified_totals'], dict(module_count=228, string_count=12,
                                     used_mppt_count=6, inverter_count=1))
                    self.assertFalse({'subarrays', 'tilt', 'azimuth'} & {item['field'] for item in report['questions']})
                    if dual:
                        self.assertEqual(applied['fixed_planes'], [dict(tilt=17, azimuth=-90), dict(tilt=17, azimuth=90)])
                        house = self.inspect(text, house=True)
                        self.assertEqual(house['topology'], report['topology'])
                        self.assertEqual(house['topology']['fixed_plane_candidate']['subarrays'], rows)
                        self.assertNotIn('subarrays', house['applied'])
                        self.assertIn('physical_endpoints', [item['field'] for item in house['questions']])
                        groups = report['topology']['plane_groups']
                        self.assertEqual([item['mppt_ids']['INV-01'] for item in groups], [[1, 2, 3], [4, 5, 6]])
                        self.assertEqual(groups[0]['source_lines'], {'circuits': list(range(8, 14))})

    def test_register_rejects_duplicate_or_crossed_terminals_and_inconsistent_angles(self):
        text = self.register()
        for old, new, reason in [('1,2,S002', '1,01,S002', 'Overlapping register'),
                                 ('S002', 's001', 'Duplicate string_id'),
                                 ('required', 'disconnected', 'not confirmed active'),
                                 ('INV-01', 'inv-01', 'aliases'),
                                 ('AC-90', 'AC-90B', 'inverter.model'),
                                 ('PV-500', 'PV-500B', 'module.model'),
                                 ('A,17,-90', 'B,17,90', 'crosses planes'),
                                 ('A,17,-90', 'A,18,-90', 'Conflicting tilt')]:
            with self.subTest(reason=reason):
                report = self.inspect(text.replace(old, new, 1))
                self.assertNotIn('subarrays', report['applied'])
                self.assertIn(reason, str(report['issues']))

    def test_physical_port_order_and_exact_ids_survive_equal_totals(self):
        text = self.register().replace('required', 'connected')
        candidate = self.inspect(text)['topology']['fixed_plane_candidate']
        east, west = candidate['subarrays']
        for rows in ([west, east], [dict(east, strings_per_mppt=[1, 3, 2]), west],
                     [dict(east, inverter_id='INV-1'), west], [east, dict(west, power_sharing_inverter_id=1)]):
            with self.subTest(rows=rows):
                report = self.inspect(text, subarrays=rows, fixed_planes=candidate['fixed_planes'])
                self.assertNotIn('verified_totals', report)
                self.assertIn('3 MPPTs, 6 strings', str(report['issues']))
        reverse = text.replace('A,17,-90', 'C,17,-90')
        rows = self.inspect(reverse)['applied']['subarrays']
        self.assertEqual([row['orientation_id'] for row in rows], [2, 1])
        self.assertFalse(self.inspect(reverse, subarrays=rows)['issues'])
        for incomplete in (text.replace('S001', ''), text.rsplit('\n', 1)[0]):
            report = self.inspect(incomplete, **candidate)
            self.assertTrue(report['issues'])
            self.assertNotIn('verified_totals', report)
        distinct = self.register(units=2, dual=False).replace('INV-02', 'INV-1')
        rows = self.inspect(distinct)['applied']['subarrays']
        self.assertEqual({row['inverter_id'] for row in rows}, {'INV-01', 'INV-1'})

    def test_two_fields_keep_one_shared_ac_stage_per_physical_unit(self):
        text = self.register(units=22, trackers=5)
        report = self.inspect(text, 5)
        self.assertFalse(report['issues'], report['issues'])
        layout = report['topology']
        for group in layout['plane_groups']:
            self.assertEqual(group['per_inverter'], dict(n_inv_mppt=5, n_string_ch=10, strings_per_mppt=[2] * 5))
            self.assertEqual(group['group_total'], dict(n_inverter=11, n_inv_mppt=55, n_string_ch=110, strings_per_mppt=[2] * 55))
        rows = report['applied']['subarrays']
        self.assertEqual(len(rows), 22)
        self.assertEqual(len({row['power_sharing_inverter_id'] for row in rows}), 22)
        self.assertEqual([row['orientation_id'] for row in rows], [1] * 11 + [2] * 11)
        planes = report['applied']['fixed_planes']
        normalized = normalize_fixed(dict(subarrays=rows, fixed_planes=planes))['subarrays']
        self.assertEqual(subarray_totals(normalized, layout), dict(inverter_count=22, module_count=4180,
                         string_count=220, used_mppt_count=110))
        self.check_readback(normalized, planes)
        pooled = [dict(group['group_total'], n_mod_serie=19, orientation_id=index, power_sharing_inverter_id=index)
                  for index, group in enumerate(layout['plane_groups'], 1)]
        crossed = [rows[0], dict(rows[1], power_sharing_inverter_id=0), *rows[2:]]
        wrong_vector = [dict(rows[0], strings_per_mppt=[1, 3, 2, 2, 2]), *rows[1:]]
        for submitted in (pooled, crossed, rows[:-1], wrong_vector):
            report = self.inspect(text, 5, subarrays=submitted, fixed_planes=planes)
            self.assertRegex(str(report['issues']), '5 MPPTs, 10 strings.*55 MPPTs, 110 strings')
            self.assertNotIn('verified_totals', report)

    def check_readback(self, normalized, planes):
        rows = [dict(row, subarray_id=index, comment=row['label']) for index, row in enumerate(normalized, 1)]
        orientations = [dict(id=index, field_type='FixedPlane', tilt_deg=plane['tilt'], azimuth_deg=plane['azimuth'])
                        for index, plane in enumerate(planes, 1)]
        pair = synthesize_project_and_variant(subarrays=rows, orientations=orientations, pan_name='Panel.PAN', ond_name='Unit.OND')
        project = self.store.workspace / 'Projects' / 'Plant.PRJ'
        project.write_text(pair['prj_text'], encoding='utf-8', newline='')
        variant = project.with_suffix('.VC0')
        options = dict(planes=planes, **planes[0], pan='Panel.PAN', ond='Unit.OND', rows=rows, losses={}, evidence={})
        variant.write_text(pair['vc0_text'], encoding='utf-8', newline='')
        check_fixed_readback(self.store, project.name, 'VC0', **options)
        self.assertTrue(options['evidence']['saved_readback']['verified'])
        variant.write_text(pair['vc0_text'].replace('SubArrayId=1', 'SubArrayId=3', 2), encoding='utf-8', newline='')
        with self.assertRaisesRegex(ValueError, 'Saved MPPT branches'):
            check_fixed_readback(self.store, project.name, 'VC0', **options)

    def test_group_vectors_are_never_silently_multiplied(self):
        for strings, trackers in ((110, 55), (110, 5), (10, 5)):
            row = dict(n_inverter=11, n_mod_serie=19, n_inv_mppt=trackers, n_string_ch=strings, strings_per_mppt=[2] * 5)
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, 'per inverter: 5 MPPTs, 10 strings; group of 11: 55 MPPTs, 110 strings'):
                normalize_fixed(dict(subarrays=[row]))
        row = dict(n_inverter=11, n_mod_serie=19, n_inv_mppt=55, n_string_ch=110, strings_per_mppt=[2] * 55)
        self.assertEqual(normalize_fixed(dict(subarrays=[row]))['subarrays'], [row])
