"""Bounded native object header parsing and direct simulation date checks."""
import re
from datetime import datetime

MET_HEADER_LIMIT = 256 * 1024
_NATIVE_KEYS = ("DateDebF", "DateFinF")
_ALIAS_KEYS = ("BegDate", "EndDate")
_NATIVE_FORMATS = ("%d/%m/%y %H:%M", "%d/%m/%Y %H:%M")
_EXPLICIT_DATE = re.compile(r"(?:[0-9]{2}|[0-9]{4})\.[0-9]{2}\.[0-9]{2}")


def read_object_prefix(path, limit=MET_HEADER_LIMIT):
    """Parse owning Key=Value declarations from the leading prefix of a PVsyst object file."""
    with path.open("rb") as stream:
        data = stream.read(limit)
    segments, section, stop = {"root": {}, "SiteMet": {}}, "root", None
    for index, raw_line in enumerate(data.split(b"\n"), start=1):
        line = raw_line[3:].rstrip(b"\r") if index == 1 and raw_line.startswith(b"\xef\xbb\xbf") else raw_line.rstrip(b"\r")
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = line.decode("cp1252")
            except UnicodeDecodeError:
                stop = {"line": index, "reason": "undecodable data"}
                break
        if any(ord(c) < 32 and c != "\t" for c in text):
            stop = {"line": index, "reason": "binary or control data"}
            break
        text = text.strip()
        if not text:
            continue
        if text.startswith("End of PVObject"):
            if text.split()[-1] == "pvMeteo":
                stop = {"line": index, "reason": "end of the pvMeteo object"}
                break
            section = "root"
            continue
        if "=" not in text:
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", text) and text != "EndTags":
                segments[section].setdefault(text, []).append({"line": index, "value": ""})
                continue
            stop = {"line": index, "reason": "first non owning-field line: " + text[:60]}
            break
        key, _, value = text.partition("=")
        key, value = key.strip(), value.strip()
        if key == "PVObject_":
            continue
        if key.startswith("PVObject_"):
            if key.startswith("PVObject_SiteMet"):
                section = "SiteMet"
                continue
            stop = {"line": index, "reason": "unknown nested object, not treated as an owning field: " + key[:60]}
            break
        if key.startswith("VarMeteo, list of"):
            stop = {"line": index, "reason": "start of the measured value lists, after the declarations"}
            break
        segments[section].setdefault(key, []).append({"line": index, "value": value})
    return segments, stop


def declared_fields(segments, section, wanted):
    return {k: entries for k, entries in segments.get(section, {}).items() if k in wanted}


def parse_met_dates(segments, keys=_NATIVE_KEYS, formats=_NATIVE_FORMATS):
    """Parse unique, root-level declarations; annual callers retain diagnostics."""
    fields = declared_fields(segments, "root", keys)
    issues, warnings = [], []
    dates = {}
    for key in keys:
        entries = fields.get(key, ())
        if len(entries) > 1:
            issues.append(f"Native MET declares {key} more than once")
            continue
        if not entries:
            warnings.append(f"Native MET {key} is missing; annual coverage remains unverified")
            continue
        for fmt in formats:
            try:
                dates[key] = datetime.strptime(entries[0]["value"], fmt)
                break
            except ValueError:
                continue
        if key not in dates:
            warnings.append(f"Native MET {key} format is unreadable; annual coverage remains unverified")
    return fields, dates, issues, warnings


def has_explicit_year(value):
    return bool(value and _EXPLICIT_DATE.fullmatch(value))


def validate_direct_run_met_dates(met_path, met_name, *, start_date=None, end_date=None):
    """Only disprove explicit calendar dates; native runs may use partial years."""
    requested = {}
    for field, value in (("start_date", start_date), ("end_date", end_date)):
        if not has_explicit_year(value):
            continue
        # Same %y pivot as native.cli.preflight_run_simulation (1969-2068).
        fmt = "%y.%m.%d" if len(value) == 8 else "%Y.%m.%d"
        try:
            requested[field] = (value, datetime.strptime(value, fmt).date())
        except ValueError:
            raise ValueError(f"Invalid calendar date: {value}") from None
    if not requested:
        return

    try:
        segments, _ = read_object_prefix(met_path)
    except OSError:
        return  # Native preflight owns file access; missing evidence is not a mismatch.
    root = segments["root"]
    keys, formats = _NATIVE_KEYS, _NATIVE_FORMATS
    if any(key in root for key in _ALIAS_KEYS):
        if any(key in root for key in _NATIVE_KEYS):
            return  # Mixed declaration families are ambiguous.
        keys = _ALIAS_KEYS
        formats += ("%d/%m/%Y", "%Y-%m-%d", "%Y.%m.%d", "%Y-%m-%d %H:%M")
    _, dates, _, _ = parse_met_dates(segments, keys, formats)
    if len(dates) != 2 or dates[keys[0]] > dates[keys[1]]:
        return
    first, last = (dates[key].date() for key in keys)
    for field, (value, day) in requested.items():
        if not first <= day <= last:
            raise ValueError(
                f"{field}={value} is outside the declared MET range for {met_name}: "
                f"{first} through {last}. Use a date in that range, omit the date, or use MM.DD."
            )
