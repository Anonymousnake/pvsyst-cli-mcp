"""Bind AI-extracted numeric design values to caller-declared source text."""
from __future__ import annotations

import difflib
import re
from decimal import Decimal, InvalidOperation

from pvsyst_auto.validation import (
    append_issue as _issue,
    append_warning as _warn,
    is_finite_number as _is_number,
    is_printable_text,
)


SOURCE_KEYS = ("kind", "title", "locator", "text", "model")
SOURCE_KINDS = ("manufacturer", "site", "assumption")
DECLARATION_KEYS = ("field", "value", "unit", "source_id", "excerpt", "source_value_text",
                    "source_unit_text", "page")
DESIGN_KEYS = ("target_dc_kw", "max_dc_ac_ratio", "capacity_tolerance_pct", "voltage_standard",
               "design_basis_extra")
DESIGN_TARGETS = ("target_dc_kw", "max_dc_ac_ratio", "capacity_tolerance_pct")
BARE_VALUE_BUCKETS = ("temperatures", "effective_irradiance")
SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")

MAX_SOURCES = 16
MAX_SOURCE_TEXT_CHARS = 2 * 1024 * 1024
MAX_DECLARATIONS = 32
MAX_EXCERPT_CHARS = 4000
MAX_META_CHARS = 2000
MAX_IDENTITY_CHARS = 200
LABEL_LIMIT = 2000

DECIMAL_LITERAL = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
# A number may be written tightly against its unit (-0.25%/℃, 30A), so the
# right boundary only forbids a real continuation of the same literal. The left
# boundary also rejects a letter or a typographic minus, so '1e16', 'x16' and
# '−16' never yield 16.
NUMBER_EDGE_LEFT = re.compile(r"[0-9A-Za-z_.+-]")
UNICODE_MINUS = "\u2212\u2010\u2011\u2012\u2013\u2014\u2015\ufe63\uff0d"
UNIT_EDGE_LEFT = re.compile(r"[A-Za-z]")
UNIT_EDGE_RIGHT = re.compile(r"[0-9A-Za-z]")
# Model matching is stricter: a hyphen also keeps S6 from matching S6-EH...
MODEL_EDGE = re.compile(r"[0-9A-Za-z_./%²°\-]")

# Explicit literal aliases only: nothing is rescaled and no unit is inferred.
# mA is not A, kV is not V, % is not ratio.
CASE_SENSITIVE_UNIT_FORMS = {
    "MW": "MW",
    "MWh": "MWh",
    "mW": "mW",
    "mWh": "mWh",
}
UNIT_FORMS = {
    "degc": "degC", "°c": "degC",
    "v": "V",
    "a": "A",
    "w": "W", "wp": "W",
    "w/m2": "W/m2",
    "kw": "kW",
    "ratio": "ratio",
    "%": "%", "pct": "%", "percent": "%",
    "pct_per_degc": "pct_per_degC", "pct_c": "pct_per_degC", "%/°c": "pct_per_degC", "%/degc": "pct_per_degC", "%/c": "pct_per_degC",
    "v_per_degc": "V_per_degC", "v/°c": "V_per_degC", "v/degc": "V_per_degC",
    "a_per_degc": "A_per_degC", "a/°c": "A_per_degC", "a/degc": "A_per_degC",
    "ma/degc": "mA/degC", "ma/°c": "mA/degC", "ma/c": "mA/degC",
    "mv/degc": "mV/degC", "mv/°c": "mV/degC", "mv/c": "mV/degC",
    "mohm": "mOhm", "mω": "mOhm", "ohm": "Ohm", "ω": "Ohm",
    "ah": "Ah", "kwh": "kWh", "wh": "Wh", "kg": "kg", "m": "m", "mm": "mm",
    "count": "count", "cells": "cells", "strings": "strings", "cycles": "cycles",
    "years": "years", "yr": "yr",
}
_RELAXED_CN_UNITS = {
    "路": ("count", "strings"), "串": ("count", "strings", "cells"), "个": ("count",), "组": ("count",),
    "片": ("count", "cells"), "块": ("count", "cells"), "节": ("count", "cells"), "颗": ("count", "cells"),
    "支": ("count",), "台": ("count",), "通道": ("count",), "相": ("count",), "次": ("cycles",), "循环": ("cycles",),
    "年": ("years", "yr"), "瓦": ("W",), "千瓦": ("kW",), "兆瓦": ("MW",), "伏": ("V",), "伏特": ("V",),
    "安": ("A",), "安培": ("A",), "安时": ("Ah",), "千瓦时": ("kWh",), "度": ("kWh",), "瓦时": ("Wh",),
    "毫欧": ("mOhm",), "欧": ("Ohm",), "欧姆": ("Ohm",), "毫米": ("mm",), "米": ("m",),
    "千克": ("kg",), "公斤": ("kg",), "摄氏度": ("degC",),
}
_DIM_CHAIN_RE = re.compile(r"^\s*(?:[×xX*]\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*)+$")

FIELD_SPECS = {
    "temperatures.min_ambient_c": (("degC",), ("temperatures", "min_ambient_c")),
    "temperatures.min_module_operating_c": (("degC",), ("temperatures", "min_module_operating_c")),
    "temperatures.max_module_operating_c": (("degC",), ("temperatures", "max_module_operating_c")),
    "temperatures.annual_min_ambient_c": (("degC",), ("temperatures", "annual_min_ambient_c")),
    "envelope.cold_voc_v": (("V",), ("envelope", "cold_voc_v")),
    "envelope.cold_vmp_v": (("V",), ("envelope", "cold_vmp_v")),
    "envelope.hot_vmp_v": (("V",), ("envelope", "hot_vmp_v")),
    "coefficients.beta_voc": (("pct_per_degC", "V_per_degC"), ("coefficients", "beta_voc")),
    "coefficients.beta_vmp": (("pct_per_degC", "V_per_degC"), ("coefficients", "beta_vmp")),
    "coefficients.alpha_isc": (("pct_per_degC", "A_per_degC"), ("coefficients", "alpha_isc")),
    "coefficients.alpha_imp": (("pct_per_degC", "A_per_degC"), ("coefficients", "alpha_imp")),
    "module_limits.max_operating_current_a": (("A",), ("module_limits", "max_operating_current_a")),
    "module_limits.max_short_circuit_current_a": (("A",), ("module_limits", "max_short_circuit_current_a")),
    "mppt_limits.max_operating_current_a": (("A",), ("mppt_limits", "max_operating_current_a")),
    "mppt_limits.max_short_circuit_current_a": (("A",), ("mppt_limits", "max_short_circuit_current_a")),
    "effective_irradiance.max_irradiance_w_m2": (("W/m2",), ("effective_irradiance", "max_irradiance_w_m2")),
    "effective_irradiance.rear_gain_factor": (("ratio",), ("effective_irradiance", "rear_gain_factor")),
    "target_dc_kw": (("kW",), ("", "target_dc_kw")),
    "max_dc_ac_ratio": (("ratio",), ("", "max_dc_ac_ratio")),
    "capacity_tolerance_pct": (("%",), ("", "capacity_tolerance_pct")),
}


def _suggest_fields(bad_field: str, allowed_fields: list[str]) -> list[str]:
    """Return case-insensitive exact or close-match suggestions for a mistyped canonical field key."""
    if not isinstance(bad_field, str) or not bad_field.strip():
        return []
    needle = bad_field.strip().casefold()
    lower_map = {name.casefold(): name for name in allowed_fields}
    suggestions: list[str] = []
    if needle in lower_map:
        suggestions.append(lower_map[needle])
    for name in allowed_fields:
        if name not in suggestions and (name.casefold().startswith(needle) or needle in name.casefold()):
            suggestions.append(name)
    for match in difflib.get_close_matches(needle, list(lower_map.keys()), n=4, cutoff=0.55):
        canonical = lower_map[match]
        if canonical not in suggestions:
            suggestions.append(canonical)
    return suggestions[:4]


def _report_unknown_keys(container, allowed, prefix, result, label="Unknown key"):
    """Report unknown keys without assuming the keys are sortable strings."""
    unknown = container.keys() - allowed
    text_keys = sorted(key for key in unknown if isinstance(key, str))
    for key in text_keys:
        _issue(result, prefix + "." + key, label)
    if len(text_keys) != len(unknown):
        _issue(result, prefix, "Every object key must be a printable string")
    return bool(unknown)


def _norm_ws(value):
    return " ".join(str(value).split())


def _normalize_unit(token):
    if token is None:
        return None
    plain = str(token).strip().replace("²", "2").replace("℃", "°C")
    if plain in CASE_SENSITIVE_UNIT_FORMS:
        return CASE_SENSITIVE_UNIT_FORMS[plain]
    return UNIT_FORMS.get(plain.casefold(), plain)


_COUNT_WORD = re.compile(r"(?:count|mppts?|(?:mppt )?trackers?|(?:dc )?inputs?|strings?|channels?|"
                         r"cells?|diodes?|phases?|pcs|units?)", re.I | re.ASCII)


_COUNT_PHRASE = re.compile(r"(?P<prefix>(?:[a-z]+(?:-[a-z]+)* ){1,2})" + _COUNT_WORD.pattern,
                           re.I | re.ASCII)
_DIMENSION_WORDS = ((set(UNIT_FORMS) - {"count", "cells", "strings"}) | {u.casefold() for u in CASE_SENSITIVE_UNIT_FORMS}
                    | set("kv mv ma ka kva va cm km nm g mg c f k hz khz mhz ghz s ms h bar pa kpa "
                          "vdc vac amp amps ampere amperes volt volts watt watts kilowatt kilowatts megawatt "
                          "megawatts meter meters metre metres millimeters millimetres kilograms degrees celsius fahrenheit hertz "
                          "ohms inch inches in ft foot feet lb lbs pound pounds oz ounce ounces".split()))


def _count_token(token):
    if _COUNT_WORD.fullmatch(token):
        return True
    phrase = _COUNT_PHRASE.fullmatch(token)
    return bool(phrase and not _DIMENSION_WORDS.intersection(re.findall(r"[a-z]+", phrase["prefix"].lower())))


def _unit_matches(expected, token, *, strict_lexer: bool = True):
    """A unit token matches only by explicit literal alias; nothing is converted.

    An integer count or bare dimensionless ratio may omit a unit token when no
    conflicting unit follows the cited number; dimensional quantities still
    require literal unit evidence.
    """
    if expected == "count" and isinstance(token, str) and (token == "" or _count_token(token)):
        return True
    if expected == "ratio" and token == "":
        return True
    normalized = _normalize_unit(token)
    if not normalized:
        return False
    if normalized == expected:
        return True
    if not strict_lexer and normalized in _RELAXED_CN_UNITS:
        return expected in _RELAXED_CN_UNITS[normalized]
    return False


def _contains_token(text, token, edge):
    """True when token occurs inside text without touching an edge character."""
    if not token:
        return False
    start = 0
    while True:
        index = text.find(token, start)
        if index < 0:
            return False
        left = text[index - 1] if index else ""
        right = text[index + len(token)] if index + len(token) < len(text) else ""
        if not edge.match(left) and not edge.match(right):
            return True
        start = index + 1


def _continues_number_right(text, index):
    """True only when the character really continues the same numeric literal."""
    if index >= len(text):
        return False
    character = text[index]
    if character == ".":
        return index + 1 < len(text) and not text[index + 1].isspace()
    if "0" <= character <= "9":
        return True
    if character in "eE":
        tail = text[index + 1:index + 2]
        if tail in ("+", "-"):
            tail = text[index + 2:index + 3]
        return "0" <= tail <= "9"
    return False


def _number_token_positions(text, token):
    """End offsets of every occurrence that is not part of a longer literal."""
    ends = []
    start = 0
    while True:
        index = text.find(token, start)
        if index < 0:
            return ends
        left = text[index - 1] if index else ""
        left_ok = not NUMBER_EDGE_LEFT.match(left) and (not left or left not in UNICODE_MINUS)
        if left and left in "-–—~/":
            # A separator is not a unary minus or part of a model identifier.
            left_ok = (bool(token) and token[0].isdigit() and index >= 2 and text[index-2].isdigit()
                       and re.search(r"(?<![\w.+\-])\d+(?:\.\d+)?$", text[:index-1], re.ASCII) is not None)
        if left_ok and not _continues_number_right(text, index + len(token)):
            ends.append(index + len(token))
        start = index + 1


def _contains_number_token(text, token):
    """A numeric token never continues an adjacent literal: 16 is not taken from
    16.0, 160 or -16, while a tightly written unit may follow it."""
    return bool(_number_token_positions(text, token))


_LENGTH_UNITS = ("mm", "m")
_RANGE_UNITS = ("V", "A", "W", "kW", "kVA", "Hz")
_RANGE_CHAIN_RE = re.compile(r"^\s*(?:[-~–—]|to)\s*\d+(?:\.\d+)?\s*$", re.I)
_TEST_VOLTAGES = ("VNomEff1", "VNomEff2", "VNomEff3")
_VOLTAGE = r"(\d+(?:\.\d+)?)\s*(V)"
_VOLTAGE_SERIES = re.compile(rf"(?<![\w.+-]){_VOLTAGE}?\s*,\s+{_VOLTAGE}?\s*,\s+{_VOLTAGE}\b")
_CN_LONGER_PREFIX = {
    u: tuple(k for k in _RELAXED_CN_UNITS if len(k) > len(u) and k.startswith(u))
    for u in _RELAXED_CN_UNITS
}
_CN_LONGER_SUFFIX = {
    u: tuple(k for k in _RELAXED_CN_UNITS if len(k) > len(u) and k.endswith(u))
    for u in _RELAXED_CN_UNITS
}


_COUNT_HYPHENS = ("-", "\u2010", "\u2011", "\u2013")


def _bare_count_end(suffix):
    if not suffix:
        return True
    if re.match(r",\d", suffix):
        return False
    if re.match(r"\s+in\s+(?:series|parallel)\b", suffix, re.I):
        return True
    noun = re.match(r"(?:\s+|[\s]*[-\u2010\u2011\u2013][\s]*)(mppt trackers?|dc inputs?|\w+)\b", suffix, re.I)
    if noun and _COUNT_WORD.fullmatch(noun[1]):
        return True
    if re.match(r"\s+per\b", suffix, re.I):
        return False
    # A new, explicitly labeled field in a whitespace-normalized source.
    label = re.match(r"\s+([A-Za-z_]\w*)\s*[:=：|]", suffix)
    if (label and _normalize_unit(label[1]) == label[1]
            and label[1].casefold() not in UNIT_FORMS and label[1].casefold() not in _DIMENSION_WORDS):
        return True
    multi_label = re.match(r"\s+([A-Za-z_][A-Za-z_.-]*(?:[ \t]+[A-Za-z_()/-]+){1,5})\s*[:=：|]", suffix)
    if multi_label:
        first = multi_label[1].split()[0].rstrip(".")
        if (len(first) >= 2 and _normalize_unit(first) == first
                and first.casefold() not in UNIT_FORMS and first.casefold() not in _DIMENSION_WORDS):
            return True
    return not re.match(r"[ \t]*[-\w%°/²]", suffix)


def _unit_pairs(text, value_token, unit_token, *, strict_lexer, expected_unit, field=None):
    if not unit_token:
        if expected_unit == "count":
            if not value_token.isascii() or not value_token.isdigit():
                return
        elif expected_unit == "ratio":
            if not DECIMAL_LITERAL.fullmatch(value_token):
                return
        else:
            return
        for end in _number_token_positions(text, value_token):
            if _bare_count_end(text[end:]):
                yield end, end, "bare"
        return
    norm_tok = _normalize_unit(unit_token)
    if not strict_lexer and unit_token == "V" and (field is None or field in _TEST_VOLTAGES) and "," in text:
        for vector in _VOLTAGE_SERIES.finditer(text):
            if re.search(r"\d\s*[A-Za-z%]*,\s*$", text[:vector.start()]) or re.match(r"\s*,\s*\d", text[vector.end():]):
                continue
            for name, index in zip(_TEST_VOLTAGES, (1, 3, 5)):
                if (not field or name == field) and vector[index] == value_token:
                    offset = vector.start(index + 1) if vector[index + 1] else vector.start(6)
                    yield vector.end(index), offset, "suffix" if vector[2] and vector[4] else "shared_suffix"
        if field and re.search(r"\d\s*[A-Za-z%]*,\s+\d", text):
            return
    allow_dim_chain = (
        not strict_lexer
        and norm_tok in _LENGTH_UNITS
        and (expected_unit is None or expected_unit in _LENGTH_UNITS)
    )
    allow_range_chain = (
        not strict_lexer
        and norm_tok in _RANGE_UNITS
        and (expected_unit is None or expected_unit in _RANGE_UNITS)
    )
    longer_pref = _CN_LONGER_PREFIX.get(unit_token, ())
    longer_suff = _CN_LONGER_SUFFIX.get(unit_token, ())
    starts = []
    start = 0
    while True:
        index = text.find(unit_token, start)
        if index < 0:
            break
        left = text[index - 1] if index else ""
        right = text[index + len(unit_token)] if index + len(unit_token) < len(text) else ""
        cn_blocked = (
            any(text.startswith(longer, index) for longer in longer_pref)
            or any(index >= (len(longer) - len(unit_token)) and text.startswith(longer, index - (len(longer) - len(unit_token))) for longer in longer_suff)
        )
        if not UNIT_EDGE_LEFT.match(left) and not UNIT_EDGE_RIGHT.match(right) and not cn_blocked:
            starts.append(index)
        start = index + 1
    if not starts:
        return
    ends = _number_token_positions(text, value_token)
    for unit_start in starts:
        for end in ends:
            if unit_start < end:
                continue
            gap = text[end:unit_start]
            if not gap.strip() or (expected_unit == "count" and gap.strip() in _COUNT_HYPHENS and _count_token(unit_token)):
                yield end, unit_start, "suffix"
            elif allow_dim_chain and _DIM_CHAIN_RE.fullmatch(gap):
                yield end, unit_start, "dimensions"
            elif allow_range_chain and _RANGE_CHAIN_RE.fullmatch(gap):
                yield end, unit_start, "range"


def _unit_token_follows_number(text, value_token, unit_token, *, strict_lexer: bool = True, expected_unit: str | None = None):
    return any(_unit_pairs(text, value_token, unit_token, strict_lexer=strict_lexer, expected_unit=expected_unit))


def _contains_model(text, model):
    """Model matching uses a stricter boundary, so S6 never matches S6-EH..."""
    return _contains_token(text.casefold(), str(model).strip().casefold(), MODEL_EDGE)


def _decimal_of_value(value):
    """Exact decimal of the declared number without passing through float()."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value)
    return Decimal(str(value))


def _has_control_characters(text):
    return any(ord(character) < 32 and character not in "\n\r\t" or ord(character) == 127
               for character in text)


def _record(field, source_id, source, text, page, excerpt, value, unit, value_token, unit_token):
    """A citation record that keeps everything needed to replay the binding."""
    return {"field": field, "sourceID": source_id, "title": source["title"],
            "locator": source["locator"], "model": source.get("model"), "page": page,
            "excerpt": excerpt, "value": value, "unit": unit,
            "source_value_text": value_token, "source_unit_text": unit_token,
            "source_text_head": text[:160], "kind": source["kind"], "reference_match": False}


def _source_label(source_id, source, page, excerpt):
    """'sourceID title locator page excerpt' as a bounded, single-line citation."""
    parts = [source_id, _norm_ws(source["title"]), _norm_ws(source["locator"])]
    if page is not None:
        parts.append("page " + str(page))
    parts.append(excerpt)
    return " ".join(parts)[:LABEL_LIMIT]


def bind_source_values(*, manufacturer_model, sources, declarations, field_specs=FIELD_SPECS, strict_lexer=True,
                       component_model=None):
    """Bind numeric excerpts for a caller-owned field allowlist; never infer or fit values."""
    result = {"status": "blocked", "issues": [], "warnings": [], "values": {},
              "needs_review": False, "provenance": []}
    records = []
    reasons = []
    uncertain_fields = set()
    review_fields = set()

    if not is_printable_text(manufacturer_model, MAX_IDENTITY_CHARS):
        _issue(result, "manufacturer_model",
               "Provide the caller-resolved component identity as printable text up to "
               + str(MAX_IDENTITY_CHARS) + " characters")
        return result

    # ---- 1. declared sources: structure and size bounds ----
    clean_sources = {}
    total_text = 0
    if not isinstance(sources, dict):
        _issue(result, "sources", "Provide sources as an object of short ids")
    else:
        if len(sources) > MAX_SOURCES:
            _issue(result, "sources", "Declare at most " + str(MAX_SOURCES) + " sources")
        for source_id, entry in sources.items():
            prefix = "sources." + str(source_id)
            if not isinstance(source_id, str) or SOURCE_ID.fullmatch(source_id) is None:
                _issue(result, prefix, "Use a short id of at most 80 characters from letters, digits, _ . : -")
                continue
            if not isinstance(entry, dict):
                _issue(result, prefix, "Provide a source object")
                continue
            usable = not _report_unknown_keys(entry, SOURCE_KEYS, prefix, result, label="Unknown source key")
            if entry.get("kind") not in SOURCE_KINDS:
                _issue(result, prefix + ".kind", "Declare the kind as manufacturer, site or assumption")
                usable = False
            for name in ("title", "locator"):
                if not is_printable_text(entry.get(name), MAX_META_CHARS):
                    _issue(result, prefix + "." + name, "Provide printable text up to " + str(MAX_META_CHARS) + " characters")
                    usable = False
            if not isinstance(entry.get("text"), str) or not entry.get("text").strip():
                _issue(result, prefix + ".text", "Provide the declared extracted text")
                usable = False
            elif _has_control_characters(entry["text"]):
                _issue(result, prefix + ".text", "Remove NUL and control characters other than newline, "
                       "carriage return and tab")
                usable = False
            else:
                total_text += len(entry["text"])
                if total_text > MAX_SOURCE_TEXT_CHARS:
                    _issue(result, "sources", "Declared source text exceeds "
                           + str(MAX_SOURCE_TEXT_CHARS) + " characters")
                    return result
            if entry.get("model") is not None and not is_printable_text(entry["model"], MAX_META_CHARS):
                _issue(result, prefix + ".model", "Use printable text for the applicable model")
                usable = False
            if usable:
                page_refs = entry["locator"].partition("; PDF pages: ")[2]
                clean_sources[source_id] = entry, _norm_ws(entry["text"]), dict(re.findall(r"(\w+)=(\d+)", page_refs))

    if component_model:
        result["registered_source_ids"] = sorted(clean_sources)

    # ---- 3. declarations: structure, then citation binding ----
    if not isinstance(declarations, list):
        _issue(result, "declarations", "Provide declarations as a list")
        declarations = []
    elif len(declarations) > MAX_DECLARATIONS:
        _issue(result, "declarations", "Declare at most " + str(MAX_DECLARATIONS) + " records")
        return result

    accepted = {}
    pan_selections = {}
    citation_texts = {}
    for index, declaration in enumerate(declarations):
        prefix = "declarations[" + str(index) + "]"
        if not isinstance(declaration, dict):
            _issue(result, prefix, "Provide a declaration object")
            continue
        _report_unknown_keys(declaration, DECLARATION_KEYS, prefix, result,
                             label="Unknown declaration key")
        field = declaration.get("field")
        if not isinstance(field, str) or field not in field_specs:
            allowed_fields = sorted(field_specs.keys())
            suggestions = _suggest_fields(field, allowed_fields) if isinstance(field, str) else []
            if isinstance(field, str) and field.strip().casefold() == "imaxdc" and "IDCMax" in field_specs:
                suggestions = []
            msg = (
                f"Unknown field {field!r}; use one of the supported numeric fields for this entry point"
                + (f". Did you mean: {', '.join(suggestions)}?" if suggestions else "")
                + f" Allowed fields: {', '.join(allowed_fields)}"
            )
            if component_model and "IDCMax" in field_specs and str(field).strip().casefold() == "imaxdc":
                msg = f"Unknown field {field!r}. Native IMaxDC is a separate rating, not the IDCMax clipping limit."
            entry_issue: dict = {
                "field": prefix + ".field",
                "message": msg,
                "allowed_fields": allowed_fields,
            }
            if suggestions:
                entry_issue["did_you_mean"] = suggestions
            result["issues"].append(entry_issue)
            continue
        value = declaration.get("value")
        if not _is_number(value):
            _issue(result, field, "Use a finite strict numeric value")
            continue
        allowed_units, target = field_specs[field]
        unit = _normalize_unit(declaration.get("unit"))
        if unit not in allowed_units:
            result["issues"].append({
                "field": field,
                "message": "Declare the unit explicitly as " + " or ".join(allowed_units),
                "allowed_units": list(allowed_units),
            })
            continue
        source_id = declaration.get("source_id")
        if not isinstance(source_id, str) or source_id not in clean_sources:
            _issue(result, field, "Declare a source_id that exists in sources: " + ", ".join(sorted(clean_sources)))
            continue
        source, text_norm, original_pages = clean_sources[source_id]
        excerpt = declaration.get("excerpt")
        value_token = declaration.get("source_value_text")
        unit_token = declaration.get("source_unit_text")
        if not all(isinstance(raw, str) for raw in (excerpt, value_token, unit_token)):
            _issue(result, field, "Declare excerpt, source_value_text and source_unit_text as text")
            continue
        page = declaration.get("page")
        if page is not None and (isinstance(page, bool) or not isinstance(page, int) or page <= 0):
            _issue(result, field, "Use a positive integer page number")
            continue
        if field in original_pages and str(page) != original_pages[field]:
            _issue(result, field, "Cite the original PDF page for this field")
            continue
        excerpt_norm = _norm_ws(excerpt)
        record = _record(field, source_id, source, text_norm, page, excerpt_norm[:MAX_EXCERPT_CHARS],
                         value, unit, value_token, unit_token)
        records.append(record)
        if len(excerpt) > MAX_EXCERPT_CHARS:
            _issue(result, field, "The declared excerpt exceeds " + str(MAX_EXCERPT_CHARS) + " characters")
            continue
        if not unit_token.strip() and not (unit in ("count", "ratio") and unit_token == ""):
            _issue(result, field, "The excerpt must carry an explicit unit token for this field")
            continue
        if not excerpt_norm:
            _issue(result, field, "The declared excerpt is empty")
            continue
        if excerpt_norm not in text_norm:
            _issue(result, field, "The excerpt is not a whitespace-normalized contiguous fragment of the declared source text")
            continue
        # Cropping an excerpt must not turn an embedded model digit, a signed
        # number, or a dimensional unit into a standalone bare count.
        def intact(match):
            start, stop = match.span()
            if excerpt_norm.startswith(value_token) and start and (
                    NUMBER_EDGE_LEFT.match(text_norm[start - 1]) or text_norm[start - 1] in UNICODE_MINUS):
                return False
            if stop < len(text_norm):
                if unit_token and excerpt_norm.endswith(unit_token) and UNIT_EDGE_RIGHT.match(text_norm[stop]):
                    return False
                if not unit_token and excerpt_norm.endswith(value_token) and not _bare_count_end(text_norm[stop:]):
                    return False
            return True
        if not any(intact(m) for m in re.finditer(re.escape(excerpt_norm), text_norm)):
            _issue(result, field, "The excerpt cuts through the cited number or unit")
            continue
        if not _contains_number_token(excerpt_norm, value_token):
            _issue(result, field, "source_value_text does not occur in the excerpt as a standalone numeric token")
            continue
        selection = None
        if "VMaxIEC" in field_specs and source["kind"] != "assumption":
            from pvsyst_auto.components._pan_text import select_pan

            if source_id not in pan_selections:
                pan_selections[source_id] = select_pan(source["text"], component_model or source.get("model") or manufacturer_model)
            selection = pan_selections[source_id]
        contextual = selection and selection.metadata.get("context_unit_fields", {}).get(field)
        if contextual and field in ("Width", "Height", "Depth") and re.match(r"\w+_mm\s*[:=]", excerpt_norm):
            contextual = None
        if contextual:
            hit = selection.fields[field]
            model = source.get("model")
            if field not in original_pages and re.search(r"\.pdf\b", source["locator"], re.I):
                _issue(result, field, "Missing original PDF page for this PAN unit citation")
                continue
            if (not model or model.strip().casefold() != selection.metadata["selected_model"].casefold()
                    or (component_model and model.strip().casefold() != component_model.strip().casefold())
                    or hit[3:] != (value_token, unit_token) or _norm_ws(hit[2]) != excerpt_norm):
                _issue(result, field, "Use the complete PAN unit citation for the exact selected model")
                continue
        if not _unit_matches(unit, unit_token, strict_lexer=strict_lexer):
            _issue(result, field, "source_unit_text " + repr(unit_token) + " does not map to the declared unit "
                   + unit + "; no unit conversion is inferred")
            continue
        if not DECIMAL_LITERAL.fullmatch(value_token):
            _issue(result, field, "source_value_text must be a plain ASCII decimal literal with an ASCII sign and "
                   "decimal dot; separators, percent signs, unit suffixes and typographic minus signs are not "
                   "reinterpreted, so transcribe them while the source excerpt keeps the original text")
            continue
        try:
            token_value = Decimal(value_token)
        except InvalidOperation:
            _issue(result, field, "source_value_text is not a readable decimal literal")
            continue
        if token_value != _decimal_of_value(value):
            _issue(result, field, "source_value_text does not equal the declared value; no rescaling is applied")
            continue

        model = source.get("model")
        if model:
            identity = manufacturer_model
            scoped_assumption = (source["kind"] == "assumption" and (
                model.strip().casefold() == component_model.strip().casefold() if component_model is not None
                else (identity.casefold() == model.strip().casefold()
                      or identity.casefold().endswith(" " + model.strip().casefold()))))
            if not scoped_assumption and not _contains_model(text_norm, model):
                _issue(result, field, "The declared source text does not contain the exact model token " + repr(model)
                       + "; a family or group label is not a substitute")
                continue
            if not _contains_model(identity, model):
                _issue(result, field, "The source model " + repr(model) + " is not a standalone token of the "
                       "selected identity " + repr(identity) + "; the document may not apply to this design")
                continue
        else:
            if (source["kind"] == "assumption" and component_model
                    and not _contains_model(text_norm, component_model)):
                _issue(result, field, "An assumption without the component model in its text must declare that exact model")
                continue
            if not component_model:
                _warn(result, field, "The source declares no applicable model; applicability is not established")
            uncertain_fields.add(field)

        if component_model or selection or "PNomConv" in field_specs or "CapNomC10" in field_specs:
            from ._citation_spans import CitationText

            if source_id not in citation_texts:
                citation_texts[source_id] = CitationText(source["text"], component_model or model)
            spans = citation_texts[source_id].locate(
                excerpt_norm, field, value_token, unit_token, unit, strict=strict_lexer,
                selection=selection, context=contextual,
            )
            if not spans:
                scope = "selected PAN model" if selection else "selected model"
                _issue(result, field, f"No unambiguous number and standalone unit in the {scope} section or column")
                continue
            if spans["unit_binding"] in ("header", "key", "shared_suffix"):
                if not model or (component_model and model.strip().casefold() != component_model.strip().casefold()):
                    _issue(result, field, "Contextual units require the exact component model")
                    continue
                if selection and selection.metadata.get("ambiguities"):
                    _issue(result, field, "The selected PAN model or unit column is ambiguous")
                    continue
            record.update(spans)
        elif not _unit_token_follows_number(excerpt_norm, value_token, unit_token, strict_lexer=strict_lexer, expected_unit=unit):
            _issue(result, field, "source_unit_text is not a standalone unit written after the cited number token")
            continue

        if not contextual and selection and selection.material_text is not None:
            hit = selection.fields.get(field)
            header = record.get("unit_binding") == "header" and record.get("model_column") is not None
            if hit:
                matches = (hit[3] == value_token and (header or hit[4] == unit_token)
                           and excerpt_norm in _norm_ws(hit[2]))
            else:
                matches = header and field in ("MuISC", "muVocSpec", "muPmpReq", "VMaxIEC", "NCelS", "BifacialityFactor")
            if not matches:
                _issue(result, field, "The cited value is not in the selected PAN model section or column; "
                       "provide an unambiguous model-specific citation")
                continue

        if field == "temperatures.min_ambient_c" and source["kind"] == "manufacturer":
            _warn(result, field, "A manufacturer document is cited for the design minimum ambient temperature; "
                  "the quote does not establish a site extreme")
            review_fields.add(field)

        record["reference_match"] = True
        accepted.setdefault(field, []).append({
            "value": value, "unit": unit, "target": target, "source_id": source_id,
            "source_kind": source["kind"], "page": page,
            "label": _source_label(source_id, source, page, excerpt_norm)})

    # ---- 4. one value per field: a duplicate is never resolved by last-wins ----
    for field, entries in list(accepted.items()):
        if len(entries) > 1:
            _issue(result, field, "Duplicate declarations for this field ("
                   + ", ".join(entry["label"][:80] for entry in entries) + "); resolve the conflict explicitly")
            del accepted[field]
    result["provenance"] = records
    result["values"] = accepted
    assumptions = sorted(field for field, entries in accepted.items()
                         if entries[0]["source_kind"] == "assumption")
    if assumptions:
        reasons.append("Values rely on declared assumptions, not on manufacturer sources: " + ", ".join(assumptions))
    if uncertain_fields:
        reasons.append("Source applicability is not established (no applicable model declared) for: "
                       + ", ".join(sorted(uncertain_fields)))
    if review_fields:
        reasons.append("Site-extreme validity is not established by the quote for: "
                       + ", ".join(sorted(review_fields)))
    result["needs_review"] = bool(reasons)
    result["status"] = "blocked" if result["issues"] else "needs_review" if reasons else "ready"
    if reasons:
        result["warnings"].append({"field": "review", "message": " | ".join(reasons)})
    return result
