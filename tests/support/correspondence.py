"""Independent synthetic design correspondence for public clients."""

from datetime import datetime, timedelta
import math
from random import Random

from tests.support.plant import inverter_sample, panel_sample


def _observations(random, station):
    start = datetime(2025, 1, 1)
    stop = datetime(2026, 1, 1)
    rows = ["station_id;interval_start;Temperature [degC];GHI [W/m2];DHI [W/m2];Wind [m/s]"]
    latitude = math.radians(33.25)
    stamp = start
    while stamp < stop:
        season = math.sin(math.tau * ((stamp - start).days - 80) / 365)
        declination = math.radians(23.4 * season)
        hour = math.cos(math.pi * (stamp.hour - 11.5) / 12)
        altitude = math.sin(latitude) * math.sin(declination) + math.cos(latitude) * math.cos(declination) * hour
        global_flux = round(max(0, altitude) * random.uniform(680, 1030))
        diffuse = round(global_flux * random.uniform(.16, .36))
        temperature = round(15 + 9 * season + 5 * hour, 1)
        rows.append(f"{station};{stamp:%Y-%m-%d %H:%M};{temperature};{global_flux};{diffuse};{random.randrange(7)}")
        stamp += timedelta(hours=1)
    return "\n".join(rows).encode()


def _register(random, planes, module, inverter):
    header = ("string_id plane_id module_model modules_per_string inverter_id inverter_model mppt terminal "
              "state azimuth_deg cable_length_m conductor_material area_mm2").split()
    rows = []
    tracker = 0
    for index, (plane, count, azimuth, strings) in enumerate(planes, 1):
        for terminal in range(1, strings + 1):
            tracker += 1
            port, slot = (tracker, 1) if len(planes) > 1 else (1, terminal)
            rows.append((f"F{index}{terminal}", plane, module, count, "PCU7", inverter, port, slot,
                         random.choice(("required", "planned", "proposed")), azimuth, 29 + terminal, "Cu", 6))
    random.shuffle(rows)
    order = list(range(len(header)))
    random.shuffle(order)
    separator = random.choice((";", "|", ","))
    return "\n".join(separator.join(str(row[column]) for column in order) for row in [header, *rows]).encode()


def _survey(planes, tilt, roof):
    family = "C&I roof" if roof else "fixed ground"
    lines = ["Layout survey", f"Family: {family}", "Site origin: 0 m, 0 m"]
    for index, (plane, count, angle, strings) in enumerate(planes):
        lines.append(f"Plane ID: {plane}")
        if roof:
            lines.extend((f"Roof section: {plane}", f"Plane origin: {index * 32} m, {index * 23} m"))
        depth = 1.8 * strings if roof else 7.2
        lines.extend((f"Width: {count * 100 + 10} cm; Depth: {depth:g} m; Elevation: {8 if roof else 1} m",
                      f"Row pitch: 9 m; Tilt: {tilt} deg; Azimuth: {angle} deg",
                      f"Columns: {count}; Rows: {strings}; Module width: 1000 mm; Module length: 1.8 m",
                      "Wiring loss: 1.2 %; Mismatch: 0.8 %"))
    return "\n".join(lines)


def project_files(scope, *, seed, roof=False, delimiter=" | "):
    random = Random(seed)
    suffix = str(random.randrange(101, 990))
    module, inverter, station = (prefix + suffix for prefix in ("Lumen", "Bridge", "WS"))
    names = "Base" + suffix, "Rise" + suffix
    tilt = random.randrange(9, 14) if roof else random.randrange(17, 24)
    count = random.randrange(14, 19)
    section = "Bay" + suffix
    planes = [(section, count, -90 if roof else 0, 2)]
    if roof:
        planes.append(("Dock" + suffix, count - 1, 90, 1))
    identity = delimiter.join((f"Project reference: {scope}", "Revision: L", "Site: Alkali Yard"))
    series = f"sensor-{suffix}.csv"
    record = (f"Site record\n{identity}\nThe following observations accompany the survey.\n"
              f"Station ID: {station}; Country: US; Latitude: 33.25 deg; Longitude: -105 deg; Altitude: 1270 m\n"
              f"Weather file: {series}; Calendar year: 2025; Fixed UTC offset: UTC-07:00; DST: excluded\n"
              "Cadence: 60 min; Interval convention: start; Wind: measured\n" + _survey(planes, tilt, roof))
    mandate = (f"Owner study mandate\n{identity}\nSigned by: North Estate; Issue date: 2026-05-14\n"
               f"Compare proposed designs {names[0]} and {names[1]} and authorize proposed wiring.\n"
               f"Candidates: {names[0]}, {names[1]}; Reference candidate: {names[0]}\n"
               f"Authorized changes: {names[1]} changes tilt of {section} to {tilt + 3} deg.\n"
               "Keep all other planes and wiring unchanged.\nMaximize annual grid energy. "
               "At most 2 native simulations.\nAbsolute tolerance: 0.01 kWh")
    if roof:
        mandate += f"\nSensitivity only planes: {section}"
    permit = (f"Utility permit\n{identity}\nPermit ID: U{suffix}; Issued by: Plains Utility\n"
              "Issue date: 2026-02-11; Approved AC capacity: 21000 W")
    prices = "quote_id,option,currency,capital_cost,annual_opex,status,issue_date,valid_until\n"
    prices += "\n".join(f"Q-{name},{name},USD,,,indicative,2026-03-01,2026-10-01" for name in names)
    files = {"site.txt": record.encode(), "instruction.txt": mandate.encode(), "approval.txt": permit.encode(),
             "supply.csv": prices.encode(), "strings.csv": _register(random, planes, module, inverter),
             "cell.PAN": panel_sample(module).data, "bridge.OND": inverter_sample(inverter, roof=roof).data,
             series: _observations(random, station)}
    return files, names, section, tilt


def review_files(scope, *, seed, corrected=False):
    random = Random(seed)
    permit = "IP" + str(random.randrange(1100, 9700))
    point = "FDR" + str(random.randrange(33, 80))
    maximum = random.randrange(65, 91)
    site = f"Project code: {scope}; POI: {point}; Effective date: 2026-01-01"
    utility = (f"Grid permit\n{site}\nPermit ID: {permit}; Revision: B; Issued by: Delta Utility\n"
               f"Issue date: 2025-11-18; Approved AC capacity: 120 kW; Injection limit: {maximum} kW")
    controller = (f"Commissioning report\n{site}\nSigned by: Site Electric; Revision: C\n"
                  f"Controller limit: {(maximum + 4) * 1000} W")
    owner = (f"Owner instruction\nProject: {scope}\nSigned by: Estuary Properties\n"
             "Instruction: Compare the proposed designs Verify and Renew.\n"
             "Options: Verify, Renew; Reference candidate: Verify; Objective: incremental NPV\n"
             "Start limit: 0; Valuation date: 2026-01-15; Study horizon: 12 years; Discount rate: 4%; Degradation: 0.5%")
    invoice = (f"Electricity invoice\nProject: {scope}; Account: {point}; Period: 2026\n"
               "Settlement boundary: E_Grid; Settlement deduction: included\n"
               "Import rate: 0.17 CAD/kWh; Export rate: 81 CAD/MWh")
    baseline = ("quote_id,option,currency,capital_cost,annual_opex,status,issue_date,valid_until\n"
                f"Q{random.randrange(200,900)},Verify,CAD,108500,2000,firm,2025-12-20,2026-04-14")
    files = {"order.txt": owner.encode(), "utility.txt": utility.encode(), "commission.txt": controller.encode(),
             "account.txt": invoice.encode(), "base.csv": baseline.encode()}
    if corrected:
        update = (f"Grid permit correction\n{site}\nPermit ID: {permit}; Revision: D; Issued by: Delta Utility\n"
                  f"Issue date: 2025-12-18; Supersedes: {permit} revision B; Injection limit: {maximum + 4} kW")
        files["amendment.txt"] = update.encode()
    return files


def write_sources(root, files, seed):
    names = list(files)
    Random(seed).shuffle(names)
    for name in names:
        (root / name).write_bytes(files[name])
    return names
