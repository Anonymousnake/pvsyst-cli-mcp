"""Original, synthetic multi-facet documents and station years, entirely in memory."""

from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import OfflineProvider, build_operations
from pvsyst_auto.intake.packet import Document, Station, inspect_documents
from pvsyst_auto.intake.weather import extract_weather, extract_weather_legend
from pvsyst_auto.surface.cli import main


class CompositePacketTests(unittest.TestCase):
    def setUp(self):
        self.random = Random(915832)
        self.scope = self.identifier()
        self.station_id = self.identifier()
        self.plane = self.identifier()
        self.option = self.identifier()
        self.start = datetime(self.random.choice((2027, 2029, 2030)), 1, 1)
        self.location = Station("Stone Orchard", 43.2, 87.75, 305.0, "IN", 330)
        self.station = f"""Station metadata
Site: Stone Orchard
Station ID: {self.station_id}
Latitude: 43.2 deg
Longitude: 87.75 deg
Elevation: 305 m
Country: IN
UTC offset: +05:30
Calendar year: {self.start.year}
Cadence: 60 min
Interval convention: start"""
        self.survey = f"""Field survey
Family: C&I roof
Plane: {self.plane}
Roof section: Row-19
Width: 38 m; Depth: 27 m; Elevation: 4 m
Pitch: 3 m; Tilt: 16 deg; Azimuth from south: -82 deg
Module width: 1.15 m; Module length: 2.2 m
Columns: 7; Rows: 2; Wiring loss: 1.3 %; Mismatch: 0.7 %"""
        self.equipment = "Module model: Canopy-502\nInverter model: Moss-25"
        self.mandate = f"""Owner mandate
Signed by: B. Rivera
Instruction: Compare the documented arrays.
Options: {self.option}, South
Objective: E_Grid
Maximum starts: 2"""
        self.permit = """Utility permit
Permit ID: West-218
Issued by: Metro Utility
Approved capacity: 65 kW
Export limit: 44 kW"""
        self.account = """Signed owner settlement agreement
Account: Rooftop-58
Period: 2027
Settlement boundary: E_Grid
Settlement deduction: included
Export rate: 64 EUR/MWh"""

    def identifier(self):
        return f"S{self.random.getrandbits(40):010x}"

    def source(self, text, kind="text"):
        return Document(self.identifier() + ".dat", kind, "unversioned", text.encode("utf-8-sig"))

    def record(self, *sections):
        return self.source("\n".join((f"Project: {self.scope}", "Revision: R8", *sections)), "csv")

    def readings(self, count=8760):
        header = "wind_speed_m_s|DHI_Wm2|station_id|ambient_temperature_deg_C|timestamp_local|GHI_W_m2\n"
        rows = (f"{hour % 5}|2|{self.station_id}|17|{self.start + timedelta(hours=hour):%Y-%m-%dT%H:%M}+05:30|23\n"
                for hour in range(count))
        return self.source(header + "".join(rows))

    def inspect(self, *documents):
        return inspect_documents(self.scope, documents)

    def assert_stable(self, packet):
        files = packet.assets()
        manifest = json.loads(files["evidence/inputs.json"])
        restored = tuple(Document(name, kind, revision, files["evidence/source/" + name])
                         for name, kind, revision in reversed(manifest))
        reinspected = self.inspect(*restored)
        self.assertEqual(reinspected, packet)
        self.assertEqual(reinspected.evidence_id, packet.evidence_id)

    def test_readme_cli_site_is_not_a_weather_station(self):
        output = StringIO()
        with TemporaryDirectory() as root, redirect_stdout(output):
            Path(root, "survey.txt").write_text("Site: Mesa", encoding="utf-8")
            service = build_operations(root=root, provider=OfflineProvider())
            code = main(service, ["inspect", "--sources", "survey.txt", "--project", "campus"])
        self.assertEqual(code, 0, output.getvalue())
        response = json.loads(output.getvalue())
        self.assertEqual((response["status"], response["scope"]), ("ok", "campus"))
        self.assertEqual([(fact["field"], fact["normalized"]) for fact in response["facts"]], [("site", "Mesa")])

    def test_role_titles_survive_other_clause_parsers(self):
        issued = "Issued utility permit\nApproved capacity: 51 kW\nExport limit: 32 kW"
        record = self.record(self.station, self.survey, "Equipment schedule", self.equipment,
                             "Signed owner mandate\nInstruction: Preserve the installed wiring.", issued, self.account)
        packet = self.inspect(record)
        self.assertEqual(packet.batch.diagnostics, ())
        for kind in ("station", "survey", "equipment", "authority", "grid_permit", "settlement"):
            self.assertEqual(packet.document(kind).name, record.name)
        limit, = [fact for fact in packet.batch.facts if fact.field == "export_limit"]
        self.assertEqual(limit.normalized, 32)
        self.assertIn("Issued utility permit", limit.locator)
        self.assert_stable(packet)

    def test_neutral_headings_do_not_issue_instruments_or_confer_a_station(self):
        for heading in ("Project record", "Site record", "Project information"):
            with self.subTest(heading=heading):
                packet = self.inspect(self.record(heading, self.equipment))
                self.assertEqual(packet.batch.diagnostics, ())
                self.assertEqual(packet.documents[0].kind, "equipment")
                with self.assertRaisesRegex(ValueError, "station"):
                    packet.site()
                named = self.inspect(self.record(heading, "Site: High Arbor", self.equipment))
                self.assertEqual(named.batch.diagnostics, ())
                self.assertEqual([fact.normalized for fact in named.batch.facts if fact.field == "site"], ["High Arbor"])
                with self.assertRaisesRegex(ValueError, "station"):
                    named.site()
                self.assert_stable(named)
                unknown = self.inspect(self.record(heading, self.equipment, "Unreviewed override: yes"))
                self.assertIn("unknown_material_clause", str(unknown.batch.diagnostics))
                unsigned = self.mandate.replace("Signed by: B. Rivera\n", "")
                for proof in ("Signed by: Unrelated signer", self.equipment + "\nSigned: yes"):
                    crossing = self.inspect(self.record(unsigned, heading, proof))
                    self.assertTrue(crossing.batch.diagnostics)
                    self.assertNotIn("authorization", {fact.field for fact in crossing.batch.facts})
                self.assertTrue(self.inspect(self.source(heading)).batch.diagnostics)

    def test_station_and_plane_elevations_need_distinct_anchors(self):
        for sections in ((self.station, self.survey), (self.survey, self.station)):
            packet = self.inspect(self.record("Project record", *sections))
            self.assertEqual(packet.batch.diagnostics, ())
            self.assertEqual(packet.site().altitude, 305.0)
            field, = [fact for fact in packet.batch.facts if fact.field == "geometry"]
            self.assertEqual(json.loads(field.normalized)["elevation_m"], 4.0)
        missing = self.station.replace("Elevation: 305 m\n", "")
        misplaced = self.survey.replace("Field survey", "Field survey\nElevation: 305 m")
        for sections in ((missing, self.survey), (missing, misplaced),
                         ("Elevation: 305 m", missing, self.survey),
                         (self.station, self.survey.replace("Elevation: 4 m", "Station elevation: 4 m"))):
            with self.subTest(sections=sections):
                self.assertTrue(self.inspect(self.record(*sections)).batch.diagnostics)

    def test_standard_channels_check_every_station_row_in_a_local_year(self):
        data = self.readings().data
        station = self.station_id.encode()
        series = extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600, station_id=self.station_id)
        start = self.start.replace(tzinfo=timezone(timedelta(minutes=330)))
        self.assertEqual(series.timestamps_utc, tuple(range(int(start.timestamp()), int(start.timestamp()) + 31536000, 3600)))
        self.assertEqual(series.source_sha256, sha256(data).hexdigest())
        self.assertEqual(series.wind_m_s, tuple(hour % 5 for hour in range(8760)))
        self.assertEqual((series.ghi_w_m2[-1], series.dhi_w_m2[-1], series.temperature_c[-1]), (23, 2, 17))
        prefix, _, suffix = data.rpartition(station)
        for invalid in (b"", station.lower(), b"Relocated"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "line 8761: station_id"):
                extract_weather(prefix + invalid + suffix, utc_offset_minutes=330, cadence_seconds=3600)
        with self.assertRaisesRegex(ValueError, "station_id"):
            extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600, station_id=self.identifier())

    def test_custom_legend_cannot_reassign_units_identity_or_clock(self):
        text = (f"Station ID {self.station_id}; UTC offset +330 minutes.\n"
                "Clock = interval start YYYY-MM-DD HH:MM; Node = station ID; "
                "Flux = horizontal global W/m2; Sensor = ambient degC; Vane = wind m/s.")
        legend = extract_weather_legend(text.encode())
        for raw, minutes in (("UTC+1", 60), ("+05:30", 330), ("-90 min", -90)):
            alternate = extract_weather_legend(text.replace("+330 minutes", raw).encode())
            self.assertEqual(alternate.utc_offset_minutes, minutes)
        for raw in ("-00:00", "+01:60", "UTC+15", "60", "UTC+1.5"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "offset"):
                extract_weather_legend(text.replace("+330 minutes", raw).encode())
        data = f"Clock,Node,Sensor,Vane,Flux\n{self.start:%Y-%m-%d} 00:00,{self.station_id},8,0,14".encode()
        result = extract_weather(data, utc_offset_minutes=330, cadence_seconds=3600, channel_legend=legend)
        self.assertEqual(result.wind_m_s, (0,))
        for changed in (data.replace(b"Flux", b"Power"), data.replace(self.station_id.encode(), b"Wrong"),
                        data.replace(b"00:00", b"00:00+06:00")):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                extract_weather(changed, utc_offset_minutes=330, cadence_seconds=3600, channel_legend=legend)
        with self.assertRaisesRegex(ValueError, "offset"):
            extract_weather(data, utc_offset_minutes=0, cadence_seconds=3600, channel_legend=legend)

    def test_ambiguous_joins_and_noncanonical_station_bytes_block(self):
        metadata = Document(self.identifier(), "station", "R5", domain.canonical_bytes(self.location))
        weather = self.readings(2)
        for documents in ((weather,), (metadata, replace(metadata, name=self.identifier()), weather),
                          (metadata, weather, replace(weather, name=self.identifier())),
                          (replace(metadata, data=metadata.data + b"\n"), weather)):
            with self.subTest(names=[item.name for item in documents]):
                packet = self.inspect(*documents)
                self.assertTrue(packet.batch.diagnostics)
                with self.assertRaises(ValueError):
                    packet.weather()

    def test_station_survey_and_equipment_keep_original_bytes_locators_and_calendar(self):
        series = self.readings()
        record = self.record(self.station, f"Weather file: {series.name}", self.survey, self.equipment)
        packet = self.inspect(series, record)
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual(packet.site(), self.location)
        self.assertEqual(packet.weather().source_sha256, sha256(series.data).hexdigest())
        self.assertEqual(len(packet.weather().timestamps_utc), 8760)
        self.assertEqual(len(packet.batch.sources), 2)
        self.assertEqual(packet.document("station"), packet.document("composite"))
        self.assertEqual(packet.document("survey").data, record.data)
        self.assertEqual(packet.document("equipment").revision, "R8")
        self.assertEqual(packet.document("station").source(self.scope).sha256, sha256(record.data).hexdigest())
        facts = packet.batch.facts
        self.assertTrue(all(fact.source_id == record.name and fact.revision == "R8" for fact in facts))
        self.assertEqual({fact.normalized for fact in facts if fact.field == "equipment"}, {"Canopy-502", "Moss-25"})
        geometry, = [fact for fact in facts if fact.field == "geometry"]
        self.assertEqual(json.loads(geometry.normalized)["elevation_m"], 4.0)
        self.assertIn("line:", geometry.locator)
        self.assertNotIn("total_quantity", {fact.field for fact in facts})
        self.assertEqual(packet, self.inspect(record, series))
        self.assert_stable(packet)

    def test_binding_never_guesses_calendar_coordinates_or_filename(self):
        readings = self.readings()
        for field in ("Latitude", "Longitude", "UTC offset", "Calendar year", "Cadence", "Interval convention", "Station ID"):
            text = "\n".join(line for line in self.station.splitlines() if not line.startswith(field + ":"))
            with self.subTest(field=field):
                packet = self.inspect(self.record(text, self.equipment), readings)
                self.assertTrue(packet.batch.diagnostics)
                self.assertNotIn("missing_coverage", str(packet.batch.diagnostics))
                with self.assertRaises(ValueError):
                    packet.weather()
        incomplete = self.inspect(self.record(self.station), self.readings(2))
        self.assertIn("missing_coverage", str(incomplete.batch.diagnostics))
        wrong = self.inspect(self.record(self.station, "Weather file: Elsewhere.dat"), readings)
        self.assertTrue(wrong.batch.diagnostics)
        self.assertNotIn("missing_coverage", str(wrong.batch.diagnostics))

    def test_custom_channel_join_reinspects_original_names_and_rejects_two_legends(self):
        names = [self.identifier() for index in range(6)]
        units = ("wind m/s", "horizontal diffuse W/m2", "station ID", "ambient degC",
                 "interval start YYYY-MM-DD HH:MM", "horizontal global W/m2")
        channels = "; ".join(f"{name} = {unit}" for name, unit in zip(names, units))
        legend = self.source(f"Weather legend\nStation ID {self.station_id}; UTC offset +330 minutes.\n{channels}.")
        rows = self.readings().data.partition(b"\n")[2]
        readings = self.source("|".join(names) + "\n" + rows.decode(), "csv")
        station = self.record(self.station, self.equipment)
        packet = self.inspect(readings, legend, station)
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual(packet.weather().source_sha256, sha256(readings.data).hexdigest())
        self.assert_stable(packet)
        ambiguous = self.inspect(station, readings, legend, replace(legend, name=self.identifier()))
        self.assertIn("ambiguous", str(ambiguous.batch.diagnostics))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            ambiguous.weather()
        prefix, _, suffix = readings.data.rpartition(self.station_id.encode())
        shifted = replace(readings, data=prefix + b"OtherStation" + suffix)
        self.assertIn("station_id", str(self.inspect(station, shifted, legend).batch.diagnostics))

    def test_mandate_permit_and_settlement_share_only_project_and_revision(self):
        parts = [self.account, self.permit, self.mandate]
        self.random.shuffle(parts)
        record = self.record(*parts)
        packet = self.inspect(record)
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual(len(packet.batch.sources), 1)
        self.assertEqual(packet.document("composite").data, record.data)
        facts = {fact.field: fact for fact in packet.batch.facts}
        self.assertEqual(facts["export_limit"].normalized, 44)
        self.assertEqual(facts["approved_capacity"].normalized, 65)
        self.assertEqual(facts["tariff"].normalized, .064)
        self.assertIn("Metro Utility", facts["export_limit"].locator)
        self.assertNotIn("B. Rivera", facts["export_limit"].locator)
        self.assertIn("B. Rivera", facts["authorization"].locator)
        self.assertNotIn("Metro Utility", facts["authorization"].locator)
        self.assert_stable(packet)

    def test_invoice_does_not_issue_a_permit_or_sign_an_owner_instruction(self):
        invoice = "Electricity invoice\nIssued by: Valley Billing\nAccount: R51\nPeriod: 2027\nImport rate: 142 EUR/MWh"
        packet = self.inspect(self.record(self.mandate, self.permit, invoice))
        self.assertEqual(packet.batch.diagnostics, ())
        price, = [fact for fact in packet.batch.facts if fact.field == "tariff"]
        self.assertEqual((price.normalized, price.model_column), (.142, "tariff:import:EUR"))
        self.assertEqual(price.source_id, packet.document("composite").name)
        unsigned = self.mandate.replace("Signed by: B. Rivera\n", "")
        unissued = self.permit.replace("Issued by: Metro Utility\n", "")
        blocked = self.inspect(self.record(unsigned, unissued, invoice))
        self.assertTrue(blocked.batch.diagnostics)
        self.assertFalse({"authorization", "export_limit"} & {fact.field for fact in blocked.batch.facts})

    def test_contradictory_revisions_remain_cited_and_reinspectable(self):
        record = self.record(self.permit, self.mandate, "Revision: R9")
        packet = self.inspect(record)
        self.assertIn(record.name, str(packet.batch.diagnostics))
        self.assertIn("conflicting", str(packet.batch.diagnostics))
        self.assertFalse(packet.batch.facts)
        self.assert_stable(packet)

    def test_unissued_facets_unknowns_and_ambiguous_signatures_stay_blocked(self):
        unsigned = self.mandate.replace("Signed by: B. Rivera\n", "")
        unissued = self.permit.replace("Issued by: Metro Utility\n", "")
        for parts, field in (((unsigned, self.permit), "authorization"), ((self.mandate, unissued), "export_limit"),
                             (("Signed by: Arbitrary", unsigned, unissued), "authorization")):
            with self.subTest(field=field):
                packet = self.inspect(self.record(*parts))
                self.assertTrue(packet.batch.diagnostics)
                self.assertNotIn(field, {fact.field for fact in packet.batch.facts})
        for extra in ("Unknown switch: automatic", "Project: Foreign", "Status: Pending"):
            with self.subTest(extra=extra):
                packet = self.inspect(self.record(extra, self.mandate, self.permit, self.survey))
                self.assertTrue(packet.batch.diagnostics)

    def test_register_only_and_matching_or_conflicting_survey_geometry(self):
        register = ("Proposed circuit register\n"
                    "String;Inverter;MPPT;Terminal;Module;Count;Plane;Option;tilt_deg;azimuth_deg;pitch_m\n"
                    f"R3;Cabinet;1;T2;Canopy-502;14;{self.plane};{self.option};16;-82;3")
        source = self.source(register)
        alone = self.inspect(source)
        self.assertEqual(alone.batch.diagnostics, ())
        self.assertNotIn("geometry", {fact.field for fact in alone.batch.facts})
        for axis in ("", f"Option: {self.option}\n"):
            survey = self.record(axis + self.survey)
            with self.subTest(axis=axis):
                packet = self.inspect(survey, source)
                self.assertEqual(packet.batch.diagnostics, ())
                self.assertEqual(packet.topology(False, candidate_id=self.option).strings[0].plane_id, self.plane)
                changed = self.source(register.replace(";16;-82;", ";17;-82;"))
                conflict = self.inspect(changed, survey)
                message = str(conflict.batch.diagnostics)
                for expected in ("tilt_deg", "mismatch", changed.name, survey.name, self.plane):
                    self.assertIn(expected, message)

    def test_repeated_geometry_conflicts_are_concise_and_source_cited(self):
        columns = "String,Inverter,MPPT,Terminal,Module,Count,Plane,tilt_deg,Option"
        rows = [f"X{index},INV,1,T{index},Canopy-502,14,{self.plane},18,{self.option}" for index in range(6)]
        source = self.source("Proposed circuit register\n" + "\n".join([columns, *rows]))
        survey = self.record(self.survey)
        packet = self.inspect(source, survey)
        issue, = packet.batch.diagnostics
        for expected in ("tilt_deg", self.plane, self.option, source.name + ":line:3", survey.name + ":line:"):
            self.assertIn(expected, issue)
        self.assertNotIn(" | ", issue)
        self.assert_stable(packet)
        common = self.source("Proposed circuit register\n" + "\n".join(
            [columns.removesuffix(",Option"), *(row.rsplit(",", 1)[0].replace(",18", ",16") for row in rows)]))
        conflict = self.inspect(common, source)
        mismatch, = conflict.batch.diagnostics
        self.assertIn(source.name, mismatch)
        self.assertIn(common.name, mismatch)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            conflict.topology(False, candidate_id=self.option)
        alternative = self.record(f"Option: {self.option}", self.survey.replace("Tilt: 16", "Tilt: 18"))
        competition = self.inspect(survey, alternative, source)
        self.assertIn("competing common", str(competition.batch.diagnostics))
        self.assertIn(survey.name, str(competition.batch.diagnostics))

    def test_content_routes_reordered_tables_and_components_without_extensions(self):
        tariff = self.source("Rate,Direction\n0.21 EUR/kWh,import\n0.12 EUR/kWh,export")
        panel = self.source("PVObject_=pvModule\nModel=Canopy-502\nEnd of PVObject pvModule", "csv")
        inverter = self.source("PVObject_=pvGInverter\nModel=Moss-25\nEnd of PVObject pvGInverter", "PAN")
        register = self.source("MPPT|State|Plane|Terminal|Inverter|String|Module|Count\n1|Installed|North|A|Box|R1|Canopy-502|14")
        packet = self.inspect(inverter, register, tariff, panel)
        self.assertEqual(packet.batch.diagnostics, ())
        for kind, original in (("PAN", panel), ("OND", inverter), ("installed", register), ("tariff", tariff)):
            self.assertEqual(packet.document(kind).data, original.data)
        self.assertEqual(packet.topology(True).strings[0].module_count, 14)
        self.assert_stable(packet)

    def test_standalone_equipment_and_option_offer_keep_distinct_roles(self):
        equipment = self.record(self.equipment)
        offer = self.source(f"Option,Module model,Inverter model,Capital cost [EUR]\n{self.option},Canopy-502,Moss-25,18600")
        packet = self.inspect(offer, equipment)
        self.assertEqual(packet.batch.diagnostics, ())
        self.assertEqual(packet.document("equipment").data, equipment.data)
        self.assertEqual(packet.document("offers").data, offer.data)
        costs = [fact for fact in packet.batch.facts if fact.field == "capital_cost"]
        self.assertEqual([(fact.normalized, fact.model_column) for fact in costs], [(18600, "candidate=" + self.option)])
        self.assertNotIn("approved_capacity", {fact.field for fact in packet.batch.facts})
        self.assert_stable(packet)
