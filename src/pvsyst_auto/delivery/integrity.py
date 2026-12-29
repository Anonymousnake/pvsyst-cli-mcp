"""Check member bytes against the sealed study, not an untrusted checksum list."""

from hashlib import sha256
from io import BytesIO
from operator import attrgetter
import stat
import struct
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
import zlib

from ..domain import StudyArtifact, decode_record, require
from .archive import check_sizes
from .manifest import STUDY, check_names, documents


def _inventory(archive: ZipFile, data: bytes) -> dict[str, tuple[ZipInfo, memoryview]]:
    entries = archive.infolist()
    count = len(entries)
    directory_size = len(data) - archive.start_dir - 22
    require(struct.unpack_from("<4H2I", data, -18) == (0, 0, count, count, directory_size, archive.start_dir),
            "inconsistent ZIP directory")
    check_sizes({info.filename: info.file_size for info in entries})
    check_names(info.orig_filename for info in entries)
    members = {}
    view = memoryview(data)
    offset = 0
    for info in sorted(entries, key=attrgetter("header_offset")):
        kind = stat.S_IFMT(info.external_attr >> 16)
        require(info.orig_filename == info.filename and kind in (0, stat.S_IFREG)
                and not info.external_attr & 0x410, "unsafe handover member")
        require(info.compress_type in (ZIP_DEFLATED, ZIP_STORED) and not info.flag_bits & ~0x800,
                "unsupported handover encoding")
        require(info.compress_type != ZIP_STORED or info.compress_size == info.file_size, "wrong stored size")
        require(not info.extra and not info.comment, "unbound member metadata")
        header = info.FileHeader()
        require(info.header_offset == offset and data.startswith(header, offset), "inconsistent ZIP header")
        start = offset + len(header)
        offset = start + info.compress_size
        members[info.filename] = (info, view[start:offset])
    require(offset == archive.start_dir, "unbound ZIP data")
    return members


def _inflate(payload: memoryview):
    """Read the entire DEFLATE stream; ZipExtFile truncates at the claimed size."""
    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
    block = 1 << 16
    for offset in range(0, len(payload), block):
        pending = payload[offset:offset + block]
        while pending:
            chunk = decoder.decompress(pending, 1 << 20)
            require(not decoder.unused_data, "unbound data after compressed member")
            yield chunk
            pending = decoder.unconsumed_tail
    require(decoder.eof, "incomplete compressed member")


def _checked_chunks(info: ZipInfo, payload: memoryview):
    chunks = (payload,) if info.compress_type == ZIP_STORED else _inflate(payload)
    size = 0
    checksum = 0
    for chunk in chunks:
        size += len(chunk)
        require(size <= info.file_size, "excess handover member data")
        checksum = zlib.crc32(chunk, checksum)
        yield chunk
    require(size == info.file_size and checksum == info.CRC, "corrupt handover member")


def _verify(members: dict[str, tuple[ZipInfo, memoryview]]) -> StudyArtifact:
    sealed = b"".join(_checked_chunks(*members[STUDY]))
    artifact = decode_record(sealed)
    require(type(artifact) is StudyArtifact, "expected sealed StudyArtifact")
    expected = documents(artifact)
    names = expected.keys() | {asset.name for asset in artifact.assets}
    require(members.keys() == names, "missing or unbound handover member")
    for name, content in expected.items():
        require(members[name][0].file_size == len(content), "handover projection mismatch: " + name)
        observed = sealed if name == STUDY else b"".join(_checked_chunks(*members[name]))
        require(observed == content, "handover projection mismatch: " + name)
    for asset in artifact.assets:
        digest = sha256()
        for chunk in _checked_chunks(*members[asset.name]):
            digest.update(chunk)
        require(digest.hexdigest() == asset.sha256, "changed handover asset")
    return artifact


def verify_archive(data: bytes) -> StudyArtifact:
    require(type(data) is bytes, "expected handover ZIP bytes")
    require(data[-22:-18] == b"PK\x05\x06" and data[-2:] == b"\0\0", "invalid handover ZIP ending")
    try:
        with ZipFile(BytesIO(data)) as archive:
            require(not archive.comment, "unbound ZIP comment")
            return _verify(_inventory(archive, data))
    except (BadZipFile, EOFError, OSError, RuntimeError, struct.error, zlib.error, TypeError,
            AttributeError, LookupError, OverflowError, UnicodeError) as error:
        raise ValueError("invalid handover ZIP or sealed study") from error
