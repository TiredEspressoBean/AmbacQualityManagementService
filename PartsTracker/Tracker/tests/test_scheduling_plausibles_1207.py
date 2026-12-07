"""Scheduling hunt 2026-12-07, batch 5: the 'plausible' findings, each reproduced
before it was fixed (every test here failed on the code before the fix, its message
carrying the wrong value it saw), plus the batch_capacity overlap finding.

User rulings for the judgement calls: a first piece stands only where it is valid
wherever the run could land (conservative); on-hand stock is allocated across orders
by due date; a work centre with no machines has no machine norm.
"""
from datetime import time as dtime, timedelta
from unittest import mock

from django.utils import timezone

from Tracker.models import (
    Equipments, Parts, PartTypes, Processes, ProcessStep, ScheduledTask, ScheduleResult,
    Shift, StepEquipmentAffinity, StepExecution, Steps, StepTiming, User, WorkOrder,
    WorkOrderStatus,
)
from Tracker.models.scheduling import SolverStatus
from Tracker.services.scheduling.solver import solve_schedule
from Tracker.tests.base import TenantTestCase

_SOLVED = (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE)


class _Shop(TenantTestCase):
    """Turn (60 min) → Mill (30 min) on CNC-1, an all-day shift and one operator — the
    scheduling review's fixture (test_scheduling_review_1113)."""

    def setUp(self):
        super().setUp()
        t = self.tenant = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="Injector")
        self.process = Processes.objects.create(tenant=t, name="P", part_type=self.pt)
        self.machine = Equipments.objects.create(tenant=t, name="CNC-1", is_schedulable=True)
        self.step1 = Steps.objects.create(tenant=t, part_type=self.pt, name="Turn", step_type="TASK")
        self.step2 = Steps.objects.create(tenant=t, part_type=self.pt, name="Mill", step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=self.step1, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step2, order=2)
        StepTiming.objects.create(tenant=t, step=self.step1, cycle_time_minutes=60)
        StepTiming.objects.create(tenant=t, step=self.step2, cycle_time_minutes=30)
        for step in (self.step1, self.step2):
            self._eligible(step, self.machine)
        self.shift = Shift.objects.create(
            tenant=t, name="Day", code="DAY", start_time=dtime(0, 0), end_time=dtime(23, 59),
            days_of_week="0,1,2,3,4,5,6", is_active=True)
        User.objects.create(username="op-proof", tenant=t, user_type='INTERNAL', is_active=True,
                            default_shift=self.shift)

    def _eligible(self, step, machine):
        StepEquipmentAffinity.objects.create(
            tenant=self.tenant, step=step, equipment=machine,
            affinity=StepEquipmentAffinity.Affinity.PREFERRED)

    def _wo(self, erp, n=1, **kw):
        wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id=erp, workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=n, process=self.process, released_at=timezone.now(), **kw)
        for i in range(n):
            Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-P{i}", part_type=self.pt,
                                 work_order=wo, step=self.step1)
        return wo

    def _first_piece(self, scope, buyoff=45):
        from Tracker.services.mes.step_gates import set_gates_from_flags
        set_gates_from_flags(self.step1, requires_first_piece_inspection=True, fpi_scope=scope)
        StepTiming.objects.filter(step=self.step1).update(first_piece_buyoff_minutes=buyoff)

    def _at(self, result, step, wo=None):
        qs = result.tasks.filter(step=step).select_related('part')
        if wo is not None:
            qs = qs.filter(part__work_order=wo)
        return {t.part.ERP_id: (t.start_time, t.end_time, t.machine_id) for t in qs}

    def _assert_rest_waits(self, at, buyoff):
        """The first piece runs, waits its buy-off, then the rest run."""
        head = min(at, key=lambda erp: at[erp][0])
        head_end = at[head][1]
        rest = {erp: v for erp, v in at.items() if erp != head}
        early = {erp: v[0] for erp, v in rest.items()
                 if v[0] < head_end + timedelta(minutes=buyoff)}
        self.assertFalse(early, (
            f"no buy-off wait: first piece {head} ends {head_end:%H:%M}, but "
            + ", ".join(f"{e} starts {s:%H:%M}" for e, s in early.items())
            + f" — before {head_end + timedelta(minutes=buyoff):%H:%M}. Plan: {at}"))


# 1 ------------------------------------------------------------------------------------

class FirstPieceStandingTests(_Shop):

    def test_a_first_piece_on_machine_a_does_not_release_a_run_on_machine_b(self):
        """Per Equipment: one passed on CNC-1 counted as standing for any eligible
        machine, so a run the solver puts on CNC-2 got no first piece and no wait."""
        from Tracker.models import FPIRecord, FPIStatus
        self._first_piece('PER_EQUIPMENT')
        b = Equipments.objects.create(tenant=self.tenant, name="CNC-2", is_schedulable=True)
        self._eligible(self.step1, b)
        # CNC-1 runs only on a day five days out, so the run goes to CNC-2 now.
        later = Shift.objects.create(
            tenant=self.tenant, name="Later", code="LATER", start_time=dtime(8, 0),
            end_time=dtime(16, 0), is_active=True,
            days_of_week=str((timezone.localdate() + timedelta(days=5)).weekday()))
        self.machine.operating_shifts.add(later)
        wo = self._wo("WO-FPEQ", n=3)
        FPIRecord.objects.create(tenant=self.tenant, work_order=wo, step=self.step1,
                                 part_type=self.pt, status=FPIStatus.PASSED,
                                 equipment=self.machine)
        result = solve_schedule(self.tenant)
        self.assertIn(result.solver_status, _SOLVED, result.infeasible_reason)
        at = self._at(result, self.step1)
        machines = {m for _s, _e, m in at.values()}
        self.assertEqual(machines, {b.id},
                         f"NOT REPRODUCED as built: the run wasn't placed on CNC-2 only ({at})")
        self._assert_rest_waits(at, 45)

    def test_this_shifts_first_piece_does_not_release_a_run_in_a_later_shift(self):
        """Per Shift: one passed this shift counted as standing for the whole solve, so
        a run starting in a later shift got no first piece and no wait."""
        from Tracker.models import FPIRecord, FPIStatus
        from Tracker.services.scheduling.calendars import shift_at
        self._first_piece('PER_SHIFT')
        current = shift_at(self.tenant)
        self.assertIsNotNone(current, "fixture: no current shift")
        wo = self._wo("WO-FPSH", n=3,
                      expected_start=timezone.localdate() + timedelta(days=3))
        FPIRecord.objects.create(tenant=self.tenant, work_order=wo, step=self.step1,
                                 part_type=self.pt, status=FPIStatus.PASSED,
                                 shift=current[0], shift_date=current[1])
        result = solve_schedule(self.tenant)
        self.assertIn(result.solver_status, _SOLVED, result.infeasible_reason)
        at = self._at(result, self.step1)
        first_start = min(s for s, _e, _m in at.values())
        self.assertGreater(first_start - timezone.now(), timedelta(days=1),
                           f"NOT REPRODUCED as built: the run starts in this shift ({at})")
        self._assert_rest_waits(at, 45)


# 2 ------------------------------------------------------------------------------------

class RunningOpHoldsItsGaugeTests(_Shop):

    def test_a_running_op_keeps_its_gauge(self):
        """A running op isn't given an occupancy interval, so a second op needing the
        same gauge can be planned on top of it."""
        from Tracker.models import MeasurementDefinition, PartsStatus
        cmm = Equipments.objects.create(tenant=self.tenant, name="CMM", is_schedulable=True)
        MeasurementDefinition.objects.create(tenant=self.tenant, step=self.step1, label="Bore",
                                             type="PASS_FAIL", default_equipment=cmm)
        m2 = Equipments.objects.create(tenant=self.tenant, name="CNC-2", is_schedulable=True)
        self._eligible(self.step1, m2)
        running = self._wo("WO-RUN", n=1)
        waiting = self._wo("WO-WAIT", n=1)
        part = running.parts.first()
        part.part_status = PartsStatus.IN_PROGRESS
        part.save(update_fields=['part_status'])
        now = timezone.now()
        se = StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step1,
                                          status='IN_PROGRESS')
        StepExecution.objects.filter(pk=se.pk).update(
            entered_at=now - timedelta(minutes=10), started_at=now - timedelta(minutes=10))
        result = solve_schedule(self.tenant)
        self.assertIn(result.solver_status, _SOLVED, result.infeasible_reason)
        run = result.tasks.get(step=self.step1, part=part)
        other = result.tasks.get(step=self.step1, part__work_order=waiting)
        self.assertTrue(run.in_progress, "fixture: the first op isn't running")
        overlap = run.start_time < other.end_time and other.start_time < run.end_time
        self.assertFalse(overlap, (
            f"both on the CMM at once: running {run.start_time:%H:%M}-{run.end_time:%H:%M}, "
            f"planned {other.start_time:%H:%M}-{other.end_time:%H:%M}"))


# 3 ------------------------------------------------------------------------------------

class OnHandAllocationTests(_Shop):

    def test_fifteen_on_hand_do_not_cover_two_orders_of_ten(self):
        """Each order was netted against the whole on-hand quantity."""
        from Tracker.models import BOM, BOMLine, Material, MaterialLot
        from Tracker.services.scheduling import data
        comp = Material.objects.create(tenant=self.tenant, name="Oring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=comp, quantity=1,
                               source="BUY", consumed_at_step=self.step2, line_number=1)
        MaterialLot.objects.create(
            tenant=self.tenant, lot_number="L-15", material=comp,
            received_date=timezone.localdate(), received_by=self.user_a, quantity=15,
            quantity_remaining=15, unit_of_measure="EA", status="ACCEPTED")
        a = self._wo("WO-A", n=10)
        b = self._wo("WO-B", n=10)
        hz = data.get_schedule_horizon(self.tenant)
        release, short, _ = data.get_material_gates(self.tenant, hz)
        gated = {wo.ERP_id for wo in (a, b)
                 if (wo.id, self.step2.id) in short or (wo.id, self.step2.id) in release}
        self.assertTrue(gated, "15 on hand, 20 needed: neither order is gated or short")


# 4 ------------------------------------------------------------------------------------

class CommittedDraftWindowTests(_Shop):

    def _sched(self, created, **kw):
        s = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=created,
                                          horizon_end=created + timedelta(days=30), **kw)
        # A live one went live when it was made; one that never went live has no time.
        ScheduleResult.objects.filter(pk=s.pk).update(
            created_at=created, activated_at=created if kw.get('is_active') else None)
        return s

    def test_an_op_started_before_the_commit_is_judged_by_the_plan_then_live(self):
        """A draft solved at T0 and committed at T1: an op started between them ran under
        the old live plan, but its plan-at-start is read from the draft."""
        from Tracker.services.scheduling.actuals import record_execution_actuals
        now = timezone.now().replace(microsecond=0)
        wo = self._wo("WO-ADH", n=1)
        part = wo.parts.first()
        live = self._sched(now - timedelta(hours=3), is_active=True)
        draft = self._sched(now - timedelta(hours=2), is_draft=True)       # T0
        live_start = now - timedelta(hours=1, minutes=30)
        draft_start = now - timedelta(minutes=10)
        for s, st in ((live, live_start), (draft, draft_start)):
            ScheduledTask.objects.create(tenant=self.tenant, schedule=s, part=part,
                                         step=self.step1, machine=self.machine,
                                         start_time=st, end_time=st + timedelta(hours=1))
        # Started at T0 + 30 min, under the live plan.
        se = StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step1,
                                          status='IN_PROGRESS')
        StepExecution.objects.filter(pk=se.pk).update(
            entered_at=now - timedelta(hours=1, minutes=30),
            started_at=now - timedelta(hours=1, minutes=30))
        # Committed at T1 = now.
        from Tracker.services.scheduling.scenario import commit_draft
        commit_draft(self.tenant)
        se.refresh_from_db()
        record_execution_actuals(se)
        task = ScheduledTask.objects.get(schedule=draft, part=part, step=self.step1)
        self.assertEqual(task.planned_start_at_start, live_start, (
            f"judged against the draft: planned_start_at_start = "
            f"{task.planned_start_at_start:%H:%M} (the draft's), but the plan live at the "
            f"start said {live_start:%H:%M}"))

    def test_a_failed_solve_does_not_end_the_live_plans_window(self):
        """A failed (never live) result counts as a live window, so an op the live plan
        had due after the failure, and never started, isn't reported missed."""
        from Tracker.services.scheduling.adherence import adherence_ops
        now = timezone.now().replace(microsecond=0)
        wo = self._wo("WO-MISS", n=1)
        part = wo.parts.first()
        live = self._sched(now - timedelta(hours=5), is_active=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=live, part=part,
                                     step=self.step1, machine=self.machine,
                                     start_time=now - timedelta(hours=2),
                                     end_time=now - timedelta(hours=1))
        self._sched(now - timedelta(hours=4), solver_status=SolverStatus.INFEASIBLE,
                    infeasible_reason="the solver found no plan")
        missed = [o for o in adherence_ops(self.tenant, days=1, now=now)
                  if o['state'] == 'missed' and o['part_erp'] == "WO-MISS-P0"]
        self.assertTrue(missed, "due under the live plan, never started — not reported missed")


# 5 ------------------------------------------------------------------------------------

class TwoActiveSchedulesTests(_Shop):

    def test_interleaved_solves_leave_one_live_schedule(self):
        """Deterministic interleaving of two persists: solve A deactivates the live plan,
        then — before A creates its result — solve B runs to completion. Nothing
        serialises them, so both results end up active."""
        self._wo("WO-RACE", n=1)
        manager_cls = type(ScheduleResult.objects)
        orig_create = manager_cls.create
        state = {'nested': False}

        def create(mgr, *args, **kwargs):
            if mgr.model is ScheduleResult and not state['nested'] and not kwargs.get('is_draft'):
                state['nested'] = True
                solve_schedule(self.tenant, time_limit_seconds=10)   # solve B, in A's gap
            return orig_create(mgr, *args, **kwargs)

        with mock.patch.object(manager_cls, 'create', create):
            solve_schedule(self.tenant, time_limit_seconds=10)       # solve A
        active = list(ScheduleResult.objects.filter(tenant=self.tenant, is_active=True)
                      .values_list('id', flat=True))
        self.assertTrue(state['nested'], "fixture: the interleaving never happened")
        self.assertEqual(len(active), 1, f"{len(active)} active schedules for one tenant: {active}")


# 6 ------------------------------------------------------------------------------------

class WorkCentreWithoutEquipmentTests(TenantTestCase):

    def test_an_order_at_a_bench_cell_is_released(self):
        """A work centre with no machines has machine capacity 0, so its norm is 0: any
        order with hours there breaches it, and starvation release skips norm-0
        resources — the order is held for good."""
        from Tracker.models import OptimizationConfig, WorkCenter
        from Tracker.models.scheduling import ReleaseMode
        from Tracker.services.planning.workload_control import recommend_release
        t = self.tenant_a
        shift = Shift.objects.create(tenant=t, code="DAY", name="Day", start_time=dtime(8, 0),
                                     end_time=dtime(16, 0), days_of_week="0,1,2,3,4",
                                     is_active=True)
        from Tracker.models import TenantMembership
        op = User.objects.create(username="wlc-proof", tenant=t, user_type='INTERNAL',
                                 is_active=True, default_shift=shift)
        TenantMembership.objects.update_or_create(tenant=t, user=op,
                                                  defaults={'status': 'ACTIVE'})
        OptimizationConfig.objects.create(tenant=t, horizon_days=5,
                                          release_mode=ReleaseMode.MANUAL)
        bench = WorkCenter.objects.create(tenant=t, name="Assembly bench", code="BENCH")
        pt = PartTypes.objects.create(tenant=t, name="Widget")
        # Something already released on a machine cell, so the crew isn't idle: with an
        # idle crew, starvation release would let the bench order through on its account
        # and hide what the bench's norm of 0 does.
        cell = WorkCenter.objects.create(tenant=t, name="Cell A", code="A")
        m = Equipments.objects.create(tenant=t, name="M-A", is_schedulable=True,
                                      runs_unattended=False)
        cell.equipment.add(m)
        cut = Steps.objects.create(tenant=t, part_type=pt, name="Cut", step_type="TASK",
                                   work_center=cell)
        StepTiming.objects.create(tenant=t, step=cut, cycle_time_minutes=60)
        p_a = Processes.objects.create(tenant=t, name="P-A", part_type=pt)
        ProcessStep.objects.create(process=p_a, step=cut, order=1)
        busy = WorkOrder.objects.create(
            tenant=t, ERP_id="WO-BUSY", workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=1, process=p_a, released_at=timezone.now(),
            expected_completion=timezone.localdate() + timedelta(days=4))
        Parts.objects.create(tenant=t, ERP_id="WO-BUSY-P0", part_type=pt, work_order=busy, step=cut)
        step = Steps.objects.create(tenant=t, part_type=pt, name="Assemble", step_type="TASK",
                                    work_center=bench)
        StepTiming.objects.create(tenant=t, step=step, cycle_time_minutes=60)
        proc = Processes.objects.create(tenant=t, name="P-B", part_type=pt)
        ProcessStep.objects.create(process=proc, step=step, order=1)
        wo = WorkOrder.objects.create(
            tenant=t, ERP_id="WO-BENCH", workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=1, process=proc, expected_completion=timezone.localdate() + timedelta(days=4))
        Parts.objects.create(tenant=t, ERP_id="WO-BENCH-P0", part_type=pt, work_order=wo, step=step)
        out = recommend_release(t)
        d = next(d for d in out['decisions'] if d['erp_id'] == "WO-BENCH")
        bench_row = next((r for r in out['resources'] if r['name'] == "Assembly bench"), None)
        self.assertTrue(d['release'], (
            f"held: {d['reason']} (blocking {d['blocking_resource']}); bench resource row "
            f"{bench_row}"))


# 7 ------------------------------------------------------------------------------------

class UndatedOrderOverdueTests(TenantTestCase):

    def test_an_undated_order_is_not_overdue_on_the_release_list(self):
        """No dates at all: the due date falls back to today and the planned start to
        today − lead time, which is in the past — so it always reads overdue."""
        from Tracker.services.planning import rccp
        t = self.tenant_a
        pt = PartTypes.objects.create(tenant=t, name="Widget")
        step = Steps.objects.create(tenant=t, part_type=pt, name="Cut", step_type="TASK")
        StepTiming.objects.create(tenant=t, step=step, cycle_time_minutes=600)
        proc = Processes.objects.create(tenant=t, name="P", part_type=pt)
        ProcessStep.objects.create(process=proc, step=step, order=1)
        wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-UNDATED",
                                      workorder_status=WorkOrderStatus.PENDING,
                                      quantity=5, process=proc)
        for i in range(5):
            Parts.objects.create(tenant=t, ERP_id=f"WO-UNDATED-P{i}", part_type=pt,
                                 work_order=wo, step=step)
        out = rccp.build_capacity_load(t, months=6)
        row = next((r for r in out['planned_releases'] if r['erp_id'] == "WO-UNDATED"), None)
        self.assertIsNotNone(row, f"NOT REPRODUCED as built: not on the release list "
                                  f"({out['planned_releases']})")
        self.assertFalse(row['overdue'], (
            f"undated order flagged overdue: planned_start {row['planned_start']}, "
            f"due {row['due_date']}"))


# 8 ------------------------------------------------------------------------------------

class ConcurrentCapacityOverlapTests(_Shop):

    def test_jobs_a_multi_job_machine_may_run_together_are_not_a_clash(self):
        """A batch_capacity=3 machine runs up to three jobs at once; the overlap report
        counts every pair as a double-booking."""
        from Tracker.services.scheduling.violations import find_machine_overlaps
        oven = Equipments.objects.create(tenant=self.tenant, name="Oven", is_schedulable=True,
                                         batch_capacity=3)
        now = timezone.now().replace(microsecond=0)
        sched = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now,
                                              horizon_end=now + timedelta(days=30), is_active=True)
        for i in range(3):
            wo = self._wo(f"WO-OVEN{i}", n=1)
            ScheduledTask.objects.create(tenant=self.tenant, schedule=sched,
                                         part=wo.parts.first(), step=self.step1, machine=oven,
                                         start_time=now + timedelta(minutes=10 * i),
                                         end_time=now + timedelta(hours=2))
        clashes = find_machine_overlaps(sched)
        self.assertEqual(clashes, [], (
            f"{len(clashes)} overlaps reported on a capacity-3 machine running 3 jobs"))


# A (user-approved addition) --------------------------------------------------------

class DeletingAMachineClosesItsEligibilityTests(_Shop):

    def test_deleting_a_machine_archives_its_step_affinities(self):
        """A deleted machine left its StepEquipmentAffinity rows open, so everything that
        reads eligibility (the start gate's machines, tooling, diagnostics) still saw
        it. Archived with the machine, marked so a restore can tell them apart."""
        from Tracker.models import ArchiveReason, StepEquipmentAffinity
        self.authenticate_superuser(self.tenant)
        r = self.client.delete(f"/api/Equipment/{self.machine.id}/")
        self.assertIn(r.status_code, (200, 204), r.content)
        open_links = StepEquipmentAffinity.objects.filter(equipment=self.machine, archived=False)
        self.assertFalse(open_links.exists(),
                         f"{open_links.count()} affinities still open on a deleted machine")
        reasons = set(ArchiveReason.objects.filter(
            object_id__in=[str(a.pk) for a in StepEquipmentAffinity.objects.filter(
                equipment=self.machine)]).values_list('notes', flat=True))
        self.assertEqual(reasons, {f"Machine archived: {self.machine.id}"})


# B (user-approved addition) --------------------------------------------------------

class PromiseCountsOnlyLoadDueBeforeTheDateTests(TenantTestCase):

    def test_work_due_late_in_the_month_does_not_block_an_early_promise(self):
        """Capable-to-promise set the due month's WHOLE load against the hours left
        before the due date, so work due at the month's end counted against a promise
        for the 10th — 'no' for an order that fits in the hours free before it."""
        from datetime import date, datetime
        from Tracker.models import TenantMembership, WorkCenter
        from Tracker.services.core.clock import plant_tz
        from Tracker.services.planning import rccp
        t = self.tenant_a
        shift = Shift.objects.create(tenant=t, code="DAY", name="Day", start_time=dtime(8, 0),
                                     end_time=dtime(16, 0), days_of_week="0,1,2,3,4",
                                     is_active=True)
        op = User.objects.create(username="ctp-op", tenant=t, user_type='INTERNAL',
                                 is_active=True, default_shift=shift)
        TenantMembership.objects.update_or_create(tenant=t, user=op,
                                                  defaults={'status': 'ACTIVE'})
        wc = WorkCenter.objects.create(tenant=t, name="Cell A", code="A")
        m = Equipments.objects.create(tenant=t, name="M-1", is_schedulable=True,
                                      runs_unattended=False)
        wc.equipment.add(m)
        pt = PartTypes.objects.create(tenant=t, name="Widget")
        from Tracker.models import ProcessStatus
        proc = Processes.objects.create(tenant=t, name="W", part_type=pt,
                                        status=ProcessStatus.APPROVED)
        step = Steps.objects.create(tenant=t, part_type=pt, name="Cut", step_type="TASK",
                                    work_center=wc)
        StepTiming.objects.create(tenant=t, step=step, cycle_time_minutes=60)
        ProcessStep.objects.create(process=proc, step=step, order=1)
        # 60 h of work planned for 20–31 March: none of it before the 10th.
        late = WorkOrder.objects.create(
            tenant=t, ERP_id="WO-LATE-MARCH", workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=60, process=proc, expected_start=date(2027, 3, 20),
            expected_completion=date(2027, 3, 31))
        for i in range(60):
            Parts.objects.create(tenant=t, ERP_id=f"WO-LATE-MARCH-P{i}", part_type=pt,
                                 work_order=late, step=step)
        # Monday 1 March 2027, 08:00: eight working days (64 h) before the 10th's end.
        now = datetime(2027, 3, 1, 8, 0, tzinfo=plant_tz(t))
        r = rccp.capable_to_promise(t, pt.id, 40, date(2027, 3, 10), months=6, now=now)
        self.assertTrue(r["feasible"], (
            f"40 h due 10 March refused with 64 h free before it: {r.get('binding_resources')}"))
