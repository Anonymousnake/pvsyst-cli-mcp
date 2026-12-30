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
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.bootstrap import OfflineProvider, build_operations
from pvsyst_auto.intake import authority, equipment, offers, sheets, station, survey
from pvsyst_auto.intake.packet import Document, Station, inspect_documents
from pvsyst_auto.intake.tokens import Token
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

    def test_composite_clock_and_channel_prose_reach_only_the_station_reader(self):
        clock = f"Fixed UTC+05:30 without daylight saving, hourly intervals starting {self.start.year}-01-01"
        wind = "The logger maps WindVel in m/s"
        hazard = "An undocumented safety interlock trips the logger"
        for title in ("Station metadata", "Site record"):
            with self.subTest(title=title):
                metadata = self.station.replace("Station metadata", title)
                source = self.record(metadata, clock + "; " + wind + ".", hazard + ".", self.survey)
                with patch.object(station, "metadata", wraps=station.metadata) as read_station, \
                        patch.object(survey, "survey", wraps=survey.survey) as read_survey:
                    packet = self.inspect(source)
                self.assertEqual(packet.document("station"), packet.document("survey"))
                read_station.assert_called_once()
                read_survey.assert_called_once()
                station_entries = read_station.call_args.args[1]
                survey_entries = read_survey.call_args.args[1]
                for fragment in ("UTC+05:30", "WindVel", hazard):
                    self.assertIn(fragment, str(station_entries))
                    self.assertNotIn(fragment, str(survey_entries))
                line = len(metadata.splitlines()) + 4
                self.assertTrue(any("unknown_material_clause" in issue and source.name in issue and f"line:{line}:" in issue
                                    for issue in packet.batch.diagnostics), packet.batch.diagnostics)
                self.assert_stable(packet)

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

    def test_station_readers_receive_only_a_unique_original_weather_series(self):
        location = self.record(self.station, self.survey)
        series = self.readings(2)
        metadata, site = station.metadata, station.site
        captures = []

        def read_metadata(book, entries, *, weather_data=None):
            captures.append((book.source.source_id, weather_data))
            return metadata(book, entries)

        def read_site(item, scope, *, entries=None, weather_data=None):
            captures.append((item.name, weather_data))
            return site(item, scope, entries=entries)

        with patch.object(station, "metadata", read_metadata):
            packet = self.inspect(series, location)
        self.assertEqual(captures[0], (location.name, series.data))
        self.assertIn("missing_coverage", str(packet.batch.diagnostics))
        with patch.object(station, "site", read_site):
            self.assertEqual(packet.site(), self.location)
        self.assertEqual(captures[-1], (location.name, series.data))
        for extra in ((), (series, replace(series, name=self.identifier())),
                      (series, replace(location, name=self.identifier()))):
            with self.subTest(count=len(extra)), patch.object(station, "metadata", read_metadata):
                captures.clear()
                self.inspect(location, *extra)
                self.assertTrue(captures)
                self.assertTrue(all(data is None for name, data in captures))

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

    def test_correspondence_routes_with_or_without_a_manifest_revision(self):
        memo = (f"Signed allocation memo\nProject: {self.scope}\nIssuer: Estuary Owner\nSigned by: Mira Bell\n"
                "Year end bookkeeping follows. Weather file supplied separately.\n"
                "Comparison is permitted even if observed clipping is zero for asset renewal.")
        section = (f"Roof section survey\nProject: {self.scope}\nPlane: {self.plane}\nRoof section: Arcade\n"
                   "Study only authority: Approved for sensitivity analysis\nSigned by: Ari Grey")
        mandate = (f"Owner decision for project {self.scope}\nSigned by: Cleo Poe\nSite access is scheduled.\n"
                   "Compare options reed and elm. Use reed as the reference.\nMaximize annual energy. At most 2 starts.")
        for revision in ("unversioned", "L3"):
            with self.subTest(revision=revision):
                documents = tuple(replace(self.source(text), revision=revision) for text in (memo, section, mandate))
                packet = self.inspect(*documents)
                self.assertEqual(packet.batch.diagnostics, ())
                roles = {item.name: (item.kind, item.revision) for item in packet.documents}
                self.assertEqual([roles[item.name] for item in documents],
                                 [("authority", revision), ("survey", revision), ("authority", revision)])
                fields = {fact.field for fact in packet.batch.facts}
                self.assertTrue({"authorization", "zero_loss_comparison_basis", "study_only_authority"} <= fields)
                self.assertFalse({"site", "weather_file"} & fields)
                roof, = [fact for fact in packet.batch.facts if fact.field == "roof_section"]
                self.assertEqual((roof.applicability, roof.normalized), (self.plane, "Arcade"))
                with self.assertRaisesRegex(ValueError, "station"):
                    packet.document("station")
                self.assert_stable(packet)

    def test_site_declaration_does_not_change_the_primary_document_kind(self):
        for kind, body, field in (("authority", self.mandate, "authorization"),
                                  ("grid_permit", self.permit, "export_limit"),
                                  ("survey", self.survey, "geometry")):
            for revision in ("unversioned", "J2"):
                with self.subTest(kind=kind, revision=revision):
                    source = self.source(f"Project: {self.scope}\nSite: Basin Walk\n{body}")
                    packet = self.inspect(replace(source, revision=revision))
                    self.assertEqual(packet.batch.diagnostics, ())
                    self.assertEqual((packet.documents[0].kind, packet.documents[0].revision), (kind, revision))
                    self.assertEqual(packet.document(kind), packet.document("site"))
                    self.assertIn(field, {fact.field for fact in packet.batch.facts})
                    site, = [fact for fact in packet.batch.facts if fact.field == "site"]
                    self.assertEqual((site.normalized, site.source_id), ("Basin Walk", source.name))
                    self.assert_stable(packet)

    def test_standalone_correspondence_forms_route_without_granting_authority(self):
        headings = {"certificate": ("Independent tolerance note", "Uncertainty declaration"),
                    "authority": ("Revision notice", "Owner allocation report", "Allocation memorandum"),
                    "survey": ("Rooftop section record", "Roof section survey statement"),
                    "grid_permit": ("Utility export memo", "Distribution utility letter", "Commissioning notice")}
        for kind, titles in headings.items():
            for title in titles:
                with self.subTest(title=title):
                    packet = self.inspect(self.source(f"{title}\nProject: {self.scope}"))
                    self.assertEqual(packet.documents[0].kind, kind)
                    self.assertFalse(packet.batch.facts)
                    self.assertTrue(packet.batch.diagnostics)

    def test_banner_project_mentions_bind_without_overriding_explicit_scope(self):
        for suffix in (f"Mill Wharf ({self.scope})", f"[{self.scope}]", self.scope):
            with self.subTest(suffix=suffix):
                heading = "Owner mandate — " + suffix
                text = f"{heading}\nSigned by: Tay Finn\nCompare options ruby and jet."
                mention = Token(self.scope, f"line:1:char:{heading.index(self.scope) + 1}")
                with patch.object(sheets, "project_mentions", return_value=(mention, mention), create=True) as mentions:
                    packet = self.inspect(self.source(text))
                    mentions.assert_called_with(text)
                    self.assertEqual(packet.batch.diagnostics, ())
                    instruction, = [fact for fact in packet.batch.facts if fact.field == "authorization"]
                    self.assertIn(mention.locator, instruction.locator)
                    self.assert_stable(packet)
        foreign = self.identifier()
        heading = f"Owner mandate — Mill Wharf ({foreign})"
        other = Token(foreign, f"line:1:char:{heading.index(foreign) + 1}")
        for declaration in ("", f"Project: {self.scope}\n"):
            text = f"{heading}\n{declaration}Signed by: Tay Finn\nCompare options ruby and jet."
            with self.subTest(declaration=declaration), patch.object(sheets, "project_mentions", return_value=(other,), create=True):
                source = self.source(text)
                packet = self.inspect(source)
                self.assertFalse(packet.batch.facts)
                issue, = packet.batch.diagnostics
                for expected in (source.name, "project_scope_mismatch", other.locator):
                    self.assertIn(expected, issue)

    def test_primary_reader_receives_uncut_prose_and_owns_material_diagnostics(self):
        clause = "A thermal interlock shall trip before restart"
        for kind, module, reader, title in (("authority", authority, "owner", "Owner mandate"),
                                             ("grid_permit", authority, "permit", "Utility permit"),
                                             ("survey", survey, "survey", "Field survey"),
                                             ("settlement", offers, "terms", "Settlement terms")):
            with self.subTest(kind=kind):
                source = self.record(title, "Signed by: Lynn Kim", clause + ".")
                with patch.object(module, reader, wraps=getattr(module, reader)) as read:
                    packet = self.inspect(source)
                self.assertEqual(packet.documents[0].kind, kind)
                read.assert_called_once()
                self.assertIn(clause, [token.value for name, token in read.call_args.args[1]])
                issue = str(packet.batch.diagnostics)
                self.assertIn("unknown_material_clause", issue)
                self.assertIn("line:5", issue)
                self.assertIn(source.name, issue)

    def test_uncertainty_instrument_never_becomes_an_owner_order(self):
        for title in ("Uncertainty Certificate", "Signed Tie Tolerance Certificate", "Independent Uncertainty Statement"):
            for revision in ("unversioned", "T6"):
                with self.subTest(title=title, revision=revision):
                    source = self.source(f"{title}\nProject: {self.scope}\nIssuer: Garnet Labs\nSigned by: Pascal Kerr\n"
                                         "Issue date: 2037-02-12\nUncertainty basis: field instrument repeatability\n"
                                         "Relative tolerance: 0.45 %\nAbsolute tolerance: 61 kWh")
                    with patch.object(equipment, "certificate", wraps=equipment.certificate) as certificate:
                        packet = self.inspect(replace(source, revision=revision))
                    self.assertEqual(packet.document("certificate").revision, revision)
                    certificate.assert_called_once()
                    entries = certificate.call_args.args[1]
                    self.assertEqual(entries[0][1].value, title)
                    self.assertIn(("relative tolerance", "0.45 %"), [(name, token.value) for name, token in entries])
                    self.assertFalse({"authorization", "equipment", "candidate"} & {fact.field for fact in packet.batch.facts})
                    self.assert_stable(packet)

    def test_composite_unowned_conditions_and_ambiguous_evidence_remain_cited(self):
        source = self.record("Interlock: release requires manual reset", "Signed by: A. Linden",
                             self.mandate, self.permit, self.survey, "No construction without review.")
        packet = self.inspect(source)
        issues = packet.batch.diagnostics
        self.assertTrue(any("unknown_material_clause" in issue and "line:3" in issue for issue in issues))
        self.assertTrue(any("ambiguous_material_clause" in issue and "line:4" in issue for issue in issues))
        self.assertTrue(all(source.name in issue for issue in issues))
        instruction, = [fact for fact in packet.batch.facts if fact.field == "authorization"]
        self.assertNotIn("No construction", instruction.raw)
        self.assertNotIn("Linden", instruction.locator)
        self.assert_stable(packet)

    def test_explicit_revision_mismatch_never_falls_back_to_unbound_extraction(self):
        for kind in ("authority", "text", "csv"):
            with self.subTest(kind=kind):
                source = replace(self.record(self.mandate), kind=kind, revision="Z9")
                packet = self.inspect(source)
                self.assertFalse(packet.batch.facts)
                issue, = packet.batch.diagnostics
                for expected in ("revision differs", source.name, "line:2"):
                    self.assertIn(expected, issue)
                self.assert_stable(packet)

    def test_signed_cross_reference_needs_matching_local_identity_not_a_nearby_signature(self):
        provenance = "Site: Loom Court\nIssuer: East Pier Owner\nDocument ID: WR-71\nRevision: M5"
        principal = self.source(f"Project owner mandate\nProject: {self.scope}\n{provenance}\n"
                                "Signed by: Fin Lake\nCompare options ash and oak.")
        memo = (f"Revision memo\n{provenance}\nSigned by: Ina West\n"
                "Independent comparison basis: Compare regardless of observed clipping for maintenance")
        supplement = self.source(memo)
        packet = self.inspect(supplement, principal)
        self.assertEqual(packet.batch.diagnostics, ())
        basis, = [fact for fact in packet.batch.facts if fact.field == "zero_loss_comparison_basis"]
        self.assertEqual(basis.source_id, supplement.name)
        self.assertIn(principal.name, basis.locator)
        self.assertIn("Ina West", basis.locator)
        self.assertNotIn("Fin Lake", basis.locator)
        self.assertEqual(packet, self.inspect(principal, supplement))
        self.assert_stable(packet)
        for before, after in (("M5", "M6"), ("Loom Court", "Loom Quarry"), ("WR-71", "WR-72"),
                              ("East Pier Owner", "Silo Owner"), ("Signed by: Ina West", "")):
            with self.subTest(before=before):
                blocked = self.inspect(principal, self.source(memo.replace(before, after)))
                self.assertTrue(blocked.batch.diagnostics)
                self.assertNotIn("zero_loss_comparison_basis", {fact.field for fact in blocked.batch.facts})

    def test_foreign_claims_cannot_bind_signatures_locations_or_approvals(self):
        unsigned = self.record(self.mandate.replace("Signed by: B. Rivera\n", ""))
        station_record = self.record(self.station.replace("Site: Stone Orchard\n", ""))
        foreign = self.source(f"Owner mandate for project {self.identifier()}\nSigned by: Gray Moss\n"
                              "Site: Larch Yard\nCompare options clover and flax.")
        wrong_permit = replace(self.source(f"Project: {self.identifier()}\n{self.permit}"), revision="X5")
        foreign_record = replace(self.source(f"Project: {self.identifier()}\nApproved capacity: 48 kW", "permit"),
                                 revision="W7")
        local = self.record(self.survey)
        packet = self.inspect(foreign, wrong_permit, foreign_record, unsigned, station_record, local)
        self.assertEqual({fact.source_id for fact in packet.batch.facts}, {local.name})
        failures = [issue for issue in packet.batch.diagnostics if "project_scope_mismatch" in issue]
        self.assertEqual(len(failures), 3)
        for document in (foreign, wrong_permit, foreign_record):
            self.assertTrue(any(document.name in issue and "line:1" in issue for issue in failures))
        self.assertIn("unsigned", str(packet.batch.diagnostics))
        with self.assertRaisesRegex(ValueError, "missing"):
            packet.site()
        self.assert_stable(packet)

    def test_zero_start_review_keeps_meter_and_document_conflicts_alongside_commercial_gap(self):
        review = self.record("Owner mandate", "Signed by: Lea Price", "Site: Loom Court",
                             "Document-only review. Compare options pine and blue.",
                             "Use pine as the reference. Maximize incremental NPV. At most 0 starts.")
        period = "Revenue meter: Junction-Z\nEffective from 2041-01-01 through 2041-06-30."
        permit = self.record("Utility letter", "Issuer: Bay Utility", "Signed by: Reva Hart", "Site: Loom Bank",
                             period, "The utility approves an export limit of 39 kW.")
        controls = self.record("Commissioning letter", "Issuer: Docks Installer", "Signed by: Jon Orr", period,
                               "Controller Fern was saved at 54 kW. Controller Rush was saved at 54000 W.")
        prices = self.source("Option,Capital cost [GBP],Status\npine,0,Firm\nblue,,", "csv")
        documents = [review, controls, prices, permit]
        packet = self.inspect(*documents)
        self.assertEqual([fact.normalized for fact in packet.batch.facts if fact.field == "start_limit"], [0])
        self.assertTrue(any("commercial:" in issue and prices.name in issue for issue in packet.batch.diagnostics))
        self.assertEqual({conflict.code for conflict in packet.conflicts}, {"grid_authority", "missing_identity"})
        conflict, = [conflict for conflict in packet.conflicts if conflict.code == "grid_authority"]
        claims = [fact for fact in packet.batch.facts if fact.fact_id in conflict.candidate_ids]
        self.assertEqual(sorted(fact.normalized for fact in claims), [39, 54, 54])
        self.assertEqual({fact.source_id for fact in claims}, {permit.name, controls.name})
        self.assertIn("Junction-Z", conflict.remedy)
        documents.reverse()
        for iteration in range(5):
            repeated = self.inspect(*documents)
            self.assertEqual(repeated.batch, packet.batch)
            self.assertEqual(repeated.conflicts, packet.conflicts)
            self.assertEqual(repeated.evidence_id, packet.evidence_id)
            self.random.shuffle(documents)
        self.assert_stable(packet)
        for old, new in ((b"Junction-Z", b"Junction-W"), (b"2041", b"2042"), (b"39 kW", b"54 kW")):
            changed = replace(permit, data=permit.data.replace(old, new))
            cleared = self.inspect(review, controls, prices, changed)
            self.assertEqual([conflict.code for conflict in cleared.conflicts], ["missing_identity"])
            self.assertEqual(cleared.batch.diagnostics, packet.batch.diagnostics)
