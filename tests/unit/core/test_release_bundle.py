"""Offline tests for the core release bundle CLI."""
from __future__ import annotations

from contextlib import redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import release_bundle


REPO = Path(__file__).resolve().parents[3]
SHA = "abcd1234" * 5


class ReleaseBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=REPO)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dist = self.root / "candidate" / "dist"
        self.dist.mkdir(parents=True)
        self.manifest = self.dist.parent / "release.json"
        project = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        self.version = re.search(r'^version = "([^"]+)"', project, re.M)[1]
        stem = f"pvsyst_cli_mcp-{self.version}"
        wheel = f"{stem}-cp310-abi3-"
        self.windows = self.dist / f"{wheel}win_amd64.whl"
        self.sdist = self.dist / f"{stem}.tar.gz"
        for path in (self.windows, self.sdist):
            path.write_bytes(path.name.encode("ascii"))

    def _run(self, command: str, **overrides: object) -> None:
        options = dict(dist=self.dist, manifest=self.manifest, sha=SHA, run_id="12345", attempt="2")
        options.update(overrides)
        argv = [command]
        for name, value in options.items():
            argv.extend(["--" + name.replace("_", "-"), str(value)])
        release_bundle.main(argv)

    def _reject(self, command: str, **overrides: object) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_info:
            self._run(command, **overrides)
        self.assertEqual(exit_info.exception.code, 2)

    def test_create_then_verify_with_release_tag(self) -> None:
        self._run("create")
        data = json.loads(self.manifest.read_text(encoding="utf-8"))
        self.assertEqual(data, {
            "format": "pvsyst-release-bundle-v1", "project": "pvsyst-cli-mcp",
            "version": self.version, "sha": SHA, "run_id": "12345", "attempt": "2",
            "files": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.dist.iterdir()},
        })
        self._run("verify", tag=f"v{self.version}")
        self._reject("create", sha="a" * 40)
        self._run("verify")

    def test_cli_relative_candidate_paths_and_unchanged_manifest(self) -> None:
        original_cwd = Path.cwd()
        script = [sys.executable, "-B", str(REPO / "scripts" / "release_bundle.py")]
        options = ["--dist", "candidate/dist", "--manifest", "candidate/release.json",
                   "--sha", SHA, "--run-id", "12345", "--attempt", "2"]
        verify = [*script, "verify", *options, "--tag", f"v{self.version}"]
        subprocess.run([*script, "create", *options], cwd=self.root, check=True, timeout=15)
        trusted = self.manifest.read_bytes()
        subprocess.run(verify, cwd=self.root, check=True, timeout=15)
        self.windows.write_bytes(b"changed".ljust(self.windows.stat().st_size))
        result = subprocess.run(verify, cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"SHA256 mismatch", result.stderr)
        self.assertEqual(self.manifest.read_bytes(), trusted)
        self.assertEqual(Path.cwd(), original_cwd)

    def test_windows_wheel_multiblock_hash(self) -> None:
        self.windows.write_bytes(b"a" * (1024 * 1024) + b"one")
        self._run("create", tag=f"v{self.version}")
        self._run("verify")
        with self.windows.open("r+b") as stream:
            stream.seek(-3, 2)
            stream.write(b"two")
        self._reject("verify")

    def test_reject_invalid_identity_arguments_before_writing(self) -> None:
        for key, value in (("sha", SHA.upper()), ("sha", SHA[:-1]), ("sha", "g" * 40),
                           ("run_id", "0"), ("run_id", "1.0"), ("attempt", "-1"), ("attempt", "01"),
                           ("tag", self.version), ("tag", f"v{self.version}-rc1")):
            with self.subTest(key=key, value=value):
                self._reject("create", **{key: value})
                self.assertFalse(self.manifest.exists())

    def test_wrong_commit_run_attempt_or_tag(self) -> None:
        self._run("create")
        for key, value in (("sha", "a" * 40), ("run_id", "12346"), ("attempt", "1"), ("tag", "v999.0.0")):
            with self.subTest(key=key):
                self._reject("verify", **{key: value})

    def test_checkout_identity_and_strict_release_version(self) -> None:
        self._run("create")
        with patch.object(release_bundle, "PYPROJECT") as project:
            for version in ("1.2", "1.2.3rc1", "01.2.3", "1.2.3.4"):
                with self.subTest(version=version):
                    project.read_text.return_value = f'[project]\nname = "pvsyst-cli-mcp"\nversion = "{version}"\n'
                    with self.assertRaisesRegex(ValueError, "release version"):
                        release_bundle._project_version()
            project.read_text.return_value = f'[project]\nname = "other"\nversion = "{self.version}"\n'
            self._reject("verify", tag=f"v{self.version}")
            project.read_text.return_value = '[project]\nname = "pvsyst-cli-mcp"\nversion = "999.0.0"\n'
            self._reject("verify", tag="v999.0.0")

    def test_create_never_writes_an_oversized_manifest(self) -> None:
        self._reject("create", run_id="9" * release_bundle.MAX_MANIFEST_BYTES)
        self.assertFalse(self.manifest.exists())

    def test_tampered_swapped_and_missing_files(self) -> None:
        self._run("create")
        windows, sdist = self.windows.read_bytes(), self.sdist.read_bytes()
        self.windows.write_bytes(sdist)
        self.sdist.write_bytes(windows)
        self._reject("verify")
        self.windows.write_bytes(windows)
        self.sdist.write_bytes(sdist)
        self.sdist.unlink()
        self._reject("verify")
        self.sdist.write_bytes(b"modified")
        self._reject("verify")

    def test_extra_hidden_and_nonregular_entries(self) -> None:
        self._run("create")
        for name in (".hidden", "extra.whl", "notes.txt"):
            with self.subTest(name=name):
                extra = self.dist / name
                extra.write_bytes(b"extra")
                self._reject("verify")
                extra.unlink()
        self.sdist.unlink()
        self.sdist.mkdir()
        self._reject("create", manifest=self.root / "new.json")
        self.sdist.rmdir()
        self.sdist.touch()
        self._reject("create", manifest=self.root / "new.json")

    def test_reject_duplicate_or_empty_payload_before_manifest_creation(self) -> None:
        for payload in (self.sdist.read_bytes(), b""):
            with self.subTest(size=len(payload)):
                self.windows.write_bytes(payload)
                self._reject("create")
                self.assertFalse(self.manifest.exists())

    def test_reject_relabelled_distributions(self) -> None:
        for path, before, after in (
            (self.windows, "pvsyst_cli_mcp", "another_project"), (self.sdist, self.version, "999.0.0"),
            (self.windows, "win_amd64", "win_arm64"), (self.windows, "cp310", "cp311"),
            (self.windows, "abi3", "cp310"),
        ):
            with self.subTest(after=after):
                renamed = path.rename(path.with_name(path.name.replace(before, after)))
                self._reject("create")
                renamed.rename(path)

    def test_rejects_extra_linux_macos_or_ambiguous_wheels(self) -> None:
        for name in (
            f"pvsyst_cli_mcp-{self.version}-cp310-abi3-manylinux_2_17_x86_64.whl",
            f"pvsyst_cli_mcp-{self.version}-cp310-abi3-macosx_11_0_arm64.whl",
            f"pvsyst_cli_mcp-{self.version}-cp310-abi3-win_amd64.whl.bak",
        ):
            with self.subTest(name=name):
                extra = self.dist / name
                extra.write_bytes(b"extra")
                self._reject("create")
                extra.unlink()

    def test_manifest_format_integrity_and_unsafe_names(self) -> None:
        self._run("create")
        original = self.manifest.read_text(encoding="utf-8")
        digest = json.loads(original)["files"][self.windows.name]
        for invalid in (
            "{", "[]", original + "{}", original + " " * 16384,
            original.replace("bundle-v1", "bundle-v2"), original.replace("pvsyst-cli-mcp", "other"),
            original.replace('"attempt": "2"', '"attempt": 2'), original.replace('{', '{"extra": 1,', 1),
            original.replace('{', '{"sha": "wrong",', 1),
            original.replace('"files": {', f'"files": {{"{self.windows.name}": "wrong",'),
            original.replace(digest, digest.upper()), original.replace(digest, digest[:-1]),
            original.replace(self.windows.name, "../outside"), original.replace(self.windows.name, r"..\\outside"),
            original.replace(self.windows.name, "/absolute"),
        ):
            with self.subTest(case=invalid[:90]):
                self.manifest.write_text(invalid, encoding="utf-8")
                self._reject("verify")

    def test_manifest_location_and_traversal(self) -> None:
        self._reject("create", manifest=self.dist / "release.json")
        self._reject("create", manifest=self.dist.parent / "dist:release.json")
        self._reject("create", manifest=self.dist / ".." / "release.json")
        self._reject("create", dist=self.dist / ".." / "dist")
        self._reject("verify")
        self.assertFalse(self.manifest.exists())

    def test_posix_stat_without_windows_attributes_or_constants(self) -> None:
        real_lstat = Path.lstat

        def posix_lstat(path):
            info = real_lstat(path)
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_nlink=info.st_nlink)

        posix_stat = SimpleNamespace(S_ISDIR=stat.S_ISDIR, S_ISREG=stat.S_ISREG)
        with patch.object(Path, "lstat", posix_lstat), patch.object(release_bundle, "stat", posix_stat):
            self._run("create")
            self._run("verify")

    def test_links_and_windows_file_attributes_are_rejected(self) -> None:
        self._run("create")
        real_lstat = Path.lstat
        cases = [(path, dict(st_mode=stat.S_IFLNK)) for path in (self.dist, self.windows, self.manifest)]
        cases.append((self.sdist, dict(st_nlink=2)))
        if hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"):
            for path in (self.dist.parent, self.dist, self.windows, self.manifest):
                cases.append((path, dict(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)))
            cases.append((self.windows, dict(st_file_attributes=stat.FILE_ATTRIBUTE_HIDDEN)))
        for target, attributes in cases:
            with self.subTest(target=target.name, attributes=attributes):
                def lstat(path):
                    info = real_lstat(path)
                    if path != target:
                        return info
                    fields = dict(st_mode=info.st_mode, st_nlink=info.st_nlink, st_size=info.st_size)
                    return SimpleNamespace(**(fields | attributes))

                with patch.object(Path, "lstat", lstat):
                    self._reject("verify")
