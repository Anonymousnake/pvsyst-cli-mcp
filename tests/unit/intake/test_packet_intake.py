"""Direct design assembly from typed inputs and short machine-readable samples."""

from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from pvsyst_auto import domain
from pvsyst_auto.intake import Document, inspect_documents, prepare_design
from pvsyst_auto.intake.claims import scalar
from tests.support import plant


def source(name, text, kind="source"):
    return Document(name, kind, "1", text.encode())


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.design = plant.design(roof=True)
        self.inputs = dict(module_snapshot=plant.panel_sample("Mono361").snapshot,
                           inverter_snapshot=plant.inverter_sample("Grid20").snapshot,
                           weather_series=domain.WeatherSeries("c" * 64, (0, 3600), 3600, (0, 75), (10, 11)))

    def decode_sample(self, data, *, kind):
        sample = plant.panel_sample("Mono361") if kind == "PAN" else plant.inverter_sample("Grid20")
        self.assertEqual(data, sample.data)
        return sample.snapshot

    def test_direct_inputs_keep_zero_distinct_from_missing(self):
        wiring = domain.WiringSpec(modules_per_string=18, string_count=3)
        design = replace(self.design, wiring=wiring, unverified_items=("核对排水口",))
        prepared = prepare_design(design, **self.inputs)
        self.assertEqual(prepare_design(prepared.design, **self.inputs), prepared)
        self.assertIsNone(prepared.design.export_limit_kw)
        self.assertEqual((prepared.design.total_quantity, prepared.design.wiring_loss, prepared.design.mismatch),
                         (54, 0.015, 0.02))
        origins = {item.parameter: item for item in prepared.provenance}
        self.assertEqual(origins["grid.export_limit_kw"].source, "default_no_export_cap")
        self.assertEqual(origins["total_quantity"].source, "derived_from_wiring")
        self.assertEqual(origins["wiring_loss"].kind, "system_default")
        self.assertEqual(origins["module"].kind, "user_assumption")
        self.assertIn("核对排水口", prepared.unverified_items)
        self.assertIn("未核验屋面结构荷载与剖面细节", prepared.unverified_items)
        self.assertFalse(prepared.ledger.holds.holds)
        self.assertFalse(any(f.field == "export_limit" for f in prepared.ledger.facts))
        zero = replace(design, export_limit_kw=0, approved_capacity_kw=20, wiring_loss=0, mismatch=0)
        limited = prepare_design(zero, **self.inputs)
        values = {f.field: f.normalized for f in limited.ledger.facts}
        self.assertEqual((values["export_limit"], values["approved_capacity"], values["mismatch"]), (0, 20, 0))
        limit = next(p for p in limited.provenance if p.parameter == "grid.export_limit_kw")
        self.assertEqual((limit.kind, limit.value), ("user_assumption", "0 kW"))
        self.assertEqual(set(prepared.unverified_items) - set(limited.unverified_items),
                         {"未提供并网限电参数，本次按无额外限电计算"})

    def test_mixed_sources_preserve_file_facts_assumptions_and_defaults(self):
        dxf = ("0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n"
               "0\nLWPOLYLINE\n8\nEast\n90\n4\n70\n1\n10\n0\n20\n0\n10\n20\n20\n0\n10\n20\n20\n10\n10\n0\n20\n10\n"
               "0\nENDSEC\n0\nEOF\n")
        plane = domain.GeometrySpec(tilt_deg=12, source_file="Roof.dxf", layer="East")
        design = replace(self.design, site=None, geometry=(plane,))
        docs = (Document("Panel.PAN", "PAN", "A", plant.PANEL), Document("Grid.OND", "OND", "A", plant.INVERTER),
                source("station.json", '{"site":"Hill","latitude":35,"longitude":116,"elevation_m":100,"offset":480}'),
                source("weather.csv", "timestamp,GHI_Wm2,Tamb_C\n2026-01-01 08:00,240,15\n2026-01-01 09:00,250,16"),
                source("load.csv", "timestamp,Load_kW\n2026-01-01 08:00,2\n2026-01-01 09:00,3"),
                source("Roof.dxf", dxf), source("notes.txt", "任意备注，不产生工程事实。"))
        with patch("pvsyst_auto.intake.bundle.codecs.decode_component", side_effect=self.decode_sample):
            result = prepare_design(design, documents=docs)
        self.assertEqual(result.load.timestamps_utc, result.weather.timestamps_utc)
        self.assertEqual(result.design.geometry[0].boundary[2], (20, 10))
        self.assertFalse(result.ledger.holds.holds)
        origins = {item.parameter: item for item in result.provenance}
        for key, name in (("module", "Panel.PAN"), ("inverter", "Grid.OND"), ("weather", "weather.csv"),
                          ("geometry.boundary", "Roof.dxf"), ("site.name", "station.json"), ("load", "load.csv")):
            self.assertEqual((origins[key].kind, origins[key].source), ("document_fact", name))
        self.assertEqual(origins["geometry.tilt_deg"].kind, "user_assumption")
        self.assertEqual(origins["mismatch"].kind, "system_default")
        self.assertEqual(result.ledger, domain.decode_record(domain.encode_record(result.ledger)))

    def test_direct_station_controls_subhourly_csv_and_rejects_misaligned_load(self):
        site = replace(self.design.site, utc_offset_minutes=480, cadence_seconds=900)
        design = replace(self.design, site=site)
        doc = source("met.csv", "timestamp,GHI_Wm2,Tamb_C\n1970-01-01 08:00,1,15\n1970-01-01 08:15,2,16")
        del self.inputs["weather_series"]
        result = prepare_design(design, documents=(doc,), **self.inputs)
        self.assertEqual(result.weather.timestamps_utc, (0, 900))
        load = domain.LoadSeries("d" * 64, (900, 1800), 900, (1, 2))
        with self.assertRaisesRegex(ValueError, "unaligned load"):
            prepare_design(design, documents=(doc,), load_series=load, **self.inputs)

    def test_reordered_register_ignores_notes_and_checks_physical_terminals(self):
        text = ("mppt,note,plane,string,terminal,module,count,inverter\n"
                "1,a,South,S1,A,Mono361,18,I1\n1,b,South,S2,B,Mono361,18,I1")
        doc = source("wiring.csv", text, "installed")
        result = prepare_design(replace(self.design, purpose="as_built"), documents=(doc,), **self.inputs)
        self.assertEqual(result.design.total_quantity, 36)
        self.assertEqual(result.design.wiring.topology.strings[1].string_id, "S2")
        self.assertIn(("S2", "I1", "1", "B"), {fact.endpoint for fact in result.ledger.facts})
        invalid = replace(doc, data=doc.data.replace(b"S2,B", b"S2,A"))
        self.assertTrue(inspect_documents("Mesa", (invalid,)).holds.prohibits("launch"))
        with self.assertRaisesRegex(ValueError, "module quantity mismatch"):
            prepare_design(replace(self.design, total_quantity=35), documents=(doc,), **self.inputs)

    def test_inspection_conflicts_only_on_unequal_measurements(self):
        def ratings(name, value):
            fact = dict(field="rated_power", value=value, unit="W", subject="M", condition="STC", scope="module")
            return source(name + ".spec.json", json.dumps(dict(facts=[fact])))

        note = source("notes.md", "No inferred quantities.\n仅供参考。")
        read = inspect_documents("Mesa", (ratings("a", 361), ratings("b", 361.01), note))
        self.assertEqual((read.intake_state, len(read.ledger.resolved_ids)), ("ready", 2))
        self.assertIn("仅供参考。", read.block_texts.values())
        clash = inspect_documents("Mesa", (ratings("a", 361), ratings("b", 370)))
        self.assertEqual(clash.intake_state, "blocked")
        self.assertEqual(clash.conflicts[0].code, "safety")
        self.assertEqual(clash.ledger.resolved_ids, ())

    def test_tariff_conflict_does_not_block_simulation_or_cite_unrelated_files(self):
        band = dict(account="meter", direction="export", currency="CNY", rate=0.3)
        doc = source("Tariff.json", json.dumps({"bands": [band, dict(band, rate=0.5, start_minute=60)]}))
        prepared = prepare_design(self.design, documents=(doc, source("note.txt", "Memo")), **self.inputs)
        hold, = prepared.ledger.holds.holds
        self.assertEqual(hold.evidence_ids, ("Tariff.json",))
        self.assertNotIn("launch", hold.prohibited_uses)
        rates = [p.value for p in prepared.provenance if p.parameter == "pricing.export_rate"]
        self.assertEqual(rates, ["0.3 CNY/kWh", "0.5 CNY/kWh"])

    def test_supplied_snapshot_cannot_displace_contradictory_file(self):
        doc = Document("panel.PAN", "PAN", "A", plant.PANEL)
        self.inputs["module_snapshot"] = plant.panel_sample("Other").snapshot
        with patch("pvsyst_auto.intake.bundle.codecs.decode_component", side_effect=self.decode_sample):
            with self.assertRaisesRegex(ValueError, "conflicting PAN"):
                prepare_design(self.design, documents=(doc,), **self.inputs)

    def test_measurement_conversion_keeps_units_distinct(self):
        self.assertEqual(scalar("wiring_loss", "1.5", "%"), 0.015)
        self.assertEqual(scalar("export_limit", 500, "W"), 0.5)
        with self.assertRaisesRegex(ValueError, "incompatible_units"):
            scalar("operating_current", 5, "kW")
