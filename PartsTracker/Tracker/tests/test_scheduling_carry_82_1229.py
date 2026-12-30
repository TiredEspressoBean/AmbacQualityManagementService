"""Hand-chosen and held operators survive a re-solve (user ruling 12/29): a frozen,
planner-pinned or hand-chosen task the solve names nobody for keeps the previous plan's
operator and hand-chosen flag — while that person is still on the crew and qualified;
otherwise it's cleared and left for Dispatch."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import (
    Equipments, Parts, ScheduledTask, ScheduleResult, TrainingRecord, TrainingRequirement, TrainingType, User,
    WorkOrder,
    WorkOrderStatus,
)
from Tracker.tests.test_scheduling_ops_81_1229 import _Shop

NY = ZoneInfo("America/New_York")
MORNING = datetime(2027, 1, 5, 8, 30, tzinfo=NY).astimezone(ZoneInfo("UTC"))   # a Tuesday, on shift


class CarryHeldOperatorsTests(_Shop, TestCase):

    def setUp(self):
        super().setUp()
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)

    def _planned(self, erp, **task):
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=1, process=self.process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        part = Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-1", part_type=self.pt, work_order=wo,
                                    step=self.step)
        live = ScheduleResult.objects.filter(tenant=self.tenant, is_active=True).first() or \
            ScheduleResult.objects.create(tenant=self.tenant, horizon_start=MORNING,
                                          horizon_end=MORNING + timedelta(days=30), is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=live, part=part, step=self.step,
                                     machine=self.machine, **task)
        return part

    def _solve(self):
        from Tracker.services.scheduling.solver import solve_schedule
        with mock.patch("django.utils.timezone.now", return_value=MORNING):
            return solve_schedule(self.tenant, time_limit_seconds=15)

    def test_a_hand_chosen_operator_and_a_frozen_ones_survive_a_re_solve(self):
        chosen = self._planned("WO-82a", start_time=MORNING + timedelta(hours=5), end_time=MORNING + timedelta(hours=7),
                               assigned_operator=self.op, operator_pinned=True)
        frozen = self._planned("WO-82b", start_time=MORNING + timedelta(hours=1), end_time=MORNING + timedelta(hours=3),
                               assigned_operator=self.op, fence_zone='frozen')
        result = self._solve()
        a = ScheduledTask.objects.get(schedule=result, part=chosen)
        b = ScheduledTask.objects.get(schedule=result, part=frozen)
        self.assertEqual((a.assigned_operator_id, a.operator_pinned), (self.op.id, True))
        self.assertEqual(b.assigned_operator_id, self.op.id)

    def test_one_no_longer_on_the_crew_or_qualified_is_cleared_for_dispatch(self):
        gone = User.objects.create(username="gone82", email="gone82@o.test", tenant=self.tenant,
                                   user_type='INTERNAL', is_active=False)
        left = self._planned("WO-82c", start_time=MORNING + timedelta(hours=2), end_time=MORNING + timedelta(hours=4),
                             assigned_operator=gone, operator_pinned=True)
        # A training the step now needs, which op81 doesn't hold.
        gate = TrainingType.objects.create(tenant=self.tenant, name="Turn cert 82")
        TrainingRequirement.objects.create(tenant=self.tenant, training_type=gate, step=self.step)
        certified = User.objects.create(username="cert82", email="cert82@o.test", tenant=self.tenant,
                                        user_type='INTERNAL', is_active=True, default_shift=self.shift)
        TrainingRecord.objects.create(tenant=self.tenant, user=certified, training_type=gate,
                                      completed_date=MORNING.date())
        unqual = self._planned("WO-82d", start_time=MORNING + timedelta(hours=6),
                               end_time=MORNING + timedelta(hours=8), assigned_operator=self.op, operator_pinned=True)
        result = self._solve()
        for part in (left, unqual):
            t = ScheduledTask.objects.get(schedule=result, part=part)
            self.assertEqual((t.assigned_operator_id, t.operator_pinned), (None, False), part.ERP_id)
