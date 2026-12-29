"""A step rollback marks the finished visit it undoes (undone_at / undone_by, user ruling
12/29): the visit stays COMPLETED on record but is no longer a step done — out of the
operator day's "completed today" and "last finished", and shown in the part's history."""
from django.utils import timezone

from Tracker.models import (
    Parts, PartTypes, Processes, ProcessStep, StepEdge, StepExecution, Steps, WorkOrder,
)
from Tracker.models.mes_lite import EdgeType
from Tracker.tests.base import TenantTestCase


class RollbackUndoesTheCompletionTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        pt = PartTypes.objects.create(tenant=t, name="Injector RB")
        process = Processes.objects.create(tenant=t, name="P-RB", part_type=pt)
        self.first = Steps.objects.create(tenant=t, name="Lap RB", part_type=pt, rollback_requires_approval=False)
        second = Steps.objects.create(tenant=t, name="Pack RB", part_type=pt, rollback_requires_approval=False)
        ProcessStep.objects.create(process=process, step=self.first, order=1)
        ProcessStep.objects.create(process=process, step=second, order=2)
        StepEdge.objects.create(process=process, from_step=self.first, to_step=second, edge_type=EdgeType.DEFAULT)
        wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-RB", quantity=1, workorder_status="IN_PROGRESS",
                                      process=process)
        self.part = Parts.objects.create(tenant=t, ERP_id="RB-1", part_type=pt, work_order=wo,
                                         step=self.first, part_status="IN_PROGRESS")

    def test_the_undone_visit_is_marked_and_stops_counting(self):
        from auditlog.models import LogEntry
        from Tracker.services.mes.operator_day import my_day
        from Tracker.services.mes.parts import advance_part_step, rollback_part_step
        done = StepExecution.objects.create(tenant=self.tenant_a, part=self.part, step=self.first,
                                            visit_number=1, status="IN_PROGRESS", assigned_to=self.user_a,
                                            started_at=timezone.now())
        advance_part_step(self.part, operator=self.user_a, skip_gate_check=True)
        done.refresh_from_db()
        self.assertEqual(done.status, "COMPLETED")
        self.assertEqual(my_day(self.tenant_a, self.user_a)['completed_today'], 1)

        self.part.refresh_from_db()
        rollback_part_step(self.part, self.user_a, reason="Advanced it by mistake")
        done.refresh_from_db()
        self.assertEqual(done.status, "COMPLETED")             # still worked, on record
        self.assertIsNotNone(done.undone_at)
        self.assertEqual(done.undone_by_id, self.user_a.id)
        self.assertFalse(StepExecution.objects.completed().filter(pk=done.pk).exists())
        day = my_day(self.tenant_a, self.user_a)
        self.assertEqual((day['completed_today'], day['last_finished']), (0, None))
        changes = [e.changes for e in LogEntry.objects.get_for_object(done)]
        self.assertTrue(any('undone_at' in (c or {}) for c in changes), changes)
