"""Parallel, finite front faces in true east, north and up coordinates."""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class Face:
    length_m: Fraction
    run_m: Fraction
    rise_m: Fraction
    facing: str

    def __post_init__(self):
        if self.facing not in ("north", "south"):
            raise ValueError("Expected true north or south facing rows")
        if self.length_m <= 0 or self.run_m < 0 or self.rise_m < 0 or not (self.run_m or self.rise_m):
            raise ValueError("Invalid front face dimensions")

    @classmethod
    def from_tilt(cls, length_m, slope_m, tilt_deg, facing):
        if not 0 <= tilt_deg <= 90:
            raise ValueError("Invalid face tilt from horizontal")
        angle = math.radians(tilt_deg)
        cosine = {60: 0.5, 90: 0}.get(tilt_deg, math.cos(angle))
        sine = {30: 0.5, 45: cosine}.get(tilt_deg, math.sin(angle))
        return cls(length_m, slope_m * Fraction(str(cosine)), slope_m * Fraction(str(sine)), facing)

    @property
    def slope_m(self):
        return math.hypot(self.run_m, self.rise_m)


@dataclass(frozen=True)
class Station:
    row: int
    south_m: Fraction
    elevation_m: Fraction
    east_m: Fraction = Fraction(0)


def _projection(face, receiver, other, sight):
    """Solve other - receiver = ray * sight + east_shift * east_axis + span * upslope."""
    east, north, up = sight
    sign = 1 if face.facing == "north" else -1
    normal = sign * face.rise_m
    denominator = normal * north + face.run_m * up
    if up <= 0 or denominator <= 0:
        raise ValueError("A sight must be above the horizon and incident on the front face")
    delta_north = receiver.south_m - other.south_m
    delta_up = other.elevation_m - receiver.elevation_m
    ray = Fraction(normal * delta_north + face.run_m * delta_up) / denominator
    span = Fraction(sign * (delta_up * north - delta_north * up)) / denominator
    east_shift = other.east_m - receiver.east_m - ray * east
    return ray, east_shift, span


def project(face, receiver, other, sight):
    """Clip the other rectangle to the receiver; only forward rays screen light."""
    ray, east_shift, span = _projection(face, receiver, other, sight)
    east_overlap = face.length_m - abs(east_shift)
    slope_overlap = 1 - abs(span)
    if not ray and east_overlap > 0 and slope_overlap > 0:
        raise ValueError("Distinct row faces overlap in the same plane")
    forward = ray > 0
    width = max(0, east_overlap) if forward else 0
    fraction = max(0, slope_overlap) if forward else 0
    contact = forward and east_overlap >= 0 and slope_overlap >= 0 and not (width and fraction)
    return {
        "receiver_row": receiver.row, "other_row": other.row, "ray_scale": float(ray),
        "east_shift_m": float(east_shift), "upslope_shift_m": float(span) * face.slope_m,
        "overlap_east_m": float(width), "overlap_upslope_m": float(fraction) * face.slope_m,
        "screened_area_m2": float(width * fraction) * face.slope_m,
        "screened_fraction": float(width * fraction / face.length_m),
        "edge_contact": contact, "status": "blocked" if width and fraction else "compliant",
    }


def uniform_strip(face, first, last, sight):
    """Farther shadows are nested: both signed shifts scale with row separation."""
    intervals = last.row - first.row
    if intervals <= 0 or first.south_m == last.south_m:
        raise ValueError("Expected two distinct, ordered end stations")
    second = Station(first.row + 1,
                     first.south_m + Fraction(last.south_m - first.south_m) / intervals,
                     first.elevation_m + Fraction(last.elevation_m - first.elevation_m) / intervals,
                     first.east_m + Fraction(last.east_m - first.east_m) / intervals)
    result = project(face, first, second, sight)
    if result["ray_scale"] < 0:
        result = project(face, second, first, sight)
    affected = intervals if result["status"] == "blocked" else 0
    start = result["receiver_row"]
    result["screened_row_range"] = [start, start + intervals - 1] if affected else []
    result["screened_rows_per_strip"] = affected
    result["screened_area_per_strip_m2"] = result["screened_area_m2"] * affected
    return result
