"""Scheduling hunt 2026-12-07, round 3 (batch 6): each test reproduces one finding and
failed on the code before its fix.
"""
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    BOM, BOMLine, Companies, Equipments, Material, MaterialLot, OptimizationConfig, Parts,
    PartTypes, Processes, ProcessStep, Shift, StepExecution, Steps, StepTiming, Tenant,
    WorkCenter, WorkOrder, WorkOrderStatus,
)
from Tracker.services.planning import rccp
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_planning_rccp import _RccpFixture

NY = ZoneInfo("America/New_York")


def _series(tenant, months, **kw):
    out = rccp.build_capacity_load(tenant, months=months, **kw)
    return [b["load_hours"] for b in out["labor"]["series"]], out


class StartBeyondTheViewTests(_RccpFixture, TestCase):
    """#1: a start date past the view, with no due date (or one inside the view), put
    the whole load in the current month."""

    def test_a_start_past_the_view_is_no_load_in_it(self):
        today = timezone.now().date()
        self._wo(20, due=None, start=today + timedelta(days=500), erp="WO-FARSTART")
        self.assertEqual(_series(self.tenant, 12)[0], [0.0] * 12)

    def test_a_start_past_the_view_wins_over_a_due_date_inside_it(self):
        """Inconsistent dates: the planner's start is the authority on when work begins
        (the module's rule 1), so none of it is in a view that ends before the start."""
        today = timezone.now().date()
        self._wo(20, due=today + timedelta(days=60), start=today + timedelta(days=500),
                 erp="WO-BADDATES")
        self.assertEqual(_series(self.tenant, 12)[0], [0.0] * 12)


class DueBeyondTheViewSpanTests(_RccpFixture, TestCase):
    """#2: with the due date past the view, a started or start-dated order was squeezed
    into the view's remaining months instead of spread to its real due month — so a
    12-month and a 24-month view loaded the same months differently."""

    def _same_months(self, erp):
        s12, _ = _series(self.tenant, 12)
        s24, _ = _series(self.tenant, 24)
        self.assertGreater(sum(s12), 0.0, erp)
        for i in range(12):
            self.assertAlmostEqual(s12[i], s24[i], delta=0.11,
                                   msg=f"{erp} month {i}: 12-month {s12[i]} vs 24-month {s24[i]}")

    def test_a_started_order(self):
        today = timezone.now().date()
        wo = self._wo(40, due=today + timedelta(days=500), erp="WO-STARTED-FAR")
        StepExecution.objects.create(tenant=self.tenant, part=wo.parts.first(), step=self.step,
                                     entered_at=timezone.now())
        self._same_months("WO-STARTED-FAR")

    def test_a_start_dated_order(self):
        today = timezone.now().date()
        self._wo(40, due=today + timedelta(days=500), start=today + timedelta(days=40),
                 erp="WO-DATED-FAR")
        self._same_months("WO-DATED-FAR")


class OrderLineBeyondTheViewTests(_RccpFixture, TestCase):
    """#6: an order line due past the view was dropped even when its back-scheduled
    run-up falls inside the view."""

    def test_a_big_line_due_past_the_view_loads_its_run_up(self):
        from Tracker.models import OrderLine, Orders
        order = Orders.objects.create(tenant=self.tenant, name="Demand")
        OrderLine.objects.create(tenant=self.tenant, order=order, line_number=1,
                                 part_type=self.pt, quantity=1500,
                                 due_date=timezone.now().date() + timedelta(days=400))
        s12, _ = _series(self.tenant, 12)
        self.assertEqual(s12[0], 0.0, "not started yet")
        self.assertGreater(sum(s12), 0.0, "its run-up starts inside the view")


class BenchWithOnlyToolsTests(TenantContextMixin, TestCase):
    """#3: 'has machines' counted any equipment, so a bench holding only an
    unschedulable hand tool got a 0 norm, and its orders were held for good."""

    def test_a_bench_with_only_a_torque_wrench_is_released(self):
        from django.contrib.auth import get_user_model
        from Tracker.models import TenantMembership
        from Tracker.models.scheduling import ReleaseMode
        from Tracker.services.planning.workload_control import recommend_release
        t = self.tenant = Tenant.objects.create(name="Bench", slug="hunt-bench", tier="PRO")
        self.set_tenant_context(t)
        shift = Shift.objects.create(tenant=t, code="DAY", name="Day", start_time=dtime(8, 0),
                                     end_time=dtime(16, 0), days_of_week="0,1,2,3,4",
                                     is_active=True)
        op = get_user_model().objects.create_user(username="bench-op", email="b@c.test",
                                                  password="x", tenant=t, default_shift=shift)
        TenantMembership.objects.update_or_create(tenant=t, user=op, defaults={'status': 'ACTIVE'})
        OptimizationConfig.objects.create(tenant=t, horizon_days=5, release_mode=ReleaseMode.MANUAL)
        pt = PartTypes.objects.create(tenant=t, name="Widget")
        # A released order on a machine cell, so the crew isn't idle (starvation release
        # would otherwise let the bench order through and hide the norm).
        cell = WorkCenter.objects.create(tenant=t, name="Cell A", code="A")
        m = Equipments.objects.create(tenant=t, name="M-A", is_schedulable=True,
                                      runs_unattended=False)
        cell.equipment.add(m)
        bench = WorkCenter.objects.create(tenant=t, name="Bench", code="BENCH")
        bench.equipment.add(Equipments.objects.create(tenant=t, name="Torque wrench",
                                                      is_schedulable=False))
        wos = []
        for erp, wc, released in (("WO-BUSY", cell, True), ("WO-BENCH", bench, False)):
            step = Steps.objects.create(tenant=t, part_type=pt, name=f"Op {erp}", step_type="TASK",
                                        work_center=wc)
            StepTiming.objects.create(tenant=t, step=step, cycle_time_minutes=60)
            proc = Processes.objects.create(tenant=t, name=f"P {erp}", part_type=pt)
            ProcessStep.objects.create(process=proc, step=step, order=1)
            wo = WorkOrder.objects.create(
                tenant=t, ERP_id=erp, workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=1,
                process=proc, released_at=timezone.now() if released else None,
                expected_completion=timezone.localdate() + timedelta(days=4))
            Parts.objects.create(tenant=t, ERP_id=f"{erp}-P0", part_type=pt, work_order=wo, step=step)
            wos.append(wo)
        d = next(d for d in recommend_release(t)['decisions'] if d['erp_id'] == "WO-BENCH")
        self.assertTrue(d['release'], d['reason'])


class _MaterialFixture(_RccpFixture):
    def setUp(self):
        super().setUp()
        self.oring = Material.objects.create(tenant=self.tenant, name="O-Ring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=self.oring,
                               quantity=Decimal(2), source="BUY", consumed_at_step=self.step,
                               line_number=1)
        self.customer = Companies.objects.create(tenant=self.tenant, name="Acme", description="")

    def _lot(self, promised, owner=None, status="RECEIVED"):
        return MaterialLot.objects.create(
            tenant=self.tenant, lot_number=f"L-{promised}-{owner is not None}", material=self.oring,
            received_date=timezone.now().date(), received_by=self.user, quantity=50,
            quantity_remaining=50, unit_of_measure="EA", status=status,
            promised_date=promised, owner=owner)


class CustomerStockIsNotOurSupplyTests(_MaterialFixture, TestCase):
    """#4/#5: a customer-owned lot counted as our incoming supply."""

    def test_the_material_outlook_doesnt_count_a_customers_lot(self):
        today = timezone.now().date()
        self._wo(3, due=today + timedelta(days=60), erp="WO-MAT")
        self._lot(today + timedelta(days=20), owner=self.customer)
        _, out = _series(self.tenant, 12)
        row = next(m for m in out["materials"] if m["name"] == "O-Ring")
        self.assertEqual(row["incoming"], 0.0)

    def test_the_material_gate_doesnt_wait_on_a_customers_lot(self):
        from Tracker.services.scheduling import data
        wo = self._wo(3, due=None, erp="WO-GATE")
        self._lot(timezone.now().date() + timedelta(days=5), owner=self.customer)
        release, short, detail = data.get_material_gates(self.tenant,
                                                         data.get_schedule_horizon(self.tenant))
        self.assertNotIn((wo.id, self.step.id), release, detail)
        self.assertIn((wo.id, self.step.id), short)


class LateReceiptTests(_MaterialFixture, TestCase):
    """#8: a receipt promised earlier this month, before today, wasn't flagged late —
    'late' meant before the 1st."""

    def test_a_receipt_promised_before_today_is_late(self):
        now = datetime(2027, 3, 15, 12, 0, tzinfo=timezone.get_current_timezone())
        self._wo(3, due=date(2027, 4, 30), start=date(2027, 3, 20), erp="WO-LATE-REC")
        self._lot(date(2027, 3, 5))
        _, out = _series(self.tenant, 6, now=now)
        row = next(m for m in out["materials"] if m["name"] == "O-Ring")
        self.assertEqual(row["incoming_late"], 50.0)


class InfeasibilityCountsTheSolversWorkTests(_RccpFixture, TestCase):
    """#7: the infeasibility diagnosis counted every active order, including work that
    starts beyond the window the solver plans."""

    def test_work_starting_past_the_window_isnt_required_in_it(self):
        from Tracker.services.scheduling import data
        today = timezone.now().date()
        self._wo(20, due=today + timedelta(days=500), start=today + timedelta(days=400),
                 erp="WO-OUTSIDE")
        hz = data.get_schedule_horizon(self.tenant)
        figures = rccp.load_and_capacity(self.tenant, rccp.window_bucket(self.tenant, hz.start, hz.end))
        self.assertEqual(figures["labor"]["required_hours"], 0.0)


class DaylightSavingTests(TenantContextMixin, TestCase):
    """#9: elapsed hours were wall-clock differences, an hour off in a month with a
    daylight-saving change."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="NY-DST", slug="hunt-dst", tier="PRO",
                                            default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)

    def test_march_has_one_hour_fewer(self):
        self.assertEqual(rccp._open_hours(self.tenant, datetime(2027, 3, 1, tzinfo=NY),
                                          datetime(2027, 4, 1, tzinfo=NY)), 31 * 24 - 1)

    def test_november_has_one_hour_more(self):
        self.assertEqual(rccp._open_hours(self.tenant, datetime(2027, 11, 1, tzinfo=NY),
                                          datetime(2027, 12, 1, tzinfo=NY)), 30 * 24 + 1)

    def test_a_night_shift_across_the_spring_change_works_seven_hours(self):
        Shift.objects.create(tenant=self.tenant, name="Night", code="N", start_time=dtime(22, 0),
                             end_time=dtime(6, 0), days_of_week="5", is_active=True)  # Saturday
        b = rccp.window_bucket(self.tenant, datetime(2027, 3, 13, 12, tzinfo=NY),
                               datetime(2027, 3, 14, 12, tzinfo=NY))
        self.assertEqual(b.working_hours, 7.0)
