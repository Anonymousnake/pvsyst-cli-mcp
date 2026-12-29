"""Synthetic text bindings and readback samples, not simulator-ready files."""

from __future__ import annotations

from pathlib import Path

from tests.support.weather_fixtures import weather_csv
from tests.support.workspace import Workspace


def write_native_inputs(
    workspace: Workspace, *, wind: bool = False, fault: str | None = None
) -> Path:
    """Create a new self-contained input set, returning the synthetic project path."""
    if fault not in (None, "missing_sfi", "missing_component", "duplicate_wind"):
        raise ValueError(f"Unknown input fault: {fault}")
    if fault == "duplicate_wind" and not wind:
        raise ValueError("Duplicate wind requires mapped wind")
    (workspace.root / "native").mkdir()
    project = workspace.write_text(
        "native/Demo.PRJ", "[Synthetic]\nVariant=Demo.VC0\nSite=Demo.SIT\nWeather=Demo.MET\n"
    )
    workspace.write_text("native/Demo.SIT", "Latitude=35\nLongitude=0\nUTCOffset=0\n")
    workspace.write_text("native/Demo.MET", weather_csv(wind=wind))
    workspace.write_text(
        "native/Demo.VC0", "Module=Demo.PAN\nInverter=Demo.OND\nOutputs=Demo.SFI\n"
    )
    if fault != "missing_component":
        workspace.write_text("native/Demo.PAN", "Name=Synthetic module\nPower_W=400\n")
    workspace.write_text("native/Demo.OND", "Name=Synthetic inverter\nPower_kW=3\n")
    if fault != "missing_sfi":
        channels = ["viE_Grid", "viIL_Imax", "viIL_Pmax"]
        if wind:
            channels.append("viWindVel")
        if fault == "duplicate_wind":
            channels.append("viWindVel")
        workspace.write_text("native/Demo.SFI", "\n".join(channels) + "\n")
    return project


def results_csv(*, wind: bool = False, fault: str | None = None) -> str:
    """One day of observations: positive daytime energy and observed zero clipping."""
    if fault not in (None, "missing_channel", "negative_loss", "wind_unit"):
        raise ValueError(f"Unknown readback fault: {fault}")
    if fault == "wind_unit" and not wind:
        raise ValueError("A wind unit fault requires mapped wind")
    names = ["timestamp", "E_Grid", "IL_Pmax"]
    units = ["ISO8601", "kWh", "kWh"]
    if fault != "missing_channel":
        names.append("IL_Imax")
        units.append("kWh")
    if wind:
        names.append("WindVel")
        units.append("km/h" if fault == "wind_unit" else "m/s")
    lines = [";".join(names), ";".join(units)]
    for hour in range(24):
        energy = "1.5" if 7 <= hour <= 17 else "0"
        loss = "-1" if fault == "negative_loss" and hour == 12 else "0"
        row = [f"2025-01-01T{hour:02}:00:00", energy, loss]
        if fault != "missing_channel":
            row.append("0")
        if wind:
            row.append("2.5")
        lines.append(";".join(row))
    return "\n".join(lines) + "\n"
