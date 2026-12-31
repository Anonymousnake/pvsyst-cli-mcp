"""Offline round trips from cited survey and hardware records to native bytes."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
from types import SimpleNamespace

from pvsyst_auto import domain
from pvsyst_auto.domain import DeltaOp, Socket
from pvsyst_auto.intake import Station
from pvsyst_auto.modeling.project import Field, approval, field_geometry, placement, solve
from pvsyst_auto.native.compiler import compile_field, verify_scene
from pvsyst_auto.native.conversion import _label_site, _validate_site
from pvsyst_auto.native.materialize import check_inventory
from pvsyst_auto.native.session import NativeWorkspaceSession, compile_native_plan
from pvsyst_auto.native.variant import blocks, lines, own_fields, saved_model, single, site_identifier, value
from tests.support.electrical import SurveyCase
from tests.support.plant import inverter_sample, panel_sample


class FieldCompilationTests(SurveyCase):
    @classmethod
    def setUpClass(cls):
        cls.station = Station("Harbor Mill", 51.7, -2.2, 19, 0, country="GB")
        site = b"Site=Harbor Mill\nTimeZone=0\nEnd of PVObject pvSite\n"
        cls.sit = b"PVObject_=pvSite\n" + site
        cls.met = (b"PVObject_=pvMeteo\nNomF=Station.MET\nSiteM=Harbor Mill\nTimeShiftTotalMin=0\nPasAccum=60\n"
                   b"DateDebF=01/01/27 00:00\nDateFinF=31/12/27 23:00\nPVObject_SiteMet=pvSite\n" + site
                   + b"End of PVObject pvMeteo\n")
        start = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
        stamps = tuple(start + hour * 3600 for hour in range(8760))
        cls.weather = domain.WeatherSeries("8" * 64, stamps, 3600, (415.,) * 8760, (17.,) * 8760)

    def setUp(self):
        super().setUp()
        self.panel = panel_sample("Larch-36")
        self.inverter = inverter_sample("DeltaPort")
        self.fields = {"Yard": Field("fixed_ground", 24, 0, 12.1, 10, 0.6, 6, 1, 1.8, 12, 2, 0.014, 0.008)}
        self.starts = {}
        self.runs = [(f"line-{index}", "Yard", 12, "K1" if index < 2 else "K2", 1) for index in range(4)]
        self.limit = 31.625
        self.permit = 60
        self.sensitivity = set()
        self.option = None

    def roof(self):
        self.inverter = inverter_sample("DeltaPort", roof=True)
        self.fields = {"Loft": Field("ci_roof", 11, 93, 14.1, 5.5, 8, 0, 1, 1.8, 14, 3, 0.012, 0.008),
                       "Canal": Field("ci_roof", 13, -77, 12.1, 8.9, 7, 0, 1, 1.8, 12, 5, 0.012, 0.008)}
        self.starts = {"Canal": (12, 5), "Loft": (40, 13)}
        self.runs = []
        for tag in ("K1", "K2"):
            self.runs.extend([(tag + "-a", "Canal", 12, tag, 1), (tag + "-b", "Canal", 12, tag, 2),
                              (tag + "-c", "Loft", 14, tag, 3)])
        self.runs.extend([("K3-a", "Loft", 14, "K3", 1), ("K3-b", "Canal", 12, "K3", 2)])

    def evidence(self, purpose):
        revision = "R5" if purpose == "revision" else "R4"
        components = self.panel.snapshot, self.inverter.snapshot
        strings = tuple(domain.StringAssignment(run, plane, components[0].model, quantity, device, tracker)
                        for run, plane, quantity, device, tracker in self.runs)
        topology = domain.Topology("Harbor bus", strings)
        facts = []

        def add(key, data, role="project", subject="wharf", condition="declared", column="project"):
            # A wiring-only revision retains the same survey citation.
            identity = domain.fingerprint("survey", subject, data) if key == "geometry" else f"{revision}-{len(facts)}"
            facts.append(domain.CandidateFact(identity, "schedule:" + identity, "works", revision,
                                              key, str(data), data, domain.FIELD_SPECS[key].unit, column,
                                              condition, subject, role))

        add("site", self.station.site)
        if self.permit is not None:
            add("approved_capacity", self.permit, condition="approved")
        if self.limit is not None:
            add("export_limit", self.limit, condition="approved")
        add("authorization", purpose, condition="approved")
        if self.option:
            add("candidate", self.option, condition="approved", column="candidate=" + self.option)
        add("total_quantity", sum(item.module_count for item in strings))
        add("equipment", components[0].model, "module")
        add("equipment", components[1].model, "inverter")
        for plane, field in self.fields.items():
            add("geometry", domain.canonical_bytes(field).decode(), "plane", plane)
            if plane in self.starts:
                add("plane_origin", json.dumps(self.starts[plane]), "plane", plane)
            if plane in self.sensitivity:
                add("study_only_authority", "study-" + plane, "plane", plane, "study_only")
            elif field.family == "ci_roof":
                add("roof_section", "bracing-" + plane, "plane", plane)
        if purpose == "as_built":
            add("installed_wiring", topology.topology_id, condition="installed")
            terminals = {}
            for item in strings:
                port = item.inverter_id, item.mppt
                terminals[port] = terminals.get(port, 0) + 1
                endpoint = [item.string_id, item.inverter_id, str(item.mppt), str(terminals[port])]
                add("installed_wiring", json.dumps(endpoint), condition="installed")
        return tuple(facts), topology, components

    def ledger(self, facts, topology, purpose, parent, operations, *, base=None, state="issued",
               project="wharf", authority="grant"):
        revision = facts[0].revision
        candidate = self.option or "field"
        if base is None:
            base = ("run", parent.run_id) if parent else ("survey", "works")
        objective = "incremental_npv" if self.option else None
        schedule = domain.canonical_bytes((facts, topology, purpose, project, state, candidate, objective,
                                           base, authority, operations))
        digest = sha256(schedule).hexdigest()
        source = domain.Source("works", revision, digest, "9" * 64)
        document = domain.SourceDocument("works", "Works.json", "schedule", revision, digest, "application/json")
        block = domain.SourceBlock(1, "works", revision, digest, "schedule", 0, len(schedule), digest)
        anchors = (domain.Anchor(1, "works", 0, len(schedule), digest, True),)
        owner = domain.Instrument("order", project, "owner", "Harbor Mill", revision, state, state != "unsigned", anchors)
        grant = domain.GrantClaim("grant", "order", project, purpose, "grant", ("launch", "compare", "recommend"),
                                  anchors, start_limit=2, candidates=(candidate,), objective=objective)
        deltas = ()
        if operations:
            deltas = (domain.OptionDeltaSpec("change", candidate, authority, *base, operations, (), anchors),)
        references = (grant.claim_id, *(d.delta_id for d in deltas))
        disposition = domain.BlockDisposition(1, "claimed", 0, len(schedule), references)
        owners = tuple(f.fact_id for f in facts if f.field in ("authorization", "study_only_authority"))
        return domain.EvidenceLedger((source,), facts, purpose, "wharf", owners, tuple(f.fact_id for f in facts),
                                     (), (), (), (), (), domain.HoldSet(()), assurance_level="operator_interpreted",
                                     documents=(document,), blocks=(block,), instruments=(owner,), grants=(grant,),
                                     deltas=deltas, dispositions=(disposition,))

    def compile(self, parent=None, previous=None, operations=(), **terms):
        purpose = "revision" if parent else "design" if self.option else "as_built"
        facts, topology, components = self.evidence(purpose)
        ledger = self.ledger(facts, topology, purpose, parent, operations, **terms)
        policy, model, field, owner = solve(ledger, scope="wharf", purpose=purpose, candidate_id=self.option,
                                            components=components, topology=topology, budget=2, parent=parent,
                                            weather_digest=sha256(self.met).hexdigest(), mapped_wind=False)
        self.assertEqual(policy.ledger, ledger)
        self.assertEqual(field_geometry(ledger, model=model), field)
        origins = placement(model, field)
        compiled = compile_field(model, field, origins, self.station, self.weather, self.met, self.sit,
                                 self.panel.data, self.inverter.data, parent_variant=previous)
        plan = compile_native_plan(model, dependencies=compiled.dependencies, output=compiled.output,
                                   runtime=domain.Runtime("2" * 64, 1), materialization_sha256=compiled.materialization_sha256)
        inputs = dict(compiled.inputs)
        check_inventory(plan, inputs)
        variant = inputs["Field.VC1" if parent else "Field.VC0"]
        observed = saved_model(plan, inputs)
        self.assertEqual(observed.topology.strings, topology.strings)
        self.assertEqual(observed.inverters, model.inverters)
        self.assertEqual(observed.losses, model.losses)
        self.assertEqual(observed.saved_sha256, sha256(variant).hexdigest())
        verify_scene(variant, inputs["Field.SHD"], model, origins)
        study = approval(model, policy, owner, plan, parent)
        return SimpleNamespace(study=study, plan=plan, inputs=inputs, variant=variant, observed=observed, origins=origins)

    @classmethod
    @lru_cache(maxsize=4)
    def readback(cls, contract, grid):
        stamps = cls.weather.timestamps_utc
        series = tuple(domain.IntervalSeries(key, "W/m2" if key == "GlobInc" else "kWh", stamps, (amount,) * 8760)
                       for key, amount in zip(contract.required_variables, (grid, 4., 5., 0., 0., 415.), strict=True))
        totals = tuple(domain.LossObservation(key, 0, 43800) for key in contract.loss_channels)
        return domain.IntervalReadback(contract.source_sha256, contract.sfi_variables, "gregorian", series, totals)

    def receipt(self, compiled, grid=3.):
        readback = self.readback(compiled.plan.output, grid)
        proofs = (domain.VerificationFinding("saved_model", compiled.observed.saved_sha256, "verified"),
                  domain.VerificationFinding("dependencies", domain.fingerprint("native-inventory", compiled.plan.dependencies), "verified"),
                  domain.VerificationFinding("intervals", domain.fingerprint("native-intervals", "6" * 64, readback), "verified"))
        return domain.NativeReceipt(compiled.plan, compiled.study.physical_request_sha256, "7" * 64,
                                    (domain.Attempt("dispatch", "success", "4" * 64),), "6" * 64, compiled.observed,
                                    readback, proofs, compiled.plan.model.holds)

    def test_single_plane_permit_and_injection_are_independent_including_explicit_zero(self):
        for limit in (None, 0., 31.625):
            with self.subTest(limit=limit):
                self.limit = limit
                result = self.compile()
                system = single(lines(result.variant), "pvSystem")
                self.assertEqual(value(system, "Flags"), "$00" if limit is None else "$05000000")
                if limit is None:
                    self.assertNotIn(b"PLimGrid", result.variant)
                else:
                    self.assertEqual(float(value(system, "PLimGrid")), limit)
                    intent = result.plan.model.spec.intent
                    self.assertEqual(result.study.policy.ledger.cite(intent.export_fact_id, "export_limit").normalized, limit)
                self.assertEqual(len(result.origins), 2)
                self.assertAlmostEqual(result.origins[0][1] - result.origins[1][1], 6)
                self.assertNotIn(b"MPPTNode Start;", result.variant)
        self.permit = 39
        with self.assertRaisesRegex(ValueError, "grid_authority"):
            self.compile()

    def test_saved_limit_and_signed_interval_exceedance_on_reuse(self):
        self.limit = 3.5
        result = self.compile()
        for initial, replacement in ((b"PLimGrid=3.5", b"PLimGrid=60"), (b"$05000000", b"$01000000")):
            with self.assertRaisesRegex(ValueError, "grid limit"):
                saved_model(result.plan, {**result.inputs, "Field.VC0": result.variant.replace(initial, replacement)})
        with self.assertRaisesRegex(ValueError, "grid export limit exceeded"):
            self.receipt(result, 3.51)
        for grid in (-5., 3.5):
            receipt = self.receipt(result, grid)
            backend = SimpleNamespace(request=lambda *args, **kwargs: nullcontext(SimpleNamespace(replayed=receipt)))
            with self.subTest(grid=grid):
                NativeWorkspaceSession(backend).run(result.plan, request_id="wharf-check",
                                                    original_request_sha256=receipt.original_request_sha256,
                                                    effective_request_sha256=receipt.effective_request_sha256)

    def test_export_only_permit_below_nameplate_and_zero_round_trip(self):
        self.permit = None
        for limit in (7.25, 0.0):
            with self.subTest(limit=limit):
                self.limit = limit
                result = self.compile()
                self.assertEqual(len(result.observed.inverters), 2)
                system = single(lines(result.inputs["Field.VC0"]), "pvSystem")
                self.assertEqual(value(system, "Flags"), "$05000000")
                self.assertEqual(value(system, "PLimGrid"), str(limit))
                self.assertFalse(any(item.field == "approved_capacity" for item in result.study.policy.ledger.facts))
                self.assertEqual(result.plan.model.spec.intent.export_limit_kw, limit)
                altered = result.variant.replace(b"Flags=$05000000", b"Flags=$00")
                with self.assertRaisesRegex(ValueError, "grid limit mismatch"):
                    saved_model(result.plan, {**result.inputs, "Field.VC0": altered})

    def test_parent_permit_presence_and_value_are_both_frozen(self):
        for permit, limit, changed in ((None, 15., ((40, 15.), (None, 0.), (None, None))),
                                       (60, None, ((None, None), (50, None), (60, 0.))),
                                       (60, 0., ((None, 0.), (60, None), (60, 15.)))):
            self.permit, self.limit = permit, limit
            self.fields["Yard"] = replace(self.fields["Yard"], tilt_deg=24)
            original = self.compile()
            parent = self.receipt(original, grid=0.)
            self.fields["Yard"] = replace(self.fields["Yard"], tilt_deg=22)
            changes = (DeltaOp("adjust", "Yard", "tilt_deg", 24, 22, "deg"), DeltaOp("keep", "wiring"))
            child = self.compile(parent, original.variant, changes)
            self.assertEqual(child.plan.model.spec.intent.export_limit_kw, limit)
            for new_permit, new_limit in changed:
                self.permit, self.limit = new_permit, new_limit
                with self.subTest(before=(permit, limit), after=(new_permit, new_limit)), self.assertRaisesRegex(
                        ValueError, "unapproved AC permit change|unapproved change: export_limit_kw"):
                    self.compile(parent, original.variant, changes)

    def test_scoped_owner_revision_checks_run_survey_and_grant_references(self):
        original = self.compile()
        parent = self.receipt(original)
        prior = parent.execution.model.spec
        self.fields["Yard"] = replace(self.fields["Yard"], tilt_deg=22)
        changes = (DeltaOp("adjust", "Yard", "tilt_deg", 24, 22, "deg"), DeltaOp("keep", "wiring"))
        for base in (("run", parent.run_id), ("survey", "works"), ("survey", "Yard")):
            with self.subTest(base=base):
                child = self.compile(parent, original.variant, changes, base=base)
                self.assertEqual(child.plan.model.spec.parent.spec_id, prior.spec_id)
                self.assertEqual(child.observed.topology.strings, prior.wiring.topology.strings)
                self.assertEqual(child.study.policy.ledger.deltas[0].base_ref, base[1])
        for terms, error in ((dict(project="other"), "missing applicable signed issued grant"),
                             (dict(authority="other"), "wrong option authority"),
                             (dict(base=("run", prior.spec_id)), "wrong delta parent"),
                             (dict(base=("survey", parent.run_id)), "unknown base survey"),
                             (dict(base=("option", "other")), "unknown base option")):
            with self.subTest(terms=terms), self.assertRaisesRegex(ValueError, error):
                self.compile(parent, original.variant, changes, **terms)
        with self.assertRaisesRegex(ValueError, "retained input changed"):
            self.compile(parent, original.variant, (*changes, DeltaOp("keep", "tilt_deg")))

    def test_replacement_panel_dimensions_require_signed_swap_pan_match_and_unchanged_site(self):
        original = self.compile()
        parent = self.receipt(original)
        swap = DeltaOp("replace", "module", component_model="Cedar-41")
        changes = (swap, DeltaOp("adjust", "Yard", "module_width_m", 1, 1.005, "m"),
                   DeltaOp("adjust", "Yard", "module_length_m", 1.8, 1.79, "m"))
        updated = replace(self.fields["Yard"], module_width_m=1.005, module_length_m=1.79)
        self.fields["Yard"] = updated
        with self.assertRaisesRegex(ValueError, "unauthorized change: module_width_m"):
            self.compile(parent, original.variant, (swap,))
        with self.assertRaisesRegex(ValueError, "wrong model: module"):
            self.compile(parent, original.variant, changes)
        self.panel = panel_sample("Cedar-41")
        with self.assertRaisesRegex(ValueError, "PAN dimensions disagree"):
            self.compile(parent, original.variant, changes)
        self.panel = panel_sample("Cedar-41", "1.005", "1.790")
        child = self.compile(parent, original.variant, changes)
        self.assertEqual({item.key for item in child.study.policy.changes}, {"equipment", "geometry", "wiring"})
        self.assertIn(b"PanneauPVName=Cedar-41;1.005;1.79", child.inputs["Field.SHD"])
        self.assertIn(b"LongShed=12.060000", child.variant)
        panel = self.panel
        self.panel = panel_sample("Cedar-41", "1.005", "1.790", omit_length=True)
        with self.assertRaisesRegex(ValueError, "PAN dimensions disagree"):
            self.compile(parent, original.variant, changes)
        self.panel = panel
        for attribute in ("width_m", "depth_m", "elevation_m", "columns", "rows"):
            self.fields["Yard"] = replace(updated, **{attribute: getattr(updated, attribute) + 1})
            with self.subTest(attribute=attribute), self.assertRaisesRegex(ValueError, "unauthorized change: " + attribute):
                self.compile(parent, original.variant, changes)
        self.fields["Yard"] = updated
        with self.assertRaisesRegex(ValueError, "locked physical input changed"):
            self.compile(parent, original.variant, (*changes, DeltaOp("lock", "Yard", "geometry")))

    def test_replacement_table_repacking_needs_explicit_row_and_column_targets(self):
        original = self.compile()
        parent = self.receipt(original)
        self.panel = panel_sample("Dune-42", "1.500", "1.400")
        self.fields["Yard"] = replace(self.fields["Yard"], module_width_m=1.5, module_length_m=1.4, columns=8, rows=3)
        changes = (DeltaOp("replace", "module", component_model="Dune-42", component_sha256=self.panel.snapshot.sha256),
                   DeltaOp("adjust", "Yard", "module_width_m", 1, 1.5, "m"),
                   DeltaOp("adjust", "Yard", "module_length_m", 1.8, 1.4, "m"),
                   DeltaOp("resize", "Yard", "columns", 12, 8, "count"),
                   DeltaOp("resize", "Yard", "rows", 2, 3, "count"))
        child = self.compile(parent, original.variant, changes)
        self.assertIn(b"NModInWidth=8", child.variant)
        self.assertIn(b"NModInHeight=3", child.variant)
        with self.assertRaisesRegex(ValueError, "wrong delta target or unit: rows"):
            self.compile(parent, original.variant, (*changes[:-1], replace(changes[-1], after_value=4)))

    def test_unicode_station_identifier_and_rounded_coordinates(self):
        name = "上海屋顶"
        self.station = replace(self.station, site=name)
        identifier = site_identifier(name)
        self.assertRegex(identifier, r"^[A-Za-z0-9_-]{1,61}$")
        self.assertNotEqual(identifier, site_identifier("北京屋顶"))
        raw = self.sit.replace(b"Harbor Mill", identifier.encode() + b"\nLatitude=51.71\nLongitude=-2.19\nAltitude=21")
        _validate_site(raw, identifier, 51.7, -2.2, 19, 0)
        with self.assertRaisesRegex(ValueError, "differs"):
            _validate_site(raw, identifier, 51.69, -2.2, 19, 0)
        self.sit = _label_site(raw, name)
        self.met = _label_site(self.met.replace(b"Harbor Mill", identifier.encode()), name)
        self.compile()

    def test_multiple_groups_sharing_physical_inverters_and_non_south_roof(self):
        self.roof()
        self.sensitivity.add("Loft")
        result = self.compile()
        self.assertEqual(result.origins, (((12., 5., 7.),), ((40., 13., 8.),)))
        self.assertTrue(result.study.policy.holds.prohibits("recommend"))
        self.assertFalse(result.study.policy.holds.prohibits("launch"))
        rows = lines(result.variant)
        self.assertEqual(value(rows, "Orientations, list of"), "2 TOrientGroup")
        self.assertEqual([value(item, "FieldAzim") for item in blocks(rows, "pvOrient")], ["-77.000000", "93.000000"])
        self.assertEqual(rows.count("InverterNode Start;"), 2)
        self.assertEqual(rows.count("MPPTNode Start;"), 4)
        arrays = blocks(rows, "pvSubArray")
        for key, expected in (("SubArrayId", [1, 2, 3, 4]), ("NModSerie", [12, 14, 14, 12]),
                              ("NStringCh", [4, 2, 1, 1]), ("NInvMPPT", [4, 2, 1, 1]),
                              ("NInverter", [2, 2, 1, 1]), ("PowerSharingInverterId", [1, 1, 3, 3])):
            self.assertEqual([int(value(item, key)) for item in arrays], expected)
        self.assertTrue(all(int(value(own_fields(item), "Flags")[1:], 16) & 0x400 for item in arrays))
        tables = blocks(lines(result.inputs["Field.SHD"]), "pvShdArrayTable")
        self.assertEqual([value(item, "NoOrient") for item in tables], ["1", "2"])
        self.assertEqual([value(item, "NModInHeight") for item in tables], ["5", "3"])

    def test_corrupted_circuit_orientation_and_simultaneously_rewritten_scene_fail(self):
        self.roof()
        result = self.compile()
        for leader in (b"0", b"999"):
            changed = result.variant.replace(b"PowerSharingInverterId=1", b"PowerSharingInverterId=" + leader)
            with self.assertRaisesRegex(ValueError, "invalid power-sharing leader"):
                saved_model(result.plan, {**result.inputs, "Field.VC0": changed})
        for initial, replacement in ((b"Orientations, list of=2", b"Orientations, list of=1"),
                                     (b"FieldAzim=-77", b"FieldAzim=77"), (b"NInvMPPT=4", b"NInvMPPT=3"),
                                     (b"PowerSharingInverterId=1", b"PowerSharingInverterId=2"),
                                     (b"PNomAC_InMPPT=6.666667", b"PNomAC_InMPPT=20.000000"),
                                     (b"$001A0402", b"$001A0002"), (b"SubArrayId=0", b"SubArrayId=1"),
                                     (b"NModSerie=14", b"NModSerie=12"), (b"TargetLoss=0.012", b"TargetLoss=0.1")):
            changed = result.variant.replace(initial, replacement, 1)
            with self.subTest(initial=initial), self.assertRaises(ValueError):
                saved_model(result.plan, {**result.inputs, "Field.VC0": changed})
        for initial, replacement in ((b"NModInHeight=5", b"NModInHeight=4"), (b"DOrigine=40", b"DOrigine=41"),
                                     (b"NoOrient=2", b"NoOrient=1"), (b"Objects=2,3,", b"Objects=2,2,")):
            scene = result.inputs["Field.SHD"]
            changed = scene.replace(initial, replacement)
            with self.subTest(initial=initial), self.assertRaises(ValueError):
                verify_scene(result.variant.replace(scene[3:], changed[3:]), changed, result.plan.model, result.origins)

    def test_authorized_roof_child_retains_circuits_and_rebinds_equipment_and_losses(self):
        self.roof()
        original = self.compile()
        parent = self.receipt(original)
        prior = parent.execution.model.spec
        changes = (DeltaOp("replace", "module", component_model="Spruce-36"),
                   DeltaOp("replace", "inverter", component_model="Annex3"),
                   DeltaOp("adjust", "Canal", "tilt_deg", 13, 15, "deg"),
                   DeltaOp("adjust", "losses", "wiring_loss", 0.012, 0.009, "fraction"))
        self.panel = panel_sample("Spruce-36")
        self.inverter = inverter_sample("Annex3", roof=True)
        self.fields = {key: replace(field, wiring_loss=0.009) for key, field in self.fields.items()}
        self.fields["Canal"] = replace(self.fields["Canal"], tilt_deg=15)
        revised = self.compile(parent, original.variant, changes)
        self.assertEqual(revised.inputs["Field.VC0"], original.variant)
        self.assertIn(b"RSCablagePC=0.900", revised.variant)
        self.assertEqual({item.key for item in revised.study.policy.changes}, {"wiring", "equipment", "losses", "geometry"})
        child = revised.plan.model.spec
        self.assertEqual(child.parent, domain.ParentLineage(prior.spec_id, prior.wiring.topology.topology_id))
        self.assertEqual(child.wiring.parent_topology_id, prior.wiring.topology.topology_id)
        self.assertEqual(child.wiring.topology.strings, tuple(replace(item, module_model="Spruce-36")
                                                             for item in prior.wiring.topology.strings))
        self.assertEqual(prior.planes[0].tilt_deg, 13)
        self.assertEqual(child.planes[0].tilt_deg, 15)
        self.assertEqual(child.planes[1].tilt_deg, 11)
        self.assertEqual(revised.observed.inverters[0].model, "Annex3")
        self.assertEqual(revised.observed.losses[0].fraction, 0.009)

    def test_ground_tilt_pitch_azimuth_and_conductor_revision(self):
        original = self.compile()
        parent = self.receipt(original)
        tilt = DeltaOp("adjust", "Yard", "tilt_deg", 24, 22, "deg")
        self.fields["Yard"] = replace(self.fields["Yard"], tilt_deg=22)
        tilted = self.compile(parent, original.variant, (tilt, DeltaOp("keep", "wiring")))
        self.assertEqual({item.key for item in tilted.study.policy.changes}, {"geometry", "wiring"})
        self.assertEqual(tilted.observed.topology.strings, original.observed.topology.strings)
        self.assertNotEqual(tilted.observed.topology.topology_id, original.observed.topology.topology_id)
        changes = (DeltaOp("adjust", "Yard", "azimuth_deg", 0, -90, "deg"),
                   DeltaOp("adjust", "Yard", "pitch_m", 6, 6.4, "m"),
                   DeltaOp("adjust", "Yard", "wiring_loss", 0.014, 0.011, "fraction"),
                   DeltaOp("keep", "wiring"), DeltaOp("lock", "Yard", "tilt_deg"))
        self.fields["Yard"] = replace(self.fields["Yard"], tilt_deg=24, azimuth_deg=-90, pitch_m=6.4, wiring_loss=0.011)
        child = self.compile(parent, original.variant, changes)
        self.assertAlmostEqual(child.origins[1][0] - child.origins[0][0], 6.4)
        self.assertAlmostEqual(child.origins[1][1], child.origins[0][1])
        self.assertIn("equipment", child.study.policy.locked_fields)
        self.assertEqual(child.observed.losses[0].fraction, 0.011)

    def test_parent_and_signed_change_boundaries_fail_closed(self):
        original = self.compile()
        parent = self.receipt(original)
        self.fields["Yard"] = replace(self.fields["Yard"], tilt_deg=22)
        tilt = DeltaOp("adjust", "Yard", "tilt_deg", 24, 22, "deg")
        changes = (tilt, DeltaOp("keep", "wiring"))
        for ops, error in (((replace(tilt, after_value=21),), "wrong delta target or unit"),
                           ((replace(tilt, before_value=23),), "wrong delta base"),
                           ((replace(tilt, unit="m"),), "wrong delta target or unit"),
                           ((tilt, DeltaOp("lock", "Yard", "tilt_deg")), "change to locked field"),
                           ((DeltaOp("keep", "equipment"),), "unauthorized change: tilt_deg")):
            with self.subTest(ops=ops), self.assertRaisesRegex(ValueError, error):
                self.compile(parent, original.variant, ops)
        for state in ("revoked", "unsigned", "draft"):
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, "missing applicable signed issued grant"):
                self.compile(parent, original.variant, changes, state=state)
        with self.assertRaisesRegex(ValueError, "wrong delta parent"):
            self.compile(parent, original.variant, changes, base=("run", "1" * 64))
        with self.assertRaisesRegex(ValueError, "baseline project or variant mismatch"):
            self.compile(parent, original.variant + b"\n", changes)
        self.runs[0] = ("line-0", "Yard", 12, "K2", 1)
        transfer = DeltaOp("transfer", "line-0", source_socket=Socket("K1", 1, "1"),
                           destination_socket=Socket("K2", 1, "3"))
        with self.assertRaisesRegex(ValueError, "retained input changed"):
            self.compile(parent, original.variant, (*changes, transfer))

    def test_named_approval_preserves_case_and_economic_requirements(self):
        self.option = "CrossWing-B"
        result = self.compile(operations=(DeltaOp("keep", "Yard"),))
        self.assertEqual(result.study.candidates[0].candidate_id, self.option)
        policy = result.study.policy
        self.assertEqual(policy.allowed_candidates, (self.option,))
        self.assertEqual(policy.required_evidence, ("native_readback", "settlement", "incremental_npv"))
        with self.assertRaisesRegex(ValueError, "objective evidence"):
            approval(result.plan.model, replace(policy, required_evidence=("native_readback",)),
                     result.study.authority_id, result.plan, None)

    def test_repeated_raised_roof_tables_use_approved_pitch_and_world_origins(self):
        self.fields["Yard"] = replace(self.fields["Yard"], family="ci_roof", azimuth_deg=90, elevation_m=9)
        self.starts["Yard"] = (24, 6)
        initial = self.compile()
        parent = self.receipt(initial)
        self.assertAlmostEqual(initial.origins[1][0], 30)
        self.assertAlmostEqual(initial.origins[1][1], 6)
        pitch = DeltaOp("adjust", "Yard", "pitch_m", 6, 6.2, "m")
        retained = DeltaOp("keep", "wiring"), DeltaOp("keep", "module")
        self.fields["Yard"] = replace(self.fields["Yard"], pitch_m=6.2)
        child = self.compile(parent, initial.variant, (pitch, *retained))
        self.assertAlmostEqual(child.origins[1][0], 30.2)
        self.assertIn(b"DOrigine=30.200000,6.000000,9.000000", child.variant)
        self.fields["Yard"] = replace(self.fields["Yard"], pitch_m=2)
        with self.assertRaisesRegex(ValueError, "roof pitch"):
            self.compile(parent, initial.variant, (replace(pitch, after_value=2), *retained))

    def test_multiplane_requires_datum_separate_ports_and_plane_specific_authority(self):
        self.roof()
        original = self.compile()
        parent = self.receipt(original)
        self.starts.pop("Canal")
        with self.assertRaisesRegex(ValueError, "missing plane_origin"):
            self.compile()
        self.starts["Canal"] = (12, 5)
        self.runs[2] = ("K1-c", "Loft", 14, "K1", 2)
        with self.assertRaisesRegex(ValueError, "independent MPPTs"):
            self.compile()
        self.runs[2] = ("K1-c", "Loft", 14, "K1", 3)
        self.fields["Canal"] = replace(self.fields["Canal"], tilt_deg=16)
        tilt = DeltaOp("adjust", "Canal", "tilt_deg", 13, 16, "deg")
        with self.assertRaisesRegex(ValueError, "unauthorized change: tilt_deg"):
            self.compile(parent, original.variant, (replace(tilt, target="Loft", before_value=11),))
        self.starts["Canal"] = (12, 6)
        with self.assertRaisesRegex(ValueError, "relocation"):
            self.compile(parent, original.variant, (tilt,))

    def test_no_implicit_component_swap_loss_change_or_downgraded_parent_proof(self):
        original = self.compile()
        parent = self.receipt(original)
        self.inverter = inverter_sample("Seabird")
        swap = DeltaOp("replace", "inverter", component_model="Seabird", component_sha256=self.inverter.snapshot.sha256)
        for ops, error in (((swap, DeltaOp("keep", "equipment")), "retained input changed"),
                           ((replace(swap, component_model="Seabird-L"),), "wrong model: inverter"),
                           ((DeltaOp("lock", "Yard", "inverter"),), "locked physical input changed"),
                           ((replace(swap, component_model="DeltaPort"),), "wrong model: inverter"),
                           ((replace(swap, component_sha256="f" * 64),), "wrong or missing component digest"),
                           ((), "unauthorized component: inverter")):
            with self.subTest(ops=ops), self.assertRaisesRegex(ValueError, error):
                self.compile(parent, original.variant, ops)
        retained = DeltaOp("keep", "wiring")
        self.fields["Yard"] = replace(self.fields["Yard"], wiring_loss=0.01)
        with self.assertRaisesRegex(ValueError, "unauthorized change: wiring_loss"):
            self.compile(parent, original.variant, (swap, retained))
        loss = DeltaOp("adjust", "Yard", "wiring_loss", 0.014, 0.01, "fraction")
        with self.assertRaisesRegex(ValueError, "wrong delta target or unit: wiring_loss"):
            self.compile(parent, original.variant, (swap, retained, replace(loss, after_value=0.011)))
        for proof in (replace(parent.findings[0], status="review"), replace(parent.findings[0], evidence_sha256="f" * 64)):
            altered = replace(parent, findings=(proof, *parent.findings[1:]))
            with self.assertRaisesRegex(ValueError, "verified parent receipt"):
                self.compile(altered, original.variant, (swap, retained, loss))
        self.limit = 30
        with self.assertRaisesRegex(ValueError, "unapproved change: export_limit_kw"):
            self.compile(parent, original.variant, (swap, retained, loss))

    def test_exact_register_reassignment_needs_separate_authority_and_preserves_parent(self):
        original = self.compile()
        parent = self.receipt(original)
        prior = parent.execution.model.spec
        self.runs[0] = ("line-0", "Yard", 12, "K2", 1)
        _, register, _ = self.evidence("revision")
        wiring = DeltaOp("register", "wiring", register_source_id="works")
        move = DeltaOp("transfer", "line-0", source_socket=Socket("K1", 1, "1"),
                       destination_socket=Socket("K2", 1, "3"))
        with self.assertRaisesRegex(ValueError, "uncited register source"):
            self.compile(parent, original.variant, (replace(wiring, register_source_id="other"), move))
        with self.assertRaisesRegex(ValueError, "unsigned terminal transfer"):
            self.compile(parent, original.variant, (wiring, replace(move, source_socket=Socket("K1", 1, "2"))))
        revised = self.compile(parent, original.variant, (wiring, move))
        change, = revised.study.policy.changes
        self.assertEqual((change.key, change.change_sha256), ("wiring", register.topology_id))
        self.assertEqual(prior.wiring.topology.strings[0].inverter_id, "K1")
        self.assertEqual(revised.observed.topology.strings[0].inverter_id, "K2")
        self.assertEqual(revised.variant.count(b"InverterNode Start;"), 2)
        self.assertIn(b"NStringCh=3", revised.variant)
        with self.assertRaisesRegex(ValueError, "retained input changed"):
            self.compile(parent, original.variant, (wiring, move, DeltaOp("keep", "wiring")))

    def test_disconnect_requires_the_original_socket_before_replacing_a_string(self):
        original = self.compile()
        parent = self.receipt(original)
        self.runs[0] = ("new-line", "Yard", 12, "K1", 1)
        add = DeltaOp("add", "new-line", component_model=self.panel.snapshot.model)
        remove = DeltaOp("disconnect", "line-0", source_socket=Socket("K1", 1, "1"))
        for ops in ((add,), (add, replace(remove, source_socket=Socket("K1", 1, "2")))):
            with self.subTest(ops=ops), self.assertRaisesRegex(ValueError, "unauthorized disconnect"):
                self.compile(parent, original.variant, ops)
        revised = self.compile(parent, original.variant, (remove, add))
        self.assertEqual(revised.observed.topology.strings[0].string_id, "new-line")
        self.assertEqual(parent.saved_model.topology.strings[0].string_id, "line-0")
