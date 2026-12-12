"""Unit tests for Phase 3 5-sheet live-formula Excel financial workbook & ZIP delivery."""
from __future__ import annotations

import math
import hashlib
import re
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.excel_report import generate_excel_workbook
from pvsyst_auto.workflows.report import generate_report
from pvsyst_auto.workflows.revision import export_engineering_delivery
from tests.unit.workflows.test_report import _write_report_csv

_BANNED_365_RE = re.compile(r"\b(_XLFN\.|XLOOKUP|FILTER|SORT|UNIQUE|LET|LAMBDA|SEQUENCE|IFS|MAXIFS|MINIFS)\b")
_CELL_REF_RE = re.compile(r"(?:(?P<sheet>[A-Za-z_][A-Za-z0-9_]*)\!)?\$?(?P<col>[A-Z]+)\$?(?P<row>\d+)")
_RANGE_REF_RE = re.compile(
    r"(?:(?P<sheet>[A-Za-z_][A-Za-z0-9_]*)\!)?\$?(?P<c1>[A-Z]+)\$?(?P<r1>\d+):\$?(?P<c2>[A-Z]+)\$?(?P<r2>\d+)"
)


def _col_idx(letters: str) -> int:
    val = 0
    for ch in letters:
        val = val * 26 + (ord(ch) - 64)
    return val


def _split_args(arg_str: str) -> list[str]:
    args, cur, depth, in_str = [], [], 0, False
    for ch in arg_str:
        if ch == '"':
            in_str = not in_str
            cur.append(ch)
        elif not in_str:
            if ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth -= 1
                cur.append(ch)
            elif ch == "," and depth == 0:
                args.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    if cur or arg_str.endswith(","):
        args.append("".join(cur).strip())
    return args


def _npv(rate: float, values: list[float]) -> float:
    return sum(v / ((1.0 + rate) ** (idx + 1)) for idx, v in enumerate(values))


def _irr(values: list[float]) -> float:
    lo, hi = -0.95, 5.0
    def f(r: float) -> float:
        return sum(v / ((1.0 + r) ** t) for t, v in enumerate(values))
    flo, fhi = f(lo), f(hi)
    if flo * fhi > 0:
        raise ValueError("IRR no sign change")
    for _ in range(120):
        mid = 0.5 * (lo + hi)
        fm = f(mid)
        if abs(fm) < 1e-12:
            return mid
        if (flo < 0 < fm) or (flo > 0 > fm):
            hi = mid
        else:
            lo, flo = mid, fm
    return 0.5 * (lo + hi)


class _ExcelFormulaEvaluator:
    """Strict Excel 2016+ subset evaluator for verifying live formulas against Python economics."""

    def __init__(self, wb):
        self.wb = wb
        self.cache: dict[tuple[str, str], object] = {}

    def eval_cell(self, sheet: str, coord: str) -> object:
        coord = coord.replace("$", "")
        key = (sheet, coord)
        if key in self.cache:
            return self.cache[key]
        raw = self.wb[sheet][coord].value
        if isinstance(raw, str) and raw.startswith("="):
            val = self._eval_expr(sheet, raw[1:])
        else:
            val = raw
        self.cache[key] = val
        return val

    def _eval_range(self, sheet: str, c1: str, r1: int, c2: str, r2: int) -> list[object]:
        out: list[object] = []
        for rr in range(r1, r2 + 1):
            for cc in range(_col_idx(c1), _col_idx(c2) + 1):
                col_s = ""
                x = cc
                while x:
                    x, rem = divmod(x - 1, 26)
                    col_s = chr(65 + rem) + col_s
                out.append(self.eval_cell(sheet, f"{col_s}{rr}"))
        return out

    def _eval_expr(self, sheet: str, expr: str) -> object:
        s = expr.strip()
        # Handle top-level function call replacement inside out by evaluating balanced calls iteratively.
        # Recursive descent parser for Excel expressions with comparison, arithmetic, and calls.
        tokens = self._tokenize(s)
        pos = [0]

        def peek():
            return tokens[pos[0]] if pos[0] < len(tokens) else None

        def consume():
            tok = tokens[pos[0]]
            pos[0] += 1
            return tok

        def parse_cmp():
            left = parse_concat()
            while peek() in ("=", "<>", "<", ">", "<=", ">="):
                op = consume()
                right = parse_concat()
                if op == "=":
                    left = left == right
                elif op == "<>":
                    left = left != right
                elif op == "<":
                    left = left < right
                elif op == ">":
                    left = left > right
                elif op == "<=":
                    left = left <= right
                elif op == ">=":
                    left = left >= right
            return left

        def parse_concat():
            left = parse_add()
            while peek() == "&":
                consume()
                right = parse_add()
                left = str(left) + str(right)
            return left

        def parse_add():
            left = parse_mul()
            while peek() in ("+", "-"):
                op = consume()
                right = parse_mul()
                left = float(left) + float(right) if op == "+" else float(left) - float(right)
            return left

        def parse_mul():
            left = parse_pow()
            while peek() in ("*", "/"):
                op = consume()
                right = parse_pow()
                if op == "*":
                    left = float(left) * float(right)
                else:
                    if float(right) == 0.0:
                        raise ZeroDivisionError("#DIV/0!")
                    left = float(left) / float(right)
            return left

        def parse_pow():
            left = parse_unary()
            while peek() == "^":
                consume()
                right = parse_unary()
                left = float(left) ** float(right)
            return left

        def parse_unary():
            if peek() == "-":
                consume()
                return -float(parse_unary())
            if peek() == "+":
                consume()
                return float(parse_unary())
            return parse_primary()

        def parse_primary():
            tok = consume()
            if tok == "(":
                val = parse_cmp()
                assert consume() == ")"
                return val
            if tok.startswith('"') and tok.endswith('"'):
                return tok[1:-1]
            if re.fullmatch(r"\d+(?:\.\d+)?", tok):
                return float(tok)
            if peek() == "(":
                consume()  # (
                # Collect raw argument expressions via token depth slicing
                depth = 1
                raw_args: list[list[str]] = [[]]
                while depth > 0:
                    nxt = consume()
                    if nxt == "(":
                        depth += 1
                        raw_args[-1].append(nxt)
                    elif nxt == ")":
                        depth -= 1
                        if depth > 0:
                            raw_args[-1].append(nxt)
                    elif nxt == "," and depth == 1:
                        raw_args.append([])
                    else:
                        raw_args[-1].append(nxt)
                return self._call_func(sheet, tok.upper(), raw_args)
            m_cell = _CELL_REF_RE.fullmatch(tok)
            if m_cell:
                target_sheet = m_cell.group("sheet") or sheet
                return self.eval_cell(target_sheet, f"{m_cell.group('col')}{m_cell.group('row')}")
            raise ValueError(f"Unexpected token {tok!r} in {expr!r}")

        return parse_cmp()

    def _tokenize(self, s: str) -> list[str]:
        out: list[str] = []
        i = 0
        while i < len(s):
            if s[i].isspace():
                i += 1
            elif s[i] == '"':
                j = s.index('"', i + 1)
                out.append(s[i:j + 1])
                i = j + 1
            elif s[i:i + 2] in ("<=", ">=", "<>"):
                out.append(s[i:i + 2])
                i += 2
            elif s[i] in "+-*/^(),=<>&":
                out.append(s[i])
                i += 1
            else:
                j = i
                while j < len(s) and not s[j].isspace() and s[j] not in "+-*/^(),=<>&":
                    j += 1
                out.append(s[i:j])
                i = j
        return out

    def _eval_toks(self, sheet: str, toks: list[str]) -> object:
        if not toks:
            return None
        return self._eval_expr(sheet, " ".join(toks))

    def _flatten_nums(self, sheet: str, raw_args: list[list[str]]) -> list[float]:
        nums: list[float] = []
        for arg_toks in raw_args:
            if len(arg_toks) == 1:
                m_rng = _RANGE_REF_RE.fullmatch(arg_toks[0])
                if m_rng:
                    t_sheet = m_rng.group("sheet") or sheet
                    for v in self._eval_range(t_sheet, m_rng.group("c1"), int(m_rng.group("r1")), m_rng.group("c2"), int(m_rng.group("r2"))):
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            nums.append(float(v))
                    continue
            v = self._eval_toks(sheet, arg_toks)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                nums.append(float(v))
        return nums

    def _call_func(self, sheet: str, fn: str, raw_args: list[list[str]]) -> object:
        if fn == "IF":
            cond = self._eval_toks(sheet, raw_args[0])
            return self._eval_toks(sheet, raw_args[1]) if cond else (self._eval_toks(sheet, raw_args[2]) if len(raw_args) > 2 else False)
        if fn == "AND":
            return all(bool(self._eval_toks(sheet, a)) for a in raw_args)
        if fn == "OR":
            return any(bool(self._eval_toks(sheet, a)) for a in raw_args)
        if fn == "ISNUMBER":
            v = self._eval_toks(sheet, raw_args[0])
            return isinstance(v, (int, float)) and not isinstance(v, bool)
        if fn == "IFERROR":
            try:
                return self._eval_toks(sheet, raw_args[0])
            except Exception:
                return self._eval_toks(sheet, raw_args[1])
        if fn == "POWER":
            return float(self._eval_toks(sheet, raw_args[0])) ** float(self._eval_toks(sheet, raw_args[1]))
        if fn == "ABS":
            return abs(float(self._eval_toks(sheet, raw_args[0])))
        if fn == "COUNT":
            return float(len(self._flatten_nums(sheet, raw_args)))
        if fn == "SUMIF":
            def _range_vals(arg_toks: list[str]) -> list[object]:
                m_rng = _RANGE_REF_RE.fullmatch(arg_toks[0]) if len(arg_toks) == 1 else None
                if m_rng:
                    t_sheet = m_rng.group("sheet") or sheet
                    return self._eval_range(t_sheet, m_rng.group("c1"), int(m_rng.group("r1")), m_rng.group("c2"), int(m_rng.group("r2")))
                return [self._eval_toks(sheet, arg_toks)]

            crit_vals = _range_vals(raw_args[0])
            crit = str(self._eval_toks(sheet, raw_args[1]))
            sum_vals = _range_vals(raw_args[2]) if len(raw_args) > 2 else crit_vals
            op, rhs = "=", crit
            for prefix in (">=", "<=", "<>", ">", "<", "="):
                if crit.startswith(prefix):
                    op, rhs = prefix, crit[len(prefix):]
                    break
            rhs_num = float(rhs)
            total = 0.0
            for cv, sv in zip(crit_vals, sum_vals):
                if not isinstance(cv, (int, float)) or isinstance(cv, bool):
                    continue
                lhs = float(cv)
                matched = (
                    (lhs >= rhs_num) if op == ">=" else (lhs <= rhs_num) if op == "<="
                    else (lhs != rhs_num) if op == "<>" else (lhs > rhs_num) if op == ">"
                    else (lhs < rhs_num) if op == "<" else (lhs == rhs_num)
                )
                if matched and isinstance(sv, (int, float)) and not isinstance(sv, bool):
                    total += float(sv)
            return total
        if fn == "MIN":
            return min(self._flatten_nums(sheet, raw_args))
        if fn == "MAX":
            return max(self._flatten_nums(sheet, raw_args))
        if fn == "SUM":
            return sum(self._flatten_nums(sheet, raw_args))
        if fn == "AVERAGE":
            vals = self._flatten_nums(sheet, raw_args)
            return sum(vals) / len(vals)
        if fn == "NPV":
            rate = float(self._eval_toks(sheet, raw_args[0]))
            return _npv(rate, self._flatten_nums(sheet, raw_args[1:]))
        if fn == "IRR":
            return _irr(self._flatten_nums(sheet, raw_args))
        raise ValueError(f"Unsupported Excel function {fn}")


class ExcelReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        for sub in ("Results", "Projects", "ComposPV/PVmodules", "ComposPV/Inverters"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.csv_pv = _write_report_csv(self.root / "Results" / "pv_base.csv", scale=1.0, pr=0.84, with_load_bess=True)
        self.csv_opt = _write_report_csv(self.root / "Results" / "pv_opt.csv", scale=1.10, pr=0.86, with_load_bess=True)

    def _assert_workbook_live_and_parity(self, xlsx_path: Path, econ: dict, *, has_financing: bool) -> None:
        wb = load_workbook(xlsx_path, data_only=False)
        self.assertEqual(wb.sheetnames, ["Assumptions", "Cashflow", "Monthly_Energy", "Scenario_Compare", "Sensitivity"])
        formula_count = 0
        for sname in wb.sheetnames:
            ws = wb[sname]
            for row in ws.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        formula_count += 1
                        self.assertIsNone(_BANNED_365_RE.search(cell.value.upper()), f"Excel 365 func in {sname}!{cell.coordinate}: {cell.value}")
                        self.assertNotIn("+-", cell.value, f"Signed literal syntax glitch in {sname}!{cell.coordinate}: {cell.value}")
        self.assertGreater(formula_count, 250)

        ev = _ExcelFormulaEvaluator(wb)
        best_lbl = econ["best_scenario"]
        prim_fin = next(s for s in econ["scenarios"] if s["label"] == best_lbl)["financials"]

        xl_npv = float(ev.eval_cell("Cashflow", "B3"))
        xl_irr = float(ev.eval_cell("Cashflow", "B4")) * 100.0
        xl_lcoe = float(ev.eval_cell("Cashflow", "B5"))
        xl_life_e = float(ev.eval_cell("Cashflow", "B6"))

        self.assertLess(abs(xl_npv - prim_fin["npv"]) / max(1.0, abs(prim_fin["npv"])), 1e-4)
        self.assertLess(abs(xl_irr - prim_fin["irr_pct"]), 1e-2)
        self.assertLess(abs(xl_lcoe - prim_fin["lcoe"]), 1e-4)
        self.assertLess(abs(xl_life_e - prim_fin["lifetime_energy_kwh"]) / max(1.0, prim_fin["lifetime_energy_kwh"]), 1e-4)
        if has_financing:
            fsum = prim_fin["financing_summary"]
            xl_eq_npv = float(ev.eval_cell("Cashflow", "B7"))
            xl_eq_irr = float(ev.eval_cell("Cashflow", "B8")) * 100.0
            xl_min_dscr = float(ev.eval_cell("Cashflow", "B9"))
            self.assertLess(abs(xl_eq_npv - fsum["equity_npv"]) / max(1.0, abs(fsum["equity_npv"])), 1e-4)
            self.assertLess(abs(xl_eq_irr - fsum["equity_irr_pct"]), 1e-2)
            self.assertLess(abs(xl_min_dscr - fsum["min_dscr"]), 1e-3)
        else:
            self.assertEqual(ev.eval_cell("Cashflow", "B10"), "")

        # Cross-sheet formulas work & Monthly_Energy Exported preserves energy conservation
        pv_y1 = float(ev.eval_cell("Monthly_Energy", "B2"))
        sc_y1 = float(ev.eval_cell("Monthly_Energy", "D2"))
        exp_y1 = float(ev.eval_cell("Monthly_Energy", "E2"))
        self.assertAlmostEqual(sc_y1 + exp_y1, pv_y1, delta=0.5)
        sens_base = float((prim_fin.get("sensitivity") or {}).get("base", {}).get("npv") or prim_fin["npv"])
        self.assertLess(abs(float(ev.eval_cell("Sensitivity", "D2")) - sens_base), 0.02)
        self.assertTrue(math.isfinite(float(ev.eval_cell("Monthly_Energy", "B14"))))
        self.assertEqual(ev.eval_cell("Scenario_Compare", "I2"), 0.0)

    def test_unlevered_zh_report_and_leveraged_cit_en_parity(self):
        tou = {
            "mode": "tou", "import_tariff": 0.75, "feed_in_tariff": 0.35,
            "tou_schedule": [
                {"name": "valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7], "import_rate": 0.30, "export_rate": 0.25},
                {"name": "peak", "hours": [18, 19, 20, 21], "import_rate": 1.35, "export_rate": 0.45},
                {"name": "flat", "hours": [8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 22, 23], "import_rate": 0.75, "export_rate": 0.35},
            ],
            "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 38.0},
        }
        fin_unlev = {
            "currency": "CNY", "capex_per_kw": 3600.0, "battery_capex_per_kwh": 900.0,
            "opex_pct_capex": 1.2, "salvage_value_pct": 5.0,
        }
        scenarios = [
            {"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0, "battery_kwh": 100.0},
            {"label": "Opt", "csv_name": self.csv_opt.name, "installed_dc_kw": 100.0, "battery_kwh": 100.0},
        ]
        # 1) dry_run=True preview checks overwrite/output path without writing .xlsx
        dry = generate_report(
            workspace=self.root, title="工商业光储可行性", output_name="ci_bess.html",
            excel_output_name="ci_bess.xlsx", scenarios=scenarios,
            financial=fin_unlev, tariff=tou, sensitivity={"variation_pct": 15.0},
            language="zh", dry_run=True,
        )
        self.assertTrue(dry["has_excel_report"])
        self.assertTrue(dry["excel_report_path"].endswith("ci_bess.xlsx"))
        self.assertFalse((self.root / "Results" / "ci_bess.xlsx").exists())

        # 2) Generate zh workbook + report + dual accounting table
        bess_opt = {"candidates": [{
            "label": "100kWh_50kW_2cyc", "strategy": "tou_peak_shaving",
            "bess_kwh": 100.0, "pcs_kw": 50.0, "year1_gross_benefit": 120000.0, "npv": 410000.0,
            "accounting_breakdown": {
                "pvsyst_native_pv_only": {"year1_gross_benefit": 95000.0, "npv": 300000.0},
                "extended_grid_charge_delta": {"grid_to_bat_kwh": 22000.0, "incremental_year1_benefit": 25000.0},
            },
        }]}
        done = generate_report(
            workspace=self.root, title="工商业光储可行性", output_name="ci_bess.html",
            excel_output_name="ci_bess.xlsx", scenarios=scenarios,
            financial=fin_unlev, tariff=tou, sensitivity={"variation_pct": 15.0},
            bess_optimization=bess_opt, language="zh", dry_run=False,
        )
        self.assertTrue(done["has_excel_report"])
        self.assertGreater(done["excel_bytes"], 1000)
        econ_unlev = evaluate_economics(
            workspace=self.root,
            scenarios=[
                {"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0, "battery_kwh": 100.0},
                {"label": "Opt", "csv_name": self.csv_opt.name, "installed_dc_kw": 100.0, "battery_kwh": 100.0},
            ],
            financial=fin_unlev, tariff=tou, sensitivity={"variation_pct": 15.0},
        )
        self._assert_workbook_live_and_parity(Path(done["excel_report_path"]), econ_unlev, has_financing=False)

        with self.assertRaises(FileExistsError):
            generate_report(
                workspace=self.root, title="Dup", output_name="ci_bess2.html",
                excel_output_name="ci_bess.xlsx", scenarios=scenarios, overwrite=False, dry_run=True,
            )

        # 3) Leveraged equal_payment + VAT + CIT + upfront_opex + battery replacement (en)
        fin_lev = {
            "currency": "CNY", "capex_per_kw": 3600.0, "battery_capex_per_kwh": 900.0,
            "upfront_opex": 12000.0, "opex_pct_capex": 1.2, "salvage_value_pct": 5.0,
            "battery_replacement_year": 10, "battery_replacement_cost_per_kwh": 650.0,
            "vat": {"rate_pct": 13.0, "surtax_pct": 12.0, "deductible_capex_share": 0.7, "tariff_includes_vat": False},
            "cit": {"rate_pct": 25.0, "exempt_years": 3, "half_rate_years": 3, "depreciation_years": 20},
            "financing": {
                "equity_ratio_pct": 30.0, "loan_tenor_years": 12, "loan_grace_years": 1,
                "loan_interest_rate_pct": 4.2, "repayment_method": "equal_payment", "equity_discount_rate_pct": 8.5,
            },
        }
        done_en = generate_report(
            workspace=self.root, title="Leveraged CI PV+BESS", output_name="ci_lev.html",
            excel_output_name="ci_lev.xlsx", scenarios=scenarios,
            financial=fin_lev, tariff=tou, sensitivity={"variation_pct": 10.0},
            language="en", dry_run=False,
        )
        econ_lev = evaluate_economics(
            workspace=self.root,
            scenarios=[
                {"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0, "battery_kwh": 100.0},
                {"label": "Opt", "csv_name": self.csv_opt.name, "installed_dc_kw": 100.0, "battery_kwh": 100.0},
            ],
            financial=fin_lev, tariff=tou, sensitivity={"variation_pct": 10.0},
        )
        self._assert_workbook_live_and_parity(Path(done_en["excel_report_path"]), econ_lev, has_financing=True)

    def test_delivery_zip_includes_controlled_excel_workbook(self):
        prj = self.root / "Projects" / "Demo.PRJ"
        vc0 = self.root / "Projects" / "Demo.VC0"
        pdf = self.root / "Results" / "Demo_VC0.pdf"
        xlsx = self.root / "Results" / "ci_bess.xlsx"
        prj.write_text("PVObject_=pvGobject\n", encoding="utf-8")
        vc0.write_text("PVObject_=pvSimul\n", encoding="utf-8")
        pdf.write_bytes(b"%PDF-1.4\n")
        xlsx.write_bytes(b"PK\x03\x04fake-xlsx-payload")

        task = {
            "operation": "engineering_run", "status": "completed", "stage": "completed",
            "working_project": "Demo.PRJ", "working_variant": "VC0", "native_consumption_verified": True,
            "working_files": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (prj, vc0)},
            "artifacts": {"csv": str(self.csv_pv), "pdf": str(pdf)},
            "input_handoff": {
                "project": "Demo.PRJ", "variant": "VC0", "status": "verified", "declarations": {},
                "saved": {"site": "Demo", "subarrays": []}, "external_dependencies": [],
            },
        }
        store = VariantStore(self.root, ComponentStore(self.root))
        with (
            patch("pvsyst_auto.workflows.revision.load_engineering_run", return_value=task),
            patch("pvsyst_auto.workflows.revision.build_project_handoff", return_value={"status": "verified", "saved": {"site": "Demo", "subarrays": []}}),
        ):
            missing = export_engineering_delivery(
                store, manifest_name="Demo_run.json", output_name="bundle_fail.zip",
                dry_run=True, excel_name="missing_book.xlsx",
            )
            self.assertEqual(missing["status"], "blocked")

            dry = export_engineering_delivery(
                store, manifest_name="Demo_run.json", output_name="bundle.zip",
                dry_run=True, excel_name="ci_bess.xlsx",
            )
            self.assertEqual(dry["status"], "ready")
            self.assertIn("Results/ci_bess.xlsx", dry["included_files"])

            exported = export_engineering_delivery(
                store, manifest_name="Demo_run.json", output_name="bundle.zip",
                dry_run=False, excel_name="ci_bess.xlsx",
            )
            self.assertEqual(exported["status"], "exported")
            with zipfile.ZipFile(self.root / "Results" / "bundle.zip") as zf:
                self.assertIn("Results/ci_bess.xlsx", zf.namelist())
                self.assertEqual(zf.read("Results/ci_bess.xlsx"), b"PK\x03\x04fake-xlsx-payload")

    def test_astra_r2_live_tax_horizon_injection_ranking_peaks_and_atomic_publish(self):
        # P1 #7 & P1 #8 & P2 #16 & P2 #20 & P2 #18: 2-yr 25% CIT + grace=3 loan=8 + salvage=5%; double benefit & shorten horizon
        fin_cit = {
            "currency": "CNY", "project_life_years": 2, "discount_rate_pct": 0.0,
            "first_year_degradation_pct": 0.0, "annual_degradation_pct": 0.0,
            "tariff_escalation_pct": 0.0, "opex_escalation_pct": 0.0,
            "fixed_capex": 10000.0, "annual_opex": 0.0, "salvage_value_pct": 0.0,
            "cit": {"rate_pct": 25.0, "depreciation_years": 2, "residual_value_pct": 0.0},
            "financing": {"equity_ratio_pct": 40.0, "loan_tenor_years": 8, "loan_grace_years": 3, "loan_interest_rate_pct": 5.0},
        }
        sc = [{"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0}]
        tar_flat = {"mode": "feed_in", "feed_in_tariff": 0.50}
        out = generate_report(
            workspace=self.root, title="=1+1", output_name="cit2.html", excel_output_name="cit2.xlsx",
            scenarios=sc, financial=fin_cit, tariff=tar_flat, sensitivity={"variation_pct": 10.0},
            language="en", dry_run=False,
        )
        wb = load_workbook(out["excel_report_path"], data_only=False)
        # P2 #15: formula injection prevented on title & label
        self.assertEqual(wb["Assumptions"]["A1"].data_type, "s")
        self.assertEqual(wb["Assumptions"]["A1"].value, "=1+1")
        ev = _ExcelFormulaEvaluator(wb)
        # P2 #16: Year 2 maturity repays full 6,000 debt principal even though loan_grace=3
        self.assertAlmostEqual(float(ev.eval_cell("Cashflow", "O15")), 6000.0, places=2)
        # P1 #7: double year-1 energy benefit on Assumptions!B14 & compare live Excel NPV against evaluate_economics
        wb["Assumptions"]["B14"].value = float(wb["Assumptions"]["B14"].value) * 2.0
        ev2 = _ExcelFormulaEvaluator(wb)
        econ_double = evaluate_economics(
            workspace=self.root,
            scenarios=[{"label": "Base", "installed_dc_kw": 100.0, "annual_yield_kwh": float(ev2.eval_cell("Assumptions", "B13")),
                        "capex_total": float(ev2.eval_cell("Assumptions", "B16")), "annual_opex": 0.0}],
            financial=fin_cit,
            tariff={"mode": "feed_in", "feed_in_tariff": float(ev2.eval_cell("Assumptions", "B14")) / max(1e-9, float(ev2.eval_cell("Assumptions", "B13")))},
        )["scenarios"][0]["financials"]
        xl_npv_2x = float(ev2.eval_cell("Cashflow", "B3"))
        xl_eq_npv_2x = float(ev2.eval_cell("Cashflow", "B7"))
        self.assertLess(abs(xl_npv_2x - econ_double["npv"]) / max(1.0, abs(econ_double["npv"])), 1e-4)
        self.assertLess(abs(xl_eq_npv_2x - econ_double["financing_summary"]["equity_npv"]) / max(1.0, abs(econ_double["financing_summary"]["equity_npv"])), 1e-4)

        # P1 #8: shorten project_life_years=1 & loan_tenor_years=1 (with grace=0) dynamically in workbook
        wb["Assumptions"]["B7"].value = 1
        wb["Assumptions"]["B23"].value = 1
        wb["Assumptions"]["B24"].value = 0
        ev_1yr = _ExcelFormulaEvaluator(wb)
        econ_1yr = evaluate_economics(
            workspace=self.root,
            scenarios=[{"label": "Base", "installed_dc_kw": 100.0, "annual_yield_kwh": float(ev_1yr.eval_cell("Assumptions", "B13")),
                        "capex_total": float(ev_1yr.eval_cell("Assumptions", "B16")), "annual_opex": 0.0}],
            financial={**fin_cit, "project_life_years": 1, "financing": {**fin_cit["financing"], "loan_tenor_years": 1, "loan_grace_years": 0}},
            tariff={"mode": "feed_in", "feed_in_tariff": float(ev_1yr.eval_cell("Assumptions", "B14")) / max(1e-9, float(ev_1yr.eval_cell("Assumptions", "B13")))},
        )["scenarios"][0]["financials"]
        self.assertAlmostEqual(float(ev_1yr.eval_cell("Cashflow", "B6")), econ_1yr["lifetime_energy_kwh"], delta=1.0)
        self.assertLess(abs(float(ev_1yr.eval_cell("Cashflow", "B3")) - econ_1yr["npv"]) / max(1.0, abs(econ_1yr["npv"])), 1e-4)
        self.assertLess(abs(float(ev_1yr.eval_cell("Cashflow", "B7")) - econ_1yr["financing_summary"]["equity_npv"]) / max(1.0, abs(econ_1yr["financing_summary"]["equity_npv"])), 1e-4)

        # P2 #18: Sensitivity Low/Base/High stays internally consistent even after Assumptions edit
        sens_d2 = float(ev_1yr.eval_cell("Sensitivity", "D2"))
        sens_c2 = float(ev_1yr.eval_cell("Sensitivity", "C2"))
        self.assertAlmostEqual(float(ev_1yr.eval_cell("Sensitivity", "F2")), sens_c2 - sens_d2, places=2)

        # P2 #17 & P2 #19 & P2 #20: rank_by=annual_yield_kwh aligns Excel order; no-economics Monthly_Energy gets physical flows/peaks; unlevered Min DSCR is ""
        rep_noecon = generate_report(
            workspace=self.root, title="NoEcon", output_name="noecon.html", excel_output_name="noecon.xlsx",
            scenarios=[
                {"label": "BaseLow", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0},
                {"label": "OptHigh", "csv_name": self.csv_opt.name, "installed_dc_kw": 100.0},
            ],
            rank_by="annual_yield_kwh", language="en", dry_run=False,
        )
        wb_ne = load_workbook(rep_noecon["excel_report_path"], data_only=False)
        ev_ne = _ExcelFormulaEvaluator(wb_ne)
        self.assertEqual(wb_ne["Scenario_Compare"]["B2"].value, "OptHigh")
        self.assertEqual(ev_ne.eval_cell("Cashflow", "B9"), "")
        self.assertGreater(float(ev_ne.eval_cell("Monthly_Energy", "D2")), 0.0)
        self.assertGreater(float(ev_ne.eval_cell("Monthly_Energy", "G2")), 0.0)

        # P2 #21: failing atomic Excel commit leaves neither HTML nor XLSX
        with patch("pvsyst_auto.workflows.excel_report.generate_excel_workbook", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                generate_report(
                    workspace=self.root, title="FailPair", output_name="failpair.html", excel_output_name="failpair.xlsx",
                    scenarios=sc, language="en", dry_run=False,
                )
        self.assertFalse((self.root / "Results" / "failpair.html").exists())
        self.assertFalse((self.root / "Results" / "failpair.xlsx").exists())

    def test_sol_r3_backup_rollback_injection_opex_tiers_missing_import_and_undefined_rank(self):
        sc = [{"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0}]
        # P0 #1: overwrite=True backup+restore keeps existing HTML and XLSX intact when second replacement fails
        orig_html = self.root / "Results" / "pair_ov.html"
        orig_xlsx = self.root / "Results" / "pair_ov.xlsx"
        orig_html.write_text("OLD_HTML", encoding="utf-8")
        orig_xlsx.write_bytes(b"OLD_XLSX")
        import pvsyst_auto.workflows.excel_report as xr
        real_replace = xr.os.replace
        def _fail_xlsx_replace(src, dst):
            if Path(dst).resolve() == orig_xlsx.resolve() and ".tmp" in Path(src).name:
                raise PermissionError("locked")
            return real_replace(src, dst)
        with patch("pvsyst_auto.workflows.excel_report.os.replace", side_effect=_fail_xlsx_replace):
            with self.assertRaises(PermissionError):
                generate_report(
                    workspace=self.root, title="OvFail", output_name="pair_ov.html",
                    excel_output_name="pair_ov.xlsx", scenarios=sc, overwrite=True, language="en", dry_run=False,
                )
        self.assertEqual(orig_html.read_text(encoding="utf-8"), "OLD_HTML")
        self.assertEqual(orig_xlsx.read_bytes(), b"OLD_XLSX")

        # P0 #2: caller-supplied formula string in BESS candidate numeric field fails validation
        with self.assertRaisesRegex(ValueError, "bess_kwh must be a finite number"):
            generate_report(
                workspace=self.root, title="InjBess", output_name="injb.html", excel_output_name="injb.xlsx",
                scenarios=sc, bess_optimization={"candidates": [{"label": "C1", "strategy": "tou", "bess_kwh": "=1+1", "pcs_kw": 50.0, "npv": 10.0}]},
                language="en", dry_run=False,
            )

        # P1 #4: tiered OPEX responds dynamically to CAPEX edits on Assumptions
        fin_tiers = {
            "currency": "CNY", "project_life_years": 2, "discount_rate_pct": 0.0,
            "fixed_capex": 100.0, "opex_tiers": [{"start_year": 1, "end_year": 2, "opex_pct_capex": 10.0, "escalate": False}],
        }
        r_tier = generate_report(
            workspace=self.root, title="TierLive", output_name="tier.html", excel_output_name="tier.xlsx",
            scenarios=sc, financial=fin_tiers, tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
            language="en", dry_run=False,
        )
        wb_t = load_workbook(r_tier["excel_report_path"], data_only=False)
        wb_t["Assumptions"]["B16"].value = 200.0
        ev_t = _ExcelFormulaEvaluator(wb_t)
        self.assertAlmostEqual(float(ev_t.eval_cell("Cashflow", "E14")), 20.0, places=4)

        # P1 #5 & P2 #1: CSV with E_User & EToGrid=0 (no EFrGrid/E_Solar) leaves SC/Import/ActualPeak blank; undefined IRR leaves rank blank
        amb_csv = self.root / "Results" / "ambig_load.csv"
        amb_csv.write_text(
            "PVSYST 8.1.7\ndate;EToGrid;E_User\n;kWh;kWh\n01/06/24 12:00;0;50\n01/06/24 13:00;0;50\n",
            encoding="utf-8",
        )
        r_amb = generate_report(
            workspace=self.root, title="Ambig", output_name="amb.html", excel_output_name="amb.xlsx",
            scenarios=[{"label": "A", "csv_name": "ambig_load.csv", "installed_dc_kw": 100.0}],
            financial={"currency": "CNY", "project_life_years": 2, "fixed_capex": 100000.0},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.0},
            rank_by="irr", language="en", dry_run=False,
        )
        self.assertTrue(r_amb.get("warnings"))
        wb_a = load_workbook(r_amb["excel_report_path"], data_only=False)
        self.assertIsNone(wb_a["Monthly_Energy"]["D7"].value)
        self.assertIsNone(wb_a["Monthly_Energy"]["H7"].value)
        self.assertIsNone(wb_a["Scenario_Compare"]["A2"].value)

    def test_sol_r4_publish_rollback_currency_opex_ambig_and_partial_rank(self):
        base_csv = self.root / "Results" / self.csv_pv.name
        sc = [{"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0}]

        # P1 #1: failure restoring HTML backup does not abort restoring XLSX backup, and finally preserves unrestored .bak
        html_rb = self.root / "Results" / "r4_rb.html"
        xlsx_rb = self.root / "Results" / "r4_rb.xlsx"
        html_rb.write_text("OLD_HTML", encoding="utf-8")
        xlsx_rb.write_bytes(b"OLD_XLSX")
        import pvsyst_auto.workflows.excel_report as xr
        real_replace = xr.os.replace
        def _fail_xlsx_and_html_restore(src, dst):
            sp, dp = Path(src), Path(dst).resolve()
            if dp == xlsx_rb.resolve() and ".tmp" in sp.name:
                raise PermissionError("xlsx replace locked")
            if dp == html_rb.resolve() and ".bak" in sp.name:
                raise PermissionError("html restore locked")
            return real_replace(src, dst)
        with patch("pvsyst_auto.workflows.excel_report.os.replace", side_effect=_fail_xlsx_and_html_restore):
            with self.assertRaises(PermissionError):
                generate_report(
                    workspace=self.root, title="R4RB", output_name="r4_rb.html",
                    excel_output_name="r4_rb.xlsx", scenarios=sc, overwrite=True, language="en", dry_run=False,
                )
        self.assertEqual(xlsx_rb.read_bytes(), b"OLD_XLSX")
        self.assertTrue(any(p.name.startswith(".r4_rb.") and ".html.bak" in p.name for p in (self.root / "Results").iterdir()))

        # P1 #2: currency rejected by validation and text-typed on direct workbook generation
        with self.assertRaisesRegex(ValueError, "formula characters"):
            generate_report(
                workspace=self.root, title="BadCurr", output_name="badc.html", excel_output_name="badc.xlsx",
                scenarios=sc, financial={"currency": "=1+1"}, tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
                language="en", dry_run=False,
            )
        from pvsyst_auto.workflows.report import _summarize_csv_for_report
        direct_xlsx = self.root / "Results" / "direct_curr.xlsx"
        parsed_s = [{"label": "Base", "installed_dc_kw": 100.0, "stats": _summarize_csv_for_report(base_csv), "diagnostics": {"findings": [], "weighted_pr": 0.8, "needs_review": False}}]
        generate_excel_workbook(
            output_path=direct_xlsx, title="DirCurr", language="en", parsed_scenarios=parsed_s, primary=parsed_s[0],
            econ_result={"currency": "=1+1", "scenarios": [{"label": "Base", "year1_energy_kwh": 1000.0, "financials": {"capex_total": 100.0, "base_annual_opex": 10.0, "year1_opex": 10.0, "year1_energy_benefit": 100.0, "cashflow_schedule": []}}], "ranking": []},
            financial={"currency": "=1+1", "project_life_years": 2},
        )
        wb_curr = load_workbook(direct_xlsx, data_only=False)
        self.assertEqual(wb_curr["Assumptions"]["C14"].data_type, "s")
        self.assertEqual(wb_curr["Assumptions"]["C16"].data_type, "s")

        # P1 #3: year-1-only OPEX tier does not overwrite base OPEX for years 2..N
        fin_y1_tier = {
            "currency": "CNY", "project_life_years": 3, "discount_rate_pct": 0.0, "opex_escalation_pct": 0.0,
            "fixed_capex": 100.0, "opex_per_kw_year": 1.0,
            "opex_tiers": [{"start_year": 1, "end_year": 1, "opex_pct_capex": 10.0, "escalate": False}],
        }
        r_y1 = generate_report(
            workspace=self.root, title="Y1Tier", output_name="y1t.html", excel_output_name="y1t.xlsx",
            scenarios=sc, financial=fin_y1_tier, tariff={"mode": "feed_in", "feed_in_tariff": 0.4},
            language="en", dry_run=False,
        )
        wb_y1 = load_workbook(r_y1["excel_report_path"], data_only=False)
        ev_y1 = _ExcelFormulaEvaluator(wb_y1)
        self.assertAlmostEqual(float(ev_y1.eval_cell("Cashflow", "E14")), 10.0, places=4)
        self.assertAlmostEqual(float(ev_y1.eval_cell("Cashflow", "E15")), 100.0, places=4)
        self.assertAlmostEqual(float(ev_y1.eval_cell("Cashflow", "E16")), 100.0, places=4)
        wb_y1["Assumptions"]["B16"].value = 200.0
        ev_y1_2 = _ExcelFormulaEvaluator(wb_y1)
        self.assertAlmostEqual(float(ev_y1_2.eval_cell("Cashflow", "E14")), 20.0, places=4)
        self.assertAlmostEqual(float(ev_y1_2.eval_cell("Cashflow", "E15")), 100.0, places=4)

        # P1 #4: E_User + EToGrid without EFrGrid/E_Solar/E_Grid excludes fabricated energy & demand savings
        amb_csv = self.root / "Results" / "ambig_load.csv"
        amb_csv.write_text(
            "PVSYST 8.1.7\ndate;EToGrid;E_User\n;kWh;kWh\n01/06/24 12:00;0;50\n01/06/24 13:00;0;50\n",
            encoding="utf-8",
        )
        amb_tariff = {"mode": "self_consumption_flat", "import_tariff": 1.0, "feed_in_tariff": 0.0, "demand_charge": {"demand_rate_per_kw_month": 10.0}}
        eq_amb = evaluate_economics(
            workspace=self.root, scenarios=[{"label": "Ambig", "csv_name": "ambig_load.csv", "installed_dc_kw": 100.0, "capex_total": 1000.0}],
            financial={"currency": "CNY", "project_life_years": 2}, tariff=amb_tariff,
        )
        sc_amb = eq_amb["scenarios"][0]
        self.assertEqual(sc_amb["year1_energy_kwh"], 0.0)
        self.assertEqual(sc_amb["financials"]["year1_demand_savings"], 0.0)
        self.assertEqual(sc_amb["financials"]["year1_gross_benefit"], 0.0)
        self.assertTrue(sc_amb["warnings"])

        # P2 #4: mixed defined + undefined IRR blanks only the undefined scenario's rank
        zero_csv = self.root / "Results" / "r4_zero.csv"
        zero_csv.write_text("PVSYST 8.1.7\ndate;EToGrid\n;kWh\n01/06/24 12:00;0\n01/06/24 13:00;0\n", encoding="utf-8")
        r_mix = generate_report(
            workspace=self.root, title="MixRank", output_name="mix_rank.html", excel_output_name="mix_rank.xlsx",
            scenarios=[
                {"label": "Pos", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0, "capex_total": 400000.0},
                {"label": "Zero", "csv_name": "r4_zero.csv", "installed_dc_kw": 100.0, "capex_total": 100000.0},
            ],
            financial={"currency": "CNY", "project_life_years": 5}, tariff={"mode": "feed_in", "feed_in_tariff": 1.0},
            rank_by="irr", language="en", dry_run=False,
        )
        wb_mix = load_workbook(r_mix["excel_report_path"], data_only=False)
        self.assertEqual(wb_mix["Scenario_Compare"]["A2"].value, 1)
        self.assertIsNone(wb_mix["Scenario_Compare"]["A3"].value)

        # P2 #1: concurrent overwrite=True calls preserve matched HTML/XLSX pair
        def _pub(tag):
            return generate_report(
                workspace=self.root, title=tag, output_name="conc_pair.html", excel_output_name="conc_pair.xlsx",
                scenarios=sc, overwrite=True, language="en", dry_run=False,
            )
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_pub, "ConcAlpha")
            f2 = pool.submit(_pub, "ConcBeta")
            f1.result()
            f2.result()
        html_txt = (self.root / "Results" / "conc_pair.html").read_text(encoding="utf-8")
        wb_conc = load_workbook(self.root / "Results" / "conc_pair.xlsx", data_only=False)
        xlsx_title = str(wb_conc["Assumptions"]["A1"].value)
        self.assertIn(xlsx_title, ("ConcAlpha", "ConcBeta"))
        self.assertIn(f"<title>{xlsx_title}</title>", html_txt)

    def test_sol_r5_blank_grid_portfolio_equity_irr_cit_null_and_noclobber(self):
        import subprocess, sys, time
        from pathlib import Path as _P
        # P1 #1: blank E_Grid cells alongside E_User must NOT fabricate self-consumption or demand savings
        blank_csv = self.root / "Results" / "blank_grid.csv"
        blank_csv.write_text(
            "PVSYST 8.1.7\ndate;E_Grid;E_User\n;kWh;kWh\n01/06/24 12:00;;50\n01/06/24 13:00;;50\n",
            encoding="utf-8",
        )
        amb_tariff = {"mode": "self_consumption_flat", "import_tariff": 1.0, "feed_in_tariff": 0.0, "demand_charge": {"demand_rate_per_kw_month": 10.0}}
        eq_blank = evaluate_economics(
            workspace=self.root,
            scenarios=[{"label": "BlankG", "csv_name": "blank_grid.csv", "installed_dc_kw": 100.0, "capex_total": 1000.0}],
            financial={"currency": "CNY", "project_life_years": 2}, tariff=amb_tariff,
        )
        sc_bl = eq_blank["scenarios"][0]
        self.assertEqual(sc_bl["year1_energy_kwh"], 0.0)
        self.assertEqual(sc_bl["financials"]["year1_demand_savings"], 0.0)
        self.assertEqual(sc_bl["financials"]["year1_gross_benefit"], 0.0)
        self.assertTrue(sc_bl["warnings"])
        rep_bl = generate_report(
            workspace=self.root, title="BlankG", output_name="blankg.html", excel_output_name="blankg.xlsx",
            scenarios=[{"label": "BlankG", "csv_name": "blank_grid.csv", "installed_dc_kw": 100.0, "capex_total": 1000.0}],
            financial={"currency": "CNY", "project_life_years": 2}, tariff=amb_tariff, language="en", dry_run=False,
        )
        wb_bl = load_workbook(rep_bl["excel_report_path"], data_only=False)
        self.assertIsNone(wb_bl["Monthly_Energy"]["D7"].value)
        self.assertIsNone(wb_bl["Monthly_Energy"]["H7"].value)

        # P1 #2: portfolio member with verified signed E_Grid keeps its 90 kWh SC even when combined with ambiguous member
        mem_ok = self.root / "Results" / "port_ok.csv"
        mem_amb = self.root / "Results" / "port_amb.csv"
        mem_ok.write_text("PVSYST 8.1.7\ndate;E_Grid;E_User\n;kWh;kWh\n01/06/24 12:00;-5;50\n01/06/24 13:00;-5;50\n", encoding="utf-8")
        mem_amb.write_text("PVSYST 8.1.7\ndate;EToGrid;E_User\n;kWh;kWh\n01/06/24 12:00;0;60\n01/06/24 13:00;0;60\n", encoding="utf-8")
        eq_port = evaluate_economics(
            workspace=self.root,
            scenarios=[{"label": "Port", "csv_names": ["port_ok.csv", "port_amb.csv"], "installed_dc_kw": 100.0, "capex_total": 1000.0}],
            financial={"currency": "CNY", "project_life_years": 2}, tariff=amb_tariff,
        )
        sc_pt = eq_port["scenarios"][0]
        self.assertAlmostEqual(sc_pt["settlement"]["energy_summary"]["self_consumed_kwh"], 90.0, places=2)
        self.assertAlmostEqual(sc_pt["settlement"]["energy_summary"]["grid_import_kwh"], 10.0, places=2)
        self.assertEqual(sc_pt["financials"]["year1_demand_savings"], 0.0)
        self.assertTrue(sc_pt["warnings"])

        # P2 #1: failing to unlink temp source after committing no-clobber destination does not roll back half a report
        orig_unlink = _P.unlink
        def _fail_tmp_unlink(p, missing_ok=False):
            if ".xlsx.tmp" in p.name and (self.root / "Results" / "noclob.xlsx").exists():
                raise PermissionError("temp unlink denied")
            return orig_unlink(p, missing_ok=missing_ok)
        with patch.object(_P, "unlink", _fail_tmp_unlink):
            rep_nc = generate_report(
                workspace=self.root, title="NoClob", output_name="noclob.html", excel_output_name="noclob.xlsx",
                scenarios=[{"label": "Base", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0}],
                overwrite=False, language="en", dry_run=False,
            )
        self.assertEqual(rep_nc["status"], "generated")
        self.assertTrue((self.root / "Results" / "noclob.html").is_file())
        self.assertTrue((self.root / "Results" / "noclob.xlsx").is_file())

        # P2 #2: cross-process file lock serializes lock acquisition across OS processes
        from pvsyst_auto.workflows.excel_report import _file_publish_lock
        lock_dir = self.root / "Results"
        proc = subprocess.Popen(
            [sys.executable, "-c", f"import time, pathlib; from pvsyst_auto.workflows.excel_report import _file_publish_lock\nwith _file_publish_lock(pathlib.Path({str(lock_dir)!r})):\n    print('LOCKED', flush=True)\n    time.sleep(0.25)\n"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert proc.stdout is not None and proc.stdout.readline().strip() == "LOCKED"
        t_start = time.monotonic()
        with _file_publish_lock(lock_dir):
            waited = time.monotonic() - t_start
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(waited, 0.15)

        # P2 #3 & P2 #5: rank_by="equity_irr" orders by equity IRR (not NPV), and cit.depreciation_years=None works
        fin_eq = {
            "currency": "CNY", "project_life_years": 5, "discount_rate_pct": 5.0,
            "financing": {"equity_ratio_pct": 20.0, "loan_tenor_years": 5, "loan_interest_rate_pct": 4.0},
            "cit": {"rate_pct": 25.0, "depreciation_years": None},
        }
        r_eq = generate_report(
            workspace=self.root, title="EqIrr", output_name="eq_irr.html", excel_output_name="eq_irr.xlsx",
            scenarios=[
                {"label": "BigNPV", "csv_name": self.csv_opt.name, "installed_dc_kw": 200.0, "capex_total": 750000.0},
                {"label": "BestEqIRR", "csv_name": self.csv_pv.name, "installed_dc_kw": 100.0, "capex_total": 350000.0},
            ],
            financial=fin_eq, tariff={"mode": "feed_in", "feed_in_tariff": 1.0},
            rank_by="equity_irr", language="en", dry_run=False,
        )
        self.assertEqual(r_eq["best_scenario"], "BestEqIRR")
        wb_eq = load_workbook(r_eq["excel_report_path"], data_only=False)
        self.assertEqual(wb_eq["Scenario_Compare"]["B2"].value, "BestEqIRR")

    def test_sol_r6_no_load_signed_import_partial_totals_no_econ_capex_and_lock_symlink(self):
        import os as _os, stat as _stat
        # P1 #1: no-load CSV with both EToGrid=0 and signed E_Grid=-25 settles 50 kWh import cost
        nl_csv = self.root / "Results" / "noload_signed.csv"
        nl_csv.write_text("PVSYST 8.1.7\ndate;EToGrid;E_Grid\n;kWh;kWh\n01/06/24 12:00;0;-25\n01/06/24 13:00;0;-25\n", encoding="utf-8")
        eq_nl = evaluate_economics(
            workspace=self.root,
            scenarios=[{"label": "NLS", "csv_name": "noload_signed.csv", "capex_total": 1000.0}],
            financial={"currency": "CNY", "project_life_years": 2},
            tariff={"mode": "self_consumption_flat", "import_tariff": 1.0, "feed_in_tariff": 0.0},
        )
        sc_nl = eq_nl["scenarios"][0]
        self.assertAlmostEqual(sc_nl["settlement"]["energy_summary"]["grid_import_kwh"], 50.0, places=2)
        self.assertAlmostEqual(sc_nl["financials"]["year1_gross_benefit"], -49.5, places=2)

        # P2 #4: June-only blank E_Grid leaves Monthly_Energy Row 14 SC/Import/PeakShaved totals as "" and embeds warning in HTML + Excel
        jb_csv = self.root / "Results" / "june_blank.csv"
        jb_csv.write_text("PVSYST 8.1.7\ndate;E_Grid;E_User\n;kWh;kWh\n01/06/24 12:00;;50\n01/06/24 13:00;;50\n", encoding="utf-8")
        rep_jb = generate_report(
            workspace=self.root, title="JuneBlank", output_name="jb.html", excel_output_name="jb.xlsx",
            scenarios=[{"label": "JB", "csv_name": "june_blank.csv", "installed_dc_kw": 100.0, "capex_total": 1000.0}],
            financial={"currency": "CNY", "project_life_years": 2},
            tariff={"mode": "self_consumption_flat", "import_tariff": 1.0, "feed_in_tariff": 0.0},
            language="en", dry_run=False,
        )
        wb_jb = load_workbook(rep_jb["excel_report_path"], data_only=False)
        ev_jb = _ExcelFormulaEvaluator(wb_jb)
        self.assertEqual(ev_jb.eval_cell("Monthly_Energy", "D14"), "")
        self.assertEqual(ev_jb.eval_cell("Monthly_Energy", "F14"), "")
        self.assertEqual(ev_jb.eval_cell("Monthly_Energy", "H14"), "")
        self.assertEqual(ev_jb.eval_cell("Monthly_Energy", "I14"), "")
        self.assertIn("E_User without valid", str(wb_jb["Monthly_Energy"]["A16"].value))
        self.assertIn("E_User without valid", (self.root / "Results" / "jb.html").read_text(encoding="utf-8"))

        # P2 #5: Excel report without financial/tariff preserves scenario capex_total on Assumptions & Scenario_Compare
        rep_nf = generate_report(
            workspace=self.root, title="NoFinCapex", output_name="nf_capex.html", excel_output_name="nf_capex.xlsx",
            scenarios=[{"label": "NF", "csv_name": self.csv_pv.name, "capex_total": 50.0}],
            language="en", dry_run=False,
        )
        wb_nf = load_workbook(rep_nf["excel_report_path"], data_only=False)
        self.assertEqual(wb_nf["Assumptions"]["B16"].value, 50.0)
        self.assertEqual(wb_nf["Scenario_Compare"]["D2"].value, 50.0)

        # P2 #6: symlink / reparse point lock target is refused before writing NUL byte
        from pvsyst_auto.workflows.excel_report import _file_publish_lock
        fake_st = _os.stat_result((_stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        real_lstat = _os.lstat
        with patch("pvsyst_auto.workflows.excel_report.os.lstat", side_effect=lambda p: fake_st if ".pvsyst_report_publish.lock" in str(p) else real_lstat(p)):
            with self.assertRaisesRegex(ValueError, "symlink or reparse point"):
                with _file_publish_lock(self.root / "Results"):
                    pass
