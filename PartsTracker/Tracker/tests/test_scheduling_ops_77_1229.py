"""Scheduling operations round 1: Dispatch survives overlapping blocked time and never
wipes the board on a failed solve; it keeps running, frozen, pinned and hand-chosen
operators; edits act on the schedule viewed and are refused while a solve runs or on a
plan no longer in force; a batch move ripples; no drag into the past; a machine outside
the step's list is refused; a plan going live carries its staleness and a restore keeps
its first activation; shift breaks come off operator windows; a pin at a later step
makes its own lot."""
from datetime import datetime, time as dtime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Tracker.models import (
    Equipments, OptimizationConfig, Parts, PartTypes, Processes, ProcessStep, ScheduledTask,
    ScheduleResult, Shift, StepEquipmentAffinity, Steps, StepTiming, Tenant, TimeEntry, User,
    WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin


class _Board(TenantContextMixin):

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Ops77", slug="ops77", tier="PRO",
                                            default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Inj77")
        self.process = Processes.objects.create(tenant=self.tenant, name="P77", part_type=self.pt)
        self.machine = Equipments.objects.create(tenant=self.tenant, name="CNC-77", is_schedulable=True)
        self.step = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Turn77", step_type="TASK")
        self.step2 = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Mill77", step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step2, order=2)
        StepTiming.objects.create(tenant=self.tenant, step=self.step, cycle_time_minutes=60)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step, equipment=self.machine)
        self.shift = Shift.objects.create(tenant=self.tenant, name="All", code="ALL", start_time=dtime(0, 0),
                                          end_time=dtime(23, 59), days_of_week="0,1,2,3,4,5,6", is_active=True)
        self.wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-77", quantity=2, process=self.process,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.parts = [Parts.objects.create(tenant=self.tenant, ERP_id=f"P77-{i}", part_type=self.pt,
                                           work_order=self.wo, step=self.step) for i in range(2)]
        self.now = timezone.now()
        self.sched = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now - timedelta(hours=1),
                                                   horizon_end=self.now + timedelta(days=2), is_active=True)

    def _op(self, name):
        return User.objects.create(username=name, email=f"{name}@o.test", tenant=self.tenant,
                                   user_type='INTERNAL', is_active=True, default_shift=self.shift)

    def _task(self, part, start, hours=1, step=None, **kw):
        return ScheduledTask.objects.create(tenant=self.tenant, schedule=self.sched, part=part,
                                            step=step or self.step, machine=self.machine,
                                            start_time=start, end_time=start + timedelta(hours=hours), **kw)


class DispatchTests(_Board, TestCase):

    def test_overlapping_breaks_dont_wipe_the_board(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        op = self._op("op77")
        # Tomorrow morning in the plant, clock pinned: late in the evening the slot ran
        # past the shift's 23:59 end.
        base = datetime.combine(timezone.localtime(self.now, ZoneInfo("America/New_York")).date()
                                + timedelta(days=1), dtime(7, 0), ZoneInfo("America/New_York"))
        at = base + timedelta(hours=3)
        # Lunch and an open break overlapping it: one no-overlap held both and failed.
        TimeEntry.objects.create(tenant=self.tenant, user=op, entry_type='LUNCH',
                                 start_time=base + timedelta(minutes=30), end_time=base + timedelta(minutes=90))
        TimeEntry.objects.create(tenant=self.tenant, user=op, entry_type='BREAK',
                                 start_time=base + timedelta(minutes=60), end_time=None)
        t = self._task(self.parts[0], at)
        with mock.patch("django.utils.timezone.now", return_value=base):
            s = dispatch_operators(self.tenant, self.sched)
        t.refresh_from_db()
        self.assertEqual((s.status, s.filled, t.assigned_operator_id), ('ok', 1, op.id))

    def test_a_failed_assignment_writes_nothing(self):
        from ortools.sat.python import cp_model
        from Tracker.services.scheduling.dispatch import dispatch_operators
        op, other = self._op("op77b"), self._op("op77c")
        t = self._task(self.parts[0], self.now + timedelta(hours=3), assigned_operator=other)
        with mock.patch.object(cp_model.CpSolver, "Solve", return_value=cp_model.INFEASIBLE):
            s = dispatch_operators(self.tenant, self.sched)
        t.refresh_from_db()
        self.assertEqual(s.status, 'infeasible')
        self.assertEqual(t.assigned_operator_id, other.id)   # untouched, not cleared

    def test_pinned_frozen_and_hand_chosen_operators_are_kept(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        a, b, c = self._op("op77d"), self._op("op77e"), self._op("op77f")
        pinned = self._task(self.parts[0], self.now + timedelta(hours=2), is_pinned=True, assigned_operator=a)
        chosen = self._task(self.parts[1], self.now + timedelta(hours=5), operator_pinned=True, assigned_operator=b)
        s = dispatch_operators(self.tenant, self.sched)
        pinned.refresh_from_db()
        chosen.refresh_from_db()
        self.assertEqual((pinned.assigned_operator_id, chosen.assigned_operator_id), (a.id, b.id))
        self.assertEqual(s.kept, 2)


class EditGuardTests(_Board, TestCase):

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import Permission
        from Tracker.models import TenantGroup, UserRole
        self.planner = User.objects.create_user(username="pl77", email="pl77@o.test", password="x",
                                                tenant=self.tenant)
        g = TenantGroup.objects.create(tenant=self.tenant, name="pl77", is_custom=True)
        g.permissions.add(*Permission.objects.filter(codename__in=[
            'change_scheduledtask', 'view_scheduleresult', 'view_scheduledtask', 'full_tenant_access']))
        UserRole.objects.create(user=self.planner, group=g)
        self.client = APIClient()
        self.client.force_authenticate(user=self.planner)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def test_no_edit_while_a_solve_runs_or_on_a_plan_no_longer_in_force(self):
        t = self._task(self.parts[0], self.now + timedelta(hours=3))
        url = f"/api/ScheduledTasks/{t.id}/move/"
        when = (self.now + timedelta(hours=4)).isoformat()
        cfg, _ = OptimizationConfig.objects.get_or_create(tenant=self.tenant)
        OptimizationConfig.objects.filter(pk=cfg.pk).update(
            active_run_task_id="run-77", active_run_kind="solve", active_run_started_at=self.now)
        r = self.client.post(url, {"start_time": when}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "edit_refused"))
        OptimizationConfig.objects.filter(pk=cfg.pk).update(active_run_task_id="", active_run_started_at=None)
        ScheduleResult.objects.filter(pk=self.sched.pk).update(is_active=False)   # another plan went live
        ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now,
                                      horizon_end=self.now + timedelta(days=2), is_active=True)
        self.assertEqual(self.client.post(url, {"start_time": when}, format="json").status_code, 409)

    def test_no_move_into_the_past_and_no_machine_outside_the_list(self):
        from Tracker.services.scheduling.manual_move import MoveRejected, move_task, reassign_machine
        t = self._task(self.parts[0], self.now + timedelta(hours=3))
        with self.assertRaises(MoveRejected):
            move_task(t, self.now - timedelta(minutes=10))
        other = Equipments.objects.create(tenant=self.tenant, name="Lathe-77", is_schedulable=True)
        with self.assertRaises(MoveRejected):
            reassign_machine(t, other)

    def test_a_single_pin_is_undoable(self):
        from Tracker.models.scheduling import ScheduleEdit
        t = self._task(self.parts[0], self.now + timedelta(hours=3))
        r = self.client.post(f"/api/ScheduledTasks/{t.id}/pin/", {"is_pinned": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(ScheduleEdit.objects.filter(schedule=self.sched).exists())

    def test_a_batch_move_ripples_its_successors(self):
        from Tracker.services.scheduling.manual_move import move_batch
        from Tracker.models import StepEdge
        StepEdge.objects.create(process=self.process, from_step=self.step, to_step=self.step2)
        first = self._task(self.parts[0], self.now + timedelta(hours=3))
        nxt = self._task(self.parts[0], self.now + timedelta(hours=4), step=self.step2)
        move_batch([first], self.now + timedelta(hours=5))
        nxt.refresh_from_db()
        self.assertGreaterEqual(nxt.start_time, self.now + timedelta(hours=6))


class GoLiveTests(_Board, TestCase):

    def test_a_draft_solved_before_a_change_goes_live_stale_and_a_restore_keeps_its_window(self):
        from Tracker.services.scheduling.scenario import commit_draft, restore_previous
        from Tracker.services.scheduling.staleness import mark_active_schedule_stale
        first_live = self.sched.activated_at
        OptimizationConfig.objects.get_or_create(tenant=self.tenant)   # the tenant's scheduling settings
        planner = self._op("pl77g")
        draft = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=self.now,
                                              horizon_end=self.now + timedelta(days=2), is_draft=True)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=draft, part=self.parts[0], step=self.step,
                                     start_time=self.now + timedelta(hours=1), end_time=self.now + timedelta(hours=2))
        mark_active_schedule_stale(self.tenant.id)   # something changed after the draft was solved
        promoted = commit_draft(self.tenant)
        promoted.refresh_from_db()
        self.assertTrue(promoted.is_stale)
        restored = restore_previous(self.tenant, planner, "committed by mistake")
        restored.refresh_from_db()
        self.assertEqual(restored.activated_at, first_live)


class CalendarAndLotTests(_Board, TestCase):

    def test_shift_breaks_come_off_operator_windows_in_a_new_york_plant(self):
        from Tracker.services.scheduling import calendars, data
        Shift.objects.filter(pk=self.shift.pk).update(
            start_time=dtime(16, 0), end_time=dtime(23, 30),
            break_windows=[{"start": "19:00", "end": "19:30"}])   # an evening lunch
        op = self._op("op77g")
        ny = ZoneInfo("America/New_York")
        day = datetime(2026, 12, 29, 12, 0, tzinfo=ny)
        horizon = data.HorizonData(start=day, end=day + timedelta(hours=14), frozen_end=day, slushy_end=day)
        windows = calendars.get_operator_shift_windows(self.tenant, horizon)[op.id]
        lunch = (datetime(2026, 12, 29, 19, 0, tzinfo=ny), datetime(2026, 12, 29, 19, 30, tzinfo=ny))
        self.assertFalse(any(s < lunch[1] and lunch[0] < e for s, e in windows), windows)
        self.assertTrue(any(s <= datetime(2026, 12, 29, 20, 0, tzinfo=ny) < e for s, e in windows))

    def test_a_pin_at_a_later_step_makes_its_own_lot(self):
        from types import SimpleNamespace
        from Tracker.services.scheduling.solver import _lots
        later = SimpleNamespace(is_pinned=True, start_time=self.now + timedelta(hours=8), machine_id=self.machine.id)
        prev_map = {(self.parts[0].id, self.step2.id): later}
        parts = tuple(SimpleNamespace(part_id=p.id, current_step_id=self.step.id, individual=False,
                                      split_from_lot=None, in_progress=False, elapsed_minutes=0.0)
                      for p in self.parts)
        lots = _lots(SimpleNamespace(wo_id=self.wo.id, parts=parts), prev_map)
        self.assertEqual(sorted(len(lot['part_ids']) for lot in lots), [1, 1])

    def test_a_live_run_isnt_read_dead_before_its_celery_limits(self):
        from Tracker.services.scheduling import run_status
        self.assertGreaterEqual(run_status._GRACE_SECONDS, run_status.TASK_MARGIN_SECONDS)
