"""Tests for the terminal-status reversal guard.

Leaving a terminal status (especially SCRAPPED) is never a casual status change. Since
2026-11-30 there is no elevated way round it either: the only hand correction
(`correct_status`) moves between the ordinary statuses, and a scrapped, shipped or
completed unit is "set by its own action". CANCELLED is final.
"""
from django.contrib.auth import get_user_model

from Tracker.models import (
    Companies,
    Orders,
    OrdersStatus,
    Parts,
    PartsStatus,
    Tenant,
)
from Tracker.services.mes.part_status import correct_status
from Tracker.tests.base import TenantContextMixin, VectorTestCase


class TerminalReversalGuardTests(TenantContextMixin, VectorTestCase):
    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(
            name="Term Guard", slug="term-guard", tier="PRO"
        )
        self.set_tenant_context(self.tenant)
        User = get_user_model()
        self.operator = User.objects.create_user(
            username="term-op", email="op@term.test", password="x", tenant=self.tenant,
        )
        self.company = Companies.objects.create(tenant=self.tenant, name="Acme")
        self.order = Orders.objects.create(
            tenant=self.tenant,
            name="ORD-TG",
            company=self.company,
            order_status=OrdersStatus.IN_PROGRESS,
        )

    def _part(self, erp, status):
        return Parts.objects.create(
            tenant=self.tenant, ERP_id=erp, work_order=None, order=self.order,
            part_status=status,
        )

    def test_cannot_un_scrap(self):
        part = self._part("P-SCRAP1", PartsStatus.SCRAPPED)
        [result] = correct_status(self.tenant.id, [part.id], PartsStatus.IN_PROGRESS,
                                  reason="scrapped the wrong one", user=self.operator)
        self.assertFalse(result.ok)
        self.assertIn("set by its own action", result.error)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)  # unchanged

    def test_cancelled_is_final(self):
        part = self._part("P-CANC", PartsStatus.CANCELLED)
        [result] = correct_status(self.tenant.id, [part.id], PartsStatus.PENDING,
                                  reason="wanted after all", user=self.operator)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "A cancelled part stays cancelled.")
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.CANCELLED)

    def test_non_terminal_correction_is_unaffected(self):
        part = self._part("P-NORMAL", PartsStatus.PENDING)
        [result] = correct_status(self.tenant.id, [part.id], PartsStatus.IN_STOCK,
                                  reason="built before go-live, on the shelf", user=self.operator)
        self.assertTrue(result.ok, result.error)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_STOCK)
