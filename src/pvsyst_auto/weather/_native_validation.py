"""Country labels and load blockers observed in PVsyst native weather workflows."""

import re


def validate_wind_column(mapping, step):
    if (step != 60 or not isinstance(mapping, dict) or set(mapping) != {"column", "unit"}
            or not isinstance(mapping["column"], str) or not mapping["column"].strip() or mapping["unit"] != "m/s"):
        raise ValueError("Wind requires an explicit hourly speed column and unit m/s")
    if re.search(r"km[/_ ]?h|kph|mph|knots?|gust|direction", mapping["column"], re.I):
        raise ValueError("Wind column label conflicts with wind speed in m/s")
    return mapping["column"]


def check_wind_flags(segments):
    flags = segments.get("root", {}).get("Flags", [])
    if len(flags) != 1 or flags[0]["value"].upper() != "$01C3":
        raise ValueError("Generated MET lacks the verified hourly WindVel import flags")

# Labels emitted by create-site. Other codes are checked against the actual SIT.
COUNTRY_LABELS = {"AU": "Australia", "CN": "China", "US": "United States"}
CLEARNESS_LOAD_BLOCKER = (
    "The clearness index of the best clear days is way too high with respect to the clear day model."
)


def check_country_label(csv_label, country_code, native_label):
    if csv_label.casefold() not in (country_code.casefold(), native_label.casefold()):
        raise ValueError(
            f"CSV #Country {csv_label!r} conflicts with country_code {country_code!r}; "
            f"use #Country {native_label!r} (PVsyst label) or {country_code!r} (ISO alpha-2)."
        )


def native_load_blockers(conversion):
    lines = [*conversion["warnings"], *conversion["diagnostics"].splitlines()]
    return [CLEARNESS_LOAD_BLOCKER] if any(
        line.strip().casefold() == CLEARNESS_LOAD_BLOCKER.casefold() for line in lines
    ) else []
