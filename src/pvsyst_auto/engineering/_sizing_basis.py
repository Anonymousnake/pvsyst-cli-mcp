"""Checked inputs shared by electrical sizing and native house synthesis."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pvsyst_auto.project.temperatures import design_limits



@dataclass(frozen=True)
class ElectricalBasis:
    voltage_standard: Literal["IEC", "UL"] = "IEC"
    min_ambient_temp_c: int = -10
    winter_oper_temp_c: int = 0
    summer_oper_temp_c: int = 65

    def __post_init__(self):
        if self.voltage_standard not in ("IEC", "UL"):
            raise ValueError("voltage_standard must be IEC or UL")
        limits = self.limits
        if not (-60 <= self.min_ambient_temp_c <= 50 and -50 <= self.winter_oper_temp_c <= 60
                and 0 <= self.summer_oper_temp_c <= 100):
            raise ValueError("Design temperatures outside house electrical basis range")
        for key, val in zip(("min_ambient_temp_c", "winter_oper_temp_c", "summer_oper_temp_c"), limits.values()):
            object.__setattr__(self, key, val)

    @property
    def rating_key(self):
        return "VMax" + self.voltage_standard

    @property
    def limits(self) -> dict[str, int]:
        return design_limits({
            "design_min_temperature_c": self.min_ambient_temp_c,
            "design_min_operating_temperature_c": self.winter_oper_temp_c,
            "design_max_operating_temperature_c": self.summer_oper_temp_c,
        })


def resolve_electrical_basis(value=None, *, limits=None) -> ElectricalBasis:
    if value is None and limits is not None:
        value = dict(min_ambient_temp_c=limits.get("DesignTempMin"),
                     winter_oper_temp_c=limits.get("TempOperMin"),
                     summer_oper_temp_c=limits.get("TempOperMax"))
    if isinstance(value, ElectricalBasis):
        basis = value
    else:
        data = value.model_dump() if hasattr(value, "model_dump") else value
        try:
            basis = ElectricalBasis(**({} if data is None else data))
        except TypeError as exc:
            raise ValueError("Invalid electrical_basis") from exc
    if limits is not None and basis.limits != limits:
        raise ValueError("PRJ limits disagree with electrical_basis")
    return basis


def sizing_basis(value, standard, ambient, winter, summer):
    return (resolve_electrical_basis(value) if value is not None
            else ElectricalBasis(standard, ambient, winter, summer))


def provenance(basis, assumptions, beta_voc, beta_vmp, alpha_isc, *, declared=False):
    return {
        "limits": basis.limits, "voltage_standard": basis.voltage_standard,
        "mppt_current_limit_basis": "manufacturer_declared" if declared else "estimated_from_converter",
        "mppt_current_limit_provisional": not declared,
        "temperature_coefficient_sources": {
            "beta_voc": "caller" if beta_voc is not None else next(
                (s for s in assumptions if "beta_voc" in s.lower()), "PAN_or_default"),
            "beta_vmp": "caller" if beta_vmp is not None else "standard_c_si_default",
            "alpha_isc": "caller" if alpha_isc is not None else "standard_c_si_default",
        } if not declared else {"envelope": "manufacturer_declared"},
    }
