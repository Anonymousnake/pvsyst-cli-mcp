from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pvsyst_auto.engineering._decision_losses import digest, intervals
from pvsyst_auto.native._budget import check_budget, record_launch
from pvsyst_auto.native.errors import PVsystError
from pvsyst_auto.native.inputs import build_sfi
from pvsyst_auto.results import fingerprint
from pvsyst_auto.workflows import _decision_plan
from pvsyst_auto.workflows._decision_run import run_study


class DecisionRuns(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve(strict=True)
        for name in ('Projects', 'Results', 'Models'):
            (self.root / name).mkdir()
        self.store = SimpleNamespace(workspace=self.root, lock=RLock(), inspect_parameters=self.parameters,
                                     components=SimpleNamespace(_path=lambda kind, name, library: self.root / name))
        self.cli = SimpleNamespace(version=lambda: 'test')
        limits = dict(nb_inputs_declared=True, nb_inputs=8, nb_mppt=4)
        for replacement in (patch.object(_decision_plan, 'verify_saved_limit'),
                            patch.object(_decision_plan, '_resolve_component_asset', self.component),
                            patch.object(_decision_plan, 'read_ond_electrical_limits', return_value=limits)):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.basis = dict(source_id='utility', locator='clause 2', sha256='a' * 64)
        self.grid = dict(point='injection', quantity='active', limit_kw=1, approval=self.basis)
        more = dict(subarray_sizing=[dict(subarray_id=1, n_inverter=3, n_inv_mppt=1)])
        less = dict(subarray_sizing=[dict(subarray_id=1, n_string_ch=10)])
        trials = [dict(candidate_id='more_ac', changes=more, basis=self.basis,
                       permitted_dependencies=['/installed_ac_kw', '/dc_ac_ratio']),
                  dict(candidate_id='less_dc', changes=less, basis=self.basis,
                       permitted_dependencies=['/installed_dc_kw', '/module_count', '/dc_ac_ratio'])]
        lock = dict(path='/year', value_sha256=digest(2025), basis=self.basis)
        self.request = dict(study_id='clip', objective='net_grid_kwh', signal='IL_Pmax', locked_constraints=[lock],
                            authorized_variables=trials, max_native_simulations=2, uncertainty_pct=.5,
                            uncertainty_basis=self.basis, grid_evidence=self.grid, baseline_receipt='base.run.json')
        self.outer = dict(source_project='Plant.PRJ', source_variant='VC0', new_project='Trial.PRJ',
                          new_variant='VC1', year=2025, nominal_dc_power_kw=120, changes=more)
        self.calls = []
        self.retry = False
        self.csv = self.root / 'Results/base.csv'
        with self.csv.open('w', encoding='utf8') as stream:
            stream.write('date;GlobHor;EArray;E_Grid;EOutInv;IL_Pmax;IL_Imax;EGrdLim\n;W/m2;kW;Wh;kW;kW;kW;kW\n')
            for hour in range(8760):
                stamp = datetime(2025, 1, 1) + timedelta(hours=hour)
                stream.write(f'{stamp:%d/%m/%y %H:%M};100;9;{1000 if hour else -1000};2;1;0;3\n')
        self.sfi = build_sfi(self.root / 'Models/file.SFI', 'all_common')
        self.baseline = self.receipt('Plant.PRJ', 'VC0', 'base')

    def component(self, store, kind, name, cache):
        asset = dict(name=name, library='workspace', sha256=fingerprint(self.root / name))
        return asset, dict(pnom_w=500, pnom_ac_kw=50, vmp_stc=35, vabs_max=1200, vmpp_min=200, vmpp_max=1000)

    def parameters(self, project, variant):
        values = dict(NModSerie=20, NStringCh=10 if 'd02' in project else 12, NInvMPPT=1,
                      NInverter=3 if 'd01' in project else 2, Flags='$00', NoOrientation=1)
        state = dict(PVModule='m.PAN', GInverter='i.OND')
        plane = dict(id=1, values=dict(FieldType='FixedPlane', FieldTilt='20', FieldAzim='0'))
        return dict(system_parameters=dict(SystemType='Grid'), orientations=[plane], dc_cabling=dict(mode='none'),
                    ac_cabling=dict(mode='none', inverter_count=values['NInverter']),
                    subarrays=[dict(id=1, values=values, inverter_state=state)])

    def receipt(self, project, variant, run):
        files = []
        for role, relative in dict(project='Projects/' + project, variant=f'Projects/{Path(project).stem}.{variant}',
                                   manifest=f'Results/{run}.json', csv=f'Results/{run}.csv', sfi='Models/file.SFI',
                                   pan='m.PAN', ond='i.OND', met='a.MET', sit='a.SIT').items():
            path = self.root / relative
            if not path.exists():
                path.write_bytes(self.csv.read_bytes() if role == 'csv' else role.encode())
            files.append(dict(role=role, relative=relative, bytes=path.stat().st_size, sha256=fingerprint(path)))
        receipt = dict(schema='decision.run.v1', operation='revision', run_id=run, manifest_name=f'{run}.run.json',
                       project=project, variant=variant, files=files, year=2025, cli_build='test',
                       native_consumption_verified=True, association_verified=True, binding_sha256=None,
                       design_digest=None, request_sha256='b' * 64, resolved_sha256='c' * 64, input_sha256='d' * 64)
        data = json.dumps(dict(receipt=receipt), sort_keys=True, separators=(',', ':'))
        (self.root / f'Results/{run}.run.json').write_text(data, encoding='utf8')
        return receipt

    def execute(self, project, variant, changes, dry_run, /):
        sub = dict(id=1, n_mod_serie=20, n_inverter=2, n_string_ch=12, n_inv_mppt=1,
                   target_ond='i.OND', orientation_id_2=None)
        sub.update(changes.pop('subarray_sizing')[0])
        plan = dict(subarrays=[sub], baseline_nominal_dc_kw=120, revised_nominal_dc_kw=sub['n_string_ch'] * 10,
                    scene=dict(shading_active=False, module_layout_present=False, strict_table_bindings=False),
                    strip_module_layout=False, module_geometry_changed=sub['n_string_ch'] != 12, split_asym_spec=None)
        if dry_run:
            return dict(status='ready', repower_plan=plan), None
        args = ['run-simulation', '-p:' + project]
        for attempt in range(2 if self.retry else 1):
            check_budget(args)
            record_launch(args)
            self.calls.append(project)
        if self.retry:
            with self.assertRaises(PVsystError):
                check_budget(args)
        return dict(status='completed'), self.receipt(project, variant, 'run' + str(len(self.calls)))

    def study(self, dry_run=True):
        result = run_study(self.store, self.cli, route='revision', outer=self.outer, request=self.request,
                           baseline=self.baseline, execute=self.execute, preflight=[], dry_run=dry_run)
        if dry_run:
            self.request['expected_plan_sha256'] = result['plan_sha256']
        return result

    def test_clipping_and_readback(self):
        before = set(self.root.rglob('*'))
        preview = self.study()
        self.assertEqual(preview['blockers'], ['preview_only'])
        self.assertEqual(before, set(self.root.rglob('*')))
        self.assertEqual(self.calls, [])
        study = self.study(False)
        self.assertEqual(study['blockers'], [])
        base, more, less = study['candidates']
        self.assertEqual(base['native']['grid_kwh'], 8758)
        self.assertEqual([loss['value'] for loss in base['native']['losses']], [10, 0, 26280])
        self.assertEqual((more['native']['ac_kw'], less['native']['dc_kwp']), (150, 100))
        self.assertEqual(self.calls, ['Trial_d01.PRJ', 'Trial_d02.PRJ'])
        self.assertEqual(study['usage']['verified_count'], 3)
        self.assertEqual(study['usage']['usable_count'], 2)
        self.assertIn('unreconciled_launch', self.study(False)['blockers'])
        ledger = self.root / 'Results/clip.decision.json'
        priced = json.loads(json.dumps(study))
        priced['candidates'][1].update(economics={'pricing': 'priced'}, deltas={'grid_kwh': 0})
        ledger.write_text(json.dumps(dict(study=priced)), encoding='utf8')
        self.assertEqual(self.study(False), study)
        priced['candidates'][1]['native']['grid_kwh'] += 1
        ledger.write_text(json.dumps(dict(study=priced)), encoding='utf8')
        self.assertIn('unreconciled_launch', self.study(False)['blockers'])
        self.assertEqual(len(self.calls), 2)

    def test_retry_uses_last_slot(self):
        self.retry = True
        self.study()
        result = self.study(False)
        self.assertEqual(result['candidates'][1]['launch_ids'], [1, 2])
        self.assertEqual(result['candidates'][2]['state'], 'screened_only')
        self.assertEqual([item['outcome'] for item in result['usage']['attempts']], ['failed', 'completed'])
        self.assertEqual(result['blockers'], ['budget_exhausted'])

    def test_implicit_rewiring_stops_before_launch(self):
        self.request['authorized_variables'][0]['permitted_dependencies'].remove('/installed_ac_kw')
        self.assertIn('locked_field_changed', self.study(False)['blockers'])
        self.assertFalse(self.calls)

    def test_zero_cap_and_changed_digest(self):
        self.request['max_native_simulations'] = 0
        self.study()
        self.request['max_native_simulations'] = 1
        self.assertEqual(self.study(False)['blockers'], ['plan_mismatch'])
        self.request['max_native_simulations'] = 0
        self.assertEqual(self.study(False)['blockers'], ['budget_exhausted'])
        self.assertFalse(self.calls)

    def test_wrong_point_and_stale_sfi(self):
        actual = intervals(dict(csv=self.csv, sfi=self.sfi), dict(self.grid, point='inverter'), 'IL_Pmax')
        self.assertEqual(actual['excess_hours'], 8760)
        self.study()
        self.sfi.write_text('changed', encoding='utf8')
        self.assertIn('evidence_changed', self.study(False)['blockers'])
        self.assertFalse(self.calls)

    def test_baseline_requires_both_clipping_channels(self):
        self.sfi.write_text('VarIdentWr=viIL_Pmax,\n', encoding='utf8')
        self.baseline = self.receipt('Plant.PRJ', 'VC0', 'base')
        self.assertIn('required_channel_missing', self.study(False)['blockers'])
        self.assertFalse(self.calls)

    def test_grid_must_be_confirmed_before_a_trial_starts(self):
        self.study()
        with patch.object(_decision_plan, 'verify_saved_limit', side_effect=[None, ValueError('changed')]):
            study = self.study(False)
        self.assertEqual(study['blockers'], ['grid_conflict'])
        self.assertEqual(study['usage']['launches'], 0)
        self.assertFalse(self.calls)
