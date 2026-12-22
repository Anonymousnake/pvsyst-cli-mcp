"""Checked inputs shared by electrical sizing and native house synthesis."""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Literal

from pvsyst_auto.project.temperatures import design_limits



@dataclass(frozen=True)
class ElectricalBasis:
    voltage_standard: Literal["IEC", "UL"] = "IEC"
    min_ambient_temp_c: int = -10
    winter_oper_temp_c: int = 0
    summer_oper_temp_c: int = 65
    max_dc_ac_ratio: float | None = None

    def __post_init__(self):
        if self.voltage_standard not in ("IEC", "UL"):
            raise ValueError("voltage_standard must be IEC or UL")
        ratio = self.max_dc_ac_ratio
        if ratio is not None and (type(ratio) not in (int, float) or not 0.5 < ratio <= 2.5):
            raise ValueError("electrical_basis.max_dc_ac_ratio must be a finite number in (0.5, 2.5]")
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
    if value is not None and not isinstance(value, dict):
        raise ValueError("Invalid electrical_basis: expected a dict or None")
    data = {} if value is None else value
    unexpected = set(data).difference(field.name for field in fields(ElectricalBasis))
    if unexpected:
        raise ValueError("Invalid electrical_basis: unexpected field(s): " + ", ".join(sorted(map(str, unexpected))))
    basis = ElectricalBasis(**data)
    if limits is not None and basis.limits != limits:
        raise ValueError("PRJ limits disagree with electrical_basis")
    return basis


def sizing_basis(value, standard, ambient, winter, summer):
    # The selector passes an already checked basis internally; public inputs are dictionaries.
    if isinstance(value, ElectricalBasis):
        return value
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
