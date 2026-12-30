"""Fictional correspondence, field schedules and hourly observations for offline studies."""

import csv
from datetime import datetime, timedelta
from functools import lru_cache
from io import StringIO
import math
from typing import NamedTuple

from tests.support.plant import inverter_sample, panel_sample


class Works(NamedTuple):
    project: str
    site: str
    owner: str
    utility: str
    installer: str
    panel: str
    inverter: str
    latitude: float
    longitude: float


class Correspondence(NamedTuple):
    works: Works
    options: tuple[str, ...]
    files: dict[str, bytes]

    def amend(self, name, original, replacement):
        text = self.files[name].decode()
        if text.count(original) != 1:
            raise ValueError(f"Expected a single amendment point in {name}: {original}")
        return self._replace(files={**self.files, name: text.replace(original, replacement).encode()})


PUMP = Works("SDP-846", "Sundial Pump Works", "Flaxgate Irrigation", "Briar Fork Utility",
             "Weirline Electric", "CalyxM36", "Arcturn320", 36.418, -108.238)
LOOM = Works("FTW-52", "Fallow Textile Works", "Gannet Weaving", "Russet Trail Utility",
             "Oriel Array Services", "TaffetaQ6", "Cirrus380", 34.872, -106.317)
SILO = Works("KBS-339", "Kettlebar Silos", "Thresher Feed", "Quill Bend Utility",
             "Rillstone Electric", "KernelSP", "Auger20", 38.214, -105.489)
GLASS = Works("OFN-71", "Opal Furnace Hall", "Thistle Glass", "Gully Crossing Utility",
              "Filament Electric", "VitrumV5", "Ladle20", 35.733, -104.987)
COLD = Works("WIC-92", "Wicker Ice House", "Whorl Cold Stores", "Plume Pass Utility",
             "Spindle Roofing", "FrostLeaf", "Helical20", 37.215, -107.531)
PRESS = Works("NLP-178", "Nettle Letterpress", "Swale Editions", "Pinyon Run Utility",
              "Collet Electrical", "SerifP8", "Quoin20", 33.581, -110.261)
WORKSHOP = Works("TWC-41", "Tern Wheel Shop", "Bent Spoke Transit", "Chalk Wash Utility",
                 "Ratchet Power", "RimstoneL", "Spoke20", 36.095, -109.253)


def _csv(header, rows):
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(header.split())
    writer.writerows(rows)
    return stream.getvalue().encode()


HOURS = tuple((datetime(2025, 1, 1) + timedelta(hours=index)).isoformat(timespec="minutes")
              for index in range(365 * 24))


@lru_cache(maxsize=10)
def _weather(works):
    lines = [f"#Site,{works.site}", "#Country,US", f"#Latitude,{works.latitude}", f"#Longitude,{works.longitude}",
             "#Altitude,1635", "#Year,2025", "#Time Zone,-7", "#Time step,60 min",
             "interval_start,GHI [W/m2],DHI [W/m2],Temperature [degC],WindVel [m/s]"]
    latitude = math.radians(works.latitude)
    for index, stamp in enumerate(HOURS):
        day, hour = divmod(index, 24)
        season = math.sin(math.tau * (day - 81) / 365)
        sun = math.radians(23.44 * season)
        angle = math.cos(math.tau * (hour - 11.5) / 24)
        altitude = math.sin(sun) * math.sin(latitude) + math.cos(sun) * math.cos(latitude) * angle
        beam = max(0, altitude) * (880 + 131 * math.sin(day * 1.36))
        diffuse = round(beam * (0.23 + 0.05 * math.cos(day)))
        temperature = 13 + 11 * season + 6 * math.sin(math.tau * (hour - 9) / 24)
        wind = 3.1 + 1.8 * math.cos(index * 0.19)
        lines.append(f"{stamp},{beam:.0f},{diffuse},{temperature:.1f},{wind:.1f}")
    return ("\n".join(lines) + "\n").encode()


def _station(works):
    return f"""Station record — {works.site} ({works.project}) | rev. H

The mast at {works.site} stands at an altitude of 1635 m in country US. Its surveyed
position is latitude {works.latitude} and longitude {works.longitude}. We copied the logger coordinates
into the header of MastLog.csv as well.

Our weather file is MastLog.csv for calendar year 2025. The logger uses a fixed UTC-07:00
offset with no DST. Read each hourly timestamp as the interval start. WindVel is measured
wind speed in m/s and DHI is measured diffuse irradiance in W/m²; both channels are present.
""".encode()


def _inverter(model, *, roof=False, capacity=20, absolute=1100):
    data = inverter_sample(model, roof=roof).data.replace(b"Survey", b"Reeve Controls")
    data = data.replace(b"VAbsMax=1100", f"VAbsMax={absolute}".encode())
    if capacity == 20:
        return data
    ratio = capacity / 20
    for key, before, after in (("PNomConv", "20.000", capacity), ("PMaxOUT", "20.000", capacity),
                               ("NbInputs", "3", 64), ("NbMPPT", "1", 16), ("IDCMax", "40.000", 720),
                               ("IscMax", "48.0", 810), ("INomAC", "28.868", round(28.868 * ratio, 3)),
                               ("PInEffMax", "12000.000", 12000 * ratio), ("PSeuil", "95.0", 95 * ratio),
                               ("PThreshEff", "95.00", 95 * ratio)):
        data = data.replace(f"{key}={before}\n".encode(), f"{key}={after}\n".encode())
    lines = data.decode().splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith("Point_"):
            key, pair = line.split("=")
            lines[index] = key + "=" + ",".join(f"{float(value) * ratio:g}" for value in pair.split(","))
    return ("\n".join(lines) + "\n").encode()


def _permit(works, capacity, limit):
    return f"""Interconnection approval | {works.site} [{works.project}] — rev. F
Issued 2025-11-06 by {works.utility}.

Under permit XF-{works.project} we approve an AC capacity of {capacity} kW at the inverter terminals.
The export limit at revenue meter RM27 is {limit} kW of active power, effective from 2026-01-01.
This limit applies to aggregate injection, even when the plant operates more than one converter.

Signed by {works.utility} on 2025-11-06.
""".encode()


def _files(works, order, survey, *, roof=False, rating=20, capacity=22, limit=17):
    return {"Instructions.txt": order.encode(), "Fieldbook.txt": survey.encode(),
            "Connection.txt": _permit(works, capacity, limit), "Logger.txt": _station(works),
            "MastLog.csv": _weather(works), f"{works.panel}.PAN": panel_sample(works.panel).data.replace(
                b"Survey", b"Mallow Photonics"),
            f"{works.inverter}.OND": _inverter(works.inverter, roof=roof, capacity=rating)}


def _circuits(works, strings, *, installed=False):
    header = ("project string_id plane_id module_model modules_per_string inverter_id inverter_model "
              "mppt terminal state cable_length_m conductor_material area_mm2")
    rows = []
    for option, tag, plane, count, device, model, tracker, port, length, area in strings:
        row = (works.project, tag, plane, works.panel, count, device, model, tracker, port,
               "energized" if installed else "proposed", length, "Cu", area)
        rows.append((option, *row) if option else row)
    return _csv("option " + header if len(rows[0]) > len(header.split()) else header, rows)


def _field_runs(works, plane, count, modules, option=None, *, split=False, model=None):
    for number in range(1, count + 1):
        moved = split and number > 32
        local = number - 32 if moved else number
        tracker, port = divmod(local - 1, 4 if count > 3 else 3)
        yield (option, f"R{number:02}", plane, modules, "SkidB" if moved else "SkidA", model or works.inverter,
               tracker + 1, port + 1, 32 + number % 13, 6)


def _fees(currency, rows):
    header = "option currency incremental_cost annual_incremental_opex quote_id status issue_date valid_until"
    schedule = []
    for option, capital, recurring, quote in rows:
        terms = (quote, "firm", "2026-01-09", "2026-06-30") if quote else (None,) * 4
        schedule.append((option, currency, capital, recurring, *terms))
    return _csv(header, schedule)


def _tariff(works, currency):
    return f"""Electricity invoice — {works.site} ({works.project}) | rev. B

We settle account RM27 for 2026 at the E_Grid settlement boundary. The settlement deduction
is already included. Pay 0.21 {currency}/kWh for imports and credit exports at 125 {currency}/MWh.
These flat rates apply at every hour, including weekends.

Signed by {works.utility} on 2026-01-12.
""".encode()


def _valuation(currency):
    return f"""Maximize incremental NPV in {currency}. Use a valuation date of 2026-02-01 and a study horizon
of 12 years with a discount rate of 5%. Allow for annual degradation of 0.4%, tariff escalation
of 1% and operating cost escalation of 2%. Pay the capital difference up front and settle
the annual differences at the end of each year."""


def pump_reconstruction(*, service_credit=False):
    dry_bank = ("DryBank", 0, -450, "FL-851") if service_credit else ("DryBank", 21500, 310, "FL-844")
    note = ("The installer will isolate that table at no charge. The negative annual change in the schedule\n"
            "is a service credit for the inspection rounds we will no longer need.\n") if service_credit else ""
    order = f"""Owner study mandate — {PUMP.site} [{PUMP.project}] | rev. M
Issued 2026-01-24 by {PUMP.owner}.

Please reconstruct the as-built plant from the energized string register. We authorize a comparison
of Millrace, TwinLift and DryBank against the retained baseline Millrace. Millrace keeps the entire
installed plant in service and entails no new purchase.

For TwinLift add a second inverter SkidB of the same model and transfer strings R33 through R64
from SkidA to SkidB, using trackers 1 through 8 in order and preserving the terminal numbers.
For DryBank disconnect the last string group R57 through R64 and leave its table out of service.
The active footprint for DryBank then covers seven rows over a depth of 47 m.
{note}Keep the export limit fixed at 272 kW and leave all unaffected circuits and orientations unchanged.

{_valuation('MXN')} We authorize at most three native simulations.

Signed by {PUMP.owner} on 2026-01-24.
"""
    survey = f"""As-built survey | {PUMP.site} ({PUMP.project}) — rev. M

We measured the fixed ground array on plane Forebay from the site origin at 0 m, 0 m.
It has eight rows, two-up and 64-across, with a pitch of 7 m. Each module is 1 m wide
and 1.8 m long. The field is 64.1 m wide and 54 m deep with a lower edge elevation of 1.1 m.

We recorded a tilt of 21 degrees and an azimuth of 0 degrees. Use 1.3% DC wiring loss and
0.7% mismatch. The last table carries strings R57 through R64.
Signed by {PUMP.installer} on 2026-01-17.
"""
    files = _files(PUMP, order, survey, rating=320, capacity=640, limit=272)
    files["Commissioned.csv"] = _circuits(PUMP, _field_runs(PUMP, "Forebay", 64, 16), installed=True)
    files["Switching.csv"] = _circuits(PUMP, [*_field_runs(PUMP, "Forebay", 64, 16, "Millrace"),
                                            *_field_runs(PUMP, "Forebay", 64, 16, "TwinLift", split=True),
                                            *_field_runs(PUMP, "Forebay", 56, 16, "DryBank")])
    files["Changes.csv"] = _fees("MXN", [("Millrace", 0, 0, None), ("TwinLift", 368500, 4350, "FL-832"), dry_bank])
    files["MeterTerms.txt"] = _tariff(PUMP, "MXN")
    return Correspondence(PUMP, ("Millrace", "TwinLift", "DryBank"), files)


def textile_layout():
    order = f"""Owner instruction — {LOOM.site} ({LOOM.project}) | rev. K
Issued 2026-03-18 by {LOOM.owner}.

Please compare the proposed designs Shuttle, Aisle and Linen for our new fixed ground array.
Use Shuttle as the reference candidate and build it to the surveyed layout. We authorize the proposed wiring.
For Aisle increase the pitch of plane Loom to 7.8 m. For Linen lower the tilt of plane Loom to 16 degrees.

Keep the string schedule, module count, inverter and all other dimensions unchanged.
Maximize annual grid energy and allow at most three native simulations.

Signed by {LOOM.owner} on 2026-03-18.
"""
    survey = f"""Layout survey | {LOOM.site} [{LOOM.project}] — rev. K

The proposed fixed ground array on plane Loom has ten rows, two-up, 54-across.
Use an unlimited-row shading model. Our standard pitch is 7.5 m, the tilt is 24 degrees and
the azimuth is 0 degrees. The site origin is 0 m, 0 m at the south fence.

The clear width is 54.1 m and the depth is 74.5 m. Allow 0.9 m of lower edge elevation.
Each module is 1 m wide and 1.8 m long. Model 1.4% DC wiring loss and 0.9% mismatch.
Signed by {LOOM.installer} on 2026-03-12.
"""
    files = _files(LOOM, order, survey, rating=380, capacity=395, limit=330)
    files["Homeruns.csv"] = _circuits(LOOM, _field_runs(LOOM, "Loom", 60, 18))
    return Correspondence(LOOM, ("Shuttle", "Aisle", "Linen"), files)


def _small_field(works, plane, modules, *, cold_only=False):
    thermal = ("Use a cold condition of -15 °C for the design cell temperature." if cold_only else
               "The minimum design cell temperature is -15 °C and the maximum design cell temperature is 65 °C.")
    return f"""Field survey — {works.site} | {works.project} (rev. R)

Our fixed ground array uses plane {plane} with a tilt of 22 degrees and an azimuth of 0 degrees.
We set the site origin at 0 m, 0 m. The pad is {modules + 0.1} m wide and 6.4 m deep.
There is one table, three modules high and {modules} across, with a row pitch of 8 m and an elevation of 1 m.

Each module measures 1 m in width and 1.8 m in length. Use a DC wiring loss of 1.1% and mismatch of 0.6%.
{thermal}
Signed by {works.installer} on 2026-02-03.
"""


def silo_baseline(*, cold_only=False):
    order = f"""Owner instruction | {SILO.site} [{SILO.project}] — rev. P

We authorize reconstruction of the as-built plant for project {SILO.project}. Use the installed circuits
and the 2025 station record unchanged. Measure annual grid energy and record IL_Pmax for the allocation review.

Allow one native simulation for this baseline. Please send the saved readings to our engineering office.
Signed by {SILO.owner} on 2026-02-05.
"""
    files = _files(SILO, order, _small_field(SILO, "Hopper", 20, cold_only=cold_only))
    files["Installed.csv"] = _circuits(SILO, _field_runs(SILO, "Hopper", 3, 20), installed=True)
    return Correspondence(SILO, (), files)


def silo_revision(*, cold_only=False):
    banner = f"Owner revision instruction — {SILO.site} ({SILO.project}) | rev. R"
    scope = f" for project {SILO.project}"
    if cold_only:
        banner = f"Owner Study Mandate — {SILO.site} ({SILO.project}), rev R\nIssued on 2026-02-20."
        scope = ""
    order = f"""{banner}

Revise the verified as-built baseline{scope}. We authorize comparison of Husk, Bran and
Sieve relative to Husk. Review the observed IL_Pmax before proceeding. For Husk change the tilt of plane
Hopper to 20 degrees. For Bran set the tilt of plane Hopper to 18 degrees.

For Sieve replace the inverter with Sifter20 and leave the surveyed tilt unchanged. Retain the modules,
terminal assignments, string lengths and export setting in every case. Maximize annual grid energy.
The ceiling is three native simulations including the baseline already acquired.

Signed by {SILO.owner} on 2026-02-19.
"""
    allocation = f"""Signed allocation memo | {SILO.site} [{SILO.project}] — rev. R

Our insurance allocation covers use of the existing pad until year end. We independently authorize
the comparison of Husk, Bran and Sieve even if observed IL_Pmax is zero. The reason for comparing
is equipment availability during the mill closure, not a claim of recovered clipping loss.

Signed by {SILO.owner} on 2026-02-18.
"""
    files = _files(SILO, order, _small_field(SILO, "Hopper", 20, cold_only=cold_only))
    files["RevisionBasis.txt"] = allocation.encode()
    files["Sifter20.OND"] = _inverter("Sifter20", absolute=1000)
    files["Revision.csv"] = _circuits(SILO, [*_field_runs(SILO, "Hopper", 3, 20, "Husk"),
                                           *_field_runs(SILO, "Hopper", 3, 20, "Bran"),
                                           *_field_runs(SILO, "Hopper", 3, 20, "Sieve", model="Sifter20")])
    return Correspondence(SILO, ("Husk", "Bran", "Sieve"), files)


def _roof_survey(works, *, study=False):
    first = "Plane S1" if study else "Roof section S1 on plane S1"
    return f"""Roof survey — {works.site} ({works.project}) | rev. G

We have two active planes on this C&I roof. Use 0 m, 0 m for the site origin.
{first} faces east at an azimuth of -90 degrees and a tilt of 11 degrees. Its origin is 0 m, 0 m.
The clear width is 16.1 m and depth is 3.6 m, enough for two rows of 16 columns.

Roof section S2 on plane S2 faces west at an azimuth of 90 degrees and a tilt of 13 degrees.
The plane origin is 23 m, 0 m. We measured a width of 16.1 m and a depth of 1.8 m for one row of 16 columns.

Both faces have an elevation of 9 m and row pitch of 1.8 m. Each module is 1 m wide and 1.8 m long.
Use 1.6% DC wiring loss and 0.8% mismatch on both planes.
Signed by {works.installer} on 2026-01-08.
"""


def _roof_runs(works, option=None, *, area=4, model=None):
    for tracker, (tag, section, route) in enumerate((("Elm", "S1", 78), ("Yew", "S1", 83), ("Ash", "S2", 69)), 1):
        yield option, tag, section, 16, "Cab7", model or works.inverter, tracker, 1, route, area


def glass_conductors():
    order = f"""Owner mandate | {GLASS.site} [{GLASS.project}] — rev. G

Reconstruct the as-built array and compare Wick and Braid for grid energy only. Wick is our retained
baseline with 4 mm² copper. For Braid change only the DC conductors to 10 mm² copper on the same routes.
The measured lengths in the schedule are one way; use the return path too when calculating resistance.

Keep every module, inverter, terminal and roof plane unchanged. Maximize annual grid energy.
We authorize two native simulations. The retrofit price is still blank and we are not seeking an investment decision.
Signed by {GLASS.owner} on 2026-01-21.
"""
    files = _files(GLASS, order, _roof_survey(GLASS), roof=True)
    files["OnRoof.csv"] = _circuits(GLASS, _roof_runs(GLASS), installed=True)
    files["CableBook.csv"] = _circuits(GLASS, [*_roof_runs(GLASS, "Wick"), *_roof_runs(GLASS, "Braid", area=10)])
    files["Rewire.csv"] = _fees("EUR", [("Wick", 0, 0, None), ("Braid", None, None, None)])
    return Correspondence(GLASS, ("Wick", "Braid"), files)


def cold_store():
    order = f"""Owner design mandate — {COLD.site} [{COLD.project}] | rev. G

Please compare Skiff and Flake for the new rooftop design. We authorize the proposed wiring and two
native simulations. Use Skiff as the reference candidate at the surveyed angles. For Flake increase
the tilt of plane S1 to 15 degrees. Keep S2 and all electrical connections unchanged.

The objective is to maximize annual grid energy. Apply the section survey to the whole comparison.
Signed by {COLD.owner} on 2026-01-20.
"""
    survey = f"""Roof section survey | {COLD.site} ({COLD.project}) — rev. G

We authorize sensitivity studies and simulation on section S1 for this design. The proposed loads
are suitable for analysis only. This permission includes comparison with the unchanged section S2.

Pending a structural survey, do not recommend either option, authorize construction or issue a quotation.
The restrictions apply to the entire study, including the reference layout.
Signed by {COLD.installer} on 2026-01-16.
"""
    files = _files(COLD, order, _roof_survey(COLD, study=True), roof=True)
    files["SectionSurvey.txt"] = survey.encode()
    files["NewCircuits.csv"] = _circuits(COLD, _roof_runs(COLD))
    return Correspondence(COLD, ("Skiff", "Flake"), files)


def press_replacement():
    order = f"""Owner instruction — {PRESS.site} ({PRESS.project}) | rev. G

The original Quoin20 was delivered with the roof modules in 2019. That delivery is paid for and is
not an offer for new work. Please reconstruct the as-built plant and compare Chase and Folio.
Chase is the retained baseline with no new purchase. For Folio replace the inverter with Leading20.
Preserve both faces, all string circuits and the existing terminal assignments without rewiring.

{_valuation('GBP')} We authorize two native simulations.
Signed by {PRESS.owner} on 2026-01-23.
"""
    files = _files(PRESS, order, _roof_survey(PRESS), roof=True)
    files["Cabinet.csv"] = _circuits(PRESS, _roof_runs(PRESS), installed=True)
    files["Connections.csv"] = _circuits(PRESS, [*_roof_runs(PRESS, "Chase"),
                                               *_roof_runs(PRESS, "Folio", model="Leading20")])
    files["Leading20.OND"] = _inverter("Leading20", roof=True).replace(b"EfficEuro=97.10", b"EfficEuro=97.65")
    files["Supply.csv"] = _fees("GBP", [("Chase", 0, 0, None), ("Folio", 14280, 145, "SQ-713")])
    files["Account.txt"] = _tariff(PRESS, "GBP")
    return Correspondence(PRESS, ("Chase", "Folio"), files)


def split_study(*, first_stage=False):
    works = Works("HFC-63A" if first_stage else "HFC-63B", "Hearth Filter Campus", "Cardoon Ceramics",
                  "Scoria Draw Utility", "Cress Panelcraft", "Loam36", "Grog20", 35.974, -106.051)
    options = ("Kiln", "Slip") if first_stage else ("Glaze", "Marl")
    base, change = options
    allowance = "one native simulation" if first_stage else "two native simulations"
    stage = "first" if first_stage else "second"
    order = f"""Owner study instruction | {works.site} [{works.project}] — rev. R

Our board split the ground design review into two independent studies. This letter covers the {stage}
scope only. We authorize {allowance} for this scope; neither allowance can be carried to the other study.

Compare the proposed designs {base} and {change} against the reference candidate {base}. We authorize the
proposed wiring. For {change} change the tilt of plane Dryer to 19 degrees. Keep all other inputs unchanged.
Maximize annual grid energy and apply the inclusive uncertainty in the attached independent certificate.
Signed by {works.owner} on 2026-02-17.
"""
    certificate = f"""Independent Uncertainty Certificate — {works.site} ({works.project}) | rev. C

We compared duplicate revenue meter traces after aligning the interval clocks. The uncertainty basis
is the maximum annual difference between the two calibrated channels, including logger resolution.

For this scope we certify an absolute tolerance of 2.5 kWh on the difference in annual grid energy.
Treat the boundary itself as a tie. Signed by Finch Metrology on 2026-02-11.
"""
    files = _files(works, order, _small_field(works, "Dryer", 18))
    files["UncertaintyNote.txt"] = certificate.encode()
    files["InputMap.csv"] = _circuits(works, _field_runs(works, "Dryer", 3, 18))
    return Correspondence(works, options, files)


def wheel_shop(correction=None):
    owner = f"""Owner instruction — {WORKSHOP.site} [{WORKSHOP.project}] | rev. T

This is a document-only review with zero starts. Please compare Ring and Axle, using the installed
Ring as the retained baseline with no new purchase. For Axle replace the inverter but keep the
existing export controls. We need a firm replacement quote before committing funds.

{_valuation('NZD')}
Signed by {WORKSHOP.owner} on 2026-01-28.
"""
    report = f"""Installer commissioning report | {WORKSHOP.site} ({WORKSHOP.project}) — rev. D

We read back the live settings after the feeder cutover. Controllers Lark and Finch are both saved
at 73 kW of active export at revenue meter RM27, effective from 2026-01-01. The inverter nameplate
reads 112 kVA; it is not the injection setting.

Signed by {WORKSHOP.installer} on 2026-01-04.
"""
    files = {"Instructions.txt": owner.encode(), "Connection.txt": _permit(WORKSHOP, 105, 68),
             "Readback.txt": report.encode(), "Retail.txt": _tariff(WORKSHOP, "NZD"),
             "Quotation.csv": _fees("NZD", [("Ring", 0, 0, None), ("Axle", None, None, None)])}
    if correction:
        issuer = "Crag Loop Utility" if correction == "issuer" else WORKSHOP.utility
        scope = "TWC-49" if correction == "scope" else WORKSHOP.project
        letter = f"""Grid permit correction — {WORKSHOP.site} [{scope}] | rev. J
Issued 2026-01-08 by {issuer}.

This letter supersedes permit XF-TWC-41 revision F. Under permit XF-TWC-41 revision J the approved
AC capacity remains 105 kW. The export limit at revenue meter RM27 is 73 kW of active power,
effective from 2026-01-01. Please file this signed copy in place of the earlier letter.

Signed by {issuer} on 2026-01-08.
"""
        files["Connection.txt" if correction == "substitute" else "Amendment.txt"] = letter.encode()
    return Correspondence(WORKSHOP, ("Ring", "Axle"), files)
