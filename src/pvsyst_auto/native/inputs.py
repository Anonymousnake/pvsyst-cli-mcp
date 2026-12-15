"""Create native export definitions and monthly weather inputs without a running CLI."""
from __future__ import annotations

import csv
import math
import os
import re
from pathlib import Path

VERIFIED_VARIABLES = (
    "viGlobHor", "viGlobInc", "viGlobEff", "viEArray", "viE_Grid", "viPR",
    "viInvLoss", "viIL_Oper", "viIL_Pmin", "viIL_Vmin", "viIL_Pmax", "viILPmxSH", "viIL_Vmax", "viIL_Imax",
)
VAR_GROUPS = {
    "energy": ("viGlobInc", "viGlobEff", "viEArray", "viE_Grid", "viPR"),
    "inverter_losses": ("viInvLoss", "viIL_Oper", "viIL_Pmin", "viIL_Vmin", "viIL_Pmax", "viILPmxSH", "viIL_Vmax", "viIL_Imax"),
    "all_common": (*VERIFIED_VARIABLES, "viEOutInv"),
    "shading": (*VERIFIED_VARIABLES, "viGlobShd", "viShdElec"),
    "soiling": (*VERIFIED_VARIABLES, "viGlobSlg", "viSlgLoss"),
    "grid_limit": (*VERIFIED_VARIABLES, "viPGridLim", "viEGrdLim", "viEUnused", "viEOutInv"),
    "grid_storage": (
        *VERIFIED_VARIABLES, "viE_User", "viEUseful", "viE_Miss", "viE_Avail", "viEBatCh", "viEBatDis",
        "viEFrGrid", "viSOC_Beg", "viSOC_End", "viEArrMPP", "viEDirUse", "viCL_Chrg", "viCL_InvB",
        "viCL_Over", "viEUnused", "viEBatLss", "viE_Solar", "viSolFrac",
    ),
    "bifacial": (*VERIFIED_VARIABLES, "viGlobGnd", "viDiffGnd", "viGlobBak", "viBeamBak", "viDifSBak", "viBmSFBak", "viMismBak", "viPRBifi"),
    "transformers": (*VERIFIED_VARIABLES, "viEOutInv", "viEAcOhmL", "viEMVOhmL", "viEMVTrfL", "viEHVOhmL", "viEHVTrfL"),
    "stand_alone": (
        "viGlobHor", "viGlobInc", "viGlobEff", "viT_Amb", "viEArray", "viE_Avail", "viEUnused",
        "viE_User", "viE_Solar", "viE_Miss", "viE_BkUp", "viBkUp_ON", "viFuelBU", "viEBatCh",
        "viEBatDis", "viEBatLss", "viSOCmean", "viSOC_End", "viT_LOL", "viPr_LOL", "viSolFrac", "viPR",
    ),
}
SFI_TIME_STEPS = {"hour": "Hour", "subhour": "SubHour", "day": "Day", "month": "Month"}
SFI_TEMPLATE = (
    "PVObject_=pvSimulFile\n  Comment={comment}\n  Version=8.0.0\n  Flags=$0001\n  FileNameWr=results.CSV\n"
    "  VarIdentWr={variables},\n  Units=uikW,uiW_m2,uim3_h,uimeterW,\n  TypeValW={type_val_w}\n"
    "  Separator=$003B\n  DecimalSep=$002E\n  NCarCol=6\n  ASCIIFmt=1\n  DatesFmt=1\nEnd of TSimulFich\n"
)

def build_sfi(path: str | os.PathLike, variables: list[str] | str,
              comment: str = "Hourly Results", time_step: str = "hour") -> Path:
    """Create an SFI export definition (hour, subhour, day, or month) from verified groups or vi* identifiers."""
    variables = list(dict.fromkeys(VAR_GROUPS[variables] if isinstance(variables, str) else variables))
    if not variables or any(not re.fullmatch(r"vi[A-Za-z0-9_]+", v) for v in variables):
        raise ValueError("Expected a nonempty list of vi* identifiers")
    if not comment.strip() or "\n" in comment or "\r" in comment:
        raise ValueError("SFI comment must be one nonempty line")
    if not isinstance(time_step, str) or time_step.strip().lower() not in SFI_TIME_STEPS:
        raise ValueError("SFI time_step must be one of: hour, subhour, day, month")
    type_val_w = SFI_TIME_STEPS[time_step.strip().lower()]
    target = Path(path)
    if target.suffix.lower() != ".sfi":
        raise ValueError("SFI destination must end in .sfi")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as file:
        file.write(SFI_TEMPLATE.format(comment=comment, variables=",".join(variables), type_val_w=type_val_w))
    return target


def build_monthly_weather_csv(path: str | os.PathLike, global_h: list[float], temperature: list[float],
                              diffuse_h: list[float] | None = None, wind_velocity: list[float] | None = None) -> Path:
    """Create the 14-row monthly input format required by `create-site`."""
    series = {"GlobH": global_h, "Temp": temperature}
    if diffuse_h is not None:
        series["DiffH"] = diffuse_h
    if wind_velocity is not None:
        series["WindVel"] = wind_velocity
    if any(len(vals) != 12 or any(isinstance(v, bool) or not math.isfinite(v) for v in vals) for vals in series.values()):
        raise ValueError("Every weather series must contain 12 finite monthly values")
    if any(v < 0 for v in global_h) or (diffuse_h is not None and any(d < 0 or d > g for d, g in zip(diffuse_h, global_h))):
        raise ValueError("Monthly irradiation values must be nonnegative and diffuse <= global")
    target = Path(path)
    if target.suffix.lower() != ".csv":
        raise ValueError("Monthly weather destination must end in .csv")
    target.parent.mkdir(parents=True, exist_ok=True)
    units = {"GlobH": "kWh/m2/mth", "Temp": "degC", "DiffH": "kWh/m2/mth", "WindVel": "m/s"}
    with target.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter=";", lineterminator="\n")
        writer.writerow(series)
        writer.writerow([units[name] for name in series])
        writer.writerows(zip(*series.values()))
    return target
