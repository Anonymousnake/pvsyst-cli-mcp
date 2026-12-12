"""A physical circuit may have multiple orientations or additional disjoint inverter fleets."""
from typing import Annotated

from pydantic import Field, StrictInt, StrictStr

from pvsyst_auto.engineering.network_inputs import NetworkRequest, StrictNum, _StrictModel


class FixedPlane(_StrictModel):
    tilt: Annotated[StrictNum, Field(ge=0, le=90)]
    azimuth: Annotated[StrictNum, Field(ge=-180, le=180)]


class ActiveInputEquivalent(_StrictModel):
    """Explicitly approved OND with only the connected MPPTs and unchanged converter characteristics."""
    ond_name: Annotated[StrictStr, Field(min_length=1,max_length=240)]
    basis: Annotated[StrictStr, Field(min_length=1,max_length=500)]


class AdditionalCircuit(NetworkRequest):
    active_input_equivalent: ActiveInputEquivalent | None = None
    pan_name: Annotated[StrictStr, Field(min_length=1, max_length=240)]
    ond_name: Annotated[StrictStr, Field(min_length=1, max_length=240)]
    target_dc_kw: Annotated[StrictNum, Field(gt=0)] | None = None


class ProjectNetwork(NetworkRequest):
    """Zones may use source groups with matching IDs. Plane indices and MPPT numbers start at one."""
    active_input_equivalent: ActiveInputEquivalent | None = None
    fixed_planes: Annotated[list[FixedPlane], Field(min_length=1, max_length=8)] | None = None
    additional_circuits: Annotated[list[AdditionalCircuit], Field(max_length=15)] = Field(default_factory=list)
    primary_dc_kw: Annotated[StrictNum, Field(gt=0)] | None = None
    search_limit: Annotated[StrictInt, Field(ge=1, le=2_000_000)] = 250_000
