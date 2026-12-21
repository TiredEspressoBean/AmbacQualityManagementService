"""Batch 61 — plant dates, picking one row, who may act (2026-12-21). Each test failed on
the code before its change (batch 60's, cb502555). Group A's other items are proved by
test_plant_clock_lint.PlantDayLintTests (it flags each one on the old tree).
"""
import datetime as dt
from datetime import timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    Parts, PartsStatus, PartTypes, Processes, ProcessStep, StepExecution, Steps, WorkOrder,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_outside_process import _OSPFixtureMixin

NY = ZoneInfo("America/New_York")


def _fresh_user(tenant, name, **extra):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@b61.test", password="x", tenant=tenant, **extra)


# --- A1: a work order isn't overdue on its due date -------------------------------------------

class OverdueScanTests(TenantTestCase):

    def test_a_new_york_evening_on_the_due_date_isnt_overdue(self):
        from Tracker.tasks import scan_work_order_holds_and_overdue
        self.tenant_a.default_timezone = "America/New_York"
        self.tenant_a.save(update_fields=["default_timezone"])
        due = dt.date(2026, 12, 17)
        WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-61-1", quantity=1,
                                 workorder_status="IN_PROGRESS", expected_completion=due)
        evening = dt.datetime(2026, 12, 17, 20, 30, tzinfo=NY)   # 01:30 UTC on the 18th
        with mock.patch("django.utils.timezone.now", return_value=evening), \
                mock.patch("Tracker.services.core.notifications.emit") as emit:
            scan_work_order_holds_and_overdue()
        kinds = [c.args[0] for c in emit.call_args_list]
        self.assertNotIn("workorder.overdue", kinds)


# --- B7: releasing a BOM supersedes the one in force ------------------------------------------

class BomReleaseTests(TenantTestCase):

    def test_release_obsoletes_the_predecessor(self):
        from Tracker.models import BOM
        from Tracker.services.mes.bom import create_new_bom_version
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pump")
        v1 = BOM.objects.create(tenant=self.tenant_a, part_type=pt, revision="A", status="RELEASED")
        v2 = create_new_bom_version(v1, user=self.user_a, change_description="New seal kit")
        user = _fresh_user(self.tenant_a, "bomrel")
        # full_tenant_access: every BOM in the tenant, as an engineer sees them (view_*
        # alone shows only rows tied to the user's own orders).
        self.grant_tenant_permissions(user, self.tenant_a, ["view_bom", "add_bom", "change_bom",
                                                            "full_tenant_access"])
        self.authenticate_as(user, self.tenant_a)
        r = self.client.post(f"/api/BOMs/{v2.id}/release/", {}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        v1.refresh_from_db()
        self.assertEqual(v1.status, "OBSOLETE")


# --- B8: the weekly customer email reads the live parts ---------------------------------------

class WeeklyEmailStageTests(TenantTestCase):

    def test_a_deleted_part_isnt_the_orders_stage(self):
        from Tracker.models import Orders
        from Tracker.tasks import _prepare_order_data
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Valve")
        gone = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Gone step")
        here = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Here step")
        order = Orders.objects.create(tenant=self.tenant_a, name="ORD-61", order_status="IN_PROGRESS")
        deleted = Parts.objects.create(tenant=self.tenant_a, ERP_id="V-1", part_type=pt,
                                       order=order, step=gone, part_status=PartsStatus.IN_PROGRESS)
        deleted.delete()
        Parts.objects.create(tenant=self.tenant_a, ERP_id="V-2", part_type=pt, order=order,
                             step=here, part_status=PartsStatus.IN_PROGRESS)
        [summary] = _prepare_order_data([order])
        self.assertEqual(summary["current_stage"], "Here step")


# --- B9: one sampling rule set, one route start -----------------------------------------------

class SamplingResolverTests(TenantTestCase):

    def test_receiving_resolves_the_primary_not_the_fallback(self):
        from Tracker.models import SamplingRuleSet
        from Tracker.services.qms.receiving_inspection import resolve_sampling_ruleset
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Bolt")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Receive",
                                    step_type="RECEIVING")
        # The fallback made first: by uuid7 order an unordered pick returned it.
        SamplingRuleSet.objects.create(tenant=self.tenant_a, part_type=pt, step=step,
                                       name="Tightened", active=True, is_fallback=True)
        primary = SamplingRuleSet.objects.create(tenant=self.tenant_a, part_type=pt, step=step,
                                                 name="Normal", active=True, is_fallback=False)
        self.assertEqual(resolve_sampling_ruleset(step, None), primary)


class RouteStartTests(TenantTestCase):

    def test_new_units_start_at_the_entry_point(self):
        from Tracker.services.mes.work_order import increase_work_order_quantity
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft", ID_prefix="SH")
        prep = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Prep")
        entry = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Entry")
        process = Processes.objects.create(tenant=self.tenant_a, name="Shaft route", part_type=pt)
        ProcessStep.objects.create(process=process, step=prep, order=1)
        ProcessStep.objects.create(process=process, step=entry, order=2, is_entry_point=True)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-61-RS", quantity=1,
                                      process=process, workorder_status="PENDING")
        Parts.objects.create(tenant=self.tenant_a, ERP_id="SH-1", part_type=pt, work_order=wo,
                             step=entry, part_status=PartsStatus.PENDING)
        increase_work_order_quantity(wo, 2, user=self.user_a)
        new = Parts.objects.filter(work_order=wo).exclude(ERP_id="SH-1").get()
        self.assertEqual(new.step_id, entry.id)


# --- C10: an outside-process return is an inspection decision ---------------------------------

class OspReturnTests(_OSPFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.mes import outside_process as osp
        self._build_fixtures(n_parts=2)
        self.shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.report = osp.receive_parts_back(self.shipment, self.user_a)

    def test_an_unfinished_sample_isnt_accepted_as_pass(self):
        from Tracker.models import QualityReports
        from Tracker.services.mes import outside_process as osp
        QualityReports.objects.filter(pk=self.report.pk).update(
            sample_size=5, accept_number=0, reject_number=1)
        self.report.refresh_from_db()
        with self.assertRaises(ValueError):
            osp.accept_return(self.report, self.user_a)
        self.report.refresh_from_db()
        self.assertNotEqual(self.report.status, "PASS")

    def test_a_bulk_count_finishes_the_returns_sample(self):
        """User decision 2026-12-21: a return is finished with the lot's tools — here the
        bulk defectives count. Before, nothing could finish a return's sample."""
        from Tracker.models import QualityReports
        from Tracker.services.mes import outside_process as osp
        QualityReports.objects.filter(pk=self.report.pk).update(
            sample_size=5, accept_number=0, reject_number=1)
        user = _fresh_user(self.tenant_a, "ospinsp")
        self.grant_tenant_permissions(user, self.tenant_a, [
            "view_outsideprocessshipment", "change_outsideprocessshipment",
            "inspect_materiallot", "full_tenant_access"])
        self.authenticate_as(user, self.tenant_a)
        r = self.client.post(f"/api/OutsideProcessShipments/{self.shipment.id}/record_bulk/",
                             {"defectives_found": 0}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.report.refresh_from_db()
        report = osp.accept_return(self.report, user)
        self.assertEqual(report.status, "PASS")

    def test_accepting_needs_the_inspection_permission(self):
        user = _fresh_user(self.tenant_a, "ospnoinsp")
        self.grant_tenant_permissions(user, self.tenant_a, [
            "view_outsideprocessshipment", "change_outsideprocessshipment", "full_tenant_access"])
        self.authenticate_as(user, self.tenant_a)
        r = self.client.post(f"/api/OutsideProcessShipments/{self.shipment.id}/accept/", {},
                             format="json")
        self.assertEqual(r.status_code, 403, r.content)


# --- C11: a step's sampling settings are the sampling permission's ----------------------------

class StepSamplingPermissionTests(TenantTestCase):

    def test_the_steps_patch_needs_the_sampling_permission(self):
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Gear")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Hob")
        user = _fresh_user(self.tenant_a, "stepeditor")
        self.grant_tenant_permissions(user, self.tenant_a, ["view_steps", "change_steps",
                                                            "full_tenant_access"])
        self.authenticate_as(user, self.tenant_a)
        r = self.client.patch(f"/api/Steps/{step.id}/", {"sampling_required": True}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        step.refresh_from_db()
        self.assertFalse(step.sampling_required)


# --- C12: self-certified training is marked ---------------------------------------------------

class SelfCertifiedTests(TenantTestCase):

    def test_a_record_the_trainee_certified_is_marked(self):
        from Tracker.models import TrainingType
        tt = TrainingType.objects.create(tenant=self.tenant_a, name="Torque")
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ["view_trainingrecord", "add_trainingrecord"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/TrainingRecords/", {
            "user": self.user_a.id, "training_type": str(tt.id),
            "completed_date": "2026-12-01", "level": 3,
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIs(r.json().get("self_certified"), True)


# --- C13: batch membership is a schedule edit -------------------------------------------------

class BatchMembershipPermissionTests(TenantTestCase):

    def test_gated_like_its_schedule_siblings(self):
        from Tracker.viewsets.scheduling import ScheduledTaskViewSet
        self.assertEqual(ScheduledTaskViewSet.action_permissions["batch_membership"],
                         ["change_scheduledtask"])


# --- C14: you clock out your own entry ---------------------------------------------------------

class ClockOutTests(TenantTestCase):

    def test_anothers_entry_isnt_yours_to_clock_out(self):
        from Tracker.models import TimeEntry
        other = _fresh_user(self.tenant_a, "otherop")
        entry = TimeEntry.objects.create(tenant=self.tenant_a, user=other, entry_type="PRODUCTION",
                                         start_time=timezone.now() - timedelta(hours=1))
        me = _fresh_user(self.tenant_a, "meop")
        # Everything the action's CRUD gate asks (a POST reads as add_), so only the
        # owner rule can refuse it.
        self.grant_tenant_permissions(me, self.tenant_a, ["view_timeentry", "add_timeentry",
                                                          "change_timeentry", "full_tenant_access"])
        self.authenticate_as(me, self.tenant_a)
        r = self.client.post(f"/api/TimeEntries/{entry.id}/clock_out/", {}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        entry.refresh_from_db()
        self.assertIsNone(entry.end_time)


# --- C15: a single-part increment is a force advance -------------------------------------------

class PartIncrementTests(TenantTestCase):

    def test_increment_needs_force_advance(self):
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Rod")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Turn")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="R-1", part_type=pt, step=step,
                                    part_status=PartsStatus.IN_PROGRESS)
        user = _fresh_user(self.tenant_a, "incr")
        # Every CRUD permission the POST could ask (add_ / change_): only force_advance_part
        # is missing.
        self.grant_tenant_permissions(user, self.tenant_a, ["view_parts", "add_parts", "change_parts",
                                                            "full_tenant_access"])
        self.authenticate_as(user, self.tenant_a)
        r = self.client.post(f"/api/Parts/{part.id}/increment/", {}, format="json")
        self.assertEqual(r.status_code, 403, r.content)


# --- C16: a shipment is voided, never archived --------------------------------------------------

class ShipmentArchivedTests(TenantTestCase):

    def test_archived_isnt_writable(self):
        from Tracker.models import Companies, CustomerShipment
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme")
        shipment = CustomerShipment.objects.create(tenant=self.tenant_a, customer=acme,
                                                   shipped_by=self.user_a)
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ["view_customershipment", "change_customershipment",
                                       "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.patch(f"/api/CustomerShipments/{shipment.id}/", {"archived": True},
                              format="json")
        self.assertEqual(r.status_code, 200, r.content)   # the PATCH itself is allowed
        shipment.refresh_from_db()
        self.assertFalse(shipment.archived)


# --- C17: a step is handed only to someone who does floor work ---------------------------------

class ReassignTests(TenantTestCase):

    def test_a_portal_account_cant_be_handed_a_step(self):
        from django.core.exceptions import ValidationError
        from Tracker.services.mes.lifecycle import reassign_execution
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Arm")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Weld")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="A-1", part_type=pt, step=step,
                                    part_status=PartsStatus.IN_PROGRESS)
        ex = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=step,
                                          status="IN_PROGRESS", assigned_to=self.user_a,
                                          started_at=timezone.now())
        User = get_user_model()
        portal = _fresh_user(self.tenant_a, "custportal", user_type=User.UserType.PORTAL)
        self.grant_tenant_permissions(portal, self.tenant_a, ["add_substepcompletion"])
        with self.assertRaises(ValidationError):
            reassign_execution(ex, by=self.user_a, to=portal, reason="cover the shift")
