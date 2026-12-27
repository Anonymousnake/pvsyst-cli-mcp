"""Public MCP contracts for resolving evidence and locked equipment counts without a native run."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import tempfile
import unittest

from tests.integration._session import decode_reply, mcp_session


@contextmanager
def _design_workspace():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cli = root / 'PVsystCLI.exe'
        cli.touch()
        yield root, cli


class SourceDesignContracts(unittest.IsolatedAsyncioTestCase):
    async def test_named_station_legend_binds_original_recorder_columns(self):
        with _design_workspace() as (root, cli):
            path = root / 'Meteo' / 'hourly.csv'
            path.parent.mkdir()
            header = 'record_time,CH19,CH03,CH14,CH08,station_id'
            path.write_text(header + '\n' + ''.join(f'2025-01-01 0{hour}:00,0,0,15,2,A\n' for hour in range(3)), encoding='utf-8')
            legend = (f'Site Mill, US. Latitude 30.25, longitude -92.39, elevation 10 m.\nMeteo/hourly.csv | {header}\n'
                      'record_time = interval start YYYY-MM-DD HH:MM; CH19 = horizontal global W/m2; '
                      'CH03 = horizontal diffuse W/m2; CH14 = ambient degC; CH08 = wind m/s; station_id = station ID.\n'
                      '2025 local standard time, UTC offset -360 minutes (America/Chicago standard only), no DST. '
                      '8760 one-hour means, first interval begins January 1 at 00:00.')
            sources = [dict(id='weather', path='Meteo/hourly.csv'), dict(id='station', text=legend)]
            spec = dict(design_sources=dict(sources=sources, inspect_only=True))
            async with mcp_session(root, cli) as session:
                for channel in ('CH19', 'CH11'):
                    sources[1]['text'] = legend.replace('CH19', channel)
                    error, result = decode_reply(await session.call_tool('pvsyst_simulate_design', {'spec': spec}))
                    self.assertFalse(error, result)
                    if channel == 'CH11':
                        self.assertEqual(result['status'], 'blocked')
                        self.assertIn('header differs', str(result['issues']))
                        continue
                    self.assertEqual(result['status'], 'inspected', result['issues'])
                    applied = result['design_facts']['applied']
                    mapping = applied['weather.source_format']
                    self.assertEqual((mapping['timestamp_column'], mapping['source_utc_offset_minutes']), ('record_time', -360))
                    self.assertEqual(mapping['columns']['ghi']['column'], 'CH19')
                    self.assertEqual(applied['weather.wind_column'], {'column': 'CH08', 'unit': 'm/s'})

    async def test_evidence_and_conflicts_precede_native_execution(self):
        with _design_workspace() as (root, cli):
            (root / 'Projects').mkdir()
            source = root / 'evidence.csv'
            source.write_text('field,value\nModule count,48\nModules per string,12\nDC capacity,13.2 kWp\n', encoding='utf8')
            initial = set(root.rglob('*'))
            async with mcp_session(root, cli) as session:
                for extra, field in [('String count: 5', 'string_count'), ('DC capacity: 13 kWp', 'target_dc_kw')]:
                    docs = [{'id':'list','path':source.name}, {'id':'claim','text':extra}]
                    err, payload = decode_reply(await session.call_tool('pvsyst_simulate_design', {
                        'spec':{'design_sources':{'sources':docs}}, 'dry_run':False, 'verbose':True}))
                    self.assertFalse(err, payload)
                    self.assertEqual((payload['status'],payload['stage']), ('blocked','design_sources'), payload)
                    facts = payload['design_facts']
                    self.assertTrue(facts['conflicts'], facts['issues'])
                    self.assertTrue(any(x['field']==field for x in facts['facts']))
                    self.assertEqual(len(facts['sources'][0]['sha256']),64)
                err, payload = decode_reply(await session.call_tool('pvsyst_simulate_design', {
                    'spec': {'design_sources':{'sources':[{'id':'bad','path':'../evidence.csv'}]}}}))
                self.assertTrue(err or payload['status']=='blocked')
            self.assertEqual(initial,set(root.rglob('*')))

    async def test_revision_bound_bundle_and_independent_zones(self):
        with _design_workspace() as (root, cli):
            drawing = root / 'layout.csv'
            drawing.write_text('group,module count,string count,equal string lengths\nA,48,4,1\nB,20,2,1\n', encoding='utf8')
            sources = [{'id':'design','path':drawing.name,'sha256':hashlib.sha256(drawing.read_bytes()).hexdigest()}]
            (root / 'bundle.json').write_text(json.dumps(sources), encoding='utf8')
            bundle = {'manifest':'bundle.json','inspect_only':True}
            async with mcp_session(root, cli) as session:
                async def inspect():
                    err, result = decode_reply(await session.call_tool('pvsyst_simulate_design', {'spec':{'design_sources':bundle}}))
                    self.assertFalse(err, result)
                    return result
                summary = await inspect()
                self.assertEqual(summary['status'], 'inspected')
                self.assertEqual({b['group']:b['topology']['modules_per_string'] for b in summary['design_facts']['group_briefs']}, {'A':12,'B':10})
                bundle.update(group='A', sources=[{'id':'late','text':'Module count: 60'}])
                self.assertEqual((await inspect())['status'], 'blocked')
                bundle['select_sources'] = {'module_count':'design'}
                bound = await inspect()
                self.assertEqual(bound['status'], 'inspected')
                self.assertEqual(bound['design_facts']['topology']['module_count'], 48)
                self.assertTrue(bound['design_facts']['conflicts'])
                drawing.write_text('group,module count\nA,60\n', encoding='utf8')
                self.assertEqual((await inspect())['status'], 'blocked')
                self.assertFalse(list(root.rglob('*.PRJ')))

    async def test_plant_inventory_and_routed_loss_evidence_are_conserved(self):
        with _design_workspace() as (root, cli):
            async with mcp_session(root, cli) as session:
                async def inspect(text, rows, **extra):
                    spec = {'design_sources':{'inspect_only':True, 'sources':[{'id':'schedule','text':text}]},
                            'subarrays':rows, **extra}
                    error, reply = decode_reply(await session.call_tool('pvsyst_simulate_design', {'spec':spec}))
                    self.assertFalse(error, reply)
                    return reply
                rows = [dict(n_string_ch=n, n_mod_serie=9, n_inverter=100, n_inv_mppt=100,
                             power_sharing_inverter_id=1) for n in (60000, 50000)]
                good = await inspect('String count: 110000', rows)
                self.assertEqual(good['status'], 'inspected', good['issues'])
                self.assertEqual(good['design_facts']['verified_totals'],
                                 dict(string_count=110000, module_count=990000, inverter_count=100, used_mppt_count=200))
                self.assertEqual((await inspect('String count: 109999', rows))['status'], 'blocked')
                rows = [dict(n_string_ch=4, n_mod_serie=12, n_inv_mppt=2)]
                route = dict(subarray_id=1, string_count=4, metal='Copper', section_mm2=6, conductor_c=40,
                             one_way_enu_m=[[0,0,0],[3,4,0],[3,4,25]], reference='Cable schedule 7')
                model = dict(reference='Layout A', mounting='open_rack', string_routes=[route])
                result = await inspect('Module count: 48', rows, loss_model=model)
                self.assertEqual(result['status'], 'inspected', result['issues'])
                decision = result['design_facts']['loss_decisions']
                self.assertEqual(decision['budget'], 0)
                self.assertEqual(decision['parameters']['dc_wiring']['by_subarray'][0]['equivalent_mohm'], 46.49)
                bad = await inspect('Module count: 48', rows, loss_model=model, losses={'dc_wiring_loss_pct':1.5})
                self.assertEqual(bad['status'], 'blocked')
                route['string_count'] = 3
                self.assertEqual((await inspect('Module count: 48', rows, loss_model=model))['status'], 'blocked')
                self.assertFalse(list(root.rglob('*.PRJ')))

    async def test_invalid_experiment_cannot_start_a_project(self):
        with _design_workspace() as (root, cli):
            async with mcp_session(root, cli) as session:
                initial = set(root.rglob('*'))
                for budget, value in ((True, 3), (5, 3), (2, False), (2, -1)):
                    trial = {'parameter':'soiling_pct', 'value':value, 'basis':'Measured range'}
                    err, result = decode_reply(await session.call_tool('pvsyst_simulate_design', {
                        'spec':{'sensitivity':{'budget':budget, 'trials':[trial]}}, 'dry_run':False}))
                    self.assertTrue(err, result)
                    self.assertIn('sensitivity', str(result))
                self.assertEqual(set(root.rglob('*')), initial)

    async def test_physical_network_respects_locked_inputs_and_native_port_count(self):
        from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
        with _design_workspace() as (root, cli):
            for folder,name,text in [('PVmodules','Mod.PAN',UTILITY_PAN),
                                     ('Inverters','Inv.OND',UTILITY_OND.replace('    PMaxOUT=50','    IDCMax=60\n    PMaxOUT=50'))]:
                path = root / 'ComposPV' / folder / name
                path.parent.mkdir(parents=True)
                path.write_text(text,encoding='utf8')
            feeder = dict(id='A', ports=[{'mppt':1,'max_inputs':2}])
            spec = dict(module={'file_name':'Mod.PAN'},inverter={'file_name':'Inv.OND'},purpose='as_built',
                design_sources={'inspect_only':True,'sources':[{'id':'wiring','kind':'single_line','text':
                    'Modules per string: 15\nString S1 -> A/MPPT 1\nString S2 -> A/MPPT 1\nString S3 -> A/MPPT 2'}]},
                network=dict(mppt_max_operating_current_a=27,mppt_max_short_circuit_current_a=30,
                    rating_reference='Controlled device limits',zones=[{'id':'Roof'}],inverters=[feeder]))
            async with mcp_session(root, cli) as session:
                async def inspect():
                    err,res = decode_reply(await session.call_tool('pvsyst_simulate_design',{'spec':spec}))
                    self.assertFalse(err,res)
                    return res
                first = await inspect()
                self.assertEqual(first['status'],'inspected',first['issues'])
                plan = first['design_facts']['networks'][0]['search']['recommended']
                self.assertEqual((plan['module_count'],plan['inverter_count'],plan['string_count']),(45,1,3))
                self.assertEqual([p['string_count'] for p in plan['mapping']['inverters'][0]['ports']],[2,1])
                feeder['ports'][0]['max_inputs'] = 1
                self.assertEqual((await inspect())['status'],'blocked')
                feeder['ports'][0]['max_inputs'] = 2
                spec['design_sources']['sources'][0]['text'] = 'Modules per string: 15\nString S1 -> A/MPPT 1'
                self.assertEqual((await inspect())['status'],'blocked')
                self.assertFalse(list(root.rglob('*.PRJ')))

    async def test_ambiguous_wiring_never_silently_selects_hardware(self):
        from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
        with _design_workspace() as (root, cli):
            for sub, name, text in [('Inverters','INV.OND',UTILITY_OND.replace('    PMaxOUT=50','    IDCMax=60\n    PMaxOUT=50')),
                                    ('PVmodules','MOD.PAN',UTILITY_PAN)]:
                path = root/'ComposPV'/sub/name
                path.parent.mkdir(parents=True)
                path.write_text(text,encoding='utf8')
            limits = dict(purpose='as_built', module_count=40, inverter_count=1, mppt_max_operating_current_a=26,
                          mppt_max_short_circuit_current_a=30, rating_reference='Test inverter input ratings')
            case = dict(pan_name='MOD.PAN', ond_name='INV.OND', min_dc_ac_ratio=0.3, wiring=limits)
            async with mcp_session(root, cli) as session:
                for lock in (None, 4, 3):
                    if lock is not None:
                        limits['string_count']=lock
                    err, result = decode_reply(await session.call_tool('pvsyst_suggest_sizing',case))
                    self.assertFalse(err,result)
                    if lock is None:
                        self.assertEqual(result['status'],'needs_review',result)
                        self.assertIsNone(result['recommended'])
                        self.assertEqual({r['series_modules'] for r in result['alternatives']},{10,20})
                    elif lock==4:
                        self.assertEqual(result['recommended']['series_modules'],10)
                    else:
                        self.assertEqual(result['status'],'blocked')
                        self.assertIsNone(result['recommended'])

    async def test_device_source_locks_and_native_evidence_cannot_be_bypassed(self):
        from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
        with _design_workspace() as (root, cli):
            for folder, name, text in [('PVmodules','M.PAN',UTILITY_PAN), ('Inverters','I.OND',UTILITY_OND)]:
                path = root/'ComposPV'/folder/name
                path.parent.mkdir(parents=True)
                path.write_text(text,encoding='utf8')
            pan = root/'ComposPV'/'PVmodules'/'M.PAN'
            citation = dict(filename=pan.name,origin='manufacturer',reference='Test catalog',
                            sha256=hashlib.sha256(pan.read_bytes()).hexdigest(),power_w=440)
            initial = set(root.rglob('*'))
            spec = dict(module={'manufacturer':'Lab','model':'440W'},inverter={'file_name':'I.OND'})
            async with mcp_session(root,cli) as session:
                async def check(mode, **opts):
                    spec['device_check'] = dict(mode=mode,candidates=[citation],**opts)
                    err, result = decode_reply(await session.call_tool('pvsyst_simulate_design',{'spec':spec}))
                    self.assertFalse(err,result)
                    return result
                inspection = await check('inspect')
                self.assertEqual(inspection['status'],'inspected',inspection.get('issues'))
                self.assertFalse(inspection['selected']['PAN']['manufacturer_authenticated'])
                plan = await check('probe')
                self.assertEqual(plan['status'],'planned')
                self.assertFalse(plan['native_verified'])
                self.assertEqual((await check('require',expected_key='0'*64))['status'],'blocked')
                citation['origin'] = 'series_proxy'
                spec['purpose'] = 'as_built'
                self.assertEqual((await check('probe',allow_proxy=True))['status'],'blocked')
                citation['origin'] = 'manufacturer'
                pan.write_bytes(pan.read_bytes()+b'\n')
                self.assertEqual((await check('probe'))['status'],'blocked')
                self.assertEqual(set(root.rglob('*')),initial)

    async def test_feeder_current_is_aggregated_once_and_never_crosses_mppts(self):
        from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
        with _design_workspace() as (root, cli):
            for folder, name, text in [('PVmodules','M.PAN',UTILITY_PAN), ('Inverters','I.OND',
                    UTILITY_OND.replace('    PMaxOUT=50','    IDCMax=60\n    PMaxOUT=50'))]:
                p = root/'ComposPV'/folder/name
                p.parent.mkdir(parents=True)
                p.write_text(text,encoding='utf8')
            box = {'kind':'combiner','id':'C1'}
            def port(n):
                return dict(kind='mppt',id='A',mppt=n)
            cables = [dict(id=f'wire{i}',kind='dc_string',source=dict(kind='string',id=f'S{i}'),
                           target=box if i<=2 else port(2),dc_current_a=10,one_way_m=10,
                           metal='Copper',conductor_c=20,section_mm2=10,resistance_ohm_per_km_20=2)
                      for i in range(1,5)]
            cables.append(dict(id='trunk',kind='dc_feeder',source=box,target=port(1),one_way_m=50,
                               metal='Copper',conductor_c=20,section_mm2=10,resistance_ohm_per_km_20=2))
            strings = [dict(id=f'S{i}',modules_per_string=15,**({'combiner_id':'C1'} if i<=2 else
                       {'inverter_id':'A','mppt':2})) for i in range(1,5)]
            project = dict(module={'file_name':'M.PAN'},inverter={'file_name':'I.OND'},purpose='as_built',
                design_sources={'inspect_only':True,'sources':[{'id':'schedule','text':'Module count: 60'}]},
                network=dict(mppt_max_operating_current_a=27,mppt_max_short_circuit_current_a=30,
                    rating_reference='Fixture ratings',zones=[dict(id='Z',strings=strings)],
                    inverters=[dict(id='A',ports=[dict(mppt=2,max_inputs=2)])],
                    combiners=[dict(id='C1',inverter_id='A',mppt=1,max_inputs=2,max_voltage_v=1500,
                                    max_operating_current_a=27,max_short_circuit_current_a=30)]),
                routed_network=dict(reference='Fixture cable schedule',cables=cables))
            async with mcp_session(root,cli) as session:
                async def inspect():
                    err,result = decode_reply(await session.call_tool('pvsyst_simulate_design',{'spec':project}))
                    self.assertFalse(err,result)
                    return result
                response = await inspect()
                self.assertEqual(response['status'],'inspected',response['issues'])
                network = response['design_facts']['routed_network']
                self.assertAlmostEqual(network['losses']['known_total_w'],96)
                self.assertEqual(network['dc_wiring']['by_subarray'][0]['equivalent_mohm'],60)
                self.assertIsNone(network['losses']['total_w'])
                project['losses'] = {'dc_wiring_loss_pct':1}
                self.assertEqual((await inspect())['status'],'blocked')
                project.pop('losses')
                cables[-1]['target'] = port(2)
                self.assertEqual((await inspect())['status'],'blocked')
                self.assertFalse(list(root.rglob('*.PRJ')))

    async def test_iteration_never_mutates_locked_designs_or_existing_delivery_files(self):
        with _design_workspace() as (root, cli):
            (root/'Results').mkdir()
            existing = root/'Results'/'signed.zip'
            existing.write_bytes(b'original')
            initial = set(root.rglob('*'))
            options = dict(budget=1,axes={'tilt':[10,20]},basis='Permitted rack options')
            async with mcp_session(root,cli) as session:
                for extra in ({'delivery_zip':'SIGNED.zip'}, {'delivery_zip':'../outside.zip'},
                              {'purpose':'as_built','iteration':options},
                              {'wiring':{'purpose':'as_built'},'iteration':options},
                              {'iteration':options,'device_check':{'mode':'probe'}}):
                    spec = {'new_project':'Demo.PRJ','year':2023,'tilt':15,**extra}
                    error, result = decode_reply(await session.call_tool('pvsyst_simulate_design',
                                                                         {'spec':spec,'dry_run':False}))
                    self.assertFalse(error,result)
                    self.assertEqual(result['status'],'blocked',result)
                    if 'iteration' in extra:
                        self.assertEqual(result['iteration']['usage']['launches'],0)
                    else:
                        self.assertEqual(result['stage'],'delivery')
            self.assertEqual(existing.read_bytes(),b'original')
            self.assertEqual(initial,set(root.rglob('*')))
