"""Read one physical tracker register, keeping its address and evidence per row."""
from __future__ import annotations

from collections import defaultdict
import re

from ._design_facts_extract import _Record, _TAG, _conflict, _key, _table_body, _valid_model_label
from ._equipment_text import superseded


_ALIASES = {"inverter": "inverter_id", "tracker": "mppt", "string_count": "strings",
            "port": "socket", "terminal": "socket", "socket_id": "socket"}
_ACTIVE = {"required", "energized", "energised", "live", "connected"}


def register_columns(heads):
    names = [head.replace(" ", "_") for head in heads]
    names = [_ALIASES.get(name, name) for name in names]
    fields = set(names)
    if not {"inverter_id", "mppt", "modules_per_string"} <= fields or not {"strings", "socket"} & fields:
        return None
    if fields & {"row_id", "area_id", "zone_id", "block_id", "array_id", "feeder_id"} and "coverage" not in fields:
        return None
    if len(fields) != len(names):
        raise ValueError("Ambiguous columns in MPPT register")
    return names


def tracker_records(rows, source, block, names):
    if superseded(source):
        return
    header_line, header = rows[0]
    columns = dict(zip(names, header))
    labels = [name for name in ("modules_per_string", "module_model", "inverter_model") if name in columns]
    seen = set()
    for line, cells in _table_body(rows):
        data = dict(zip(names, cells))
        group = data.get("group") or source.get("group")
        inverter, mppt = data["inverter_id"], data["mppt"]
        strings, length = data.get("strings", "1"), data["modules_per_string"]
        if (not re.fullmatch(_TAG, inverter) or not re.fullmatch(r"[0-9]{1,3}", mppt) or not 1 <= int(mppt) <= 256
                or not re.fullmatch(r"[1-9]\d?", strings) or int(strings) > 64
                or not re.fullmatch(r"[1-9]\d{0,2}", length) or int(length) > 200):
            raise ValueError(f"Invalid inverter, MPPT, string count or series length at line {line}")
        socket = data.get("socket")
        if socket is not None and (not re.fullmatch(_TAG, socket) or strings != "1"):
            raise ValueError(f"Expected one string per named MPPT socket at line {line}")
        if "module_count" in data and data["module_count"] != str(int(strings) * int(length)):
            raise ValueError(f"Module count disagrees with parallel strings and series length at line {line}")
        if ("project" in data and not data["project"]) or _key(data.get("coverage", "complete")) not in {
                "complete", "full", "project", "whole project", "all"}:
            raise ValueError(f"Confirm whole-project MPPT register coverage at line {line}")
        details = {key: data[key] for key in ("project", "plane", "socket", "string_id", "status", "inverter_model", "module_model",
                                              "tilt_deg", "azimuth_deg", "coverage") if key in data}
        details.update(inverter_id=inverter, mppt=str(int(mppt)), strings=int(strings), modules_per_string=int(length))
        yield _Record("feeder_summary", f"{inverter}/MPPT {int(mppt)}: {strings}", block, line, group, None,
                      column=columns.get("strings", columns.get("socket")),
                      rating_evidence=(("register", details), ("header_line", header_line)))
        for name in labels:
            value = data[name]
            identity = group, name, _key(value)
            if identity in seen:
                continue
            seen.add(identity)
            if name == "modules_per_string":
                yield _Record(name, value, block, line, group, None, column=columns[name])
            else:
                if not _valid_model_label(value):
                    raise ValueError(f"Expected an exact {name} at line {line}")
                yield _Record("model", value, block, line, group, name.split("_")[0], value, columns[name],
                              rating_evidence=(("installed", True), ("identity_register", 1)))


def merge_trackers(records, ports, evidence, report):
    registers = defaultdict(dict)
    coverage = set()
    strings = {}
    names = {}
    for fact in records:
        source = fact["source"]
        row = source["register"]
        coverage.add((_key(row.get("project", "")), _key(source.get("revision", "")), _key(fact["scope"].get("group", ""))))
        if len(coverage) > 1:
            _conflict(report, "feeder_summary", records, "Separate MPPT registers by project, group and revision before combining coverage.")
            return False
        port = _key(row["inverter_id"]), row["mppt"]
        socket = _key(row.get("socket", ""))
        if socket.isdecimal():
            socket = str(int(socket))
        previous = registers[port]
        if previous and (not socket or "" in previous or socket in previous):
            other = previous.get(socket) or next(iter(previous.values()))
            _conflict(report, "feeder_summary", [other, fact],
                      f"Overlapping register rows for {row['inverter_id']} MPPT {port[1]} {socket.upper()}. Confirm socket coverage.")
            return False
        if 'status' in row and _key(row['status']) not in _ACTIVE:
            _conflict(report, 'subarrays', [fact], f"{row['inverter_id']} MPPT {port[1]} terminal {socket}: "
                      f"status {row['status']!r} is not confirmed active. Reconcile the register before assigning strings.")
            return False
        for field in ('inverter_id', 'plane'):
            if field in row:
                original = names.setdefault((field, _key(row[field])), fact)
                label = original['source']['register'][field]
                if label != row[field]:
                    _conflict(report, 'subarrays', [original, fact], f"Ambiguous {field} aliases {label!r} and {row[field]!r}.")
                    return False
        if previous:
            other = next(iter(previous.values()))
            plane = other["source"]["register"].get("plane", "")
            if _key(plane) != _key(row.get("plane", "")):
                _conflict(report, "subarrays", [other, fact],
                          f"{row['inverter_id']} MPPT {port[1]} crosses planes {plane} and {row.get('plane', '')}.")
                return False
        if string := _key(row.get("string_id", "")):
            if string in strings:
                _conflict(report, "subarrays", [strings[string], fact],
                          f"Duplicate string_id {row['string_id']} in the MPPT register. Assign each string once.")
                return False
            strings[string] = fact
        previous[socket] = fact
    for port, sockets in registers.items():
        count = sum(fact["source"]["register"]["strings"] for fact in sockets.values())
        if port in ports and ports[port] != count:
            _conflict(report, "feeder_summary", [*evidence[port], *sockets.values()],
                      f"{port[0]}/MPPT {port[1]} has conflicting string counts: {ports[port]} and {count}.")
            return False
        ports[port] = count
        evidence[port].extend(sockets.values())
    return True
