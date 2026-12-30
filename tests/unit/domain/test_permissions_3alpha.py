from dataclasses import replace
from itertools import product
from typing import get_args
import unittest

from pvsyst_auto import domain as d


class PermissionTests(unittest.TestCase):
    def setUp(self):
        self.clear = d.HoldSet(())
        self.winner = d.Recommended("A", "park", 1, holds=self.clear)
        self.uses = ("launch", "compare", "recommend", "construct", "quote")

    def test_each_use_requires_its_own_authority_under_each_assurance(self):
        for level, use in product(get_args(d.AssuranceLevel), self.uses):
            for granted, reviewed, accountable, held in product((False, True), repeat=4):
                hold = d.Hold("unresolved_conflict", "permit", "project", (use,), ("owner",), "resolve")
                holds = d.HoldSet((hold,)) if held else self.clear
                expected = granted and not held and use != "launch"
                if use in ("recommend", "construct", "quote"):
                    expected &= level != "operator_interpreted"
                    expected &= level == "machine_structured" or reviewed
                if use in ("construct", "quote"):
                    expected &= accountable
                with self.subTest(level=level, use=use, grant=granted, review=reviewed,
                                  accountable=accountable, held=held):
                    actual = d.effective_permitted_uses(self.winner, (use,) if granted else (), holds,
                                                        level, (use,) if reviewed else (),
                                                        (use,) if accountable else ())
                    self.assertEqual(actual, (use,) if expected else ())

    def test_canonical_order_and_no_downstream_rights_from_winner_alone(self):
        reverse = self.uses[::-1]
        permitted = d.effective_permitted_uses
        self.assertEqual(permitted(self.winner, (), self.clear, "machine_structured"), ())
        self.assertEqual(permitted(self.winner, reverse, self.clear, "machine_structured"),
                         ("compare", "recommend"))
        self.assertEqual(permitted(self.winner, reverse, self.clear, "machine_structured", (), reverse),
                         self.uses[1:])
        self.assertEqual(permitted(self.winner, reverse, self.clear, "independently_reviewed",
                                   ("recommend", "quote"), ("quote", "construct")),
                         ("compare", "recommend", "quote"))
        self.assertEqual(permitted(self.winner, reverse, self.clear, "operator_interpreted", reverse, reverse),
                         ("compare",))
        with self.assertRaises(ValueError):
            permitted(self.winner, reverse, self.clear, "unknown")

    def test_other_outcomes_allow_only_granted_comparison(self):
        outcomes = (d.Withheld(("independent_review_required",)), d.Tie(("A", "B"), 0.0),
                    d.NeedsVerification(("B",), 1))
        for level, outcome in product(get_args(d.AssuranceLevel), outcomes):
            self.assertEqual(d.effective_permitted_uses(outcome, self.uses, self.clear, level,
                                                        self.uses, self.uses), ("compare",))
            self.assertEqual(d.effective_permitted_uses(outcome, ("recommend",), self.clear, level), ())

    def test_policy_rejects_duplicate_or_ungranted_authority_and_false_review(self):
        source = d.Source("s", "a", "1" * 64, "2" * 64)
        ledger = d.EvidenceLedger((source,), (), "design", "park", (), (), (), (), (), (), (), self.clear)
        policy = d.ConstraintPolicy(ledger, (), (), ("native_readback",), 1, ("A",), None, self.clear)
        for name in ("granted_uses", "reviewed_uses", "accountable_uses"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "duplicate"):
                replace(policy, **{name: ("quote", "quote")})
        for name in ("reviewed_uses", "accountable_uses"):
            with self.assertRaisesRegex(ValueError, "outside grant"):
                replace(policy, **{name: ("quote",)})
        with self.assertRaisesRegex(ValueError, "untrusted review"):
            replace(policy, granted_uses=("quote",), reviewed_uses=("quote",))
        with self.assertRaises(ValueError):
            replace(policy, disclosure_sha256="broken")
