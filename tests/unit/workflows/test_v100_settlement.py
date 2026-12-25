from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._native_revision import _members
from pvsyst_auto.workflows._handover_scope import verify_scope
from pvsyst_auto.workflows._owner_settlement import audit_settlement
from pvsyst_auto.workflows._package_result import compact_execution
from pvsyst_auto.workflows._physical_checks import observe_design, preflight_physical, record_inverter_check
from tests.unit.workflows import test_v099_handover as handover
from tests.unit.workflows import test_v099_power as power


TERMS = {'source': 'Private clause B', 'loss_basis': 'forward_linear', 'loss_fraction': 0.01, 'service_kw': 0.25}
OWNER = 'engineering/owner_settlement.csv'


class SettlementTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'year.csv'

    def test_signed_imports_service_and_three_hourly_laws_without_clipping(self):
        raw = power.export(readings={0: '-4', 1: '12'}).encode()
        self.path.write_bytes(raw)
        for basis, loss in [('forward_linear', 0.12), ('forward_squared', 0.144), ('signed_squared', 0.16)]:
            terms = dict(TERMS, loss_basis=basis, reference_kw=10)
            spec = {'owner_settlement': terms, 'inverter_limit': power.LIMIT, 'new_project': 'Hill.PRJ', 'year': 2025}
            result = {'status': 'completed'}
            observe_design(spec, result, None, {'artifacts': {'csv': str(self.path)}})
            compact = compact_execution(result)
            check = compact['owner_settlement_check']
            self.assertEqual('comparison_only', check['status'])
            self.assertFalse(check['native_settlement_verified'])
            self.assertEqual('needs_review', result['status'])
            self.assertTrue(compact['recommendation_withheld'])
            self.assertEqual('exceeded', compact['inverter_output_check']['status'])
            self.assertEqual(12, compact['inverter_output_check']['peak_kw'])
            self.assertEqual(8, check['annual']['inverter_kwh'])
            self.assertAlmostEqual(loss, check['annual']['collection_loss_kwh'])
            self.assertAlmostEqual(8 - loss - 2190, check['annual']['owner_grid_kwh'])
            self.assertAlmostEqual(90 * 8760, check['annual']['native_grid_kwh'])
            self.assertAlmostEqual(8 - loss - 186, check['monthly']['1']['owner_grid_kwh'])
            self.assertEqual(raw, self.path.read_bytes())
            record_inverter_check(result, self.path, 2025, loading=True)
            result['owner_settlement']['service_kw'] = 0
            with self.assertRaises(ValueError):
                record_inverter_check(result, self.path, 2025, loading=True)

    def test_square_after_hourly_integration_not_per_interval(self):
        self.path.write_bytes(power.export(step=30, unit='kWh', readings={0: '5', 1: '-3'}).encode())
        terms = dict(TERMS, loss_basis='forward_squared', reference_kw=10)
        check = audit_settlement(self.path, 2025, terms)
        self.assertEqual(8760, check['rows'])
        self.assertEqual(0.004, check['annual']['collection_loss_kwh'])
        self.assertEqual(2190, check['annual']['service_kwh'])

    def test_missing_reference_invalid_terms_and_incomplete_csv_fail_closed(self):
        for change in ({'source': ' '}, {'loss_basis': 'signed_squared'}, {'loss_fraction': 1},
                       {'service_kw': True}, {'reference_kw': float('nan')}, {'loss_basis': 'unspecified'}):
            for house in (True, False):
                result = {'issues': []}
                self.assertFalse(preflight_physical({'owner_settlement': {**TERMS, **change}}, result, house=house))
                self.assertEqual('owner_settlement', result['issues'][0]['field'])
        self.path.write_bytes(power.export().split('02/01/25')[0].encode())
        result = {'owner_settlement': TERMS, 'status': 'completed'}
        record_inverter_check(result, self.path, 2025)
        self.assertEqual('unverified', result['owner_settlement_check']['status'])
        self.assertEqual('unverified', result['inverter_output_check']['status'])
        self.assertNotIn('annual', result['owner_settlement_check'])
        self.assertTrue(result['construction_withheld'])

    def test_saved_bank_rechecked_and_weaker_requested_limit_cannot_hide_violation(self):
        fixture = power.NativeLimitTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.build()
        store = VariantStore(fixture.root, fixture.components)
        self.path.write_bytes(power.export(readings={2: '18.001'}).encode())
        context = dict(store=store, project='Panel.PRJ', variant='VC0')
        for limit in (None, {'max_active_kw': 19, 'source': 'Another declaration'}):
            result = {'status': 'completed'}
            record_inverter_check(result, self.path, 2025, limit=limit, **context)
            self.assertEqual(18, result['native_inverter_envelope']['max_active_kw'])
            self.assertEqual('exceeded', result['inverter_output_check']['status'])
            self.assertEqual('18.001', result['inverter_output_check']['exceedances'][0]['raw_value'])
            self.assertEqual(limit, result.get('inverter_limit'))
            record_inverter_check(result, self.path, 2025, loading=True, **context)
        fixture.sidecar.unlink()
        with self.assertRaises(ValueError):
            record_inverter_check(result, self.path, 2025, loading=True, **context)

    def test_handover_recomputes_separate_schedule_and_rejects_stale_claims(self):
        for stale in (False, True):
            fixture = handover.HourlyHandoverTests()
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            fixture.bind(handover.annual())
            result = fixture.result
            result.update(native_consumption_verified=True, owner_settlement=TERMS.copy())
            record_inverter_check(result, fixture.source, 2025, limit=power.LIMIT)
            if stale:
                result['owner_settlement_check']['annual']['owner_grid_kwh'] = 0
            summary, documents, roles = fixture.export()
            verify_scope(fixture.inventory, summary, documents)
            self.assertTrue(summary['recommendation_withheld'])
            self.assertNotIn(TERMS['source'], json.dumps(roles))
            if stale:
                self.assertNotIn(OWNER, documents)
                self.assertEqual('missing', summary['owner_settlement'])
            else:
                self.assertEqual('included', summary['owner_settlement'])
                self.assertEqual(8760, len(handover.table(documents, OWNER)))
                self.assertEqual(roles['owner_settlement']['schedule_sha256'], sha256(documents[OWNER]).hexdigest())
                members = {item['relative']: item for item in _members(fixture.inventory, documents)}
                self.assertEqual(roles['owner_settlement']['schedule_sha256'], members[OWNER]['sha256'])
                with self.assertRaisesRegex(ValueError, 'Unexpected handover document'):
                    _members(fixture.inventory, {**documents, 'engineering/unknown.csv': b'unrequested'})
                self.assertNotIn('owner_grid_kwh', handover.table(documents, handover.HOURLY)[0])
                documents[OWNER] += b'changed'
                with self.assertRaises(ValueError):
                    verify_scope(fixture.inventory, summary, documents)
