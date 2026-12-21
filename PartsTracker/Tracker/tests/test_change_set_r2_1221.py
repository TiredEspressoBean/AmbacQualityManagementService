"""One production machine per visit by construction; a certification is everything but a
note; training read by the tenant it was recorded in; a route's WIP read through the
tenant's process; open CAPAs are live and shown by computed status; a shipment under
return inspection stays and its return is decided once; a cancelled order's slots close."""
import datetime as dt
from datetime import date, time, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    CAPA, CapaStatus, Companies, Equipments, Parts, PartsStatus, PartTypes, Processes,
    ProcessStep, StepExecution, Steps, TenantMembership, TrainingRecord, TrainingRequirement,
    TrainingType, WorkOrder,
)
from Tracker.models.qms import StepExecutionEquipment
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_outside_process import _OSPFixtureMixin
from Tracker.utils.tenant_context import tenant_context


def _user(tenant, name, **extra):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@r65.test", password="x", tenant=tenant, **extra)


def _visit(tenant, name):
    pt = PartTypes.objects.create(tenant=tenant, name=f"PT {name}")
    step = Steps.objects.create(tenant=tenant, part_type=pt, name=f"Step {name}")
    part = Parts.objects.create(tenant=tenant, ERP_id=f"P-{name}", part_type=pt, step=step,
                                part_status=PartsStatus.IN_PROGRESS)
    return StepExecution.objects.create(tenant=tenant, part=part, step=step, status="PENDING")


# --- One production machine per visit -------------------------------------------------------

class ProductionMachineTests(TenantTestCase):

    def test_a_restamp_after_a_resolve_replaces_the_machine(self):
        from Tracker.services.mes import parts as parts_svc
        from Tracker.services.mes.equipment import production_link
        visit = _visit(self.tenant_a, "pm")
        oven_a = Equipments.objects.create(tenant=self.tenant_a, name="Oven A")
        oven_b = Equipments.objects.create(tenant=self.tenant_a, name="Oven B")
        with mock.patch.object(parts_svc, "planned_production_machine", return_value=oven_a):
            parts_svc._stamp_production_equipment(visit)
        with mock.patch.object(parts_svc, "planned_production_machine", return_value=oven_b):
            parts_svc._stamp_production_equipment(visit)        # a load re-stamps it
        links = StepExecutionEquipment.objects.filter(step_execution=visit, role="PRODUCTION")
        self.assertEqual(list(links.values_list("equipment_id", flat=True)), [oven_b.pk])
        self.assertEqual(production_link(visit).equipment_id, oven_b.pk)

    def test_tool_stamp_wont_write_the_production_role(self):
        from Tracker.services.life_tracking.tool_life import stamp
        visit = _visit(self.tenant_a, "ts")
        machine = Equipments.objects.create(tenant=self.tenant_a, name="Lathe")
        with self.assertRaises(ValueError):
            stamp(visit, machine, role="PRODUCTION")


# --- A certification is everything but a note -----------------------------------------------

class SelfCertifiedFieldTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.training import create_training_record
        self.tt = TrainingType.objects.create(tenant=self.tenant_a, name="Torque")
        self.trainer = _user(self.tenant_a, "trainer65")
        self.record = create_training_record(
            certified_by=self.trainer, tenant=self.tenant_a, user=self.user_a,
            training_type=self.tt, trainer=self.trainer, completed_date=date(2026, 12, 1))

    def _edit(self, **changes):
        from Tracker.services.training import update_training_record
        update_training_record(self.record, certified_by=self.user_a, **changes)
        self.record.refresh_from_db()
        return self.record.self_certified

    def test_a_note_doesnt_certify(self):
        self.assertFalse(self._edit(notes="spelling"))

    def test_extending_the_expiry_certifies(self):
        self.assertTrue(self._edit(expires_date=date(2028, 12, 1)))

    def test_retargeting_the_training_certifies(self):
        other = TrainingType.objects.create(tenant=self.tenant_a, name="Lapping")
        self.assertTrue(self._edit(training_type=other))


# --- Training is read by the tenant it was recorded in ---------------------------------------

class VisitingMemberTrainingTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.visitor = _user(self.tenant_b, "visitor65")
        TenantMembership.objects.update_or_create(
            user=self.visitor, tenant=self.tenant_a,
            defaults={"status": TenantMembership.Status.ACTIVE})
        self.tt = TrainingType.objects.create(tenant=self.tenant_a, name="Assembly")
        TrainingRequirement.objects.create(tenant=self.tenant_a, training_type=self.tt, all_staff=True)
        TrainingRecord.objects.create(tenant=self.tenant_a, user=self.visitor, training_type=self.tt,
                                      completed_date=date.today(), level=3)

    def test_their_record_here_counts(self):
        from Tracker.services.training import build_training_matrix, training_due
        with tenant_context(self.tenant_a.id):
            due = [r for r in training_due(self.tenant_a) if r.user_id == self.visitor.id]
            matrix = build_training_matrix(self.tenant_a)
        self.assertEqual(due, [])
        row = next(o for o in matrix["operators"] if o["id"] == self.visitor.id)
        cell = next(c for c in row["cells"] if c["training_type"] == str(self.tt.id))
        self.assertEqual(cell["level"], 3)


# --- A route's WIP through the tenant's own process ------------------------------------------

class WipSummaryScopeTests(TenantTestCase):

    def test_another_tenants_process_is_not_found(self):
        pt = PartTypes.objects.create(tenant=self.tenant_b, name="Theirs")
        theirs = Processes.objects.create(tenant=self.tenant_b, name="Their route", part_type=pt)
        step = Steps.objects.create(tenant=self.tenant_b, part_type=pt, name="Secret step")
        ProcessStep.objects.create(process=theirs, step=step, order=1)
        self.authenticate_superuser(tenant=self.tenant_a)
        r = self.client.get("/api/StepExecutions/wip_summary/", {"process": str(theirs.id)})
        self.assertEqual(r.status_code, 404, r.content)


# --- Open CAPAs are live, and shown by their computed status ---------------------------------

class CapaOpenLiveTests(TenantTestCase):

    def _capa(self, number, **extra):
        return CAPA.objects.create(
            tenant=self.tenant_a, capa_number=number, capa_type="CORRECTIVE", severity="MINOR",
            status=CapaStatus.OPEN, problem_statement=number, assigned_to=self.user_a,
            due_date=timezone.localdate() - timedelta(days=3), **extra)

    def test_a_deleted_capa_isnt_open(self):
        gone = self._capa("CAPA-65-1", archived=True)
        self.assertFalse(CAPA.objects.open().filter(pk=gone.pk).exists())
        self.assertFalse(gone.is_open)

    def test_the_overdue_scan_skips_a_deleted_capa(self):
        from Tracker.tasks import check_overdue_capas
        self._capa("CAPA-65-2", archived=True)
        with mock.patch("django.core.mail.send_mail") as send:
            check_overdue_capas()
        self.assertFalse(send.called)

    def test_the_dashboard_shows_the_computed_status(self):
        from Tracker.models import CapaTasks
        capa = self._capa("CAPA-65-3")
        CapaTasks.objects.create(tenant=self.tenant_a, capa=capa, task_type="CORRECTIVE",
                                 description="Deburr", assigned_to=self.user_a)
        self.authenticate_superuser(tenant=self.tenant_a)
        pie = self.client.get("/api/dashboard/capa-status/").json()
        self.assertEqual([d["status"] for d in pie["data"]], ["In Progress"])
        rows = self.client.get("/api/dashboard/in-process-actions/").json()["data"]
        self.assertEqual([r["status"] for r in rows], ["IN_PROGRESS"])


# --- A shipment under return inspection stays; its return is decided once --------------------

class OspReturnStateTests(_OSPFixtureMixin, TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.mes import outside_process as osp
        self._build_fixtures(n_parts=1)
        self.shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.report = osp.receive_parts_back(self.shipment, self.user_a)

    def test_it_cant_be_deleted_under_return_inspection(self):
        from Tracker.services.mes.outside_process import delete_refusal
        self.assertIn("under inspection", delete_refusal(self.shipment))

    def test_a_decided_return_isnt_decided_again(self):
        from Tracker.services.mes import outside_process as osp
        from Tracker.services.mes.outside_process import delete_refusal
        osp.reject_return(self.report, self.user_a)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "CLOSED")
        with self.assertRaises(ValueError):
            osp.reject_return(self.report, self.user_a)
        with self.assertRaises(ValueError):
            osp.accept_return(self.report, self.user_a)
        self.assertIsNone(delete_refusal(self.shipment))


# --- A cancelled work order's slots close as cancelled ---------------------------------------

class ScheduleSlotCloseTests(TenantTestCase):

    def test_cancelling_the_order_cancels_its_slots(self):
        from Tracker.models import ScheduleSlot, Shift, WorkCenter
        wc = WorkCenter.objects.create(tenant=self.tenant_a, name="Bench")
        shift = Shift.objects.create(tenant=self.tenant_a, name="Day", code="D",
                                     start_time=time(6), end_time=time(14))
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-65-S", quantity=1,
                                      workorder_status="IN_PROGRESS")
        now = timezone.now()
        slot = ScheduleSlot.objects.create(tenant=self.tenant_a, work_center=wc, shift=shift,
                                           work_order=wo, scheduled_date=date.today(),
                                           scheduled_start=now, scheduled_end=now + timedelta(hours=2))
        wo.workorder_status = "CANCELLED"
        wo.save()
        slot.refresh_from_db()
        self.assertEqual(slot.status, "CANCELLED")
