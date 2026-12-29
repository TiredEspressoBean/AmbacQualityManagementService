"""The first piece's wait for QA's buy-off isn't measured as work (user ruling 12/29):
measured setup and run stop at the hand-off (FPIRecord.ready_for_buyoff_at), stamped when
a completion attempt is held only by the buy-off. A record with no stamp keeps today's
measurement."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    FPIRecord, FPIStatus, Parts, PartTypes, Processes, StepExecution, Steps, Tenant, WorkOrder,
    WorkOrderStatus,
)
from Tracker.services.scheduling.measured import measure_step_timings
from Tracker.tests.base import TenantContextMixin


class BuyoffWaitTests(TenantContextMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Buyoff", slug="buyoff-wait", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Injector")
        self.process = Processes.objects.create(tenant=self.tenant, name="P", part_type=self.pt)
        self.step = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Lap", step_type="TASK")
        self.t0 = timezone.now() - timedelta(days=30)
        self._n = 0

    def _run(self, pieces, minutes):
        """One work order of `pieces` parts through the step lock-step, taking `minutes`."""
        self._n += 1
        start = self.t0 + timedelta(hours=self._n * 10)
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=f"WO-B{self._n}",
                                      workorder_status=WorkOrderStatus.IN_PROGRESS,
                                      quantity=pieces, process=self.process)
        for i in range(pieces):
            part = Parts.objects.create(tenant=self.tenant, ERP_id=f"P-B{self._n}-{i}",
                                        part_type=self.pt, work_order=wo, step=self.step)
            ex = StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step,
                                              visit_number=1, status="COMPLETED")
            StepExecution.objects.filter(pk=ex.pk).update(
                started_at=start, exited_at=start + timedelta(minutes=minutes))
        return wo, start

    def test_a_forty_minute_buyoff_wait_isnt_measured(self):
        for _ in range(4):
            self._run(1, 10)
        wo, start = self._run(1, 50)   # 10 minutes of work, then 40 waiting for QA
        part = wo.parts.get()
        FPIRecord.objects.create(tenant=self.tenant, work_order=wo, step=self.step, part_type=self.pt,
                                 designated_part=part, status=FPIStatus.PASSED,
                                 ready_for_buyoff_at=start + timedelta(minutes=10),
                                 inspected_at=start + timedelta(minutes=50))
        m = measure_step_timings(self.tenant)[self.step.id]
        self.assertAlmostEqual(m.per_piece_minutes, 10, places=1)

    def test_without_a_hand_off_stamp_the_measurement_is_unchanged(self):
        for _ in range(4):
            self._run(1, 10)
        wo, start = self._run(1, 50)
        FPIRecord.objects.create(tenant=self.tenant, work_order=wo, step=self.step, part_type=self.pt,
                                 designated_part=wo.parts.get(), status=FPIStatus.PASSED,
                                 inspected_at=start + timedelta(minutes=50))
        m = measure_step_timings(self.tenant)[self.step.id]
        self.assertGreater(m.per_piece_minutes, 10)

    def test_a_completion_held_only_by_the_buyoff_stamps_the_hand_off(self):
        from Tracker.services.qms.first_piece import FPI_BLOCKER, note_ready_for_buyoff
        wo, _ = self._run(1, 5)
        part = wo.parts.get()
        fpi = FPIRecord.objects.create(tenant=self.tenant, work_order=wo, step=self.step, part_type=self.pt,
                                       designated_part=part, status=FPIStatus.PENDING)
        visit = StepExecution.objects.get(part=part)
        note_ready_for_buyoff(visit, ["Substeps incomplete", f"{FPI_BLOCKER}: waiting"])
        fpi.refresh_from_db()
        self.assertIsNone(fpi.ready_for_buyoff_at)   # not only the buy-off: work left
        note_ready_for_buyoff(visit, [f"{FPI_BLOCKER}: waiting"])
        fpi.refresh_from_db()
        stamped = fpi.ready_for_buyoff_at
        self.assertIsNotNone(stamped)
        note_ready_for_buyoff(visit, [f"{FPI_BLOCKER}: waiting"])
        fpi.refresh_from_db()
        self.assertEqual(fpi.ready_for_buyoff_at, stamped)   # the first hand-off stands
