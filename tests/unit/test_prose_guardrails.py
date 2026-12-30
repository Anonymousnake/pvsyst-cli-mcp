"""Negative controls for the production prose gates. Audited snippets are never imported."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from textwrap import dedent
import unittest

from scripts import arch_report
from tests.support.workspace import fixture_policy, temporary_workspace


class ProseGuardTests(unittest.TestCase):
    def setUp(self):
        self.policy = fixture_policy(arch_report.load_policy())
        self.rules = self.policy["prose_guards"]
        self.rules["enforce"] = True
        self.root = Path(self.policy["production_root"])

    def audit(self, source, path="modeling/foo.py", **options):
        sources = {self.root / path: dedent(source).lstrip("\n")}
        return arch_report.analyze(policy=self.policy, sources=sources, **options)

    def assertViolation(self, source, code, path="modeling/foo.py", line=1):
        report = self.audit(source, path)
        findings = [(item["code"], item["path"], item["line"], item["severity"]) for item in report["findings"]]
        self.assertIn(("prose-" + code, (self.root / path).as_posix(), line, "error"), findings)
        self.assertGreater(report["errors"], 0)

    def assertClean(self, source, path="modeling/foo.py"):
        self.assertEqual(self.audit(source, path)["findings"], [])

    def test_retired_modules_fail_even_when_empty(self):
        for path in ("intake/authority.py", "intake/text.py"):
            with self.subTest(path=path):
                self.assertViolation("", "banned-module", path)

    def test_language_regexes_anywhere_in_production(self):
        for pattern in (r"\b(?:authorize|prohibit|forbid)\b", "不得|禁止|未签署|草稿|仅供研究",
                        r"\b(?:UNSIGNED|Draft|construct)\b", r"\u7981\u6b62|\u4e0d\u5f97",
                        r"(?:authori[sz]ed|refused)", r"(?i)no|not|never"):
            with self.subTest(pattern=pattern):
                self.assertViolation(f"import re as rx\nrule = rx.compile({pattern!r})",
                                     "language-regex", "intake/sheets.py", 2)

    def test_ui_separators_and_standalone_alternations(self):
        self.assertClean("""
            choice = "grant | deny"
            raise ValueError("supply sources | evidence_id, not both")
        """, "surface/cli.py")
        for value in ("draft|unsigned", "禁止|草稿", "allow | draft|unsigned"):
            with self.subTest(value=value):
                self.assertViolation(f"pattern = {value!r}", "language-regex", "domain/checks.py")
        self.assertViolation('import re\nre.search("grant | deny", text)', "language-regex", "intake/other.py", 2)
        self.assertViolation('from re import compile as build\np = "禁止 | 草稿"\nbuild(p)',
                             "language-regex", "domain/checks.py", 3)

    def test_named_aliased_and_helper_supplied_patterns(self):
        self.assertViolation("""
            from re import search as scan
            prefix = 'pro' + 'hibit'
            def classify(text):
                return scan(pattern=prefix + '|unsigned', string=text)
        """, "language-regex", "domain/rules.py", 4)
        self.assertViolation("""
            def pattern():
                return "禁止|草稿"
        """, "language-regex", "native/reader.py", 2)
        self.assertViolation("""
            import re
            def classify(text, prefix):
                return re.match(prefix + 'draft|unsigned', text)
        """, "language-regex", "intake/other.py", 3)

    def test_disguised_regexes(self):
        self.assertViolation('from re import search as scan\nscan(b"draft|forbid", data)',
                             "language-regex", "intake/table.py", 2)
        self.assertViolation('def helper(scan, x):\n    return scan("prohibit|deny", x)',
                             "language-regex", "domain/checks.py", 2)
        self.assertViolation('import re\np = "unsigned"\nre.compile(rf"{p}|{optional}")',
                             "language-regex", "intake/table.py", 3)
        for expression in ('[re.search][0]', 'getattr(re, "search")("tariff:", x)', 'map(re.compile, patterns)'):
            with self.subTest(expression=expression):
                self.assertViolation(f"import re\nvalue = {expression}", "regex", line=2)
        self.assertViolation("from re import *\nsearch('foo', text)", "regex", line=2)

    def test_keyword_collections_without_regex_imports(self):
        for expression in (
            'frozenset({"authorize", "forbid", "draft"})',
            '("must not", "shall not", "do not")',
            'set(["禁止", "未签署", "仅供研究"])',
            'tuple(["UNSIGNED", "Draft", "con" + "struct", extra])',
            '{"owner instruction", "site survey", "grid approval"}',
            '{"never": 1, "no": 2, "not": 3}',
            'frozenset("prohibit deny forbid".split())',
            '("draft", "unsigned") + ("forbid",)',
            '{"否认", "禁止"} | {"不得"}',
            '(b"no", b"prohibit", b"deny")',
        ):
            with self.subTest(expression=expression):
                self.assertViolation(f"def hidden(extra):\n    return {expression}",
                                     "keyword-set", "intake/helper.py", 2)

    def test_threshold_and_typed_contracts_are_not_classifiers(self):
        self.assertClean("""
            from typing import Literal as L
            State = L["draft", "unsigned", "revoked", "issued"]
            Purpose = L["quote"]
            Use = L["launch", "compare", "recommend", "construct", "quote"]
            flags = {"draft", "unsigned", "machine_structured"}
            tools = {"pv_status", "pv_plan_design", "pv_inspect"}
            def ready(diagnostic):
                return diagnostic.code in ("incompatible_units", "commercial_gap", "safety")
        """, "surface/schema.py")
        self.assertClean("""
            frames = ["  End of PVObject pvSite", "  End of PVObject pvSystem", "End of PVObject pvVCalcul"]
            labels = ["line:1", "line:2", "line:3"]
        """, "native/reader.py")

    def test_downstream_access_is_forbidden_in_modules_and_packages(self):
        for path in ("modeling/foo.py", "decision/use.py", "delivery/render.py", "surface/cli.py",
                     "service.py", "verify.py"):
            for expression in ("fact.raw", "item.quote", 'getattr(item, "qu" + "ote")', 'fact["raw"]'):
                with self.subTest(path=path, expression=expression):
                    self.assertViolation(f"def hidden(fact, item):\n    return {expression}", "raw", path, 2)
        self.assertClean("value = cell.raw\nspan = anchor.quote", "intake/tables.py")

    def test_indirect_prose_access(self):
        self.assertViolation('from operator import attrgetter\nread = attrgetter("claim.quote")', "raw", line=2)
        self.assertViolation("""
            match item:
                case Fact(raw=value):
                    print(value)
        """, "raw", line=2)
        self.assertViolation('pattern.search(diagnostic.detail)', "diagnostic")
        self.assertViolation('from re import search as find\nfind("[A-Z]{3}", issue)', "diagnostic", line=2)
        self.assertViolation('for reason in results:\n    reason.startswith(prefixes)', "diagnostic", line=2)

    def test_diagnostic_substrings_and_prefixes(self):
        for expression in (
            'item.startswith("commercial:")', '"incompatible_units" in item', '"incompatible_units" not in item',
            'issue.casefold().endswith("pending")', 'diagnostic.detail.split(":")',
            'str(error).startswith("hard_infeasible:")', 'item.message.find("missing")', 'prefix in issue',
            'finding.detail == "terminal count exceeded"', 'item.removeprefix("commercial:")',
        ):
            with self.subTest(expression=expression):
                self.assertViolation(expression, "diagnostic")
        self.assertViolation('marker = "incompatible_units"\nmarker in text', "diagnostic", "verify.py", 2)
        self.assertClean("""
            compact = detail == "compact"
            invalid = issue["type"] == "extra_forbidden"
            code = diagnostic.code == "incompatible_units"
            path = name.startswith("evidence/")
            remote = url.startswith("https://")
            row = line.split(",")
        """)

    def test_domain_diagnostic_parsing_and_typed_codes(self):
        self.assertViolation(r"""
            import re
            def incompatible(diagnostics):
                return any(re.match(r"incompatible_units(?:\s|:|$)", item) for item in diagnostics)
        """, "diagnostic", "domain/evidence.py", 3)
        self.assertViolation('issue.startswith("commercial:")', "diagnostic", "domain/checks.py")
        self.assertClean("""
            def incompatible(diagnostics):
                return any(item.code == "incompatible_units" for item in diagnostics)
        """, "domain/evidence.py")

    def test_native_exit_tokens_are_distinct_from_prose_keywords(self):
        sample = 'tokens = (b"no license", b"license expired", b"not found", b"cannot open")'
        self.assertClean(sample, "native/windows.py")
        self.assertViolation(sample, "keyword-set", "intake/helper.py")
        self.assertViolation('tokens = (b"draft", b"unsigned", b"prohibit")', "keyword-set", "native/windows.py")
        self.assertViolation('tokens = (b"no license", b"not found", b"forbid")', "keyword-set", "native/windows.py")

    def test_native_field_copy_requires_matching_key_and_snapshot_fields(self):
        sample = """
            from pvsyst_auto.domain import NativeComponentSnapshot
            def read(component, values):
                for field in component.fields:
                    values[field.key.casefold()].append(field.raw.strip())
        """
        self.assertClean(sample, "modeling/electrical.py")
        for replacement in ('values["text"].append(field.raw.strip())', 'field.raw.startswith("draft")',
                            'values[other.key.casefold()].append(field.raw.strip())',
                            'values[field.key.casefold()].append(field.quote.strip())'):
            with self.subTest(replacement=replacement):
                snippet = sample.replace("values[field.key.casefold()].append(field.raw.strip())", replacement)
                self.assertViolation(snippet, "raw", "modeling/electrical.py", 4)
        self.assertViolation(sample.replace("component.fields", "ledger.facts"), "raw", "modeling/electrical.py", 4)
        outside_loop = sample.replace("                values[", "                pass\n            values[")
        self.assertViolation(outside_loop, "raw", "modeling/electrical.py", 5)
        self.assertViolation('expected = {fact.locator: (fact.fact_id, fact.raw) for fact in facts}',
                             "raw", "delivery/integrity.py")

    def test_unapproved_and_unknown_regexes_fail_closed(self):
        for operation in ("compile", "search", "match", "fullmatch", "findall", "finditer", "split", "sub", "subn"):
            args = {"compile": "", "sub": ", '', value", "subn": ", '', value"}.get(operation, ", value")
            with self.subTest(operation=operation):
                self.assertViolation(f"import re as rx\nrx.{operation}('tariff:(import|export):([A-Z]{{3}})'{args})",
                                     "regex", "decision/commercial.py", 2)
        self.assertViolation("from re import search as scan\nscan(pattern, issue)", "regex", "verify.py", 2)
        self.assertViolation("import re\nfind = re.search\nfind('commercial:', text)", "regex", "service.py", 3)
        self.assertViolation("import re\nre.compile('[0-9a-f]{64}' if flag else unknown)", "regex", line=2)
        self.assertViolation("import re\nre.compile('[0-9a-f]{64}|other')", "regex", line=2)

    def test_machine_formats_pass_without_findings(self):
        self.assertClean(r'''
            import re
            from re import fullmatch as validate
            DIGEST = r"[0-9a-f]{64}"
            CONTROL = r"[\x00-\x1f\x7f]"
            iso = re.compile(r"^\d{4}-\d{2}-\d{2}$")
            def check(x, c):
                re.fullmatch(r"[0-9a-f]{64}", x)
                re.fullmatch(r"[A-Z]{3}", c)
                re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", amount)
                validate(pattern=DIGEST, string=x)
                match = re.fullmatch
                match(r"[A-Z]{3}", c)
                re.search(CONTROL, c)
                iso.fullmatch(x)
                re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", x)
                re.fullmatch(r"\d+\.\d+\.\d+", x)
        ''')

    def test_allowlist_applies_to_the_entire_pattern(self):
        for kind, patterns in self.rules["machine_regex_allowlist"].items():
            for pattern in patterns:
                with self.subTest(kind=kind, pattern=pattern):
                    self.assertClean(f"import re\nre.compile({pattern!r})")
                    self.assertViolation(f"import re\nre.compile({pattern!r} + '|.*')", "regex", line=2)

    def test_machine_policy_cannot_override_language_ban(self):
        self.rules["machine_regex_allowlist"]["currency"].append("approve|prohibit")
        self.assertViolation("import re\nre.fullmatch('approve|prohibit', text)", "language-regex", line=2)

    def test_only_product_sources_are_checked(self):
        text = "import re\nre.compile('authorize|prohibit|draft')\nvalue = fact.raw"
        sources = {Path(path): text for path in ("tests/unit/test_example.py", "scripts/sample.py")}
        self.assertEqual(arch_report.analyze(policy=self.policy, sources=sources)["findings"], [])

    def test_warning_mode_preserves_existing_errors_and_strict_only_promotes_prose(self):
        self.rules["enforce"] = False
        sample = "import pvsyst_auto.delivery\nvalue = fact.raw"
        report = self.audit(sample)
        self.assertEqual(report["errors"], 1)
        self.assertEqual([(item["code"], item["severity"]) for item in report["findings"]],
                         [("import-dag", "error"), ("prose-raw", "warning")])
        self.assertEqual(self.audit(sample, strict_prose=True)["errors"], 2)
        self.assertFalse(self.rules["enforce"])
        self.rules["enforce"] = True
        self.assertEqual(self.audit(sample, strict_prose=False)["errors"], 2)

    def test_cli_enforcement_and_location(self):
        with temporary_workspace() as workspace:
            workspace.write_text(self.root / "verify.py", "def verify(fact):\n    return fact.quote\n")
            for enforce, args, status in ((False, [], 0), (False, ["--strict-prose"], 1), (True, [], 1)):
                with self.subTest(enforce=enforce, args=args):
                    self.rules["enforce"] = enforce
                    fixture_policy(self.policy, workspace.root)
                    output = io.StringIO()
                    with redirect_stdout(output):
                        result = arch_report.main(["--root", str(workspace.root), "--json", *args])
                    report = json.loads(output.getvalue())
                    self.assertEqual((result, report["errors"]), (status, status))
                    finding, = report["findings"]
                    self.assertEqual(finding["path"], "src/pvsyst_auto/verify.py")
                    self.assertEqual(finding["line"], 2)
                    self.assertEqual(finding["severity"], "error" if status else "warning")
