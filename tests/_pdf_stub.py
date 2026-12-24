"""Pure-Python fallback pypdf.PdfReader stub for clean CI environments without [pdf] extra.

When real `pypdf` is installed, `ensure_pypdf_or_stub()` is a complete no-op so all tests
exercise real `pypdf.PdfReader`. When optional `pypdf` is absent (e.g. base-wheel CI runners),
this lightweight parser reads the positioned `Tm`/`Td`/`Tj` text streams and `/ToUnicode`
CMap tables produced by the unit-test PDF builders so every test executes with zero skips.
Fixtures use one font per document and one uncompressed content stream per page.
Use real pypdf for documents outside that subset.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import re
import sys
import types
from unittest.mock import patch


_OBJ_RE = re.compile(rb"(\d+)\s+0\s+obj\s*(.*?)\s*endobj", re.S)
_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
_BFCHAR_RE = re.compile(r"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>")
_TOKEN_RE = re.compile(
    r"1\s+0\s+0\s+1\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+Tm"
    r"|(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+Td"
    r"|\(((?:\\.|[^\\)])*)\)\s*Tj"
    r"|<([0-9A-Fa-f]+)>\s*Tj"
)


def _unescape_pdf_str(raw: str) -> str:
    return raw.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")


def _decode_hex_text(hex_str: str, cmap: dict[str, str]) -> str:
    chars = []
    for i in range(0, len(hex_str), 4):
        code = hex_str[i : i + 4].upper()
        chars.append(cmap.get(code, ""))
    return "".join(chars)


class _StubPage:
    def __init__(self, stream_text: str, cmap: dict[str, str]) -> None:
        self._items: list[tuple[float, float, str]] = []
        x, y = 0.0, 0.0
        for m in _TOKEN_RE.finditer(stream_text):
            if m.group(1) is not None:
                x, y = float(m.group(1)), float(m.group(2))
            elif m.group(3) is not None:
                x += float(m.group(3))
                y += float(m.group(4))
            elif m.group(5) is not None:
                self._items.append((x, y, _unescape_pdf_str(m.group(5))))
            elif m.group(6) is not None:
                self._items.append((x, y, _decode_hex_text(m.group(6), cmap)))

    def extract_text(self, *, extraction_mode: str = "plain") -> str:
        if extraction_mode != "layout":
            return "\n".join(text for _, _, text in self._items)
        rows: dict[float, list[tuple[float, str]]] = defaultdict(list)
        for x, y, text in self._items:
            rows[round(y, 1)].append((x, text))
        out_lines: list[str] = []
        for y_key in sorted(rows.keys(), reverse=True):
            cells = sorted(rows[y_key], key=lambda item: item[0])
            line_parts: list[str] = []
            right = cells[0][0]
            for cx, text in cells:
                gap = max(0, round((cx - right) / 3.5))
                line_parts.append(" " * gap)
                line_parts.append(text)
                right = max(cx, right) + len(text) * 4.0
            out_lines.append("".join(line_parts))
        return "\n".join(out_lines)


class _StubPdfReader:
    def __init__(self, src) -> None:
        if isinstance(src, (str, Path)):
            raw = Path(src).read_bytes()
        elif hasattr(src, "read"):
            raw = src.read()
        else:
            raw = bytes(src)
        trailer = re.search(rb"(?m)^trailer\s*<<(.*?)>>", raw, re.S)
        self.is_encrypted = bool(trailer and re.search(rb"/Encrypt\s*(?:\d+\s+\d+\s+R\b|<<)", trailer[1]))
        objs: dict[int, bytes] = {int(m.group(1)): m.group(2) for m in _OBJ_RE.finditer(raw)}

        def stream(ref: bytes) -> str:
            match = _STREAM_RE.search(objs[int(ref)])
            if not match:
                raise ValueError("Expected an uncompressed PDF fixture stream")
            return match[1].decode("latin-1")

        dictionaries = [objs[oid].partition(b"stream")[0] for oid in sorted(objs)]
        refs = {ref for body in dictionaries for ref in re.findall(rb"/ToUnicode\s+(\d+)\s+0\s+R\b", body)}
        if len(refs) > 1:
            raise ValueError("PDF fixtures support only one ToUnicode map")
        cmap = {}
        if refs:
            for block in re.findall(r"beginbfchar(.*?)endbfchar", stream(refs.pop()), re.S):
                for code, uni in _BFCHAR_RE.findall(block):
                    cmap[code.upper()] = chr(int(uni, 16))
        self.pages = []
        for body in dictionaries:
            if re.search(rb"/Type\s*/Page(?=[\s/<>\[\]()]|$)", body):
                if re.search(rb"/Contents\s*\[", body):
                    raise ValueError("PDF fixtures support one content stream per page")
                content = re.search(rb"/Contents\s+(\d+)\s+0\s+R\b", body)
                self.pages.append(_StubPage(stream(content[1]) if content else "", cmap))


@contextmanager
def ensure_pypdf_or_stub():
    """Use real pypdf when installed; otherwise inject minimal test PdfReader stub."""
    if sys.modules.get("pypdf") is not None or importlib.util.find_spec("pypdf") is not None:
        yield
        return
    stub_mod = types.ModuleType("pypdf")
    stub_mod.PdfReader = _StubPdfReader  # type: ignore[attr-defined]
    with patch.dict(sys.modules, {"pypdf": stub_mod}):
        yield
