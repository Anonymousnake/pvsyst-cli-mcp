"""Native byte codecs exercised through the compiled kernel, without a simulator."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto import domain, verify
from pvsyst_auto.intake import Document, prepare_design
from pvsyst_auto.domain import NativeField
from pvsyst_auto.modeling.electrical import validate_electrical
from pvsyst_auto.modeling.wiring import expand_wiring
from pvsyst_auto.native import catalog
from pvsyst_auto.native.codecs import decode_component, decode_sfi_csv
from pvsyst_auto.native.pvobject import parse_pvobjects
from tests.support.plant import INVERTER, PANEL, design, inverter_sample, panel_sample


class ComponentKernelTests(unittest.TestCase):
    def test_calibrated_pan_and_battery_profiles(self):
        plate = ("Panel", "Lab", 580, 51.5, 14.1, 43.3, 13.4, 2.278, 1.134)
        matrix = ((1000, 25, 580.22), (200, 25, 113.1), (1000, 50, 536.5))
        low = catalog.build_pan_text(*plate, rel_eff_200_pct=-2.5)
        iec = catalog.build_pan_text(*plate, iec61853_matrix=matrix)
        for text, source, gamma in ((low, "low-light 200 W/m2", 0.9695), (iec, "IEC 61853", 0.8872)):
            fields = {f.key: f.raw for f in decode_component(text.encode(), kind="PAN").fields}
            self.assertIn(source + " calibrated", fields["DataSource"])
            self.assertAlmostEqual(float(fields["Gamma"]), gamma, delta=0.001)
        battery = decode_component(catalog.build_btr_text("Rack", "Lab", capacity_ah=100).encode(), kind="BTR")
        self.assertEqual(battery.model, "Rack")
        self.assertIn(NativeField(("pvBattery", "NbCycleMax"), "Point_4", "80,6000"), battery.fields)

    def test_source_samples_match_compiled_component_ratings_and_identity(self):
        samples = (panel_sample("Sable"), panel_sample("Cedar-41", "1.005", "1.790"),
                   panel_sample("Cedar-41", "1.005", "1.790", omit_length=True), panel_sample("Dune-42", "1.500", "1.400"),
                   inverter_sample("Oak-20"), inverter_sample("DeltaPort", roof=True))
        for data, expected in samples:
            with self.subTest(model=expected.model, digest=expected.sha256):
                actual = decode_component(data, kind=expected.kind)
                self.assertEqual(replace(actual, fields=expected.fields), expected)
                keys = {field.key for field in expected.fields} | {"LongApp"}
                self.assertCountEqual([field for field in actual.fields if field.key in keys], expected.fields)

    def test_mixed_encoding_cannot_hide_an_assignment_or_replace_an_identity(self):
        for token in (b"\xef\xbb\xbfNbMPPT=2", b"Model=\xef\xbf\xbd", b"Model=\xc3\xa9\xe9"):
            data = b"PVObject_=pvGInverter\nNbMPPT=12\n" + token + b"\nEnd of pvGInverter"
            with self.subTest(token=token):
                with self.assertRaisesRegex(ValueError, "encoding"):
                    parse_pvobjects(data)
                with self.assertRaisesRegex(ValueError, "encoding"):
                    decode_component(data, kind="OND")

    def test_module_identity_currents_and_original_byte_binding(self):
        text = ("PVObject_=pvModule\r\n  PVObject_Commercial=pvCommercial\r\n"
                "    Model=Énergie A=2\r\n    Imp=99\r\n  End of PVObject pvCommercial\r\n"
                "  ISC=12.400\r\n  Imp = 1.13e1 \r\n  Isc=12.4\r\nEnd of PVObject pvModule\r\n")
        data = text.encode("utf-8-sig")
        snapshot = decode_component(data, kind="PAN")
        self.assertEqual(snapshot.sha256, sha256(data).hexdigest())
        self.assertNotEqual(snapshot.sha256, decode_component(text.encode(), kind="PAN").sha256)
        self.assertEqual(snapshot.model, "Énergie A=2")
        self.assertEqual((snapshot.operating_current_a, snapshot.short_circuit_current_a), (11.3, 12.4))
        self.assertIsNone(snapshot.mppt_count)
        self.assertIsNone(snapshot.terminals_per_mppt)
        self.assertEqual(tuple(field.raw for field in snapshot.fields), ("Énergie A=2", "99", "12.400", "1.13e1", "12.4"))
        with self.assertRaisesRegex(ValueError, "conflicting"):
            decode_component(data.replace(b"Isc=12.4", b"Isc=11.3"), kind="PAN")

    def test_inverter_tracker_and_terminal_counts_are_not_current_multipliers(self):
        data = (b"PVObject_=pvGInverter\nPVObject_Commercial=pvCommercial\nModel=Inverter A\n"
                b"NbMPPT=999\nIscMaxMain=888\nEnd of pvCommercial\nNbMPPT=12\nConverter=TConverter\n"
                b"IDCMax=300\nNbInputs=999\nProfilPIO=TCubicProfile\nIDCMax=1000\nEnd of TCubicProfile\n"
                b"End of TConverter\nNbInputs=24\nIscMaxMain=40\nIscMaxSec=40.0\nEnd of PVObject pvGInverter")
        snapshot = decode_component(data, kind="OND")
        self.assertEqual(snapshot.model, "Inverter A")
        self.assertEqual((snapshot.mppt_count, snapshot.terminals_per_mppt), (12, 2))
        self.assertEqual((snapshot.operating_current_a, snapshot.short_circuit_current_a), (300.0, 40.0))
        self.assertIn(NativeField(("pvGInverter", "Converter", "ProfilPIO"), "IDCMax", "1000"), snapshot.fields)
        explicit = decode_component(data.replace(b"NbMPPT=12", b"IMaxMain=25\nNbMPPT=12"), kind="OND")
        self.assertEqual(explicit.operating_current_a, 25.0)
        self.assertIn(NativeField(("pvGInverter", "Converter"), "IDCMax", "300"), explicit.fields)

    def test_optional_values_and_conflicts_do_not_cross_owners(self):
        data = b"PVObject_=pvGInverter\nNbInputs=3\nConverter=TConverter\nIscMaxMain=36\nEnd of TConverter\nEnd of pvGInverter"
        snapshot = decode_component(data, kind="OND")
        self.assertIsNone(snapshot.terminals_per_mppt)
        self.assertIsNone(snapshot.mppt_count)
        self.assertIsNone(snapshot.operating_current_a)
        self.assertEqual(snapshot.short_circuit_current_a, 36.0)
        for extra in (b"NbInputs=2", b"IscMaxMain=35", b"Converter=bad", b"IMaxSec=25",
                      b"Converter=TConverter\nIDCMax=21\nEnd of TConverter"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                decode_component(data.replace(b"NbInputs=3", extra + b"\nNbInputs=3"), kind="OND")

    def test_distinct_device_and_tracker_limits_survive_without_apportionment(self):
        data = (b"PVObject_=pvGInverter\nNbMPPT=12\nNbInputs=24\nConverter=TConverter\n"
                b"IMaxDC=288\nIDCMax=300\nEnd of TConverter\nIscMaxMain=38\nEnd of pvGInverter")
        partial = (b"PVObject_=pvGInverter\nNbMPPT=2\nNbInputs=2\nNbInputsMain=1\nNbInputsSec=1\n"
                   b"Converter=TConverter\nIMaxDC=38\nEnd of TConverter\nIscMaxMain=20\nIscMaxSec=10\nEnd of pvGInverter")
        ond = decode_component(partial, kind="OND")
        self.assertEqual((ond.operating_current_a, ond.short_circuit_current_a, ond.mppt_limits), (38, None, ()))
        device = decode_component(data, kind="OND")
        self.assertEqual((device.operating_current_a, device.short_circuit_current_a), (288.0, 38.0))
        port = decode_component(data.replace(b"NbInputs=24", b"NbInputs=24\nIMaxMain=26"), kind="OND")
        self.assertEqual(port.operating_current_a, 26.0)
        self.assertEqual([field.raw for field in port.fields], ["12", "24", "26", "288", "300", "38"])
        for conflict in (b"NbMPPT=2", b"IMaxDC=299", b"IDCMax=301", b"IscMaxSec=33"):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, "conflicting"):
                decode_component(data.replace(b"NbInputs=24", b"NbInputs=24\n" + conflict), kind="OND")

    def test_decoded_inverter_total_and_port_limits_reach_electrical_validation(self):
        pan = decode_component(PANEL, kind="PAN")
        data = INVERTER.replace(b"NbMPPT=1", b"NbMPPT=8\n  IMaxMain=20").replace(b"IDCMax=40", b"IDCMax=180")
        devices = (domain.Inverter("unit", "Grid20", 8),)
        for total in (16, 15, 2, 8):
            with self.subTest(total=total):
                ond = decode_component(data.replace(b"NbInputs=3", f"NbInputs={total}".encode()), kind="OND")
                self.assertEqual(ond.mppt_count, 8)
                self.assertEqual((ond.operating_current_a, ond.short_circuit_current_a), (20, 48))
                self.assertEqual([field.raw for field in ond.fields if field.key == "NbInputs"], [str(total)])
                spec = self.project(pan, ond)
                if total % 8:
                    self.assertIsNone(ond.terminals_per_mppt)
                    with self.assertRaisesRegex(ValueError, "NbInputs"):
                        validate_electrical(spec, devices, components=(pan, ond))
                    continue
                self.assertEqual(ond.terminals_per_mppt, total // 8)
                results = validate_electrical(spec, devices, components=(pan, ond))
                failures = [item.detail for item in results if item.status == "hard_infeasible"]
                self.assertEqual(failures, [] if total == 16 else ["terminal count exceeded"] * 8)
                self.assertEqual(sum(item.status == "pass" for item in results), 8 if total == 16 else 0)

    def test_main_and_secondary_trackers_keep_physical_limits(self):
        plate = dict(model="Dual", manufacturer="Lab", pnom_kw=15, vmin_mppt_v=200, vmax_mppt_v=800,
                     vmax_abs_v=1000, mppt_count=2, terminals_per_mppt=4, terminals_secondary=2,
                     imax_total_a=51, imax_mppt_a=33, imax_mppt_secondary_a=18,
                     isc_max_mppt_a=49.5, isc_max_mppt_secondary_a=27)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "Dual.OND"
            path.write_text(catalog.build_ond_text(**catalog.normalize_nameplate("OND", plate)), encoding="utf-8")
            details = catalog.inspect_component_file(path)
            self.assertEqual((details["warnings"], details["total_terminals"]), ([], 6))
            self.assertEqual({key: details[key] for key in plate}, plate)
            inverter = Document(path.name, "OND", "A", path.read_bytes())
        panel = catalog.build_pan_text("P6/72-330", "Lab", 330, 45.8, 9.52, 36.75, 8.98, 1.98, 1, pnom_tol_up_pct=1.5)
        weather = b"timestamp,GHI_Wm2,Tamb_C\n2026-01-01 00:00,240,15\n2026-01-01 01:00,250,16"
        docs = (Document("M.PAN", "PAN", "A", panel.encode()), inverter, Document("w.csv", "weather", "A", weather))
        packet = prepare_design(replace(design(), wiring=domain.WiringSpec(10, string_count=5)), documents=docs)
        replay = prepare_design(packet.design, documents=docs)
        self.assertTrue(any("P6/72-330（.PAN）由铭牌参数自建" in s for s in packet.unverified_items))
        self.assertEqual(next(p.value for p in packet.provenance if p.source == "PAN_PNomTol"), "-0.00375")
        self.assertEqual(replay.provenance, packet.provenance)
        self.assertEqual(verify.direct_input(replay), verify.direct_input(packet))
        limits = domain.InputProvenance("ratings.Dual.mppt_limits", "MPPT1: 4口/33A/49.5A; MPPT2: 2口/18A/27A",
                                         "document_fact", "Dual.OND", "OND Main/Sec")
        self.assertIn(limits, packet.provenance)
        pan, ond = packet.components
        self.assertEqual(ond.mppt_limits, ((4, 33, 49.5), (2, 18, 27)))
        self.assertIsNone(ond.terminals_per_mppt)
        self.assertEqual((ond.operating_current_a, ond.short_circuit_current_a), (18, 27))
        topology, _ = expand_wiring(packet.design, components=packet.components)
        self.assertEqual([s.mppt for s in topology.strings], [1, 1, 1, 2, 2])
        devices = (domain.Inverter("INV1", ond.model, 2),)
        swapped = replace(topology, strings=tuple(replace(s, mppt=3 - s.mppt) for s in topology.strings))
        for layout, expected in ((topology, set()), (swapped, {"INV1:MPPT:2"})):
            spec = self.project(pan, ond, layout)
            results = validate_electrical(spec, devices, components=(pan, ond))
            failures = [f for f in results if f.status == "hard_infeasible"]
            self.assertEqual({f.subject for f in failures}, expected)
            self.assertEqual(any("exceeds 18 A" in f.detail for f in failures), bool(expected))

    def test_aggregate_does_not_hide_asymmetric_or_unpaired_inputs(self):
        pan = decode_component(PANEL, kind="PAN")
        data = INVERTER.replace(b"NbMPPT=1", b"NbMPPT=8")
        for ports in (b"NbInputsMain=2\nNbInputsSec=1", b"NbInputsMain=3", b"NbInputsSec=2"):
            with self.subTest(ports=ports):
                ond = decode_component(data.replace(b"NbInputs=3", b"NbInputs=16\n" + ports), kind="OND")
                self.assertIsNone(ond.terminals_per_mppt)
                self.assertEqual(ond.mppt_limits, ())
                spec = self.project(pan, ond)
                with self.assertRaisesRegex(ValueError, "NbInputs"):
                    validate_electrical(spec, (domain.Inverter("unit", ond.model, 8),), components=(pan, ond))

    @staticmethod
    def project(pan, ond, topology=None):
        if topology is None:
            strings = tuple(domain.StringAssignment(f"S{index}", "rack", pan.model, 12, "unit", index // 2 + 1)
                            for index in range(16))
            topology = domain.Topology("register", strings)
        count = sum(s.module_count for s in topology.strings)
        plane = topology.strings[0].plane_id
        rows = (("site", "site", "farm", "project", "plant"), ("total", "total_quantity", count, "project", "plant"),
                ("pan", "equipment", pan.model, "module", pan.model),
                ("ond", "equipment", ond.model, "inverter", ond.model),
                ("survey", "geometry", "layout", "plane", plane),
                ("wires", "installed_wiring", topology.topology_id, "project", "plant"))
        facts = tuple(domain.CandidateFact(key, f"register:{key}", "register", "A", field, str(value), value,
                                           domain.FIELD_SPECS[field].unit, key,
                                           "installed" if key == "wires" else "declared", subject, scope)
                      for key, field, value, scope, subject in rows)
        source = domain.Source("register", "A", domain.fingerprint("fixture", facts), "a" * 64)
        clear = domain.HoldSet(())
        ledger = domain.EvidenceLedger((source,), facts, "as_built", "plant",
                                       tuple(item.fact_id for item in facts), clear)
        equipment = (domain.Equipment("module", pan.model, pan.sha256, "pan"),
                     domain.Equipment("inverter", ond.model, ond.sha256, "ond"))
        intent = domain.PhysicalIntent("farm", "site", "b" * 64, count, "total", False)
        return domain.ProjectSpec(ledger, "fixed_ground", intent, (domain.Plane(plane, 10, 0, count, "survey"),),
                                  equipment, domain.InstalledWiring(topology, ("wires",)), None, clear)

    def test_project_includes_private_settings_and_interleaved_root_fields(self):
        data = (b"PVObject_=pvProject\nFlags=$001\nPrintSettings=TPrintSettings\nFirstLineOpt=1\nEndTags\n"
                b"PVObject_SitePrj=pvSite\nFlags=$002\nEnd of pvSite\nFlags=$003\nEnd of PVObject pvProject")
        root, settings, site = parse_pvobjects(data)
        self.assertEqual((root.line, root.end_line), (1, 10))
        self.assertEqual(tuple(field.line for field in root.fields), (2, 9))
        self.assertEqual((settings.path, settings.object_type, settings.end_line), ("PrintSettings", "TPrintSettings", 5))
        self.assertEqual((site.path, site.object_type), ("PVObject_SitePrj", "pvSite"))
        snapshot = decode_component(data, kind="PRJ")
        self.assertEqual(tuple(field.raw for field in snapshot.fields), ("$001", "1", "$002", "$003"))
        self.assertEqual(snapshot.fields[1].path, ("pvProject", "PrintSettings"))

    def test_repeated_variant_siblings_and_their_children_remain_distinguishable(self):
        group = (b"PVObject_Sub=pvSubArray\nModel=module\nWiringResistance=TWiringResistance\n"
                 b"Loss=1\nEndTags\nModel=inverter\nEnd of pvSubArray\n")
        data = b"PVObject_=pvVCalcul\n" + group * 2 + b"End of pvVCalcul"
        blocks = parse_pvobjects(data)
        self.assertEqual([(block.line, block.end_line) for block in blocks], [(1, 16), (2, 8), (4, 6), (9, 15), (11, 13)])
        snapshot = decode_component(data, kind="VC0")
        self.assertIsNone(snapshot.model)
        self.assertEqual(tuple(field.raw for field in snapshot.fields), ("module", "1", "inverter") * 2)
        paths = tuple(field.path for field in snapshot.fields)
        self.assertNotEqual(paths[0], paths[3])
        self.assertEqual(paths[1][:-1], paths[0])
        self.assertEqual(paths[4][:-1], paths[3])

    def test_repeated_private_children_of_repeated_parents_keep_local_key_order(self):
        child = b"WiringResistance=TWiringResistance\rLoss=1\rCoeff=2\rLoss=3\rEndTags\r"
        group = b"PVObject_Sub=pvSubArray\r" + child * 2 + b"End of pvSubArray\r"
        data = b"PVObject_=pvVCalcul\rMarker=start\r" + group * 3 + b"Marker=end\rEnd of pvVCalcul"
        blocks = parse_pvobjects(data)
        private = [block for block in blocks if block.object_type == "TWiringResistance"]
        self.assertEqual(len(private), 6)
        for block in private:
            self.assertEqual([field.raw for field in block.fields], ["1", "2", "3"])
        fields = decode_component(data, kind="VC0").fields
        self.assertEqual(len({field.path for field in fields if field.key == "Loss"}), 6)
        self.assertEqual([field.raw for field in fields], ["start", *(["1", "2", "3"] * 6), "end"])

    def test_shading_and_simulation_definitions_preserve_raw_native_tokens(self):
        scene = (b"PVObject_Ombrage=pvShading\nFlags=$00080000\nPVObject_1=pvShdArrayTable\n"
                 b"Point_1=1,2,3\nEnd of PVObject pvShdArrayTable\nEnd of PVObject pvShading")
        shading = decode_component(scene, kind="SHD")
        self.assertEqual(shading.fields[-1], NativeField(("pvShading", "PVObject_1"), "Point_1", "1,2,3"))
        definition = (b"PVObject_=pvSimulFile\nVarIdentWr=viE_Grid,viWindVel,\nUnits=uikW,uiW_m2,\n"
                      b"TypeValW=Hour\nSeparator=$003B\nEnd of TSimulFich")
        sfi = decode_component(definition, kind="SFI")
        self.assertEqual(sfi.fields[0], NativeField(("pvSimulFile",), "VarIdentWr", "viE_Grid,viWindVel,"))
        self.assertEqual(len(sfi.fields), 4)
        self.assertIsNone(sfi.operating_current_a)

    def test_malformed_or_mismatched_documents_fail_closed(self):
        module = b"PVObject_=pvModule\nImp=11\nEnd of pvModule"
        self.assertEqual(len(parse_pvobjects(module + b"\n" + module)), 2)
        for stray in (b"X=1\n" + module, module + b"\nImp=2", module + b"\nImp=2\n" + module,
                      module.replace(b"Imp=11", b"PVObject_Bad=wrong")):
            with self.subTest(stray=stray), self.assertRaises(ValueError):
                parse_pvobjects(stray)
        for data in (b"Imp=11", module + b"\n" + module, module + b"\nImp=12", b"X=1\n" + module,
                     module.replace(b"Imp=11", b"PVObject_Bad=wrong"), module.replace(b"Imp=11", b"Imp="),
                     module.replace(b"Imp=11\n", b""), module.replace(b"pvModule", b"pvGInverter")):
            with self.subTest(data=data), self.assertRaises(ValueError):
                decode_component(data, kind="PAN")
        bad_curve = (b"PVObject_=pvModule\nCurve=TCubicProfile\nPVObject_Sub=pvModule\nImp=11\n"
                     b"End of pvModule\nEnd of TCubicProfile\nEnd of pvModule")
        for data in (b"End of pvModule", b"PVObject_=pvModule", bad_curve, b"PVObject_=pvModule\n" * 65):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    parse_pvobjects(data)
                with self.assertRaises(ValueError):
                    decode_component(data, kind="PAN")


class SfiKernelTests(unittest.TestCase):
    def test_nonzero_values_must_not_underflow_to_observed_zero(self):
        for separator in (b";", b","):
            prefix = (b"date;E_Grid;IL_Pmax\r\n;kWh;kWh\r\n1/1/24 0:0;1;0\r\n;;\r\n"
                      b"1/1/24 1:0;2;").replace(b";", separator)
            for cell in (b"1e-999", b"-1E-324", b"0." + b"0" * 330 + b"1"):
                with self.subTest(separator=separator, cell=cell), self.assertRaisesRegex(ValueError, "underflow"):
                    decode_sfi_csv(prefix + cell)
            for cell, value in ((b"-0E-999", 0.0), (b"0.00", 0.0), (b"4.94e-324", 5e-324), (b"1e-3", 0.001)):
                with self.subTest(separator=separator, cell=cell):
                    self.assertEqual(decode_sfi_csv(prefix + cell)[2], ((1.0, 2.0), (0.0, value)))

    def test_reject_ambiguous_unit_encoding_and_hidden_channel_boundaries(self):
        header = b"date;GlobInc;T_Amb\n"
        row = b"1/1/24 0:0;1;2\n"
        for units in (b";W/m\xc2\xb2;\xb0C", b";W/m\xb2;\xc2\xb0C", b";W/m2;\xef\xbf\xbd",
                      b";W/m2;\xef\xbb\xbfdegC", b";1;2"):
            with self.subTest(units=units), self.assertRaises(ValueError):
                decode_sfi_csv(header + units + b"\n" + row)
        for malformed in (b"\xef\xbb\xbf\x81\n" + header, b"date;GlobInc;T_Amb,WindVel\n", b"date;GlobInc;T_\x1dAmb\n"):
            with self.subTest(header=malformed), self.assertRaises(ValueError):
                decode_sfi_csv(malformed + b";W/m2;degC\n" + row)

    def test_bom_preamble_crlf_and_irregular_axis_return_only_numeric_columns(self):
        data = ("PVsyst\r\n  DATE; T_Amb ;E_Grid;IL_Pmax\r\n;°C;kWh;kWh\r\n"
                "28/02/24 23:45;-1.5;2.03e1;0\r\n29/02/24 00:00;0;3.5;0.25\r\n"
                "29/02/24 00:30;1;4;0\r\n").encode("utf-8-sig")
        self.assertEqual(decode_sfi_csv(data), (
            ("T_Amb", "E_Grid", "IL_Pmax"), ("°C", "kWh", "kWh"),
            ((-1.5, 0.0, 1.0), (20.3, 3.5, 4.0), (0.0, 0.25, 0.0)),
        ))

    def test_comma_sfi_keeps_legacy_and_utf8_unit_spellings(self):
        csv = "résultats\ndate,GlobInc,WindVel\n,W/m²,m/s\n1/1/24 0:0,123.456,0\n"
        for encoding in ("utf-8", "cp1252"):
            with self.subTest(encoding=encoding):
                self.assertEqual(decode_sfi_csv(csv.encode(encoding)), (
                    ("GlobInc", "WindVel"), ("W/m²", "m/s"), ((123.456,), (0.0,)),
                ))

    def test_units_and_names_must_bind_one_to_one_without_swallowing_a_sample(self):
        row = b"01/01/24 00:00;1;2\n"
        for header in (b"date;A;B\n" + row, b"date;A;B\n;kW\n", b"date;A;B\n;kW;\n",
                       b"date;A;B\n;kW;A;A\n", b"date;A;B\n,kW,A\n", b"date;A;A\n;kW;A\n",
                       b"date;A; \n;kW;A\n", b"date;date;B\n;kW;A\n", b"date;A;a\n;kW;A\n",
                       b"\xef\xbb\xbfdate;A;B\n;\xb0C;A\n", b"date;A;B\n;\x81;A\n", b"not_date;A;B\n;kW;A\n"):
            with self.subTest(header=header), self.assertRaises(ValueError):
                decode_sfi_csv(header + row)

    def test_invalid_dates_rows_and_numeric_cells_cannot_be_skipped_or_zero_filled(self):
        header = b"date;E_Grid;IL_Imax\n;kWh;kWh\n"
        prefix = b"01/01/24 00:00;1"
        for suffix in (b"", b";", b"; ", b";NaN", b";Inf", b";1e999", b";bad", b";1;2", b";1_000", b';"3"'):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                decode_sfi_csv(header + prefix + suffix + b"\n")
        for rows in (b"", b"29/02/23 00:00;1;0\n", prefix + b";0\nfooter\n"):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                decode_sfi_csv(header + rows)
