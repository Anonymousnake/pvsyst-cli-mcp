"""Read signed sight ratios and low-front-edge surveys without losing citations."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from ._beam_geometry import Station
from ._constraint_text import DECIMAL, Reading, number


_CODE = r"([a-z0-9](?:[a-z0-9_./-]{0,48}[a-z0-9])?)(?![a-z0-9_/-]|\.[a-z0-9])"
_PLANT = r"(?m)^\s*([^|\n]{1,100}?)\s*\|\s*"
_SCHEDULE = r"\bplant\s+schedule\b"
_CARD = rf"(?m)(?:^|\|)\s*assembly card\s+{_CODE}[^\S\n]*(?:$|\|)"
_RIGHT = (r"\b(?:(?:winter |direct[-\s])beam rights?|direct[-\s]beam access "
          r"(?:over|to|for) (?:the )?(?:entire|full) front)\b")


def _key(value):
    return " ".join(value.split()).casefold()


def _document(reading, label, pattern):
    texts = [text for text in reading.texts if re.search(pattern, text.text, re.I)]
    if len(texts) != 1:
        reading.issues.append(f"Identify one controlling {label}")
    return Reading(texts)


def documents(reading):
    if not reading.matches(_RIGHT) and not any(
        re.search(r"\bdelivery\s+rider\b", text.text, re.I)
        and re.search(r"\bstations\s+of\s+the\s+low\s+front\s+edge\b", text.text, re.I)
        for text in reading.texts
    ):
        return None
    return (_document(reading, "plant schedule", _PLANT + _SCHEDULE),
            _document(reading, "assembly card", _CARD),
            _document(reading, "beam rider", _RIGHT))


def _scope(schedule, card, rider):
    plant = schedule.unique("plant name", _PLANT + _SCHEDULE, str.strip)
    holding = schedule.unique("holding reference", rf"\bholding {_CODE}", str.upper)
    for part, label in ((card, "assembly card"), (rider, "rider")):
        name = part.unique(f"{label} plant", _PLANT + r"holding\b", str.strip)
        reference = part.unique(f"{label} holding", rf"\bholding {_CODE}", str.upper)
        if _key(name or "") != _key(plant or "") or reference != holding:
            part.issues.append(f"The {label} does not match the scheduled plant and holding")
    return plant, holding


def _signed_rider(rider):
    heading = rider.unique("executed beam rider and date", (
        rf"(?m)^\s*{_CODE}\s*\|\s*(?:winter |direct[-\s])?beam rights?\s*\|\s*"
        r"(?:executed|signed)[^\S\n]+([^|\n]{1,40})$"), str.strip)
    if not heading:
        return None, None
    reference, value = heading
    try:
        words = value.lower().split()
        if len(words) == 3:
            months = "january february march april may june july august september october november december".split()
            executed = date(int(words[2]), months.index(words[1]) + 1, int(words[0]))
        else:
            executed = date.fromisoformat(value)
    except (ValueError, OverflowError):
        rider.issues.append("Invalid execution date on the beam rider")
        return reference.upper(), None
    return reference.upper(), executed.isoformat()


def _binding(schedule):
    records = ("production arrangement", "setting record", "assembly card", "delivery rider")
    clauses = schedule.matches(r"\b(?:production arrangement|setting record|assembly card|delivery rider)\b"
                               r"[^.]{0,140}\bare (?:all )?binding\b")
    if any(all(record in _key(clause[0]) for record in records) for clause in clauses):
        return True
    schedule.issues.append("Confirm that the arrangement, setting record, assembly and rider are all binding")
    return False


def authority(reading, schedule, card, rider):
    plant, holding = _scope(schedule, card, rider)
    issue = schedule.unique("plant schedule", rf"\bplant schedule {_CODE}", str.upper)
    revision = schedule.unique("execution issue", rf"\bexecution issue {_CODE}", str.upper)
    assembly = card.unique("assembly card reference", rf"\bassembly card {_CODE}", str.upper)
    released = card.unique("released assembly set", rf"\breleased set {_CODE}", str.upper)
    specified = schedule.unique("assembly reference in the arrangement", (
        rf"\b(?:each|every) row (?:is|uses) (?:a |the )?(?:complete )?{_CODE} assembly\b"), str.upper)
    if assembly != specified:
        reading.issues.append("The assembly card does not match the plant arrangement")
    book = schedule.unique("setting book reference", (
        rf"\b{_CODE} (?:holds|lists|records) the (?:end )?stations of the low front edge\b"), str.upper)
    contract = schedule.unique("delivery rider reference", rf"\bunder (?:delivery )?rider {_CODE}", str.upper)
    signed, executed_on = _signed_rider(rider)
    if signed != contract:
        reading.issues.append("The executed beam rider does not match the delivery reference")
    binding = _binding(schedule)
    delivery = schedule.require("single delivery under the rider", (
        r"\b(?:both|all) fields as (?:one|a single) delivery under (?:delivery )?rider\b"))
    acceptance = schedule.require("single plant acceptance", r"\b(?:one|single) plant acceptance certificate\b")
    substitutions = schedule.require("restriction on field substitutions", (
        r"\b(?:no field substitutions are delegated to (?:the )?crews|crews (?:may not|cannot) substitute fields)\b"))
    arrangement = schedule.require("owner reissue with setting record", (
        r"\bchange (?:of|to the) arrangement requires (?:an |the )?owner reissue with (?:the |its )?"
        r"(?:associated )?setting record\b|\bonly the owner may reissue the arrangement with the setting record\b"))
    replacement = schedule.require("rider replacement by both signatories", (
        r"\bchange (?:of|to the) delivery terms requires both signatories to replace the rider\b"
        r"|\bto amend the delivery terms,? both signatories must replace the rider\b"))
    for part in (schedule, card, rider):
        if part.matches(r"\b(?:withdrawn|superseded|obsolete|cancelled|revoked|unsigned|draft|not binding|"
                        r"not executed|not released|crews may substitute|only one signatory|"
                        r"(?:field )?substitutions are permitted|separate plant acceptance certificates|"
                        r"(?:no|not) (?:one|a single|single) plant acceptance certificate)\b"
                        r"|(?:\A|[.;\n])\s*field substitutions are delegated\b"):
            reading.issues.append("Contradictory or inactive beam release documents")
    return {"plant": plant, "holding": holding, "plant_schedule": issue, "execution_issue": revision,
            "assembly_card": assembly, "released_set": released, "station_book": book, "rider": contract,
            "executed_rider": signed, "executed_on": executed_on, "binding": binding, "single_delivery": delivery,
            "single_plant_acceptance": acceptance, "no_crew_substitutions": substitutions,
            "owner_reissue_with_setting_record": arrangement, "both_signatories_replace_rider": replacement}


def field_scope(schedule, card, surveys):
    expected = {_key(name) for name in surveys}
    names = schedule.unique("named production fields", (
        r"(?m)^\s*([^.|\n]{1,150}?) are (?:\d+|\w+) (?:fixed )?(?:ground )?fields\b"), _key)
    common = card.unique("assembly field coverage", r"\bcommon to ([^|.\n]{1,150})", _key)
    for scope in (names, common):
        if scope and {_key(name) for name in re.split(r",\s*(?:and\s+)?|\s+and\s+", scope)} != expected:
            schedule.issues.append("Production, assembly and surveyed field names do not agree")


def _book_scope(reading, rows, release):
    dates = set()
    for row in rows:
        if (row.get("book", "").upper() != release["station_book"]
                or row.get("holding", "").upper() != release["holding"]
                or _key(row.get("plant", "")) != _key(release["plant"] or "")):
            reading.issues.append("Setting book, plant or holding does not match the schedule")
        try:
            dates.add(date.fromisoformat(row.get("signed", "")).isoformat())
        except ValueError:
            reading.issues.append("Missing or invalid signed date on a setting record")
    release["station_signed_dates"] = sorted(dates)


def _scalar(cell):
    value = cell.translate(str.maketrans("−﹣－＋", "---+"))
    if not re.fullmatch(DECIMAL, value):
        raise ValueError("Invalid numeric cell")
    return number(value)


def directions(reading, expected):
    rows = reading.table("beam direction", {
        "name": {"sight", "direction", "witness", "sight name", "direction name"},
        "east": {"east", "true east"}, "north": {"north", "true north"}, "up": {"up", "local up"},
    })
    if len(rows) > 64 or (expected is not None and len(rows) != expected):
        reading.issues.append("Check the number of witness directions against the beam schedule")
        return {}
    result = {}
    labels = set()
    for row in rows:
        name = row["name"]
        if not name or len(name) > 80 or name.casefold() in labels:
            reading.issues.append("Missing or duplicate beam direction name")
            continue
        labels.add(name.casefold())
        try:
            vector = tuple(_scalar(row[key]) for key in ("east", "north", "up"))
        except ValueError:
            reading.issues.append(f"Invalid east/north/up ratios for {name}")
            continue
        if vector[2] <= 0:
            reading.issues.append(f"Sight {name} is not above the horizon")
            continue
        result[name] = vector
    return result


@dataclass(frozen=True)
class Survey:
    strips: str
    first: Station
    last: Station

    @property
    def grade(self):
        return (self.last.elevation_m - self.first.elevation_m) / (self.last.south_m - self.first.south_m)


def _survey(reading, name, entries, row_count, south_pitch, strip_count):
    strips = {label for label, station in entries}
    if len(strips) != 1 or not all(strips):
        reading.issues.append(f"Missing or conflicting strip coverage for {name}")
        return None
    label, = strips
    interval = re.fullmatch(r"([^\d]*)(\d{1,6})\s*[-–]\s*([^\d]*?)(\d{1,6})", label)
    if interval:
        if (interval[3] and interval[1] != interval[3]) or int(interval[4]) - int(interval[2]) + 1 != strip_count:
            reading.issues.append(f"Strip range does not match the layout for {name}")
    elif strip_count != 1 and _key(label) not in {"all", "all strips"}:
        reading.issues.append(f"Unverified strip range for {name}")
    stations = sorted((station for label, station in entries), key=lambda station: station.row)
    first, last = stations[0], stations[-1]
    if len(stations) < 2 or first.row != 1 or last.row != row_count:
        reading.issues.append(f"Check the first and last production row stations for {name}")
        return None
    if len({station.row for station in stations}) != len(stations):
        reading.issues.append(f"Duplicate row stations for {name}")
        return None
    if south_pitch is None or any(station.south_m - first.south_m != south_pitch * (station.row - 1)
                                  for station in stations):
        reading.issues.append(f"Row station distances disagree with the signed pitch for {name}")
        return None
    survey = Survey(label, first, last)
    if any(station.elevation_m - first.elevation_m != survey.grade * (station.south_m - first.south_m)
           for station in stations[1:-1]):
        reading.issues.append(f"Low-edge elevations do not follow one grade in {name}")
        return None
    return survey


def stations(reading, row_count, south_pitch, strip_count, release):
    rows = reading.table("low-edge station", {
        "book": {"book", "book id", "setting book"}, "holding": {"holding", "holding id"},
        "plant": {"plant", "plant name"}, "signed": {"signed date", "date signed"},
        "field": {"field", "field name"}, "strips": {"strips", "strip range", "strip ids"},
        "row": {"row number", "row", "row no"},
        "south": {"south m", "southing m", "south (m)", "southing (m)"},
        "level": {"low front edge elevation m", "low front edge elevation (m)",
                  "low edge elevation m", "low edge elevation (m)"},
    }, optional=("book", "holding", "plant", "signed"))
    _book_scope(reading, rows, release)
    grouped = defaultdict(list)
    for row in rows:
        name = row["field"]
        if not name or len(name) > 80 or len(row["strips"]) > 100 or not re.fullmatch(r"\d{1,6}", row["row"]):
            reading.issues.append("Invalid field, strip or row identifier in the station register")
            continue
        try:
            station = Station(int(row["row"]), _scalar(row["south"]), _scalar(row["level"]))
        except ValueError:
            reading.issues.append(f"Invalid southing or low-edge elevation for {name}")
            continue
        grouped[name].append((row["strips"], station))
    if len(grouped) > 32 or len({name.casefold() for name in grouped}) != len(grouped):
        reading.issues.append("Too many or ambiguous fields in the station register")
        return {}
    result = {}
    for name, entries in grouped.items():
        survey = _survey(reading, name, entries, row_count, south_pitch, strip_count)
        if survey:
            result[name] = survey
    return result
