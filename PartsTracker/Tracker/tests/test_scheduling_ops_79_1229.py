"""Scheduling operations round 2. Dispatch: kept assignments are facts (never in a hard
no-overlap that can contradict them) and occupy only their attended part; the continuity
polish never double-books a kept operator; Dispatch works from what's true now. One
activity at a time; a running op can't be moved; breaks apply to overtime; staleness is
judged against when the data was read; a later-step pin never splits a running lot."""
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    Parts, StepExecution, Steps, TimeEntry, TrainingRecord, TrainingRequirement, TrainingType,
    UserWorkCenterMembership, WorkCenter, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_scheduling_ops_77_1229 import _Board


class KeptAreFactsTests(_Board, TestCase):

    def test_a_running_op_crossing_lunch_doesnt_make_dispatch_infeasible(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        op, other = self._op("op79a"), self._op("op79b")
        # op79a is running a two-hour op and clocked out for lunch in the middle of it.
        running = self._task(self.parts[0], self.now - timedelta(minutes=30), hours=2, in_progress=True)
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, assigned_to=op,
                                     status="IN_PROGRESS", started_at=self.now - timedelta(minutes=30))
        TimeEntry.objects.create(tenant=self.tenant, user=op, entry_type='LUNCH', start_time=self.now,
                                 end_time=self.now + timedelta(minutes=30))
        # Tomorrow mid-morning in the plant: inside the shift whatever time the test runs.
        at = datetime.combine(timezone.localtime(self.now, ZoneInfo("America/New_York")).date() + timedelta(days=1),
                              dtime(10, 0), ZoneInfo("America/New_York"))
        later = self._task(self.parts[1], at)
        s = dispatch_operators(self.tenant, self.sched)
        later.refresh_from_db()
        running.refresh_from_db()
        self.assertEqual(s.status, 'ok')
        self.assertIsNotNone(later.assigned_operator_id)
        self.assertEqual(running.assigned_operator_id, op.id)


class ContinuityNeverDoubleBooksTests(_Board, TestCase):

    def test_the_continuity_polish_doesnt_hand_a_kept_operator_a_clashing_lot(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        a, b = self._op("op79c"), self._op("op79d")
        w1 = WorkCenter.objects.create(tenant=self.tenant, name="W1-79", code="W179")
        w2 = WorkCenter.objects.create(tenant=self.tenant, name="W2-79", code="W279")
        UserWorkCenterMembership.objects.create(tenant=self.tenant, user=a, work_center=w1, is_primary=True)
        UserWorkCenterMembership.objects.create(tenant=self.tenant, user=b, work_center=w2, is_primary=True)
        s_p = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="P79", step_type="TASK")
        s_r = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="R79", step_type="TASK", work_center=w1)
        s_q = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Q79", step_type="TASK", work_center=w2)
        s_k = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="K79", step_type="TASK")
        only_a = TrainingType.objects.create(tenant=self.tenant, name="P-only-79")
        TrainingRequirement.objects.create(tenant=self.tenant, training_type=only_a, step=s_p)
        TrainingRecord.objects.create(tenant=self.tenant, user=a, training_type=only_a,
                                      completed_date=timezone.now().date())
        wo2 = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-79b", quantity=2, process=self.process,
                                       workorder_status=WorkOrderStatus.IN_PROGRESS)
        extra = [Parts.objects.create(tenant=self.tenant, ERP_id=f"P79-{i}", part_type=self.pt,
                                      work_order=wo2 if i == 0 else self.wo, step=self.step) for i in range(2)]
        h = lambda n: self.now + timedelta(hours=n)  # noqa: E731
        p = self._task(self.parts[0], h(2), step=s_p)            # WO-77, only op79c is trained
        q = self._task(self.parts[1], h(5), step=s_q)            # WO-77, op79d's work centre
        self._task(extra[0], h(3), step=s_r)                     # WO-79b, op79c's work centre
        # op79c is held on a pinned op at the same time as q.
        self._task(extra[1], h(5), step=s_k, is_pinned=True, assigned_operator=a)
        dispatch_operators(self.tenant, self.sched)
        q.refresh_from_db()
        p.refresh_from_db()
        self.assertEqual(p.assigned_operator_id, a.id)
        self.assertNotEqual(q.assigned_operator_id, a.id, "op79c is already held on the pinned op then")


def _not_ready():
    from unittest import mock
    res = mock.Mock()
    res.ready.return_value = False
    res.state = 'STARTED'
    return mock.patch('celery.result.AsyncResult', return_value=res)


class OneActivityAtATimeTests(_Board, TestCase):

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import Permission
        from rest_framework.test import APIClient
        from Tracker.models import OptimizationConfig, TenantGroup, User, UserRole
        self.planner = User.objects.create_user(username="pl79", email="pl79@o.test", password="x",
                                                tenant=self.tenant)
        g = TenantGroup.objects.create(tenant=self.tenant, name="pl79", is_custom=True)
        g.permissions.add(*Permission.objects.filter(codename__in=[
            'add_scheduleresult', 'change_scheduledtask', 'view_scheduleresult', 'view_scheduledtask',
            'full_tenant_access']))
        UserRole.objects.create(user=self.planner, group=g)
        self.client = APIClient()
        self.client.force_authenticate(user=self.planner)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        self.cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant)

    def _running(self, kind):
        from Tracker.models import OptimizationConfig
        OptimizationConfig.objects.filter(pk=self.cfg.pk).update(
            active_run_task_id=f"run-{kind}", active_run_kind=kind, active_run_started_at=timezone.now(),
            active_run_limit_seconds=180)

    def test_nothing_starts_while_a_run_is_in_flight(self):
        from Tracker.services.scheduling.edits import edit_refusal
        from Tracker.services.scheduling.scenario import commit_draft, restore_previous
        for kind in ('solve', 'draft', 'dispatch'):
            self._running(kind)
            with self.subTest(kind=kind), _not_ready():
                for url in ('/api/Schedules/solve/', '/api/Schedules/solve-draft/', '/api/Schedules/dispatch/'):
                    r = self.client.post(url)
                    self.assertEqual((r.status_code, r.json().get('code')), (409, 'run_in_flight'), url)
                with self.assertRaises(ValueError):
                    commit_draft(self.tenant)
                with self.assertRaises(ValueError):
                    restore_previous(self.tenant, self.planner, "mistake")
                self.assertIsNotNone(edit_refusal(self.sched))

    def test_a_poll_never_clears_a_newer_runs_marker(self):
        from unittest import mock
        from Tracker.models import OptimizationConfig
        from Tracker.services.scheduling.run_status import current_run
        self._running('solve')
        cfg = OptimizationConfig.objects.get(pk=self.cfg.pk)          # the poll read run-solve
        OptimizationConfig.objects.filter(pk=cfg.pk).update(active_run_task_id="run-next")
        done = mock.Mock()
        done.ready.return_value = True
        done.state = 'SUCCESS'
        with mock.patch('celery.result.AsyncResult', return_value=done):
            current_run(cfg)
        self.assertEqual(OptimizationConfig.objects.get(pk=cfg.pk).active_run_task_id, "run-next")

    def test_a_run_is_judged_by_its_own_limit_not_todays_setting(self):
        from Tracker.services.scheduling.run_status import _GRACE_SECONDS, _is_stale
        now = timezone.now()
        self.cfg.active_run_started_at = now - timedelta(seconds=60 + _GRACE_SECONDS + 30)
        self.cfg.active_run_limit_seconds = 60
        self.cfg.solver_time_limit_seconds = 10_000        # lengthened mid-run
        self.assertTrue(_is_stale(self.cfg, now))
        self.cfg.active_run_limit_seconds = 10_000
        self.cfg.solver_time_limit_seconds = 60            # shortened mid-run
        self.assertFalse(_is_stale(self.cfg, now))


class OutOfDateTests(_Board, TestCase):

    def test_a_change_after_the_solve_read_the_shop_marks_it_out_of_date(self):
        from Tracker.models import OptimizationConfig, ScheduleResult
        from Tracker.services.scheduling.staleness import out_of_date
        read_at = self.now - timedelta(minutes=10)
        sched = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=read_at,
                                              horizon_end=read_at + timedelta(days=2), is_active=False)
        # Written after the change, but its data was read before it.
        cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        OptimizationConfig.objects.filter(pk=cfg.pk).update(plan_changed_at=read_at + timedelta(minutes=5))
        self.assertTrue(out_of_date(sched))

    def test_a_change_earlier_in_the_minute_the_solve_read_doesnt_mark_it(self):
        from Tracker.models import OptimizationConfig, ScheduleResult
        from Tracker.services.scheduling.staleness import out_of_date
        minute = self.now.replace(second=0, microsecond=0)
        sched = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=minute,
                                              data_read_at=minute + timedelta(seconds=40),
                                              horizon_end=minute + timedelta(days=2), is_active=False)
        cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        OptimizationConfig.objects.filter(pk=cfg.pk).update(plan_changed_at=minute + timedelta(seconds=20))
        self.assertFalse(out_of_date(sched))


class DispatchWhatsTrueNowTests(_Board, TestCase):

    def test_finished_held_and_past_ops_book_nobody(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        self._op("op79e")
        finished = self._task(self.parts[0], self.now + timedelta(hours=2),
                              actual_start=self.now - timedelta(minutes=5), actual_end=self.now)
        # Finished as the floor finishes: its visit at the step exited (the visits decide).
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="COMPLETED",
                                     started_at=self.now - timedelta(minutes=5), exited_at=self.now)
        past = self._task(self.parts[1], self.now - timedelta(minutes=50), hours=0.5)
        wo_h = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-79h", quantity=1, process=self.process,
                                        workorder_status=WorkOrderStatus.ON_HOLD)
        held_part = Parts.objects.create(tenant=self.tenant, ERP_id="P79-h", part_type=self.pt,
                                         work_order=wo_h, step=self.step)
        held = self._task(held_part, self.now + timedelta(hours=6))
        dispatch_operators(self.tenant, self.sched)
        for t in (finished, past, held):
            t.refresh_from_db()
            self.assertIsNone(t.assigned_operator_id, t.part.ERP_id)

    def test_a_lot_is_held_by_any_of_its_rows(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        a, b = self._op("op79f"), self._op("op79g")
        at = self.now + timedelta(hours=3)
        first = self._task(self.parts[0], at)
        second = self._task(self.parts[1], at, operator_pinned=True, assigned_operator=b)
        s = dispatch_operators(self.tenant, self.sched)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.assigned_operator_id, second.assigned_operator_id), (b.id, b.id))
        self.assertEqual(s.kept, 1)

    def test_a_running_op_cant_be_moved(self):
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task
        t = self._task(self.parts[0], self.now - timedelta(minutes=20), in_progress=True)
        with self.assertRaises(MoveRejected):
            move_task(t, self.now + timedelta(hours=2))
        t2 = self._task(self.parts[1], self.now - timedelta(minutes=20),
                        actual_start=self.now - timedelta(minutes=20))
        with self.assertRaises(MoveRejected):
            move_task(t2, self.now + timedelta(hours=2))


class OvertimeKeepsBreaksTests(TenantContextMixin, TestCase):
    """In a non-UTC plant: a shift's breaks come off its overtime runs too, and a
    one-off overtime across weekdays doesn't erase their lunches."""

    def setUp(self):
        from Tracker.models import Shift, Tenant, User
        from Tracker.services.scheduling.data import HorizonData
        super().setUp()
        self.tz = ZoneInfo("America/New_York")
        self.tenant = Tenant.objects.create(name="OT79", slug="ot79", tier="PRO",
                                            default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)
        self.day = Shift.objects.create(tenant=self.tenant, name="Day", code="D79", start_time=dtime(8, 0),
                                        end_time=dtime(16, 0), days_of_week="0,1,2,3,4", is_active=True,
                                        break_windows=[{"start": "12:00", "end": "12:30"}])
        self.night = Shift.objects.create(tenant=self.tenant, name="Night", code="N79", start_time=dtime(22, 0),
                                          end_time=dtime(6, 0), days_of_week="0,1,2,3,4", is_active=True,
                                          break_windows=[{"start": "02:00", "end": "02:30"}])
        self.op_d = User.objects.create(username="ot79d", email="ot79d@o.test", tenant=self.tenant,
                                        user_type='INTERNAL', is_active=True, default_shift=self.day)
        self.op_n = User.objects.create(username="ot79n", email="ot79n@o.test", tenant=self.tenant,
                                        user_type='INTERNAL', is_active=True, default_shift=self.night)
        today = timezone.localtime(timezone.now(), self.tz).date()
        self.mon = today + timedelta(days=(7 - today.weekday()) % 7 or 7)   # next Monday
        start = datetime.combine(self.mon - timedelta(days=3), dtime(0, 0), self.tz)  # the Friday before
        self.horizon = HorizonData(start=start, end=start + timedelta(days=10), frozen_end=start,
                                   slushy_end=start, tz=self.tz)

    def _at(self, day, h, m=0):
        return datetime.combine(day, dtime(h, m), self.tz)

    def _windows(self, op):
        from Tracker.services.scheduling.calendars import get_operator_shift_windows
        return get_operator_shift_windows(self.tenant, self.horizon).get(op.id, [])

    def _covers(self, windows, at):
        return any(s <= at < e for s, e in windows)

    def test_a_weekend_overtime_run_keeps_the_shifts_lunch(self):
        from Tracker.models import OvertimeWindow
        sat = self.mon - timedelta(days=2)
        OvertimeWindow.objects.create(tenant=self.tenant, shift=self.day, recurrence="ONCE",
                                      start_date=sat, end_date=sat)
        w = self._windows(self.op_d)
        self.assertTrue(self._covers(w, self._at(sat, 10)))
        self.assertFalse(self._covers(w, self._at(sat, 12, 10)))

    def test_a_week_long_one_off_overtime_doesnt_erase_the_weekday_lunches(self):
        from Tracker.models import OvertimeWindow
        OvertimeWindow.objects.create(tenant=self.tenant, shift=self.day, recurrence="ONCE",
                                      start_date=self.mon - timedelta(days=2), end_date=self.mon + timedelta(days=4))
        w = self._windows(self.op_d)
        for d in range(5):
            self.assertFalse(self._covers(w, self._at(self.mon + timedelta(days=d), 12, 10)))

    def test_an_overnight_overtime_run_keeps_its_break_after_midnight(self):
        from Tracker.models import OvertimeWindow
        sun = self.mon - timedelta(days=1)
        # The night crew runs Sunday night too: 22:00 Sun to 06:00 Mon, break 02:00 Mon.
        OvertimeWindow.objects.create(tenant=self.tenant, shift=self.night, recurrence="WEEKLY",
                                      days_of_week="6")
        w = self._windows(self.op_n)
        self.assertTrue(self._covers(w, self._at(sun, 23)))              # evening: UTC is already Monday
        self.assertFalse(self._covers(w, self._at(self.mon, 2, 10)))
        self.assertTrue(self._covers(w, self._at(self.mon, 3)))


class RunningLotTests(_Board, TestCase):

    def test_running_parts_at_a_step_are_one_lot_whatever_their_later_pins(self):
        from types import SimpleNamespace as NS
        from Tracker.services.scheduling.solver import _lots
        parts = [NS(part_id=i, individual=False, split_from_lot=False, current_step_id='s1',
                    in_progress=True, elapsed_minutes=10.0) for i in (1, 2)]
        t0 = self.now + timedelta(hours=5)
        prev_map = {(1, 's2'): NS(is_pinned=True, start_time=t0, machine_id=1),
                    (2, 's2'): NS(is_pinned=True, start_time=t0 + timedelta(hours=2), machine_id=1)}
        lots = _lots(NS(wo_id=1, parts=parts), prev_map)
        self.assertEqual([lot['part_ids'] for lot in lots], [(1, 2)])

    def test_two_running_holds_on_one_machine_dont_make_the_solve_infeasible(self):
        from Tracker.models import PartsStatus
        from Tracker.models.scheduling import SolverStatus
        from Tracker.services.scheduling.solver import solve_schedule
        wo2 = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-79r", quantity=1, process=self.process,
                                       workorder_status=WorkOrderStatus.IN_PROGRESS)
        other = Parts.objects.create(tenant=self.tenant, ERP_id="P79-r", part_type=self.pt,
                                     work_order=wo2, step=self.step)
        for p in (self.parts[0], other):
            Parts.objects.filter(pk=p.pk).update(part_status=PartsStatus.IN_PROGRESS)
            self._task(p, self.now - timedelta(minutes=20))       # both on CNC-77 in the live plan
            StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step, status='IN_PROGRESS',
                                         started_at=self.now - timedelta(minutes=20))
        result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE))


class MovedCountTests(_Board, TestCase):

    def test_an_old_live_plan_doesnt_hide_moves(self):
        from Tracker.models import ScheduledTask, ScheduleResult
        from Tracker.services.scheduling.scenario import _moved_task_count
        live = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now - timedelta(days=1),
                                             horizon_end=self.now + timedelta(days=2))
        draft = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now,
                                              horizon_end=self.now + timedelta(days=2), is_draft=True)

        def row(sched, part, start):
            ScheduledTask.objects.create(tenant=self.tenant, schedule=sched, part=part, step=self.step,
                                         machine=self.machine, start_time=start, end_time=start + timedelta(hours=1))
        t = self.now + timedelta(hours=5)
        row(live, self.parts[0], t)
        row(draft, self.parts[0], t + timedelta(hours=3))          # moved three hours: counts
        # Live had it starting before the draft's now; the draft starts it right at now.
        row(live, self.parts[1], self.now - timedelta(hours=2))
        row(draft, self.parts[1], self.now)
        self.assertEqual(_moved_task_count(live, draft), 1)
