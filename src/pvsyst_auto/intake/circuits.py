"""Complete string register membership, connected totals and source-located sockets."""

from collections import defaultdict
from dataclasses import dataclass
import json
import re

from .. import domain
from .sheets import OPTION, PROJECT, column, identifier, metres, number, table, table_parts, unit_value
from .tokens import Token, cited, measurement


ALIASES = {
    "string id": "string", "circuit": "string", "circuit id": "string", "home run": "string",
    "plane id": "plane", "roof plane": "plane", "module model": "module", "panel model": "module",
    "module count": "count", "modules": "count", "modules per string": "count", "string length": "count",
    "inverter id": "inverter", "device": "inverter", "inverter tag": "inverter", "tracker": "mppt",
    "mppt number": "mppt", "mppt id": "mppt", "port": "terminal", "input": "terminal", "socket": "terminal",
    "terminal id": "terminal", "status": "state", "string state": "state", "circuit state": "state",
    "total modules": "total", "connected modules": "total", "conductor material": "metal", "material": "metal",
    "cable length": "length", "conductor area": "area", "cross section": "area",
    **dict.fromkeys(OPTION, "option"), **dict.fromkeys(PROJECT, "project"),
}
REQUIRED = {"string", "plane", "module", "count", "inverter", "mppt", "terminal"}
OPTIONAL = {"state", "option", "inverter model", "project", "total", "metal", "length", "area"}
ISOLATED = {"disconnected", "locked open", "isolated"}
AS_BUILT = {"installed", "as built", "connected", "energized", "in service"} | ISOLATED
PROPOSED = {"proposal", "proposed", "design", "planned"}
TITLES = re.compile(r"(installed|as[ -]built|proposed|design) (?:circuit|string|wiring) (?:schedule|register)", re.I)


@dataclass(frozen=True, slots=True)
class Circuit:
    assignment: domain.StringAssignment
    terminal: str
    state: str
    model: str | None

    @property
    def endpoint(self):
        run = self.assignment
        return run.string_id, run.inverter_id, str(run.mppt), self.terminal


def _title(text):
    prefix, body = table_parts(text)
    return next((match for line in prefix.splitlines() if (match := TITLES.fullmatch(line.strip()))), None)


def role(text):
    title = _title(text)
    if title:
        return "proposal" if title[1].casefold() in PROPOSED else "installed"
    row = next(table(text, ALIASES), {})
    if "state" in row:
        status = row["state"][0].key
        if status in PROPOSED:
            return "proposal"
        if status in AS_BUILT:
            return "installed"
    return "circuits"


def _state(raw, kind):
    if kind == "proposal":
        domain.require(raw in PROPOSED, "mixed or missing proposed status")
        return "declared"
    domain.require(kind == "installed" and raw in AS_BUILT, "identify installed or proposed register and state")
    if raw in ISOLATED:
        return "locked_open" if raw == "locked open" else "disconnected"
    return "energized" if raw in {"connected", "energized", "in service"} else "installed"


def _conductor(row):
    if not row.keys() & {"metal", "length", "area"}:
        return
    domain.require({"metal", "length", "area"} <= row.keys(), "incomplete conductor measurements")
    domain.require(row["metal"][0].key in {"cu", "al", "copper", "aluminium", "aluminum"}, "unknown conductor metal")
    area = number(unit_value(*row["area"]), {"mm2": "1", "mm²": "1"})
    domain.require(area > 0 and metres(unit_value(*row["length"])) > 0, "invalid conductor dimensions")


def _circuit(book, row, title, kind):
    domain.require(REQUIRED <= row.keys(), "incomplete circuit: require " + ", ".join(sorted(REQUIRED - row.keys())))
    domain.require(row.keys() <= REQUIRED | OPTIONAL, "unknown circuit column")
    values = {name: unit_value(*pair) for name, pair in row.items()}
    domain.require(all(token.value for token in values.values()), "missing circuit value")
    domain.require("project" not in values or values["project"].value == book.project, "project_scope_mismatch")
    _conductor(row)
    axis = column(values.get("option"))
    domain.require(kind != "installed" or axis == "project", "cannot scope installed wiring to an option")
    raw = values["state"].key if "state" in values else (title or "").replace("-", " ")
    state = _state(raw, kind)
    tracker = re.fullmatch(r"(?:MPPT\s*)?([1-9]\d*)", values["mppt"].value, re.I)
    domain.require(tracker, "expected positive MPPT number")
    count = measurement("local_quantity", values["count"].value, ())
    run = domain.StringAssignment(identifier(values["string"].value), identifier(values["plane"].value),
                                  values["module"].value, count, identifier(values["inverter"].value), int(tracker[1]))
    model = values.get("inverter model")
    circuit = Circuit(run, identifier(values["terminal"].value), state, model.value if model else None)
    proof = cited(values["string"], *values.values())
    _evidence(book, circuit, values, proof, axis)
    return axis, circuit, proof


def _evidence(book, circuit, values, proof, axis):
    run = circuit.assignment
    installed = circuit.state != "declared"
    condition = "installed" if installed else "declared"
    book.add(cited(values["count"], proof), "local_quantity", run.module_count, condition, "string", run.string_id, axis)
    if installed:
        link = json.dumps(circuit.endpoint, separators=(",", ":"))
        book.add(proof, "installed_wiring", link, circuit.state, "project", book.project, run.string_id)
        if circuit.state != "installed":
            state = "energized" if circuit.state == "energized" else "disconnected"
            book.add(proof, "string_state", state, "declared", "string", run.string_id, axis)
    if circuit.state not in ("locked_open", "disconnected"):
        book.add(cited(values["module"], proof), "equipment", run.module_model, condition, "module", book.project, axis)
        if circuit.model:
            book.add(cited(values["inverter model"], proof), "equipment", circuit.model, condition, "inverter", book.project, axis)


def _membership(book, axis, entries, installed):
    runs, sockets, totals = {}, {}, set()
    for circuit, proof, total in entries:
        run, *socket = circuit.endpoint
        domain.require(runs.setdefault(run, circuit) == circuit, "conflicting circuit at " + proof.locator)
        domain.require(sockets.setdefault(tuple(socket), run) == run, "duplicate endpoint at " + proof.locator)
        if total:
            totals.add(measurement("total_quantity", unit_value(*total).value, ()))
    active = tuple(circuit.assignment for circuit in runs.values() if circuit.state not in ("disconnected", "locked_open"))
    domain.require(active, "no connected strings")
    count = sum(run.module_count for run in active)
    domain.require(not totals or totals == {count}, "connected module total mismatch")
    name = book.project + (":installed:" if installed else ":proposal:") + axis
    topology = domain.Topology(name, tuple(sorted(active, key=lambda run: run.string_id)))
    proof = cited(Token(book.source.sha256, "complete register"), *(token for circuit, token, total in entries))
    if installed:
        book.add(proof, "installed_wiring", topology.topology_id, "installed", "project", book.project, axis)
    book.add(proof, "total_quantity", count, "installed" if installed else "declared", "project", book.project, axis)
    return topology, tuple(runs[run] for run in sorted(runs))


def register(book, text, kind):
    groups = defaultdict(list)
    match = _title(text)
    title = match[1].casefold() if match else None
    titles = {match[0].casefold().replace("-", " ")} if match else set()
    for row in table(text, ALIASES, book=book, titles=titles, defaults=OPTION):
        try:
            axis, circuit, proof = _circuit(book, row, title, kind)
            groups[axis].append((circuit, proof, row.get("total")))
        except ValueError as error:
            book.issue(next(iter(row.values()))[0], "register: " + str(error))
    if book.diagnostics:
        return ()
    domain.require(groups, "empty circuit register")
    return tuple((axis, *_membership(book, axis, entries, kind == "installed")) for axis, entries in groups.items())
