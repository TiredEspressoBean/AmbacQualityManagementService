"""Scheduling hunt 2026-12-07, round 4 (batch 7): each test reproduces one finding and
failed on the code before its fix (the downtime-norm test is a guard that must keep
passing).
"""
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    Equipments, Parts, PartTypes, PlantCalendarException, Processes, ProcessStatus,
    ProcessStep, Steps, StepTiming, Tenant, WorkCenter, WorkOrder, WorkOrderStatus,
)
from Tracker.services.core.clock import plant_tz
from Tracker.services.planning import rccp
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.test_planning_rccp import _RccpFixture

NY = ZoneInfo("America/New_York")


class BacklogCarriesForwardTests(_RccpFixture, TestCase):
    """#1 (user ruling: yes): an overloaded month's excess was thrown away — each month's
    free hours were floored at zero on their own — so later months read free when
    they will still be working off the backlog."""

    def test_a_backlog_competes_for_the_next_months_hours(self):
        # March 2027: 23 weekdays, 184 h; April: 22, 176 h. 250 h committed in March, so
        # March and April hold 360 − 250 = 110 h free between them: 150 h doesn't fit.
        self._wo(250, due=date(2027, 3, 31), start=date(2027, 3, 1), erp="WO-BACKLOG")
        now = datetime(2027, 3, 1, 8, 0, tzinfo=plant_tz(self.tenant))
        r = rccp.capable_to_promise(self.tenant, self.pt.id, 150, date(2027, 4, 30),
                                    months=6, now=now)
        self.assertFalse(r["feasible"], (
            "150 h promised by 30 April with 110 h free once March's 66 h backlog is worked "
            f"off: {r.get('binding_resources')}"))


class _BenchFixture(_RccpFixture):
    """A bench work centre holding only a hand tool — no schedulable machine."""

    def setUp(self):
        super().setUp()
        self.bench = WorkCenter.objects.create(tenant=self.tenant, name="Bench", code="BENCH")
        self.bench.equipment.add(Equipments.objects.create(
            tenant=self.tenant, name="Torque wrench", is_schedulable=False))
        self.bpt = PartTypes.objects.create(tenant=self.tenant, name="Kit")
        self.bproc = Processes.objects.create(tenant=self.tenant, name="K", part_type=self.bpt,
                                              status=ProcessStatus.APPROVED)
        self.bstep = Steps.objects.create(tenant=self.tenant, part_type=self.bpt, name="Assemble",
                                          step_type="TASK", work_center=self.bench)
        StepTiming.objects.create(tenant=self.tenant, step=self.bstep, cycle_time_minutes=60)
        ProcessStep.objects.create(process=self.bproc, step=self.bstep, order=1)


class MachinelessCentreTests(_BenchFixture, TestCase):
    """#2: the machine-less rule lived only in workload control. Capable-to-promise
    refused anything through a bench ('free 0'), lead time charged a whole month, and
    the infeasibility figures called all its hours overload."""

    def test_a_promise_through_a_bench_is_judged_on_labour(self):
        r = rccp.capable_to_promise(self.tenant, self.bpt.id, 2,
                                    timezone.now().date() + timedelta(days=60), months=6)
        self.assertTrue(r["feasible"], r.get("binding_resources"))

    def test_a_bench_order_takes_days_not_a_month(self):
        due = timezone.now().date() + timedelta(days=200)
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-KIT",
                                      workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=2,
                                      process=self.bproc, expected_completion=due)
        for i in range(2):
            Parts.objects.create(tenant=self.tenant, ERP_id=f"WO-KIT-{i}", part_type=self.bpt,
                                 work_order=wo, step=self.bstep)
        row = next(r for r in rccp.build_capacity_load(self.tenant, months=12)["planned_releases"]
                   if r["erp_id"] == "WO-KIT")
        self.assertLess((due - row["planned_start"]).days, 7, row)

    def test_the_infeasibility_figures_call_no_bench_hours_overload(self):
        from Tracker.services.scheduling import data
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-KIT2",
                                      workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=3,
                                      process=self.bproc)
        for i in range(3):
            Parts.objects.create(tenant=self.tenant, ERP_id=f"WO-KIT2-{i}", part_type=self.bpt,
                                 work_order=wo, step=self.bstep)
        hz = data.get_schedule_horizon(self.tenant)
        figures = rccp.load_and_capacity(self.tenant, rccp.window_bucket(self.tenant, hz.start, hz.end))
        bench = [w for w in figures["work_centers"] if w["name"] == "Bench"]
        self.assertFalse([w for w in bench if w["overload_hours"] > 0], bench)


class DowntimeIsNotAMonthsLongOutageTests(_RccpFixture, TestCase):
    """#3: open downtime took the machine out of capacity for the whole 24–60-month
    view (the start gate's 'can it run NOW' test, reused)."""

    def _down(self):
        from Tracker.models import DowntimeEvent
        DowntimeEvent.objects.create(tenant=self.tenant, equipment=self.machine, category="UNPLANNED",
                                     reason="spindle", start_time=timezone.now() - timedelta(hours=2),
                                     end_time=None, reported_by=self.user)

    def test_a_machine_down_today_is_still_capacity_next_year(self):
        self._down()
        self.assertEqual(rccp._load_reference(self.tenant).wc_machine_hours[self.wc.id], (0, 1))

    def test_release_still_holds_work_for_a_centre_that_is_down_now(self):
        """Guard: workload control's near-term window keeps its 12/07 rule — a centre
        whose machines are all down now has a 0 norm."""
        from Tracker.models import OptimizationConfig
        from Tracker.models.scheduling import ReleaseMode
        from Tracker.services.planning.workload_control import recommend_release
        OptimizationConfig.objects.create(tenant=self.tenant, horizon_days=5,
                                          release_mode=ReleaseMode.MANUAL)
        self._down()
        wo = self._wo(1, due=timezone.now().date() + timedelta(days=4), erp="WO-DOWN")
        WorkOrder.objects.filter(pk=wo.pk).update(released_at=None)
        out = recommend_release(self.tenant)
        cell = next(r for r in out["resources"] if r["name"] == "Cell A")
        self.assertEqual(cell["norm_hours"], 0.0, cell)


class YearlyClosureLocalTimeTests(TenantContextMixin, TestCase):
    """#4: a yearly closure recurred on its stored UTC time, an hour off in a year whose
    DST dates fall differently."""

    def test_it_recurs_at_the_plants_midnight(self):
        from Tracker.services.scheduling import calendars
        from Tracker.services.scheduling.data import HorizonData
        self.tenant = Tenant.objects.create(name="NYC", slug="hunt-nyc", tier="PRO",
                                            default_timezone="America/New_York")
        self.set_tenant_context(self.tenant)
        # 10 March 2025 was daylight time in New York; in 2027 it is standard time.
        PlantCalendarException.objects.create(
            tenant=self.tenant, name="Spring stocktake", recurrence="YEARLY", is_active=True,
            start_time=datetime(2025, 3, 10, tzinfo=NY), end_time=datetime(2025, 3, 11, tzinfo=NY))
        start = datetime(2027, 3, 1, tzinfo=NY)
        hz = HorizonData(start=start, end=start + timedelta(days=30), frozen_end=start, slushy_end=start)
        closures = calendars.get_calendar_closures(self.tenant, hz)
        self.assertEqual(closures, [(datetime(2027, 3, 10, tzinfo=NY), datetime(2027, 3, 11, tzinfo=NY))])


class RemanOrderLineTests(_RccpFixture, TestCase):
    """Batch 8 (user ruling, option 1): a repair-and-return or exchange line was costed
    as a NEW BUILD — the build routing's hours and a full BOM kit per unit — when the
    work it represents is a remanufacture of the customer's core."""

    def setUp(self):
        super().setUp()
        from decimal import Decimal
        from Tracker.models import BOM, BOMLine, Material
        self.oring = Material.objects.create(tenant=self.tenant, name="O-Ring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=self.oring,
                               quantity=Decimal(2), source="BUY", line_number=1)

    def _reman_process(self):
        # The reman route: one approved disassembly process (teardown + rebuild),
        # 30 min a unit here against the build's 60.
        proc = Processes.objects.create(tenant=self.tenant, name="W Reman", part_type=self.pt,
                                        status=ProcessStatus.APPROVED, is_disassembly=True,
                                        is_remanufactured=True)
        step = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Strip and rebuild",
                                    step_type="TASK", work_center=self.wc)
        StepTiming.objects.create(tenant=self.tenant, step=step, cycle_time_minutes=30)
        ProcessStep.objects.create(process=proc, step=step, order=1)

    def _line(self, fulfilment="REPAIR_RETURN", qty=20):
        from Tracker.models import OrderLine, Orders
        order = Orders.objects.create(tenant=self.tenant, name="Overhauls")
        OrderLine.objects.create(tenant=self.tenant, order=order, line_number=1, part_type=self.pt,
                                 quantity=qty, fulfilment=fulfilment,
                                 due_date=timezone.now().date() + timedelta(days=60))
        return rccp.build_capacity_load(self.tenant, months=12)

    def test_a_repair_line_is_costed_on_the_reman_route_with_no_kit(self):
        self._reman_process()
        out = self._line()
        self.assertAlmostEqual(out["unplanned_demand"]["labor_hours"], 10.0, places=1)  # 20 × 30 min
        oring = [m for m in out["materials"] if m["name"] == "O-Ring"]
        self.assertEqual(sum(b["demand"] for m in oring for b in m["series"]), 0.0,
                         "a reman line's material comes with its cores, not a BOM kit")

    def test_an_exchange_line_too(self):
        self._reman_process()
        out = self._line(fulfilment="EXCHANGE")
        self.assertAlmostEqual(out["unplanned_demand"]["labor_hours"], 10.0, places=1)

    def test_with_no_reman_route_it_is_unplaceable_not_a_new_build(self):
        out = self._line()
        demand = out["unplanned_demand"]
        self.assertEqual(demand["labor_hours"], 0.0)
        self.assertEqual([u["reason"] for u in demand["unplaceable"]],
                         ["No approved reman process for this part type"])


class LateReceiptGateTests(_RccpFixture, TestCase):
    """Batch 8: a lot promised before today and not here yet was dropped as a receipt,
    so a short order read "(no incoming receipt)" — false: one is expected, late — and
    went through the order-by test, which could clear a far-dated order as not yet short."""

    def setUp(self):
        super().setUp()
        from decimal import Decimal
        from Tracker.models import BOM, BOMLine, Material
        self.oring = Material.objects.create(tenant=self.tenant, name="O-Ring")
        bom = BOM.objects.create(tenant=self.tenant, part_type=self.pt, revision="A",
                                 bom_type="ASSEMBLY", status="RELEASED", is_current_version=True)
        BOMLine.objects.create(tenant=self.tenant, bom=bom, material=self.oring,
                               quantity=Decimal(2), source="BUY", consumed_at_step=self.step,
                               line_number=1)

    def _lot(self, promised):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(
            tenant=self.tenant, lot_number=f"L-{promised}", material=self.oring,
            received_date=timezone.now().date(), received_by=self.user, quantity=50,
            quantity_remaining=50, unit_of_measure="EA", status="ON_ORDER",
            promised_date=promised)

    def _gates(self):
        from Tracker.services.scheduling import data
        return data.get_material_gates(self.tenant, data.get_schedule_horizon(self.tenant))

    def test_a_late_lot_marks_the_order_short_and_says_so(self):
        from Tracker.services.core.clock import tenant_today
        was_due = tenant_today(self.tenant) - timedelta(days=3)
        self._lot(was_due)
        wo = self._wo(3, due=None, erp="WO-LATE-LOT")
        release, short, detail = self._gates()
        key = (wo.id, self.step.id)
        self.assertNotIn(key, release, "can't gate on a date already gone")
        self.assertIn(key, short)
        self.assertIn(f"receipt late (was due {was_due:%b %d})", detail[key])
        self.assertNotIn("no incoming receipt", detail[key])

    def test_a_late_lot_is_short_even_before_the_order_by_date(self):
        """A far-dated order with no receipt hasn't been ordered yet — normal. With a
        receipt that is late, it isn't 'not yet ordered': it's short now."""
        from Tracker.services.core.clock import tenant_today
        self._lot(tenant_today(self.tenant) - timedelta(days=3))
        wo = self._wo(3, due=timezone.now().date() + timedelta(days=300), erp="WO-FAR-LATE")
        _release, short, _detail = self._gates()
        self.assertIn((wo.id, self.step.id), short)

    def test_a_late_and_a_future_lot_gate_on_the_future_one_and_name_the_late(self):
        from Tracker.services.core.clock import tenant_today
        today = tenant_today(self.tenant)
        self._lot(today - timedelta(days=3))
        self._lot(today + timedelta(days=5))
        wo = self._wo(3, due=None, erp="WO-BOTH")
        release, _short, detail = self._gates()
        key = (wo.id, self.step.id)
        self.assertGreater(release.get(key, 0), 0)
        self.assertIn(f"due {today + timedelta(days=5):%b %d}", detail[key])
        self.assertIn("late", detail[key])
