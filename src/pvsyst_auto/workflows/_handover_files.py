"""Open only explicitly bound delivery assets and publish archives exclusively."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import uuid

from pvsyst_auto.project.paths import native_path_for_io, safe_filename

_BLOCK = 1024 * 1024
_METADATA_LIMIT = 32 * _BLOCK


class AssetChanged(ValueError):
    """Delivery input differs from the inspected or recorded bytes."""


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("Expected a recorded SHA-256 value")
    return value.lower()


def delivery_filename(name, suffix):
    name = safe_filename(name, suffix)
    if len(name.splitlines()) != 1 or name.split('.', 1)[0].rstrip().casefold() in ("conin$", "conout$"):
        raise ValueError("Unsupported delivery filename")
    return name


def signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _check_file(st):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("Delivery assets must be regular single-link files")
    if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Delivery assets must not be reparse points")


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _create = _kernel.CreateFileW
    _create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _create.restype = wintypes.HANDLE
    _close = _kernel.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL
    _attributes = _kernel.GetFileInformationByHandleEx
    _attributes.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _attributes.restype = wintypes.BOOL

    @contextmanager
    def _win_handle(path, *, directory):
        # Keep directory names pinned. File handles also deny other writers.
        local = native_path_for_io(path)
        flags = 0x00200000 | (0x02000000 if directory else 0)
        handle = _create(str(local), 0 if directory else 0x80000000, 3 if directory else 1,
                         None, 3, flags, None)
        if handle == ctypes.c_void_p(-1).value:
            error = ctypes.get_last_error()
            if error in (2, 3):
                raise FileNotFoundError(path.name)
            raise ctypes.WinError(error)
        try:
            info = (wintypes.DWORD * 2)()
            if not _attributes(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if info[0] & 0x400 or bool(info[0] & 0x10) != directory:
                raise ValueError("Delivery path is a reparse point or has the wrong type")
            if directory:
                yield None
            else:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
                handle = None
                with os.fdopen(fd, "rb") as stream:
                    yield stream
        finally:
            if handle is not None:
                _close(handle)


class Workspace:
    def __init__(self, root):
        self.root = Path(os.path.abspath(root))

    def bind(self, folder, value, suffix):
        if not isinstance(value, str):
            raise ValueError("Expected a delivery artifact filename")
        candidate = Path(value)
        name = delivery_filename(candidate.name, suffix)
        # Match before ever resolving paths, so links and '..' never authorize an input.
        if value == name:
            return f"{folder}/{name}"
        expected = str(self.root / folder / name)
        if not candidate.is_absolute() or os.path.normcase(value) != os.path.normcase(expected):
            raise ValueError(f"Artifact must be a filename or an exact path in {folder}")
        return f"{folder}/{name}"

    @contextmanager
    def directory(self, folder):
        path = self.root / folder
        with ExitStack() as stack:
            if os.name == "nt":
                for part in [*reversed(path.parents), path][1:]:
                    stack.enter_context(_win_handle(part, directory=True))
                yield native_path_for_io(path), None
            else:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open(path.anchor, flags)
                stack.callback(os.close, fd)
                for part in path.parts[1:]:
                    fd = os.open(part, flags, dir_fd=fd)
                    stack.callback(os.close, fd)
                yield path, fd

    @contextmanager
    def read(self, rel):
        folder, name = rel.rsplit("/", 1)
        with self.directory(folder) as (parent, dir_fd):
            if dir_fd is None:
                with _win_handle(parent / name, directory=False) as stream:
                    _check_file(os.fstat(stream.fileno()))
                    yield stream
            else:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                with os.fdopen(fd, "rb") as stream:
                    _check_file(os.fstat(stream.fileno()))
                    yield stream

    def scan(self, rel, *, sink=None, keep_bytes=False, prefix=0, expected=None, check_prefix=None):
        """Hash the bytes actually read, with optional capture or streaming consumer."""
        checksum = hashlib.sha256()
        content = bytearray() if keep_bytes or prefix else None
        with self.read(rel) as stream:
            first = signature(os.fstat(stream.fileno()))
            if keep_bytes and first[2] > _METADATA_LIMIT:
                raise ValueError(f"Delivery metadata is too large: {rel}")
            if check_prefix is not None:
                check_prefix(stream.read(prefix))
                stream.seek(0)
            size = 0
            for block in iter(lambda: stream.read(_BLOCK), b""):
                size += len(block)
                checksum.update(block)
                if sink is not None:
                    sink.write(block)
                if keep_bytes:
                    if size > _METADATA_LIMIT:
                        raise ValueError(f"Delivery metadata is too large: {rel}")
                    content.extend(block)
                elif prefix and len(content) < prefix:
                    content.extend(block[:prefix - len(content)])
            final = signature(os.fstat(stream.fileno()))
        snap = Snapshot(rel, checksum.hexdigest(), size, final)
        if first != final or size != final[2] or (expected is not None and snap != expected):
            raise AssetChanged(f"Delivery asset changed: {rel}")
        return snap, bytes(content) if content is not None else None

    @staticmethod
    def require_new(parent, dir_fd, name):
        names = os.listdir(parent if dir_fd is None else dir_fd)
        if any(existing.casefold() == name.casefold() for existing in names):
            raise FileExistsError(f"Delivery filename already exists: {name}")

    @contextmanager
    def staging(self, parent, dir_fd):
        stage = f".delivery-{uuid.uuid4().hex}.tmp"
        target = parent / stage if dir_fd is None else stage
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(target, flags, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "w+b") as stream:
                yield stage, stream
        finally:
            try:
                os.unlink(target, dir_fd=dir_fd)
            except FileNotFoundError:
                pass

    def publish(self, parent, dir_fd, stage, name):
        self.require_new(parent, dir_fd, name)
        if dir_fd is None:
            # Windows rename is exclusive and needs the staging file closed.
            os.rename(parent / stage, parent / name)
        else:
            os.link(stage, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)


@dataclass(frozen=True)
class Snapshot:
    relative: str
    sha256: str
    size: int
    stamp: tuple
