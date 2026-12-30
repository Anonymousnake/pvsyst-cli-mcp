"""Resolve exact, one-based citations and partition the extracted UTF-8 views."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from hashlib import sha256

from ..domain import Anchor, BlockDisposition, SourceBlock, require


_NUMERIC = "0123456789."


def _quote_position(text, quote, occurrence):
    require(type(quote) is str and quote.strip(), "anchor_invalid: empty quote")
    require(occurrence is None or type(occurrence) is int and occurrence > 0, "anchor_invalid: occurrence")
    start = text.find(quote)
    require(start >= 0, "anchor_invalid: quote not found")
    if occurrence is None:
        require(text.find(quote, start + 1) < 0, "anchor_invalid: ambiguous quote")
    else:
        for _ in range(1, occurrence):
            start = text.find(quote, start + 1)
            require(start >= 0, "anchor_invalid: occurrence not found")
    end = start + len(quote)
    if quote[0] in _NUMERIC and start:
        require(text[start - 1] not in _NUMERIC, "anchor_invalid: cropped number")
    if quote[-1] in _NUMERIC and end < len(text):
        require(text[end] not in _NUMERIC, "anchor_invalid: cropped number")
    return start


def resolve_anchor(spec: Mapping, blocks: tuple[SourceBlock, ...], block_texts: Mapping[int, str]) -> Anchor:
    require(isinstance(spec, Mapping) and set(spec) <= {"block", "quote", "occurrence"}, "anchor_invalid")
    number = spec.get("block")
    require(type(number) is int and 1 <= number <= len(blocks), "anchor_invalid: unknown block")
    block = blocks[number - 1]
    require(block.block_id == number and number in block_texts, "anchor_invalid: unknown block")
    if "quote" not in spec:
        require("occurrence" not in spec, "anchor_invalid: occurrence requires quote")
        return Anchor(number, block.source_id, block.start_utf8, block.end_utf8, block.content_sha256, True)
    text, quote = block_texts[number], spec["quote"]
    require("occurrence" not in spec or spec["occurrence"] is not None, "anchor_invalid: occurrence")
    pos = _quote_position(text, quote, spec.get("occurrence"))
    start = block.start_utf8 + len(text[:pos].encode())
    data = quote.encode()
    return Anchor(number, block.source_id, start, start + len(data), sha256(data).hexdigest(), False)


def _segments(block, text, spans, machine):
    # Adjacent claims may share bytes. Keep all references, including nested citations.
    events = defaultdict(list)
    events[block.start_utf8] = []
    events[block.end_utf8] = []
    for span in spans:
        require(block.start_utf8 <= span.start_utf8 < span.end_utf8 <= block.end_utf8, "anchor_invalid")
        events[span.start_utf8].append((span, 1))
        events[span.end_utf8].append((span, -1))
    data = text.encode()
    active = Counter()
    previous = block.start_utf8
    for point in sorted(events):
        if point > previous:
            if active:
                yield _segment(block.block_id, previous, point, active)
            elif machine:
                yield BlockDisposition(block.block_id, "machine_decoded", previous, point, ())
            else:
                uncovered = data[previous - block.start_utf8:point - block.start_utf8]
                snippet = uncovered.decode().strip()
                preview = snippet[:32] + ("..." if len(snippet) > 32 else "")
                require(not snippet, f"coverage_incomplete: block {block.block_id} uncovered {preview!r}")
        for span, change in events[point]:
            active[span] += change
            if not active[span]:
                del active[span]
        previous = point


def _segment(number, start, end, active):
    others = [span for span in active if span.kind != "claimed"]
    if others:
        require(sum(active.values()) == 1, "coverage_incomplete: overlapping dispositions")
        return others[0]
    refs = tuple(sorted({key for span in active for key in span.ref_ids}))
    return BlockDisposition(number, "claimed", start, end, refs)


def partition(blocks, texts, machine_sources, claims, remaining) -> tuple[BlockDisposition, ...]:
    """Only substantive claim citations cover bytes. An instrument header cannot mask an omission."""
    by_block = defaultdict(list)
    for claim in claims:
        for anchor in claim.anchors:
            by_block[anchor.block_id].append(BlockDisposition(
                anchor.block_id, "claimed", anchor.start_utf8, anchor.end_utf8, (claim.claim_id,)))
    for item in remaining:
        require(blocks[item.block_id - 1].source_id not in machine_sources, "machine block already accounted for")
        by_block[item.block_id].append(item)
    return tuple(part for block in blocks
                 for part in _segments(block, texts[block.block_id], by_block[block.block_id],
                                       block.source_id in machine_sources))
