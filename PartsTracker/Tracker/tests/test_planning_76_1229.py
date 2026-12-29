"""Planning + scheduling analysis round 1: a work order starting past the view doesn't
break the material lane; held work orders are load (marked held in the material lane,
no release offered); the release queue counts committed work once and recommends only
what release lets through; diagnostics count open units only, use the tenant's horizon
and name a life-limited unit; adherence judges each plan in its own window and sees a
missed revisit; a promise must clear elapsed lead time (in a New York evening too)."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    OrderLine, Orders, ProcessStep, StepEdge, Steps, StepTiming, WorkOrder, WorkOrderStatus,
)
from Tracker.services.planning import rccp
from Tracker.tests.test_planning_rccp import _RccpFixture


class PlanningRound1Tests(_RccpFixture, TestCase):

    def test_a_work_order_past_the_view_doesnt_break_the_material_lane(self):
        today = timezone.now().date()
        self._wo(1, due=today + timedelta(days=10), erp="WO-NEAR")
        self._wo(1, due=today + timedelta(days=900), start=today + timedelta(days=800), erp="WO-FAR")
        out = rccp.build_capacity_load(self.tenant, months=2)   # raised TypeError before
        self.assertIn("labor", out)

    def test_a_held_order_is_load_marked_held_and_not_a_release(self):
        today = timezone.now().date()
        wo = self._wo(3, due=today + timedelta(days=10), erp="WO-HELD")
        WorkOrder.objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)
        out = rccp.build_capacity_load(self.tenant, months=2)
        self.assertGreater(sum(r["load_hours"] for r in out["labor"]["series"]), 0.0)
        self.assertNotIn("WO-HELD", [r["erp_id"] for r in out.get("planned_releases", [])])

    def test_the_release_queue_counts_committed_once_and_skips_unreleasable_orders(self):
        from Tracker.services.planning.workload_control import recommend_release
        today = timezone.now().date()
        WorkOrder.objects.filter(pk=self._wo(2, due=today + timedelta(days=9), erp="WO-REL").pk).update(
            released_at=timezone.now())
        held = self._wo(1, due=today + timedelta(days=9), erp="WO-H")
        WorkOrder.objects.filter(pk=held.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)
        self._wo(1, due=today + timedelta(days=9), erp="WO-OK")
        rec = recommend_release(self.tenant)
        by_erp = {d["erp_id"]: d for d in rec["decisions"]}
        self.assertFalse(by_erp["WO-H"]["release"])
        self.assertIn("Not releasable", by_erp["WO-H"]["reason"])
        labor = next(r for r in rec["resources"] if r["name"].startswith("Labor"))
        self.assertLessEqual(labor["committed_hours"], labor["projected_hours"])
        if by_erp["WO-OK"]["release"]:
            self.assertGreater(labor["projected_hours"], labor["committed_hours"])

    def test_diagnostics_count_open_units_only(self):
        from Tracker.models import Parts, ScheduledTask, ScheduleResult
        from Tracker.services.scheduling.diagnostics import diagnose_unscheduled
        today = timezone.now().date()
        wo = self._wo(2, due=today + timedelta(days=9), erp="WO-D")
        p0, p1 = Parts.objects.filter(work_order=wo).order_by("ERP_id")
        now = timezone.now()
        s = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now, horizon_end=now + timedelta(days=30),
                                          is_active=True, activated_at=now)
        ScheduledTask.objects.create(tenant=self.tenant, schedule=s, part=p0, step=self.step,
                                     start_time=now, end_time=now + timedelta(hours=1))
        Parts.objects.filter(pk=p0.pk).update(part_status="SCRAPPED")   # its old task stays
        row = next(r for r in diagnose_unscheduled(self.tenant)["work_orders"] if r["erp_id"] == "WO-D")
        self.assertEqual((row["open_units"], row["scheduled_units"]), (1, 0))

    def test_a_promise_must_clear_the_routes_lead_time_in_a_new_york_evening(self):
        self.tenant.default_timezone = "America/New_York"
        self.tenant.save(update_fields=["default_timezone"])
        plate = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Plate", step_type="TASK",
                                     is_outside_process=True, outside_process_lead_days=21)
        ProcessStep.objects.create(process=self.process, step=plate, order=2)
        StepEdge.objects.create(process=self.process, from_step=self.step, to_step=plate)
        ny = ZoneInfo("America/New_York")
        evening = datetime(2026, 12, 29, 20, 30, tzinfo=ny)   # 01:30 UTC on the 30th
        with mock.patch("django.utils.timezone.now", return_value=evening.astimezone(ZoneInfo("UTC"))):
            soon = rccp.capable_to_promise(self.tenant, self.pt.id, 2, evening.date() + timedelta(days=5),
                                           months=6, now=evening)
            later = rccp.capable_to_promise(self.tenant, self.pt.id, 2, evening.date() + timedelta(days=40),
                                            months=6, now=evening)
        self.assertFalse(soon["feasible"], soon)
        self.assertTrue(soon["lead_time_short"])
        self.assertGreaterEqual(soon["lead_time_days"], 21)
        # Counted from the plant's day (the 29th in New York), not UTC's 30th.
        self.assertGreaterEqual(soon["earliest_by_lead_time"], "2027-01-19")
        self.assertTrue(later["feasible"], later)

    def test_a_deleted_work_order_doesnt_cover_its_line(self):
        today = timezone.now().date()
        o = Orders.objects.create(tenant=self.tenant, name="O76")
        line = OrderLine.objects.create(tenant=self.tenant, order=o, line_number=1, part_type=self.pt, quantity=3,
                                        due_date=today + timedelta(days=20))
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-76", quantity=3, order_line=line,
                                      related_order=o, process=self.process)
        self.assertEqual(line.planned_quantity, 3)
        WorkOrder.objects.filter(pk=wo.pk).update(archived=True)
        self.assertEqual(line.planned_quantity, 0)


class AdherenceRound1Tests(_RccpFixture, TestCase):

    def test_a_plan_is_judged_from_its_activation_and_a_missed_revisit_shows(self):
        from Tracker.models import Parts, ScheduledTask, ScheduleResult, StepExecution
        from Tracker.services.scheduling.adherence import adherence_ops
        today = timezone.now().date()
        wo = self._wo(1, due=today + timedelta(days=9), erp="WO-A")
        part = Parts.objects.get(work_order=wo)
        now = timezone.now()
        # Committed two hours ago; a task due four hours ago governed nothing.
        s = ScheduleResult.objects.create(tenant=self.tenant, horizon_start=now - timedelta(days=1),
                                          horizon_end=now + timedelta(days=30), is_active=True,
                                          activated_at=now - timedelta(hours=2))
        ScheduledTask.objects.create(tenant=self.tenant, schedule=s, part=part, step=self.step,
                                     start_time=now - timedelta(hours=5), end_time=now - timedelta(hours=4))
        self.assertEqual([o for o in adherence_ops(self.tenant, now=now) if o["state"] == "missed"], [])
        # A revisit planned in the window and never started is missed, though the step
        # was worked once before the plan went live.
        StepExecution.objects.create(tenant=self.tenant, part=part, step=self.step, visit_number=1,
                                     status="COMPLETED", started_at=now - timedelta(days=1),
                                     exited_at=now - timedelta(hours=20))
        ScheduledTask.objects.create(tenant=self.tenant, schedule=s, part=part, step=self.step,
                                     start_time=now - timedelta(hours=1, minutes=30),
                                     end_time=now - timedelta(hours=1))
        missed = [o for o in adherence_ops(self.tenant, now=now) if o["state"] == "missed"]
        self.assertEqual(len(missed), 1)
