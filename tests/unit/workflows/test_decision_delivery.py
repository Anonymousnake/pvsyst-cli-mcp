"""Original design evidence, no-start publication and all-row clean replay."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.native.inputs import build_sfi
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.replay import check_archive, replay_package
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows._decision_delivery import save_ledger
from pvsyst_auto.workflows._design_grid_limit import stage_limit
from pvsyst_auto.workflows._input_resolution import binding_digest
from pvsyst_auto.workflows._run_receipt import canonical, checksum, load_receipt, save_receipt
from pvsyst_auto.workflows.revision import export_engineering_delivery
from tests._fixtures import build_grid_vc0, init_full_workspace


class DecisionDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ws = init_full_workspace(Path(temporary.name))
        self.store = VariantStore(self.ws, ComponentStore(self.ws))
        self.results = self.ws / 'Results'
        for name in ('Sites/Demo.SIT', 'Meteo/Demo.MET', 'ComposPV/PVmodules/Mod600.PAN', 'ComposPV/Inverters/Inv50.OND'):
            (self.ws / name).write_text('native input', encoding='utf-8')
        self.binding = dict(base=[{'text': 'schéma'}, None, None, None, None, None, [], None],
                            extension=[{'placement': 2}, None, {'strings': 1}])
        self.base = self.run_case('Base', 1)

    def run_case(self, stem, power):
        project = stem + '.PRJ'
        model = build_grid_vc0(orientations=[dict(id=1, tilt=19 + power, azim=0)], subarrays=[dict(id=1, orient=1)])
        model = stage_limit(self.store, model, dict(requested=dict(point='injection', limit_kw=100.0)))
        files = {project: 'PVObject_=pvProject\nEnd of PVObject pvProject\n', stem + '.VC0': model}
        for name, text in files.items():
            (self.ws / 'Projects' / name).write_text(text, encoding='utf-8')
        build_sfi(self.ws / 'Models' / (stem + '.SFI'), ['viE_Grid'])
        lines = [f'Project;{project}', f'Simulation variant;{stem}.VC0', 'Geographical Site;Demo.SIT',
                 'Weather data;Demo.MET', 'Simulation:;60 min values', 'date;E_Grid', ';kW']
        start = datetime(2025, 1, 1)
        lines.extend(f'{start + timedelta(hours=index):%d/%m/%y %H:%M};{power}' for index in range(8760))
        csv = self.results / (stem + '.csv')
        csv.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        (self.results / (stem + '.pdf')).write_bytes(b'%PDF-1.4\n')
        original = dict(new_project=project, year=2025, tilt=19 + power, azimuth=None)
        effective = dict(original, variant='VC0', scope='fixed_unshaded_grid')
        result = dict(status='needs_review', stage='completed', dry_run=False, native_consumption_verified=True,
                      cli_version='8.1.7', working_project=project, working_variant='VC0', design_digest=checksum(effective),
                      working_files={name: fingerprint(self.ws / 'Projects' / name) for name in files},
                      metrics=dict(sha256=fingerprint(csv), year=2025, grid_energy_kwh=8760 * power, complete_year=True),
                      artifacts=dict(csv=csv.name, manifest=stem + '.json', sfi=stem + '.SFI', pdf=stem + '.pdf'))
        (self.results / (stem + '.json')).write_bytes(canonical(result))
        return save_receipt(self.store, operation='design', original=original, effective=effective,
                            result=result, source_binding=self.binding)

    def export(self, name, dry_run=True, **options):
        return export_engineering_delivery(self.store, manifest_name=name, output_name='pack.zip',
                                           dry_run=dry_run, **options)

    def test_original_binding_and_no_rerun_standalone(self):
        name = self.base['manifest_name']
        record = json.loads((self.results / name).read_bytes())
        self.assertEqual(self.base['binding_sha256'], binding_digest(self.binding))
        self.assertIn('/azimuth', record['supplied_fields'])
        self.assertNotIn('/variant', record['supplied_fields'])
        before = set(self.ws.rglob('*'))
        self.assertEqual(self.export(name, native_handover=True)['status'], 'blocked')
        preview = self.export(name)
        self.assertEqual(preview['status'], 'ready', preview['issues'])
        self.assertEqual(before, set(self.ws.rglob('*')))
        result = self.export(name, False)
        self.assertEqual(result['status'], 'exported', result['issues'])
        self.assertEqual(self.export(name, False)['status'], 'blocked')
        self.assertEqual(load_receipt(self.store, manifest_name=name), self.base)
        with ZipFile(self.results / 'pack.zip') as archive:
            self.assertEqual(archive.read('Results/Base.csv'), (self.results / 'Base.csv').read_bytes())

    def test_missing_changed_sfi_swapped_csv_and_stale_record(self):
        self.run_case('Other', 2)
        name = self.base['manifest_name']
        sfi = self.ws / 'Models/Base.SFI'
        original = sfi.read_bytes()
        sfi.unlink()
        self.assertEqual(self.export(name)['status'], 'blocked')
        sfi.write_bytes(original + b'\n')
        with self.assertRaises(ValueError):
            load_receipt(self.store, manifest_name=name)
        sfi.write_bytes(original)
        csv = self.results / 'Base.csv'
        original = csv.read_bytes()
        csv.write_bytes((self.results / 'Other.csv').read_bytes())
        self.assertEqual(self.export(name, False)['status'], 'blocked')
        csv.write_bytes(original)
        record = json.loads((self.results / name).read_bytes())
        record['original_request']['tilt'] = 22
        (self.results / name).write_bytes(canonical(record))
        with self.assertRaises(ValueError):
            load_receipt(self.store, manifest_name=name)
        self.assertFalse((self.results / 'pack.zip').exists())

    def test_header_only_cannot_create_receipt(self):
        native = json.loads((self.results / 'Base.json').read_bytes())
        csv = self.results / 'Base.csv'
        csv.write_bytes(b'\n'.join(csv.read_bytes().splitlines()[:7]) + b'\n')
        native['metrics']['sha256'] = fingerprint(csv)
        (self.results / 'Base.json').write_bytes(canonical(native))
        spec = dict(year=2025, new_project='Base.PRJ')
        with self.assertRaisesRegex(ValueError, 'no simulation rows'):
            save_receipt(self.store, operation='design', original=spec, effective=spec, result=native, source_binding=None)

    def test_two_run_bundle_and_clean_replay(self):
        trial = dict(candidate_id='raised', changes={'tilt': 21}, permitted_dependencies=[],
                     basis=dict(source_id='approval', locator='1', sha256='a' * 64))
        grid = dict(point='injection', quantity='active', limit_kw=100.0, approval=trial['basis'])
        request = dict(study_id='test', signal='tilt', objective='net_grid_kwh', locked_constraints=[],
                       authorized_variables=[trial], max_native_simulations=2, grid_evidence=grid,
                       uncertainty_pct=0.5, uncertainty_basis=trial['basis'], cost_evidence=None, baseline_receipt=None)
        plan = dict(route='design', request=request, outer_sha256='b' * 64, baseline_id='base', baseline_sha256=None,
                    cli_build='8.1.7', evidence_hashes=[], order=['base', 'raised'])
        verdict = dict(status='recommended', selected_id='raised', tied_ids=[], pending_ids=[], scope='physical_only',
                       reason_codes=['verified_separation'], required_evidence=[], margin=8760, threshold=43.8, unit='kWh')
        rows, attempts = [], []
        for power, receipt in enumerate((self.base, self.run_case('Second', 2)), 1):
            key = plan['order'][power - 1]
            record_hash = fingerprint(self.results / receipt['manifest_name'])
            native = dict(receipt=receipt, receipt_sha256=record_hash, rows=8760, step_minutes=60,
                          timebase_sha256='c' * 64, weather_sha256='d' * 64, grid_kwh=8760 * power, dc_kwp=7.2,
                          ac_kw=50, point='injection', register='E_Grid', limit_kw=100, peak_kw=power, excess_hours=0, losses=[])
            attempts.append(dict(launch_id=power, candidate_id=key, project=receipt['project'], outcome='completed'))
            rows.append(dict(candidate_id=key, baseline_id='base', changes=None if power == 1 else trial['changes'],
                             derived_changes=[], screen=dict(method='geometry', rank=None, estimate_kwh=None, basis='tilt'),
                             state='verified_eligible', native=native, economics=None, deltas=None, constraint_checks=[],
                             evidence_refs=[], launch_ids=[power], reason_codes=[]))
        usage = dict(limit=2, launches=2, remaining=0, attempts=attempts, reused_run_ids=[], verified_count=2,
                     usable_count=1, operator_active_minutes=None, machine_wait_minutes=None)
        study = dict(phase='executed', plan=plan, plan_sha256=checksum(plan), candidates=rows, usage=usage, blockers=[])

        def adjudicate(*, study, csv_paths):
            self.assertEqual(list(csv_paths), ['base', 'raised'])
            self.assertTrue(all(path.is_file() for path in csv_paths.values()))
            return dict(schema='decision.v1', study=study, verdict=verdict, summary='Raised')

        def render(*, ledger):
            return ledger['summary'] + '\n', 'candidate_id\nbase\nraised\n'

        ports = {'pvsyst_auto.engineering.decision': SimpleNamespace(adjudicate=adjudicate),
                 'pvsyst_auto.engineering._decision_report': SimpleNamespace(render_decision=render)}
        ledger = dict(schema='decision.v1', study=study, verdict=verdict, summary='Raised')
        rows[1]['native']['receipt_sha256'] = checksum(receipt)
        with self.assertRaisesRegex(ValueError, 'historical run record'):
            save_ledger(self.store, ledger=ledger)
        rows[1]['native']['receipt_sha256'] = record_hash
        name = save_ledger(self.store, ledger=ledger)
        self.assertEqual(save_ledger(self.store, ledger=ledger), name)
        with self.assertRaisesRegex(ValueError, 'already sealed'):
            save_ledger(self.store, ledger=dict(ledger, summary='Changed'))
        launches = []

        def run(project, variant, *, out_csv, sfi, **options):
            self.assertNotIn(self.ws, sfi.parents)
            launches.append(sfi.parent.parent)
            out_csv.write_bytes((out_csv.parent / (Path(project).stem + '.csv')).read_bytes())
            return {'returncode': 0}

        with patch.dict(sys.modules, ports), patch('pvsyst_auto.replay.PVsystCLI') as cli:
            cli.return_value.run_simulation.side_effect = run
            result = self.export(name, False)
            self.assertEqual(result['status'], 'exported', result['issues'])
            path = self.results / 'pack.zip'
            self.assertEqual(check_archive(path)['runs'], 2)
            cli.assert_not_called()
            cli.return_value.version.return_value = '8.1.8'
            with self.assertRaisesRegex(ValueError, 'CLI build'):
                replay_package(path, cli_path='offline')
            cli.return_value.version.return_value = '8.1.7'
            replay = replay_package(path, cli_path='offline')
            self.assertTrue(replay['matched'], replay)
            self.assertEqual(len(set(launches)), 2)
            self.assertTrue(all(not root.exists() for root in launches))
            changed = self.results / 'changed.zip'
            with ZipFile(path) as source, ZipFile(changed, 'w') as output:
                for member in source.namelist():
                    replacement = 'runs/base/Results/Base.csv' if member.endswith('Second.csv') else member
                    output.writestr(member, source.read(replacement))
            with self.assertRaisesRegex(ValueError, 'Changed decision asset'):
                replay_package(changed, cli_path='offline')
            self.assertEqual(len(launches), 2)
