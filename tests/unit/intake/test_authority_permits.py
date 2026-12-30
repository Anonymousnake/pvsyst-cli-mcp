"""Fresh signed instruments, independently scoped controls and technical limits."""

from dataclasses import replace
import unittest

from pvsyst_auto.intake import authority, equipment, extract, offers
from pvsyst_auto.intake.packet import Document, inspect_documents
from pvsyst_auto.intake.sheets import labels
from pvsyst_auto.intake.tokens import Evidence, Token


class AuthorityPermits(unittest.TestCase):
    scope = 'Cove-370'

    def setUp(self):
        self.owner = f'''Owner decision
Project: {self.scope}
Issuer: Arc Estate Owner
Signed by: Vega Quinn
Compare options CoveA and Reed_b regardless of observed clipping for asset renewal.
Purpose: proposed design
Allowed changes: Reed_b replaces common geometry on plane West9
Keep all other planes and wiring unchanged.
Prohibited uses: quotation and construction
Use CoveA as the reference.
Maximize incremental net present value.
Absolute uncertainty: CAD 310
Relative uncertainty: 0.25 %
At most 3 native launches
Valuation date: 2038-04-30
Analysis horizon: 16 years
Annual discount rate: 5.75 percent
Energy degradation: 0.2%/yr
Tariff escalation: -0.3 % per year
OPEX escalation: 1.7 % annually'''
        self.utility = '''Utility decision
Issuer: Metro Utility
Signed by: Olwen Keel
Permit ID: GX.12
Issue date: 2038-03-12
Revenue meter ID: Edge-9
Effective period: 2038-05-01 through 2040-03-31
Direction: export
Approved AC capacity: 0.142 MW
Apparent power: 161 kVA
Inverter terminal output: 126 kW
Export limit: 91500 W'''
        self.controls = '''Commissioning record
Issuer: Field Installer
Signed by: Wade Trent
Meter ID: Edge-9
Effective from: 2038-05-01
Effective through: 2040-03-31
Controller NW7 setting: 91.5 kW
Controller SV2 setting: 0.0915 MW'''

    def book(self, text, revision='N'):
        document = Document('issued-' + revision + '.txt', 'text', revision, text.encode())
        return Evidence(document.source(self.scope), self.scope)

    def mandate(self, text):
        book = self.book(text)
        authority.owner(book, tuple(labels(text)), text)
        return book

    def grid(self, body, revision='N'):
        text = f'Project: {self.scope}\nRevision: {revision}\n{body}'
        book = self.book(text, revision)
        entries = tuple(labels(text))
        authority.permit(book, entries)
        return book, entries

    def test_joint_original_retains_its_independent_roles_and_full_mandate(self):
        text = '\n'.join((self.owner, 'Revision: J4', 'The entire study is analysis-only.', self.utility, self.controls))
        document = Document('combined.txt', 'text', 'unversioned', text.encode())
        packet = inspect_documents(self.scope, (document,))
        self.assertEqual(packet.batch.diagnostics, ())
        facts = packet.batch.facts
        values = {fact.field: fact.normalized for fact in facts}
        expected = {'start_limit': 3, 'objective': 'incremental_npv', 'absolute_tolerance': 310,
                    'relative_tolerance': .0025, 'currency': 'CAD', 'valuation_date': '2038-04-30',
                    'study_years': 16, 'discount_rate': .0575, 'degradation': .002, 'tariff_escalation': -.003,
                    'opex_escalation': .017, 'reference_candidate': 'CoveA', 'approved_capacity': 142,
                    'export_limit': 91.5, 'controller_limit': 91.5}
        self.assertEqual({field: values[field] for field in expected}, expected)
        self.assertEqual({fact.model_column for fact in facts if fact.field == 'candidate'},
                         {'candidate=CoveA', 'candidate=Reed_b'})
        self.assertIn('regardless of observed clipping', values['zero_loss_comparison_basis'])
        for phrase in ('Purpose: proposed design', 'Reed_b replaces common geometry on plane West9',
                       'Keep all other planes and wiring unchanged.', 'Prohibited uses: quotation and construction'):
            self.assertIn(phrase, values['authorization'])
        study, = [fact for fact in facts if fact.field == 'study_only_authority']
        self.assertEqual((study.scope, study.applicability), ('plane', self.scope))
        self.assertEqual(sum(fact.field == 'controller_limit' for fact in facts), 2)
        for fact in facts:
            self.assertEqual((fact.source_id, fact.revision), ('combined.txt', 'J4'))
            self.assertIn('line:', fact.locator)
            signer = {'export_limit': 'Olwen Keel', 'approved_capacity': 'Olwen Keel', 'controller_limit': 'Wade Trent'}
            self.assertIn(signer.get(fact.field, 'Vega Quinn'), fact.locator)
            self.assertEqual('Vega Quinn' in fact.locator, fact.field not in signer)
        self.assertEqual(inspect_documents(self.scope, packet.documents).evidence_id, packet.evidence_id)

    def test_role_substitutions_and_missing_scope_never_create_permission(self):
        for old, new in (('Arc Estate Owner', 'Metro Utility'), ('Vega Quinn', 'Jill, installer'),
                         ('Project: ' + self.scope, ''), (self.scope, 'Cove-371'), ('Signed by: Vega Quinn', ''),
                         ('Owner decision', 'Draft owner decision')):
            with self.subTest(change=new), self.assertRaises(ValueError):
                self.mandate(self.owner.replace(old, new))
        for old, new in (('Metro Utility', 'Arc Estate Owner'), ('Olwen Keel', 'Sal, vendor'),
                         ('Signed by: Olwen Keel', ''), ('Utility decision', 'Utility decision request')):
            with self.subTest(change=new), self.assertRaises(ValueError):
                self.grid(self.utility.replace(old, new))
        unsigned = self.utility.replace('Signed by: Olwen Keel\n', '')
        book, _ = self.grid(unsigned + '\n' + self.controls)
        self.assertIn('unsigned', str(book.diagnostics))
        self.assertEqual({fact.field for fact in book.facts}, {'controller_limit'})

    def test_role_block_without_headline_needs_both_role_and_signature(self):
        text = self.owner.partition('\n')[2]
        self.assertIn('authorization', {fact.field for fact in self.mandate(text).facts})
        for missing in ('Issuer: Arc Estate Owner', 'Signed by: Vega Quinn'):
            with self.assertRaises(ValueError):
                self.mandate(text.replace(missing, ''))

    def test_equipment_substitution_requires_signed_named_unlocked_owner_instruction(self):
        text = self.owner.replace('Allowed changes: Reed_b replaces common geometry on plane West9',
                                  'Authorized changes: Reed_b replaces common equipment')
        quote_text = (f'Commercial offer\nProject: {self.scope}\nOption: Reed_b\nInverter model: Cairn-L\n'
                      'Offer status: firm\nAuthorized changes: Reed_b replaces common equipment')
        quote = self.book(quote_text, 'Bid')
        offers.offers(quote, quote_text, None, facts=())
        self.assertEqual([fact.normalized for fact in quote.facts if fact.field == 'equipment'], ['Cairn-L'])
        self.assertNotIn('authorization', {fact.field for fact in quote.facts})
        self.assertFalse(list(authority.replacements(quote.facts)))
        authorized = self.mandate(text)
        self.assertEqual(authorized.diagnostics, [])
        self.assertEqual(list(authority.replacements(authorized.facts + quote.facts)), [('candidate=Reed_b', 'equipment')])
        for change in ('Do not change equipment.', 'Prohibited changes: inverter substitutions', 'Retain all modules.',
                       'No substitutions.'):
            restricted = self.mandate(text + '\n' + change)
            mandate, = [fact for fact in restricted.facts if fact.field == 'authorization']
            self.assertIn(change, mandate.normalized)
            self.assertFalse(list(authority.replacements(restricted.facts + quote.facts)), change)
        other = self.mandate(text.replace('Reed_b replaces', 'Elm9 replaces'))
        self.assertFalse(list(authority.replacements(other.facts)))

    def test_signed_request_is_not_a_decision_and_review_is_not_a_start(self):
        prefix = f'Signed owner decision\nProject: {self.scope}\n'
        with self.assertRaisesRegex(ValueError, 'request'):
            self.mandate(prefix + 'Instruction: Request approval to revise the design')
        review = prefix + 'Instruction: Document-only review of the installed system. No native starts.'
        book = self.mandate(review)
        self.assertEqual(book.diagnostics, [])
        limit, = [fact for fact in book.facts if fact.field == 'start_limit']
        self.assertEqual(limit.normalized, 0)
        self.assertIn('Document-only review', limit.raw)
        self.assertIn('conflicts', str(self.mandate(review + '\nStart budget: 2').diagnostics))

    def test_study_planes_basis_and_explicit_zero_budget(self):
        text = self.owner.replace('At most 3 native launches', 'Native start cap: 0')
        book = self.mandate(text + '\nPlanes West9 and Lake2 are sensitivity-only.')
        self.assertEqual(book.diagnostics, [])
        self.assertEqual([fact.normalized for fact in book.facts if fact.field == 'start_limit'], [0])
        self.assertEqual({fact.applicability for fact in book.facts if fact.field == 'study_only_authority'}, {'West9', 'Lake2'})
        causal = text.replace('regardless of observed clipping for asset renewal', 'to reduce clipping')
        blocked = self.mandate(causal + '\nIndependent comparison basis: mitigate inverter clipping')
        self.assertTrue(blocked.diagnostics)
        self.assertNotIn('zero_loss_comparison_basis', {fact.field for fact in blocked.facts})
        contradiction = self.mandate(text + '\nOptions: CoveA, Birch')
        self.assertIn('conflicting signed candidate sets', str(contradiction.diagnostics))

    def test_meter_approval_and_each_installed_control_are_concurrent_only_in_scope(self):
        utility, _ = self.grid(self.utility)
        controls, _ = self.grid(self.controls)
        self.assertEqual(utility.diagnostics + controls.diagnostics, [])
        self.assertEqual(list(authority.grid_conflicts(utility.facts + controls.facts)), [])
        changed = self.controls.replace('0.0915 MW', '92000 W')
        mismatch, _ = self.grid(changed)
        facts = utility.facts + mismatch.facts
        conflict, = authority.grid_conflicts(facts)
        self.assertEqual(conflict.code, 'grid_authority')
        self.assertIn('launch', conflict.affected_actions)
        self.assertIn('Edge-9', conflict.remedy)
        self.assertEqual(conflict.candidate_ids, tuple(sorted(fact.fact_id for fact in facts if fact.field != 'approved_capacity')))
        self.assertEqual(list(authority.grid_conflicts(reversed(facts))), [conflict])
        for fact in facts:
            if fact.field != 'approved_capacity':
                self.assertEqual(fact.model_column, 'meter:["Edge-9","2038-05-01","2040-03-31","export"]')
                self.assertEqual(fact.condition, 'installed' if fact.field == 'controller_limit' else 'approved')
        single = changed.replace('Controller NW7 setting: 91.5 kW\n', '')
        for old, new, concurrent in (('Edge-9', 'Edge-8', False), ('2038-05-01', '2040-03-31', True),
                                     ('2038-05-01', '2039-04-01', True)):
            other, _ = self.grid(single.replace(old, new))
            self.assertEqual(bool(list(authority.grid_conflicts(utility.facts + other.facts))), concurrent)
        later, _ = self.grid(single.replace('2040-03-31', '2041-05-01').replace('2038-05-01', '2040-04-01'))
        self.assertFalse(list(authority.grid_conflicts(utility.facts + later.facts)))
        foreign = [replace(fact, applicability='OtherSite') for fact in mismatch.facts[:1]]
        self.assertFalse(list(authority.grid_conflicts(utility.facts + foreign)))

    def test_rejects_import_bad_units_and_permission_from_controller(self):
        for old, new in (('Direction: export', 'Direction: import'), ('2038-05-01', '2041-05-01')):
            with self.assertRaises(ValueError):
                self.grid(self.utility.replace(old, new))
        book, _ = self.grid(self.utility.replace('91500 W', '91.5 kVA'))
        self.assertIn('incompatible_units', str(book.diagnostics))
        self.assertEqual([fact.field for fact in book.facts], ['approved_capacity'])
        book, _ = self.grid(self.controls + '\nExport limit: 61 kW')
        self.assertIn('commissioning cannot grant approval', str(book.diagnostics))
        self.assertEqual({fact.field for fact in book.facts}, {'controller_limit'})
        for label in ('Controller import limit', 'Controller reactive setting', 'Controller proposed limit'):
            invalid, _ = self.grid(self.controls + '\n' + label + ': 58 kW')
            self.assertTrue(invalid.diagnostics, label)
            self.assertEqual([fact.normalized for fact in invalid.facts], [91.5, 91.5])

    def test_two_meter_points_in_one_decision_do_not_share_limits(self):
        text = ('Issued utility decision\nExport is capped at 38 kW at meter Dock3\n'
                'Export limit: 51 kW at POI Dock5\nSigned commissioning report\n'
                'Controller setting: 51000 W at meter Dock5\nController setting: 0.038 MW at meter Dock3')
        book, _ = self.grid(text)
        self.assertFalse(book.diagnostics)
        self.assertEqual({fact.model_column for fact in book.facts},
                         {'meter:["Dock3","","","export"]', 'meter:["Dock5","","","export"]'})
        self.assertFalse(list(authority.grid_conflicts(book.facts)))
        moved, _ = self.grid(text.replace('51000 W at meter Dock5', '51000 W at meter Dock3'))
        conflict, = authority.grid_conflicts(moved.facts)
        self.assertIn('Dock3', conflict.remedy)
        self.assertNotIn('Dock5', conflict.remedy)

    def test_utility_with_saved_controller_limit_is_not_a_passive_setting(self):
        for label in ('Controller saved limit', 'Commissioned controller saved export limit', 'Controller H4 saved setpoint'):
            text = '\n'.join((self.owner, self.utility, 'Controller setting: 72 kW', label + ': 92000 W'))
            packet = inspect_documents(self.scope, (Document('joint.txt', 'text', 'unversioned', text.encode()),))
            self.assertEqual(packet.batch.diagnostics, (), label)
            facts = packet.batch.facts
            controller, = [fact for fact in facts if fact.field == 'controller_limit']
            limit, = [fact for fact in facts if fact.field == 'export_limit']
            self.assertEqual((controller.condition, controller.normalized, controller.model_column),
                             ('installed', 92, limit.model_column))
            conflict, = authority.grid_conflicts(facts)
            self.assertEqual(set(conflict.candidate_ids), {controller.fact_id, limit.fact_id})
            self.assertEqual({fact.field for fact in facts} & {'authorization', 'approved_capacity'},
                             {'authorization', 'approved_capacity'})

    def correction(self):
        return self.utility.split('Approved AC')[0].replace('2038-03-12', '2038-04-18') + (
            'Supersedes: permit GX.12 revision N for export limit only\nExport limit: 86 kW')

    def test_correction_preserves_controls_capacity_and_unrelated_owner_evidence(self):
        initial, entries = self.grid(self.utility + '\n' + self.controls)
        initial.facts.extend(self.mandate(self.owner).facts)
        keep = [fact for fact in initial.facts if fact.field != 'export_limit']
        update = self.grid(self.correction(), 'P')
        authority.corrections([update, (initial, entries)])
        self.assertEqual(initial.facts, keep)
        self.assertEqual({fact.field for fact in keep if fact.condition == 'installed'}, {'controller_limit'})
        self.assertEqual(len(list(authority.grid_conflicts(initial.facts + update[0].facts))), 1)

    def test_failed_scope_or_precedence_does_not_partially_apply_corrections(self):
        for old, new in (('Edge-9', 'Line-63'), ('2038-05-01', '2038-06-15'), ('GX.12 revision N', 'GX.12 revision M'),
                         ('2038-04-18', '2037-12-31'), ('Metro Utility', 'Foreign Utility')):
            initial = self.grid(self.utility)
            before = list(initial[0].facts)
            with self.subTest(change=new), self.assertRaises(ValueError):
                authority.corrections([initial, self.grid(self.correction().replace(old, new), 'P')])
            self.assertEqual(initial[0].facts, before)

    def test_ambiguous_issuers_and_competing_corrections_do_not_erase_independent_facts(self):
        for declaration in ('Issuer: Metro Utility or Delta Utility', 'Issuer: Metro Utility\nIssued by: Delta Utility'):
            ambiguous = self.utility.replace('Issuer: Metro Utility', declaration)
            book, _ = self.grid(ambiguous + '\n' + self.controls)
            self.assertIn('issuer', str(book.diagnostics))
            self.assertEqual([fact.field for fact in book.facts], ['controller_limit', 'controller_limit'])
        initial = self.grid(self.utility + '\n' + self.controls)
        initial[0].facts.extend(self.mandate(self.owner).facts)
        updates = [self.grid(self.correction().replace('86 kW', power), revision)
                   for power, revision in (('83 kW', 'P'), ('84 kW', 'Q'))]
        before = list(initial[0].facts)
        with self.assertRaisesRegex(ValueError, 'competing'):
            authority.corrections([initial, *updates])
        self.assertEqual(initial[0].facts, before)
        unnamed = self.grid(self.correction().replace('Metro Utility', 'Utility'), 'R')
        with self.assertRaisesRegex(ValueError, 'issuer'):
            authority.corrections([initial, unnamed])
        self.assertEqual(initial[0].facts, before)

    def test_substituted_signed_letter_and_circular_references(self):
        update = self.grid(self.correction(), 'P')
        authority.corrections([update])
        self.assertEqual([fact.normalized for fact in update[0].facts], [86])
        circular = self.grid(self.correction().replace('revision N', 'revision P'), 'N')
        with self.assertRaisesRegex(ValueError, 'circular'):
            authority.corrections([update, circular])
        for book, entries in (update, circular):
            self.assertEqual([fact.normalized for fact in book.facts], [86])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            authority.corrections([self.grid(self.correction(), 'N')])


class TechnicalCertificates(unittest.TestCase):
    scope = 'Mill-410'
    text = '''Signed manufacturer technical certificate
Project: Mill-410
Revision: L2
Manufacturer: Loom Electric
Signed by: Jen Sill
Module model: Ca-80x
STC Pmax: 0.52 kWp
STC Voc: 53.4 V
STC Vmp: 44 V
STC Imp: 11800 mA
STC Isc: 12.9 A
Cell temperature range: -23 to 74 °C
Inverter model: Beam-Q
MPPT count: 4
Terminals per MPPT: 2
Maximum operating current per MPPT: 27 A
Maximum short-circuit current per MPPT: 39 A
Terminal operating current: 14 A
Terminal short-circuit current: 18 A
MPPT voltage range: 110 V through 0.88 kV
Absolute DC voltage: 1.04 kV'''

    def read(self, text):
        document = Document('ratings.txt', 'certificate', 'L2', text.encode())
        return extract(document.data, source=document.source(self.scope), scope=self.scope, kind='certificate')

    def test_named_models_have_separate_scopes_and_no_equipment_selection(self):
        batch = self.read(self.text)
        self.assertFalse(batch.diagnostics)
        modules = {fact.field: fact.normalized for fact in batch.facts if fact.model_column == 'Ca-80x'}
        self.assertEqual(modules, {'rated_power': 520, 'open_circuit_voltage': 53.4, 'operating_voltage': 44,
                                   'operating_current': 11.8, 'short_circuit_current': 12.9, 'cell_min_temperature': -23,
                                   'cell_max_temperature': 74})
        inverter = {(fact.field, fact.scope): fact.normalized for fact in batch.facts if fact.model_column == 'Beam-Q'}
        self.assertEqual(inverter, {('mppt_count', 'inverter'): 4, ('terminal_count', 'mppt'): 2,
                                    ('operating_current', 'mppt'): 27, ('short_circuit_current', 'mppt'): 39,
                                    ('terminal_current', 'inverter'): 14, ('terminal_short_circuit', 'inverter'): 18,
                                    ('mppt_min_voltage', 'inverter'): 110, ('mppt_max_voltage', 'inverter'): 880,
                                    ('absolute_voltage', 'inverter'): 1040})
        for fact in batch.facts:
            self.assertEqual(fact.applicability, self.scope)
            self.assertIn('Jen Sill', fact.locator)
            self.assertIn(fact.model_column, fact.locator)
            self.assertNotIn(fact.field, ('authorization', 'equipment', 'candidate'))

    def test_mutating_one_model_or_limit_does_not_rewrite_another(self):
        original = self.read(self.text)
        mutated = self.read(self.text.replace('Beam-Q', 'beam-Q').replace('14 A', '13.8 A'))
        for prior, current in zip(original.facts, mutated.facts, strict=True):
            self.assertEqual(current.normalized, 13.8 if prior.field == 'terminal_current' else prior.normalized)
            self.assertEqual(current.model_column, prior.model_column.replace('Beam-Q', 'beam-Q'))
        for old, new, field in (('14 A', '14 V', 'terminal_current'), ('Beam-Q', 'unknown', 'mppt_count'),
                                ('STC Voc', 'Voc', 'open_circuit_voltage'), ('0.88 kV', '81 V', 'mppt_min_voltage'),
                                ('74 °C', '74 °F', 'cell_max_temperature')):
            with self.subTest(change=new):
                invalid = self.read(self.text.replace(old, new))
                self.assertTrue(invalid.diagnostics)
                self.assertNotIn(field, {fact.field for fact in invalid.facts})
        for old, new in (('Mill-410', 'Mill-436'), ('Signed manufacturer', 'Draft manufacturer'), ('L2', 'L4')):
            with self.assertRaises(ValueError):
                self.read(self.text.replace(old, new))

    def test_single_model_certificate_and_material_remainder(self):
        title = 'Inverter technical certificate for model Ray8'
        self.assertTrue(equipment.certificate_title(Token(title, 'line:1')))
        self.assertFalse(equipment.certificate_title(Token('Commissioning certificate', 'line:1')))
        batch = self.read(title + '\nMPPT count: 3\nTerminal current: 13 A\nEmergency bypass: automatic')
        self.assertIn('line:4', str(batch.diagnostics))
        self.assertEqual({fact.model_column for fact in batch.facts}, {'Ray8'})
        self.assertTrue({'terminal current', 'module model', 'mppt voltage range'} <= equipment.CERTIFICATE_FIELDS)

    def test_explicit_conditions_and_model_changes_are_not_interchangeable(self):
        text = 'Module STC certificate\nModel: Vale1\nPmax: 380 W\nModel: Vale2\nPmax: 401 W'
        self.assertEqual([(fact.model_column, fact.normalized) for fact in self.read(text).facts],
                         [('Vale1', 380), ('Vale2', 401)])
        wrong = self.read(text.replace('Module STC', 'Module technical'))
        self.assertFalse(wrong.facts)
        self.assertIn('missing_condition', str(wrong.diagnostics))
        wrong = self.read('Inverter certificate for model Vale9\nModel: Vale3\nMPPT count: 4')
        self.assertFalse(wrong.facts)
        self.assertIn('model differs', str(wrong.diagnostics))

    def test_qualified_operating_points_never_become_stc_or_a_temperature_envelope(self):
        prefix = 'Module technical certificate\nModel: Silica9\n'
        point = 'Operating at 1000 W/m², cell temperature 49 °C'
        text = (prefix + f'Condition: {point}\nVmp: 34 V\nImp: 10 A\n'
                'Condition: STC 1000 W/m2, AM1.5, 25 C\nVmp: 41 V\nImp: 10.8 A')
        batch = self.read(text)
        self.assertFalse(batch.diagnostics)
        self.assertEqual([(fact.field, fact.condition, fact.normalized) for fact in batch.facts], [
            ('operating_voltage', 'operating', 34), ('operating_current', 'operating', 10),
            ('operating_voltage', 'STC', 41), ('operating_current', 'STC', 10.8)])
        self.assertIn(point, batch.facts[0].locator)
        self.assertIn('AM1.5', batch.facts[-1].locator)
        for condition in ('1000 W/m2', 'STC 1000 W/m²', 'operating at 1000 W/m2', 'STC 1000 W/m2, 49 °C'):
            with self.subTest(condition=condition):
                incomplete = self.read(prefix + 'Condition: ' + condition + '\nVmp: 35 V')
                self.assertFalse(incomplete.facts)
                self.assertTrue(incomplete.diagnostics)
        unsupported = self.read(prefix + f'Condition: {point}\nPmax: 351 W\nIsc: 10.6 A\nVoc: 47 V')
        self.assertFalse(unsupported.facts)
        self.assertIn('unsupported_condition', str(unsupported.diagnostics))

    def test_competing_axes_cannot_rebind_ratings_or_clear_an_explicit_condition(self):
        prefix = 'Module technical certificate\nModel: Silica9\n'
        for collision in ('Model ID: Silica8\nSTC Vmp: 42 V', 'Condition: STC\nTest basis: operating\nVmp: 36 V',
                          'Condition: operating\nSTC Vmp: 42 V', 'Condition: STC\nOperating Imp: 9 A',
                          'Condition: operating 760 W/m2, 40 C\nCondition: operating 790 W/m2, 40 C\nImp: 11 A'):
            with self.subTest(collision=collision):
                invalid = self.read(prefix + collision)
                self.assertFalse(invalid.facts)
                self.assertIn('ambiguous_', str(invalid.diagnostics))
        conflict = self.read('Module STC certificate\nModel: Silica9\nCondition: operating\nVmp: 36 V')
        self.assertFalse(conflict.facts)
        self.assertIn('ambiguous_condition', str(conflict.diagnostics))

    def test_two_certified_models_are_not_an_owner_substitution(self):
        text = ('Signed module certificate\nModel: Alta1\nSTC Vmp: 38 V\nModel: Alta2\nSTC Vmp: 39 V\n'
                'Authorized changes: Alta2 replaces common equipment')
        batch = self.read(text)
        self.assertIn('unknown_material_clause', str(batch.diagnostics))
        self.assertEqual([(fact.field, fact.model_column) for fact in batch.facts],
                         [('operating_voltage', 'Alta1'), ('operating_voltage', 'Alta2')])
        self.assertFalse(list(authority.replacements(batch.facts)))
