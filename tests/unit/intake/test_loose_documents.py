"""Original loose sources: examples for a comparison and an installed reconstruction."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys
import unittest

from pvsyst_auto import domain
from pvsyst_auto.intake.packet import Document, Station, inspect_documents


SCOPE = "Orchard-17"
OWNER = """Signed owner instruction
Project: Orchard-17
Revision: R5
Instruction: Compare proposed designs Larch and Alder; retain the revenue meter export limit.
Options: Larch, Alder
Maximum starts: 2
Objective: incremental NPV
Reference option: Larch
Relative tolerance: 1.5 %
Absolute tolerance: 50 USD
Valuation date: 2026-06-30
Discount rate: 6 %
Study years: 18 years
Degradation: 0.4 %
Zero loss comparison basis: Compare the offers regardless of observed clipping.
Signed by: N. Dale, owner
"""
PERMIT = """Issued utility permit
Project: Orchard-17
Permit ID: GR-25
Revision: B
Approved AC capacity: 0.09 MW
Revenue meter export limit: 72000 W
"""
SURVEY = """Field survey
Project: Orchard-17
Family: fixed ground
Plane: Meadow
Width: 8000 cm
Depth: 45 m
Elevation: 900 mm
Pitch: 5.2 m
Tilt: 20 deg
Azimuth from south: 0 deg
Module width: 1120 mm
Module length: 2.1 m
Columns: 10
Rows: 2
Wiring loss: 1.4 %
Mismatch: 0.8 %
"""
OPTIONS = """Option;Module model;Inverter model;Capital cost [USD];Incremental cost [USD];Annual opex [USD/year];Status;Issue date;Valid until
Larch;Sun-420;Oak-20;35000;0;470;Firm;2026-04-01;2026-08-01
Alder;Sun-450;Oak-20;36900;+1900;500;Firm;2026-04-01;2026-08-01
"""
REGISTER = """String,Plane,Module model,Modules per string,Inverter,MPPT,Terminal,Status,Option
S1,Meadow,Sun-420,20,U1,1,A,Proposed,Larch
S1,Meadow,Sun-450,20,U1,1,A,Proposed,Alder
"""
STATION = """Station metadata
Project: Orchard-17
Site: Orchard North
Station ID: Ridge-9
Latitude: 37.5 deg
Longitude: -119.4 deg
Altitude: 0.31 km
Country: USA
UTC offset: -08:00
Year: 2025
Cadence: 60 min
Interval convention: start
"""
SETTLEMENT = """Signed owner settlement agreement
Project: Orchard-17
Account: Farm-2
Period: 2025
Settlement boundary: E_Grid
Settlement deduction: included
Export rate: 85 USD/MWh
Import rate: 0.124 USD/kWh
"""


def original(name, text, kind="text"):
    return Document(name, kind, "unversioned", text.encode())


def observations():
    start = datetime(2025, 1, 1)
    header = "interval_start,station_id,GHI [W/m2],DHI [W/m2],Temperature [degC],Wind [m/s]\n"
    return header + "".join(f"{start + timedelta(hours=hour):%Y-%m-%d %H:%M},Ridge-9,0,0,12,0\n"
                            for hour in range(8760))


def originals():
    return (original("letter.txt", OWNER), original("survey.txt", SURVEY), original("grid.txt", PERMIT),
            original("list.csv", OPTIONS, "csv"), original("layout.csv", REGISTER, "csv"),
            original("notes.txt", STATION), original("readings.csv", observations(), "csv"),
            original("billing.txt", SETTLEMENT),
            original("one.txt", "PVObject_=pvModule\n  Model=Sun-420\nEnd of PVObject pvModule\n"),
            original("two.txt", "PVObject_=pvModule\n  Model=Sun-450\nEnd of PVObject pvModule\n"),
            original("three.csv", "PVObject_=pvGInverter\n  Model=Oak-20\nEnd of PVObject pvGInverter\n", "csv"))


class LooseDocumentTests(unittest.TestCase):
    def test_ground_originals_and_sealed_reinspection(self):
        documents = list(originals())
        Random(718).shuffle(documents)
        packet = inspect_documents(SCOPE, tuple(documents))
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual(packet.site(), Station("Orchard North", 37.5, -119.4, 310, "USA", -480))
        self.assertEqual(packet.weather().wind_m_s, (0.0,) * 8760)
        self.assertEqual(packet.document("OND").data, originals()[-1].data)
        self.assertEqual(sum(item.kind == "PAN" for item in packet.documents), 2)
        self.assertEqual(packet.topology(False, candidate_id="Alder").strings[0].module_model, "Sun-450")
        with self.assertRaisesRegex(ValueError, "register"):
            packet.topology(False, candidate_id="Unlisted")
        facts = packet.batch.facts
        owner, = [fact for fact in facts if fact.field == "authorization"]
        self.assertEqual((owner.source_id, owner.revision, owner.normalized),
                         ("letter.txt", "R5", OWNER.splitlines()[3].split(": ")[1]))
        self.assertIn("line:4", owner.locator)
        values = {(fact.field, fact.model_column): fact.normalized for fact in facts}
        self.assertEqual(values["candidate", "candidate=Alder"], "Alder")
        self.assertEqual(values["objective", "project"], "incremental_npv")
        self.assertEqual(values["relative_tolerance", "project"], .015)
        self.assertEqual(values["tariff", "tariff:export:USD"], .085)
        self.assertEqual(values["capital_cost", "candidate=Larch"], 35000)
        self.assertEqual(values["total_quantity", "candidate=Alder"], 20)
        self.assertEqual(values["export_limit", "project"], 72)
        self.assertEqual(values["approved_capacity", "project"], 90)
        field = json.loads(values["geometry", "project"])
        self.assertEqual((field["width_m"], field["module_width_m"], field["wiring_loss"]), (80, 1.12, .014))
        self.assertIs(type(field["width_m"]), float)
        assets = packet.assets()
        manifest = json.loads(assets["evidence/inputs.json"])
        restored = tuple(Document(name, kind, revision, assets["evidence/source/" + name])
                         for name, kind, revision in reversed(manifest))
        self.assertEqual(inspect_documents(SCOPE, restored), packet)
        self.assertEqual(inspect_documents(SCOPE, tuple(reversed(documents))).evidence_id, packet.evidence_id)

    def test_installed_rooftop_separate_states_and_endpoints(self):
        roof = SURVEY.replace("fixed ground", "C&I roof").replace("Meadow", "Bay-3")
        roof = roof.replace("Azimuth from south: 0", "Bearing clockwise from north: 90")
        roof += "Roof section: Bay-3\nPlane origin: 12 m, 4 m\n"
        register = """Terminal|Tracker|Inverter ID|Circuit|Plane|Modules|Module|State|Inverter model
A|1|Inv3|R1|Bay-3|14|Glass-8|Energized|Heron-12
B|1|Inv3|R2|Bay-3|14|Glass-8|Disconnected|Heron-12
"""
        letter = "Owner instruction\nProject: Orchard-17\nInstruction: Reconstruct installed plant.\nSigned by: J. Gray"
        packet = inspect_documents(SCOPE, (original("a.txt", roof), original("b.txt", register),
                                           original("c.txt", letter)))
        self.assertEqual(packet.batch.diagnostics, ())
        topology = packet.topology(True)
        self.assertEqual(topology.strings, (domain.StringAssignment("R1", "Bay-3", "Glass-8", 14, "Inv3", 1),))
        facts = packet.batch.facts
        wiring = [fact for fact in facts if fact.field == "installed_wiring"]
        self.assertIn(topology.topology_id, {fact.normalized for fact in wiring})
        self.assertIn(("R2", "Inv3", "1", "B"), {fact.endpoint for fact in wiring})
        self.assertEqual([fact.normalized for fact in facts if fact.field == "total_quantity"], [14])
        plane = {fact.field: fact for fact in facts if fact.scope == "plane"}
        self.assertEqual(json.loads(plane["geometry"].normalized)["azimuth_deg"], -90)
        self.assertEqual(json.loads(plane["plane_origin"].normalized), [12, 4])
        self.assertEqual(plane["roof_section"].applicability, "Bay-3")

    def test_typed_station_and_circuit_contract(self):
        station = Station("Canal", 39, 15, 23, "Italy", 60)
        metadata = Document("canal.json", "station", "D", domain.canonical_bytes(station))
        routes = Document("routes.csv", "proposal", "C", b"string,plane,module,count,inverter,mppt\n1,M,P,8,Box,2")
        packet = inspect_documents(SCOPE, (metadata, routes))
        self.assertEqual(packet.site(), station)
        self.assertEqual(packet.topology(False).strings[0].mppt, 2)
        self.assertEqual(packet.batch.facts, ())
        with self.assertRaisesRegex(ValueError, "duplicate document"):
            inspect_documents(SCOPE, (metadata, replace(metadata, name="CANAL.JSON")))

    def test_candidate_multi_plane_roof_reordered_register_and_renamed_sources(self):
        survey = """Layout survey
Project: Orchard-17
Family: C&I roof
Plane: East
Option: Larch
Roof section: East-Bay
Plane origin: 12 m, 4 m
Width: 32 m
Depth: 18 m
Elevation: 3 m
Pitch: 2.4 m
Tilt: 12 deg
Azimuth from south: -90 deg
Module width: 1.1 m
Module length: 1.9 m
Columns: 6
Rows: 2
Wiring loss: 1 %
Mismatch: 0.5 %
Plane: West
Option: Larch
Roof section: West-Bay
Plane origin: 48 m, 4 m
Width: 28 m
Depth: 18 m
Elevation: 3 m
Pitch: 2.4 m
Tilt: 12 deg
Azimuth from south: 90 deg
Module width: 1.1 m
Module length: 1.9 m
Columns: 5
Rows: 2
Wiring loss: 1 %
Mismatch: 0.5 %
"""
        register = """Proposed circuit register
Terminal;Option;MPPT;Inverter ID;Circuit;Plane;Modules;Module model;State;Project
E-1;Larch;1;INV-E;East-1;East;12;Glass-8;Proposed;Orchard-17
W-1;Larch;1;INV-W;West-1;West;10;Glass-8;Proposed;Orchard-17
"""
        documents = (original("renamed-layout.csv", register, "csv"),
                     original("renamed-survey.txt", survey))
        packet = inspect_documents(SCOPE, tuple(reversed(documents)))
        self.assertEqual(packet.batch.diagnostics, ())
        topology = packet.topology(False, candidate_id="Larch")
        self.assertEqual(tuple(item.string_id for item in topology.strings), ("East-1", "West-1"))
        geometries = [item for item in packet.batch.facts if item.field == "geometry"]
        self.assertEqual({item.applicability for item in geometries}, {"East", "West"})
        self.assertEqual({item.model_column for item in geometries}, {"candidate=Larch"})
        quantities = [item.normalized for item in packet.batch.facts if item.field == "total_quantity"]
        self.assertEqual(quantities, [22])
        self.assertEqual(json.loads(geometries[0].normalized)["type"], "Field")
        self.assertEqual(json.loads(geometries[0].normalized)["family"], "ci_roof")

    def test_repeated_corroboration_keeps_both_citations_and_is_order_stable(self):
        survey = original("survey-copy.txt", SURVEY)
        owner = original("owner-copy.txt", OWNER)
        packet = inspect_documents(SCOPE, (owner, survey, original("survey.txt", SURVEY)))
        reversed_packet = inspect_documents(SCOPE, tuple(reversed((owner, survey, original("survey.txt", SURVEY)))))
        authorizations = [item for item in packet.batch.facts if item.field == "authorization"]
        self.assertEqual(len(authorizations), 1)
        geometries = [item for item in packet.batch.facts if item.field == "geometry"]
        self.assertEqual(len(geometries), 2)
        self.assertEqual({item.source_id for item in geometries}, {"survey-copy.txt", "survey.txt"})
        self.assertEqual(packet.evidence_id, reversed_packet.evidence_id)

    def test_fresh_process_reinspection_has_same_evidence_identity(self):
        documents = (original("owner.txt", OWNER), original("survey.txt", SURVEY))
        packet = inspect_documents(SCOPE, documents)
        expression = repr(documents)
        code = ("from pvsyst_auto.intake.packet import Document, inspect_documents; "
                f"print(inspect_documents({SCOPE!r}, {expression}).evidence_id)")
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(Path(__file__).parents[3] / "src")
        result = subprocess.check_output([sys.executable, "-B", "-c", code], env=environment, text=True).strip()
        self.assertEqual(result, packet.evidence_id)

    def test_single_mutations_keep_material_diagnostics_visible(self):
        def diagnostic(document, expected):
            packet = inspect_documents(SCOPE, (document,))
            self.assertTrue(any(expected in item for item in packet.batch.diagnostics),
                            (expected, packet.batch.diagnostics))

        diagnostic(original("permit.txt", PERMIT.replace("Orchard-17", "Other-19")), "project_scope_mismatch")
        diagnostic(original("permit.txt", PERMIT.replace("0.09 MW", "0.09 MWh")), "incompatible_units")
        bad_endpoint = """Installed circuit schedule
Terminal|Tracker|Inverter ID|Circuit|Plane|Modules|Module|State|Inverter model
A|1|Inv3|R1|Bay-3|14|Glass-8|Energized|Heron-12
A|1|Inv3|R2|Bay-3|14|Glass-8|Energized|Heron-12
"""
        diagnostic(original("endpoints.txt", bad_endpoint), "duplicate endpoint")
        tariff = """Tariff schedule
Project: Orchard-17
Direction,Rate,Start hour,End hour
export,0.1 USD/kWh,18,10
"""
        diagnostic(original("price.csv", tariff, "csv"), "invalid tariff window")
        missing_price = tariff.replace("18,10", "8,10").replace("0.1 USD/kWh", "")
        diagnostic(original("missing-price.csv", missing_price, "csv"), "missing tariff price")
        station = STATION.replace("Ridge-9", "Ridge-8")
        packet = inspect_documents(SCOPE, (original("station.txt", station),
                                           original("readings.csv", observations(), "csv")))
        self.assertTrue(any("station_id changes" in item for item in packet.batch.diagnostics),
                        packet.batch.diagnostics)

