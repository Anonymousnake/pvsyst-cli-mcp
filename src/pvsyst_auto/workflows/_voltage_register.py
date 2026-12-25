"""Bind signed circuit groups to the fitted converter's sustained-duty schedule."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from ._constraint_text import DECIMAL, Reading, number
from ._voltage_window import quantity


_ID = r"[A-Za-z0-9][A-Za-z0-9_/-]{0,63}"
_ORDER = r"(?:owner['’]s )?(?:works|installation) order"
_SUPPLY = r"(?:supply|module|lot) release"
_BOOK = r"(?:engineering book|converter manual|converter book)"


class _Document(Reading):
    """Read within a document, while sharing the assessment's citation ledger."""

    def __init__(self, assessment, texts):
        super().__init__(texts)
        self.assessment = assessment
        self.issues = assessment.issues

    def cite(self, text, index):
        self.assessment.cite(text, index)


def _document(reading, label, title):
    pattern = rf"(?m)(?:^|\|)[^\S\r\n]*{title}[:#]? ({_ID})(?=\s*\||\s*$)"
    found = []
    for text in reading.texts:
        document = _Document(reading, [text])
        found.extend((document, match[1]) for match in document.matches(pattern))
    if len(found) != 1:
        reading.issues.append(f"Identify one controlling {label} with a document reference")
        return _Document(reading, []), None
    return found[0]


def _premises(document, label, title):
    declared = document.matches(rf"(?m)^[^\S\r\n]*(?:premises|site ID):? ({_ID})(?=[,\s|]|$)")
    header = document.matches(rf"(?m)\|\s*({_ID})\s*\|\s*{title}\b")
    values = {match[1] for match in declared + header}
    if len(values) != 1:
        document.issues.append(f"Identify a single premises reference on the {label}")
        return None
    return values.pop()


def controlling_documents(reading):
    order, order_id = _document(reading, "works order", _ORDER)
    supply, supply_id = _document(reading, "module release", _SUPPLY)
    book, book_id = _document(reading, "converter book", _BOOK)
    site = _premises(order, "order", _ORDER)
    for document, label, title in ((supply, "release", _SUPPLY), (book, "converter book", _BOOK)):
        if _premises(document, label, title) != site:
            reading.issues.append(f"The {label} does not cover the order premises")
    reference = order.unique("single-lot release reference",
                             rf"\bsingle lot (?:covered by|under|per) (?:supply )?release ({_ID})\b", str)
    if reference != supply_id:
        reading.issues.append("The ordered lot does not match the supplied release")
    register = order.unique("signed asset register reference",
                            rf"\b({_ID}) is the signed (?:asset )?register\b", str)
    order.require("executed works order", r"(?m)^[^\S\r\n]*(?:executed|signed)\b")
    if reading.matches(r"\b(?:draft|superseded|withdrawn|unsigned) (?:works order|supply release|asset register|converter book)\b"):
        reading.issues.append("Resolve the superseded or unsigned document before relying on its controls")
    identity = {"premises": site, "works_order": order_id, "supply_release": supply_id,
                "converter_book": book_id, "register": register}
    return order, supply, book, identity


@dataclass(frozen=True)
class CircuitGroup:
    entry: str
    bay: str
    cabinet: str
    circuits: str
    count: int
    stamp: str
    line_v: Fraction
    band: tuple[Fraction, Fraction]
    loop_ohm: Fraction


def _builds(reading):
    rows = reading.table("continuous-duty schedule", {
        "stamp": {"build stamp", "build code"},
        "line": {"nominal ac line voltage", "ac line voltage"},
        "band": {f"{duty} duty mppt {label}" for duty in ("continuous", "sustained") for label in ("band", "range")},
    })
    builds = {}
    for row in rows:
        stamp = row["stamp"]
        line = re.fullmatch(rf"({DECIMAL})\s*V(?:\s*AC)?", row["line"])
        band = re.fullmatch(rf"({DECIMAL})\s*(?:V\s*)?(?:[-–—]|to)\s*({DECIMAL})\s*V(?:\s*DC)?", row["band"])
        if not stamp or not line or not band or number(line[1]) <= 0 or not 0 < number(band[1]) <= number(band[2]):
            reading.issues.append("Invalid build stamp, AC line volts or continuous-duty DC band in volts")
            continue
        key = stamp, number(line[1])
        if key in builds:
            reading.issues.append(f"Ambiguous continuous-duty schedule for build {stamp} at {line[1]} V")
        builds[key] = number(band[1]), number(band[2])
    return builds


def _circuit_ids(raw):
    match = re.fullmatch(r"([A-Za-z_]*)(\d{1,6})(?:\s*[-–—]\s*([A-Za-z_]*)(\d{1,6}))?", raw)
    if not match:
        return set()
    prefix, first, end_prefix, last = match.groups()
    if end_prefix and prefix != end_prefix:
        return set()
    start, stop = int(first), int(last or first)
    if not 0 <= stop - start < 256:
        return set()
    return {(prefix.casefold(), index) for index in range(start, stop + 1)}


def _register_units(reading):
    headers = reading.matches(
        r"(?m)^(?=[^\r\n]*\bcircuits?\b)(?=[^\r\n]*\bbay\b)"
        r"(?=[^\r\n]*\bac[_\s-]line[_\s-]([^\s,;|\"]+))"
        r"(?=[^\r\n]*\bhot[_\s-]loop[_\s-]([^\s,;|\"]+))[^\r\n]+"
    )
    if len(headers) == 1 and headers[0][1] == "V":
        try:
            return quantity("1 " + headers[0][2], "ohm")
        except ValueError:
            pass
    reading.issues.append("Specify AC line V and hot loop mOhm or Ohm with unambiguous SI prefixes")
    return None


def circuit_groups(reading, book, identity, bays, rows_per_bay, trackers):
    builds = _builds(book)
    register = identity["register"]
    scale = _register_units(reading)
    rows = reading.table("signed circuit register", {
        "register": {"register", "register id"}, "entry": {"entry", "entry id"},
        "bay": {"bay"}, "cabinet": {"cabinet", "converter"}, "stamp": {"build stamp", "build code"},
        "line": {"ac line v"}, "circuits": {"circuits", "circuit"},
        "loop": {"hot loop " + suffix for suffix in ("mohm", "mω", "milliohm", "milliohms", "ohm", "ohms", "ω")},
        "premises": {"premises", "site id"}, "signed": {"signed date", "date signed"},
    }, optional=("signed",))
    if not scale or not register:
        return []
    if len(rows) > 256 or any(row["premises"] != identity["premises"] for row in rows):
        reading.issues.append("Bind at most 256 circuit groups to the order premises")
        return []
    if rows and "signed" in rows[0]:
        try:
            signed, = {date.fromisoformat(row["signed"]) for row in rows}
            identity["register_signed_date"] = signed.isoformat()
        except ValueError:
            reading.issues.append("Identify one valid signing date for the controlling register")

    entries = set()
    assignments = {}
    circuits = defaultdict(set)
    totals = Counter()
    groups = []
    for row in rows:
        entry, bay, cabinet = row["entry"], row["bay"], row["cabinet"]
        if row["register"] != register or not all(row.values()) or entry.casefold() in entries:
            reading.issues.append(f"Missing, duplicate or unsigned circuit entry in register {register}")
            continue
        entries.add(entry.casefold())
        if not all(re.fullmatch(DECIMAL, row[key]) for key in ("line", "loop")) or number(row["loop"]) < 0:
            reading.issues.append(f"{entry}: invalid AC voltage or hot loop resistance")
            continue
        stamp, line = row["stamp"], number(row["line"])
        band = builds.get((stamp, line))
        if band is None:
            reading.issues.append(f"{entry}: no continuous-duty band for fitted build {stamp} at {row['line']} V")
            continue
        ids = _circuit_ids(row["circuits"])
        if not ids or circuits[cabinet.casefold()].intersection(ids):
            reading.issues.append(f"{entry}: invalid or overlapping circuit range on {cabinet}")
            continue
        fitted = cabinet, bay, stamp, line
        if assignments.setdefault(cabinet.casefold(), fitted) != fitted:
            reading.issues.append(f"Conflicting bay or build assignments for cabinet {cabinet}")
            continue
        circuits[cabinet.casefold()].update(ids)
        totals[bay] += len(ids)
        groups.append(CircuitGroup(entry, bay, cabinet, row["circuits"], len(ids), stamp, line,
                                   band, number(row["loop"]) * scale))
    if bays is not None and (len(totals) != bays or len({bay.casefold() for bay in totals}) != bays):
        reading.issues.append("Registered bays do not cover the declared handover")
    for bay, occupied in totals.items():
        if rows_per_bay is not None and occupied != rows_per_bay:
            reading.issues.append(f"{bay}: circuit count does not match occupied rows")
    for cabinet, used in circuits.items():
        if trackers is not None and len(used) > trackers:
            reading.issues.append(f"{assignments[cabinet][0]}: insufficient independent trackers for registered circuits")
    return sorted(groups, key=lambda group: group.entry.casefold())
