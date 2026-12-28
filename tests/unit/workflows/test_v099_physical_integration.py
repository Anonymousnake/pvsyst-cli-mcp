import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from pvsyst_auto.workflows._design_weather import prepare_design_weather
from pvsyst_auto.workflows._package_result import compact_execution
from pvsyst_auto.workflows._physical_checks import observe_design, preflight_physical, record_inverter_check
from pvsyst_auto.workflows.design import simulate_design
from pvsyst_auto.workflows.house import run_house_task
from tests.unit.workflows.test_v099_power import LIMIT, export


SECTION = {'source': 'Fixed rack schedule A', 'unit': 'm', 'low_edge': 0.3, 'slope_length': 2.0,
           'max_high_edge': 1.0, 'pitch': 5, 'min_clearance': 2, 'tilt_deg': 18}


class PhysicalIntegrationTests(unittest.TestCase):
    def test_wind_preflight_shows_only_supported_wiring_and_no_thermal_claim(self):
        from pvsyst_auto.api.schemas_network import ProjectNetwork
        for house in (False, True):
            result = {'issues': []}
            self.assertFalse(preflight_physical({'losses': {'UFactor': 25, 'wind_factor': 1}}, result, house=house))
            self.assertEqual(result['wind_thermal_check']['status'], 'unverified')
            self.assertIn('spec.subarrays', result['issues'][0]['message'])
            self.assertEqual('network_example' in result, not house)
            if not house:
                network = ProjectNetwork.model_validate(result['network_example'])
                self.assertEqual(network.zones[0].strings[0].inverter_id, network.inverters[0].id)

    def test_both_design_flows_refuse_height_before_opening_project(self):
        from contextlib import nullcontext
        store = Mock(lock=nullcontext())
        cli = Mock()
        design = simulate_design(cli, store, spec={'roof_section': SECTION, 'tilt': 25}, dry_run=False)
        house = run_house_task(store, None, cli, request={'roof_section': SECTION, 'auto_layout': {'tilt_deg': 25}},
                               dry_run=False, confirm=True)
        for result in (design, house):
            self.assertEqual('blocked', result['status'])
            self.assertEqual('blocked', result['roof_section_check']['status'])
            self.assertTrue(result['construction_withheld'])
        cli.run_simulation.assert_not_called()
        store.inspect_parameters.assert_not_called()

    def test_native_tilt_must_match_even_if_both_values_fit(self):
        store = Mock()
        store.inspect_parameters.return_value = {'orientations': [{'values': {'FieldType': 'FixedPlane', 'FieldTilt': '16'}}]}
        spec = {'new_project': 'Roof.PRJ', 'year': 2025, 'tilt': 18, 'roof_section': SECTION}
        record = {'issues': [], 'status': 'completed'}
        self.assertTrue(preflight_physical(spec, record))
        observe_design(spec, record, store, {'working_variant': 'VC1'})
        self.assertEqual('needs_review', record['status'])
        self.assertFalse(record['roof_section_check']['readback_verified'])
        self.assertTrue(compact_execution(record)['recommendation_withheld'])

    def test_hourly_check_binds_to_original_bytes_and_is_repeated_on_load(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.csv'
            raw = export(readings={22: '8.0001'}).encode('utf8')
            path.write_bytes(raw)
            spec = {'year': 2025, 'new_project': 'One.PRJ', 'inverter_limit': LIMIT}
            record = {'status': 'completed'}
            observe_design(spec, record, None, {'artifacts': {'csv': str(path)}})
            check = compact_execution(record)['inverter_output_check']
            self.assertEqual('exceeded', check['status'])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), check['csv_sha256'])
            self.assertEqual('8.0001', check['exceedances'][0]['raw_value'])
            self.assertEqual('needs_review', record['status'])
            self.assertTrue(record['quotation_withheld'])
            record_inverter_check(record, path, 2025, loading=True)
            with self.assertRaises(ValueError):
                record_inverter_check({**record, 'status': 'completed'}, path, 2025, loading=True)
            path.write_bytes(export(readings={22: '7.9999'}).encode('utf8'))
            with self.assertRaises(ValueError):
                record_inverter_check(record, path, 2025, loading=True)
            new_record = {'inverter_limit': LIMIT}
            record_inverter_check(new_record, path, 2025)
            self.assertEqual('within_limit', new_record['inverter_output_check']['status'])
