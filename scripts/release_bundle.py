"""Check core distribution filenames and hashes against a separately trusted CI manifest."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import stat


PROJECT = "pvsyst-cli-mcp"
PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
MANYLINUX = re.compile(r"manylinux(?:1|2010|2014|_[1-9][0-9]*_(?:0|[1-9][0-9]*))_x86_64")
MAX_MANIFEST_BYTES = 16 * 1024


def _project_version() -> str:
    text = PYPROJECT.read_text(encoding="utf-8")
    project = re.search(r"(?ms)^\[project\]\n(.*?)(?=^\[|\Z)", text)
    if not project or re.findall(r'^name\s*=\s*"([^"]+)"$', project[1], re.M) != [PROJECT]:
        raise ValueError("unexpected pyproject.toml project identity")
    versions = re.findall(r'^version\s*=\s*"([^"]+)"$', project[1], re.M)
    if len(versions) != 1 or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", versions[0]):
        raise ValueError("expected a release version X.Y.Z in pyproject.toml")
    return versions[0]


def _check_directory(path: Path) -> None:
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("expected a real directory")
        if hasattr(info, "st_file_attributes") and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("expected a directory without symlinks or junctions")


def _check_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected a regular file without links")
    if hasattr(info, "st_file_attributes"):
        if info.st_file_attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_HIDDEN):
            raise ValueError("hidden files and reparse points are not allowed")
    if not info.st_size:
        raise ValueError("empty file in release bundle")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _distributions(dist: Path, version: str) -> dict[str, str]:
    stem = f"{PROJECT.replace('-', '_')}-{version}"
    wheel = f"{stem}-cp310-abi3-"
    required = {f"{stem}.tar.gz", f"{wheel}win_amd64.whl"}
    files = {entry.name: entry for entry in dist.iterdir()}
    if len(files) != 3 or not required.issubset(files):
        raise ValueError("expected exactly the project sdist, Windows wheel and Linux wheel")
    linux_name, = files.keys() - required
    match = re.fullmatch(re.escape(wheel) + r"(.+)\.whl", linux_name)
    platforms = match[1].split(".") if match else []
    if not platforms or len(set(platforms)) != len(platforms) or not all(map(MANYLINUX.fullmatch, platforms)):
        raise ValueError("expected a cp310-abi3 manylinux x86_64 wheel")
    for path in files.values():
        _check_file(path)
    hashes = {name: _sha256(path) for name, path in files.items()}
    if len(set(hashes.values())) != len(files):
        raise ValueError("duplicate distribution contents")
    return hashes


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate manifest key")
    return result


def _verify(path: Path, expected: dict[str, object]) -> None:
    _check_file(path)
    with path.open("rb") as stream:
        data = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise ValueError("oversized release manifest")
    actual = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    if actual != expected:
        raise ValueError("manifest identity, file set or SHA256 mismatch")


def _bundle(args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        raise ValueError("expected a 40-character lowercase commit SHA")
    if not all(re.fullmatch(r"[1-9][0-9]*", value) for value in (args.run_id, args.attempt)):
        raise ValueError("run ID and attempt must be positive decimal integers")
    version = _project_version()
    if args.tag is not None and args.tag != f"v{version}":
        raise ValueError("tag does not match the project version")
    for path in (args.dist, args.manifest):
        if ".." in path.parts or path.drive.startswith("\\\\") or ":" in str(path)[len(path.drive):]:
            raise ValueError("unsafe bundle path")
    _check_directory(args.dist)
    _check_directory(args.manifest.parent)
    if not args.manifest.name or args.manifest.parent.resolve().is_relative_to(args.dist.resolve()):
        raise ValueError("manifest must be outside the distribution directory")
    expected = {
        "format": "pvsyst-release-bundle-v1",
        "project": PROJECT,
        "version": version,
        "sha": args.sha,
        "run_id": args.run_id,
        "attempt": args.attempt,
        "files": _distributions(args.dist, version),
    }
    if args.command == "create":
        data = (json.dumps(expected, sort_keys=True, indent=2) + "\n").encode("utf-8")
        if len(data) > MAX_MANIFEST_BYTES:
            raise ValueError("oversized release manifest")
        with args.manifest.open("xb") as stream:
            stream.write(data)
    else:
        _verify(args.manifest, expected)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=("create", "verify"))
    parser.add_argument("--dist", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--tag")
    args = parser.parse_args(argv)
    try:
        _bundle(args)
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
