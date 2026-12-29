"""Synthetic original instruments, station observations and string schedules for public clients."""

from datetime import datetime, timedelta
import math
from random import Random

from tests.support.plant import INVERTER, PANEL


def _weather(year):
    start = datetime(year, 1, 1)
    hours = (datetime(year + 1, 1, 1) - start).days * 24
    rows = ["station_id;interval_start;Wind [m/s];Temperature [degC];DHI [W/m2];GHI [W/m2]"]
    latitude = math.radians(36)
    for hour in range(hours):
        stamp = start + timedelta(hours=hour)
        solar = math.radians((stamp.hour - 11.5) * 15)
        season = math.radians(23.44) * math.sin(math.tau * (hour // 24 - 81) / 365)
        cosine = math.sin(latitude) * math.sin(season) + math.cos(latitude) * math.cos(season) * math.cos(solar)
        irradiance = round((1050 - 50 * (hour // 24 % 4)) * max(0, cosine) ** 1.18)
        rows.append(f"M17;{stamp:%Y-%m-%d %H:%M};{hour % 5};{11 + irradiance // 55};{irradiance // 5};{irradiance}")
    return ("\n".join(rows) + "\n").encode()


def _survey(scope, plane, bearing, tilt, *, study_only=False):
    roof = plane != "Terrace"
    columns = 16 if plane == "Dusk" else 18
    rows = 1 if plane == "Dusk" else 2 if roof else 3
    lines = ["Field survey", f"Project: {scope}", "Family: " + ("C&I roof" if roof else "fixed ground"),
             f"Plane: {plane}", "Width: 1810 cm", "Depth: 3.6 m" if roof else "Depth: 20 m",
             "Elevation: 9 m" if roof else "Elevation: 900 mm", "Pitch: 10 m", f"Tilt: {tilt} deg",
             f"Bearing clockwise from north: {bearing} deg", "Module width: 1000 mm", "Module length: 1.8 m",
             f"Columns: {columns}", f"Rows: {rows}", "Wiring loss: 1.5 %", "Mismatch: 1 %"]
    if roof:
        origin = "10 m, 0 m" if bearing == 90 else "-10 m, 18 m"
        if not study_only:
            lines.append(f"Roof section: {plane}")
        lines.extend(("Revision: A", f"Plane origin: {origin}"))
    return "\n".join(lines).encode()


def _strings(roof, options, installed):
    header = "Plane|Circuit|Modules|Module model|Inverter ID|Tracker|Terminal|State|Inverter model"
    rows = [header + ("|Option" if options else "")]
    state = "Energized" if installed else "Proposed"
    for option, module in options or ((None, "Nacre361"),):
        for group in (1, 2):
            plane = ("Dawn" if group == 1 else "Dusk") if roof else "Terrace"
            inverter, tracker = (1, group) if roof else (group, 1)
            count = 16 if plane == "Dusk" else 18
            strings = 1 if plane == "Dusk" else 2 if roof else 3
            for terminal in range(1, strings + 1):
                row = f"{plane}|F{group}-{terminal}|{count}|{module}|U{inverter}|{tracker}|{terminal}|{state}|Vale20"
                rows.append(row + (f"|{option}" if option else ""))
    return "\n".join(rows).encode()


def _economics(case):
    tolerance = 1250 if case == "tie" else 50
    status = "Indicative" if case == "withheld" else "Firm"
    instructions = ["Options: Copper, Willow", "Reference option: Copper", "Objective: incremental NPV",
                    "Valuation date: 2026-05-02", "Discount rate: 4.5 %", "Degradation: 0.35 %",
                    "Study years: 17 years", f"Absolute tolerance: {tolerance} USD"]
    offers = ["Option;Module model;Inverter model;Capital cost [USD];Annual opex [USD/year];Status;Issue date;Valid until",
              "Willow;Nacre361B;Vale20;39250;390;" + status + ";2026-02-01;2026-09-01",
              "Copper;Nacre361;Vale20;38000;390;Firm;2026-02-01;2026-09-01"]
    return instructions, "\n".join(offers).encode()


def originals(scope, *, roof=False, revision=False, installed=False, economics=None, year=2023):
    inverter = INVERTER.replace(b"Grid20", b"Vale20")
    if roof:
        inverter = inverter.replace(b"NbInputs=3", b"NbInputs=4").replace(b"NbMPPT=1", b"NbMPPT=2")
    panel = PANEL.replace(b"Mono361", b"Nacre361")
    options = (("Copper", "Nacre361"), ("Willow", "Nacre361B")) if economics else ()
    files = {"a13.PAN": panel, "relay.OND": inverter, "feeders.csv": _strings(roof, options, installed),
             "anemometer.csv": _weather(year)}
    if roof:
        files["section-a.txt"] = _survey(scope, "Dawn", 90, 12, study_only=economics == "restricted")
        files["section-b.txt"] = _survey(scope, "Dusk", 270, 12, study_only=economics == "restricted")
    else:
        files["dimensions.txt"] = _survey(scope, "Terrace", 180, 24 if revision else 22)
    instruction = "Reconstruct installed plant." if installed else "Design the proposed plant and authorize proposed wiring."
    terms = []
    if economics:
        instruction = "Compare proposed designs Copper and Willow; authorize proposed wiring for both options."
        terms, files["bids.csv"] = _economics(economics)
        if economics == "restricted":
            terms.append("Study only planes: Dawn, Dusk")
        files["b42.PAN"] = panel.replace(b"Nacre361", b"Nacre361B")
    elif revision:
        instruction = f"Revise project {scope} tilt to 24 deg; retain circuits and equipment."
    letter = ["Signed owner instruction", f"Project: {scope}", "Revision: B" if revision else "Revision: A",
              "Instruction: " + instruction, "Maximum starts: 2", *terms, "Signed by: P. Brook, owner"]
    files["letter.txt"] = "\n".join(letter).encode()
    files["revenue.txt"] = (f"Signed owner settlement agreement\nProject: {scope}\nAccount: Stone\nPeriod: {year}\n"
                            "Settlement boundary: E_Grid\nSettlement deduction: included\n"
                            "Import rate: 0.173 USD/kWh\nExport rate: 93 USD/MWh").encode()
    files["location.txt"] = (f"Station metadata\nProject: {scope}\nSite: Flint Point\nStation ID: M17\n"
                             "Altitude: 1320 m\nLongitude: -105 deg\nLatitude: 36 deg\nCountry: US\n"
                             f"UTC offset: -07:00\nYear: {year}\nCadence: 60 min\nInterval convention: start").encode()
    rating = "0.020 MW" if roof else "0.040 MW"
    limit = "" if roof else "\nRevenue meter export limit: 27500 W"
    files["connection.txt"] = (f"Issued utility permit\nProject: {scope}\nPermit ID: Z93\nRevision: D\n"
                               f"Approved AC capacity: {rating}{limit}").encode()
    return files


def write_originals(root, scope, **inputs):
    folder = root / ("change" if inputs.get("revision") else "base")
    folder.mkdir()
    sources = []
    for name, content in originals(scope, **inputs).items():
        destination = folder / name
        destination.write_bytes(content)
        sources.append(destination.relative_to(root).as_posix())
    Random(415).shuffle(sources)
    return sources
