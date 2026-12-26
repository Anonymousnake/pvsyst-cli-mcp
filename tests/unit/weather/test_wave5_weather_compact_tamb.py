"""Wave 5 regressions for BLIND-023c (compact annual_mean_tamb_c) and BLIND-024c (schema/variant hints)."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import unittest

from pvsyst_auto.api import weather


NON_LEAP_HOURS = (744, 672, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744)
LEAP_HOURS = (744, 696, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744)


def _month_rows(hours_by_month, tamb_by_month, *, ghi=100.0, dhi=40.0):
    return [
        {
            "month": idx + 1,
            "rows": hours,
            "GHI": {"finite_samples": hours, "observed_kwh_m2": ghi},
            "DHI": {"finite_samples": hours, "observed_kwh_m2": dhi},
            "Tamb": {"finite_samples": hours, "observed_mean_degC": tamb},
        }
        for idx, (hours, tamb) in enumerate(zip(hours_by_month, tamb_by_month))
    ]


class Wave5WeatherCompactTambTests(unittest.TestCase):
    def test_compact_preparation_computes_hours_weighted_annual_mean_tamb_non_leap_and_leap(self):
        # Distinct February temperature proves sample-count weighting differs from simple 12-month mean
        # and reflects the 29-day leap February (8,784 h) vs 28-day non-leap February (8,760 h).
        monthly_tamb = [20.0, -10.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0]
        unweighted_mean = sum(monthly_tamb) / 12.0
        self.assertEqual(unweighted_mean, 17.5)

        for label, hours, expected_total_h, expected_tamb in (
            ("non_leap_8760", NON_LEAP_HOURS, 8760, round((8088 * 20.0 + 672 * -10.0) / 8760, 3)),
            ("leap_8784", LEAP_HOURS, 8784, round((8088 * 20.0 + 696 * -10.0) / 8784, 3)),
        ):
            with self.subTest(label=label):
                self.assertEqual(sum(hours), expected_total_h)
                prepared = {
                    "status": "prepared",
                    "inspection": {
                        "valid": True,
                        "rows": expected_total_h,
                        "months": _month_rows(hours, monthly_tamb, ghi=125.5, dhi=50.25),
                    },
                }
                compact = weather._compact_preparation(prepared)
                insp = compact["inspection"]
                self.assertNotIn("months", insp)
                self.assertEqual(insp["monthly_row_count"], 12)
                self.assertEqual(insp["annual_ghi_kwh_m2"], 125.5 * 12)
                self.assertEqual(insp["annual_dhi_kwh_m2"], 50.25 * 12)
                self.assertEqual(insp["annual_mean_tamb_c"], expected_tamb)
                self.assertNotEqual(insp["annual_mean_tamb_c"], unweighted_mean)
                self.assertTrue(compact["details_omitted"])
                # Original prepared dict must not be mutated.
                self.assertIn("months", prepared["inspection"])

    def test_compact_preparation_preserves_existing_annual_mean_tamb_and_skips_invalid_rows(self):
        base_rows = _month_rows(NON_LEAP_HOURS, [15.0] * 12)
        existing = {
            "inspection": {"valid": True, "annual_mean_tamb_c": 12.345, "months": deepcopy(base_rows)},
        }
        self.assertEqual(weather._compact_preparation(existing)["inspection"]["annual_mean_tamb_c"], 12.345)

        bad_cases = {
            "missing_tamb_key": lambda rows: rows[0].pop("Tamb"),
            "none_tamb": lambda rows: rows[3].__setitem__("Tamb", None),
            "non_dict_tamb": lambda rows: rows[2].__setitem__("Tamb", [744, 15.0]),
            "zero_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", 0),
            "negative_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", -5),
            "bool_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", True),
            "float_samples": lambda rows: rows[1]["Tamb"].__setitem__("finite_samples", 672.0),
            "none_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", None),
            "nan_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", float("nan")),
            "inf_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", float("inf")),
            "neg_inf_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", float("-inf")),
            "bool_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", False),
            "str_mean": lambda rows: rows[4]["Tamb"].__setitem__("observed_mean_degC", "15.0"),
        }
        for name, mutate in bad_cases.items():
            with self.subTest(case=name):
                rows = deepcopy(base_rows)
                mutate(rows)
                compact = weather._compact_preparation({"inspection": {"valid": True, "months": rows}})
                insp = compact["inspection"]
                self.assertNotIn("annual_mean_tamb_c", insp)
                self.assertEqual(insp["monthly_row_count"], 12)
                self.assertEqual(insp["annual_ghi_kwh_m2"], 1200.0)
                self.assertEqual(insp["annual_dhi_kwh_m2"], 480.0)

        # Bool GHI/DHI values are also rejected safely.
        bool_ghi_rows = deepcopy(base_rows)
        bool_ghi_rows[0]["GHI"]["observed_kwh_m2"] = True
        compact_bool = weather._compact_preparation({"inspection": {"valid": True, "months": bool_ghi_rows}})
        self.assertNotIn("annual_ghi_kwh_m2", compact_bool["inspection"])
        self.assertEqual(compact_bool["inspection"]["annual_mean_tamb_c"], 15.0)

        # Non-valid inspection or fewer than 12 months must not emit annual_mean_tamb_c.
        for report in (
            {"valid": False, "months": deepcopy(base_rows)},
            {"valid": None, "months": deepcopy(base_rows)},
            {"valid": True, "months": deepcopy(base_rows[:11])},
        ):
            compact = weather._compact_preparation({"inspection": report})
            self.assertNotIn("annual_mean_tamb_c", compact["inspection"])


if __name__ == "__main__":
    unittest.main()
