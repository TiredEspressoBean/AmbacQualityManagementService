"""Scheduling operations round 4: running work occupies its starter everywhere; a held
operator is kept only while fit to keep it (on the crew, qualified, on shift); running
holds give way only to what actually happens; undo never changes running or finished
work."""
from datetime import datetime, time as dtime, timedelta
from types import SimpleNamespace as NS
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import (
    DowntimeEvent, Equipments, LaborCalendarBlock, OptimizationConfig, Parts, PartsStatus, ScheduledTask,
    ScheduleResult, StepEquipmentAffinity, StepExecution, Steps, User, WorkOrder, WorkOrderStatus,
)
from Tracker.models.scheduling import SolverStatus
from Tracker.tests.test_scheduling_ops_77_1229 import _Board
from Tracker.tests.test_scheduling_ops_81_1229 import _Shop, _record_machine

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
MORNING = datetime(2027, 1, 5, 8, 30, tzinfo=NY).astimezone(UTC)        # a Tuesday, on shift
NEAR_END = datetime(2027, 1, 5, 15, 50, tzinfo=NY).astimezone(UTC)


class _Solving(_Shop):

    def _wo(self, erp, status="PENDING"):
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=1, process=self.process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        return Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-1", part_type=self.pt, work_order=wo,
                                    step=self.step, part_status=status)

    def _live(self, at):
        return ScheduleResult.objects.filter(tenant=self.tenant, is_active=True).first() or \
            ScheduleResult.objects.create(tenant=self.tenant, horizon_start=at, horizon_end=at + timedelta(days=30),
                                          is_active=True)

    def _solve(self, at):
        from Tracker.services.scheduling.solver import solve_schedule
        with mock.patch("django.utils.timezone.now", return_value=at):
            result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE), result.infeasible_reason)
        return result

    def _short_job(self, erp, minutes, machine):
        """A job on a short step of its own, on `machine` — small enough to fit a slot a
        bug opens."""
        from Tracker.models import Processes, ProcessStep, StepTiming
        step = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name=f"Short-{erp}", step_type="TASK")
        StepTiming.objects.create(tenant=self.tenant, step=step, cycle_time_minutes=minutes)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=step, equipment=machine)
        process = Processes.objects.create(tenant=self.tenant, name=f"P-{erp}", part_type=self.pt)
        ProcessStep.objects.create(process=process, step=step, order=1)
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=1, process=process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        return Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-1", part_type=self.pt, work_order=wo,
                                    step=step)

    def _run(self, part, at, machine, op=None):
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="IN_PROGRESS",
                                     assigned_to=op or self.op, started_at=at)
        _record_machine(part, self.step, machine)


class FitToKeepTests(_Solving, TestCase):

    def test_a_held_operator_on_leave_isnt_carried_or_kept(self):
        """1: on the crew and qualified isn't enough — on shift for the slot too."""
        from Tracker.services.scheduling.dispatch import dispatch_operators
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        # Someone else on shift, so the crew can still staff the held slot.
        User.objects.create(username="cover83", email="cover83@o.test", tenant=self.tenant,
                            user_type='INTERNAL', is_active=True, default_shift=self.shift)
        part = self._wo("WO-83a")
        ScheduledTask.objects.create(tenant=self.tenant, schedule=self._live(MORNING), part=part, step=self.step,
                                     machine=self.machine, start_time=MORNING + timedelta(hours=1),
                                     end_time=MORNING + timedelta(hours=3), assigned_operator=self.op, fence_zone="frozen",
                                     operator_pinned=True)
        LaborCalendarBlock.objects.create(tenant=self.tenant, user=self.op, kind='PTO', recurrence='ONCE',
                                          start_time=MORNING, end_time=MORNING + timedelta(hours=9))
        result = self._solve(MORNING)
        t = ScheduledTask.objects.get(schedule=result, part=part)
        self.assertIsNone(t.assigned_operator_id, "carried onto work they're on leave for")
        # And Dispatch doesn't keep a hand choice they can't work.
        ScheduledTask.objects.filter(pk=t.pk).update(assigned_operator=self.op, operator_pinned=True)
        with mock.patch("django.utils.timezone.now", return_value=MORNING):
            dispatch_operators(self.tenant)
        t.refresh_from_db()
        self.assertNotEqual(t.assigned_operator_id, self.op.id, "kept on work they're on leave for")


class RunningHoldsTests(_Solving, TestCase):

    def test_a_concurrent_tank_keeps_its_off_shift_gap_beside_a_running_job(self):
        """2: cap-1 slots don't open inside off-shift time."""
        tank = Equipments.objects.create(tenant=self.tenant, name="Wash 83", is_schedulable=True,
                                         runs_unattended=False, batch_capacity=2, batch_mode="concurrent")
        StepEquipmentAffinity.objects.filter(step=self.step).delete()
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=tank)
        running = self._wo("WO-83b")
        waiting = self._short_job("WO-83c", 30, tank)
        # A soak needing nobody: only the tank's own off-shift gap keeps it out of the night.
        Steps.objects.filter(pk=waiting.step_id).update(labor_model='off')
        self._run(running, NEAR_END - timedelta(minutes=5), tank)   # runs on past 16:00
        result = self._solve(NEAR_END)
        t = ScheduledTask.objects.get(schedule=result, part=waiting)
        # 30 min can't finish before 16:00: it waits for the morning, not the night.
        self.assertGreaterEqual(t.start_time.astimezone(NY), datetime(2027, 1, 6, 8, 0, tzinfo=NY))

    def test_a_running_hold_lasts_until_the_machine_actually_goes_down(self):
        """3: downtime later in a run doesn't free the machine from minute 0."""
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        running = self._wo("WO-83d")
        waiting = self._short_job("WO-83e", 20, self.machine)   # fits the 30 min the bug opened
        self._run(running, MORNING - timedelta(minutes=60), self.machine)   # 60 min left
        DowntimeEvent.objects.create(tenant=self.tenant, reported_by=self.op, equipment=self.machine,
                                     category="UNPLANNED", start_time=MORNING + timedelta(minutes=30),
                                     end_time=MORNING + timedelta(hours=2))
        result = self._solve(MORNING)
        t = ScheduledTask.objects.get(schedule=result, part=waiting)
        self.assertFalse(t.start_time < MORNING + timedelta(minutes=30) and t.machine_id == self.machine.id,
                         "double-booked on a machine still running work")

    def test_a_pegged_parent_running_now_doesnt_make_the_solve_infeasible(self):
        """12: a running op's start is a fact; a peg after unfinished child work can't move it."""
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        parent = self._wo("WO-83p")
        child = self._wo("WO-83k")
        WorkOrder.objects.filter(pk=child.work_order_id).update(pegged_to_workorder_id=parent.work_order_id)
        self._run(parent, MORNING - timedelta(minutes=10), self.machine)
        self._solve(MORNING)


class NamedSolveTests(_Solving, TestCase):

    def test_a_running_operator_isnt_named_elsewhere_meanwhile(self):
        """4: in a named solve, running work books its starter for its attended remainder."""
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        m2 = Equipments.objects.create(tenant=self.tenant, name="CNC-83b", is_schedulable=True, runs_unattended=True)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=m2)
        Steps.objects.filter(pk=self.step.pk).update(labor_model='named')
        running, waiting = self._wo("WO-83f"), self._wo("WO-83g")
        self._run(running, MORNING - timedelta(minutes=30), self.machine)   # 90 min left
        result = self._solve(MORNING)
        t = ScheduledTask.objects.get(schedule=result, part=waiting)
        if t.assigned_operator_id == self.op.id:
            self.assertGreaterEqual(t.start_time, MORNING + timedelta(minutes=89), "named while still running")

    def test_check_an_off_crew_operator_frees_a_frozen_op_in_a_named_solve(self):
        """CHECK: named, the person is part of the slot; off the crew, the op is freed."""
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        Steps.objects.filter(pk=self.step.pk).update(labor_model='named')
        gone = User.objects.create(username="gone83", email="gone83@o.test", tenant=self.tenant,
                                   user_type='INTERNAL', is_active=False)
        part = self._wo("WO-83h")
        ScheduledTask.objects.create(tenant=self.tenant, schedule=self._live(MORNING), part=part, step=self.step,
                                     machine=self.machine, start_time=MORNING + timedelta(hours=1),
                                     end_time=MORNING + timedelta(hours=3), assigned_operator=gone,
                                     fence_zone='frozen')
        result = self._solve(MORNING)
        self.assertIn('operator_off_crew', {f['reason_code'] for f in result.frozen_freed})


class DispatchRound4Tests(_Board, TestCase):

    def setUp(self):
        super().setUp()
        self.at = datetime.combine(self.now.astimezone(NY).date() + timedelta(days=1), dtime(10, 0), NY)

    def _dispatch(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        with mock.patch("django.utils.timezone.now", return_value=self.at):
            return dispatch_operators(self.tenant, self.sched)

    def test_running_work_with_no_plan_row_occupies_its_starter(self):
        """5: new work started since the solve blocks its operator."""
        a = self._op("op83a")
        other_wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-83n", quantity=1, process=self.process,
                                            workorder_status=WorkOrderStatus.IN_PROGRESS)
        new = Parts.objects.create(tenant=self.tenant, ERP_id="P83-new", part_type=self.pt, work_order=other_wo,
                                   step=self.step, part_status=PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant, part=new, step=self.step, status="IN_PROGRESS",
                                     assigned_to=a, started_at=self.at - timedelta(minutes=10))
        lot = self._task(self.parts[0], self.at + timedelta(minutes=10))
        self._dispatch()
        lot.refresh_from_db()
        self.assertNotEqual(lot.assigned_operator_id, a.id)

    def test_a_rework_revisit_on_a_finished_row_keeps_its_starter(self):
        """5: done-here doesn't override a newer open visit."""
        a = self._op("op83b")
        row = self._task(self.parts[0], self.at - timedelta(hours=3), actual_start=self.at - timedelta(hours=3),
                         actual_end=self.at - timedelta(hours=2))
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="COMPLETED",
                                     visit_number=1, started_at=self.at - timedelta(hours=3),
                                     exited_at=self.at - timedelta(hours=2))
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="IN_PROGRESS",
                                     visit_number=2, assigned_to=a, started_at=self.at - timedelta(minutes=10))
        clash = self._task(self.parts[1], self.at + timedelta(minutes=10))
        self._dispatch()
        row.refresh_from_db()
        clash.refresh_from_db()
        self.assertEqual(row.assigned_operator_id, a.id)
        self.assertNotEqual(clash.assigned_operator_id, a.id)

    def test_mixed_operators_in_a_lot_keep_the_hand_chosen_one(self):
        """9: one helper for which person a lot holds."""
        a, b = self._op("op83c"), self._op("op83d")
        at = self.at + timedelta(hours=1)
        first = self._task(self.parts[0], at, is_pinned=True, assigned_operator=a)
        second = self._task(self.parts[1], at, operator_pinned=True, assigned_operator=b)
        self._dispatch()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.assigned_operator_id, second.assigned_operator_id), (b.id, b.id))


class BoardRound4Tests(_Board, TestCase):

    def test_merge_never_snaps_onto_a_running_sibling_or_the_past(self):
        """6."""
        from django.utils import timezone
        from Tracker.services.scheduling.manual_move import regroup_batch
        self._task(self.parts[0], self.now - timedelta(minutes=30), in_progress=True,
                   actual_start=self.now - timedelta(minutes=30))
        sel = self._task(self.parts[1], self.now + timedelta(hours=3), is_pinned=True)
        regroup_batch([sel], merge=True)
        sel.refresh_from_db()
        self.assertGreaterEqual(sel.start_time, timezone.now() - timedelta(seconds=5))

    def test_undoing_a_dispatch_leaves_running_work_with_its_starter(self):
        """7: running rows are skipped, the rest restored, nothing refused."""
        from Tracker.services.scheduling.edits import record_edit, undo_last
        a, b = self._op("op83e"), self._op("op83f")
        run = self._task(self.parts[0], self.now - timedelta(minutes=20), in_progress=True,
                         actual_start=self.now - timedelta(minutes=20))
        plan = self._task(self.parts[1], self.now + timedelta(hours=3))
        run.assigned_operator, plan.assigned_operator = a, b
        record_edit(self.sched, [run, plan], kind='dispatch')
        run.save(update_fields=['assigned_operator'])
        plan.save(update_fields=['assigned_operator'])
        undo_last(self.sched)
        run.refresh_from_db()
        plan.refresh_from_db()
        self.assertEqual((run.assigned_operator_id, plan.assigned_operator_id), (a.id, None))

    def test_an_undo_is_a_plan_change(self):
        """8."""
        from Tracker.services.scheduling.edits import undo_last
        from Tracker.services.scheduling.manual_move import move_task
        from Tracker.services.scheduling.staleness import out_of_date
        OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        t = self._task(self.parts[0], self.now + timedelta(hours=3))
        move_task(t, self.now + timedelta(hours=4))
        draft = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now,
                                              data_read_at=self.now + timedelta(seconds=1),
                                              horizon_end=self.now + timedelta(days=2), is_draft=True)
        with mock.patch("django.utils.timezone.now", return_value=self.now + timedelta(seconds=2)):
            undo_last(self.sched)
        self.assertTrue(out_of_date(draft))

    def test_a_successor_cant_start_before_an_overrunning_predecessor_is_expected_done(self):
        """11."""
        from django.utils import timezone
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task
        now = timezone.now()
        self._task(self.parts[0], now - timedelta(hours=2), in_progress=True, actual_start=now - timedelta(hours=2))
        second = self._task(self.parts[0], now + timedelta(hours=1), step=self.step2)
        with self.assertRaises(MoveRejected):
            move_task(second, now + timedelta(seconds=20))   # it's still running; at least a minute left


class RunningCoreTests(TestCase):

    def test_a_running_core_is_held_on_its_recorded_machine(self):
        """10."""
        from Tracker.services.scheduling.solver import _lots
        core = NS(part_id=1, individual=True, split_from_lot=False, current_step_id='s1', in_progress=True,
                  elapsed_minutes=5.0, running_machine_id='M2', started_at=None, running_operator_id=None)
        lots = _lots(NS(wo_id=1, parts=[core]), {})
        self.assertEqual(lots[0]['running_machine'], 'M2')


class ActualsTests(_Board, TestCase):

    def test_a_visit_cancelled_without_starting_stamps_no_finish(self):
        """13."""
        from Tracker.services.scheduling.actuals import record_execution_actuals
        t = self._task(self.parts[0], self.now + timedelta(hours=1))
        se = StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="CANCELLED",
                                          entered_at=self.now - timedelta(minutes=5), exited_at=self.now)
        record_execution_actuals(se)
        t.refresh_from_db()
        self.assertIsNone(t.actual_end)
