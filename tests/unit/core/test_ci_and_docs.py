"""Check the Windows release path and public engineering contracts offline."""

from ast import literal_eval
import json
from pathlib import Path
import re
from textwrap import dedent
import unittest

from scripts.release_origin import REQUIRED_JOBS


ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"
CONTRACT = ROOT / "docs/v2/v2-contracts.md"
GUIDE = ROOT / "docs/v2/migration-guide.md"
READMES = (ROOT / "README.md", ROOT / "README.zh-CN.md")


def read(path):
    return path.read_text(encoding="utf-8")


def mapping(block):
    """Read one level of block-style workflow keys, keeping indented bodies intact."""
    keys = list(re.finditer(r"^([\w-]+):[ \t]*", block, re.MULTILINE))
    fields = {}
    for index, key in enumerate(keys):
        if key[1] in fields:
            raise ValueError(f"Duplicate workflow key: {key[1]}")
        end = keys[index + 1].start() if index + 1 < len(keys) else len(block)
        value = block[key.end():end].rstrip()
        if value.startswith(("|\n", ">-\n")):
            value = value.split("\n", 1)[1]
        fields[key[1]] = dedent(value).strip()
    return fields


def workflow_jobs(path):
    """Resolve the repository's local step anchors without executing any workflow code."""
    jobs = {}
    anchors = {}
    for name, body in mapping(mapping(read(path))["jobs"]).items():
        job = mapping(body)
        jobs[name] = job
        if "steps" not in job:
            continue
        steps = re.split(r"^- ", job["steps"], flags=re.MULTILINE)
        if steps[0] or len(steps) < 2:
            raise ValueError(f"Expected a block step list for {name}")
        job["steps"] = []
        for step in steps[1:]:
            if step.startswith("*"):
                fields = anchors[step.strip()[1:]]
            elif step.startswith("&"):
                anchor, contents = step.split("\n", 1)
                fields = anchors[anchor[1:]] = mapping(dedent(contents))
            else:
                fields = mapping(dedent("  " + step))
            job["steps"].append(fields)
    return jobs


def commands(job):
    return "\n".join(step["run"] for step in job["steps"] if "run" in step)


def downloads(job):
    return [mapping(step["with"]) for step in job["steps"]
            if step.get("uses", "").startswith("actions/download-artifact@")]


def tool_rows(path):
    return re.findall(r"^\| `(pv_\w+)` \| `([a-z-]+)` \|", read(path), re.MULTILINE)


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflows = {path.name: workflow_jobs(path) for path in WORKFLOWS.glob("*.yml")}
        cls.ci = cls.workflows["ci.yml"]
        cls.publish = cls.workflows["publish-pypi.yml"]

    def test_every_job_runs_on_windows_x64_or_calls_local_ci(self):
        for filename, jobs in self.workflows.items():
            with self.subTest(workflow=filename):
                self.assertTrue(jobs)
                self.assertNotRegex(read(WORKFLOWS / filename), r"(?i)\b(?:ubuntu|linux|macos)(?:-|\b)")
                for job in jobs.values():
                    if "uses" in job:
                        self.assertEqual(job["uses"], "./.github/workflows/ci.yml")
                    else:
                        self.assertEqual(job["runs-on"], "windows-latest")
                    for step in job.get("steps", ()):
                        if step.get("uses", "").startswith("actions/setup-python@"):
                            self.assertEqual(mapping(step["with"]).get("architecture", "x64"), "x64")

    def test_no_retired_checks_are_reachable(self):
        for filename in self.workflows:
            with self.subTest(workflow=filename):
                text = read(WORKFLOWS / filename)
                if mapping(text)["on"] == "workflow_call:":
                    self.assertNotIn(filename, ("ci.yml", "publish-pypi.yml"))
                    continue
                self.assertNotRegex(text, r"_accel\b|MAX_FILE_LINES|\b900\b|tests\.unit\.\w+\.test_v\d+")
                self.assertNotRegex(text, r"(?:build|offline)\.yml|--allow-live|--suite live")

    def test_ci_matches_the_exact_jobs_required_for_promotion(self):
        offline = self.ci["offline"]
        matrix = mapping(mapping(offline["strategy"])["matrix"])
        self.assertEqual(set(matrix), {"python"})
        versions = literal_eval(matrix["python"])
        self.assertCountEqual(versions, ["3.10", "3.12"])
        setup, = [step for step in offline["steps"] if step.get("uses", "").startswith("actions/setup-python@")]
        self.assertEqual(mapping(setup["with"])["python-version"], "${{ matrix.python }}")
        names = []
        for job in self.ci.values():
            for version in versions if "strategy" in job else ("",):
                names.append(job["name"].replace("${{ matrix.python }}", version))
        self.assertCountEqual(names, REQUIRED_JOBS)
        self.assertIn("main", mapping(mapping(read(WORKFLOWS / "ci.yml"))["on"])["push"])
        self.assertEqual(self.publish["build-test"]["uses"], "./.github/workflows/ci.yml")

    def test_architecture_unit_and_frozen_compilation_are_hard_gates(self):
        job = self.ci["build-wheels"]
        self.assertIn("'3.12'", [mapping(step.get("with", "")).get("python-version") for step in job["steps"]])
        lines = commands(job).splitlines()
        unit_step = lines.index("python scripts/run_tests.py --suite unit --workers 1")
        self.assertTrue(any("pyproject.toml" in line and "dependencies" in line and "pip" in line
                            for line in lines[:unit_step]))
        for required in (
            "python scripts/arch_report.py",
            "python scripts/run_tests.py --suite unit --workers 1",
            "cargo fetch --locked",
            "cargo test --frozen",
            "cargo rustc --frozen -- -Ddead-code -Dunused-imports -Dunused-variables",
            "maturin build --release --frozen --out dist",
        ):
            self.assertIn(required, lines)
        self.assertIn("maturin sdist --out dist", commands(self.ci["sdist-check"]))
        for job in self.ci.values():
            self.assertNotIn("if", job)
            self.assertNotIn("continue-on-error", job)
            for step in job["steps"]:
                self.assertNotIn("continue-on-error", step)
                self.assertNotIn("if", step)

    def test_wheel_is_installed_and_exercised_before_assembly(self):
        for name in ("offline", "pdf"):
            job = self.ci[name]
            self.assertEqual(job["needs"], "build-wheels")
            self.assertEqual(mapping(job["env"])["PVSYST_TEST_INSTALLED"], "'1'")
            self.assertIn("python -m venv", commands(job))
            self.assertIn("python -I -m pip --isolated install", commands(job))
        offline = commands(self.ci["offline"])
        self.assertIn("scripts/run_tests.py --suite integration --workers 1", offline)
        self.assertIn("_short_path(", offline)
        self.assertIn("cwd=alias", offline)
        self.assertIn("find_spec('pypdf') is None", offline)
        pdf = commands(self.ci["pdf"])
        self.assertIn("[pdf]", pdf)
        self.assertIn("pypdf.PdfReader", pdf)
        self.assertIn("--focus tests.unit.intake.test_readers_pure", pdf)
        self.assertCountEqual(re.findall(r"[\w-]+", self.ci["assemble"]["needs"]),
                              ["build-wheels", "sdist-check", "offline", "pdf"])

    def test_downloads_require_a_single_checked_artifact_id(self):
        wheel = "${{ needs.build-wheels.outputs.wheel }}"
        sdist = "${{ needs.sdist-check.outputs.sdist }}"
        promoted = "${{ needs.verify-main-ci.outputs.artifact_id }}"
        for job, expected in (
            (self.ci["offline"], [wheel]), (self.ci["pdf"], [wheel]),
            (self.ci["assemble"], [wheel, sdist]),
            (self.publish["publish-pypi"], [promoted]), (self.publish["attach-release-assets"], [promoted]),
        ):
            self.assertEqual([inputs["artifact-ids"] for inputs in downloads(job)], expected)
            checked = set()
            for step in job["steps"]:
                for variable, value in mapping(step.get("env", "")).items():
                    if f'[[ "${variable}" =~ ^[1-9][0-9]*$ ]]' in step.get("run", ""):
                        checked.add(value)
                if step.get("uses", "").startswith("actions/download-artifact@"):
                    inputs = mapping(step["with"])
                    self.assertIn(inputs["artifact-ids"], checked)
                    self.assertEqual(inputs["digest-mismatch"], "error")
                    self.assertNotIn("name", inputs)

    def test_release_uses_the_verified_artifact_without_rebuilding(self):
        assemble = self.ci["assemble"]
        upload = mapping(assemble["steps"][-1]["with"])
        self.assertEqual(upload["name"], "candidate-${{ github.run_id }}-${{ github.run_attempt }}")
        self.assertCountEqual(upload["path"].splitlines(), [
            "candidate/release.json", "candidate/dist/*.whl", "candidate/dist/*.tar.gz",
        ])
        verify = self.publish["verify-main-ci"]
        for job in (assemble, verify):
            for marker in ("Cargo.toml", "GITHUB_SHA", "bundle._distributions", "bundle._verify"):
                self.assertIn(marker, commands(job))
        self.assertIn("release_origin.py --expect-run", commands(verify))
        self.assertIn("GITHUB_REF_NAME", commands(verify))
        candidate, = downloads(verify)
        self.assertEqual(candidate["run-id"], "${{ steps.origin.outputs.run_id }}")
        self.assertEqual(candidate["name"], "candidate-${{ steps.origin.outputs.run_id }}-${{ steps.origin.outputs.attempt }}")
        self.assertEqual(candidate["digest-mismatch"], "error")
        for name in ("publish-pypi", "attach-release-assets"):
            job = self.publish[name]
            self.assertIn("verify-main-ci", job["needs"])
            self.assertNotRegex(commands(job), r"\b(?:cargo|maturin)\b")
        for name in ("publish-pypi", "publish-testpypi"):
            job = self.publish[name]
            self.assertEqual(mapping(job["permissions"]), {"id-token": "write"})
            self.assertIn("-I -X utf8 -m pypi_attestations sign", commands(job))
            self.assertIn("-I -X utf8 -m twine upload --non-interactive --attestations", commands(job))
        self.assertIn("gh release upload", commands(self.publish["attach-release-assets"]))


class DocumentationTests(unittest.TestCase):
    def test_public_tool_names_and_cli_spellings_follow_the_contract(self):
        expected = tool_rows(CONTRACT)
        self.assertEqual(len(expected), 11)
        self.assertEqual(len(dict(expected)), 11)
        for path in READMES:
            self.assertCountEqual(tool_rows(path), expected, path.name)
        for path in (*READMES, GUIDE, CONTRACT, CONTRACT.with_name("w2-interfaces.md")):
            for key in ("provenance", "facts", "assumptions", "defaults", "unverified_items"):
                self.assertIn(f"`{key}`", read(path), path.name)
            documented = set(re.findall(r"`(pv_\w+)`", read(path)))
            self.assertSetEqual(documented, set(dict(expected)), path.name)

    def test_readmes_cover_every_package_and_record(self):
        policy = json.loads(read(CONTRACT.with_name("guardrails-policy.json")))
        packages = [name for name in policy["packages"] if "." not in name]
        records = re.findall(r"^\| `([A-Z]\w+)` \|", read(CONTRACT), re.MULTILINE)
        self.assertEqual((len(packages), len(records)), (8, 7))
        for path in READMES:
            text = read(path)
            for name in packages + records:
                self.assertIn(f"`{name}`", text, path.name)
            self.assertNotRegex(text, r"_accel\b|MAX_FILE_LINES|\b900\b|`pvsyst_\w+`")

    def test_migration_covers_the_default_and_optional_registry(self):
        ledger = json.loads(read(CONTRACT.with_name("capability-ledger.json")))
        default, optional = read(GUIDE).split("## If you enabled", 1)
        pattern = r"^\| `(pvsyst_\w+)` \| ([^|]+) \|"
        groups = [re.findall(pattern, section, re.MULTILINE) for section in (default, optional)]
        self.assertEqual([len(rows) for rows in groups], [24, 10])
        labels = {"removed": "Removed", "split_by_intent": "Split by intent"}
        expected = [(row["name"], labels.get(row["target"], f"`{row['target']}`")) for row in ledger["v1_tools"]]
        self.assertCountEqual(groups[0] + groups[1], expected)
