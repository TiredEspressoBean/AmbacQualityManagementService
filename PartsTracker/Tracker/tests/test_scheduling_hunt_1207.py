"""Scheduling/planning hunt 2026-12-07: each test reproduces one confirmed finding.

Batch 1 — the solve fails, or the schedule, promise or release is wrong.
"""
from datetime import date, datetime, time as dtime, timedelta

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    BOM, BOMLine, Companies, Equipments, Material, MaterialLot, OutsideProcessShipment,
    Parts, PartsStatus, PartTypes, PlantCalendarException, Processes, ProcessStep,
    ScheduledTask, ScheduleResult, StepEquipmentAffinity, StepExecution, Steps, StepTiming,
    Tenant, WorkOrder, WorkOrderStatus,
)
from Tracker.models.scheduling import SolverStatus
from Tracker.services.scheduling.solver import solve_schedule
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_planning_rccp import _RccpFixture

_SOLVED = (SolverStatus.OPTIMAL, SolverStatus.FEASIBLE)


class _ShopFixture(TenantContextMixin):
    """Two in-house steps on one machine, 60 then 30 min a piece."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Hunt", slug="hunt-1207", tier="PRO")
        self.set_tenant_context(self.tenant)
        from django.contrib.auth import get_user_model
        self.user = get_user_model().objects.create_user(
            username="hunt", email="hunt@c.test", password="x", tenant=self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Injector")
        self.process = Processes.objects.create(tenant=self.tenant, name="P", part_type=self.pt)
        self.machine = Equipments.objects.create(
            tenant=self.tenant, name="CNC-1", is_schedulable=True)
        self.step1 = self._step("Turn", 1, 60)
        self.step2 = self._step("Mill", 2, 30)

    def _step(self, name, order, cycle, machine=None, **kw):
        s = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name=name,
                                 step_type="TASK", **kw)
        ProcessStep.objects.create(process=self.process, step=s, order=order)
        if cycle is not None:
            StepTiming.objects.create(tenant=self.tenant, step=s, cycle_time_minutes=cycle)
            StepEquipmentAffinity.objects.create(
                tenant=self.tenant, step=s, equipment=machine or self.machine,
                affinity=StepEquipmentAffinity.Affinity.PREFERRED)
        return s

    def _wo(self, erp, n_parts, step=None, **kw):
        wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id=erp, workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=n_parts, process=self.process, **kw)
        parts = [Parts.objects.create(tenant=self.tenant, ERP_id=f"{erp}-P{i}",
                                      part_type=self.pt, work_order=wo,
                                      step=step or self.step1)
                 for i in range(n_parts)]
        return wo, parts


class MaterialReceiptPastTheModelTests(_ShopFixture, TestCase):
    """#1: a receipt promised past 3 × the horizon gave an op an earliest start no start
    variable can reach, and the whole tenant's solve came back INFEASIBLE."""

    def test_a_receipt_far_past_the_horizon_does_not_sink_the_solve(self):
        comp = Material.objects.create(tenant=self.tenant, name="Oring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=comp, quantity=2,
                               source="BUY", consumed_at_step=self.step2, line_number=1)
        MaterialLot.objects.create(
            tenant=self.tenant, lot_number="L-FAR", material=comp,
            received_date=timezone.now().date(), received_by=self.user, quantity=10,
            quantity_remaining=10, unit_of_measure="EA", status="RECEIVED",
            promised_date=(timezone.now() + timedelta(days=400)).date())
        self._wo("WO-FAR", 1)
        self._wo("WO-OTHER", 1)   # the rest of the shop still gets a plan
        result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, _SOLVED, result.infeasible_reason)
        self.assertTrue(ScheduledTask.objects.filter(
            schedule=result, part__work_order__ERP_id="WO-OTHER").exists())


class OutsideProcessReturnPerStepTests(_ShopFixture, TestCase):
    """#2: a part at a vendor pinned EVERY outside step on its route to that one return,
    so OSP → machine → OSP was INFEASIBLE."""

    def test_only_the_outside_step_it_is_out_for_is_pinned(self):
        vendor = Companies.objects.create(tenant=self.tenant, name="Plater", description="")
        plate = self._step("Plate", 3, None, is_outside_process=True,
                           outside_process_lead_days=2, outside_supplier=vendor)
        # Route: Plate (at vendor now) → Mill → Passivate (a second trip out).
        passivate = self._step("Passivate", 4, None, is_outside_process=True,
                               outside_process_lead_days=2, outside_supplier=vendor)
        ProcessStep.objects.filter(process=self.process).delete()
        for i, s in enumerate((plate, self.step2, passivate), start=1):
            ProcessStep.objects.create(process=self.process, step=s, order=i)
        wo, parts = self._wo("WO-OSP", 1, step=plate)
        part = parts[0]
        part.part_status = PartsStatus.AT_OUTSIDE_PROCESS
        part.save(update_fields=["part_status"])
        sh = OutsideProcessShipment.objects.create(
            tenant=self.tenant, shipment_number="OSP-1", supplier=vendor, step=plate,
            work_order=wo, status="SENT")
        StepExecution.objects.create(tenant=self.tenant, part=part, step=plate,
                                     outside_process_shipment=sh)

        result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, _SOLVED, result.infeasible_reason)
        by_step = {t.step_id: t for t in ScheduledTask.objects.filter(schedule=result)}
        self.assertGreaterEqual(by_step[passivate.id].start_time, by_step[self.step2.id].end_time)


class RunningFurnaceLoadTests(_ShopFixture, TestCase):
    """#3: a running op was held for per-piece cycle × count, ignoring the machine it is
    on — a running CYCLE furnace load of 10 was held for ten cycles, not one."""

    def test_a_running_furnace_load_is_held_for_one_cycle(self):
        oven = Equipments.objects.create(
            tenant=self.tenant, name="Oven", is_schedulable=True, batch_capacity=10,
            batch_mode=Equipments.BatchMode.CYCLE)
        cure = self._step("Cure", 3, 120, machine=oven)
        ProcessStep.objects.filter(process=self.process).exclude(step=cure).delete()
        wo, parts = self._wo("WO-CURE", 10, step=cure)
        now = timezone.now()
        prev = ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=2),
            is_active=True, is_stale=False)
        for p in parts:
            p.part_status = PartsStatus.IN_PROGRESS
            p.save(update_fields=["part_status"])
            ScheduledTask.objects.create(
                tenant=self.tenant, schedule=prev, part=p, step=cure, machine=oven,
                start_time=now - timedelta(minutes=60), end_time=now + timedelta(minutes=60))
            se = StepExecution.objects.create(tenant=self.tenant, part=p, step=cure,
                                              status="IN_PROGRESS")
            StepExecution.objects.filter(pk=se.pk).update(
                entered_at=now - timedelta(minutes=60), started_at=now - timedelta(minutes=60))

        result = solve_schedule(self.tenant, time_limit_seconds=15)
        self.assertIn(result.solver_status, _SOLVED, result.infeasible_reason)
        t = ScheduledTask.objects.filter(schedule=result, step=cure).first()
        minutes = (t.end_time - t.start_time).total_seconds() / 60
        self.assertLessEqual(minutes, 61, "one 120-min load, 60 min of it left")


class YearlyClosureAcrossNewYearTests(TenantContextMixin, TestCase):
    """#4: a YEARLY Dec 24 – Jan 2 shutdown was missed for a horizon starting in January:
    occurrences were generated from the horizon's own year only."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Cal", slug="hunt-cal", tier="PRO")
        self.set_tenant_context(self.tenant)

    def test_the_shutdown_that_began_last_december_still_closes_january(self):
        from Tracker.services.scheduling import calendars
        from Tracker.services.scheduling.data import HorizonData
        tz = timezone.get_current_timezone()
        PlantCalendarException.objects.create(
            tenant=self.tenant, name="Shutdown", recurrence="YEARLY", is_active=True,
            start_time=datetime(2025, 12, 24, tzinfo=tz), end_time=datetime(2026, 1, 2, tzinfo=tz))
        start = datetime(2027, 1, 1, tzinfo=tz)
        hz = HorizonData(start=start, end=start + timedelta(days=30),
                         frozen_end=start, slushy_end=start)
        closures = calendars.get_calendar_closures(self.tenant, hz)
        self.assertTrue(closures, "Jan 1–2 is inside the shutdown")
        self.assertEqual(closures[0][0], start)
        self.assertEqual(closures[0][1], datetime(2027, 1, 2, tzinfo=tz))


class PoolOrderWithoutPartsTests(_RccpFixture, TestCase):
    """#5: a pool order with no parts (CSV import, bare form) counted 0 h, so it always
    "fit within the workload norms"."""

    def test_a_partless_pool_order_carries_its_whole_route(self):
        from Tracker.services.planning import rccp
        from Tracker.services.planning.workload_control import LABOR, work_content
        wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-POOL", workorder_status=WorkOrderStatus.PENDING,
            quantity=5, process=self.process)
        hours = work_content(rccp._load_reference(self.tenant), wo, {})
        self.assertAlmostEqual(hours.get(LABOR, 0.0), 5.0, places=1)   # 5 units × 1 h

    def test_made_and_unmade_units_count_once(self):
        from Tracker.services.planning import rccp
        from Tracker.services.planning.workload_control import LABOR, work_content
        wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-POOL2", workorder_status=WorkOrderStatus.PENDING,
            quantity=5, process=self.process)
        Parts.objects.create(tenant=self.tenant, ERP_id="WO-POOL2-0", part_type=self.pt,
                             work_order=wo, step=self.step)
        Parts.objects.create(tenant=self.tenant, ERP_id="WO-POOL2-1", part_type=self.pt,
                             work_order=wo, step=None)
        hours = work_content(rccp._load_reference(self.tenant), wo, {})
        self.assertAlmostEqual(hours.get(LABOR, 0.0), 5.0, places=1)


class CommitFailedDraftTests(TenantContextMixin, TestCase):
    """#6: committing a draft that found no plan blanked the live board."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Draft", slug="hunt-draft", tier="PRO")
        self.set_tenant_context(self.tenant)

    def test_a_draft_with_no_plan_is_refused(self):
        from Tracker.services.scheduling.scenario import commit_draft
        now = timezone.now()
        live = ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=2),
            is_active=True)
        ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=2),
            is_draft=True, solver_status=SolverStatus.INFEASIBLE,
            infeasible_reason="CNC-1 is down for the whole horizon")
        with self.assertRaises(ValueError):
            commit_draft(self.tenant)
        live.refresh_from_db()
        self.assertTrue(live.is_active)


class OverdueOrderLoadTests(_RccpFixture, TestCase):
    """#7/#8: an order already past its completion date was smeared over all 24 months
    (or, with a past start too, loaded nowhere), and its material dropped out."""

    def _series(self):
        out = rccp_build(self.tenant)
        return [b["load_hours"] for b in out["labor"]["series"]], out

    def test_an_overdue_order_is_owed_now(self):
        today = timezone.now().date()
        self._wo(24, due=today - timedelta(days=30), erp="WO-LATE")
        series, _ = self._series()
        self.assertAlmostEqual(series[0], 24.0, places=1)

    def test_an_overdue_order_with_a_past_start_is_owed_now(self):
        today = timezone.now().date()
        self._wo(24, due=today - timedelta(days=30), start=today - timedelta(days=60),
                 erp="WO-LATE2")
        series, _ = self._series()
        self.assertAlmostEqual(series[0], 24.0, places=1)

    def test_a_past_start_keeps_the_orders_material(self):
        from decimal import Decimal
        oring = Material.objects.create(tenant=self.tenant, name="O-Ring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=oring,
                               quantity=Decimal(2), source="BUY", line_number=1)
        today = timezone.now().date()
        # 45 days back: before the current month's bucket whatever today's date is.
        self._wo(3, due=today + timedelta(days=40), start=today - timedelta(days=45),
                 erp="WO-STARTED")
        _, out = self._series()
        mats = {m["name"]: m["series"] for m in out["materials"]}
        self.assertAlmostEqual(sum(b["demand"] for b in mats["O-Ring"]), 6.0)


def rccp_build(tenant):
    from Tracker.services.planning import rccp
    return rccp.build_capacity_load(tenant, months=24)


class LightsOutCalibrationTests(_ShopFixture, TestCase):
    """#9 (and #19): calibration lapsing inside the horizon closed an ATTENDED machine's
    windows but never a lights-out one's — and an attended machine whose every window
    fell after the lapse read as always available."""

    def _cal(self, eq, due):
        from Tracker.models import CalibrationRecord
        CalibrationRecord.objects.create(
            tenant=self.tenant, equipment=eq, calibration_date=timezone.now().date(),
            due_date=due, result=CalibrationRecord.CalibrationResult.PASS)

    def _blocked_from(self, eq_kw, due):
        from Tracker.services.scheduling.shop import Shop
        eq = Equipments.objects.create(tenant=self.tenant, name=f"G-{eq_kw}",
                                       is_schedulable=True,
                                       _requires_calibration_override=True, **eq_kw)
        self._cal(eq, due)
        shop = Shop(self.tenant)
        return shop, shop.machine_gaps(eq.id)

    def test_a_lights_out_machine_stops_at_its_calibration_lapse(self):
        due = (timezone.now() + timedelta(days=3)).date()
        shop, gaps = self._blocked_from({"runs_unattended": True}, due)
        self.assertTrue(gaps and gaps[-1][1] == shop.H, "blocked to the horizon end")
        self.assertLess(gaps[-1][0], shop.H - 24 * 60 * 20)

    def test_an_attended_machine_whose_windows_all_fall_after_the_lapse_is_blocked(self):
        from Tracker.models import Shift
        # Calibration good through today; the machine's only shift is three days out.
        # Truncating at the lapse leaves no window at all.
        today = timezone.now().date()
        Shift.objects.create(tenant=self.tenant, name="One day", code="W",
                             start_time=dtime(8, 0), end_time=dtime(16, 0),
                             days_of_week=str((today + timedelta(days=3)).weekday()),
                             is_active=True)
        shop, gaps = self._blocked_from({"runs_unattended": False}, today)
        covered = sum(e - s for s, e in gaps)
        self.assertGreater(covered, shop.H - 24 * 60 * 2)
