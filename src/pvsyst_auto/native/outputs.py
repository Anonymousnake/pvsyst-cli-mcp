"""One native export definition and its corresponding observation contract."""

from ..domain import IntervalReadback, OutputContract, VARIABLE_TO_SFI, require


def _check_contract(contract: OutputContract) -> None:
    require(type(contract) is OutputContract, "output contract required")
    require(contract.output_version == "1.0.0", "unsupported native output semantics")
    require(contract.cadence_seconds <= 3600 and 3600 % contract.cadence_seconds == 0,
            "unsupported native cadence")


def emit_sfi(contract: OutputContract) -> bytes:
    _check_contract(contract)
    step = "Hour" if contract.cadence_seconds == 3600 else "SubHour"
    selected = ",".join(VARIABLE_TO_SFI[name] for name in contract.required_variables)
    return (
        "PVObject_=pvSimulFile\n  Comment=Interval Results\n  Version=8.0.0\n  Flags=$0001\n"
        f"  FileNameWr=results.CSV\n  VarIdentWr={selected},\n"
        f"  Units=uikW,uiW_m2,uim3_h,uimeterW,\n  TypeValW={step}\n"
        "  Separator=$003B\n  DecimalSep=$002E\n  NCarCol=6\n  ASCIIFmt=1\n  DatesFmt=1\nEnd of TSimulFich\n"
    ).encode("ascii")


def validate_readback(contract: OutputContract, readback: IntervalReadback) -> None:
    _check_contract(contract)
    contract.validate(readback)
