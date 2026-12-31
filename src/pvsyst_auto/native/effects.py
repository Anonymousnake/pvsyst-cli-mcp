"""Default unindented PVsyst rows. Track D owns effect rendering and readback."""


def project_albedo(effects) -> str:
    return "Albedo=" + "0.200," * 12


def main_fields(effects, *, flags, flags2) -> tuple[str, ...]:
    return (f"Flags={flags}", f"Flags2={flags2}", "UFactor=20.0", "MVNbTransfos=1")


def subarray_fields(effects, array_id) -> tuple[str, ...]:
    return ("PQualityModU=0.00", "PQualityModI=0.00", "PQualityModP=0.00", "LIDLoss=0.00",
            "ACWireNoSect=0", "ACWireLength=0.0")


def inverter_cable(effects, inverter_id) -> tuple[str, ...]:
    return ()


def wrap_transformers(effects, inverter_nodes) -> tuple[str, ...]:
    return tuple(inverter_nodes)


def verify_effects(expected, *, project, main, arrays, circuit) -> None:
    """The base stub performs no physical readback checks."""
    return None
