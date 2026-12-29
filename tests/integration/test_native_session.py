from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.native.cli import NativeBackend
from pvsyst_auto.native.materialize import materialization_digest
from pvsyst_auto.native.outputs import emit_sfi
from pvsyst_auto.native.readback import observe
from pvsyst_auto.native.receipt import UncertainLaunch, replay_inputs
from pvsyst_auto.native.session import NativeWorkspaceSession, compile_native_plan
from pvsyst_auto.native.windows import run_contained


SITE = b"PVObject_SitePrj=pvSite\nSite=field\nTimeZone=0.0\nEnd of PVObject pvSite\n"
VARIANT = b"""PVObject_=pvVCalcul
Version=8.1.7
PVObject_SiteSimul=pvSite
Site=field
TimeZone=0.0
End of PVObject pvSite
PVObject_MeteoSimul=pvMeteo
NomF=Weather.MET
PVObject_Site=pvSite
NomF=Place.SIT
Site=field
TimeZone=0.0
End of PVObject pvSite
End of PVObject pvMeteo
PVObject_=pvOrient
NoOrient=1
FieldType=FixedPlane
FieldTilt=15
FieldAzim=0
End of TOrientGroup
PVObject_PVMainArray=pvMainArray
PVObject_SystemCircuit=pvCircuit
BaseNode=Start
InjectionPointNode Start;
NElements=1
Children=Start
InverterNode Start;
NElements=1
SubArrayId=1
Children=Start
MPPTNode Start;
NElements=2
SubArrayId=1
Children=Start
StringNode Start;
NElements=1
SubArrayId=1
StringNode End;
Children=End
MPPTNode End;
Children=End
InverterNode End;
Children=End
InjectionPointNode End;
BaseNode=End
End of PVObject pvCircuit
SubArrays=Start
PVObject_=pvSubArray
SubArrayId=1
PVModule=Module.PAN
GInverter=Device.OND
NModSerie=10
NStringCh=2
NStrOrient1=2
NoOrientation=1
NInverter=1
NInvMPPT=2
RSCablagePC=1.50
PMismMPP=0.75
End of PVObject pvSubArray
EndTags
End of PVObject pvMainArray
PVObject_System=pvSystem
Flags=$00
End of PVObject pvSystem
End of PVObject pvVCalcul
"""
FAKE_PROCESS = """
import os
import sys
import time

mode, command, *options = sys.argv[1:]
args = dict(option.split(':', 1) for option in options)
assert command == 'run-simulation'
assert os.path.samefile(args['-w'], os.getcwd())
assert args['-p'] == 'Case.PRJ' and args['-v'] == 'VC0'
assert os.path.isfile(args['-imf']) and args['-ts'] == 'hour'
with open(args['-isf'], 'rb') as variables:
    assert variables.read().count(b'viWindVel') == 1
if mode == 'error':
    sys.exit(7)
if mode == 'timeout':
    time.sleep(30)
text = 'date;E_Grid;WindVel;EArray;IL_Imax\\n;kWh;m/s;kWh;kWh\\n01/01/25 00:00;1;2;2;0\\n'
if mode == 'bad_wind':
    text = text.replace('m/s', 'km/h')
if mode == 'missing_wind':
    text = text.replace('WindVel', 'EGrdLim')
if mode == 'tamper':
    with open('Projects/Case.VC0', 'r+b') as variant:
        data = variant.read()
        variant.seek(0)
        variant.write(data.replace(b'NModSerie=10', b'NModSerie=11'))
if mode != 'no_output':
    with open(args['-ocf'], 'xb') as stream:
        stream.write(text.encode('ascii'))
"""


def digest(data):
    return sha256(data).hexdigest()


def example_model(inputs):
    rows = (("site", "site", "field", "project", "scope"), ("size", "total_quantity", 20, "project", "scope"),
            ("panel", "equipment", "panel", "module", "panel"), ("unit", "equipment", "unit", "inverter", "unit"),
            ("layout", "geometry", "survey", "plane", "east"),
            ("approval", "authorization", "design", "project", "scope"))
    facts = tuple(domain.CandidateFact(
        key, "sheet:" + key, "survey", "rev", field, str(raw), raw, domain.FIELD_SPECS[field].unit, field,
        "approved" if key == "approval" else "declared", subject, scope,
    ) for key, field, raw, scope, subject in rows)
    clear = domain.HoldSet(())
    ledger = domain.EvidenceLedger((domain.Source("survey", "rev", "a" * 64, "b" * 64),), facts, "design", "scope",
                                   ("approval",), tuple(item.fact_id for item in facts), (), (), (), (),
                                   ("survey",), clear)
    strings = tuple(domain.StringAssignment(f"feed-{mppt}", "east", "panel", 10, "box", mppt) for mppt in (1, 2))
    spec = domain.ProjectSpec(
        ledger, "fixed_ground", domain.PhysicalIntent("field", "site", digest(inputs["Weather.MET"]), 20, "size", True),
        (domain.Plane("east", 15, 0, 20, "layout"),),
        (domain.Equipment("module", "panel", digest(inputs["Module.PAN"]), "panel"),
         domain.Equipment("inverter", "unit", digest(inputs["Device.OND"]), "unit")),
        domain.ProposedWiring(domain.Topology("array", strings), ("approval",), None), None, clear,
    )
    return domain.ModelPlan(spec, (domain.Inverter("box", "unit", 2),),
                            (domain.Loss("dc_wiring", 0.015), domain.Loss("mismatch", 0.0075)),
                            ("E_Grid", "WindVel", "IL_Imax"),
                            (domain.Finding("pass", "layout", ("layout",), "fits"),), clear)


def compile_example(inputs):
    model = example_model(inputs)
    output = domain.OutputContract(model.spec.intent.weather_sha256, ("E_Grid", "WindVel", "EArray", "IL_Imax"),
                                   "gregorian", 1735689600, 3600, 1, True)
    roles = {"VC0": "variant", "SHD": "scene", "HOR": "transitive", "TXT": "transitive"}
    assets = {**inputs, "Export.SFI": emit_sfi(output)}
    dependencies = []
    for name, data in assets.items():
        suffix = name.split(".")[-1]
        dependencies.append(domain.Dependency(roles.get(suffix, suffix), name, digest(data), suffix != "TXT"))
    bound = tuple(dependencies)
    return compile_native_plan(model, dependencies=bound, materialization_sha256=materialization_digest(bound),
                               runtime=domain.Runtime("c" * 64, 1), output=output)


class FakeTransport:
    def __init__(self, profile):
        self.profile = profile
        self.mode = "success"
        self.calls = []
        self.entered = Event()
        self.release = Event()
        self.release.set()

    def validate(self, runtime):
        if runtime.build_sha256 != "c" * 64:
            raise ValueError("wrong build")

    def dispatch(self, simulation, resumed):
        self.calls.append(simulation)
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError("fake gate")
        self.profile.write_bytes(f"[System]\nDataPath={simulation.workspace}\n".encode())
        if self.mode == "pre":
            raise ValueError("creation failed")
        if self.mode == "pre_timeout":
            raise TimeoutError("before process creation")
        if self.mode == "unknown":
            raise UncertainLaunch("process state unknown")
        if self.mode == "interrupted":
            resumed()
            raise KeyboardInterrupt()
        if self.mode == "silent":
            return
        args = [sys.executable, "-B", "-I", "-S", "-c", FAKE_PROCESS, self.mode, *simulation.arguments()]
        with subprocess.Popen(args, cwd=simulation.workspace, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            resumed()
            try:
                process.wait(timeout=0.2 if self.mode == "timeout" else 5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise TimeoutError("process timeout") from None
            if process.returncode:
                raise ValueError("process error")


class NativeSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = self.root / "profile" / "PVsystCLI.ini"
        self.profile.parent.mkdir()
        self.original = b"[System]\nDataPath=previous\n"
        self.profile.write_bytes(self.original)
        self.transport = FakeTransport(self.profile)
        self.inputs = {
            "Case.PRJ": b"PVObject_=pvProject\nMeteoFileName=Weather.MET\n" + SITE + b"End of PVObject pvProject\n",
            "Case.VC0": VARIANT, "Place.SIT": SITE, "Weather.MET": b"PVObject_=pvMeteo\nEnd of PVObject pvMeteo\n",
            "Device.OND": b"NbMPPT=2\nNbInputs=4\n", "Module.PAN": b"Model=panel\n",
            "Scene.SHD": b"HorizonFile=Outline.HOR\n", "UserData/Outline.HOR": b"SourceFile=Source.TXT\n",
            "UserData/Source.TXT": b"observed terrain\n",
        }
        self.plan = compile_example(self.inputs)
        self.backend = self.make_backend()

    def make_backend(self, *, workspace="runs", budget=6, inputs=None, transport=None):
        return NativeBackend(inputs=self.inputs if inputs is None else inputs, workspace=self.root / workspace,
                             transport=transport or self.transport, case_sha256="d" * 64, budget=budget)

    def execute(self, request="sample", *, backend=None, plan=None, effective="e" * 64):
        session = NativeWorkspaceSession(backend or self.backend)
        return session.run(plan or self.plan, request_id=request, original_request_sha256="f" * 64,
                           effective_request_sha256=effective)

    def journal(self):
        path = self.profile.parent / "native-session" / "native-attempts.sqlite3"
        with closing(sqlite3.connect(path)) as database:
            return database.execute("SELECT launch_id,status FROM attempts ORDER BY sequence").fetchall()

    def alter_journal(self, statement):
        path = self.profile.parent / "native-session" / "native-attempts.sqlite3"
        with closing(sqlite3.connect(path)) as database, database:
            database.execute(statement)

    def test_receipt_binds_real_saved_bytes_observations_and_transitive_inputs(self):
        receipt = self.execute()
        run = self.transport.calls[0]
        self.assertEqual(receipt.result_sha256, digest(run.result.read_bytes()))
        self.assertEqual(receipt.saved_model.saved_sha256, digest(VARIANT))
        self.assertEqual(receipt.saved_model.topology, self.plan.model.spec.wiring.topology)
        self.assertEqual(receipt.readback.series[1].samples, (2.0,))
        self.assertTrue(receipt.observed_loss("IL_Imax").observed_zero)
        self.assertEqual(domain.decode_record(domain.encode_record(receipt)), receipt)
        self.assertEqual(self.execute(), receipt)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.profile.read_bytes(), self.original)
        self.assertEqual(self.journal(), [(receipt.attempts[0].launch_id, "success")])
        self.assertEqual(replay_inputs(run.workspace, self.plan, redistribute=False),
                         {**self.inputs, "Export.SFI": emit_sfi(self.plan.output)})
        with self.assertRaisesRegex(ValueError, "restricted"):
            replay_inputs(run.workspace, self.plan, redistribute=True)
        run.result.write_bytes(run.result.read_bytes().replace(b";1;2;", b";2;2;"))
        with self.assertRaisesRegex(ValueError, "sealed native evidence changed"):
            self.execute()
        self.assertEqual(len(self.transport.calls), 1)

    def test_durable_pre_and_post_start_failures_and_timeout(self):
        for mode in ("pre", "pre_timeout", "timeout", "error"):
            self.transport.mode = mode
            failure = TimeoutError if mode.endswith("timeout") else ValueError
            with self.subTest(mode=mode), self.assertRaises(failure):
                self.execute(backend=self.make_backend())
            self.assertEqual(self.profile.read_bytes(), self.original)
        self.transport.mode = "success"
        receipt = self.execute()
        self.assertEqual([attempt.status for attempt in receipt.attempts],
                         ["pre_start_failure", "pre_start_failure", "timeout", "post_start_failure", "success"])
        self.assertEqual(sum(item.charged for item in receipt.attempts), 3)
        self.assertEqual(len({run.workspace for run in self.transport.calls}), 5)

    def test_silent_dispatch_requires_evidence_before_free_retry(self):
        self.transport.mode = "silent"
        with self.assertRaisesRegex(UncertainLaunch, "did not confirm"):
            self.execute()
        launch, status = self.journal()[0]
        self.assertEqual(status, "reserved")
        with self.assertRaisesRegex(ValueError, "reconcile"):
            self.execute()
        self.assertEqual(len(self.transport.calls), 1)
        self.backend.reconcile_launch(launch, resumed=False, evidence_sha256="1" * 64)
        self.transport.mode = "success"
        self.assertEqual([item.charged for item in self.execute().attempts], [False, True])

    def test_deleting_a_charged_attempt_cannot_restore_budget(self):
        backend = self.make_backend(budget=1)
        self.transport.mode = "error"
        with self.assertRaisesRegex(ValueError, "process error"):
            self.execute(backend=backend)
        self.alter_journal("DELETE FROM attempts")
        with self.assertRaisesRegex(ValueError, "incomplete attempt journal"):
            self.execute("changed", backend=backend)
        self.assertEqual(len(self.transport.calls), 1)

    def test_journal_status_change_prevents_replay_and_redispatch(self):
        self.execute()
        self.alter_journal("UPDATE attempts SET status='pre_start_failure'")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.execute()
        self.assertEqual(len(self.transport.calls), 1)

    def test_replay_rechecks_caller_bytes_and_retained_transitive_files(self):
        self.execute()
        stale = {**self.inputs, "UserData/Source.TXT": b"different source"}
        with self.assertRaisesRegex(ValueError, "stale native dependency"):
            self.execute(backend=self.make_backend(inputs=stale))
        root = self.transport.calls[0].workspace
        (root / "UserData/Source.TXT").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.execute()
        self.assertEqual(len(self.transport.calls), 1)

    def test_mutation_between_observation_and_seal_never_creates_a_success(self):
        def changed_after_readback(root, plan):
            observations = observe(root, plan)
            self.transport.calls[0].result.write_bytes(b"stale")
            return observations

        with patch("pvsyst_auto.native.cli.observe", changed_after_readback):
            with self.assertRaisesRegex(ValueError, "changed before sealing"):
                self.execute()
        self.assertEqual(self.journal()[0][1], "post_start_failure")
        receipt = self.execute()
        self.assertEqual([item.status for item in receipt.attempts], ["post_start_failure", "success"])

    def test_concurrent_identical_requests_share_exactly_one_reservation(self):
        other = FakeTransport(self.profile)
        backend = self.make_backend(transport=other)
        self.transport.release.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.execute)
            try:
                self.assertTrue(self.transport.entered.wait(5))
                self.assertEqual([status for _, status in self.journal()], ["reserved"])
                second = pool.submit(self.execute, backend=backend)
                self.assertFalse(other.entered.wait(0.15))
            finally:
                self.transport.release.set()
            self.assertEqual(first.result(), second.result())
        self.assertFalse(other.calls)
        self.assertEqual(len(self.journal()), 1)
        self.assertEqual(self.profile.read_bytes(), self.original)

    def test_uncertain_attempt_blocks_new_requests_until_reconciled(self):
        self.transport.mode = "unknown"
        with self.assertRaises(UncertainLaunch):
            self.execute()
        launch, status = self.journal()[0]
        self.assertEqual(status, "reserved")
        self.transport.mode = "success"
        with self.assertRaisesRegex(ValueError, "reconcile"):
            self.execute("renamed", backend=self.make_backend(workspace="other"))
        self.backend.reconcile_launch(launch, resumed=True, evidence_sha256="9" * 64)
        receipt = self.execute()
        self.assertEqual([item.status for item in receipt.attempts], ["post_start_failure", "success"])
        with self.assertRaisesRegex(ValueError, "no pending"):
            self.backend.reconcile_launch(launch, resumed=False, evidence_sha256="8" * 64)

    def test_spend_survives_rename_and_idempotency_prevents_payload_change(self):
        backend = self.make_backend(budget=1)
        self.execute(backend=backend)
        with self.assertRaisesRegex(ValueError, "payload"):
            self.execute(backend=backend, effective="1" * 64)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            self.execute("renamed", backend=self.make_backend(workspace="renamed", budget=1))
        with self.assertRaisesRegex(ValueError, "budget changed"):
            self.execute("more")
        self.assertEqual(len(self.transport.calls), 1)

    def test_recorded_resume_cannot_be_reconciled_as_free(self):
        self.transport.mode = "interrupted"
        with self.assertRaises(KeyboardInterrupt):
            self.execute()
        launch, status = self.journal()[0]
        self.assertEqual(status, "started")
        with self.assertRaisesRegex(ValueError, "cannot reverse"):
            self.backend.reconcile_launch(launch, resumed=False, evidence_sha256="7" * 64)
        self.backend.reconcile_launch(launch, resumed=True, evidence_sha256="7" * 64)
        self.assertEqual(self.journal(), [(launch, "post_start_failure")])

    def test_invalid_materialization_runtime_and_request_do_not_dispatch(self):
        with self.assertRaisesRegex(ValueError, "materialization"):
            self.execute("invalid", plan=replace(self.plan, materialization_sha256="0" * 64))
        with self.assertRaisesRegex(ValueError, "wrong build"):
            self.execute("build", plan=replace(self.plan, runtime=domain.Runtime("b" * 64, 1)))
        with self.assertRaisesRegex(ValueError, "request SHA"):
            self.execute("missing", effective="")
        self.assertFalse(self.transport.calls)

    def test_failed_readback_never_seals_a_receipt(self):
        for mode in ("bad_wind", "missing_wind", "tamper", "no_output"):
            self.transport.mode = mode
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.execute()
            self.assertEqual(self.journal()[-1][1], "post_start_failure")
        self.transport.mode = "success"
        self.assertEqual(len(self.execute().attempts), 5)

    def test_hash_consistent_but_wrong_saved_configuration_fails_before_launch(self):
        for index, (old, new) in enumerate(((b"NModSerie=10", b"NModSerie=9"), (b"PMismMPP=0.75", b"PMismMPP=1"),
                                           (b"FieldTilt=15", b"FieldTilt=16"), (b"NElements=2", b"NElements=1"),
                                           (b"SubArrayId=1", b"SubArrayId=1\nSubArrayId=2"))):
            inputs = {**self.inputs, "Case.VC0": VARIANT.replace(old, new)}
            with self.subTest(old=old), self.assertRaises(ValueError):
                self.execute(f"stale-{index}", backend=self.make_backend(inputs=inputs), plan=compile_example(inputs))
        self.assertFalse(self.transport.calls)

    def test_deep_reference_missing_or_unsafe_and_swapped_bytes(self):
        missing = dict(self.inputs)
        del missing["UserData/Source.TXT"]
        with self.assertRaisesRegex(ValueError, "unbound transitive"):
            self.execute("missing", backend=self.make_backend(inputs=missing), plan=compile_example(missing))
        unsafe = {**self.inputs, "UserData/Outline.HOR": b"SourceFile=../Source.TXT\n"}
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.execute("escape", backend=self.make_backend(inputs=unsafe), plan=compile_example(unsafe))
        self.inputs["Device.OND"] = self.inputs["Module.PAN"]
        with self.assertRaisesRegex(ValueError, "stale"):
            self.execute("swapped")
        self.assertFalse(self.transport.calls)

    def test_same_profile_waits_and_revalidates_after_queue_acquisition(self):
        other = FakeTransport(self.profile)
        pending = dict(self.inputs)
        backend = self.make_backend(workspace="second", inputs=pending, transport=other)
        self.transport.release.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.execute)
            try:
                self.assertTrue(self.transport.entered.wait(3))
                second = pool.submit(self.execute, "second", backend=backend)
                self.assertFalse(other.entered.wait(0.15))
                pending["UserData/Source.TXT"] = b"changed while queued"
            finally:
                self.transport.release.set()
            self.assertEqual(first.result().attempts[0].status, "success")
            with self.assertRaisesRegex(ValueError, "stale"):
                second.result()
        self.assertFalse(other.calls)
        self.assertEqual(self.profile.read_bytes(), self.original)

    def test_windows_job_uses_only_an_isolated_python_child(self):
        started = []
        command = [sys.executable, "-B", "-I", "-c", "print('Simulation done in fake')"]
        if os.name != "nt":
            with self.assertRaises(ValueError):
                run_contained(command, self.root, 5, lambda: started.append(True))
            return
        run_contained(command, self.root, 5, lambda: started.append(True))
        command[-1] = "__import__('time').sleep(20)"
        with self.assertRaises(TimeoutError):
            run_contained(command, self.root, 0.2, lambda: started.append(True))
        self.assertEqual(started, [True, True])

    def test_job_cleanup_includes_descendants_after_parent_exit(self):
        script = self.root / "synthetic.py"
        script.write_text("""from pathlib import Path
import subprocess
import sys
import time

if len(sys.argv) == 2:
    Path('ready.txt').touch()
    time.sleep(0.8)
    Path('escaped.txt').touch()
else:
    subprocess.Popen([sys.executable, '-B', '-I', __file__, 'child'])
    while not Path('ready.txt').exists():
        time.sleep(0.01)
    print('Simulation done in fake')
""", encoding="utf-8")
        command = [sys.executable, "-B", "-I", str(script)]
        if os.name == "nt":
            run_contained(command, self.root, 5, lambda: None)
            self.assertTrue((self.root / "ready.txt").exists())
            Event().wait(1)
        else:
            with self.assertRaises(ValueError):
                run_contained(command, self.root, 5, lambda: None)
        self.assertFalse((self.root / "escaped.txt").exists())
