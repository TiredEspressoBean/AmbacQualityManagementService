"""Batch 59 — status lists come from their meaning tables (2026-12-17).

Work-order and order statuses: models/order_status_meaning.py (24 hand pairs of
COMPLETED / CANCELLED and five hand "open" / "working" sets moved onto it). Part
statuses: models/part_status_meaning.py (test_part_status_lint, rebuilt on the same
engine). StatusLintEngineTests feeds the engine each shape the old regex lint missed in
the 12/17 pilot, so a shape it stops catching fails here even when the app has none left.
"""
import textwrap

from django.test import SimpleTestCase

from Tracker.tests.status_lint import (
    offences, offences_in_source, order_family, part_family, work_order_family,
)


class OrderStatusListLintTests(SimpleTestCase):

    def test_no_hand_written_work_order_status_lists(self):
        self.assertEqual(offences(work_order_family()), [],
                         "read models/order_status_meaning.py (WO_ENDED / WO_OPEN / "
                         "WO_WORKING, WorkOrder.is_ended / is_working, .open() / .ended())")

    def test_no_hand_written_order_status_lists(self):
        self.assertEqual(offences(order_family()), [],
                         "read models/order_status_meaning.py (ORDER_OPEN / ORDER_ENDED, "
                         "Orders.is_ended)")

    def test_every_status_is_in_the_tables(self):
        from Tracker.models import OrdersStatus, WorkOrderStatus
        from Tracker.models import order_status_meaning as m
        self.assertEqual(set(m.WORK_ORDER_STATUS_PROPERTIES), {c for c, _ in WorkOrderStatus.choices})
        self.assertEqual(set(m.ORDER_STATUS_PROPERTIES), {c for c, _ in OrdersStatus.choices})

    def test_open_and_ended_split_every_status(self):
        from Tracker.models import order_status_meaning as m
        self.assertEqual(m.WO_OPEN | m.WO_ENDED, frozenset(m.WORK_ORDER_STATUS_PROPERTIES))
        self.assertFalse(m.WO_OPEN & m.WO_ENDED)
        self.assertEqual(m.ORDER_OPEN | m.ORDER_ENDED, frozenset(m.ORDER_STATUS_PROPERTIES))
        self.assertFalse(m.ORDER_OPEN & m.ORDER_ENDED)


def _flags(src, family, rel="services/example.py"):
    return offences_in_source(rel, textwrap.dedent(src), family)


class StatusLintEngineTests(SimpleTestCase):
    """Each shape below slipped past the regex part-status lint (12/17 pilot)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.part, cls.wo, cls.order = part_family(), work_order_family(), order_family()

    def test_a_module_constant_of_part_only_codes(self):
        # cycle_count GONE, shipping FROM_STOCK / NOT_SHIPPABLE, order_book HELD
        self.assertTrue(_flags('GONE = ("SCRAPPED", "CANCELLED", "SHIPPED", "DISMANTLED")\n', self.part))
        self.assertTrue(_flags('FROM_STOCK = ("IN_STOCK", "AWAITING_PICKUP")\n', self.part))
        self.assertTrue(_flags('HELD = frozenset({"ON_HOLD", "QUARANTINED"})\n', self.part))

    def test_a_list_read_through_another_name(self):
        # viewsets/mes_lite `status_val in (...)`
        self.assertTrue(_flags('''
            def f(r):
                status_val = r["part_status"]
                return status_val in ("REWORK_NEEDED", "REWORK_IN_PROGRESS")
        ''', self.part))

    def test_a_list_split_over_lines(self):
        self.assertTrue(_flags('''
            def f(qs):
                return qs.filter(part_status__in=[
                    "PENDING",
                    "IN_PROGRESS",
                ])
        ''', self.part))

    def test_a_choices_list_for_a_template(self):
        # template_generator's offered part statuses
        self.assertTrue(_flags('CHOICES = ["PENDING", "IN_PROGRESS", "IN_STOCK", "AWAITING_PICKUP"]\n',
                               self.part))

    def test_set_arithmetic_on_the_table(self):
        # `DISCARDED | {COMPLETED}` — through the module, or a name imported from it
        self.assertTrue(_flags('''
            from Tracker.models import part_status_meaning as status_meaning
            X = status_meaning.DISCARDED | {"COMPLETED"}
        ''', self.part))
        self.assertTrue(_flags('''
            from Tracker.models.part_status_meaning import DISCARDED
            X = DISCARDED | {"COMPLETED"}
        ''', self.part))
        self.assertTrue(_flags('''
            from . import part_status_meaning
            X = part_status_meaning.UNDER_A_HOLD | part_status_meaning.ENDED
        ''', self.part))

    def test_enum_members_anywhere(self):
        self.assertTrue(_flags('X = (PartsStatus.SHIPPED, PartsStatus.SCRAPPED)\n', self.part))
        self.assertTrue(_flags('X = [WorkOrderStatus.COMPLETED, WorkOrderStatus.CANCELLED]\n', self.wo))

    def test_work_order_and_order_lists_against_their_field(self):
        self.assertTrue(_flags("ok = wo.workorder_status in ('COMPLETED', 'CANCELLED')\n", self.wo))
        self.assertTrue(_flags("q = qs.exclude(work_order__workorder_status__in=['COMPLETED', 'CANCELLED'])\n",
                               self.wo))
        self.assertTrue(_flags('''
            LIVE = ('PENDING', 'IN_PROGRESS', 'ON_HOLD')
            q = qs.filter(workorder_status__in=LIVE)
        ''', self.wo))
        self.assertTrue(_flags("q = qs.exclude(order__order_status__in=['COMPLETED', 'CANCELLED'])\n",
                               self.order))
        self.assertTrue(_flags("x = r['order__order_status'] in ('COMPLETED', 'CANCELLED')\n", self.order))

    def test_what_isnt_a_status_list(self):
        # Shared codes alone, with no field: could be any enum's.
        self.assertFalse(_flags("X = ('COMPLETED', 'CANCELLED')\n", self.part))
        self.assertFalse(_flags("X = ('COMPLETED', 'CANCELLED')\n", self.wo))
        # A map of codes to labels or colours.
        self.assertFalse(_flags('COLOURS = {"IN_STOCK": "green", "QUARANTINED": "red"}\n', self.part))
        # A choices member: code and label.
        self.assertFalse(_flags('''
            class OrdersStatus(models.TextChoices):
                RFI = 'RFI', 'RFI'
        ''', self.order))
        # The home itself.
        self.assertFalse(_flags('X = ("IN_STOCK", "AWAITING_PICKUP")\n', self.part,
                                rel="models/part_status_meaning.py"))

    def test_part_only_codes_are_computed_not_listed(self):
        self.assertIn("QUARANTINED", self.part.specific)
        self.assertIn("IN_STOCK", self.part.specific)
        self.assertNotIn("COMPLETED", self.part.specific)   # work orders use it too
        self.assertEqual(self.order.specific, frozenset({"RFI"}))
