"""Order estimates on one aligned tariff axis. Scores are never proof."""

from dataclasses import dataclass
from typing import Literal

from ..domain import LoadSeries
from ..domain.values import Value, distinct, require
from .settlement import TariffSchedule, compile_pricing


@dataclass(frozen=True, slots=True)
class ScreeningInput(Value):
    candidate_id: str
    start_utc: int
    cadence_seconds: int
    calendar: Literal["gregorian", "no_leap"]
    grid_kwh: tuple[float, ...]

    def _check(self):
        require(self.grid_kwh and self.cadence_seconds > 0, "missing_coverage: screening profile")

    @property
    def axis(self):
        return self.start_utc, self.cadence_seconds, self.calendar, len(self.grid_kwh)


@dataclass(frozen=True, slots=True)
class ScreeningScore(Value):
    candidate_id: str
    estimated_value: float


def screen_candidates(candidates: tuple[ScreeningInput, ...], *, schedule: TariffSchedule,
                      load: LoadSeries | None) -> tuple[ScreeningScore, ...]:
    """Return descending unrounded estimates in major units, breaking ties by ID."""
    require(type(candidates) is tuple and all(type(item) is ScreeningInput for item in candidates),
            "expected immutable screening profiles")
    distinct((item.candidate_id for item in candidates), "screening candidates")
    first = candidates[0]
    require(all(item.axis == first.axis for item in candidates), "unaligned screening profiles")
    stamps = tuple(first.start_utc + index * first.cadence_seconds for index in range(len(first.grid_kwh)))
    columns = compile_pricing(schedule, load, stamps, first.cadence_seconds, first.calendar, exact=False)
    scores = (ScreeningScore(item.candidate_id, columns.value(item.grid_kwh)) for item in candidates)
    return tuple(sorted(scores, key=lambda item: (-item.estimated_value, item.candidate_id)))
