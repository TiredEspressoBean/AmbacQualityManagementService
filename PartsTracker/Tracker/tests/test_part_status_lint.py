"""Part-status lists come from one table (Tracker/models/part_status_meaning.py).

Three bugs of one round were INSTALLED missing from a hand-kept list (ended, not holdable,
delivered — shop-floor round 3, 2026-12-15). This fails on a hand-written list of two or
more part statuses outside the table, so the next copy is caught when it is written, not
when the next status is added. A list that is genuinely one place's own question goes in
the family's `allowed` with why — or, better, a named derivation in the table.

An AST walk since batch 59 (status_lint.py): the regex version caught 2 of 11 hand copies
in the 12/17 pilot. StatusLintEngineTests (test_status_lint_1217) proves each missed shape
is caught now.
"""
from django.test import SimpleTestCase

from Tracker.models import PartsStatus
from Tracker.tests.status_lint import offences, part_family

CODES = {c for c, _ in PartsStatus.choices}


class PartStatusListLintTests(SimpleTestCase):

    def test_no_hand_written_part_status_lists(self):
        self.assertEqual(offences(part_family()), [],
                         "read the table (Tracker/models/part_status_meaning.py), or add a "
                         "named derivation there; a true one-off goes in the family's "
                         "allowed with why")

    def test_every_status_is_in_the_table(self):
        from Tracker.models.part_status_meaning import STATUS_PROPERTIES
        self.assertEqual(set(STATUS_PROPERTIES), CODES)

    def test_installed_is_ended_delivered_and_not_holdable(self):
        from Tracker.models import part_status_meaning as m
        self.assertIn("INSTALLED", m.ENDED)
        self.assertIn("INSTALLED", m.DELIVERED)
        self.assertIn("INSTALLED", m.NOT_HOLDABLE)
        self.assertIn("DISMANTLED", m.NOT_HOLDABLE)
