"""A targeted save writes updated_at (2026-12-03): save(update_fields=[...]) left "Last
updated" unchanged, since auto_now only reaches the database when the field is listed.
SecureModel.save appends it, except for a model's bookkeeping fields."""
from datetime import timedelta
from unittest import mock

from auditlog.models import LogEntry
from django.utils import timezone

from Tracker.models import Processes, PartTypes, WorkOrder, WorkOrderStatus
from Tracker.tests.base import TenantTestCase


class UpdatedAtBumpTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Nozzle")
        process = Processes.objects.create(tenant=self.tenant_a, name="Rebuild", part_type=pt)
        self.wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-UA", quantity=1, process=process,
                                           workorder_status=WorkOrderStatus.PENDING, notes="first")
        # Back-date it, so a bump is visible against the clock.
        self.old = timezone.now() - timedelta(days=3)
        WorkOrder.unscoped.filter(pk=self.wo.pk).update(updated_at=self.old)
        self.wo.refresh_from_db()

    def test_a_targeted_save_bumps_updated_at(self):
        self.wo.notes = "second"
        self.wo.save(update_fields=["notes"])
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.notes, "second")
        self.assertGreater(self.wo.updated_at, self.old)

    def test_a_save_of_only_ignored_fields_leaves_it(self):
        self.wo.notes = "second"
        with mock.patch.object(WorkOrder, "_updated_at_ignores", frozenset({"notes"})):
            self.wo.save(update_fields=["notes"])
        self.wo.refresh_from_db()
        self.assertEqual(self.wo.notes, "second")
        self.assertEqual(self.wo.updated_at, self.old)

    def test_a_save_that_changes_nothing_logs_nothing(self):
        before = LogEntry.objects.get_for_object(self.wo).count()
        self.wo.save(update_fields=["notes"])  # notes unchanged; only the timestamp moves
        self.assertEqual(LogEntry.objects.get_for_object(self.wo).count(), before)

    def test_the_bump_does_not_mark_the_schedule_stale(self):
        self.wo.notes = "second"
        with mock.patch("Tracker.signals._mark_active_schedule_stale") as stale:
            self.wo.save(update_fields=["notes"])
        stale.assert_not_called()
