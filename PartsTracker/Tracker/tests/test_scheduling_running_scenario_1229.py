"""The running-op rule, end to end in one plant: the pieces meeting is where 77 and 79's
regressions came from (keep plus re-solve, running hold plus off-shift, merge plus
running), and stage tests can't see that.

solve -> starts (late, on a different machine, a rework unit, two jobs in a wash tank)
-> Dispatch -> hand reassign -> re-solve at 15:50 New York -> Dispatch -> undo. After
each stage: every solve plans; every running op sits on the machine it started on, from
its actual start, with whoever started it; and nobody is booked on two things at once.
A part is out at a vendor throughout (and another back from it, waiting): its slot stays
at the expected return, nobody here is put on it, and no drag or Undo moves it.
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
        # Then out to a plater (outside processing, 2 days) and back for a final check — a
        # real vendor step on the route every stage runs with.
        from Tracker.models import Companies
        self.vendor = Companies.objects.create(tenant=self.tenant, name="Plater R81")
        self.plate = Steps.objects.create(tenant=self.tenant, part_type=pt, name="PlateR", step_type="TASK",
                                          is_outside_process=True, outside_supplier=self.vendor,
                                          outside_process_lead_days=2)
        self.final = Steps.objects.create(tenant=self.tenant, part_type=pt, name="FinalR", step_type="TASK")
        StepTiming.objects.create(tenant=self.tenant, step=self.final, cycle_time_minutes=30)
        ProcessStep.objects.create(process=self.turning, step=self.plate, order=2)
        ProcessStep.objects.create(process=self.turning, step=self.final, order=3)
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
                ("tank2", self.washing, self.wash, "PENDING"),
                ("vendor", self.turning, self.plate, PartsStatus.AT_OUTSIDE_PROCESS),   # out at the plater
                ("returned", self.turning, self.final, "PENDING")):                     # back, waiting
            wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id=f"WO-R-{name}", quantity=1, process=process,
                                          workorder_status=WorkOrderStatus.IN_PROGRESS)
            self.units[name] = Parts.objects.create(tenant=self.tenant, ERP_id=f"R-{name}", part_type=pt,
                                                    work_order=wo, step=step, part_status=status)
        self.shipped_at = _at(8)
        self._send_out("vendor", self.shipped_at)
        from Tracker.models import OutsideProcessShipment
        back = OutsideProcessShipment.objects.create(tenant=self.tenant, supplier=self.vendor, step=self.plate,
                                                     status="RETURNED", returned_at=_at(8) - timedelta(days=1))
        OutsideProcessShipment.objects.filter(pk=back.pk).update(shipped_at=_at(8) - timedelta(days=3))  # auto_now_add
        back.refresh_from_db()
        StepExecution.objects.create(tenant=self.tenant, part=self.units["returned"], step=self.plate,
                                     status="COMPLETED", started_at=back.shipped_at, exited_at=back.returned_at,
                                     outside_process_shipment=back)

    def _send_out(self, name, at):
        """A unit shipped to the plater at `at`: a SENT shipment, its visit started by op_d."""
        from Tracker.models import OutsideProcessShipment
        sh = OutsideProcessShipment.objects.create(tenant=self.tenant, supplier=self.vendor, step=self.plate,
                                                   status="SENT")
        OutsideProcessShipment.objects.filter(pk=sh.pk).update(shipped_at=at)   # auto_now_add
        StepExecution.objects.create(tenant=self.tenant, part=self.units[name], step=self.plate,
                                     status="IN_PROGRESS", assigned_to=self.ops[3], started_at=at,
                                     outside_process_shipment=sh)
        return sh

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
            if step_id == self.plate.id:
                # At the vendor: fixed at its expected return, and nobody here is on it.
                self.assertIsNone(t.assigned_operator_id, f"{stage}: someone dispatched to a part at a vendor")
                self.assertIsNone(t.machine_id, f"{stage}: vendor work on a machine")
                self.assertEqual(t.end_time, self.shipped_at + timedelta(days=2), f"{stage}: vendor slot moved")
                continue
            if operators_written:
                self.assertEqual(t.assigned_operator_id, operator_id, f"{stage}: not whoever started it")
        # Nobody booked onto two things at once: each person's planned lots (one per bar),
        # from now on, clear of each other and of the running work they're on — with or
        # without a plan row. Running work may overlap running work — two tank jobs
        # started together are what happened.
        lots: dict = {}
        evidence: dict = {}   # key -> what the task was, for a failure to show
        tasks = list(ScheduledTask.objects.filter(schedule=sched).select_related('part', 'step'))
        for t in tasks:
            if t.assigned_operator_id is None:
                continue
            key = (t.assigned_operator_id, t.step_id, t.start_time, t.end_time, t.machine_id, t.part.work_order_id)
            is_running = (t.part_id, t.step_id) in running
            lots[key] = (max(t.start_time, now), t.end_time, is_running)
            evidence[key] = (f"{t.part.ERP_id}@{t.step.name} {t.start_time:%H:%M}-{t.end_time:%H:%M}Z "
                             f"machine={t.machine_id and str(t.machine_id)[-4:]} running={is_running} "
                             f"in_progress={t.in_progress} pinned={t.is_pinned} op_pinned={t.operator_pinned} "
                             f"fence={t.fence_zone} requires_op={t.requires_operator} "
                             f"actual_start={t.actual_start and f'{t.actual_start:%H:%M}'}")
            # Nobody is planned onto a slot inside their leave (fit to keep: on shift).
            if not is_running:
                self.assertFalse(LaborCalendarBlock.objects.filter(
                    user_id=t.assigned_operator_id, start_time__lt=t.end_time,
                    end_time__gt=max(t.start_time, now)).exists(), f"{stage}: operator booked during their leave")
        for i, (op, started_at) in enumerate(no_row):
            lots[(op, 'walk-in', i)] = (now, max(started_at + timedelta(minutes=120), now + timedelta(minutes=1)), True)
            evidence[(op, 'walk-in', i)] = f"walk-in started {started_at:%H:%M}Z, no plan row"
        by_op: dict = {}
        for key, span in lots.items():
            if span[1] > span[0]:
                by_op.setdefault(key[0], []).append((*span, evidence.get(key, "?")))
        # And no one-at-a-time machine has planned work on top of running work.
        for m in (self.m1, self.m2):
            on = [(max(t.start_time, now), t.end_time, (t.part_id, t.step_id) in running)
                  for t in tasks if t.machine_id == m.id and t.end_time > now]
            for a0, a1, a_run in on:
                for b0, b1, b_run in on:
                    if a_run and not b_run:
                        self.assertFalse(a0 < b1 and b0 < a1, f"{stage}: {m.name} double-booked over running work")
        for op, spans in by_op.items():
            for i, (a0, a1, a_run, a_what) in enumerate(spans):
                for b0, b1, b_run, b_what in spans[i + 1:]:
                    if a_run and b_run:
                        continue
                    # The evidence when it fires: the person, both tasks and their flags,
                    # and the phase that last wrote operators (this stage's name).
                    self.assertFalse(a0 < b1 and b0 < a1, (
                        f"{stage}: operator {op} double-booked "
                        f"(written by: {stage.split(' ', 1)[1]})\n  A: {a_what}\n  B: {b_what}"))
        # Not vacuous: there was running work to check (the part at the vendor at least),
        # people to check once Dispatch has run, and running work on a machine from the
        # first starts on.
        self.assertTrue(running, f"{stage}: no running work to check")
        if "dispatch" in stage:
            self.assertTrue(by_op, f"{stage}: nobody booked to check for double-booking")
        if int(stage.split()[0]) >= 3:
            self.assertTrue(any(t.machine_id in (self.m1.id, self.m2.id) and (t.part_id, t.step_id) in running
                                for t in tasks), f"{stage}: no running work on a machine to check")

    # --- the scenario -------------------------------------------------------------

    def test_the_running_rule_holds_through_a_day(self):
        from Tracker.services.scheduling.edits import undo_last
        from Tracker.services.scheduling.manual_move import MoveRejected, reassign_operator
        op_a, op_b, op_c, op_d = self.ops

        # 1. Morning solve.
        self._solve(_at(9))
        self._assert_rule("1 solve", _at(9))

        # 2. Starts: one late on the machine the plan didn't pick, both tank jobs.
        plan_machine = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["late"], step=self.turn).machine_id
        other_machine = self.m2 if plan_machine == self.m1.id else self.m1
        self._start("late", self.turn, other_machine, op_a, _at(10))
        self._start("tank1", self.wash, self.tank, op_b, _at(10))
        self._start("tank2", self.wash, self.tank, op_b, _at(10))

        # 3. Dispatch: the starters keep their work; nobody doubles up; rework is filled.
        self._dispatch(_at(10, 5))
        self._assert_rule("3 dispatch", _at(10, 5))
        rework = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["rework"], step=self.turn)
        self.assertIsNotNone(rework.assigned_operator_id, "rework is filled")

        # 4. A hand reassign of planned work goes through; of running work, it's refused.
        other = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["other"], step=self.turn)
        reassign_operator(other, op_c)
        late = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["late"], step=self.turn)
        ScheduledTask.objects.filter(pk=late.pk).update(actual_start=_at(10))   # Start Work's actuals
        late.refresh_from_db()
        with self.assertRaises(MoveRejected):
            reassign_operator(late, op_c)
        # The part at the vendor can't be dragged or handed to anyone.
        from Tracker.services.scheduling.manual_move import move_task
        out = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["vendor"], step=self.plate)
        with mock.patch("django.utils.timezone.now", return_value=_at(10, 6)):
            with self.assertRaises(MoveRejected):
                move_task(out, _at(11))
            with self.assertRaises(MoveRejected):
                reassign_operator(out, op_c)

        # 5. Another start at 15:00 that runs past the shift's end, then a re-solve at 15:50.
        self._start("eve", self.turn, self.m1 if other_machine == self.m2 else self.m2, op_b, _at(15))
        self._solve(_at(15, 50))
        self._assert_rule("5 re-solve", _at(15, 50))
        tanked = set(ScheduledTask.objects.filter(schedule__is_active=True, step=self.wash)
                     .values_list('machine_id', flat=True))
        self.assertEqual(tanked, {self.tank.id}, "both running tank jobs stay in the tank")
        # The hand choice survived the re-solve (user ruling 12/29).
        other = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["other"], step=self.turn)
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
        other = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["other"], step=self.turn)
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
        # And an assembly with its part out at the plater, pegged after a component still
        # to turn: the vendor part is a fact the peg can't move.
        assembly = Processes.objects.create(tenant=self.tenant, name="AsmP", part_type=self.pt)
        ProcessStep.objects.create(process=assembly, step=self.plate, order=1)
        ProcessStep.objects.create(process=assembly, step=self.final, order=2)
        parent = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-R-asm", quantity=1, process=assembly,
                                          workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.units["asm"] = Parts.objects.create(tenant=self.tenant, ERP_id="R-asm", part_type=self.pt,
                                                 work_order=parent, step=self.plate,
                                                 part_status=PartsStatus.AT_OUTSIDE_PROCESS)
        self._send_out("asm", self.shipped_at)
        comp = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-R-comp", quantity=1, process=self.turning,
                                        workorder_status=WorkOrderStatus.IN_PROGRESS, pegged_to_workorder=parent)
        self.units["comp"] = Parts.objects.create(tenant=self.tenant, ERP_id="R-comp", part_type=self.pt,
                                                  work_order=comp, step=self.turn, part_status="PENDING")
        StepExecution.objects.filter(part=self.units["eve"], exited_at__isnull=True).update(
            status="COMPLETED", exited_at=_at(15, 58))
        Parts.objects.filter(pk=self.units["eve"].pk).update(part_status="COMPLETED")
        rework = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["rework"], step=self.turn)
        ScheduledTask.objects.filter(pk=rework.pk).update(assigned_operator=op_a, operator_pinned=True)
        rework.refresh_from_db()
        TimeEntry.objects.create(tenant=self.tenant, user=op_a, entry_type='LUNCH',
                                 start_time=min(rework.start_time, _at(15, 58)), end_time=rework.end_time)
        # Re-solve first: the carry must read the clock-out as Dispatch does.
        lunch = (min(rework.start_time, _at(15, 58)), rework.end_time)
        self._solve(_at(15, 59))
        self._assert_rule("9 re-solve", _at(15, 59))
        rework = ScheduledTask.objects.get(schedule__is_active=True, part=self.units["rework"], step=self.turn)
        self.assertFalse(rework.assigned_operator_id == op_a.id
                         and rework.start_time < lunch[1] and lunch[0] < rework.end_time,
                         "9 re-solve: hand choice carried through their lunch")
        self._dispatch(_at(16, 0))
        self._assert_rule("9 dispatch", _at(16, 0))
        rework.refresh_from_db()
        self.assertFalse(rework.assigned_operator_id == op_a.id
                         and rework.start_time < lunch[1] and lunch[0] < rework.end_time,
                         "9 dispatch: hand choice kept through their lunch")
