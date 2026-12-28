"""Physical inverter ratings that span clauses or have no native scalar input."""
from __future__ import annotations

import re
from math import isclose


_NUMBER = r"\d+(?:\.\d+)?"
_TOTALS = re.compile(
    rf"dc\s+totals?\s+per\s+(?:inverter|unit)\s*[:=]\s*({_NUMBER})\s*(A)\s+operating"
    rf"(?:,\s*({_NUMBER})\s*(A)\s+short[- ]circuit)?"
    rf"(?:,\s*maximum\s+connected\s+power\s*[:=]?\s*({_NUMBER})\s*(kWp))?", re.I,
)
_TEST_VOLTAGES = re.compile(
    rf"efficiency\s+test\s+voltages\s*[:=]?\s*({_NUMBER})\s*(V)?\s*,\s*"
    rf"({_NUMBER})\s*(V)?\s*,\s*({_NUMBER})\s*(V)", re.I,
)
_TERMINAL = re.compile(
    rf"each\s+terminal\s+carries\s+(one|\d+)\s+strings?(?:\s+with\s+(?:a\s+)?({_NUMBER})\s*(A)\s+fuse)?$", re.I,
)
_FREQUENCY_LABEL = re.compile(
    r"(?:(?:(transformerless)\s+)?(?:single|three)[ -]+phase\s+output\s+at\s+"
    r"|(?:(?:nominal|rated)\s+)?(?:(?:ac|grid)\s+)?frequency\s*[:=]\s*)", re.I,
)
_AMBIENT = re.compile(rf"continuous\s+output\s+through\s+({_NUMBER})\s*(°?C)\s+ambient", re.I)
TEST_VOLTAGES = ("VNomEff1", "VNomEff2", "VNomEff3")
_SUPPLEMENTAL = (
    "max_input_current_per_mppt_a", "max_isc_per_mppt_a", "nominal_dc_voltage_v",
    "start_voltage_v", "terminal_rating_a", "string_fuse_a", "inputs_per_mppt",
    "strings_per_terminal", "max_isc_total_a", "max_connected_kwp", "frequency_hz", "continuous_output_ambient_c",
    "transformerless", "overload_allowed", "power_factor", "power_sharing_per_inverter", "cross_unit_pooling",
)


def prose_ratings(row):
    def rating(raw, unit, token):
        return float(raw), unit, row, raw, token

    if re.match(r"dc\s+totals?\s+per\s+(?:inverter|unit)\b", row, re.I):
        match = _TOTALS.fullmatch(row)
        if not match:
            yield "IDCMax", None
            return
        for key, unit, index in (("IDCMax", "A", 1), ("max_isc_total_a", "A", 3), ("max_connected_kwp", "kWp", 5)):
            if raw := match[index]:
                yield key, rating(raw, unit, match[index + 1]) if 0 < float(raw) <= 20000 else None
    elif re.match(r"efficiency\s+test\s+voltages\b", row, re.I):
        match = _TEST_VOLTAGES.fullmatch(row)
        for key, index in zip(TEST_VOLTAGES, (1, 3, 5)):
            yield key, rating(match[index], "V", match[index + 1] or match[6]) if match else None
    elif re.search(r"\beach\s+terminal\s+carries\b", row, re.I):
        match = _TERMINAL.search(row)
        if not match:
            yield "string_fuse_a" if re.search(r"\bfuse\b", row, re.I) else "strings_per_terminal", None
            return
        count = 1 if match[1].lower() == "one" else int(match[1])
        yield "strings_per_terminal", (count, "count", row, match[1], "") if count > 0 else None
        if match[2]:
            yield "string_fuse_a", rating(match[2], "A", match[3]) if float(match[2]) > 0 else None
    elif label := _FREQUENCY_LABEL.match(row):
        match = re.fullmatch(r"(50|60)\s*(Hz)", row[label.end():], re.I)
        yield "frequency_hz", rating(match[1], "Hz", match[2]) if match else None
        if label[1]:
            yield "transformerless", (True, None, row, label[1], "")
    elif re.match(r"continuous\s+output\s+through\b", row, re.I):
        match = _AMBIENT.fullmatch(row)
        yield "continuous_output_ambient_c", rating(match[1], "degC", match[2]) if match else None
    elif match := re.fullmatch(r"power\s*sharing\s*:\s*(enabled|disabled) within each (?:physical )?inverter only", row, re.I):
        yield "power_sharing_per_inverter", (match[1].lower() == "enabled", None, row, match[1], "")
    elif match := re.fullmatch(r"(no) (overload|cross-unit pooling)", row, re.I):
        key = "overload_allowed" if match[2].lower() == "overload" else "cross_unit_pooling"
        yield key, (False, None, row, match[1], "")
    elif match := re.search(r"continuous at (unity) (PF)$", row, re.I):
        yield "power_factor", (1, "ratio", row, match[1], match[2])


def finish_ratings(fields, meta, ambiguous):
    if ambiguous.intersection(TEST_VOLTAGES):
        ambiguous.update(TEST_VOLTAGES)
    elif all(key in fields for key in TEST_VOLTAGES):
        voltages = [fields[key][0] for key in TEST_VOLTAGES]
        minimum = fields.get("VMppMin", (1,))[0]
        maximum = fields.get("VAbsMax", (2000,))[0]
        if minimum <= voltages[0] < voltages[1] < voltages[2] <= maximum:
            meta["efficiency_test_voltages_v"] = voltages
        else:
            ambiguous.update(TEST_VOLTAGES)
    for name in _SUPPLEMENTAL:
        if name in fields:
            value, unit, excerpt, raw, token = fields.pop(name)
            meta[name] = int(value) if unit == "count" else value
            meta.setdefault("metadata_only_fields", {})[name] = dict(
                value=value, unit=unit, excerpt=excerpt, source_value_text=raw, source_unit_text=token,
            )
    if "NbMPPT" in fields:
        trackers = fields["NbMPPT"][0]
        for per, total in (("max_input_current_per_mppt_a", "IDCMax"), ("max_isc_per_mppt_a", "max_isc_total_a")):
            if per not in meta:
                continue
            computed = trackers * meta[per]
            stated = fields[total][0] if total in fields else meta.get(total)
            if stated is not None and stated > computed and not isclose(stated, computed):
                ambiguous.add(total)
            elif total == "IDCMax" and stated is None and total not in ambiguous:
                meta["inferred_total_idc_max_a"] = round(computed, 2)
    if "VAbsMax" in fields:
        for name in ("start_voltage_v", "nominal_dc_voltage_v"):
            if meta.get(name, 0) > fields["VAbsMax"][0]:
                ambiguous.add(name)
    if "max_isc_per_mppt_a" in meta and meta["max_isc_per_mppt_a"] < meta.get("max_input_current_per_mppt_a", 0):
        ambiguous.add("max_isc_per_mppt_a")
    if "IDCMax" in fields and "max_isc_total_a" in meta and meta["max_isc_total_a"] < fields["IDCMax"][0]:
        ambiguous.add("max_isc_total_a")
    for key in ambiguous:
        fields.pop(key, None)
        meta.pop(key, None)
        if key in meta.get("metadata_only_fields", {}):
            meta["metadata_only_fields"][key]["reason"] = "Conflicting rating; withheld pending reconciliation"
