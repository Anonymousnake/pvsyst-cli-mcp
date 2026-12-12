"""Country labels and load blockers observed in PVsyst native weather workflows."""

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
