"""Fractional-timezone clock policy and energy-preserving hourly overlap rebinning."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


@dataclass(frozen=True)
class ClockPolicy:
    """Verified simulation clock policy derived from an IANA civil timezone."""

    mode: str  # "exact_whole_hour" | "half_hour_rebin" | "utc_clock_quarter_hour"
    civil_timezone_name: str
    civil_offset_hours: float
    sim_offset_hours: int | float
    warning: str | None = None

    @property
    def is_half_hour(self) -> bool:
        return self.mode == "half_hour_rebin"

    @property
    def is_utc_fallback(self) -> bool:
        return self.mode == "utc_clock_quarter_hour"

    def offset_label(self) -> str:
        val = self.sim_offset_hours
        if isinstance(val, int):
            return f"UTC{val:+d}"
        return f"UTC{val:+.1f}"

    def metadata_dict(self) -> dict[str, Any]:
        return {
            "clock_mode": self.mode,
            "civil_timezone_name": self.civil_timezone_name,
            "civil_utc_offset_hours": self.civil_offset_hours,
            "simulation_utc_offset_hours": self.sim_offset_hours,
        }


def classify_utc_offset(
    timezone_name: str,
    offset_seconds: int,
    *,
    min_hours: int = -12,
    max_hours: int = 12,
    error_cls: type[Exception] = ValueError,
) -> ClockPolicy:
    """Classify a constant standard UTC offset into whole-hour, half-hour rebin, or quarter-hour UTC."""
    civil_hours = offset_seconds / 3600.0
    rem = offset_seconds % 3600
    if rem == 0:
        whole = offset_seconds // 3600
        policy = ClockPolicy(
            mode="exact_whole_hour",
            civil_timezone_name=timezone_name,
            civil_offset_hours=float(whole),
            sim_offset_hours=whole,
            warning=None,
        )
    elif rem == 1800:
        half_h = round(civil_hours, 1)
        policy = ClockPolicy(
            mode="half_hour_rebin",
            civil_timezone_name=timezone_name,
            civil_offset_hours=half_h,
            sim_offset_hours=half_h,
            warning=(
                f"{timezone_name!r} has a half-hour standard offset (UTC{half_h:+.1f}). "
                "Hourly UTC provider intervals were energy-conservingly rebinned (50%/50% overlap, "
                "assuming uniform within-hour irradiance) onto local standard HH:00 intervals at "
                f"TimeZone={half_h}."
            ),
        )
    elif rem in (900, 2700):
        q_h = round(civil_hours, 2)
        policy = ClockPolicy(
            mode="utc_clock_quarter_hour",
            civil_timezone_name=timezone_name,
            civil_offset_hours=q_h,
            sim_offset_hours=0,
            warning=(
                f"{timezone_name!r} has a quarter-hour standard offset (UTC{q_h:+.2f}); "
                "PVsyst .SIT files store TimeZone to 1 decimal place (which rounds quarter-hour offsets by 3 min). "
                "Lossless UTC+0.0 hourly intervals (TimeZone=0) are preserved with real site coordinates; "
                "ensure any hourly load or curtailment schedules use UTC+0 timestamps."
            ),
        )
    else:
        raise error_cls(
            f"standard offset of {timezone_name!r} is {civil_hours:.4f} h (not whole, half, or quarter hour); "
            "unsupported fractional offset."
        )

    if not (min_hours <= policy.sim_offset_hours <= max_hours):
        raise error_cls(
            f"standard offset {civil_hours:+g} h is outside the installed PVsyst CLI profile {min_hours}..{max_hours}. "
            "The IANA offset itself is real geography, not a data error: this module simply does not create-site or shift a "
            "time zone that the installed profile cannot express, so the run is blocked instead of silently rewriting the offset"
        )
    return policy


def rebin_half_hour_cyclic(
    utc_by_idx: dict[int, tuple[float, float, float]],
    *,
    offset_hours: float,
    period: int = 8760,
) -> list[tuple[float, float, float]]:
    """Rebin cyclic UTC hourly tuples (ghi, dhi, tamb) to local half-hour standard HH:00 intervals.

    For local hour h = [h, h+1] at offset k + 0.5 (k = floor(offset_hours)), the UTC interval is
    [h - k - 0.5, h - k + 0.5], overlapping 50% with UTC slot (h - k - 1) and 50% with slot (h - k).
    """
    k = math.floor(offset_hours)
    out: list[tuple[float, float, float]] = []
    for h in range(period):
        g_a, d_a, t_a = utc_by_idx[(h - k - 1) % period]
        g_b, d_b, t_b = utc_by_idx[(h - k) % period]
        g = 0.5 * (g_a + g_b)
        d = min(g, 0.5 * (d_a + d_b))
        t = 0.5 * (t_a + t_b)
        out.append((g, d, t))
    return out


def rebin_half_hour_linear(
    padded_utc_rows: list[tuple[float, float, float]],
) -> list[tuple[float, float, float]]:
    """Rebin N+1 consecutive UTC hourly tuples (ghi, dhi, tamb) into N local half-hour intervals."""
    if len(padded_utc_rows) < 2:
        raise ValueError("rebin_half_hour_linear requires at least 2 padded UTC hourly rows")
    out: list[tuple[float, float, float]] = []
    for idx in range(len(padded_utc_rows) - 1):
        g_a, d_a, t_a = padded_utc_rows[idx]
        g_b, d_b, t_b = padded_utc_rows[idx + 1]
        g = 0.5 * (g_a + g_b)
        d = min(g, 0.5 * (d_a + d_b))
        t = 0.5 * (t_a + t_b)
        out.append((g, d, t))
    return out
