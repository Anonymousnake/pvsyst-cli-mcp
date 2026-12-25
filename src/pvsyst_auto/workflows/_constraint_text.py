"""Read constraint clauses and headed tables without losing source coordinates."""
from __future__ import annotations

import csv
import re
from bisect import bisect_right
from fractions import Fraction


DECIMAL = r"[+-]?(?:\d{1,3}(?:,\d{3}){1,3}|\d{1,10})(?:\.\d{1,12})?"
NUMBER = rf"({DECIMAL})"
_WORDS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
          "fifteen sixteen seventeen eighteen nineteen twenty").split()
COUNT = rf"((?a:\d{{1,6}}|{'|'.join(_WORDS)}))"


def number(value):
    return Fraction(value.replace(",", ""))


def count(value):
    return int(value) if value.isdecimal() else _WORDS.index(value.lower())


def _cells(text, separator):
    if separator:
        return [cell.strip() for cell in next(csv.reader([text], delimiter=separator, strict=True))]
    return re.split(r"\s{2,}|\t", text.strip())


class SourceText:
    def __init__(self, source, block):
        self.source = source
        self.text = block.text.translate(str.maketrans("−–—﹣－＋", "-----+"))
        self.lines = block.text.splitlines()
        self.starts = [0]
        for line in block.text.splitlines(keepends=True):
            self.starts.append(self.starts[-1] + len(line))

    def evidence(self, index):
        entry = self.source.entry
        metadata = self.source.metadata()
        return {"source_id": entry["id"], "sha256": self.source.sha256, "line": index + 1,
                "quote": self.lines[index], "kind": entry.get("kind"),
                **({"group": entry["group"]} if entry.get("group") else {}),
                **{key: metadata[key] for key in ("revision", "stage", "locator") if key in metadata}}


class Reading:
    """Each assessment keeps its own cited lines and unresolved inputs."""

    def __init__(self, texts):
        self.texts = texts
        self._lines = {}
        self.issues = []

    def cite(self, text, index):
        if (text, index) not in self._lines and text.lines[index].strip():
            self._lines[text, index] = text.evidence(index)

    @property
    def evidence(self):
        return list(self._lines.values())

    def matches(self, pattern):
        regex = re.compile(pattern.replace(" ", r"\s+"), re.I)
        results = []
        for text in self.texts:
            for found in regex.finditer(text.text):
                first = bisect_right(text.starts, found.start()) - 1
                last = bisect_right(text.starts, found.end() - 1) - 1
                for index in range(first, last + 1):
                    self.cite(text, index)
                results.append(found)
        return results

    def unique(self, field, pattern, convert=number, *, required=True):
        values = {tuple(convert(part) for part in match.groups()) for match in self.matches(pattern)}
        if not values:
            if required:
                self.issues.append(f"Missing {field}")
            return None
        if len(values) > 1:
            self.issues.append(f"Conflicting {field}")
            return None
        result, = values
        return result[0] if len(result) == 1 else result

    def require(self, field, pattern):
        if not self.matches(pattern):
            self.issues.append(f"Missing {field}")
            return False
        return True

    def table(self, label, columns, *, optional=()):
        """Recognize a single table by semantics, not column order or file name."""
        tables = []
        for text in self.texts:
            for index, line in enumerate(text.lines):
                outside_units = re.sub(r"\([^()]*\)", "", line)
                separator = next((char for char in ("\t", "|", ";", ",") if char in outside_units), None)
                try:
                    header = _cells(line, separator)
                except csv.Error:
                    continue
                names = [re.sub(r"[_\s-]+", " ", cell).lower() for cell in header]
                positions = {key: [pos for pos, name in enumerate(names) if name in aliases]
                             for key, aliases in columns.items()}
                if not all(items for key, items in positions.items() if key not in optional):
                    continue
                positions = {key: items for key, items in positions.items() if items}
                self.cite(text, index)
                rows = []
                tables.append(rows)
                if any(len(items) != 1 for items in positions.values()):
                    self.issues.append(f"Ambiguous {label} columns")
                    continue
                for offset in range(index + 1, len(text.lines)):
                    body = text.lines[offset]
                    if not body.strip():
                        if getattr(text.source, "format", None) == "csv":
                            continue
                        break
                    self.cite(text, offset)
                    try:
                        values = _cells(body, separator)
                    except csv.Error:
                        values = []
                    if len(values) != len(names):
                        self.issues.append(f"Invalid {label} row")
                        rows.clear()
                        break
                    rows.append({key: values[items[0]] for key, items in positions.items()})
        if len(tables) > 1:
            self.issues.append(f"Multiple {label} tables; identify the controlling issue")
        elif not tables or not tables[0]:
            self.issues.append(f"Missing {label} rows")
        else:
            return tables[0]
        return []
