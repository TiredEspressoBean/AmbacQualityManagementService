"""Scheduling operations round 3: a running op is what's true on the floor. It's held on
the machine it started on, from its actual start, by whoever started it, for its
attended part; it never makes a solve infeasible; it can't be moved, merged, split,
reassigned or undone. Dispatch fills what can still run, rework included, from now."""
from datetime import datetime, time as dtime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    Equipments, Parts, PartsStatus, PartTypes, Processes, ProcessStep, ScheduledTask, ScheduleResult, Shift,
    StepEquipmentAffinity, StepExecution, Steps, StepTiming, Tenant, User, WorkOrder, WorkOrderStatus,
)
from Tracker.models.scheduling import SolverStatus
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_scheduling_ops_77_1229 import _Board

NY = ZoneInfo("America/New_York")
# A Tuesday, ten minutes before the day shift ends in the plant.
NEAR_SHIFT_END = datetime(2027, 1, 5, 15, 50, tzinfo=NY)


class _Shop(TenantContextMixin):

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Ops81", slug="ops81", tier="PRO", default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Inj81")
        self.process = Processes.objects.create(tenant=self.tenant, name="P81", part_type=self.pt)
        # Attended (the default): it runs only on shift.
        self.machine = Equipments.objects.create(tenant=self.tenant, name="CNC-81", is_schedulable=True,
                                                 runs_unattended=False)
        self.step = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Turn81", step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        StepTiming.objects.create(tenant=self.tenant, step=self.step, cycle_time_minutes=120)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=self.machine)
        self.shift = Shift.objects.create(tenant=self.tenant, name="Day", code="D81", start_time=dtime(8, 0),
                                          end_time=dtime(16, 0), days_of_week="0,1,2,3,4", is_active=True)
        self.op = User.objects.create(username="op81", email="op81@o.test", tenant=self.tenant,
                                      user_type='INTERNAL', is_active=True, default_shift=self.shift)

    def _running_part(self, erp, started):
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=erp, quantity=1, process=self.process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        part = Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-1", part_type=self.pt, work_order=wo,
                                    step=self.step, part_status=PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, status="IN_PROGRESS",
                                     assigned_to=self.op, started_at=started)
        return part


class RunningHoldNeverInfeasibleTests(_Shop, TestCase):

    def test_a_solve_near_shift_end_with_an_op_running_still_plans(self):
        from Tracker.services.scheduling.solver import solve_schedule
        now = NEAR_SHIFT_END.astimezone(ZoneInfo("UTC"))
        with mock.patch("django.utils.timezone.now", return_value=now):
            part = self._running_part("WO-81a", started=now - timedelta(minutes=50))   # 70 min left, past 16:00
            live = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now - timedelta(hours=2),
                                                 horizon_end=now + timedelta(days=30), is_active=True)
            ScheduledTask.objects.create(tenant=self.tenant, schedule=live, part=part, step=self.step,
                                         machine=self.machine, start_time=now - timedelta(minutes=50),
                                         end_time=now + timedelta(minutes=70))
            result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE), result.infeasible_reason)


def _record_machine(part, step, machine):
    """Start Work's production machine on the part's open visit."""
    from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
    se = StepExecution.objects.get(part=part, step=step, exited_at__isnull=True)
    StepExecutionEquipment.objects.create(step_execution=se, equipment=machine, role=EquipmentRole.PRODUCTION)


class RunningHeldWhereItRunsTests(_Shop, TestCase):

    def setUp(self):
        super().setUp()
        # Lights-out here: the off-shift case is the test above.
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        self.m2 = Equipments.objects.create(tenant=self.tenant, name="CNC-81b", is_schedulable=True,
                                            runs_unattended=True)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=self.m2)

    def _solve(self):
        from Tracker.services.scheduling.solver import solve_schedule
        result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE), result.infeasible_reason)
        return result

    def test_a_running_op_is_held_on_the_machine_it_started_on_from_its_actual_start(self):
        now = timezone.now()
        started = now - timedelta(minutes=30)
        part = self._running_part("WO-81b", started=started)
        _record_machine(part, self.step, self.m2)
        live = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now - timedelta(hours=1),
                                             horizon_end=now + timedelta(days=30), is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=live, part=part, step=self.step,
                                     machine=self.machine, start_time=now - timedelta(minutes=45),
                                     end_time=now + timedelta(minutes=75))   # planned on CNC-81
        t = ScheduledTask.objects.get(schedule=self._solve(), part=part, step=self.step)
        self.assertEqual((t.machine_id, t.start_time, t.assigned_operator_id), (self.m2.id, started, self.op.id))

    def test_parts_running_on_two_machines_are_two_lots(self):
        now = timezone.now()
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-81c", quantity=2, process=self.process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        parts = []
        for i, m in enumerate((self.machine, self.m2)):
            p = Parts.objects.create(tenant=self.tenant, ERP_id=f"WO-81c-{i}", part_type=self.pt, work_order=wo,
                                     step=self.step, part_status=PartsStatus.IN_PROGRESS)
            StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step, status="IN_PROGRESS",
                                         assigned_to=self.op, started_at=now - timedelta(minutes=20))
            _record_machine(p, self.step, m)
            parts.append(p)
        result = self._solve()
        rows = {t.part_id: t for t in ScheduledTask.objects.filter(schedule=result, step=self.step)}
        self.assertEqual({rows[p.id].machine_id for p in parts}, {self.machine.id, self.m2.id})
        for p in parts:   # each its own one-piece run (120 min, 100 left), not a doubled lot
            self.assertLess((rows[p.id].end_time - now).total_seconds() / 60, 110)

    def test_a_concurrent_tank_holds_two_running_jobs(self):
        tank = Equipments.objects.create(tenant=self.tenant, name="Wash 81", is_schedulable=True,
                                         runs_unattended=True, batch_capacity=2, batch_mode="concurrent")
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=tank)
        now = timezone.now()
        parts = [self._running_part(f"WO-81t{i}", started=now - timedelta(minutes=10)) for i in range(2)]
        for p in parts:
            _record_machine(p, self.step, tank)
        result = self._solve()
        self.assertEqual({t.machine_id for t in ScheduledTask.objects.filter(schedule=result, part__in=parts)},
                         {tank.id})


class FrozenInPoolModeTests(_Shop, TestCase):

    def test_a_frozen_op_whose_operator_is_absent_stays_held_in_pool_mode(self):
        from Tracker.services.scheduling.solver import solve_schedule
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        gone = User.objects.create(username="gone81", email="gone81@o.test", tenant=self.tenant,
                                   user_type='INTERNAL', is_active=False)
        now = datetime(2027, 1, 5, 8, 30, tzinfo=NY).astimezone(ZoneInfo("UTC"))   # Tuesday morning: on shift
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-81f", quantity=1, process=self.process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        part = Parts.objects.create(tenant=self.tenant, ERP_id="WO-81f-1", part_type=self.pt, work_order=wo,
                                    step=self.step)
        live = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now,
                                             horizon_end=now + timedelta(days=30), is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=live, part=part, step=self.step,
                                     machine=self.machine, start_time=now + timedelta(hours=2),
                                     end_time=now + timedelta(hours=4), fence_zone='frozen',
                                     assigned_operator=gone)
        with mock.patch("django.utils.timezone.now", return_value=now):
            result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertEqual(result.frozen_freed, [])


class BoardEditsLeaveRunningWorkTests(_Board, TestCase):

    def test_no_edit_path_moves_merges_or_reassigns_a_running_op(self):
        from Tracker.services.scheduling.manual_move import (
            MoveRejected, bulk_reassign_machine, reassign_machine, reassign_operator, regroup_batch,
        )
        t = self._task(self.parts[0], self.now - timedelta(minutes=20), in_progress=True,
                       actual_start=self.now - timedelta(minutes=20))
        other = Equipments.objects.create(tenant=self.tenant, name="Lathe-81", is_schedulable=True)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=other)
        op = self._op("op81z")
        self._task(self.parts[1], self.now + timedelta(hours=3))   # its cohort, elsewhere: a merge would move it
        for attempt in (lambda: reassign_machine(t, other), lambda: bulk_reassign_machine([t], other),
                        lambda: regroup_batch([t], merge=True), lambda: reassign_operator(t, op)):
            with self.assertRaises(MoveRejected):
                attempt()

    def test_undo_doesnt_put_work_that_started_since_somewhere_else(self):
        from Tracker.services.scheduling.edits import undo_last
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task
        t = self._task(self.parts[0], self.now + timedelta(hours=3))
        move_task(t, self.now + timedelta(hours=5))
        ScheduledTask.objects.filter(pk=t.pk).update(actual_start=self.now)   # started since
        # Skipped, not refused (user ruling 12/30): the undo goes through, the started row stays.
        self.assertEqual(undo_last(self.sched)['task_count'], 0)
        t.refresh_from_db()
        self.assertEqual(t.start_time, self.now + timedelta(hours=5))

    def test_a_finished_op_cant_move_and_a_successor_can_follow_its_actual_finish(self):
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task
        first = self._task(self.parts[0], self.now - timedelta(hours=1), hours=4,
                           actual_start=self.now - timedelta(hours=1), actual_end=self.now - timedelta(minutes=10))
        with self.assertRaises(MoveRejected):
            move_task(first, self.now + timedelta(hours=6))
        second = self._task(self.parts[0], self.now + timedelta(hours=4), step=self.step2)
        move_task(second, self.now + timedelta(hours=1))   # after it actually finished, before its planned end
        second.refresh_from_db()
        self.assertEqual(second.start_time, self.now + timedelta(hours=1))

    def test_a_ripple_never_moves_a_running_successor(self):
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task
        first = self._task(self.parts[0], self.now + timedelta(hours=1))
        self._task(self.parts[0], self.now + timedelta(hours=2), step=self.step2, in_progress=True,
                   actual_start=self.now)
        with self.assertRaises(MoveRejected):
            move_task(first, self.now + timedelta(hours=3))


class DispatchRunningTests(_Board, TestCase):

    def setUp(self):
        super().setUp()
        # Tomorrow mid-morning in the plant, so the "now" maths sits inside the shift.
        self.at = datetime.combine(timezone.localtime(self.now, NY).date() + timedelta(days=1), dtime(10, 0), NY)

    def _dispatch(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        with mock.patch("django.utils.timezone.now", return_value=self.at):
            return dispatch_operators(self.tenant, self.sched)

    def test_a_late_start_keeps_its_operator_busy_from_its_actual_start(self):
        at = self.at
        a = self._op("op81a")
        # Planned 3 h ago; started 30 min ago by op81a; 60 min long.
        self._task(self.parts[0], at - timedelta(hours=3), in_progress=True, assigned_operator=a)
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step, status="IN_PROGRESS",
                                     assigned_to=a, started_at=at - timedelta(minutes=30))
        clash = self._task(self.parts[1], at + timedelta(minutes=10))
        self._dispatch()
        clash.refresh_from_db()
        self.assertNotEqual(clash.assigned_operator_id, a.id)

    def test_a_running_op_that_needs_nobody_blocks_nobody(self):
        at = self.at
        Steps.objects.filter(pk=self.step2.pk).update(labor_model='off')
        a = self._op("op81b")
        self._task(self.parts[0], at - timedelta(minutes=10), step=self.step2, in_progress=True, assigned_operator=a)
        StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=self.step2, status="IN_PROGRESS",
                                     assigned_to=a, started_at=at - timedelta(minutes=10))
        lot = self._task(self.parts[1], at + timedelta(minutes=10))
        self._dispatch()
        lot.refresh_from_db()
        self.assertEqual(lot.assigned_operator_id, a.id)

    def test_rework_is_filled(self):
        a = self._op("op81c")
        Parts.objects.filter(pk=self.parts[0].pk).update(part_status=PartsStatus.REWORK_NEEDED)
        t = self._task(self.parts[0], self.at + timedelta(hours=1))
        self._dispatch()
        t.refresh_from_db()
        self.assertEqual(t.assigned_operator_id, a.id)

    def test_work_that_can_no_longer_run_releases_its_kept_operator(self):
        a = self._op("op81d")
        t = self._task(self.parts[0], self.at + timedelta(hours=1), is_pinned=True, assigned_operator=a)
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)
        self._dispatch()
        t.refresh_from_db()
        self.assertIsNone(t.assigned_operator_id)

    def test_a_slot_partly_past_is_filled_from_now(self):
        from Tracker.models import TimeEntry
        a = self._op("op81e")
        # On a break for the slot's first half, back now.
        TimeEntry.objects.create(tenant=self.tenant, user=a, entry_type='BREAK',
                                 start_time=self.at - timedelta(minutes=40), end_time=self.at - timedelta(minutes=1))
        t = self._task(self.parts[0], self.at - timedelta(minutes=30))
        self._dispatch()
        t.refresh_from_db()
        self.assertEqual(t.assigned_operator_id, a.id)


class LiveEditIsAPlanChangeTests(_Board, TestCase):

    def test_a_live_edit_after_a_draft_marks_the_draft_out_of_date(self):
        from Tracker.models import OptimizationConfig
        from Tracker.services.scheduling.manual_move import move_task
        from Tracker.services.scheduling.staleness import out_of_date
        OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        draft = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now, data_read_at=self.now,
                                              horizon_end=self.now + timedelta(days=2), is_draft=True)
        t = self._task(self.parts[0], self.now + timedelta(hours=3))
        move_task(t, self.now + timedelta(hours=4))
        self.assertTrue(out_of_date(draft))
