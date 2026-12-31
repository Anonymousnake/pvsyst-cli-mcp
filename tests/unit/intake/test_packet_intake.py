"""Immutable inspection workflow, semantic equivalence and archive-only replay."""

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from pvsyst_auto import domain
from pvsyst_auto.intake import Document, Station, apply_review, bind_submission, inspect_documents, reconstruct_inspection


def source(name, text, kind="source"):
    return Document(name, kind, "1", text.encode())


def machine():
    station = Station("Hill", 35, 116, 100, 480)
    return (Document("station.json", "station", "1", domain.canonical_bytes(station)),
            source("weather.tsv", "timestamp\tGHI_Wm2\tTamb_C\n2026-01-01 08:00\t240\t15\n"),
            source("load.csv", "timestamp,Load_kW\n2026-01-01 08:00,2\n"),
            source("wiring.csv", "string,plane,module,count,inverter,mppt\nS1,A,M1,12,I1,1\n", "installed"))


def submission():
    def item(name, role, block, body):
        return dict(id=name, instrument=role, at=[dict(block=block)], body=body)

    instruments = [dict(id=role, issuer=role, role=role, state="issued", revision="1", signed=True,
                        at=[dict(block=number)]) for number, role in enumerate(("owner", "grid", "commercial"), 1)]
    claims = [
        item("G", "owner", 1, dict(kind="grant", purpose="design", uses=["launch", "recommend", "quote"],
                                    candidates=["A"], start_limit=2, disposition="grant")),
        item("R", "owner", 1, dict(kind="restrict", subject="P", scope="project", code="study",
                                    prohibited_uses=["construct"])),
        item("L", "grid", 2, dict(kind="grid", field="export_limit", meter="M", direction="export",
                                   value="500", unit="kW")),
        item("T", "commercial", 3, dict(kind="band", account="MAIN", currency="CNY", rate="0.12", direction="import")),
    ]
    return dict(version="bind.v1", instruments=instruments, claims=claims,
                remaining=[dict(state="background", reason="footer", at=[dict(block=4)])])


def packet():
    return inspect_documents("P", (source("业主授权.txt", "同意投运，禁止施工。\n并网限值 500 kW\n电价 0.12\n附注"),))


def review(item):
    return dict(version="review.v1", uses=["recommend", "quote"], method="engineer", verdict="agree",
                proof_ref="signed-record", target_sha256=domain.fingerprint("review-target", item.bundle_id,
                                                                          item.claim_set_sha256,
                                                                          item.disposition_sha256))


def station_claims(read, cadence=900, offset=480):
    number = next(block.block_id for block in read.blocks if block.source_id == "survey.txt")
    anchors = [dict(block=number)]
    instruments = [dict(id=role, issuer=role, role=role, revision="1", state="issued", signed=True, at=anchors)
                   for role in ("owner", "surveyor")]
    values = dict(site="Hill", latitude=35, longitude=116, elevation_m=100, utc_offset_minutes=offset,
                  calendar="standard", cadence_seconds=cadence)
    claims = []
    for field, value in values.items():
        body = dict(kind="datum", field=field, subject="Hill", scope="project", condition="declared", value=value)
        role = "owner" if field == "site" else "surveyor"
        claims.append(dict(id=field, instrument=role, at=anchors, body=body))
    return dict(version="bind.v1", instruments=instruments, claims=claims, remaining=[])


def interval_packet(metadata="", minute="15", load_kind="load"):
    weather = source("met.csv", metadata + "timestamp,GHI_Wm2,Tamb_C\n"
                     "2026-01-01 08:00,200,20\n" + f"2026-01-01 08:{minute},210,21\n")
    load = source("demand.tsv", "timestamp\tLoad_kW\n2026-01-01 08:00\t3\n"
                  f"2026-01-01 08:{minute}\t4\n", load_kind)
    survey = source("survey.txt", "Hill 35,116 100m UTC+8 standard")
    return inspect_documents("P", (survey, weather, load))


class IntervalTests(unittest.TestCase):
    def test_one_whole_block_per_machine_file_with_exact_series(self):
        times = [f"2026-02-01 {hour:02}:00" for hour in range(24)]
        met = "timestamp,GHI_Wm2,Tamb_C\r\n" + "".join(f"{t},{i},12\r\n" for i, t in enumerate(times))
        demand = "timestamp,Load_kW\n" + "".join(f"{t},{i + 1}\n" for i, t in enumerate(times))
        result = inspect_documents("P", (source("met.csv", met), source("demand.csv", demand)))
        self.assertEqual(result.coverage_summary()["machine_decoded"], 2)
        self.assertEqual(len(result.blocks), 2)
        self.assertEqual(len(result.dispositions), 2)
        self.assertEqual(len(result.assets()["evidence/traceability.csv"].splitlines()), 3)
        for doc, block in zip(result.documents, result.blocks, strict=True):
            self.assertEqual((block.locator, block.start_utf8, block.end_utf8), ("document", 0, len(doc.data)))
            self.assertEqual(block.view_sha256, sha256(doc.data).hexdigest())
            self.assertEqual(block.content_sha256, block.view_sha256)
            self.assertEqual(result.block_texts[block.block_id].encode(), doc.data)
        self.assertEqual(result.weather().ghi_w_m2, tuple(range(24)))
        self.assertEqual(result.load().load_kw, tuple(range(1, 25)))
        self.assertEqual(result.load().timestamps_utc, result.weather().timestamps_utc)

    def test_bound_station_recovers_subhourly_data_and_replays_review(self):
        metadata = "#Time Zone,8\n#Time step,15 min\n#Latitude,35\n#Longitude,116\n#Altitude,100\n"
        for kind in ("load", "source"):
            read = interval_packet(metadata, load_kind=kind)
            self.assertTrue(read.holds.prohibits("launch"))
            self.assertEqual(len(read.extraction_gaps), 2)
            self.assertEqual(read.coverage_summary()["machine_decoded"], 2)
            self.assertEqual(read.blocks[-1].block_id, 3)
            self.assertEqual(read.blocks[-1].source_id, "survey.txt")
            bound = bind_submission(read, station_claims(read))
            self.assertEqual(bound.blocks, read.blocks)
            self.assertEqual(bound.block_texts, read.block_texts)
            self.assertEqual(bound.dispositions[:2], read.dispositions)
            self.assertEqual(bound.site(), Station("Hill", 35, 116, 100, 480, "standard", 900))
            self.assertEqual(bound.intake_state, "ready")
            self.assertFalse(bound.extraction_gaps)
            self.assertFalse(bound.holds.holds)
            self.assertEqual([f.normalized for f in bound.batch.facts if f.field == "weather_file"], ["met.csv"])
            start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
            for series in (bound.weather(), bound.load()):
                self.assertEqual(series.cadence_seconds, 900)
                self.assertEqual(series.timestamps_utc, (start, start + 900))
            self.assertEqual(bound.weather().ghi_w_m2, (200, 210))
            self.assertEqual(bound.load().load_kw, (3, 4))
            reviewed = apply_review(bound, review(bound), trusted=True, reviewer_id="engineer")
            replay = reconstruct_inspection("P", reviewed.assets(), trusted_reviews=reviewed.reviews)
            self.assertEqual(replay, reviewed)
            self.assertEqual(replay.assets(), reviewed.assets())

    def test_successful_provisional_clock_is_replaced_and_correctable(self):
        met = source("met.csv", "timestamp,GHI_Wm2,Tamb_C\n2026-01-01 08:00,200,20\n")
        load = source("demand.csv", "timestamp,Load_kW\n2026-01-01 08:00,3\n")
        read = inspect_documents("P", (source("survey.txt", "Station observations"), load, met))
        self.assertFalse(read.extraction_gaps)
        before = read.weather().timestamps_utc[0]
        first = bind_submission(read, station_claims(read, cadence=3600))
        self.assertEqual(first.weather().timestamps_utc, (before - 8 * 3600,))
        self.assertEqual(first.load().timestamps_utc, first.weather().timestamps_utc)
        updated = dict(station_claims(first, cadence=3600, offset=60), corrects=first.evidence_id)
        corrected = bind_submission(first, updated)
        self.assertEqual(corrected.weather().timestamps_utc, (before - 3600,))
        self.assertEqual(corrected.load().timestamps_utc, corrected.weather().timestamps_utc)
        self.assertEqual(corrected.blocks, read.blocks)
        removed = dict(station_claims(corrected), corrects=corrected.evidence_id)
        removed["claims"].pop()
        result = bind_submission(corrected, removed)
        self.assertEqual(result.weather(), read.weather())
        self.assertEqual(result.load(), read.load())
        self.assertEqual(result, reconstruct_inspection("P", result.assets()))

    def test_binding_invalidates_a_provisionally_successful_weather_file(self):
        met = source("met.csv", "#Latitude,36\ntimestamp,GHI_Wm2,Tamb_C\n2026-01-01 08:00,200,20\n")
        read = inspect_documents("P", (met, source("survey.txt", "Hill at latitude 35")))
        self.assertFalse(read.extraction_gaps)
        self.assertTrue(read.weather())
        self.assertIn("weather_file", {f.field for f in read.batch.facts})
        bound = bind_submission(read, station_claims(read, cadence=3600))
        self.assertTrue(bound.holds.prohibits("launch"))
        self.assertEqual(bound.extraction_gaps[0].code, "extraction_gap")
        self.assertEqual(read.blocks, bound.blocks)
        self.assertNotIn("weather_file", {f.field for f in bound.batch.facts})
        with self.assertRaises(ValueError):
            bound.weather()
        self.assertEqual(bound, reconstruct_inspection("P", bound.assets()))

    def test_bound_station_mismatch_keeps_block_and_removes_provisional_observations(self):
        for tag in ("#Latitude,36", "#Longitude,115", "#Altitude,101", "#Time Zone,0", "#Time step,60 min"):
            with self.subTest(tag=tag):
                read = interval_packet(tag + "\n")
                bound = bind_submission(read, station_claims(read))
                self.assertEqual(bound.blocks, read.blocks)
                self.assertEqual(bound.dispositions[:2], read.dispositions)
                self.assertTrue(bound.holds.prohibits("launch"))
                self.assertEqual(bound.intake_state, "blocked")
                self.assertEqual([(g.source_id, g.code) for g in bound.extraction_gaps],
                                 [("met.csv", "extraction_gap")])
                self.assertFalse(any(f.field == "weather_file" for f in bound.batch.facts))
                with self.assertRaises(ValueError):
                    bound.weather()
                self.assertEqual(bound.load().load_kw, (3, 4))
                self.assertEqual(bound, reconstruct_inspection("P", bound.assets()))


class InspectionTests(unittest.TestCase):
    def test_machine_ready_and_no_lazy_decoding(self):
        result = inspect_documents("P", machine())
        self.assertEqual(result.intake_state, "ready")
        self.assertEqual(result.assurance_level, "machine_structured")
        coverage = result.coverage_summary()
        self.assertEqual(coverage["total"], coverage["machine_decoded"])
        self.assertEqual(coverage["documents"], 4)
        with patch("pvsyst_auto.intake.bundle._decode", side_effect=AssertionError), \
                patch("pvsyst_auto.intake.weather.extract_weather", side_effect=AssertionError), \
                patch("pvsyst_auto.intake.registers.extract_circuit_register", side_effect=AssertionError):
            self.assertEqual(result.weather().ghi_w_m2, (240,))
            self.assertEqual(result.weather().timestamps_utc, result.load().timestamps_utc)
            self.assertEqual(result.site(), Station("Hill", 35, 116, 100, 480))
            self.assertEqual(result.document("weather"), machine()[1])
            topology, rows = result.register(True)
            self.assertEqual(topology.strings, tuple(row.assignment for row in rows))
            self.assertTrue(result.assets())
            self.assertTrue(result.disclosure_rows())
        self.assertEqual(result, reconstruct_inspection("P", result.assets()))

    def test_mixed_packet_only_needs_documentary_coverage(self):
        result = inspect_documents("P", (*machine(), *packet().documents))
        self.assertEqual(result.intake_state, "needs_binding")
        count = result.coverage_summary()["machine_decoded"]
        data = submission()
        for row in data["instruments"] + data["claims"] + data["remaining"]:
            row["at"][0]["block"] += count
        result = bind_submission(result, data)
        self.assertEqual(result.intake_state, "ready")
        self.assertEqual(result.coverage_summary()["machine_decoded"], count)
        self.assertEqual(result.coverage_summary()["claimed"], 3)
        self.assertEqual(result.assurance_level, "operator_interpreted")

    def test_register_delta_selects_typed_option_and_all_operand_families(self):
        doc = source("strings.csv", "string,plane,module,count,inverter,mppt\nS1,A,M,12,I1,1", "proposal")
        other = source("other.csv", "string,plane,module,count,inverter,mppt\nS2,A,M,10,I1,1", "proposal")
        read = inspect_documents("P", (*packet().documents, doc, other))
        data = submission()
        for row in data["instruments"] + data["claims"] + data["remaining"]:
            row["at"][0]["block"] += read.coverage_summary()["machine_decoded"]
        socket = dict(inverter="I1", mppt=1, terminal="T")
        operations = [
            dict(op="keep", target="M"), dict(op="set", target="P", field="active", after_value=True),
            dict(op="adjust", target="P", field="tilt", before_value=18, after_value=19, unit="deg"),
            dict(op="replace", target="I1", component_model="I2", component_sha256="1" * 64),
            dict(op="add", target="I3", component_model="I2"),
            dict(op="transfer", target="S1", source_socket=socket, destination_socket=dict(socket, mppt=2)),
            dict(op="disconnect", target="S2"),
            dict(op="resize", target="S3", field="count", before_value=12, after_value=13, unit="count"),
            dict(op="register", target="A", register_source_id="strings.csv"),
            dict(op="lock", target="P", field="pitch"),
        ]
        body = dict(kind="delta", base_type="survey", base_ref="S", operations=operations)
        data["claims"].append(dict(id="D", instrument="owner", at=data["instruments"][0]["at"], body=body, option="A"))
        result = bind_submission(read, data)
        self.assertEqual(result.register(False, candidate_id="A")[0].strings[0].string_id, "S1")
        self.assertEqual(len(result.deltas[0].operations), 10)
        with self.assertRaises(ValueError):
            result.register(False, candidate_id="B")

    def test_documentary_claims_cannot_be_laundered_as_machine_data(self):
        doc = source("operator.claims.json", json.dumps(submission()), kind="machine_structured")
        read = inspect_documents("P", (doc,))
        self.assertEqual(read.assurance_level, "operator_interpreted")
        self.assertEqual(read.intake_state, "needs_binding")
        self.assertEqual(read.granted_uses, ())
        data = submission()
        data["remaining"] = []
        for row in data["instruments"] + data["claims"]:
            row["at"] = [dict(block=1)]
        result = bind_submission(read, data, provenance="machine_structured")
        self.assertEqual(result.assurance_level, "operator_interpreted")
        with self.assertRaises(ValueError):
            bind_submission(read, data, provenance="independently_reviewed")

    def test_language_invariance_with_source_specific_citations(self):
        english = inspect_documents("P", (source("owner.txt", "Launch permitted, no construction.\n"
                                                 "Meter ceiling 500 kW\nTariff 0.12\nFooter"),))
        left, right = [bind_submission(x, submission()) for x in (english, packet())]
        self.assertNotEqual(left.bundle_id, right.bundle_id)
        self.assertNotEqual(left.disclosure_sha256, right.disclosure_sha256)
        self.assertEqual(left.granted_uses, right.granted_uses)
        self.assertEqual(left.tariffs, right.tariffs)
        self.assertEqual(left.holds, right.holds)
        for a, b in zip(left.grants + left.restrictions, right.grants + right.restrictions, strict=True):
            self.assertEqual(a, replace(b, anchors=a.anchors))

        def meaning(item):
            return sorted((f.field, f.normalized, f.unit, f.scope, f.condition, f.applicability, f.model_column)
                          for f in item.batch.facts)

        self.assertEqual(meaning(left), meaning(right))

    def test_disclosure_pagination_and_immutable_history(self):
        data = submission()
        result = bind_submission(packet(), data)
        data["claims"][0]["body"]["uses"].clear()
        self.assertTrue(result.submission_records[0]["claims"][0]["body"]["uses"])
        with self.assertRaises(TypeError):
            result.submission_records[0]["claims"][0]["id"] = "new"
        rows = result.disclosure_rows()
        self.assertEqual(rows[0]["text"], "同意投运，禁止施工。")
        self.assertEqual(rows[0]["restrictions"][0]["claim_id"], "R")
        self.assertEqual(rows[3]["disposition"], "background")
        first, cursor = result.paged_blocks(limit=2)
        second, end = result.paged_blocks(cursor=cursor)
        self.assertIsNone(end)
        self.assertEqual([row["block"] for row in first + second], [1, 2, 3, 4])
        size = len(json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(result.paged_blocks(max_bytes=size)[0], first)
        with self.assertRaises(ValueError):
            packet().paged_blocks(cursor=cursor)
        for invalid in (dict(limit=0), dict(max_bytes=10), dict(cursor="2")):
            with self.assertRaises(ValueError):
                result.paged_blocks(**invalid)

    def test_unresolved_and_blocking_gaps_survive_binding(self):
        data = submission()
        data["remaining"][0]["state"] = "unresolved"
        blocked = bind_submission(packet(), data)
        self.assertTrue(blocked.holds.prohibits("launch"))
        self.assertEqual(blocked.intake_state, "blocked")
        self.assertEqual(blocked.coverage_summary()["unresolved"], 1)
        clear = bind_submission(packet(), submission())
        self.assertNotEqual(clear.disclosure_sha256, blocked.disclosure_sha256)
        gap = inspect_documents("P", (*packet().documents, source("Appendix.docx", "opaque")))
        self.assertTrue(bind_submission(gap, submission()).holds.prohibits("launch"))

    def test_correction_cannot_erase_prior_restriction(self):
        prior = bind_submission(packet(), submission())
        revised = dict(submission(), corrects=prior.evidence_id)
        del revised["claims"][1]
        with self.assertRaisesRegex(ValueError, "supersession_invalid"):
            bind_submission(prior, revised)

    def test_correction_requires_exact_parent_and_removes_old_review_credit(self):
        prior = bind_submission(packet(), submission())
        reviewed = apply_review(prior, review(prior), trusted=True, reviewer_id="E")
        with self.assertRaises(ValueError):
            bind_submission(reviewed, submission())
        corrected = submission()
        corrected["corrects"] = reviewed.evidence_id
        corrected["claims"][2]["body"]["value"] = 400
        changed = bind_submission(reviewed, corrected)
        self.assertFalse(changed.reviews)
        self.assertEqual(changed.parent_evidence_id, reviewed.evidence_id)
        self.assertNotEqual(changed.claim_set_sha256, prior.claim_set_sha256)
        with self.assertRaises(ValueError):
            apply_review(changed, review(prior))
        self.assertEqual(changed, reconstruct_inspection("P", changed.assets(), trusted_reviews=reviewed.reviews))


class ReconstructionTests(unittest.TestCase):
    def test_trusted_review_target_and_zip_only_replay(self):
        prior = bind_submission(packet(), submission())
        result = apply_review(prior, review(prior), trusted=True, reviewer_id="E")
        for member in ("bundle_id", "claim_set_sha256", "disposition_sha256", "disclosure_sha256"):
            self.assertEqual(getattr(prior, member), getattr(result, member))
        self.assertNotEqual(prior.evidence_id, result.evidence_id)
        self.assertEqual(result.evidence_id, result.ledger.evidence_id)
        self.assertEqual(result.parent_evidence_id, prior.evidence_id)
        archive = BytesIO()
        with ZipFile(archive, "w") as zipped:
            for name, content in result.assets().items():
                zipped.writestr("study/" + name, content)
        with ZipFile(archive) as zipped:
            files = {name: zipped.read(name) for name in zipped.namelist()}
        with self.assertRaisesRegex(ValueError, "review_untrusted"):
            reconstruct_inspection("P", files, "study/evidence/")
        trusted = result.reviews
        with self.assertRaises(ValueError):
            reconstruct_inspection("P", files, "study/evidence/", trusted_reviews=(replace(trusted[0], reviewer_id="X"),))
        self.assertEqual(result, reconstruct_inspection("P", files, "study/evidence/", trusted_reviews=trusted))

    def test_two_reviews_separated_by_a_correction_require_both_proofs(self):
        bound = bind_submission(packet(), submission())
        first = apply_review(bound, review(bound), trusted=True, reviewer_id="E1")
        correction = dict(submission(), corrects=first.evidence_id)
        correction["claims"][2]["body"]["value"] = 420
        changed = bind_submission(first, correction)
        self.assertFalse(changed.reviewed_uses)
        final = apply_review(changed, review(changed), trusted=True, reviewer_id="E2")
        self.assertNotEqual(first.review_target, final.review_target)
        self.assertEqual(final.parent_evidence_id, changed.evidence_id)
        self.assertEqual([record["after"] for record in final.review_records], [1, 2])
        assets = final.assets()
        for incomplete in (first.reviews, final.reviews):
            with self.assertRaisesRegex(ValueError, "review_untrusted"):
                reconstruct_inspection("P", assets, trusted_reviews=incomplete)
        replay = reconstruct_inspection("P", assets, trusted_reviews=first.reviews + final.reviews)
        self.assertEqual(replay, final)
        self.assertEqual(replay.assets(), assets)

    def test_untrusted_review_replay_and_asset_tamper(self):
        item = bind_submission(packet(), submission())
        result = apply_review(item, review(item))
        assets = result.assets()
        self.assertEqual(result, reconstruct_inspection("P", assets))
        for key in assets:
            with self.subTest(key=key), self.assertRaises(ValueError):
                reconstruct_inspection("P", {**assets, key: assets[key] + b" "})
        with self.assertRaises(ValueError):
            reconstruct_inspection("P", {**assets, "evidence/source/extra": b"unused"})
        with self.assertRaises(ValueError):
            reconstruct_inspection("Q", assets)

    def test_xlsx_and_dxf_ring_blocks_with_optional_load(self):
        buf = BytesIO()
        with ZipFile(buf, "w") as zf:
            zf.writestr("xl/workbook.xml",
                        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                        '<sheet name="Data" sheetId="1" r:id="r1"/></sheets></workbook>')
            zf.writestr("xl/_rels/workbook.xml.rels",
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '<Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
            zf.writestr("xl/worksheets/sheet1.xml",
                        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                        '<row r="1"><c r="A1" t="inlineStr"><is><t>Total</t></is></c><c r="B1"><v>52</v></c></row>'
                        '</sheetData></worksheet>')
        dxf = ("0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n"
               "0\nLWPOLYLINE\n8\nEast\n90\n4\n70\n1\n10\n0\n20\n0\n10\n20\n20\n0\n10\n20\n20\n10\n10\n0\n20\n10\n"
               "0\nENDSEC\n0\nEOF\n")
        read = inspect_documents("P", (Document("Roof.dxf", "dxf", "A", dxf.encode()),
                                       Document("Quote.xlsx", "xlsx", "A", buf.getvalue())))
        self.assertIsNone(read.optional_load())
        self.assertEqual([f.field for f in read.batch.facts], ["dxf_ring"])
        self.assertIn("Total\t52", read.block_texts.values())
        self.assertEqual(read.intake_state, "needs_binding")
        with_load = inspect_documents("P", (source("load.csv", "timestamp,Load_kW\n2026-01-01 08:00,2\n2026-01-01 09:00,3\n"),))
        self.assertEqual(with_load.optional_load(), with_load.load())

    def test_geometry_canonicalization_display_name_machine_summary_and_uncovered_hint(self):
        big_csv = "timestamp,Load_kW\n" + "".join(f"2026-01-01 {h:02d}:00,2\n" for h in range(24)) * 20
        doc = Document("勘测记录.txt", "text", "A", "South 几何与原点\n".encode())
        read = inspect_documents("P", (doc, Document("BigLoad.csv", "load", "A", big_csv.encode())))
        rows, _ = read.paged_blocks(limit=10)
        by_name = {row["display_name"]: row for row in rows}
        self.assertIn("勘测记录.txt", by_name)
        self.assertIn("machine_decoded:", by_name["BigLoad.csv"]["text"])
        geom_raw = json.dumps({"family": "fixed_ground", "tilt_deg": 20, "azimuth_deg": 0, "width_m": 18.1,
                               "depth_m": 20, "elevation_m": 0.8, "pitch_m": 10, "module_width_m": 1,
                               "module_length_m": 1.8, "columns": 18, "rows": 3, "wiring_loss": 0.015, "mismatch": 0.01})
        sub = dict(version="bind.v1",
                   instruments=[dict(id="S", role="surveyor", issuer="Sur", revision="A", state="issued", signed=True,
                                     at=[dict(block=by_name["勘测记录.txt"]["block"])])],
                   claims=[
                       dict(id="G", instrument="S", at=[dict(block=by_name["勘测记录.txt"]["block"])],
                            body=dict(kind="datum", field="geometry", subject="South", scope="plane",
                                      condition="declared", value=geom_raw)),
                       dict(id="O", instrument="S", at=[dict(block=by_name["勘测记录.txt"]["block"])],
                            body=dict(kind="datum", field="plane_origin", subject="South", scope="plane",
                                      condition="declared", value="[0, 0]")),
                   ], remaining=[])
        bound = bind_submission(read, sub)
        g_fact, = [f for f in bound.batch.facts if f.field == "geometry"]
        self.assertIn('"type":"Field"', g_fact.normalized)
        bad = dict(sub, claims=[dict(sub["claims"][0], at=[dict(block=by_name["勘测记录.txt"]["block"], quote="South")])])
        with self.assertRaisesRegex(ValueError, "uncovered '几何与原点'"):
            bind_submission(read, bad)

    def test_missing_inputs_collect_independent_documents_and_survey(self):
        from pvsyst_auto.service import collect_missing_inputs

        empty = collect_missing_inputs(family="ci_roof", purpose="as_built")
        asks = {row["key"]: row["ask_user"] for row in empty}
        self.assertEqual(list(asks), sorted(("study_scope", "module_pan", "inverter_ond", "station", "weather",
                                            "wiring", "geometry", "total_quantity", "grid_permit", "owner_grant",
                                            "roof_authority")))
        self.assertIn("installed", asks["wiring"])
        self.assertIn("module_length_m", asks["geometry"])
        read = inspect_documents("P", (*machine(), source("note.txt", "pending"), source("bad.xlsx", "invalid")))
        keys = {row["key"] for row in collect_missing_inputs(read, purpose="as_built")}
        self.assertTrue({"document_binding", "extraction_gap", "total_quantity", "owner_grant"} <= keys)
        self.assertFalse(keys & {"station", "weather", "wiring", "load", "tariff", "roof_authority"})

    def test_investment_questions_preserve_zero_reference_and_registry_hints(self):
        from pvsyst_auto.service import collect_missing_inputs

        sub = submission()
        sub["claims"][0]["body"].update(candidates=["A", "B"], reference_candidate="A", objective="incremental_npv",
                                        uses=["launch", "compare"])
        for field in ("incremental_cost", "incremental_opex"):
            body = dict(kind="datum", field=field, scope="commercial", subject="P", condition="declared", value=0)
            sub["claims"].append(dict(id=field, option="A", instrument="commercial", at=[dict(block=3)], body=body))
        bound = bind_submission(packet(), sub)
        rows = collect_missing_inputs(bound, comparison=True, candidate_ids=("B", "A"), budget=1)
        index = {(r["key"], r.get("candidate_id")): r for r in rows}
        self.assertEqual(len(index), len(rows))
        for field in ("import_rate", "grid_permit", "owner_grant", "candidate"):
            self.assertNotIn((field, None), index)
        for field in ("export_rate", "settlement_boundary", "discount_rate", "valuation_date", "study_years"):
            self.assertNotIn("launch", index[field, None]["required_for"])
        self.assertIn("role=owner, scope=commercial", index["study_years", None]["ask_user"])
        self.assertEqual(index["start_budget", None]["required_for"], ("compare", "recommend"))
        for field in ("offer", "currency", "capital_cost", "annual_opex", "issue_date", "valid_until", "offer_status"):
            self.assertNotIn((field, "A"), index)
            self.assertIn((field, "B"), index)
        self.assertIn(("degradation", "A"), index)
        sub["claims"][-1]["body"]["unit"] = "USD"
        with self.assertRaisesRegex(ValueError, 'incompatible_units.*role=commercial.*unit="currency/year"'):
            bind_submission(packet(), sub)
