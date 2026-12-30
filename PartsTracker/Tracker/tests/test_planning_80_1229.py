"""Planning round 3 and displays round 4. A re-solve never hides a slip; a promise counts
in full the load owed by its date, and material short by the due date; only a completed
visit finished without a start counts as worked; an order owes back only the units that
will ship to its customer, and a new-build line is never chipped for cores."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import Parts, ScheduledTask, ScheduleResult, StepExecution
from Tracker.tests.test_planning_rccp import _RccpFixture

UTC = ZoneInfo("UTC")


class AReSolveNeverHidesASlipTests(_RccpFixture, TestCase):

    def _plan(self, at, active=False):
        s = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=at,
                                          horizon_end=at + timedelta(days=30), is_active=active,
                                          activated_at=at)
        ScheduleResult.objects.filter(pk=s.pk).update(created_at=at)
        s.refresh_from_db()
        return s

    def _part(self, erp):
        now = timezone.now()
        return Parts.objects.get(work_order=self._wo(1, due=now.date() + timedelta(days=9), erp=erp))

    def test_a_running_ops_re_pinned_task_is_never_its_due_task(self):
        from Tracker.services.scheduling.adherence import adherence_ops
        now = timezone.now()
        part = self._part("WO-RP")
        a = self._plan(now - timedelta(hours=3))
        b = self._plan(now - timedelta(minutes=65), active=True)   # re-solved while it ran
        slot = (now - timedelta(minutes=120), now - timedelta(minutes=60))
        began = now - timedelta(minutes=70)                          # 50 min late
        ScheduledTask.objects.create(tenant=self.tenant, schedule=a, part=part, step=self.step,
                                     start_time=slot[0], end_time=slot[1], actual_start=began)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=b, part=part, step=self.step,
                                     start_time=now - timedelta(minutes=65), end_time=now - timedelta(minutes=5),
                                     in_progress=True, actual_start=began,
                                     planned_start_at_start=slot[0], planned_end_at_start=slot[1])
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="IN_PROGRESS",
                                     started_at=began)
        ops = adherence_ops(self.tenant, now=now)
        self.assertEqual([(o["state"], o["planned_start"]) for o in ops], [("running", slot[0])])

    def test_an_op_whose_slot_had_begun_unstarted_is_judged_on_that_slot(self):
        from Tracker.services.scheduling.adherence import adherence_ops
        now = timezone.now()
        part = self._part("WO-SB")
        a = self._plan(now - timedelta(hours=3))
        b = self._plan(now - timedelta(minutes=90), active=True)   # the slot had begun, nothing started
        slot = (now - timedelta(minutes=120), now - timedelta(minutes=60))
        ScheduledTask.objects.create(tenant=self.tenant, schedule=a, part=part, step=self.step,
                                     start_time=slot[0], end_time=slot[1])
        ScheduledTask.objects.create(tenant=self.tenant, schedule=b, part=part, step=self.step,
                                     start_time=now - timedelta(minutes=80), end_time=now - timedelta(minutes=20),
                                     actual_start=now - timedelta(minutes=80), actual_end=now - timedelta(minutes=20))
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="COMPLETED",
                                     started_at=now - timedelta(minutes=80), exited_at=now - timedelta(minutes=20))
        ops = adherence_ops(self.tenant, now=now)
        self.assertEqual([(o["state"], o["planned_start"]) for o in ops], [("done", slot[0])])


class OnlyACompletionCountsAsWorkedTests(_RccpFixture, TestCase):

    def test_a_cancelled_visit_never_started_isnt_a_phantom_done(self):
        from Tracker.services.scheduling.adherence import adherence_ops
        now = timezone.now()
        part = Parts.objects.get(work_order=self._wo(1, due=now.date() + timedelta(days=9), erp="WO-CX"))
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="CANCELLED",
                                     visit_number=1, exited_at=now - timedelta(hours=5))
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="COMPLETED",
                                     visit_number=2, started_at=now - timedelta(hours=3),
                                     exited_at=now - timedelta(hours=2))
        plan = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now - timedelta(hours=8),
                                             horizon_end=now + timedelta(days=30), is_active=True,
                                             activated_at=now - timedelta(hours=8))
        ScheduleResult.objects.filter(pk=plan.pk).update(created_at=now - timedelta(hours=8))
        ScheduledTask.objects.create(tenant=self.tenant, schedule=plan, part=part, step=self.step,
                                     start_time=now - timedelta(hours=4), end_time=now - timedelta(hours=3, minutes=30))
        ops = adherence_ops(self.tenant, now=now)
        self.assertEqual([(o["state"], o["actual_start"]) for o in ops], [("done", now - timedelta(hours=3))])

    def test_execution_start_falls_back_to_arrival_only_for_a_completion(self):
        from Tracker.services.scheduling.actuals import execution_start
        t = timezone.now()
        for status, expect in (("COMPLETED", t), ("CANCELLED", None), ("ROLLED_BACK", None)):
            with self.subTest(status=status):
                self.assertEqual(execution_start(started_at=None, entered_at=t, exited_at=t, status=status), expect)


class PromiseCountsLoadOwedByItsDateTests(_RccpFixture, TestCase):

    def test_load_due_before_the_target_counts_in_full(self):
        from Tracker.services.planning import rccp
        now = datetime(2027, 1, 4, 10, 0, tzinfo=UTC)   # a Monday; ~54 h of crew by the 12th
        self._wo(40, due=date(2027, 1, 8), erp="WO-D8")  # due before the target, not yet overdue
        r = rccp.capable_to_promise(self.tenant, self.pt.id, 20, date(2027, 1, 12), months=3, now=now)
        self.assertFalse(r["feasible"], r)   # 40 + 20 > 54; prorated, 40 h read as ~12


class OlderLiveVersionsTests(_RccpFixture, TestCase):

    def test_timing_comparison_includes_an_older_version_still_running_work(self):
        from Tracker.models import Steps, StepTiming
        from Tracker.services.scheduling.measured import compare_step_timings
        old = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Cut v1", step_type="TASK",
                                   work_center=self.wc, is_current_version=False)
        StepTiming.objects.create(tenant=self.tenant, step=old, cycle_time_minutes=45)
        self.assertIn(old.id, {c.step_id for c in compare_step_timings(self.tenant)})


class InfeasibilityCountsTheSolversSetTests(_RccpFixture, TestCase):

    def test_units_not_yet_created_arent_load_for_a_failed_solve(self):
        from Tracker.models import WorkOrder, WorkOrderStatus
        from Tracker.services.planning import rccp
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-UN", workorder_status=WorkOrderStatus.IN_PROGRESS,
                                      quantity=10, process=self.process,
                                      expected_completion=timezone.now().date() + timedelta(days=5))
        Parts.objects.create(tenant=self.tenant, ERP_id="WO-UN-P0", part_type=self.pt, work_order=wo, step=self.step)
        now = timezone.now()
        figures = rccp.load_and_capacity(self.tenant, rccp.window_bucket(self.tenant, now, now + timedelta(days=30)))
        self.assertEqual(figures["labor"]["required_hours"], 1.0)


class HeldSinceTheSolveTests(_RccpFixture, TestCase):

    def test_an_order_held_after_the_last_solve_is_reported_as_dropped_next(self):
        from Tracker.models import WorkOrder, WorkOrderStatus
        from Tracker.services.scheduling.diagnostics import diagnose_unscheduled
        now = timezone.now()
        wo = self._wo(1, due=now.date() + timedelta(days=9), erp="WO-HS")
        board = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now,
                                              horizon_end=now + timedelta(days=30), is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=board, part=Parts.objects.get(work_order=wo),
                                     step=self.step, start_time=now + timedelta(hours=2),
                                     end_time=now + timedelta(hours=3))
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)
        row = next(r for r in diagnose_unscheduled(self.tenant)["work_orders"] if r["erp_id"] == "WO-HS")
        self.assertEqual(row["reason"], "on_hold")
        self.assertIn("next solve drops", row["detail"])
