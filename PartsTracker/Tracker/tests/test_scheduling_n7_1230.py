"""N7: a kept plan is still a plan. Only running work is a fact that may overlap other
facts; two planned ops of one person never overlap, held or slid or not (user ruling
12/30). Two held ops on one slot with one person on both: the re-solve's carry keeps the
person on the first only, and Dispatch's keep does the same with two kept plans that
clash. (Held where the crew can do them: off shift the fence frees them, crew_full, and
nothing is carried.)"""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import (
    Parts, Processes, ProcessStep, ScheduledTask, ScheduleResult, Steps, StepTiming, WorkOrder, WorkOrderStatus,
)
from Tracker.models.scheduling import SolverStatus
from Tracker.tests.test_scheduling_ops_81_1229 import _Shop

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
NEAR_END = datetime(2027, 1, 5, 15, 50, tzinfo=NY).astimezone(UTC)   # a Tuesday; the shift ends 16:00


class _TwoHeldOps(_Shop):

    def setUp(self):
        super().setUp()
        # A second person on the shift: with one, the crew can't hold both ops and the
        # fence frees them (crew_full) — nothing would be carried.
        from Tracker.models import User
        User.objects.create(username="op81b", email="op81b@o.test", tenant=self.tenant, user_type='INTERNAL',
                            is_active=True, default_shift=self.shift)
        # A step on no machine (a final check by hand), 30 minutes.
        self.final = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Final81", step_type="TASK")
        StepTiming.objects.create(tenant=self.tenant, step=self.final, cycle_time_minutes=30)
        self.checking = Processes.objects.create(tenant=self.tenant, name="Check81", part_type=self.pt)
        ProcessStep.objects.create(process=self.checking, step=self.final, order=1)
        self.parts = []
        for erp in ("WO-N7a", "WO-N7b"):
            wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=1, process=self.checking,
                                          workorder_status=WorkOrderStatus.IN_PROGRESS)
            self.parts.append(Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-1", part_type=self.pt,
                                                   work_order=wo, step=self.final))
        # The plan in force: both frozen, the same person on each, back to back up to the
        # shift's end — neither can still finish today, so both slide to the morning.
        self.live = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=NEAR_END - timedelta(hours=1),
                                                  horizon_end=NEAR_END + timedelta(days=30), is_active=True)
        for i, part in enumerate(self.parts):
            start = NEAR_END + timedelta(minutes=5 + 30 * i)
            ScheduledTask.objects.create(tenant=self.tenant, schedule=self.live, part=part, step=self.final,
                                         start_time=start, end_time=start + timedelta(minutes=30),
                                         fence_zone='frozen', assigned_operator=self.op)

    def _rows(self):
        return list(ScheduledTask.objects.filter(schedule__is_active=True, step=self.final).order_by('start_time'))


class CarryTests(_TwoHeldOps, TestCase):

    def test_two_held_ops_on_one_slot_dont_both_keep_the_person(self):
        """Held where the crew can do them (on shift, two people), one person on both —
        as the running scenario's re-solve met them (N7). Only running work may overlap."""
        from Tracker.services.scheduling.solver import solve_schedule
        morning = datetime(2027, 1, 6, 8, 30, tzinfo=NY).astimezone(UTC)
        slot = morning + timedelta(minutes=30)
        ScheduledTask.objects.filter(schedule=self.live).update(start_time=slot, end_time=slot + timedelta(minutes=30))
        ScheduleResult.objects.filter(pk=self.live.pk).update(horizon_start=morning - timedelta(hours=1))
        with mock.patch("django.utils.timezone.now", return_value=morning):
            result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE), result.infeasible_reason)
        a, b = self._rows()
        overlap = a.start_time < b.end_time and b.start_time < a.end_time
        self.assertFalse(overlap and a.assigned_operator_id == b.assigned_operator_id == self.op.id,
                         f"one person on both: {a.start_time:%H:%M}-{a.end_time:%H:%M}, "
                         f"{b.start_time:%H:%M}-{b.end_time:%H:%M}")


class DispatchKeepTests(_TwoHeldOps, TestCase):

    def test_two_kept_plans_that_clash_keep_the_person_on_the_first(self):
        """The sibling: the plan in force itself has them clashing (both frozen, one
        person). Dispatch keeps the earlier and fills the other."""
        from Tracker.services.scheduling.dispatch import dispatch_operators
        clash = NEAR_END + timedelta(days=1) - timedelta(hours=7, minutes=50)   # 8:00 tomorrow
        ScheduledTask.objects.filter(schedule=self.live).update(start_time=clash, end_time=clash + timedelta(minutes=30))
        with mock.patch("django.utils.timezone.now", return_value=NEAR_END):
            dispatch_operators(self.tenant)
        a, b = self._rows()
        self.assertFalse(a.assigned_operator_id == b.assigned_operator_id == self.op.id,
                         "Dispatch kept one person on two clashing plans")
