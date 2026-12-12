"""Public MCP contracts for resolving evidence and locked equipment counts without a native run."""
from pathlib import Path
import tempfile
import unittest

from tests.integration._session import decode_reply, mcp_session


class SourceDesignContracts(unittest.IsolatedAsyncioTestCase):
    async def test_evidence_and_conflicts_precede_native_execution(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli = root / 'PVsystCLI.exe'
            cli.touch()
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

    async def test_invalid_experiment_cannot_start_a_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli = root / 'PVsystCLI.exe'
            cli.touch()
            async with mcp_session(root, cli) as session:
                initial = set(root.rglob('*'))
                for budget, value in ((True, 3), (5, 3), (2, False), (2, -1)):
                    trial = {'parameter':'soiling_pct', 'value':value, 'basis':'Measured range'}
                    err, result = decode_reply(await session.call_tool('pvsyst_simulate_design', {
                        'spec':{'sensitivity':{'budget':budget, 'trials':[trial]}}, 'dry_run':False}))
                    self.assertTrue(err, result)
                    self.assertIn('sensitivity', str(result))
                self.assertEqual(set(root.rglob('*')), initial)

    async def test_ambiguous_wiring_never_silently_selects_hardware(self):
        from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli = root / 'PVsystCLI.exe'
            cli.touch()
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
