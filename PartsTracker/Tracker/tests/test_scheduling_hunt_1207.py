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
        minutes = (t.end_time - result.horizon_start).total_seconds() / 60   # from now: it starts at its actual start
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


# --- Batch 2: the plant's clock ---------------------------------------------------
#
# Dates were made aware with `timezone.make_aware(datetime.combine(d, ...))`, which uses
# the server zone (TIME_ZONE='UTC'), not the plant's. For a plant behind UTC every such
# "midnight" landed at 19:00 or 20:00 the evening before.

from zoneinfo import ZoneInfo  # noqa: E402

NY = ZoneInfo("America/New_York")


class _NewYorkTenant(TenantContextMixin):
    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="NY", slug="hunt-ny", tier="PRO",
                                            default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)


class PlantClockBucketTests(_NewYorkTenant, TestCase):
    """#10: a date on the 1st landed in the previous month's bucket (UTC midnight is
    the evening before in New York)."""

    def test_the_first_of_the_month_is_in_that_months_bucket(self):
        from Tracker.services.planning import rccp
        buckets = rccp._month_buckets(self.tenant, timezone.now(), 3)
        first_of_next = buckets[1].start.date()
        self.assertEqual(rccp._bucket_index(buckets, first_of_next), 1)

    def test_a_date_is_made_aware_at_plant_midnight(self):
        """#11: the CTP window for a due date ended at UTC midnight. The conversion's
        home is clock.plant_midnight now (batch 61: rccp's local copy moved onto it)."""
        from Tracker.services.core.clock import plant_midnight
        self.assertEqual(plant_midnight(date(2027, 3, 10), tz=NY),
                         datetime(2027, 3, 10, tzinfo=NY))


class PlantClockSolverTermTests(TestCase):
    """#12: a due date ended, and a release began, at UTC midnight."""

    def test_due_and_release_are_plant_days(self):
        from Tracker.services.scheduling.solver_terms import _due_minutes, _release_minutes
        start = datetime(2027, 3, 1, 8, 0, tzinfo=NY)
        H = 30 * 24 * 60
        self.assertEqual(_release_minutes(date(2027, 3, 2), start, H, NY), 16 * 60)
        # Due end of day: 23:59:59.999 on the 1st, plant time.
        self.assertEqual(_due_minutes(date(2027, 3, 1), start, H, NY), 16 * 60 - 1)


class PlantClockDataTests(_NewYorkTenant, TestCase):

    def test_calibration_lapses_at_plant_midnight(self):
        """#13: calibration good through its due date lapsed at 19:00 that day."""
        from Tracker.models import CalibrationRecord
        from Tracker.services.scheduling import data
        eq = Equipments.objects.create(tenant=self.tenant, name="Gauge",
                                       _requires_calibration_override=True)
        hz = data.get_schedule_horizon(self.tenant)
        due = (hz.start + timedelta(days=5)).astimezone(NY).date()
        CalibrationRecord.objects.create(
            tenant=self.tenant, equipment=eq, calibration_date=due - timedelta(days=30),
            due_date=due, result=CalibrationRecord.CalibrationResult.PASS)
        lapse = data.get_calibration_lapses(self.tenant, hz)[eq.id]
        self.assertEqual(lapse, datetime.combine(due + timedelta(days=1), dtime.min, tzinfo=NY))

    def test_a_deviation_ends_at_plant_midnight(self):
        """#14: a deviation good through a date stopped at 19:00 that day."""
        from types import SimpleNamespace
        from Tracker.services.scheduling import data
        pt = PartTypes.objects.create(tenant=self.tenant, name="X")
        proc = Processes.objects.create(tenant=self.tenant, name="Dev", part_type=pt,
                                        is_temporary=True, temporary_until=date(2027, 3, 10))
        ends = data.get_deviation_ends(self.tenant, [SimpleNamespace(wo_id="w", process_id=proc.id)])
        self.assertEqual(ends["w"], datetime(2027, 3, 11, tzinfo=NY))

    def test_an_evening_solve_still_counts_todays_receipt(self):
        """#16: at 20:00 in New York the UTC date is already tomorrow, so a receipt due
        today read as past — the op was flagged short instead of gated on it."""
        from Tracker.services.scheduling import data
        from Tracker.services.scheduling.data import HorizonData
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create_user(
            username="ny", email="ny@c.test", password="x", tenant=self.tenant)
        pt = PartTypes.objects.create(tenant=self.tenant, name="Asm")
        proc = Processes.objects.create(tenant=self.tenant, name="P", part_type=pt)
        step = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Fit", step_type="TASK")
        ProcessStep.objects.create(process=proc, step=step, order=1)
        comp = Material.objects.create(tenant=self.tenant, name="Seal")
        bom = BOM.objects.create(tenant=self.tenant, part_type=pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=comp, quantity=1,
                               source="BUY", consumed_at_step=step, line_number=1)
        # In UTC, as get_schedule_horizon builds it from timezone.now().
        evening = datetime(2027, 3, 10, 20, 0, tzinfo=NY).astimezone(ZoneInfo("UTC"))
        MaterialLot.objects.create(
            tenant=self.tenant, lot_number="L-TODAY", material=comp,
            received_date=date(2027, 3, 1), received_by=user, quantity=5,
            quantity_remaining=5, unit_of_measure="EA", status="RECEIVED",
            promised_date=date(2027, 3, 10))
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-NY", quantity=2,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS, process=proc)
        hz = HorizonData(start=evening, end=evening + timedelta(days=30),
                         frozen_end=evening, slushy_end=evening)
        release, short, _ = data.get_material_gates(self.tenant, hz)
        self.assertNotIn((wo.id, step.id), short)
        self.assertEqual(release.get((wo.id, step.id)), 0)


# --- Batch 3: edge cases and diagnostics ------------------------------------------

def _shift(start, end, days=""):
    from types import SimpleNamespace
    return SimpleNamespace(days_of_week=days, start_time=start, end_time=end)


class OvernightShiftTests(TestCase):

    def test_a_night_shift_already_running_at_the_start_is_emitted(self):
        """#17: a solve at 02:00 gave the night crew nothing until 22:00 — the day loop
        began on the start's own day, so last night's shift was never expanded."""
        from Tracker.services.scheduling.calendars import _expand_shifts
        start = datetime(2027, 3, 10, 2, 0, tzinfo=NY)
        wins = _expand_shifts([_shift(dtime(22, 0), dtime(6, 0))], start,
                              start + timedelta(days=1), NY)
        self.assertEqual(wins[0], (start, datetime(2027, 3, 10, 6, 0, tzinfo=NY)))

    def test_a_one_off_overnight_overtime_runs_its_whole_night(self):
        """#18: ONCE overtime was clipped at 23:59 on its last date — an overnight run
        lasted 2 h, not 8."""
        from types import SimpleNamespace
        from Tracker.services.scheduling.calendars import _overtime_intervals
        from Tracker.services.scheduling.data import HorizonData
        d = date(2027, 3, 13)
        o = SimpleNamespace(recurrence="ONCE", start_date=d, end_date=d, days_of_week="")
        hs = datetime(2027, 3, 12, tzinfo=NY)
        hz = HorizonData(start=hs, end=hs + timedelta(days=5), frozen_end=hs, slushy_end=hs)
        wins = _overtime_intervals(o, _shift(dtime(22, 0), dtime(6, 0)), hz, NY)
        self.assertEqual(wins, [(datetime(2027, 3, 13, 22, 0, tzinfo=NY),
                                 datetime(2027, 3, 14, 6, 0, tzinfo=NY))])


class SuspendedCrewTests(_ShopFixture, TestCase):
    """#20: a suspended member still counted as crew (shift windows had no membership
    gate; the dispatchable-operator list has one)."""

    def test_a_suspended_member_has_no_shift_windows(self):
        from Tracker.models import Shift, TenantMembership
        from Tracker.services.scheduling import calendars, data
        shift = Shift.objects.create(tenant=self.tenant, name="Day", code="D",
                                     start_time=dtime(0, 0), end_time=dtime(23, 59),
                                     days_of_week="", is_active=True)
        self.user.default_shift = shift
        self.user.save(update_fields=["default_shift"])
        TenantMembership.objects.update_or_create(
            tenant=self.tenant, user=self.user, defaults={"status": "SUSPENDED"})
        hz = data.get_schedule_horizon(self.tenant)
        self.assertNotIn(self.user.id, calendars.get_operator_shift_windows(self.tenant, hz))


class SupersededGaugeTests(_ShopFixture, TestCase):
    """#21: a superseded measurement version still reserved its old gauge."""

    def test_only_the_current_measurement_reserves_its_gauge(self):
        from Tracker.models import MeasurementDefinition
        from Tracker.services.scheduling import data
        gauge = Equipments.objects.create(tenant=self.tenant, name="CMM", is_schedulable=True)
        md = MeasurementDefinition.objects.create(
            tenant=self.tenant, step=self.step1, label="Bore", type="PASS_FAIL",
            default_equipment=gauge)
        MeasurementDefinition.objects.filter(pk=md.pk).update(is_current_version=False)
        self.assertNotIn(self.step1.id, data.get_step_secondary_resources(self.tenant))


class AutoResolveInFlightTests(TenantContextMixin, TestCase):
    """#22: auto-resolve queued a duplicate solve every tick during a long solve, and
    re-solved a failing plan every tick."""

    def setUp(self):
        super().setUp()
        from Tracker.models import OptimizationConfig
        from Tracker.models.scheduling import AutoResolveMode
        self.tenant = Tenant.objects.create(name="AR", slug="hunt-ar", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.cfg = OptimizationConfig.objects.create(
            tenant=self.tenant, auto_resolve=AutoResolveMode.LIVE,
            auto_resolve_min_interval_minutes=15)
        now = timezone.now()
        live = ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=30),
            is_active=True, is_stale=True)
        ScheduleResult.objects.filter(pk=live.pk).update(created_at=now - timedelta(hours=2))

    def _due(self):
        from Tracker.services.scheduling.auto_resolve import due_auto_resolve_tenant_ids
        return self.tenant.id in due_auto_resolve_tenant_ids()

    def test_stale_and_idle_is_due(self):
        self.assertTrue(self._due())

    def test_no_second_solve_while_one_is_running(self):
        from Tracker.services.scheduling.run_status import mark_started
        mark_started(self.cfg, "task-1", "solve")
        self.assertFalse(self._due())

    def test_a_solve_that_just_failed_is_not_retried_at_once(self):
        now = timezone.now()
        failed = ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=30),
            is_active=False, solver_status=SolverStatus.INFEASIBLE)
        ScheduleResult.objects.filter(pk=failed.pk).update(created_at=now - timedelta(minutes=20))
        self.assertFalse(self._due())


class _BoardFixture(_ShopFixture):
    """A live schedule with one unit's tasks on it."""

    def _schedule(self):
        now = timezone.now().replace(microsecond=0)
        self.now = now
        # The only live one, as a solve leaves it (one active schedule per tenant).
        ScheduleResult.objects.filter(tenant=self.tenant, is_active=True).update(is_active=False)
        return ScheduleResult.objects.create(
            tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=30),
            is_active=True)

    def _task(self, sched, part, step, start_h, end_h, machine=None):
        return ScheduledTask.objects.create(
            tenant=self.tenant, schedule=sched, part=part, step=step,
            machine=machine if machine is not None else self.machine,
            start_time=self.now + timedelta(hours=start_h),
            end_time=self.now + timedelta(hours=end_h))


class UndoRecordsEveryEditTests(_BoardFixture, TestCase):
    """#23: only a single move was recorded, so Undo after a machine reassignment
    reversed an older move and left the reassignment."""

    def test_undo_reverses_the_reassignment_not_the_move_before_it(self):
        from Tracker.services.scheduling.edits import record_edit, undo_last
        from Tracker.services.scheduling.manual_move import reassign_machine
        from Tracker.models import StepEquipmentAffinity
        other = Equipments.objects.create(tenant=self.tenant, name="CNC-2", is_schedulable=True)
        # One of the step's machines: a reassignment outside its list is refused.
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.step1, equipment=other)
        sched = self._schedule()
        _wo, parts = self._wo("WO-U", 1)
        t = self._task(sched, parts[0], self.step1, 0, 1)
        record_edit(sched, [t], kind="move")           # an earlier move ...
        t.start_time = self.now + timedelta(hours=3)
        t.end_time = self.now + timedelta(hours=4)
        t.save(update_fields=["start_time", "end_time"])
        reassign_machine(t, other)                       # ... then a reassignment
        undo_last(sched)
        t.refresh_from_db()
        self.assertEqual(t.machine_id, self.machine.id)
        self.assertEqual(t.start_time, self.now + timedelta(hours=3), "the move stays")


class RippleThroughAMergeTests(_BoardFixture, TestCase):
    """#24: split → merge. Once the short branch pushed the merge step, the long branch
    couldn't push it again (`seen`), and the merge started before it ended."""

    def test_the_merge_step_waits_for_its_longest_branch(self):
        from Tracker.models import StepEdge
        from Tracker.services.scheduling.manual_move import ripple_forward
        a, b, c, d = (self._step(n, i, 30) for i, n in enumerate("ABCD", start=10))
        ProcessStep.objects.filter(process=self.process, step__in=[self.step1, self.step2]).delete()
        # Either branch may be walked first: try both edge orders.
        for first, second in ((b, c), (c, b)):
            StepEdge.objects.filter(process=self.process).delete()
            for f, to in ((a, first), (a, second), (first, d), (second, d)):
                StepEdge.objects.create(process=self.process, from_step=f, to_step=to,
                                        edge_type="DEFAULT")
            sched = self._schedule()
            _wo, parts = self._wo(f"WO-R{first.name}", 1, step=a)
            ta = self._task(sched, parts[0], a, 2, 3)          # A moved 2 h later
            tb = self._task(sched, parts[0], b, 1, 5)          # long branch
            tc = self._task(sched, parts[0], c, 1, 2)          # short branch
            td = self._task(sched, parts[0], d, 2.5, 3.5)
            moved = {t.step_id: t for t in ripple_forward(ta, sched)}
            end_b = moved.get(b.id, tb).end_time
            end_c = moved.get(c.id, tc).end_time
            self.assertGreaterEqual(moved.get(d.id, td).start_time, max(end_b, end_c),
                                    f"{first.name} walked first")


class LotSiblingsAreNotAClashTests(_BoardFixture, TestCase):
    """#25/#26: one lot is one row per part at the same machine and time; those rows
    were reported as double-bookings and their lateness blamed on machine contention."""

    def _lot(self):
        sched = self._schedule()
        _wo, parts = self._wo("WO-LOT", 3, expected_completion=date(2000, 1, 1))
        return sched, [self._task(sched, p, self.step1, 1, 4) for p in parts]

    def test_a_lot_is_not_a_double_booking(self):
        from Tracker.services.scheduling.violations import find_machine_overlaps
        sched, _ = self._lot()
        self.assertEqual(find_machine_overlaps(sched), [])

    def test_a_late_lot_alone_on_its_machine_is_not_contention(self):
        from Tracker.services.scheduling.late_cause import attribute_late_causes
        sched, tasks = self._lot()
        # Machine-only: "Uncovered" would otherwise outrank the cause under test.
        ScheduledTask.objects.filter(schedule=sched).update(requires_operator=False)
        attribute_late_causes(sched)
        for t in tasks:
            t.refresh_from_db()
            self.assertNotIn("contention", t.late_cause)


class DiagnosticsArchivedPartTests(_BoardFixture, TestCase):
    """#28: an archived part counted as an open unit, so a fully planned order read as
    'Not placed by the last solve'."""

    def test_an_archived_part_is_not_an_open_unit(self):
        from Tracker.services.scheduling.diagnostics import diagnose_unscheduled
        sched = self._schedule()
        _wo, parts = self._wo("WO-ARCH", 2)
        Parts.objects.filter(pk=parts[1].pk).update(archived=True)
        self._task(sched, parts[0], self.step1, 0, 1)
        self._task(sched, parts[0], self.step2, 1, 2)
        out = diagnose_unscheduled(self.tenant)
        self.assertEqual([r["erp_id"] for r in out["work_orders"]], [])


class PlantDayOutsideSchedulingTests(_NewYorkTenant, TestCase):
    """The two server-zone dates the plant-clock lint found outside scheduling (user
    approved fixing both, 2026-12-07)."""

    def test_an_evening_override_is_reported_on_its_plant_day(self):
        """22:00 in New York on the 10th is 02:00 UTC on the 11th. Asked for the 10th,
        the report dropped it; asked for the 11th, it showed it."""
        from Tracker.models import StepExecution
        from Tracker.services.mes.lifecycle import training_override_rows
        pt = PartTypes.objects.create(tenant=self.tenant, name="X")
        step = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Fit", step_type="TASK")
        at = datetime(2027, 3, 10, 22, 0, tzinfo=NY)
        ex = StepExecution.objects.create(
            tenant=self.tenant, step=step,
            training_authorization={"override": {"at": at.astimezone(ZoneInfo("UTC")).isoformat(),
                                                 "reason": "short-handed"}})
        StepExecution.objects.filter(pk=ex.pk).update(entered_at=at)
        qs = StepExecution.objects.filter(tenant=self.tenant)
        self.assertEqual(len(training_override_rows(qs, since="2027-03-10", until="2027-03-10")), 1)
        self.assertEqual(training_override_rows(qs, since="2027-03-11", until="2027-03-11"), [])

    def test_a_lots_age_runs_from_the_plants_midnight(self):
        """Its age ran from UTC midnight of the received date: five hours too old in
        New York."""
        from django.contrib.auth import get_user_model
        from Tracker.services.core.clock import tenant_today
        from Tracker.services.qms.inspection_inbox import build_inbox_rows
        user = get_user_model().objects.create_user(
            username="rcv", email="rcv@c.test", password="x", tenant=self.tenant)
        received = tenant_today(self.tenant) - timedelta(days=2)
        MaterialLot.objects.create(
            tenant=self.tenant, lot_number="L-AGE", material=Material.objects.create(
                tenant=self.tenant, name="Bar"),
            received_date=received, received_by=user, quantity=5, quantity_remaining=5,
            unit_of_measure="EA", status="RECEIVED")
        row = [r for r in build_inbox_rows() if r["type"] == "receiving"][0]
        expected = (timezone.now() - datetime.combine(received, dtime.min, tzinfo=NY)
                    ).total_seconds() / 3600
        self.assertAlmostEqual(row["age_hours"], expected, delta=0.1)


# --- Batch 4: the re-hunt of the fixed slice ---------------------------------------

class DeletedMachineTests(_ShopFixture, TestCase):

    def test_a_deleted_machine_is_not_eligible(self):
        """#B4-1: the affinity's own archive flag was checked, not the machine's, so a
        deleted machine stayed eligible — and, absent from the attended-only list, ran
        lights-out around the clock."""
        from Tracker.services.scheduling import data
        Equipments.objects.filter(pk=self.machine.pk).update(archived=True)
        eligible = {a.equipment_id for affs in data.get_step_equipment_affinities(self.tenant).values()
                    for a in affs}
        self.assertNotIn(self.machine.id, eligible)


class DeletedMachineCapacityTests(_RccpFixture, TestCase):

    def test_a_deleted_machine_is_no_capacity(self):
        """#B4-2: a work centre's deleted machine still counted as machine hours."""
        from Tracker.services.planning import rccp
        gone = Equipments.objects.create(tenant=self.tenant, name="M-gone", is_schedulable=True,
                                         runs_unattended=False)
        self.wc.equipment.add(gone)
        Equipments.objects.filter(pk=gone.pk).update(archived=True)
        self.assertEqual(rccp._load_reference(self.tenant).wc_machine_hours[self.wc.id], (0, 1))


class DeletedShiftTests(_ShopFixture, TestCase):

    def test_overtime_on_a_deleted_shift_opens_nothing(self):
        """#B4-3: overtime on a deleted shift still opened machines, crew and hours."""
        from Tracker.models import OvertimeWindow, Shift
        from Tracker.services.scheduling import calendars, data
        night = Shift.objects.create(tenant=self.tenant, name="Night", code="N",
                                     start_time=dtime(22, 0), end_time=dtime(6, 0),
                                     days_of_week="", is_active=True)
        OvertimeWindow.objects.create(tenant=self.tenant, shift=night, recurrence="WEEKLY",
                                      days_of_week="0,1,2,3,4,5,6")
        Shift.objects.filter(pk=night.pk).update(archived=True)
        hz = data.get_schedule_horizon(self.tenant)
        self.assertEqual(calendars.get_overtime_windows(self.tenant, hz), {})

    def test_a_machines_deleted_operating_shift_is_not_its_calendar(self):
        """#B4-3 (data.py side): a machine's own calendar read its operating shifts by
        is_active only — a deleted one still set when it could run."""
        from Tracker.models import Shift
        from Tracker.services.scheduling import data
        day = Shift.objects.create(tenant=self.tenant, name="Day", code="D",
                                   start_time=dtime(8, 0), end_time=dtime(16, 0),
                                   days_of_week="", is_active=True)
        night = Shift.objects.create(tenant=self.tenant, name="Night", code="N",
                                     start_time=dtime(22, 0), end_time=dtime(23, 0),
                                     days_of_week="", is_active=True)
        self.machine.operating_shifts.add(night)
        Shift.objects.filter(pk=night.pk).update(archived=True)
        hz = data.get_schedule_horizon(self.tenant)
        tz = data.plant_tz(self.tenant)
        starts = {timezone.localtime(w.start, tz).time()
                  for w in data.get_machine_availability(self.tenant, hz)[self.machine.id]
                  if w.start > hz.start}
        self.assertEqual(starts, {day.start_time})


class FarDueOrderTests(_RccpFixture, TestCase):

    def test_an_order_due_past_the_view_is_back_scheduled_not_smeared_from_today(self):
        """#B4-4: unstarted, no start date, due beyond the view: it was spread from now
        to the view's end and listed as starting today."""
        from Tracker.services.planning import rccp
        today = timezone.now().date()
        self._wo(20, due=today + timedelta(days=500), erp="WO-FAR")
        out = rccp.build_capacity_load(self.tenant, months=12)
        self.assertEqual([b["load_hours"] for b in out["labor"]["series"]], [0.0] * 12)
        row = next(r for r in out["planned_releases"] if r["erp_id"] == "WO-FAR")
        self.assertGreater(row["planned_start"], today + timedelta(days=365))

    def test_a_start_date_with_no_due_date_loads_from_the_start(self):
        """#B4-5: a planner-set start and no due date put hi before lo; the spread
        swapped them and loaded the months before the start."""
        from Tracker.services.planning import rccp
        today = timezone.now().date()
        self._wo(20, due=None, start=today + timedelta(days=70), erp="WO-LATER")
        series = [b["load_hours"] for b in
                  rccp.build_capacity_load(self.tenant, months=12)["labor"]["series"]]
        self.assertEqual(series[:2], [0.0, 0.0], series)
        self.assertAlmostEqual(sum(series), 20.0, places=1)


class ReceivedLotIsNotIncomingTests(_ShopFixture, TestCase):

    def test_a_lot_already_received_is_not_also_a_future_receipt(self):
        """#B4-6: an accepted lot keeps its promised date, so it counted as on hand AND
        as a delivery still to come — the op was gated on a delivery that had already
        happened, and the real shortage hidden."""
        from Tracker.services.scheduling import data
        comp = Material.objects.create(tenant=self.tenant, name="Oring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=comp, quantity=2,
                               source="BUY", consumed_at_step=self.step2, line_number=1)
        MaterialLot.objects.create(
            tenant=self.tenant, lot_number="L-EARLY", material=comp,
            received_date=timezone.now().date(), received_by=self.user, quantity=3,
            quantity_remaining=3, unit_of_measure="EA", status="ACCEPTED",
            promised_date=(timezone.now() + timedelta(days=5)).date())
        wo, _ = self._wo("WO-EARLY", 3)                    # needs 6, has 3
        release, short, detail = data.get_material_gates(self.tenant, data.get_schedule_horizon(self.tenant))
        self.assertNotIn((wo.id, self.step2.id), release, detail)
        self.assertIn((wo.id, self.step2.id), short)


class UnrunnableUntilPlantDayTests(_NewYorkTenant, TestCase):

    def test_down_until_names_the_plants_day(self):
        """#B4-7: 'down until <date>' was the UTC date."""
        from Tracker.models import DowntimeEvent
        from Tracker.services.scheduling import data
        pt = PartTypes.objects.create(tenant=self.tenant, name="X")
        step = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Turn", step_type="TASK")
        m = Equipments.objects.create(tenant=self.tenant, name="CNC-NY", is_schedulable=True)
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=step, equipment=m,
                                             affinity=StepEquipmentAffinity.Affinity.PREFERRED)
        hz = data.get_schedule_horizon(self.tenant)
        # 02:00 UTC: the evening before in New York.
        end = datetime.combine((hz.end + timedelta(days=3)).date(), dtime(2, 0),
                               tzinfo=ZoneInfo("UTC"))
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create_user(
            username="ny-maint", email="nym@c.test", password="x", tenant=self.tenant)
        DowntimeEvent.objects.create(tenant=self.tenant, equipment=m, category="PLANNED",
                                     reason="rebuild", start_time=hz.start - timedelta(hours=1),
                                     end_time=end, reported_by=user)
        _kind, why = data.get_unrunnable_steps(self.tenant, hz)[step.id]
        self.assertIn(f"until {end.astimezone(NY):%b %d}", why)


class YearlyClosureFirstOccurrenceTests(TenantContextMixin, TestCase):

    def test_a_yearly_closure_does_not_start_before_its_first_date(self):
        """#B4-8 (regression from #4): starting a year early also produced the closure's
        occurrence BEFORE the first one it was entered with."""
        from Tracker.services.scheduling import calendars
        from Tracker.services.scheduling.data import HorizonData
        self.tenant = Tenant.objects.create(name="Cal2", slug="hunt-cal2", tier="PRO")
        self.set_tenant_context(self.tenant)
        tz = timezone.get_current_timezone()
        PlantCalendarException.objects.create(
            tenant=self.tenant, name="New shutdown", recurrence="YEARLY", is_active=True,
            start_time=datetime(2027, 12, 24, tzinfo=tz), end_time=datetime(2028, 1, 2, tzinfo=tz))
        start = datetime(2027, 1, 1, tzinfo=tz)
        hz = HorizonData(start=start, end=start + timedelta(days=30),
                         frozen_end=start, slushy_end=start)
        self.assertEqual(calendars.get_calendar_closures(self.tenant, hz), [])
