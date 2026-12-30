"""The running-op rule, end to end in one plant: the pieces meeting is where 77 and 79's
regressions came from (keep plus re-solve, running hold plus off-shift, merge plus
running), and stage tests can't see that.

solve -> starts (late, on a different machine, a rework unit, two jobs in a wash tank)
-> Dispatch -> hand reassign -> re-solve at 15:50 New York -> Dispatch -> undo. After
each stage: every solve plans; every running op sits on the machine it started on, from
its actual start, with whoever started it; and nobody is booked on two things at once.
"""
from datetime import datetime, time as dtime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase

from Tracker.models import (
    DowntimeEvent, Equipments, LaborCalendarBlock, Parts, PartsStatus, PartTypes, Processes, ProcessStep,
    ScheduledTask, ScheduleResult, Shift,
    StepEquipmentAffinity, StepExecution, Steps, StepTiming, Tenant, User, WorkOrder, WorkOrderStatus,
)
from Tracker.models.scheduling import SolverStatus
from Tracker.tests.base import TenantContextMixin

NY = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


def _at(h, m=0):
    """A Tuesday in the plant."""
    return datetime(2027, 1, 5, h, m, tzinfo=NY).astimezone(UTC)


class RunningRuleScenarioTests(TenantContextMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Run81", slug="run81", tier="PRO", default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)
        self.shift = Shift.objects.create(tenant=self.tenant, name="Day", code="DR81", start_time=dtime(8, 0),
                                          end_time=dtime(16, 0), days_of_week="0,1,2,3,4", is_active=True)
        self.ops = [User.objects.create(username=f"run81-{i}", email=f"run81-{i}@o.test", tenant=self.tenant,
                                        user_type='INTERNAL', is_active=True, default_shift=self.shift)
                    for i in range(4)]
        pt = PartTypes.objects.create(tenant=self.tenant, name="InjR81")
        self.pt = pt
        # Turning on two attended machines (the default: on shift only).
        self.m1 = Equipments.objects.create(tenant=self.tenant, name="CNC-R1", is_schedulable=True, runs_unattended=False)
        self.m2 = Equipments.objects.create(tenant=self.tenant, name="CNC-R2", is_schedulable=True, runs_unattended=False)
        self.turn = Steps.objects.create(tenant=self.tenant, part_type=pt, name="TurnR", step_type="TASK")
        StepTiming.objects.create(tenant=self.tenant, step=self.turn, cycle_time_minutes=120)
        for m in (self.m1, self.m2):
            StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.turn, equipment=m)
        self.turning = Processes.objects.create(tenant=self.tenant, name="TurnP", part_type=pt)
        ProcessStep.objects.create(process=self.turning, step=self.turn, order=1)
        # Washing in a tank that takes two jobs at once.
        self.tank = Equipments.objects.create(tenant=self.tenant, name="Wash-R", is_schedulable=True,
                                              runs_unattended=True, batch_capacity=2, batch_mode="concurrent")
        self.wash = Steps.objects.create(tenant=self.tenant, part_type=pt, name="WashR", step_type="TASK")
        StepTiming.objects.create(tenant=self.tenant, step=self.wash, cycle_time_minutes=60)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.wash, equipment=self.tank)
        self.washing = Processes.objects.create(tenant=self.tenant, name="WashP", part_type=pt)
        ProcessStep.objects.create(process=self.washing, step=self.wash, order=1)

        self.units = {}
        for name, process, step, status in (
                ("late", self.turning, self.turn, "PENDING"),        # starts late, on the other machine
                ("other", self.turning, self.turn, "PENDING"),       # planned work beside it
                ("rework", self.turning, self.turn, PartsStatus.REWORK_NEEDED),
                ("eve", self.turning, self.turn, "PENDING"),         # starts at 15:00, runs past 16:00
                ("tank1", self.washing, self.wash, "PENDING"),
                ("tank2", self.washing, self.wash, "PENDING")):
            wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=f"WO-R-{name}", quantity=1, process=process,
                                          workorder_status=WorkOrderStatus.IN_PROGRESS)
            self.units[name] = Parts.objects.create(tenant=self.tenant, ERP_id=f"R-{name}", part_type=pt,
                                                    work_order=wo, step=step, part_status=status)

    # --- stages -----------------------------------------------------------------

    def _solve(self, now):
        from Tracker.services.scheduling.solver import solve_schedule
        with mock.patch("django.utils.timezone.now", return_value=now):
            result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE),
                      f"solve at {now:%H:%M}Z: {result.infeasible_reason}")
        return result

    def _dispatch(self, now):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        with mock.patch("django.utils.timezone.now", return_value=now):
            summary = dispatch_operators(self.tenant)
        self.assertEqual(summary.status, 'ok', f"dispatch at {now:%H:%M}Z")
        return summary

    def _start(self, name, step, machine, operator, at):
        from Tracker.models.qms import EquipmentRole, StepExecutionEquipment
        part = self.units[name]
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.IN_PROGRESS)
        se = StepExecution.objects.create(tenant=self.tenant, part=part, step=step, status="IN_PROGRESS",
                                          assigned_to=operator, started_at=at)
        StepExecutionEquipment.objects.create(step_execution=se, equipment=machine, role=EquipmentRole.PRODUCTION)

    # --- the rule ---------------------------------------------------------------

    def _assert_rule(self, stage, now, *, operators_written=True, walk_ins=()):
        sched = ScheduleResult.objects.in_force().filter(tenant=self.tenant).first()
        self.assertIsNotNone(sched, stage)
        # Read off the visits directly, not through the code under test.
        running = {}
        for se in StepExecution.objects.open().filter(started_at__isnull=False).prefetch_related('equipment_links'):
            links = list(se.equipment_links.all())
            running[(se.part_id, se.step_id)] = (se.started_at, links[0].equipment_id if links else None,
                                                 se.assigned_to_id)
        no_row = []   # running work the plan has no row for yet (new work since the solve)
        for (part_id, step_id), (started_at, machine_id, operator_id) in running.items():
            t = ScheduledTask.objects.filter(schedule=sched, part_id=part_id, step_id=step_id).first()
            if t is None and part_id in walk_ins:
                no_row.append((operator_id, started_at))
                continue
            self.assertIsNotNone(t, f"{stage}: running op missing from the plan")
            if t.in_progress:   # placed by a solve that saw it running
                self.assertEqual(t.machine_id, machine_id, f"{stage}: not where it runs")
                self.assertEqual(t.start_time, started_at, f"{stage}: not from its actual start")
            if operators_written:
                self.assertEqual(t.assigned_operator_id, operator_id, f"{stage}: not whoever started it")
        # Nobody booked onto two things at once: each person's planned lots (one per bar),
        # from now on, clear of each other and of the running work they're on — with or
        # without a plan row. Running work may overlap running work — two tank jobs
        # started together are what happened.
        lots: dict = {}
        tasks = list(ScheduledTask.objects.filter(schedule=sched).select_related('part'))
        for t in tasks:
            if t.assigned_operator_id is None:
                continue
            key = (t.assigned_operator_id, t.step_id, t.start_time, t.end_time, t.machine_id, t.part.work_order_id)
            is_running = (t.part_id, t.step_id) in running
            lots[key] = (max(t.start_time, now), t.end_time, is_running)
            # Nobody is planned onto a slot inside their leave (fit to keep: on shift).
            if not is_running:
                self.assertFalse(LaborCalendarBlock.objects.filter(
                    user_id=t.assigned_operator_id, start_time__lt=t.end_time,
                    end_time__gt=max(t.start_time, now)).exists(), f"{stage}: operator booked during their leave")
        for i, (op, started_at) in enumerate(no_row):
            lots[(op, 'walk-in', i)] = (now, max(started_at + timedelta(minutes=120), now + timedelta(minutes=1)), True)
        by_op: dict = {}
        for (op, *_), span in lots.items():
            if span[1] > span[0]:
                by_op.setdefault(op, []).append(span)
        # And no one-at-a-time machine has planned work on top of running work.
        for m in (self.m1, self.m2):
            on = [(max(t.start_time, now), t.end_time, (t.part_id, t.step_id) in running)
                  for t in tasks if t.machine_id == m.id and t.end_time > now]
            for a0, a1, a_run in on:
                for b0, b1, b_run in on:
                    if a_run and not b_run:
                        self.assertFalse(a0 < b1 and b0 < a1, f"{stage}: {m.name} double-booked over running work")
        for op, spans in by_op.items():
            for i, (a0, a1, a_run) in enumerate(spans):
                for b0, b1, b_run in spans[i + 1:]:
                    if a_run and b_run:
                        continue
                    self.assertFalse(a0 < b1 and b0 < a1, f"{stage}: operator {op} double-booked")

    # --- the scenario -------------------------------------------------------------

    def test_the_running_rule_holds_through_a_day(self):
        from Tracker.services.scheduling.edits import undo_last
        from Tracker.services.scheduling.manual_move import MoveRejected, reassign_operator
        op_a, op_b, op_c, op_d = self.ops

        # 1. Morning solve.
        self._solve(_at(9))
        self._assert_rule("1 solve", _at(9))

        # 2. Starts: one late on the machine the plan didn't pick, both tank jobs.
        plan_machine = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["late"]).machine_id
        other_machine = self.m2 if plan_machine == self.m1.id else self.m1
        self._start("late", self.turn, other_machine, op_a, _at(10))
        self._start("tank1", self.wash, self.tank, op_b, _at(10))
        self._start("tank2", self.wash, self.tank, op_b, _at(10))

        # 3. Dispatch: the starters keep their work; nobody doubles up; rework is filled.
        self._dispatch(_at(10, 5))
        self._assert_rule("3 dispatch", _at(10, 5))
        rework = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["rework"])
        self.assertIsNotNone(rework.assigned_operator_id, "rework is filled")

        # 4. A hand reassign of planned work goes through; of running work, it's refused.
        other = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["other"])
        reassign_operator(other, op_c)
        late = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["late"])
        ScheduledTask.objects.filter(pk=late.pk).update(actual_start=_at(10))   # Start Work's actuals
        late.refresh_from_db()
        with self.assertRaises(MoveRejected):
            reassign_operator(late, op_c)

        # 5. Another start at 15:00 that runs past the shift's end, then a re-solve at 15:50.
        self._start("eve", self.turn, self.m1 if other_machine == self.m2 else self.m2, op_b, _at(15))
        self._solve(_at(15, 50))
        self._assert_rule("5 re-solve", _at(15, 50))
        tanked = set(ScheduledTask.objects.filter(schedule__is_active=True, step=self.wash)
                     .values_list('machine_id', flat=True))
        self.assertEqual(tanked, {self.tank.id}, "both running tank jobs stay in the tank")
        # The hand choice survived the re-solve (user ruling 12/29).
        other = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["other"])
        self.assertEqual((other.assigned_operator_id, other.operator_pinned), (op_c.id, True),
                         "5 re-solve: the hand-chosen operator was wiped")

        # 6. Dispatch again: it keeps the hand choice.
        self._dispatch(_at(15, 52))
        self._assert_rule("6 dispatch", _at(15, 52))
        other.refresh_from_db()
        self.assertEqual((other.assigned_operator_id, other.operator_pinned), (op_c.id, True),
                         "6 dispatch: the hand-chosen operator wasn't kept")

        # 7. Undo the Dispatch: running work stays where it is, with whoever started it.
        sched = ScheduleResult.objects.in_force().filter(tenant=self.tenant).first()
        with mock.patch("django.utils.timezone.now", return_value=_at(15, 53)):
            undo_last(sched)
        self._assert_rule("7 undo", _at(15, 53))

        # 8. What actually happens next (user rulings 12/30): op_c goes on leave for two days;
        # the machine running "eve" goes down at 16:30, mid-run; op_d starts walk-in work
        # the plan has no row for. Dispatch, re-solve, Dispatch: the leave is respected
        # (fit to keep), the machine isn't double-booked before it goes down, and the
        # walk-in's starter is busy whether or not a row exists yet.
        LaborCalendarBlock.objects.create(tenant=self.tenant, user=op_c, kind='PTO', recurrence='ONCE',
                                          start_time=_at(15, 54), end_time=_at(15, 54) + timedelta(days=2))
        eve_machine = self.m1 if other_machine == self.m2 else self.m2
        DowntimeEvent.objects.create(tenant=self.tenant, reported_by=op_a, equipment=eve_machine,
                                     category="UNPLANNED", start_time=_at(16, 30), end_time=_at(18))
        # "late" finishes, freeing its machine for the walk-in.
        StepExecution.objects.filter(part=self.units["late"], exited_at__isnull=True).update(
            status="COMPLETED", exited_at=_at(15, 53))
        Parts.objects.filter(pk=self.units["late"].pk).update(part_status="COMPLETED")
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-R-walkin", quantity=1, process=self.turning,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.units["walkin"] = Parts.objects.create(tenant=self.tenant, ERP_id="R-walkin", part_type=self.pt,
                                                    work_order=wo, step=self.turn, part_status="PENDING")
        self._start("walkin", self.turn, other_machine, op_d, _at(15, 54))
        walk_ins = {self.units["walkin"].id}
        self._dispatch(_at(15, 55))
        self._assert_rule("8 dispatch", _at(15, 55), walk_ins=walk_ins)
        # op_c's hand choice isn't kept while they're on leave (running.available, the one
        # "on shift for the slot" test Dispatch and the solve share).
        other = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["other"])
        if other.end_time > _at(15, 55):
            self.assertNotEqual(other.assigned_operator_id, op_c.id, "8 dispatch: kept on leave")
        self._solve(_at(15, 56))
        self._assert_rule("8 re-solve", _at(15, 56))
        self._dispatch(_at(15, 57))
        self._assert_rule("8 dispatch again", _at(15, 57))

        # 9. (user rulings 12/30, the visits decide) "eve" finishes since the solve; the
        # rework unit is chosen by hand for op_a, who then clocks out for lunch over its
        # slot. Dispatch: nobody is booked on the finished row, the hand choice isn't kept
        # through the lunch. Re-solve, Dispatch: the same holds.
        from Tracker.models import TimeEntry
        StepExecution.objects.filter(part=self.units["eve"], exited_at__isnull=True).update(
            status="COMPLETED", exited_at=_at(15, 58))
        Parts.objects.filter(pk=self.units["eve"].pk).update(part_status="COMPLETED")
        rework = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["rework"])
        ScheduledTask.objects.filter(pk=rework.pk).update(assigned_operator=op_a, operator_pinned=True)
        rework.refresh_from_db()
        TimeEntry.objects.create(tenant=self.tenant, user=op_a, entry_type='LUNCH',
                                 start_time=min(rework.start_time, _at(15, 58)), end_time=rework.end_time)
        # Re-solve first: the carry must read the clock-out as Dispatch does.
        lunch = (min(rework.start_time, _at(15, 58)), rework.end_time)
        self._solve(_at(15, 59))
        self._assert_rule("9 re-solve", _at(15, 59))
        rework = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["rework"])
        self.assertFalse(rework.assigned_operator_id == op_a.id
                         and rework.start_time < lunch[1] and lunch[0] < rework.end_time,
                         "9 re-solve: hand choice carried through their lunch")
        self._dispatch(_at(16, 0))
        self._assert_rule("9 dispatch", _at(16, 0))
        rework.refresh_from_db()
        self.assertFalse(rework.assigned_operator_id == op_a.id
                         and rework.start_time < lunch[1] and lunch[0] < rework.end_time,
                         "9 dispatch: hand choice kept through their lunch")
