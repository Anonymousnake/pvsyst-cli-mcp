import csv
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from zipfile import ZipFile

from pvsyst_auto.components.datasheet_extract import extract_datasheet_draft
from pvsyst_auto.workflows._design_facts_extract import _read_source
from pvsyst_auto.workflows._package_result import finish_delivery
from pvsyst_auto.workflows._physical_checks import record_inverter_check
from pvsyst_auto.workflows.attachments import read_attachment, supplier_pan_block
from tests.unit.core.test_components import PAN
from tests.unit.workflows import test_v098_handover as handover


SHEET = '''Manufacturer: Example
Model | Ray-400 | Ray-410
Pmax | 400 W | 410 W
Vmp | 40 V | 41 V
Imp | 10 A | 10 A
Voc | 48 V | 49 V
Isc | 11 A | 12 A
'''.encode('utf-8-sig')


class SupplierSettlementTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'UserData').mkdir()
        self.offer = self.root / 'UserData' / 'Offer.PAN'

    def test_supplier_columns_are_cited_from_the_original_not_a_component_filename(self):
        self.offer.write_bytes(SHEET)
        entry = {'id': 'offer', 'kind': 'datasheet', 'path': 'UserData/Offer.PAN'}
        path, raw = read_attachment(self.root, entry['path'])
        summary = {}
        block = supplier_pan_block(raw, entry, summary)
        self.assertEqual('supplier_text', summary['component_origin'])
        self.assertEqual(SHEET.decode('utf-8-sig'), block.text)
        draft = extract_datasheet_draft(component_type='PAN', datasheet_path=path, model='Ray-410')
        self.assertEqual(sha256(SHEET).hexdigest(), draft['source']['sha256'])
        self.assertEqual(1, draft['selected_model_column'])
        power = next(item for item in draft['declarations'] if item['field'] == 'PNom')
        self.assertEqual(410, power['value'])
        self.assertEqual(block.text.splitlines()[draft['metadata']['field_lines']['PNom'] - 1], power['excerpt'])
        self.assertFalse(draft['metadata']['pan_provenance']['manufacturer_evidence_fields'])
        for model in (None, 'Ray-41', 'Ray-411', '410 W'):
            rejected = extract_datasheet_draft(component_type='PAN', datasheet_path=path, model=model)
            self.assertEqual('ambiguous_model', rejected['status'])
            self.assertFalse(rejected['declarations'])

    def test_native_objects_and_invalid_bytes_never_fall_back_to_supplier_text(self):
        native = self.root / 'ComposPV' / 'PVmodules' / 'Actual.PAN'
        native.parent.mkdir(parents=True)
        native.write_bytes(PAN.encode())
        entry = {'id': 'module', 'kind': 'datasheet', 'path': 'ComposPV/PVmodules/Actual.PAN'}
        source, blocks = _read_source(self.root, entry, {'sources': []})
        self.assertEqual('pan', source.format)
        self.assertIn('module.file_name: Actual.PAN', blocks[0].text)
        for raw in (PAN.encode(), b'PVObject_=pvModule\n' + SHEET, b'pvModule;legacy', b'notes only', SHEET + b'\0'):
            self.offer.write_bytes(raw)
            with self.assertRaises(ValueError):
                extract_datasheet_draft(component_type='PAN', datasheet_path=self.offer)


class SettlementArchiveTests(handover.ArchiveFixture):
    def test_zip_binds_owner_ledger_periods_and_rules_only_for_reconciled_terms(self):
        store = SimpleNamespace(workspace=self.root)
        result = self.result(handover.annual(), 2023, False)
        terms = dict(source='Restricted clause', loss_basis='forward_linear', loss_fraction=0.01, service_kw=0.25)
        for case in ('absent', 'configured', 'stale'):
            spec = {} if case == 'absent' else {'owner_settlement': terms}
            if case == 'configured':
                result.update(spec)
                record_inverter_check(result, self.target, 2023)
            if case == 'stale':
                result['owner_settlement_check']['monthly']['1']['owner_grid_kwh'] = 0
            delivery = finish_delivery(store, dict(result), spec, case + '.zip', dry_run=False, verbose=True)['delivery']
            self.assertEqual('created', delivery['status'], delivery.get('issues'))
            with ZipFile(self.root / delivery['artifact']) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                scope = json.loads(archive.read(handover.SCOPE))
                members = {item['relative']: item['sha256'] for item in manifest['files']}
                ledgers = {path for path in archive.namelist() if 'owner_settlement' in path}
                self.assertIn('engineering/hourly_ac.csv', members)
                if case != 'configured':
                    self.assertFalse(ledgers)
                    self.assertEqual(None if case == 'absent' else 'missing', manifest['handover_scope'].get('owner_settlement'))
                    continue
                check = manifest['physical_checks']['owner_settlement_check']
                self.assertEqual('ROUND_HALF_EVEN', check['rounding']['mode'])
                self.assertFalse(check['native_settlement_verified'])
                self.assertNotIn(terms['source'], json.dumps(scope))
                self.assertEqual(members['Results/Run.csv'], check['csv_sha256'])
                tables = {}
                for role in ('owner_settlement', 'owner_settlement_monthly', 'owner_settlement_annual'):
                    path = f'engineering/{role}.csv'
                    data = archive.read(path)
                    self.assertEqual(sha256(data).hexdigest(), members[path])
                    self.assertEqual([{'relative': path, 'sha256': members[path]}], scope['roles'][role]['evidence'])
                    self.assertIn(f'{members[path]}  {path}\n', archive.read('SHA256SUMS').decode())
                    tables[role] = list(csv.DictReader(data.decode().splitlines()))
                hours, months, annual = tables.values()
                self.assertEqual((8760, 12, 1), (len(hours), len(months), len(annual)))
                self.assertEqual(Decimal('-0.25'), Decimal(hours[0]['owner_grid_kwh']))
                self.assertEqual(Decimal('-186'), Decimal(months[0]['owner_grid_kwh']))
                self.assertEqual(sum(Decimal(row['owner_grid_kwh']) for row in hours), Decimal(annual[0]['owner_grid_kwh']))
                self.assertEqual(check['annual']['owner_grid_kwh'], float(annual[0]['owner_grid_kwh']))
