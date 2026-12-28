import csv
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto.api.schemas_limits import OwnerSettlement
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows._native_revision import _members
from pvsyst_auto.workflows._handover_scope import verify_scope
from pvsyst_auto.workflows._owner_settlement import audit_settlement, settlement_schedule
from pvsyst_auto.workflows._package_result import compact_execution, finish_delivery
from pvsyst_auto.workflows._physical_checks import observe_design, preflight_physical, record_inverter_check
from tests.unit.workflows import test_v098_handover as delivery
from tests.unit.workflows import test_v098_revision as revision
from tests.unit.workflows import test_v099_handover as handover
from tests.unit.workflows import test_v099_power as power


TERMS = {'source': 'Private clause B', 'loss_basis': 'forward_linear', 'loss_fraction': 0.01, 'service_kw': 0.25}
OWNER = 'engineering/owner_settlement.csv'


def tariff(year=2025):
    return dict(account='AC-53', year=year, currency='EUR',
                months=[dict(month=month, rate_per_kwh='0.1234567') for month in range(1, 13)])


class SettlementTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'year.csv'

    def test_signed_imports_service_and_three_hourly_laws_without_clipping(self):
        raw = power.export(readings={0: '-4', 1: '12'}).encode()
        self.path.write_bytes(raw)
        for basis, loss in [('forward_linear', 0.12), ('forward_squared', 0.144), ('signed_squared', 0.16)]:
            terms = dict(TERMS, loss_basis=basis, reference_kw=10, tariff=tariff())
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
            credit = (Decimal(8 - 2190) - Decimal(str(loss))) * Decimal('0.1234567')
            self.assertEqual(credit.quantize(Decimal('0.01')), Decimal(check['annual']['credit']))
            self.assertAlmostEqual(90 * 8760, check['annual']['native_grid_kwh'])
            self.assertAlmostEqual(8 - loss - 186, check['monthly']['1']['owner_grid_kwh'])
            self.assertEqual(raw, self.path.read_bytes())
            record_inverter_check(result, self.path, 2025, loading=True)
            result['owner_settlement']['service_kw'] = 0
            with self.assertRaises(ValueError):
                record_inverter_check(result, self.path, 2025, loading=True)

    def test_structured_periods_and_progressive_tiers_use_signed_hourly_energy(self):
        prices = tariff()
        prices['months'][0] = dict(month=1, periods=[dict(start_hour=0, end_hour=8, rate_per_kwh='0.1'),
                                                    dict(start_hour=8, end_hour=24, rate_per_kwh='0.2')])
        prices['months'][1] = dict(month=2, tiers=[dict(up_to_kwh=3, rate_per_kwh='0.1'), dict(rate_per_kwh='0.3')])
        terms = OwnerSettlement(**dict(TERMS, service_kw=0, loss_fraction=0), tariff=prices).model_dump(exclude_none=True)
        sample = ('timestamp,EOutInv_kWh,E_Grid_kWh\n2025-01-01 07:00:00,-1,0\n2025-01-01 08:00:00,1,0\n'
                  '2025-02-01 00:00:00,2,0\n2025-02-01 01:00:00,-1,0\n2025-02-01 02:00:00,4,0\n')
        data, check = settlement_schedule(sample.encode(), dict(year=2025, rows=5, source_sha256='a' * 64), terms)
        hours = list(csv.DictReader(data.decode().splitlines()))
        self.assertEqual([Decimal(value) for value in ('-0.1', '0.2', '0.2', '-0.1', '1')],
                         [Decimal(row['credit_unrounded']) for row in hours])
        self.assertEqual('1.10', check['monthly']['2']['credit'])
        self.assertEqual('1.20', check['annual']['credit'])
        for bad in (prices['months'][:-1], [prices['months'][0]] * 12,
                    [dict(month=1, rate_per_kwh=True), *prices['months'][1:]],
                    [dict(month=1, rate_per_kwh='NaN'), *prices['months'][1:]],
                    [dict(month=1, periods=prices['months'][0]['periods'][:1]), *prices['months'][1:]],
                    [dict(month=1, tiers=[dict(up_to_kwh=1, rate_per_kwh=1)]), *prices['months'][1:]]):
            with self.assertRaises(ValueError):
                OwnerSettlement(**TERMS, tariff=dict(prices, months=bad))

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


class NativeSettlementTests(power.NativeLimitFixture):
    def test_saved_bank_rechecked_and_weaker_requested_limit_cannot_hide_violation(self):
        self.build()
        store = VariantStore(self.root, self.components)
        path = self.root / 'Results/year.csv'
        path.write_bytes(power.export(readings={2: '18.001'}).encode())
        context = dict(store=store, project='Panel.PRJ', variant='VC0')
        for limit in (None, {'max_active_kw': 19, 'source': 'Another declaration'}):
            result = {'status': 'completed'}
            record_inverter_check(result, path, 2025, limit=limit, **context)
            self.assertEqual(18, result['native_inverter_envelope']['max_active_kw'])
            self.assertEqual('exceeded', result['inverter_output_check']['status'])
            self.assertEqual('18.001', result['inverter_output_check']['exceedances'][0]['raw_value'])
            self.assertEqual(limit, result.get('inverter_limit'))
            record_inverter_check(result, path, 2025, loading=True, **context)
        self.sidecar.unlink()
        with self.assertRaises(ValueError):
            record_inverter_check(result, path, 2025, loading=True, **context)


class SettlementHandoverTests(handover.HandoverFixture):
    def test_handover_recomputes_separate_schedule_and_rejects_stale_claims(self):
        data = handover.annual()
        self.bind(data)
        self.result.update(native_consumption_verified=True, owner_settlement=TERMS.copy())
        record_inverter_check(self.result, self.source, 2025, limit=power.LIMIT)
        summary, documents, roles = self.export()
        verify_scope(self.inventory, summary, documents)
        self.assertTrue(summary['recommendation_withheld'])
        self.assertNotIn(TERMS['source'], json.dumps(roles))
        self.assertEqual('included', summary['owner_settlement'])
        self.assertEqual(8760, len(handover.table(documents, OWNER)))
        checksum = roles['owner_settlement']['schedule_sha256']
        self.assertEqual(checksum, sha256(documents[OWNER]).hexdigest())
        members = {item['relative']: item for item in _members(self.inventory, documents)}
        self.assertEqual(checksum, members[OWNER]['sha256'])
        with self.assertRaisesRegex(ValueError, 'Unexpected handover document'):
            _members(self.inventory, {**documents, 'engineering/unknown.csv': b'unrequested'})
        self.assertNotIn('owner_grid_kwh', handover.table(documents, handover.HOURLY)[0])
        with self.assertRaises(ValueError):
            verify_scope(self.inventory, summary, {**documents, OWNER: documents[OWNER] + b'changed'})

        self.reset_inventory(data)
        self.result['owner_settlement_check']['annual']['owner_grid_kwh'] = 0
        summary, documents, roles = self.export()
        verify_scope(self.inventory, summary, documents)
        self.assertTrue(summary['recommendation_withheld'])
        self.assertNotIn(TERMS['source'], json.dumps(roles))
        self.assertNotIn(OWNER, documents)
        self.assertEqual('missing', summary['owner_settlement'])


class ContractArchiveTests(delivery.ArchiveFixture):
    def setUp(self):
        super().setUp()
        self.run = self.result(delivery.annual(), 2023, False)
        self.run['owner_settlement'] = dict(TERMS, source='Invoice.txt and Bands.csv')
        record_inverter_check(self.run, self.target, 2023)
        self.invoice = self.root / 'UserData/Invoice.txt'
        self.invoice.parent.mkdir(exist_ok=True)
        self.invoice.write_text('Account AC-53, 2023-01-01\nCurrency: EUR\nSettlement boundary: EOutInv only\n'
                                'Loss basis: forward_linear\nService: 0.25 kW 24/7\n', encoding='utf-8')
        self.bands = self.invoice.with_name('Bands.csv')
        self.rates = 'account,year,month,rate_EUR_per_kWh\n' + ''.join(f'AC-53,2023,{month},0.1234567\n' for month in range(1, 13))
        self.bands.write_text(self.rates, encoding='utf-8')
        self.sources = [{'id': path.stem, 'path': 'UserData/' + path.name} for path in (self.invoice, self.bands)]

    def export(self, sources, prices=None):
        terms = dict(self.run['owner_settlement'])
        if prices is not None:
            terms['tariff'] = prices
        spec = {'owner_settlement': terms, 'design_sources': {'sources': sources}}
        return finish_delivery(SimpleNamespace(workspace=self.root), dict(self.run), spec, 'Owner.zip',
                               dry_run=False, verbose=False)['delivery']

    def test_document_pricing_is_inside_the_checked_zip_and_summed_before_cents(self):
        self.run['owner_settlement']['source'] = 'UserData/Invoice.txt and UserData/Bands.csv'
        record_inverter_check(self.run, self.target, 2023)
        self.bands.write_text('site_id;month;price_per_kWh;loss_fraction;service_kW\n' + ''.join(
            f'AC;{month};0.1234567;0.01;0.25\n' for month in range(1, 13)), encoding='utf-8')
        result = self.export([])
        self.assertEqual('created', result['status'], result['issues'])
        self.assertTrue(result['contractual_complete'])
        self.assertEqual(('EUR', 'flat'), (result['currency'], result['tariff_basis']))
        self.assertEqual({path.name: sha256(path.read_bytes()).hexdigest() for path in (self.invoice, self.bands)},
                         result['tariff_source_sha256'])
        with ZipFile(self.root / result['artifact']) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['priced_artifacts'], result['priced_artifacts'])
            self.assertNotIn('Invoice.txt', archive.namelist())
            sums = archive.read('SHA256SUMS').decode()
            tables = {}
            for item in manifest['priced_artifacts']:
                data = archive.read(item['relative'])
                self.assertEqual(sha256(data).hexdigest(), item['sha256'])
                self.assertIn(f"{item['sha256']}  {item['relative']}\n", sums)
                tables[item['role']] = list(csv.DictReader(data.decode().splitlines()))
        hours, months, annual = tables['owner_settlement'], tables['owner_settlement_monthly'], tables['owner_settlement_annual'][0]
        self.assertEqual((8760, 12), (len(hours), len(months)))
        self.assertLess(Decimal(hours[0]['credit_unrounded']), 0)
        for row in hours:
            self.assertEqual(Decimal(row['owner_grid_kwh']) * Decimal(row['rate_per_kwh']), Decimal(row['credit_unrounded']))
        for period in [*months, annual]:
            rows = [row for row in hours if row['timestamp'].startswith(period['period'])]
            energy = sum(Decimal(row['owner_grid_kwh']) for row in rows)
            self.assertLessEqual(abs(energy - Decimal(period['owner_grid_kwh'])), Decimal('0.000001'))
            self.assertEqual((energy * Decimal('0.1234567')).quantize(Decimal('0.01')), Decimal(period['credit']))
        self.assertNotEqual(sum(Decimal(row['credit']) for row in months), Decimal(annual['credit']))

    def test_incomplete_conflicting_or_unverifiable_pricing_never_publishes_energy_only(self):
        with patch('pvsyst_auto.workflows._handover_scope.handover_settlement', return_value=None):
            self.assertEqual('blocked', self.export(self.sources)['status'])
        self.sources[1]['id'] = 'rates-2023'
        self.run['design_facts'] = {'sources': [{'id': 'rates-2023', 'sha256': '0' * 64}]}
        self.assertEqual('blocked', self.export(self.sources)['status'])
        del self.run['design_facts']
        for sources, prices in (([], None), (self.sources[:1], None), (self.sources, tariff(2025)),
                                ([dict(self.sources[0], sha256='0' * 64), self.sources[1]], None),
                                (self.sources, dict(tariff(2023), currency='USD'))):
            self.assertEqual('blocked', self.export(sources, prices)['status'])
        original = self.invoice.read_text(encoding='utf-8')
        for extra in ('Rate: 0.10 EUR/kWh', 'Loss basis: unapproved', 'Service: 1.5 kW', 'Settlement boundary: E_Grid only'):
            self.invoice.write_text(original + extra, encoding='utf-8')
            self.assertEqual('blocked', self.export(self.sources)['status'])
        self.invoice.write_text(original, encoding='utf-8')
        for change in (self.rates.replace(',12,', ',11,'), self.rates.replace('AC-53', 'AC-54'),
                       self.rates.replace('0.1234567', '0.25'), self.rates.replace('0.1234567', ''),
                       self.rates.replace('EUR_per_kWh', 'EUR_per_MWh')):
            self.bands.write_text(change, encoding='utf-8')
            self.assertEqual('blocked', self.export(self.sources, tariff(2023))['status'])
        self.run['owner_settlement_check']['annual']['owner_grid_kwh'] = 0
        self.assertEqual('blocked', self.export([], tariff(2023))['status'])
        self.assertFalse((self.root / 'Results/Owner.zip').exists())


class RevisionPricingTests(unittest.TestCase):
    def test_export_prices_verified_revision_in_native_and_replay_archives(self):
        fixture = revision.NativeRevisionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        for path in (fixture.target, fixture.other, fixture.met):
            path.write_bytes(path.read_bytes().replace(fixture.source.encode(), b'sensor.csv'))
        fixture.run['owner_settlement'] = TERMS.copy()
        record_inverter_check(fixture.run, fixture.csv, 2024)
        fixture._rebind_models()
        saved = fixture.manifest.read_bytes()
        with patch('pvsyst_auto.workflows._handover_scope.handover_settlement', return_value=None):
            fixture._blocked(tariff=tariff(2024), dry_run=False)
        receipts = []
        for native, name in ((True, 'manifest.json'), (False, 'replay.json')):
            options = dict(tariff=tariff(2024), native_handover=native, output_name=name + '.zip')
            preview = fixture._export(**options)
            result = fixture._export(**options, dry_run=False)
            self.assertEqual('created' if native else 'exported', result['status'], result['issues'])
            self.assertTrue(result['contractual_complete'])
            self.assertEqual(preview['priced_artifacts'], result['priced_artifacts'])
            receipts.append(result['priced_artifacts'])
            with ZipFile(fixture.root / 'Results' / options['output_name']) as archive:
                manifest = json.loads(archive.read(name))
                self.assertEqual(result['priced_artifacts'], manifest['priced_artifacts'])
                self.assertEqual(3, len(manifest['priced_artifacts']))
                for item in manifest['priced_artifacts']:
                    self.assertEqual(item['sha256'], sha256(archive.read(item['relative'])).hexdigest())
                    if not native:
                        self.assertEqual(item['sha256'], manifest['attachment_sha256'][item['relative']])
        self.assertEqual(*receipts)
        self.assertEqual(saved, fixture.manifest.read_bytes())
