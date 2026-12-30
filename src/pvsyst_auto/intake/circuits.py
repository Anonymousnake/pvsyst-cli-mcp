"""Complete string register membership, connected totals and source-located sockets."""

from collections import defaultdict
from dataclasses import dataclass, field
import json
import re

from .. import domain
from .sheets import OPTION, PROJECT, column, degrees, identifier, labels, metres, number, table, table_parts, unit_value
from .tokens import Token, cited, key, measurement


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
    "string tag": "string", "run id": "string", "plane name": "plane", "array id": "plane",
    "face": "plane", "face id": "plane", "roof face": "plane", "active face": "plane", "roof face id": "plane",
    "roof plane id": "plane", "array plane id": "plane", "dc string": "string", "dc string id": "string",
    "modules in series": "count", "series modules": "count", "modules in string": "count",
    "inverter unit": "inverter", "inverter unit id": "inverter", "physical inverter": "inverter",
    "mppt index": "mppt", "tracker index": "mppt", "dc input": "terminal", "dc terminal": "terminal",
    "terminal number": "terminal", "socket id": "terminal", "input terminal": "terminal",
    "dc terminal id": "terminal", "mppt terminal": "terminal", "tracker terminal": "terminal",
    "mppt tracker": "mppt", "mppt tracker id": "mppt", "mppt no": "mppt",
    "conductor id": "cable id", "cable tag": "cable id", "wire id": "cable id", "wire material": "metal",
    "conductor metal": "metal", "wire length": "length", "one way length": "length", "one way": "length",
    "one way cable length": "length", "one way conductor length": "length", "route length": "length",
    "one way route length": "length", "one way run": "length", "one way distance": "length",
    "length one way": "length", "cable length one way": "length", "route length one way": "length",
    "conductor length one way": "length", "one way route": "length", "cable one way": "length",
    "cable": "cable id", "cable identifier": "cable id", "conductor tag": "cable id",
    "cable cross section": "area", "conductor cross section": "area", "conductor size": "area",
    "cable cross sectional area": "area", "conductor cross sectional area": "area", "cable csa": "area",
    "conductor material type": "metal", "conductor section": "area", "cable section": "area",
    "cable size": "area", "wire area": "area", "csa": "area", "conductor csa": "area",
    "wiring status": "state", "operating state": "state",
    "lower edge elevation": "elevation", "plane pitch": "pitch", "plane elevation": "elevation",
    "azimuth pvsyst": "azimuth", "bearing from true north clockwise": "bearing from north",
    "table columns": "columns", "modules across": "columns", "table rows": "rows", "modules high": "rows",
    **dict.fromkeys(OPTION, "option"), **dict.fromkeys(PROJECT, "project"),
}
REQUIRED = {"string", "plane", "module", "count", "inverter", "mppt", "terminal"}
GEOMETRY = {"tilt": "tilt_deg", "azimuth": "azimuth_deg", "bearing from north": "azimuth_deg",
            "columns": "columns", "rows": "rows", "module width": "module_width_m", "module length": "module_length_m",
            "pitch": "pitch_m", "elevation": "elevation_m"}
MEASURED = set(GEOMETRY) | {"count", "total", "length", "area", "conductor"}
OPTIONAL = {"state", "role", "option", "inverter model", "project", "metal", "cable id"} | MEASURED
DEFAULTS = OPTION | {"role", "state", "metal", "length", "area", "conductor"} | {
    label for label, field_name in ALIASES.items() if field_name in {"role", "state", "metal", "length", "area"}}
ISOLATED = {"disconnected", "locked open", "isolated", "de energized", "de energised"}
ENERGIZED = {"connected", "energized", "energised", "in service", "operating"}
CURRENT = {"installed", "as built", "current", "existing"}
AS_BUILT = CURRENT | ENERGIZED | ISOLATED
PROPOSED = {"proposal", "proposed", "design", "planned", "required", "proposed requirement"}
TITLES = re.compile(r"(?:this is |below is |the following is )?(?:the )?(?:following )?"
                    r"(?:(installed|as[ -]built|current|existing|proposed|proposal|design|planned|required) )?"
                    r"(?:fixed )?(?:dc )?(?:circuit|string|wiring|home[ -]run|conductor|cable|dc)"
                    r"(?: (?:and |& )?(?:circuit|wiring|conductor|cable))? (?:schedule|register|list|table)"
                    r"(?: (?:for |[–—-] )?project (?P<project>[\w.-]+))?"
                    r"(?: (?:for |[–—-] )?(?:option|candidate|alternative) (?P<option>[\w.-]+))?"
                    r"(?: (?:on|with) fixed routes)?(?: follows| is as follows| is shown below)?", re.I)


@dataclass(frozen=True, slots=True)
class Conductor:
    metal: str
    length_m: float
    area_mm2: float
    cable_id: str | None


@dataclass(frozen=True, slots=True)
class Circuit:
    assignment: domain.StringAssignment
    terminal: str
    state: str
    model: str | None
    geometry: tuple[tuple[str, float, Token], ...] = field(default=(), compare=False)
    conductor: Conductor | None = None

    @property
    def endpoint(self):
        run = self.assignment
        return run.string_id, run.inverter_id, str(run.mppt), self.terminal


def _headings(text):
    prefix, _ = table_parts(text)
    for name, token in labels(prefix):
        if name:
            continue
        if match := TITLES.fullmatch(token.value):
            yield match, token
        elif (match := TITLES.fullmatch(token.key)) and not match["project"] and not match["option"]:
            yield match, token


def _kind(value):
    if value in PROPOSED:
        return "proposal"
    if value in AS_BUILT:
        return "installed"
    return "circuits"


def _row_role(text, purpose):
    kinds = set()
    active = False
    for row in table(text, ALIASES, defaults=DEFAULTS):
        for name in ("role", "state"):
            if name in row:
                token = row[name][0]
                active |= name == "state" and token.key == "active"
                if _kind(token.key) != "circuits":
                    kinds.add(_kind(token.key))
                domain.require(len(kinds) <= 1, "contradictory register role or state at " + token.locator)
    if not kinds and active and purpose:
        return "proposal" if purpose == "design" else "installed"
    return next(iter(kinds), None)


def role(text, *, purpose=None):
    domain.require(purpose in (None, "design", "as_built", "revision"), "unknown signed circuit purpose")
    kinds = {_kind(key(match[1])) for match, token in _headings(text) if match[1]}
    domain.require(len(kinds) <= 1, "contradictory register title")
    explicit = next(iter(kinds), None) or _row_role(text, purpose)
    if explicit and purpose in ("design", "as_built"):
        domain.require((explicit == "proposal") == (purpose == "design"), "register contradicts signed purpose")
    return explicit or "circuits"


def _state(raw, kind):
    if raw == "active":
        domain.require(kind in ("installed", "proposal"), "active circuit needs signed purpose or explicit role")
        return "declared" if kind == "proposal" else "energized"
    if kind == "proposal":
        domain.require(raw in PROPOSED, "mixed or missing proposed status")
        return "declared"
    domain.require(kind == "installed" and raw in AS_BUILT, "identify installed or proposed register and state")
    if raw in ISOLATED:
        return "locked_open" if raw == "locked open" else "disconnected"
    return "energized" if raw in ENERGIZED else "installed"


def _conductor(values):
    if not values.keys() & {"metal", "length", "area", "cable id", "conductor"}:
        return
    dimensions = values.copy()
    if token := values.get("conductor"):
        name = "area" if re.match(r"[+.\d]", token.value) else "metal"
        domain.require(name not in values, "ambiguous conductor column")
        dimensions[name] = token
    domain.require({"metal", "length", "area"} <= dimensions.keys(), "incomplete conductor measurements")
    metals = {"cu": "Cu", "copper": "Cu", "al": "Al", "aluminium": "Al", "aluminum": "Al"}
    metal = dimensions["metal"].key
    domain.require(metal in metals, "unknown conductor metal")
    area = number(dimensions["area"], {"mm2": "1", "mm²": "1", "mm^2": "1", "cm²": "100", "cm2": "100"})
    length = metres(dimensions["length"])
    domain.require(area > 0 and length > 0, "invalid conductor dimensions")
    cable = values.get("cable id")
    return Conductor(metals[metal], length, area, identifier(cable.value) if cable else None)


def _geometry(values):
    domain.require(not {"bearing from north", "azimuth"} <= values.keys(), "ambiguous azimuth columns")
    for name, attribute in GEOMETRY.items():
        if name not in values:
            continue
        token = values[name]
        if name in {"columns", "rows"}:
            count = measurement("local_quantity", token.value, ())
            domain.require(count > 0, "invalid layout count")
            yield attribute, count, token
            continue
        value = degrees(token) if attribute.endswith("_deg") else metres(token)
        if name == "bearing from north":
            domain.require(0 <= value <= 360, "bearing out of range")
            value -= 180
        if attribute == "azimuth_deg":
            domain.require(-180 <= value <= 180, "azimuth out of range")
            value = 180.0 if value == -180 else value
        elif name == "tilt":
            domain.require(0 <= value <= 90, "tilt out of range")
        elif name != "elevation":
            domain.require(value > 0, "invalid " + name)
        else:
            domain.require(value >= 0, "invalid elevation")
        yield attribute, value, token


def _status(values, title, kind):
    role_token = values.get("role")
    if role_token:
        domain.require(role_token.key in PROPOSED | CURRENT, "unknown register role")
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


def _circuit(book, row, headings, kind):
    values = _values(row)
    domain.require("project" not in values or values["project"].value == book.project, "project_scope_mismatch")
    title = None
    for match, token in headings:
        if match[1]:
            title = key(match[1])
        if match["option"]:
            option = values.setdefault("option", cited(token.part(match["option"]), token))
            domain.require(option.value == match["option"], "contradictory register option at " + option.locator)
    conductor = _conductor(values)
    axis = column(values.get("option"))
    domain.require(kind != "installed" or axis == "project", "cannot scope installed wiring to an option")
    state = _status(values, title, kind)
    tracker = re.fullmatch(r"(?:(?:MPPT|tracker)\s*[-#:]?\s*)?0*([1-9]\d*)", values["mppt"].value, re.I)
    domain.require(tracker, "expected positive MPPT number")
    domain.require(all(values[name].key not in {"none", "tbd", "unknown", "n/a"}
                       for name in {"module", "inverter model"} & values.keys()), "missing equipment model")
    count = measurement("local_quantity", values["count"].value, ())
    run = domain.StringAssignment(identifier(values["string"].value), identifier(values["plane"].value),
                                  values["module"].value, count, identifier(values["inverter"].value), int(tracker[1]))
    model = values.get("inverter model")
    circuit = Circuit(run, identifier(values["terminal"].value), state, model.value if model else None,
                      tuple(_geometry(values)), conductor)
    proof = cited(values["string"], *values.values(), *(token for match, token in headings))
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
    cables, models = {}, {}
    for circuit, proof, total in entries:
        run, *socket = circuit.endpoint
        plane = circuit.assignment.plane_id
        if circuit.conductor and circuit.conductor.cable_id:
            domain.require(cables.setdefault(circuit.conductor.cable_id, run) == run,
                           "duplicate conductor identity at " + proof.locator)
        if circuit.model:
            domain.require(models.setdefault(circuit.assignment.inverter_id, circuit.model) == circuit.model,
                           "conflicting physical inverter model at " + proof.locator)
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


def register(book, text, kind, *, purpose=None):
    headings = tuple(_headings(text))
    for match, token in headings:
        domain.require(not match["project"] or match["project"] == book.project, "project_scope_mismatch at " + token.locator)
        domain.require(kind == "circuits" or not match[1] or _kind(key(match[1])) == kind, "contradictory register title")
    resolved = role(text, purpose=purpose)
    domain.require(kind == "circuits" or kind == resolved, "contradictory register role")
    kind = resolved
    groups = defaultdict(list)
    titles = {token.key for match, token in headings}
    for row in table(text, ALIASES, book=book, titles=titles, defaults=DEFAULTS):
        try:
            axis, circuit, proof = _circuit(book, row, headings, kind)
            groups[axis].append((circuit, proof, row.get("total")))
        except ValueError as error:
            book.issue(next(iter(row.values()))[0], "register: " + str(error))
    if book.diagnostics:
        return ()
    domain.require(groups, "empty circuit register")
    return tuple((axis, *_membership(book, axis, groups[axis], kind == "installed")) for axis in sorted(groups))
