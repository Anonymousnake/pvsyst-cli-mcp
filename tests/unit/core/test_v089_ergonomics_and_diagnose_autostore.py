"""Regressions at the CSV diagnosis, wiring, datasheet and as-built loss boundaries."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto._response_compact import native_receipt
from pvsyst_auto.api import context, results, simulation
from pvsyst_auto.engineering._loss_provenance import build_loss_provenance
from pvsyst_auto.engineering.diagnostics import DEFAULT_THRESHOLDS, diagnose_simulation_csv
from pvsyst_auto.engineering.wiring_search import solve_wiring
from pvsyst_auto.results import fingerprint
from tests.unit.components.test_v088_sourced_component_ergonomics import OND, bind, draft
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN
from tests.unit.weather.test_v097_station_integrity import station_format
from tests.unit.workflows.test_simulation import _setup_workspace


class RequestReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root, _, self.client, _ = _setup_workspace(self)
        for module in (context, simulation):
            client = patch.object(module, 'cli', return_value=self.client)
            client.start()
            self.addCleanup(client.stop)
        self.server = context.create_mcp_server()
        self.request = dict(project='Template.PRJ', variant='VC0', csv_name='fresh.csv')

    async def rejected(self, name, request):
        with self.assertRaises(ToolError) as caught:
            await self.server.call_tool(name, request)
        return json.loads(str(caught.exception))

    async def test_replay_collects_all_corrections_before_launch(self):
        request = dict(self.request, sfi_name='missing.SFI', time_step='1h', report_language='English',
                       pdf_name='out.pdf', allow_window_creation=False)
        with patch.object(self.client, 'command_help') as help_call, patch.object(simulation, '_run_simulation_sync') as run:
            result = await self.rejected('pvsyst_run_simulation', request)
            self.assertEqual(result, await self.rejected('pvsyst_run_simulation', dict(reversed(request.items()))))
            self.assertEqual([row['field'] for row in result['issues']], ['time_step', 'sfi_name', 'report_language', 'pdf_name'])
            mixed = await self.rejected('pvsyst_run_simulation', dict(request, log_level='bad'))
            self.assertEqual({item['field'] for item in mixed['issues']},
                             {'log_level', 'time_step', 'sfi_name', 'report_language', 'pdf_name'})
            self.assertIs(result['native_started'], False)
            self.assertIs(result['safe_to_correct'], True)
            run.assert_not_called()
            help_call.assert_not_called()
            self.client.license_info.assert_not_called()
            (self.root / 'Models/Study.SFI').write_text('viEOutInv\nviE_Grid\n')
            run.return_value = {'status': 'completed', 'csv': 'fresh.csv'}
            reply = await self.server.call_tool('pvsyst_run_simulation', dict(self.request, sfi_name='Study.SFI',
                                                                             time_step='subhour', report_language='en'))
            success = json.loads(reply.content[0].text)
            self.assertEqual(success['run_identity'], self.request)
            self.assertIs(success['native_started'], True)
            self.assertIs(success['safe_to_correct'], False)
            run.assert_called_once()

    async def test_pending_failed_and_uncertain_runs_are_never_retries(self):
        with patch('pvsyst_auto.workflows._sim_jobs.poll_sim_job') as poll:
            for status in ('queued', 'running', 'failed'):
                poll.return_value = {'job_id': 'job-1', 'job_status': status}
                reply = await self.server.call_tool('pvsyst_run_simulation', {'job_id': 'job-1'})
                result = json.loads(reply.content[0].text)
                self.assertIsNone(result['native_started'])
                self.assertFalse(result['safe_to_correct'])
                self.assertEqual(result['run_identity'], {'job_id': 'job-1'})
        rejected = await self.rejected('pvsyst_run_simulation', dict(self.request, start_date='2025-01-01'))
        self.assertTrue(rejected['safe_to_correct'])
        self.client.license_info.assert_not_called()
        with (patch.object(self.client, 'run_simulation', side_effect=ValueError(rejected['issues'][0]['message'])) as run,
              patch('pvsyst_auto.workflows.execution.check_run_weather')):
            result = await self.rejected('pvsyst_run_simulation', self.request)
            run.assert_called_once()
            self.assertEqual('uncertain', result['status'])
            self.assertIsNone(result['native_started'])
            self.assertFalse(result['safe_to_correct'])

    def test_explicit_uncertainty_or_stop_wins_over_preflight_label(self):
        for evidence in ({'native_started': None}, {'native_started': True}, {'safe_to_correct': False},
                         {'native_dispatched': True}, {'job_status': 'running'}):
            receipt = native_receipt({'project': {'nested': 'private'}}, dict(status='blocked', stage='preflight', **evidence))
            self.assertFalse(receipt['safe_to_correct'])
            self.assertIsNone(receipt['run_identity'])
            if 'native_started' in evidence:
                self.assertIs(receipt['native_started'], evidence['native_started'])

    async def test_revision_semantics_and_missing_fields_share_one_receipt(self):
        spec = dict(source_project='Base', source_variant='VC0', new_project='New', new_variant='vc0',
                    year=2200, nominal_dc_power_kw=-1, objective=' ', baseline_csv_name='base.csv', changes={'tilt': 2})
        with patch('pvsyst_auto.workflows.revision.run_engineering_task') as run:
            result = await self.rejected('pvsyst_run_engineering_task', {'spec': spec})
            self.assertEqual({row['field'] for row in result['issues']}, {
                'source_project', 'new_project', 'new_variant', 'year', 'nominal_dc_power_kw', 'objective',
                'baseline_csv_name', 'power_source'})
            self.assertTrue(result['safe_to_correct'])
            run.assert_not_called()
            spec.update(source_project='Base.PRJ', new_project='New.PRJ', new_variant='VC1', year=2025,
                        nominal_dc_power_kw=12, power_source='register', objective='Tilt study', compare_with_baseline=True)
            with patch('pvsyst_auto.api.engineering.cli'), patch('pvsyst_auto.api.engineering.variant_store'):
                for state, stage, safe in [('blocked', 'preflight', True), ('failed', 'simulation', False),
                                           ('failed', 'preflight', False), ('running', 'simulation', False)]:
                    run.return_value = {'stage': stage, 'status': state, 'issues': ['check inputs']}
                    reply = await self.server.call_tool('pvsyst_run_engineering_task', {'spec': spec, 'dry_run': False})
                    receipt = json.loads(reply.content[0].text)
                    self.assertIs(receipt['safe_to_correct'], safe)
                    self.assertEqual(receipt['run_identity']['new_variant'], 'VC1')

    async def test_station_conflicts_do_not_hide_design_and_wiring_errors(self):
        weather = dict(mode='csv', source_format=station_format().model_dump(), latitude=0, longitude=1,
                       altitude=2, time_basis='local_standard_interval_start')
        wiring = dict(mode='resistance', by_subarray=[dict(label='West', equivalent_mohm=1.2345)])
        spec = dict(new_project='bare', weather=weather, wiring={}, auto_sizing={'slot_policy': 'locked'},
                    losses={'dc_wiring': wiring})
        with patch.object(simulation, '_simulate_design_sync') as planner:
            result = await self.rejected('pvsyst_simulate_design', {'spec': spec})
            fields = {item['field'] for item in result['issues']}
            self.assertTrue({'new_project', 'weather.latitude', 'weather.longitude', 'weather.altitude',
                             'wiring.mppt_max_operating_current_a', 'wiring.mppt_max_short_circuit_current_a',
                             'wiring.rating_reference', 'auto_sizing.slot_policy', 'losses.dc_wiring'} <= fields)
            self.assertIn('three decimal places', str(result['issues']))
            planner.assert_not_called()


class CsvDiagnosisTests(unittest.TestCase):
    def setUp(self):
        root, _, _, self.store = _setup_workspace(self)
        self.csv = root / "Results/Plant.csv"
        self.csv.write_text("Project;Plant.PRJ\nSimulation variant;Plant.VC1\nWeather data;weather.MET\n"
                            "Simulation:;Hourly values\ndate;E_Grid\n;kW\n"
                            "01/01/25 00:00;0\n01/01/25 01:00;0\n")
        self.path = patch.object(results, "result_path", return_value=self.csv)
        self.path.start()
        self.addCleanup(self.path.stop)

    def test_csv_only_discovers_companion_without_variant_diagnostics(self):
        manifest = self.csv.with_suffix(".json")
        manifest.write_text(json.dumps({
            "request": {"new_project": "Plant.PRJ", "variant": "VC1", "met_name": "weather.MET"},
            "status": "completed", "artifacts": {"csv": self.csv.name},
            "output_guards": {"csv": fingerprint(self.csv)},
        }))
        threshold = next(iter(DEFAULT_THRESHOLDS))
        with (patch.object(results, "variant_store", return_value=self.store) as store,
              patch.object(results, "diagnose_simulation_csv", wraps=diagnose_simulation_csv) as diag):
            gate = results.pvsyst_diagnose_results(self.csv.name, thresholds={
                threshold: DEFAULT_THRESHOLDS[threshold]})["verification_gate"]
        store.assert_called_once_with()
        self.assertEqual(diag.call_count, 2)
        self.assertTrue(all(c.kwargs["store"] is None for c in diag.call_args_list))
        self.assertTrue(gate["auto_discovered_manifest"])
        self.assertEqual(gate["manifest_name"], manifest.name)
        self.assertEqual(gate["bound_inputs"]["weather_source"], "existing_met")
        self.assertNotEqual(gate["traffic_light"], "green")

    def test_missing_optional_store_is_not_required_but_explicit_requests_are(self):
        for error in (ValueError, FileNotFoundError, RuntimeError):
            with self.subTest(error=error), patch.object(results, "variant_store", side_effect=error("no workspace")):
                gate = results.pvsyst_diagnose_results(self.csv.name)["verification_gate"]
                self.assertIsNone(gate["bound_inputs"])
                for kwargs in ({"project": "Plant.PRJ", "variant": "VC1"},
                               {"provenance": {"run_manifest_name": "Plant.json"}}):
                    with self.assertRaisesRegex(error, "no workspace"):
                        results.pvsyst_diagnose_results(self.csv.name, **kwargs)
        with patch.object(results, "variant_store", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                results.pvsyst_diagnose_results(self.csv.name)


class WiringTests(unittest.TestCase):
    def setUp(self):
        self.ws, _, _, self.store = _setup_workspace(self)
        self.ond = self.ws / "ComposPV/Inverters/Central.OND"
        self.ond_text = (UTILITY_OND.replace("NbMPPT=2", "NbMPPT=1\n  NbInputs=12")
                         .replace("PNomConv=50", "PNomConv=260\n    IDCMax=2000")
                         .replace("PMaxOUT=50", "PMaxOUT=260"))
        self.ond.write_text(self.ond_text)
        (self.ws / "ComposPV/PVmodules/Mod.PAN").write_text(UTILITY_PAN.replace("PNom=440", "PNom=235"))

    def solve(self, *, strings=96, **kwargs):
        wiring = dict(purpose="as_built", modules_per_string=12, string_count=strings,
                      module_count=strings * 12, inverter_count=1, **kwargs)
        return solve_wiring(self.store, pan_name="Mod.PAN", ond_name="Central.OND",
                            target_dc_kw=None, wiring=wiring)

    def test_connector_hint_is_additive_and_actionable(self):
        bad = self.solve()
        self.assertEqual(bad["status"], "blocked")
        self.assertIn("No connection meets all declared constraints", bad["issues"][0]["message"])
        self.assertGreater(bad["search"]["rejections_by_group"]["dc_ac_ratio"], 0)
        hint = bad["search"]["connector_cap_hint"]
        for token in ("NbInputs=12", "per MPPT at 12", "wiring.combiner_boxes", "external"):
            self.assertIn(token, hint)
        self.assertIn(hint, [issue["message"] for issue in bad["issues"]])
        good = self.solve(combiner_boxes=12)
        self.assertEqual(good["status"], "ready", good["issues"])
        self.assertEqual(good["recommended"]["string_count"], 96)
        self.assertNotIn("connector_cap_hint", good["search"])

    def test_no_false_hint_for_current_limit_or_feasible_direct_wiring(self):
        self.ond.write_text(self.ond_text.replace("IDCMax=2000", "IDCMax=60"))
        current = self.solve()
        self.assertEqual(current["status"], "blocked")
        self.assertNotIn("connector_cap_hint", current["search"])
        self.ond.write_text(self.ond_text.replace("NbInputs=12", "NbInputs=98"))
        direct = self.solve()
        self.assertEqual(direct["status"], "ready", direct["issues"])
        self.assertNotIn("connector_cap_hint", direct["search"])


class DatasheetTests(unittest.TestCase):
    def test_parenthetical_aliases_are_label_scoped_and_keep_literal_evidence(self):
        for power, voltage in (("Nominal AC Power (Pnom AC):", "Maximum DC Voltage (VabsMax):"),
                               ("Rated AC Output Power (PNom):", "Max DC Input Voltage (VAbsMax):"),
                               ("Rated AC Output Power (PNom) =", "Max DC Input Voltage (VAbsMax) =")):
            parsed = draft("OND", OND.replace("Rated AC power:", power).replace("Maximum DC input voltage:", voltage))
            self.assertEqual(parsed["status"], "ready", parsed)
            decls = {d["field"]: d for d in parsed["declarations"]}
            for field, row, raw, unit in (("PNomConv", power, "260", "kW"), ("VAbsMax", voltage, "600", "V")):
                d = decls[field]
                self.assertEqual((d["excerpt"], d["source_value_text"], d["source_unit_text"]),
                                 (f"{row} {raw} {unit}", raw, unit))
        for line in ("Unrelated (PNom): 260 kW", "Rated AC Power (PNom): Model PVP260kW",
                     "Rated AC Power (PNom): nominal at 25 C / 260 kW",
                     "Rated AC Power (PNom): 260 kVA", "Rated AC Power (260 kW):",
                     "Rated AC Power (" + "a" * 31 + "): 260 kW"):
            parsed = draft("OND", OND.replace("Rated AC power: 260 kW", line))
            self.assertIn("PNomConv", parsed["missing_required_fields"], line)

    def test_count_accepts_only_verbatim_descriptors_with_count_nouns(self):
        for token in ("combiner inputs", "dc inputs", "string inputs", "pv inputs", "independent mppt",
                      "central mppt", "series cells", "bypass diodes", "external combiner inputs",
                      "single-phase bypass diodes"):
            self.assertFalse(bind("4 " + token, "4", token)["issues"], token)
        for token in ("V", "kW", "V inputs", "AC kW inputs", "mW inputs", "mm cells", "cm cells",
                      "m inputs", "kg inputs", "c inputs", "hz inputs", "% inputs", "pct inputs",
                      "kW-rated inputs", "a b c inputs", "99 inputs", "combiner"):
            self.assertTrue(bind("4 " + token, "4", token)["issues"], token)
        self.assertTrue(bind("4 PV combiner inputs", "4", "combiner inputs")["issues"])
        self.assertTrue(bind("4 combiner inputs", "4", "combiner inputs", unit="V")["issues"])


class LossAdvisoryTests(unittest.TestCase):
    def test_as_built_low_pr_does_not_mask_omitted_losses(self):
        def advice(purpose, pr, **spec):
            return build_loss_provenance(spec, purpose, metrics={"pr_percent": pr})["conservative_pr_advisory"]
        for spec in ({}, {"lid": 0}):
            low = advice("as_built", 73.8, **spec)
            self.assertIn("73.8%", low)
            self.assertIn("Confirm actual site losses", low)
            self.assertIn("meter", low)
            self.assertNotIn("5–10%", low)
            self.assertEqual("lid" in low, "lid" not in spec)
        self.assertIsNone(advice("as_built", 73.8, lid=0, soiling=0))
        self.assertIsNone(advice("new_design", 73.8))
        for purpose in ("as_built", "new_design"):
            self.assertIn("5–10%", advice(purpose, 81, lid=0, soiling=0))
