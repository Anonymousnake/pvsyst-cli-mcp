"""Byte-bound, in-memory format extraction. Reconciliation is a separate operation."""

from hashlib import sha256

from ..domain import ExtractionBatch, Source, require
from .commercial import settlement_terms
from .equipment import certificate
from .layout import geometry
from .pdf import extract_cells, text_layer
from .sheets import labels
from .tables import read_rows
from .text import records
from .tokens import Evidence, Token


def extract(data: bytes, *, source: Source, kind: str, scope: str) -> ExtractionBatch:
    require(type(data) is bytes and type(source) is Source, 'expected bytes and source')
    require(sha256(data).hexdigest() == source.sha256, 'source_sha256_mismatch')
    require(type(kind) is str and kind in ('text', 'csv', 'homeruns', 'offer', 'permit', 'roof',
                                         'pdf', 'dxf', 'commercial', 'certificate'), 'unsupported_kind')
    if kind == 'pdf':
        return extract_cells(text_layer(data), source=source, scope=scope)
    book = Evidence(source, scope)
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError as error:
        raise ValueError('expected_utf8_text') from error
    require('\x00' not in text, 'expected_text_not_binary')
    if kind == 'dxf':
        geometry(book, text)
    elif kind == 'certificate':
        certificate(book, labels(text))
    elif kind == 'text' or labelled_document(text):
        if 'Signed owner settlement contract ' in text:
            settlement_terms(book, text)
        rows = ((Token(line, f'line:{index}'),) for index, line in enumerate(text.splitlines(), 1))
        read_rows(book, rows, kind)
    else:
        read_rows(book, records(text), kind)
    return book.batch()


def labelled_document(text):
    first = next((line for line in text.splitlines() if line.strip()), '')
    return (':' in first or '=' in first) and not any(symbol in first for symbol in (',', '\t', '|'))
