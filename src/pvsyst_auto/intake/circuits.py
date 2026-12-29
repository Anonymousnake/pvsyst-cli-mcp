"""Complete string register membership, connected totals and source-located sockets."""

from collections import defaultdict
from dataclasses import dataclass, field
import json
import re

from .. import domain
from .sheets import OPTION, PROJECT, column, degrees, identifier, labels, metres, number, table, table_parts, unit_value
from .tokens import Token, cited, measurement


ALIASES = {
    "string id": "string", "circuit": "string", "circuit id": "string", "home run": "string",
    "homerun": "string", "home run id": "string", "plane id": "plane", "roof plane": "plane",
    "array plane": "plane", "module model": "module", "panel model": "module",
    "module count": "count", "modules": "count", "modules per string": "count", "string length": "count",
    "inverter id": "inverter", "device": "inverter", "inverter tag": "inverter", "tracker": "mppt",
    "mppt number": "mppt", "mppt id": "mppt", "tracker id": "mppt", "tracker number": "mppt",
    "port": "terminal", "input": "terminal", "socket": "terminal", "input id": "terminal", "port id": "terminal",
    "terminal id": "terminal", "status": "state", "string state": "state", "circuit state": "state",
    "total modules": "total", "connected modules": "total", "conductor material": "metal", "material": "metal",
    "connection status": "state", "connection state": "state", "string status": "state", "circuit status": "state",
    "register role": "role", "wiring role": "role", "circuit role": "role", "string role": "role",
    "cable length": "length", "conductor length": "length", "cable metal": "metal", "cable material": "metal",
    "conductor area": "area", "cable area": "area", "cross section": "area", "cross sectional area": "area",
    "tilt angle": "tilt", "plane tilt": "tilt", "slope": "tilt", "row pitch": "pitch", "row spacing": "pitch",
    "mounting height": "elevation", "table elevation": "elevation", "lower edge height": "elevation",
    "azimuth from south": "azimuth", "azimuth south zero": "azimuth", "azimuth east negative": "azimuth",
    "azimuth from south east negative": "azimuth", "pvsyst azimuth": "azimuth", "plane azimuth": "azimuth",
    "bearing clockwise from north": "bearing from north", "azimuth clockwise from north": "bearing from north",
    **dict.fromkeys(OPTION, "option"), **dict.fromkeys(PROJECT, "project"),
}
REQUIRED = {"string", "plane", "module", "count", "inverter", "mppt", "terminal"}
GEOMETRY = {"tilt": "tilt_deg", "azimuth": "azimuth_deg", "bearing from north": "azimuth_deg",
            "pitch": "pitch_m", "elevation": "elevation_m"}
MEASURED = set(GEOMETRY) | {"count", "total", "length", "area"}
OPTIONAL = {"state", "role", "option", "inverter model", "project", "metal"} | MEASURED
DEFAULTS = OPTION | {"role", "register role", "wiring role", "status", "state"}
ISOLATED = {"disconnected", "locked open", "isolated"}
AS_BUILT = {"installed", "as built", "connected", "energized", "in service"} | ISOLATED
PROPOSED = {"proposal", "proposed", "design", "planned"}
TITLES = re.compile(r"(?:(installed|as built|proposed|proposal|design|planned) )?(?:dc )?"
                    r"(?:circuit|string|wiring|home run) (?:schedule|register|list)")


@dataclass(frozen=True, slots=True)
class Circuit:
    assignment: domain.StringAssignment
    terminal: str
    state: str
    model: str | None
    geometry: tuple[tuple[str, float, Token], ...] = field(default=(), compare=False)

    @property
    def endpoint(self):
        run = self.assignment
        return run.string_id, run.inverter_id, str(run.mppt), self.terminal


def _titles(text):
    prefix, _ = table_parts(text)
    return tuple(match for name, token in labels(prefix) if not name and (match := TITLES.fullmatch(token.key)))


def _kind(value):
    if value in PROPOSED:
        return "proposal"
    if value in AS_BUILT:
        return "installed"
    return "circuits"


def role(text):
    for match in _titles(text):
        if match[1]:
            return _kind(match[1])
    row = next(table(text, ALIASES, defaults=DEFAULTS), {})
    for name in ("role", "state"):
        if name in row:
            return _kind(row[name][0].key)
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


def _geometry(values):
    domain.require(not {"bearing from north", "azimuth"} <= values.keys(), "ambiguous azimuth columns")
    for name, attribute in GEOMETRY.items():
        if name not in values:
            continue
        token = values[name]
        value = degrees(token) if attribute.endswith("_deg") else metres(token)
        if name == "bearing from north":
            domain.require(0 <= value <= 360, "bearing out of range")
            value -= 180
        if attribute == "azimuth_deg":
            domain.require(-180 <= value <= 180, "azimuth out of range")
            value = 180.0 if value == -180 else value
        elif name == "tilt":
            domain.require(0 <= value <= 90, "tilt out of range")
        elif name == "pitch":
            domain.require(value > 0, "invalid pitch")
        else:
            domain.require(value >= 0, "invalid elevation")
        yield attribute, value, token


def _status(values, title, kind):
    role_token = values.get("role")
    if role_token:
        domain.require(role_token.key in PROPOSED | {"installed", "as built"}, "unknown register role")
        domain.require(_kind(role_token.key) == kind, "contradictory register role")
    raw = role_token.key if role_token else title
    return _state(values["state"].key if "state" in values else raw, kind)


def _values(row):
    domain.require(REQUIRED <= row.keys(), "incomplete circuit: require " + ", ".join(sorted(REQUIRED - row.keys())))
    unknown = row.keys() - REQUIRED - OPTIONAL
    domain.require(not unknown, "unknown circuit column: " + ", ".join(sorted(unknown)))
    values = {}
    for name, (token, unit) in row.items():
        domain.require(token.value, f"missing circuit value for {name} at {token.locator}")
        domain.require(not unit or name in MEASURED, "incompatible_units at " + token.locator)
        values[name] = unit_value(token, unit)
    return values


def _circuit(book, row, title, kind):
    values = _values(row)
    domain.require("project" not in values or values["project"].value == book.project, "project_scope_mismatch")
    _conductor(row)
    axis = column(values.get("option"))
    domain.require(kind != "installed" or axis == "project", "cannot scope installed wiring to an option")
    state = _status(values, title, kind)
    tracker = re.fullmatch(r"(?:(?:MPPT|tracker)\s*)?([1-9]\d*)", values["mppt"].value, re.I)
    domain.require(tracker, "expected positive MPPT number")
    count = measurement("local_quantity", values["count"].value, ())
    run = domain.StringAssignment(identifier(values["string"].value), identifier(values["plane"].value),
                                  values["module"].value, count, identifier(values["inverter"].value), int(tracker[1]))
    model = values.get("inverter model")
    circuit = Circuit(run, identifier(values["terminal"].value), state, model.value if model else None,
                      tuple(_geometry(values)))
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
    runs, sockets, totals, dimensions = {}, {}, set(), {}
    for circuit, proof, total in entries:
        run, *socket = circuit.endpoint
        plane = circuit.assignment.plane_id
        for attribute, value, token in circuit.geometry:
            previous, original = dimensions.setdefault((plane, attribute), (value, token))
            domain.require(value == previous, f"conflicting {attribute} on {axis}/{plane} at "
                           f"{original.locator} and {token.locator}")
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
    matches = _titles(text)
    roles = [match[1] for match in matches if match[1]]
    domain.require(all(_kind(value) == kind for value in roles), "contradictory register title")
    title = next(iter(roles), None)
    for row in table(text, ALIASES, book=book, titles={match[0] for match in matches}, defaults=DEFAULTS):
        try:
            axis, circuit, proof = _circuit(book, row, title, kind)
            groups[axis].append((circuit, proof, row.get("total")))
        except ValueError as error:
            book.issue(next(iter(row.values()))[0], "register: " + str(error))
    if book.diagnostics:
        return ()
    domain.require(groups, "empty circuit register")
    return tuple((axis, *_membership(book, axis, entries, kind == "installed")) for axis, entries in groups.items())
