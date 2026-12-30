"""A promise clears material lead time too (user ruling 12/29, the job-shop level): the
order's bought items netted as the material outlook nets them; an item short by the due
month dates the earliest promise at today + its purchase lead time; an undated incoming
lot counts as nothing; a short item with no lead time is named and doesn't block. In a
New York plant, an evening included."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import BOM, BOMLine, Material, MaterialLot
from Tracker.services.planning import rccp
from Tracker.tests.test_planning_rccp import _RccpFixture

NY = ZoneInfo("America/New_York")
EVENING = datetime(2026, 12, 29, 20, 30, tzinfo=NY)   # 01:30 UTC on the 30th


class CtpMaterialTests(_RccpFixture, TestCase):

    def setUp(self):
        super().setUp()
        self.tenant.default_timezone = "America/New_York"
        self.tenant.save(update_fields=["default_timezone"])
        self.kit = Material.objects.create(tenant=self.tenant, name="Nozzle kit", part_number="NK-1",
                                           purchase_lead_time_days=21)
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, bom_type='ASSEMBLY',
                                 status='RELEASED', version=1)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=self.kit, quantity=1, source='BUY',
                               consumed_at_step=self.step)

    def _quote(self, days):
        with mock.patch("django.utils.timezone.now", return_value=EVENING.astimezone(ZoneInfo("UTC"))):
            return rccp.capable_to_promise(self.tenant, self.pt.id, 2, EVENING.date() + timedelta(days=days),
                                           months=6, now=EVENING)

    def _lot(self, qty, **kw):
        return MaterialLot.objects.create(tenant=self.tenant, material=self.kit, lot_number=f"L{qty}{len(kw)}",
                                          quantity=Decimal(qty), quantity_remaining=Decimal(qty),
                                          unit_of_measure="EA", **kw)

    def test_no_short_items_changes_nothing(self):
        self._lot(10, status="ACCEPTED", received_date=EVENING.date())
        r = self._quote(10)
        self.assertFalse(r["material_short"])
        self.assertIsNone(r["material_ready_date"])
        self.assertTrue(r["feasible"], r)

    def test_a_short_item_dates_the_promise_at_its_lead_time(self):
        r = self._quote(10)
        self.assertTrue(r["material_short"])
        self.assertFalse(r["feasible"])
        # From the plant's day (the 29th in New York), not UTC's 30th.
        self.assertEqual(r["material_ready_date"], "2027-01-19")
        self.assertEqual(r["earliest_promise_date"], "2027-01-19")
        self.assertIn("Nozzle kit short, 21-day purchase lead time", r["lead_reason"])
        self.assertTrue(self._quote(30)["feasible"])

    def test_an_undated_incoming_lot_counts_as_nothing(self):
        self._lot(10, status="ON_ORDER", promised_date=None)
        self.assertTrue(self._quote(10)["material_short"])
        self._lot(5, status="ON_ORDER", promised_date=EVENING.date() + timedelta(days=3))
        self.assertFalse(self._quote(10)["material_short"])

    def test_a_lot_promised_after_the_due_date_doesnt_cover_it_even_that_month(self):
        # Due Jan 8; the lot is promised Jan 20 — the same month, after the date.
        self._lot(10, status="ON_ORDER", promised_date=EVENING.date() + timedelta(days=22))
        self.assertTrue(self._quote(10)["material_short"])
        self._lot(5, status="ON_ORDER", promised_date=EVENING.date() + timedelta(days=5))
        self.assertFalse(self._quote(10)["material_short"])

    def test_a_short_item_with_no_lead_time_is_named_and_doesnt_block(self):
        Material.objects.filter(pk=self.kit.pk).update(purchase_lead_time_days=None)
        r = self._quote(10)
        self.assertFalse(r["material_short"])
        self.assertEqual([i["name"] for i in r["material_no_lead_time"]], ["Nozzle kit"])
        self.assertTrue(r["feasible"], r)
