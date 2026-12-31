"""N8b: running work is a fact the plan holds whatever its job's release, date or hold
(rulings 12/29, 12/30). The detailed solve dropped an unreleased (manual release),
far-dated or held job whole, and its running op with it — the board showed the machine
free while a unit was on it. Only the running op is held; nothing else of such a job is
planned."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import Parts, PartsStatus, StepExecution, WorkOrder, WorkOrderStatus
from Tracker.tests.test_scheduling_ops_81_1229 import _Shop

NY = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 5, 10, 0, tzinfo=NY).astimezone(ZoneInfo("UTC"))   # a Tuesday on shift


class RunningFactsTests(_Shop, TestCase):

    def _manual(self):
        from Tracker.models import OptimizationConfig
        from Tracker.models.scheduling import ReleaseMode
        OptimizationConfig.objects.update_or_create(tenant=self.tenant,
                                                    defaults={'release_mode': ReleaseMode.MANUAL})

    def _waiting_part(self, part):
        return Parts.objects.create(tenant=self.tenant, ERP_id=f"{part.ERP_id}-w", part_type=self.pt,
                                    work_order=part.work_order, step=self.step, part_status=PartsStatus.PENDING)

    def _in_solve(self):
        from Tracker.services.scheduling.data import get_active_workorders
        with mock.patch("django.utils.timezone.now", return_value=NOW):
            wos = get_active_workorders(self.tenant)
        return {p.part_id: p for w in wos for p in w.parts}

    def _check(self, part, waiting):
        parts = self._in_solve()
        self.assertIn(part.id, parts, "a running op left out of the solve")
        self.assertTrue(parts[part.id].in_progress)
        self.assertNotIn(waiting.id, parts, "the rest of a job the solve leaves out was planned")

    def test_a_running_op_of_an_unreleased_job_stays_in_the_solve(self):
        self._manual()
        part = self._running_part("WO-8b1", started=NOW - timedelta(minutes=30))
        self._check(part, self._waiting_part(part))

    def test_a_running_op_of_a_far_dated_job_stays_in_the_solve(self):
        part = self._running_part("WO-8b2", started=NOW - timedelta(minutes=30))
        WorkOrder.objects.filter(pk=part.work_order_id).update(expected_start=(NOW + timedelta(days=400)).date())
        self._check(part, self._waiting_part(part))

    def test_a_running_op_of_a_held_job_stays_in_the_solve(self):
        part = self._running_part("WO-8b3", started=NOW - timedelta(minutes=30))
        WorkOrder.objects.filter(pk=part.work_order_id).update(workorder_status=WorkOrderStatus.ON_HOLD)
        self._check(part, self._waiting_part(part))

    def test_the_board_holds_the_machine_for_it(self):
        from Tracker.models import ScheduledTask
        from Tracker.services.scheduling.solver import solve_schedule
        self._manual()
        part = self._running_part("WO-8b4", started=NOW - timedelta(minutes=30))
        from Tracker.tests.test_scheduling_ops_81_1229 import _record_machine
        _record_machine(part, self.step, self.machine)
        with mock.patch("django.utils.timezone.now", return_value=NOW):
            solve_schedule(self.tenant, time_limit_seconds=15)
        task = ScheduledTask.objects.filter(schedule__is_active=True, part=part, step=self.step).first()
        self.assertIsNotNone(task, "the running op isn't on the board")
        self.assertEqual(task.machine_id, self.machine.id)
