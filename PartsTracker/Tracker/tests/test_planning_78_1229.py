"""Planning round 2: diagnostics name a life-limited unit (ids compared as the solver
compares them; a running one stays planned); overdue load counts in full in a promise;
adherence judges each op once against the plan in force when it fell due; held released
work is committed load; a revisit doesn't take over the first visit's actuals; a work
centre with steps can't be deleted, and a deleted one isn't capacity."""
from datetime import date, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    Parts, ScheduledTask, ScheduleResult, StepExecution, WorkCenter, WorkOrder, WorkOrderStatus,
)
from Tracker.services.planning import rccp
from Tracker.tests.test_planning_rccp import _RccpFixture

UTC = ZoneInfo("UTC")


class PlanningRound2Tests(_RccpFixture, TestCase):

    def test_a_life_limited_unit_is_named_and_a_running_one_stays_planned(self):
        from Tracker.services.scheduling.diagnostics import diagnose_unscheduled
        today = timezone.now().date()
        wo = self._wo(2, due=today + timedelta(days=9), erp="WO-LL")
        p0, p1 = Parts.objects.filter(work_order=wo).order_by("ERP_id")
        StepExecution.objects.create(tenant=self.tenant, part=p1, step=self.step, status="IN_PROGRESS",
                                     started_at=timezone.now())
        # The running one is on the board, as the solver plans it.
        now = timezone.now()
        board = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now,
                                              horizon_end=now + timedelta(days=30), is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=board, part=p1, step=self.step,
                                     start_time=now, end_time=now + timedelta(hours=1), in_progress=True)
        with mock.patch("Tracker.services.scheduling.data._life_limited_part_ids",
                        return_value={str(p0.id), str(p1.id)}):   # str ids, as the solver's set holds
            row = next(r for r in diagnose_unscheduled(self.tenant)["work_orders"] if r["erp_id"] == "WO-LL")
        self.assertEqual(row["reason"], "life_limit", row)
        self.assertIn(p0.ERP_id, row["detail"])
        self.assertNotIn(p1.ERP_id, row["detail"])   # running: still planned

    def test_overdue_load_counts_in_full_before_a_due_date(self):
        now = datetime(2027, 1, 4, 10, 0, tzinfo=UTC)   # a Monday, early in the month
        self._wo(60, due=date(2027, 1, 3), erp="WO-LATE")   # 60 h already overdue
        r = rccp.capable_to_promise(self.tenant, self.pt.id, 5, date(2027, 1, 12), months=3, now=now)
        self.assertFalse(r["feasible"], r)   # ~54 h by the 12th, all owed to the backlog first

    def test_held_released_work_is_committed_load(self):
        from Tracker.services.planning.workload_control import recommend_release
        today = timezone.now().date()
        held = self._wo(3, due=today + timedelta(days=5), erp="WO-HELD78")
        WorkOrder.objects.filter(pk=held.pk).update(released_at=timezone.now(),
                                                    workorder_status=WorkOrderStatus.ON_HOLD)
        labor = next(r for r in recommend_release(self.tenant)["resources"] if r["name"].startswith("Labor"))
        self.assertGreater(labor["committed_hours"], 0)

    def test_a_work_centre_with_steps_cant_be_deleted_and_a_deleted_one_isnt_capacity(self):
        from Tracker.services.mes.work_centers import delete_refusal
        self.assertIn("Cut", delete_refusal(self.wc))
        WorkCenter.objects.filter(pk=self.wc.pk).update(archived=True)
        ref = rccp._load_reference(self.tenant)
        self.assertNotIn(self.step.id, ref.step_wc)


class AdherenceRound2Tests(_RccpFixture, TestCase):

    def _plan(self, solved, live):
        s = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=solved,
                                          horizon_end=solved + timedelta(days=30), is_active=False,
                                          activated_at=live)
        ScheduleResult.objects.filter(pk=s.pk).update(created_at=solved)
        s.refresh_from_db()
        return s

    def test_work_done_between_solve_and_go_live_is_done_not_missed(self):
        from Tracker.services.scheduling.adherence import adherence_ops
        now = timezone.now()
        part = Parts.objects.get(work_order=self._wo(1, due=now.date() + timedelta(days=9), erp="WO-G"))
        plan = self._plan(now - timedelta(hours=6), now - timedelta(hours=3))
        ScheduleResult.objects.filter(pk=plan.pk).update(is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=plan, part=part, step=self.step,
                                     start_time=now - timedelta(hours=2, minutes=30),
                                     end_time=now - timedelta(hours=2))
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="COMPLETED",
                                     started_at=now - timedelta(hours=5), exited_at=now - timedelta(hours=4))
        states = [o["state"] for o in adherence_ops(self.tenant, now=now)]
        self.assertNotIn("missed", states)

    def test_an_op_replanned_and_started_late_is_one_row_judged_on_its_first_slot(self):
        from Tracker.services.scheduling.adherence import adherence_ops
        now = timezone.now()
        part = Parts.objects.get(work_order=self._wo(1, due=now.date() + timedelta(days=9), erp="WO-R"))
        a = self._plan(now - timedelta(hours=10), now - timedelta(hours=10))
        b = self._plan(now - timedelta(hours=4), now - timedelta(hours=4))
        ScheduleResult.objects.filter(pk=b.pk).update(is_active=True)
        slot_a = now - timedelta(hours=6)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=a, part=part, step=self.step,
                                     start_time=slot_a - timedelta(hours=1), end_time=slot_a)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=b, part=part, step=self.step,
                                     start_time=now - timedelta(hours=3), end_time=now - timedelta(hours=2),
                                     actual_start=now - timedelta(hours=3), actual_end=now - timedelta(hours=2))
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="COMPLETED",
                                     started_at=now - timedelta(hours=3), exited_at=now - timedelta(hours=2))
        ops = adherence_ops(self.tenant, now=now)
        self.assertEqual([o["state"] for o in ops], ["done"])
        self.assertEqual(ops[0]["planned_end"], slot_a)   # late against the slot it fell due in


class RevisitActualsTests(_RccpFixture, TestCase):

    def test_an_unplanned_revisit_doesnt_take_over_the_first_visits_actuals(self):
        from Tracker.services.scheduling.actuals import record_execution_actuals
        now = timezone.now()
        part = Parts.objects.get(work_order=self._wo(1, due=now.date() + timedelta(days=9), erp="WO-V"))
        plan = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now - timedelta(days=1),
                                             horizon_end=now + timedelta(days=30), is_active=True,
                                             activated_at=now - timedelta(days=1))
        ScheduleResult.objects.filter(pk=plan.pk).update(created_at=now - timedelta(days=1))
        task = ScheduledTask.objects.create(tenant=self.tenant, schedule=plan, part=part, step=self.step,
                                            start_time=now - timedelta(hours=8), end_time=now - timedelta(hours=7))
        first = StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, visit_number=1,
                                             status="COMPLETED", started_at=now - timedelta(hours=8),
                                             exited_at=now - timedelta(hours=7))
        record_execution_actuals(first)
        revisit = StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, visit_number=2,
                                               status="IN_PROGRESS", started_at=now - timedelta(hours=1))
        record_execution_actuals(revisit)
        task.refresh_from_db()
        self.assertEqual((task.actual_start, task.actual_end), (first.started_at, first.exited_at))
