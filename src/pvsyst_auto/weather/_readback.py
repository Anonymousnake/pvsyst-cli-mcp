"""Compare bound weather import and quality records with native time-series output."""
from __future__ import annotations

import csv
import hashlib
import io
from itertools import zip_longest
import math
from pathlib import Path

from pvsyst_auto.native.cli import iter_result_csv, result_units
from ._monthly_bias import checked_calibration
from .preparation import SUPPORTED_STEP_MINUTES, _irradiance_scales, _source_weather_rows, number, read_bytes


def _bound_csv(asset, columns):
    data = read_bytes(Path(asset["path"]))
    if hashlib.sha256(data).hexdigest() != asset["sha256"]:
        raise ValueError("Prepared weather evidence changed before native readback: " + Path(asset["path"]).name)
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    if reader.fieldnames != list(columns):
        raise ValueError("Unexpected columns in prepared weather evidence: " + Path(asset["path"]).name)
    return reader


def compare_native_weather(csv_path, source, report):
    """Compare matched native rows to source values and the exact verified CLI import CSV."""
    units = result_units(csv_path, strict=True)
    for key in ("GlobHor", "DiffHor"):
        if units.get(key) not in ("W/m2", "W/m\u00b2"):
            raise ValueError("Native weather comparison requires " + key + " in W/m2")
    if units.get("T_Amb") not in ("degC", "deg.C", "\u00b0C"):
        raise ValueError("Native weather comparison requires T_Amb in degrees C")
    names = ("GlobHor", "DiffHor", "T_Amb")
    wind = "WindVel" in report["units"]
    if wind:
        if units.get("WindVel") != "m/s" or report["units"]["WindVel"] != "m/s":
            raise ValueError("Native wind comparison requires WindVel in m/s")
        names += ("WindVel",)
    stats = {k: {"max_abs_delta": 0.0, "signed_delta_sum": 0.0, "outside_review_threshold": 0,
                 "samples": 0, "max_abs": 0.0, "abs_sum": 0.0, "squared_sum": 0.0} for k in names}
    months = {m: {k: {"samples": 0, "signed_delta_sum": 0.0, "max_abs_delta": 0.0} for k in names} for m in range(1, 13)}
    source_names = ("GHI", "DHI", "Tamb")
    scales = (*_irradiance_scales(report), 1)
    thresholds = (0.1, 0.1, 0.01)
    if wind:
        source_names += ("WindVel",)
        scales += (1,)
        thresholds += (0.001,)
    detail_limit, differences, affected_hours = 10, [], set()
    count, previous, steps = 0, None, set()
    imported_asset, station = report.get("native_import"), report.get("station_source")
    imported = _bound_csv(imported_asset, ["Date", *source_names]) if imported_asset else None
    summary = None
    if "monthly_ghi_calibration" in report:
        if imported is None:
            raise ValueError("Monthly GHI calibration requires bound native import evidence")
        summary = checked_calibration(report, report["monthly_ghi_calibration"])
    quality = None
    if station:
        from pvsyst_auto.contracts.weather import QUALITY_LEDGER_COLUMNS

        quality = _bound_csv(station["quality_file"], QUALITY_LEDGER_COLUMNS)
    by_quality = {}
    for native, expected in zip_longest(iter_result_csv(csv_path, strict=True),
                                       _source_weather_rows(source, report, include_wind=wind)):
        if native is None or expected is None or native[1][0] != expected[0]:
            raise ValueError("Native weather labels/row count differ from the prepared CSV")
        header, row = native
        stamp = expected[0]
        if previous is not None:
            steps.add(round((stamp - previous).total_seconds() / 60.0, 6))
        previous = stamp
        iso_stamp = stamp.isoformat(timespec="minutes")
        import_row = next(imported, None) if imported is not None else None
        if imported is not None and (import_row is None or import_row.get("Date") != stamp.isoformat(sep=" ", timespec="minutes")):
            raise ValueError("Prepared import CSV timestamp/coverage differs from source at " + iso_stamp)
        quality_row = next(quality, None) if quality is not None else None
        if quality is not None and (quality_row is None or quality_row["local_interval_start"] != iso_stamp):
            raise ValueError("Weather quality ledger timestamp/coverage differs from source at " + iso_stamp)
        quality_stats = None
        if quality_row:
            quality_stats = by_quality.setdefault(quality_row["quality_state"], {"rows": 0, "outside_review_threshold": dict.fromkeys(names, 0)})
            quality_stats["rows"] += 1
        for key, source_key, original, scale, thresh in zip(names, source_names, expected[1:], scales, thresholds, strict=True):
            if header.count(key) != 1 or not math.isfinite(value := row[header.index(key)]):
                raise ValueError("Missing/ambiguous/nonfinite native weather: " + key)
            ref = original * scale
            if key == "WindVel" and value < 0:
                raise ValueError("Negative native WindVel at " + iso_stamp)
            if summary is not None and source_key in ("GHI", "DHI"):
                ref *= summary["months"][stamp.month - 1]["scale_factor"]
            imported_value = number(import_row[source_key]) if import_row is not None else None
            if imported_value is not None and not math.isclose(imported_value, ref, rel_tol=1e-12, abs_tol=1e-10):
                raise ValueError(f"Prepared import CSV {source_key} differs from source normalization at {iso_stamp}")
            delta = value - ref
            s, m = stats[key], months[stamp.month][key]
            s["max_abs_delta"] = s["max_abs"] = max(s["max_abs_delta"], abs(delta))
            s["signed_delta_sum"] += delta
            if abs(delta) > thresh:
                affected_hours.add(stamp.replace(minute=0, second=0, microsecond=0))
                s["outside_review_threshold"] += 1
                if quality_stats is not None:
                    quality_stats["outside_review_threshold"][key] += 1
                if s["outside_review_threshold"] <= detail_limit:
                    detail = {"timestamp": iso_stamp, "variable": key, "unit": units[key], "source_variable": source_key,
                              "source_unit": report["units"][source_key], "source_value": original,
                              "normalized_source_value": ref, "native_value": value,
                              "delta": delta, "review_threshold": thresh}
                    if import_row is not None:
                        detail["import_value"] = imported_value
                    if quality_row:
                        detail["source_quality"] = {key: quality_row[key] for key in ("source_file", "source_line", "source_label",
                                                                                     "quality_state", "source_quality", "source_reason")}
                    differences.append(detail)
            s["samples"] += 1
            s["abs_sum"] += abs(delta)
            s["squared_sum"] += delta * delta
            m["samples"] += 1
            m["signed_delta_sum"] += delta
            m["max_abs_delta"] = max(m["max_abs_delta"], abs(delta))
        count += 1
    if (imported is not None and next(imported, None) is not None) or (quality is not None and next(quality, None) is not None):
        raise ValueError("Prepared import CSV or quality ledger has extra timestamps")
    if station and {state: item["rows"] for state, item in by_quality.items()} != station["quality_counts"]:
        raise ValueError("Weather quality ledger does not match preparation counts")
    for s in stats.values():
        n = s["samples"]
        s["mean_signed"] = s["signed_delta_sum"] / n if n else None
        s["mae"] = s["abs_sum"] / n if n else None
        s["rmse"] = math.sqrt(s["squared_sum"] / n) if n else None
        del s["abs_sum"], s["squared_sum"]
    monthly = [
        {"month": m, "samples": months[m]["GlobHor"]["samples"],
         **{k: {"samples": months[m][k]["samples"], "signed_delta_sum": months[m][k]["signed_delta_sum"],
                "mean_signed": (months[m][k]["signed_delta_sum"] / months[m][k]["samples"] if months[m][k]["samples"] else None),
                "max_abs_delta": months[m][k]["max_abs_delta"]} for k in names}}
        for m in range(1, 13)
    ]
    step_minutes = sorted(steps)
    regular_hourly = step_minutes == [60.0]
    regular_step = step_minutes[0] if len(step_minutes) == 1 and step_minutes[0] in tuple(float(s) for s in SUPPORTED_STEP_MINUTES) else None
    outside = sum(s["outside_review_threshold"] for s in stats.values())
    omitted = outside - len(differences)
    return {
        **({"monthly_ghi_calibration": summary} if summary is not None else {}),
        "rows": count, "timestamps_match": True, "columns": stats,
        "input_boundary": {"source_to_import": "matched" if imported_asset else "not_observed",
                           "import_sha256": imported_asset["sha256"] if imported_asset else None,
                           "met": report.get("met_file"), "all_intervals_compared": True},
        "quality": {"by_state": by_quality, "excluded_from_comparison": 0} if station else None,
        "needs_review": outside > 0, "simulation_readback_status": "needs_review" if outside else "matched",
        "difference_details": {"samples": differences, "limit_per_variable": detail_limit,
                               "affected_hour_count": len(affected_hours),
                               "affected_hours": [stamp.isoformat(timespec="minutes") for stamp in sorted(affected_hours)[:100]],
                               "affected_hours_truncated": len(affected_hours) > 100,
                               "total_outside_review_threshold": outside, "omitted_count": omitted,
                               "truncated": omitted > 0},
        "review_thresholds": {"irradiance_w_m2": 0.1, "temperature_degC": 0.01, **({"wind_m_s": 0.001} if wind else {})},
        "step_minutes": step_minutes, "regular_hourly_step": regular_hourly, "regular_step_minutes": regular_step,
        "signed_energy_delta_kwh_m2": {k: (stats[k]["signed_delta_sum"] * (regular_step / 60.0) / 1000.0 if regular_step is not None else None) for k in ("GlobHor", "DiffHor")},
        "temperature_mean_delta_degC": stats["T_Amb"]["mean_signed"],
        "monthly": monthly, "reported_delta_measures": ["MAE", "RMSE", "mean_signed", "max_abs"],
    }
