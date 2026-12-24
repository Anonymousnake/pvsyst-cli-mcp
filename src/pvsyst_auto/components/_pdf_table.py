"""Layout-aware multi-column PDF text extractor and priority page selector."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

_MISSING_PYPDF_MSG = (
    "PDF datasheet extraction requires the optional 'pdf' extra: "
    'pip install "pvsyst-cli-mcp[pdf]" (or pass extracted text via datasheet_text)'
)

_WIDE_GAP = re.compile(r"[ \t]{3,}")
_DOUBLE_SPACE = re.compile(r"[ \t]{2,}")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_PURE_NUM = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")
_BARE_UNIT = re.compile(
    r"^(?:Wp?|kWp?|k?VA|V(?:ac|dc)?|A|%|%/°?C|%/℃|kg|mm|m|Ah|kWh|mOhm|mΩ)$",
    re.I,
)
_CELL_SIGNAL = re.compile(
    r"(?:\d|\b(?:stc|noct|nmot|bnpi|bstc|model|type|unit|parameter|pmax|vmp|imp|voc|isc|mppt|ac|dc)\b"
    r"|[:：%/°℃]|型号|功率|电压|电流|效率|测试条件)",
    re.I,
)
_PROSE_JOINERS = (
    " the", " a", " an", " of", " to", " for", " with", " in", " on",
    " at", " by", " and", " or", " that", " is", " are", " as", " from",
)
_PRIORITY_GROUPS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:stc|pmax|vmp|imp|voc|isc)\b|最大功率|开路电压|短路电流", re.I),
    re.compile(r"\b(?:mppt|vabsmax|voutconv|efficmax|rated\s+ac|nominal\s+ac|max\.?\s+(?:dc\s+)?input\s+voltage)\b|额定|最高效率", re.I),
    re.compile(r"\b(?:dimensions|weight|bifaciality|temp(?:erature)?\.?\s+coeff)\b|尺寸|重量|双面率|温度系数", re.I),
    re.compile(r"\b(?:model|module\s+type|electrical\s+characteristics|technical\s+data)\b|型号|电气参数|技术参数", re.I),
)


def _alnum_count(text: str) -> int:
    return sum(ch.isalnum() for ch in text)


def _sanitize_control_chars(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n")
    return _CONTROL_RE.sub(" ", text)


def _merge_split_units(chunks: list[str]) -> list[str]:
    merged: list[str] = []
    idx = 0
    while idx < len(chunks):
        curr = chunks[idx]
        if (
            idx + 1 < len(chunks)
            and _PURE_NUM.match(curr)
            and _BARE_UNIT.match(chunks[idx + 1])
        ):
            merged.append(f"{curr} {chunks[idx + 1]}")
            idx += 2
            continue
        merged.append(curr)
        idx += 1
    return merged


def _looks_like_justified_prose(chunks: list[str], gaps: list[int]) -> bool:
    max_gap = max(gaps) if gaps else 0
    if len(chunks) == 2:
        left, right = chunks[0], chunks[1]
        if left[-1].islower() and right[0].islower():
            if (
                max_gap <= 4
                or len(left.split()) >= 6
                or left.rstrip().lower().endswith(_PROSE_JOINERS)
            ):
                return True
        if left.endswith((",", ";")) and right[0].islower() and max_gap <= 4:
            return True
        return False
    return (
        max_gap == 3
        and not any(_CELL_SIGNAL.search(c) for c in chunks)
        and all(c[0].islower() for c in chunks[1:])
        and all(c[-1].islower() for c in chunks[:-1])
    )


def _compact_layout_line(raw_line: str) -> str:
    line = raw_line.strip()
    if not line:
        return ""
    if not _WIDE_GAP.search(line):
        return _DOUBLE_SPACE.sub(" ", line)
    gaps = [len(m.group(0)) for m in _WIDE_GAP.finditer(line)]
    chunks = [_DOUBLE_SPACE.sub(" ", part.strip()) for part in _WIDE_GAP.split(line)]
    chunks = [c for c in chunks if c]
    if len(chunks) < 2:
        return chunks[0] if chunks else ""
    chunks = _merge_split_units(chunks)
    if len(chunks) < 2:
        return chunks[0]
    if _looks_like_justified_prose(chunks, gaps):
        return " ".join(chunks)
    cleaned = [c.strip("| ") or c for c in chunks]
    return " | ".join(cleaned)


def _compact_layout_page(text: str) -> str:
    clean = _sanitize_control_chars(text)
    out: list[str] = []
    prev_blank = True
    for raw_line in clean.splitlines():
        compacted = _compact_layout_line(raw_line)
        if not compacted:
            if not prev_blank:
                out.append("")
                prev_blank = True
            continue
        out.append(compacted)
        prev_blank = False
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def _extract_page_text(page: Any) -> tuple[str, bool]:
    """Return (text, used_layout). Falls back to plain text on TypeError or lower alnum coverage."""
    try:
        layout_text = page.extract_text(extraction_mode="layout") or ""
    except TypeError:
        return (page.extract_text() or ""), False
    try:
        plain_text = page.extract_text() or ""
    except Exception:
        plain_text = ""
    if _alnum_count(layout_text) < _alnum_count(plain_text):
        return plain_text, False
    return layout_text, True


def extract_pdf_layout_text(path: Path, max_pages: int = 20) -> tuple[str, dict[str, Any]]:
    """Extract layout-aware multi-column text from a digital PDF via optional pypdf."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(_MISSING_PYPDF_MSG) from exc

    reader = PdfReader(str(path))
    n_pages = len(reader.pages)
    pages_parsed = min(n_pages, max_pages)
    page_texts: list[str] = []
    page_alnum_counts: list[int] = []
    page_char_counts: list[int] = []
    used_layout_flags: list[bool] = []
    for i in range(pages_parsed):
        raw_text, used_layout = _extract_page_text(reader.pages[i])
        compacted = _compact_layout_page(raw_text)
        page_texts.append(compacted)
        page_alnum_counts.append(_alnum_count(compacted))
        page_char_counts.append(len(compacted))
        used_layout_flags.append(used_layout)

    joined = "\n\n".join(page_texts)
    meta: dict[str, Any] = {
        "extraction_mode": "layout" if any(used_layout_flags) else "default",
        "pages": n_pages,
        "pages_parsed": pages_parsed,
        "page_alnum_counts": page_alnum_counts,
        "page_char_counts": page_char_counts,
    }
    return joined, meta


def _split_pages(text: str, page_char_counts: list[int]) -> list[str]:
    if not page_char_counts:
        return [text]
    pages: list[str] = []
    pos = 0
    for idx, count in enumerate(page_char_counts):
        if idx > 0:
            pos += 2  # "\n\n" page separator
        if pos > len(text) or pos + count > len(text):
            return [text]
        pages.append(text[pos : pos + count])
        pos += count
    return pages if pos == len(text) else [text]


def _score_page(page: str, *, model: str | None, excerpts: tuple[str, ...]) -> int:
    score = 0
    if model and model.strip() and model.strip().casefold() in page.casefold():
        score += 100
    for ex in dict.fromkeys(excerpts):
        if ex and ex in page:
            score += 35
    for pat in _PRIORITY_GROUPS:
        if pat.search(page):
            score += 12
    pipe_lines = sum(1 for ln in page.splitlines() if " | " in ln)
    score += min(pipe_lines * 2, 20)
    return score


def _trim_at_newline(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    if budget <= 0:
        return ""
    cut = text.rfind("\n", 0, budget + 1)
    if cut >= budget // 2:
        return text[:cut].rstrip()
    return text[:budget]


def _window_large_page(page: str, budget: int, *, model: str | None, excerpts: tuple[str, ...]) -> str:
    anchors = [page.find(ex) for ex in excerpts if ex and page.find(ex) >= 0]
    if model and model.strip():
        pos = page.casefold().find(model.strip().casefold())
        if pos >= 0:
            anchors.append(pos)
    if not anchors:
        return _trim_at_newline(page, budget)
    start = max(0, min(anchors) - 200)
    if start > 0:
        nl = page.find("\n", max(0, start - 200), start + 1)
        start = (nl + 1) if nl >= 0 else start
    if len(page) - start <= budget:
        return page[start:]
    return _trim_at_newline(page[start:], budget)


def prioritize_pdf_text(
    text: str,
    page_char_counts: list[int],
    *,
    max_chars: int = 24000,
    model: str | None = None,
    excerpts: tuple[str, ...] = (),
) -> str:
    """Keep electrical/mechanical/model pages within max_chars instead of blind truncation."""
    if len(text) <= max_chars:
        return text
    pages = _split_pages(text, page_char_counts)
    scored = sorted(
        ((idx, _score_page(page, model=model, excerpts=excerpts)) for idx, page in enumerate(pages)),
        key=lambda item: (-item[1], item[0]),
    )
    chosen: dict[int, str] = {}
    used = 0
    for idx, _score in scored:
        page = pages[idx]
        sep = 2 if chosen else 0
        if used + sep + len(page) <= max_chars:
            chosen[idx] = page
            used += sep + len(page)

    if not chosen:
        best_idx = scored[0][0]
        chosen[best_idx] = _window_large_page(pages[best_idx], max_chars, model=model, excerpts=excerpts)
        used = len(chosen[best_idx])
    else:
        remaining = max_chars - used - 2
        if remaining >= 256:
            omitted = [idx for idx in range(len(pages)) if idx not in chosen and pages[idx]]
            if omitted:
                prefix = _trim_at_newline(pages[omitted[0]], remaining)
                if prefix:
                    chosen[omitted[0]] = prefix

    ordered = [chosen[idx] for idx in sorted(chosen)]
    result = "\n\n".join(ordered)
    return result[:max_chars]
