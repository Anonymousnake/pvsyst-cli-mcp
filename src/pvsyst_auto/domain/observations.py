"""Immutable byte-decoder and interval inputs, not wire roots or verified results."""

from dataclasses import dataclass
from typing import Literal

from .values import Digest, Value, require


@dataclass(frozen=True, slots=True)
class NativeField(Value):
    path: tuple[str, ...]
    key: str
    raw: str


@dataclass(frozen=True, slots=True)
class NativeComponentSnapshot(Value):
    kind: Literal["PAN", "OND", "BTR", "PRJ", "VC0", "SHD", "SFI"]
    sha256: Digest
    fields: tuple[NativeField, ...]
    model: str | None = None
    mppt_count: int | None = None
    terminals_per_mppt: int | None = None
    operating_current_a: float | None = None
    short_circuit_current_a: float | None = None
    mppt_limits: tuple[tuple[int, float, float], ...] = ()

    def _check(self):
        require(self.fields, "empty native component")
        for count in (self.mppt_count, self.terminals_per_mppt):
            if count is not None:
                require(self.kind == "OND" and count > 0, "invalid tracker or terminal count")
        if self.mppt_limits:
            require(self.kind == "OND" and self.mppt_count in (None, len(self.mppt_limits)),
                    "invalid OND MPPT limit count")
            for terminals, operating, short in self.mppt_limits:
                require(terminals > 0 and 0 < operating <= short, "invalid MPPT terminal or current limit")
        for current in (self.operating_current_a, self.short_circuit_current_a):
            if current is not None:
                require(self.kind in ("PAN", "OND") and current >= 0, "invalid component current")


def _check_axis(stamps, cadence, *columns):
    require(stamps and cadence > 0, "missing_coverage")
    require(all(stamp == stamps[0] + index * cadence for index, stamp in enumerate(stamps)),
            "unaligned timestamps")
    require(all(len(column) == len(stamps) for column in columns if column is not None), "missing_coverage")


@dataclass(frozen=True, slots=True)
class WeatherSeries(Value):
    source_sha256: Digest
    timestamps_utc: tuple[int, ...]
    cadence_seconds: int
    ghi_w_m2: tuple[float, ...]
    temperature_c: tuple[float, ...]
    dhi_w_m2: tuple[float, ...] | None = None
    wind_m_s: tuple[float, ...] | None = None

    def _check(self):
        _check_axis(self.timestamps_utc, self.cadence_seconds, self.ghi_w_m2, self.temperature_c,
                    self.dhi_w_m2, self.wind_m_s)
        for column in (self.ghi_w_m2, self.dhi_w_m2, self.wind_m_s):
            require(column is None or min(column) >= 0, "negative weather observation")


@dataclass(frozen=True, slots=True)
class LoadSeries(Value):
    source_sha256: Digest
    timestamps_utc: tuple[int, ...]
    cadence_seconds: int
    load_kw: tuple[float, ...]

    def _check(self):
        _check_axis(self.timestamps_utc, self.cadence_seconds, self.load_kw)
        require(min(self.load_kw) >= 0, "negative demand")
