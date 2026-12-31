"""Default physical effects for the base contract. Track D owns the full solver."""

from .. import domain


def resolve_effects(design, *, components, topology, inverters) -> domain.ResolvedEffects:
    return domain.ResolvedEffects()


def required_variables(plant, *, mapped_wind, export_limit_kw) -> tuple[domain.Variable, ...]:
    variables = ("E_Grid", "EOutInv", "EArray", "IL_Imax", "IL_Pmax", "GlobInc")
    if export_limit_kw is not None:
        variables += ("EGrdLim",)
    if mapped_wind:
        variables += ("WindVel",)
    return variables
