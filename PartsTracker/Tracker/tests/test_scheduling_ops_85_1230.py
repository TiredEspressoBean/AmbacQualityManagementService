"""Scheduling operations round 5: what a plan row's work IS now is decided once, from the
visits (running.work_now / running_busy / done_at), and fit to keep is one function fed
one set of inputs; at-vendor work is fixed in time like running work."""
from datetime import datetime, time as dtime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import (
    Equipments, OptimizationConfig, Parts, PartsStatus, Processes, ProcessStep, ScheduledTask, ScheduleResult,
    StepExecution, Steps, TimeEntry, TrainingRecord, TrainingRequirement, TrainingType, User, WorkOrder,
    WorkOrderStatus,
)
from Tracker.tests.test_scheduling_ops_77_1229 import _Board
from Tracker.tests.test_scheduling_ops_83_1230 import _Solving, MORNING

NY = ZoneInfo("America/New_York")


class _Dispatching(_Board):

    def setUp(self):
        super().setUp()
        self.at = datetime.combine(self.now.astimezone(NY).date() + timedelta(days=1), dtime(10, 0), NY)

    def _dispatch(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        with mock.patch("django.utils.timezone.now", return_value=self.at):
            return dispatch_operators(self.tenant, self.sched)


class WorkNowTests(_Dispatching, TestCase):

    def test_a_revisit_inside_a_finished_lot_is_that_parts_only(self):
        """Home 1: running is per part — the rest of the finished lot isn't kept for its starter."""
        a = self._op("op85a")
        at = self.at - timedelta(hours=3)
        rows = [self._task(p, at, actual_start=at, actual_end=at + timedelta(hours=1)) for p in self.parts]
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="IN_PROGRESS",
                                     visit_number=2, assigned_to=a, started_at=self.at - timedelta(minutes=10))
        self._dispatch()
        for r in rows:
            r.refresh_from_db()
        self.assertEqual((rows[0].assigned_operator_id, rows[1].assigned_operator_id), (a.id, None))

    def test_running_work_on_a_held_order_still_occupies_its_starter(self):
        """Home 1: it's physically running, whatever the hold."""
        a = self._op("op85b")
        held = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-85h", quantity=1, process=self.process,
                                        workorder_status=WorkOrderStatus.ON_HOLD)
        p = Parts.objects.create(tenant=self.tenant, ERP_id="P85-h", part_type=self.pt, work_order=held,
                                 step=self.step, part_status=PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step, status="IN_PROGRESS",
                                     assigned_to=a, started_at=self.at - timedelta(minutes=10))
        self._task(p, self.at - timedelta(minutes=10), in_progress=True)   # its own plan row too
        clash = self._task(self.parts[0], self.at + timedelta(minutes=10))
        self._dispatch()
        clash.refresh_from_db()
        self.assertNotEqual(clash.assigned_operator_id, a.id)


class DoneAtTests(_Board, TestCase):

    def test_a_late_started_predecessor_is_done_at_its_actual_start_plus_its_length(self):
        """Home 1: manual_move's predecessor check."""
        from django.utils import timezone
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task
        now = timezone.now()
        self._task(self.parts[0], now - timedelta(hours=2), actual_start=now - timedelta(minutes=10))   # 60 min long
        second = self._task(self.parts[0], now + timedelta(hours=3), step=self.step2)
        with self.assertRaises(MoveRejected):
            move_task(second, now + timedelta(minutes=20))   # it runs till ~now+50

    def test_undo_doesnt_restore_a_row_into_the_past(self):
        from django.utils import timezone
        from Tracker.services.scheduling.edits import undo_last
        from Tracker.services.scheduling.manual_move import move_task
        now = timezone.now()
        t = self._task(self.parts[0], now + timedelta(minutes=30))
        move_task(t, now + timedelta(hours=3))
        with mock.patch("django.utils.timezone.now", return_value=now + timedelta(hours=1)):
            undo_last(self.sched)
        t.refresh_from_db()
        self.assertEqual(t.start_time, now + timedelta(hours=3))


class GoLiveStampsTests(_Board, TestCase):

    def test_committing_a_draft_stamps_work_started_since_it_was_solved(self):
        """Home 1: scenario.go_live stamps from the visits since its data was read."""
        from Tracker.services.scheduling.scenario import commit_draft
        draft = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now, data_read_at=self.now,
                                              horizon_end=self.now + timedelta(days=2), is_draft=True)
        row = ScheduledTask.objects.create(tenant=self.tenant, schedule=draft, part=self.parts[0], step=self.step,
                                           machine=self.machine, start_time=self.now + timedelta(hours=1),
                                           end_time=self.now + timedelta(hours=2))
        started = self.now + timedelta(minutes=5)
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="IN_PROGRESS",
                                     started_at=started)
        OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        commit_draft(self.tenant)
        row.refresh_from_db()
        self.assertEqual(row.actual_start, started)


class FitToKeepInputsTests(_Solving, TestCase):

    def setUp(self):
        super().setUp()
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        User.objects.create(username="cover85", email="cover85@o.test", tenant=self.tenant,
                            user_type='INTERNAL', is_active=True, default_shift=self.shift)

    def _held(self, erp, op, **kw):
        part = self._wo(erp)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=self._live(MORNING), part=part, step=self.step,
                                     machine=self.machine, start_time=MORNING + timedelta(hours=1),
                                     end_time=MORNING + timedelta(hours=3), assigned_operator=op,
                                     operator_pinned=True, fence_zone="frozen", **kw)
        return part

    def test_a_held_operator_clocked_out_for_lunch_then_isnt_carried(self):
        """Fit to keep: the solver reads clock-outs too, as Dispatch does."""
        part = self._held("WO-85l", self.op)
        TimeEntry.objects.create(tenant=self.tenant, user=self.op, entry_type='LUNCH',
                                 start_time=MORNING + timedelta(hours=1, minutes=30),
                                 end_time=MORNING + timedelta(hours=2))
        result = self._solve(MORNING)
        self.assertIsNone(ScheduledTask.objects.get(schedule=result, part=part).assigned_operator_id)

    def test_qualified_is_judged_for_the_orders_own_process(self):
        """Fit to keep: a training only another process needs doesn't unqualify them here."""
        from Tracker.models import ProcessStatus
        other = Processes.objects.create(tenant=self.tenant, name="P85-other", part_type=self.pt,
                                         status=ProcessStatus.APPROVED)
        ProcessStep.objects.create(process=other, step=self.step, order=1)
        gate = TrainingType.objects.create(tenant=self.tenant, name="Other-only 85")
        TrainingRequirement.objects.create(tenant=self.tenant, training_type=gate, process=other)
        cert = User.objects.create(username="cert85", email="cert85@o.test", tenant=self.tenant,
                                   user_type='INTERNAL', is_active=True, default_shift=self.shift)
        TrainingRecord.objects.create(tenant=self.tenant, user=cert, training_type=gate,
                                      completed_date=MORNING.date())
        part = self._held("WO-85q", self.op)   # on self.process, which needs nothing
        result = self._solve(MORNING)
        self.assertEqual(ScheduledTask.objects.get(schedule=result, part=part).assigned_operator_id, self.op.id)


class StartRunTests(_Board, TestCase):

    def test_a_second_start_is_refused_under_the_lock(self):
        from Tracker.services.scheduling.run_status import start_run
        res = mock.Mock()
        res.ready.return_value = False
        res.state = 'STARTED'
        with mock.patch('celery.result.AsyncResult', return_value=res):
            task, busy = start_run(self.tenant, 'solve', lambda: mock.Mock(id="t-85a"))
            self.assertIsNone(busy)
            task2, busy2 = start_run(self.tenant, 'dispatch', lambda: mock.Mock(id="t-85b"))
        self.assertIsNone(task2)
        self.assertIn("A solve is running", busy2)


class AutoResolveMarkerTests(_Board, TestCase):

    def test_a_finished_run_nobody_polled_doesnt_hold_off_auto_resolve(self):
        from django.utils import timezone
        from Tracker.models.scheduling import AutoResolveMode
        from Tracker.services.scheduling.auto_resolve import due_auto_resolve_tenant_ids
        cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        OptimizationConfig.objects.filter(pk=cfg.pk).update(
            auto_resolve=AutoResolveMode.LIVE, active_run_task_id="t-85c", active_run_kind="solve",
            active_run_started_at=timezone.now() - timedelta(minutes=2), active_run_limit_seconds=180,
            auto_resolve_min_interval_minutes=1)
        ScheduleResult.objects.filter(pk=self.sched.pk).update(
            is_stale=True, created_at=timezone.now() - timedelta(hours=1))
        done = mock.Mock()
        done.ready.return_value = True
        done.state = 'SUCCESS'
        with mock.patch('celery.result.AsyncResult', return_value=done):
            due = due_auto_resolve_tenant_ids()
        self.assertIn(self.tenant.id, list(due))
