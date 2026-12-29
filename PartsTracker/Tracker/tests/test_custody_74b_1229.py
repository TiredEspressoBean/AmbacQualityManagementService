"""Custody round 2: a location with move history can't be deleted; a lot edit's move is
recorded by location id; ending a visit expires its pending override, everywhere a
visit is ended; part history keeps work-order sampling counters out; a hand-off the
repeat-visit rule refuses answers 409 with the reason; a pre-existing name/code clash
doesn't freeze edits; a machine can't be placed at an inactive location."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.utils import timezone
from rest_framework.test import APIClient

from Tracker.models import (
    Material, MaterialLot, Parts, PartTypes, Processes, RecordEdit, StepExecution, Steps,
    StorageLocation, Tenant, TenantGroup, UserRole, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin, TenantTestCase, VectorTestCase


class LocationRound2Tests(TenantTestCase):

    def _lot(self, n, **kw):
        m = Material.objects.create(tenant=self.tenant_a, name=f"Shim {n}")
        return MaterialLot.objects.create(
            tenant=self.tenant_a, material=m, lot_number=n, quantity=Decimal(5), quantity_remaining=Decimal(5),
            unit_of_measure="EA", received_date=timezone.localdate(), status="ACCEPTED", **kw)

    def test_stock_moved_out_still_counts_as_held(self):
        from Tracker.services.mes.locations import delete_refusal, move_lot
        a = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack A74")
        b = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack B74")
        lot = self._lot("L74m", location=a)
        move_lot(lot, to=b, user=self.user_a, reason="re-slot")
        self.assertEqual(delete_refusal(a), "Rack A74 has held stock; make it inactive instead.")

    def test_a_lot_edit_records_the_move_by_location_id(self):
        from Tracker.serializers.mes_standard import MaterialLotSerializer
        a = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack C74")
        b = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack D74")
        lot = self._lot("L74e", location=a)
        s = MaterialLotSerializer(lot, data={"location": str(b.pk)}, partial=True,
                                  context={"request": mock.Mock(user=self.user_a, tenant=self.tenant_a)})
        self.assertTrue(s.is_valid(), s.errors)
        s.save()
        edit = RecordEdit.objects.get(object_id=lot.id, field_name="storage_location")
        self.assertEqual((edit.old_ref, edit.new_ref, edit.old_value, edit.new_value),
                         (str(a.pk), str(b.pk), "Rack C74", "Rack D74"))

    def test_an_old_clash_doesnt_freeze_the_location(self):
        from Tracker.serializers.mes_standard import StorageLocationSerializer
        StorageLocation.objects.create(tenant=self.tenant_a, name="Aisle 74", code="A74")
        old = StorageLocation.objects.create(tenant=self.tenant_a, name="A74")   # clashed before the rule
        ctx = {"request": mock.Mock(tenant=self.tenant_a, user=self.user_a)}
        s = StorageLocationSerializer(old, data={"is_active": False}, partial=True, context=ctx)
        self.assertTrue(s.is_valid(), s.errors)
        s = StorageLocationSerializer(old, data={"name": "A74"}, partial=True, context=ctx)   # unchanged
        self.assertTrue(s.is_valid(), s.errors)
        s = StorageLocationSerializer(old, data={"code": "Aisle 74"}, partial=True, context=ctx)
        self.assertFalse(s.is_valid())

    def test_a_machine_cant_be_placed_at_an_inactive_location(self):
        from Tracker.models import Equipments
        from Tracker.serializers.mes_lite import EquipmentsSerializer
        gone = StorageLocation.objects.create(tenant=self.tenant_a, name="Old bay 74", is_active=False)
        m = Equipments.objects.create(tenant=self.tenant_a, name="Press 74")
        s = EquipmentsSerializer(m, data={"location": str(gone.pk)}, partial=True,
                                 context={"request": mock.Mock(tenant=self.tenant_a, user=self.user_a)})
        self.assertFalse(s.is_valid())
        self.assertEqual(s.errors["location"], ["Old bay 74 is no longer in use."])


class VisitEndingTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pt74b")
        proc = Processes.objects.create(tenant=self.tenant_a, name="P74b", part_type=pt)
        self.step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Lap74b", step_type="TASK")
        self.other = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Hone74b", step_type="TASK")
        self.wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-74b", process=proc,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=1)
        self.part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P-74b", part_type=pt,
                                         work_order=self.wo, step=self.step)

    def _visit_with_pending_override(self):
        from Tracker.models.qms import StepOverride
        ex = StepExecution.objects.create(tenant=self.tenant_a, part=self.part, step=self.step,
                                          status="IN_PROGRESS", started_at=timezone.now())
        o = StepOverride.objects.create(tenant=self.tenant_a, step_execution=ex, block_type="QA_SIGNOFF",
                                        reason="x", requested_by=self.user_a, status="PENDING")
        return ex, o

    def test_placing_a_part_elsewhere_expires_the_pending_override_and_is_audited(self):
        from auditlog.models import LogEntry
        from Tracker.services.mes.parts import place_part_at_step
        ex, o = self._visit_with_pending_override()
        place_part_at_step(self.part, self.other, user=self.user_a, reason="moved by hand")
        ex.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual((ex.status, o.status), ("CANCELLED", "EXPIRED"))
        self.assertTrue(LogEntry.objects.get_for_object(ex).filter(action=LogEntry.Action.UPDATE).exists())

    def test_a_rework_split_rollback_expires_the_pending_override(self):
        from Tracker.services.mes.parts import close_open_visits
        ex, o = self._visit_with_pending_override()
        close_open_visits(self.part, "ROLLED_BACK")
        o.refresh_from_db()
        self.assertEqual(o.status, "EXPIRED")

    def test_part_history_leaves_out_work_order_sampling_counters(self):
        from Tracker.models import QualityReports, SamplingRuleSet, SamplingTriggerState
        from Tracker.services.mes.part_history import _related_objects
        r = QualityReports.objects.create(tenant=self.tenant_a, part=self.part, step=self.step, status="FAIL")
        rs = SamplingRuleSet.objects.create(tenant=self.tenant_a, name="RS74b", part_type=self.part.part_type,
                                            process=self.wo.process, step=self.step)
        SamplingTriggerState.objects.create(tenant=self.tenant_a, ruleset=rs, work_order=self.wo, step=self.step,
                                            triggered_by=r)
        models = {m.__name__ for m, _ in _related_objects(self.part)}
        self.assertIn("QualityReports", models)
        self.assertNotIn("SamplingTriggerState", models)


class RefusedHandOffTests(TenantContextMixin, VectorTestCase):

    def test_a_hand_off_the_repeat_visit_rule_refuses_answers_409(self):
        from Tracker.services.mes.step_gates import set_gates_from_flags
        tenant = Tenant.objects.create(name="Hand74b", slug="hand74b", tier="PRO")
        self.set_tenant_context(tenant)
        User = get_user_model()
        qa, op, op2 = (User.objects.create_user(username=n, email=f"{n}@h.test", password="x", tenant=tenant)
                       for n in ("qa74b", "op74b", "op274b"))
        for u, codes in ((qa, ("reassign_stepexecution", "view_stepexecution", "full_tenant_access")),
                         (op, ("add_substepcompletion",)), (op2, ("add_substepcompletion",))):
            g = TenantGroup.objects.create(tenant=tenant, name=f"g-{u.username}", is_custom=True)
            g.permissions.add(*Permission.objects.filter(codename__in=codes))
            UserRole.objects.create(user=u, group=g)
        pt = PartTypes.objects.create(tenant=tenant, name="Pt74c")
        proc = Processes.objects.create(tenant=tenant, name="P74c", part_type=pt)
        step = Steps.objects.create(tenant=tenant, part_type=pt, name="Check74c", step_type="TASK")
        set_gates_from_flags(step, revisit_assignment="DIFFERENT")
        wo = WorkOrder.objects.create(tenant=tenant, ERP_id="WO-74c", process=proc,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=1)
        part = Parts.objects.create(tenant=tenant, ERP_id="P-74c", part_type=pt, work_order=wo, step=step)
        StepExecution.objects.create(tenant=tenant, part=part, step=step, visit_number=1, assigned_to=op2,
                                     status="COMPLETED", completed_by=op2, started_at=timezone.now(),
                                     exited_at=timezone.now())
        visit = StepExecution.objects.create(tenant=tenant, part=part, step=step, visit_number=2,
                                             assigned_to=op, status="IN_PROGRESS", started_at=timezone.now())
        c = APIClient()
        c.force_authenticate(user=qa)
        c.credentials(HTTP_X_TENANT_ID=str(tenant.id))
        r = c.post(f"/api/StepExecutions/{visit.id}/reassign/", {"to": op2.id, "reason": "cover"}, format="json")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json()["code"], "revisit_rule")
        visit.refresh_from_db()
        self.assertEqual(visit.assigned_to_id, op.id)
