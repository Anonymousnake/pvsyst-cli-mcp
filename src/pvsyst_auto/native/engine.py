"""Windows runtime and independent byte-level checks for a compiled field."""

from functools import cached_property
from pathlib import Path

from ..domain import Runtime, fingerprint, require
from .cli import NativeBackend, PVsystCLI
from .compiler import compile_field, verify_scene
from .conversion import convert_station
from .materialize import RESULT, check_inventory, digest, one, read_regular
from .readback import intervals
from .variant import lines, number, saved_model, site_offset
from .weather import normalize_weather, verify_wind


def _check_power(plan, inputs, observed):
    channels = {series.variable: series.samples for series in observed.series}
    limit = float(number(lines(inputs[one(plan, "OND").name]), "PMaxOUT")) * len(plan.model.inverters)
    production = "EArray" if plan.model.spec.intent.export_limit_kw == 0 else "E_Grid"
    require(limit > 0 and max(channels[production]) > 0, "inconsistent_results: missing positive production")
    require(all(grid <= output + 0.001 and output <= limit + 0.001
                for grid, output in zip(channels["E_Grid"], channels["EOutInv"], strict=True)),
            "inconsistent_results: AC excess")


def check_observations(receipt, inputs, results, weather, origins):
    plan = receipt.execution
    check_inventory(plan, inputs)
    saved = saved_model(plan, inputs)
    verify_scene(inputs[one(plan, "variant").name], inputs[one(plan, "scene").name], plan.model, origins)
    require(saved == receipt.saved_model and digest(results) == receipt.result_sha256, "saved native evidence changed")
    observed = intervals(results, contract=plan.output, source_sha256=digest(inputs[one(plan, "MET").name]),
                         sfi=inputs[one(plan, "SFI").name], utc_offset_minutes=site_offset(plan, inputs))
    require(observed == receipt.readback, "interval readback mismatch")
    verify_wind(weather, observed)
    _check_power(plan, inputs, observed)
    proofs = {"saved_model": saved.saved_sha256, "dependencies": fingerprint("native-inventory", plan.dependencies),
              "intervals": fingerprint("native-intervals", receipt.result_sha256, observed)}
    require(all(item.status == "verified" and proofs[item.check] == item.evidence_sha256 for item in receipt.findings),
            "missing or altered verification findings")


class WindowsEngine:
    compile = staticmethod(compile_field)
    validate = staticmethod(check_observations)

    def __init__(self, executable: Path, workspace: Path, *, timeout=120):
        self.workspace = workspace.resolve()
        self.transport = PVsystCLI(executable.resolve(), timeout)

    @cached_property
    def runtime(self):
        runtime = Runtime(digest(read_regular(self.transport.executable)), 1)
        self.transport.validate(runtime)
        return runtime

    def convert(self, station, weather):
        series = normalize_weather(weather, latitude_deg=station.latitude, calendar="gregorian")
        return convert_station(self.transport, self.runtime, series, site=station.site, latitude=station.latitude,
                               longitude=station.longitude, altitude=station.altitude, country=station.country,
                               offset=station.offset)

    def backend(self, inputs, *, case_id, budget, replay):
        return NativeBackend(inputs=inputs, workspace=self.workspace / ("replay" if replay else "runs"),
                             transport=self.transport, case_sha256=case_id, budget=budget)

    def results(self, receipt, *, replay):
        launch = receipt.attempts[-1].launch_id
        root = self.workspace / ("replay" if replay else "runs") / launch / "PVsyst8.1_Data"
        return read_regular(root / RESULT)
