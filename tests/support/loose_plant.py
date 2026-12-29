"""Synthetic original instruments, station observations and string schedules for public clients."""

from datetime import datetime, timedelta
import math
from random import Random

from tests.support.plant import INVERTER, PANEL


def _weather(year, station="M17"):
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
        rows.append(f"{station};{stamp:%Y-%m-%d %H:%M};{hour % 5};{11 + irradiance // 55};{irradiance // 5};{irradiance}")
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


def _shuffled_table(random, separator, header, rows):
    order = list(range(len(header)))
    random.shuffle(order)
    random.shuffle(rows)
    return "\n".join(separator.join(str(row[index]) for index in order) for row in [header, *rows]).encode()


def _composite_tables(random, replacement):
    circuits = []
    quotes = []
    for name, model, price in (("Juniper", "Tern361", 41800), ("Reed", "Tern361X", 43300)):
        tilt = 23 if replacement and name == "Reed" else 20
        quotes.append((name, model, "Cove20", price, price - 41800, 460, "EUR", "binding", "2026-03-02",
                       "2026-12-20", tilt, -8, 10, 1.5, 1, 26))
        for inverter in (1, 2):
            for port in (1, 2, 3):
                circuits.append((name, f"Array{inverter}", 1, f"J{inverter}-{port}", "Bank", model, 18, port,
                                 "proposed", tilt, -8, 10, 0.85, "Cu", 24 + port, 6))
    circuit_header = ("candidate inverter_id mppt home_run plane_id module_model modules_per_string input status "
                      "tilt_deg azimuth_deg pitch_m elevation_m conductor_material cable_length_m area_mm2").split()
    quote_header = ("option module_model inverter_model capex_eur delta_capex_eur annual_opex_eur_yr currency "
                    "status issue_date valid_until tilt_deg azimuth_deg pitch_m wiring_loss_pct mismatch_pct "
                    "export_limit_kw").split()
    return {"HomeRuns.csv": _shuffled_table(random, "|", circuit_header, circuits),
            "Offer.csv": _shuffled_table(random, ",", quote_header, quotes)}


def write_composite(root, scope, *, seed, replacement=False):
    random = Random(seed)
    records = {
        "Record.txt": (f"Project record\nProject: {scope}; Revision: G | Site: Alder Wash; Country: US\n"
                       "Latitude: 36 deg; Longitude: -105 deg; Altitude: 1410 m | UTC offset: UTC-7\n"
                       "Station ID: WX42; Year: 2025; Cadence: 1 h; Interval convention: start; Weather file: arc.csv\n"
                       "Field survey\nFamily: fixed ground; Plane ID: Bank; Width: 19 m | Depth: 21 m\n"
                       "Elevation: 850 mm; Pitch: 10 m; Tilt: 20 deg; Azimuth: -8 deg\n"
                       "Module width: 1 m; Module length: 1800 mm; Columns: 18; Rows: 3\n"
                       "Wiring loss: 1.5 % | Mismatch: 1 %"),
        "Equipment.txt": (f"Equipment summary\nProject: {scope}; Proposed inverter model: Cove20"),
        "Mandate.txt": (f"Owner Mandate — generation alternatives\nProject: {scope}; Mandate ID: OM-361\n"
                        "Signed by: Elin Ford | Signed on: 2026-03-25\n"
                        "Instruction: Compare proposed designs Juniper and Reed and authorize proposed wiring. "
                        "At most 4 native simulations.\nCandidates: Juniper, Reed; Reference candidate: Juniper\n"
                        "Objective: incremental net present value; Absolute tolerance: EUR 75\n"
                        "Study horizon: 15 years; Discount rate: 5%; Degradation: 0.4%; Valuation date: 2026-04-12"),
        "Permit.txt": (f"Grid Connection Permit — service extension\nProject: {scope}; Permit ID: GP-806\n"
                       "Issued by: Ridge Utility; Issued on: 2026-02-18\n"
                       "Approved AC capacity: 40 kW; Injection cap: 26000 W | Apparent power: 44 kVA"),
        "Invoice.txt": (f"Electricity invoice\nProject: {scope} | Account: AW12; Period: 2025\n"
                        "Settlement boundary: E_Grid; Settlement deduction: included\n"
                        "Export rate: 104 EUR/MWh. Import rate: 0.207 EUR/kWh."),
    }
    if replacement:
        records["Mandate.txt"] += "\nAuthorized changes: Reed replaces common geometry"
    files = {name: body.encode() for name, body in records.items()}
    files.update(_composite_tables(random, replacement))
    files["Meteo/arc.csv"] = _weather(2025, "WX42").replace(
        b"station_id;interval_start;Wind [m/s];Temperature [degC];DHI [W/m2];GHI [W/m2]",
        b"station_id;timestamp;wind_m_s;temp_c;dhi_w_m2;ghi_w_m2")
    files["lake.OND"] = INVERTER.replace(b"Grid20", b"Cove20")
    files["sprig.PAN"] = PANEL.replace(b"Mono361", b"Tern361")
    files["blade.PAN"] = PANEL.replace(b"Mono361", b"Tern361X")
    for name, data in files.items():
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    sources = list(files)
    random.shuffle(sources)
    return sources
