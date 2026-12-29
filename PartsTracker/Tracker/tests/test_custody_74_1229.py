"""Custody round 1 and the tenancy confirming round: a hand-off applies the step's
repeat-visit rule, and its training only where the gate is on; a location's name can't be
another's code; moves are matched by location id, so a rename keeps its history; deleting
a location that has held stock says so; a rework rollback is audited; first-time SSO
sign-up assigns the admin preset; an email longer than a username is refused; a chat
session is filed in the working tenant."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.utils import timezone

from Tracker.models import (
    Parts, PartTypes, Processes, StepExecution, Steps, StorageLocation, Tenant, TenantGroup,
    UserRole, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantContextMixin, TenantTestCase, VectorTestCase


class HandOffGateTests(TenantContextMixin, VectorTestCase):

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Hand74", slug="hand74", tier="PRO")
        self.set_tenant_context(self.tenant)
        User = get_user_model()
        mk = lambda n: User.objects.create_user(username=n, email=f"{n}@h74.test", password="x",  # noqa: E731
                                                tenant=self.tenant)
        self.lead, self.op, self.op2 = mk("lead74"), mk("op74"), mk("op274")
        self._grant(self.lead, "reassign_stepexecution", "override_training_gate", "add_substepcompletion")
        self._grant(self.op, "add_substepcompletion", "reassign_stepexecution")   # hand-off, no override
        self._grant(self.op2, "add_substepcompletion")
        pt = PartTypes.objects.create(tenant=self.tenant, name="Pt74")
        proc = Processes.objects.create(tenant=self.tenant, name="P74", part_type=pt)
        self.step = Steps.objects.create(tenant=self.tenant, part_type=pt, name="Inspect74", step_type="TASK")
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-74", process=proc,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=1)
        self.part = Parts.objects.create(tenant=self.tenant, ERP_id="P-74", part_type=pt, work_order=wo,
                                         step=self.step)

    def _grant(self, user, *codes):
        g = TenantGroup.objects.create(tenant=self.tenant, name=f"g-{user.username}", is_custom=True)
        g.permissions.add(*Permission.objects.filter(codename__in=codes))
        UserRole.objects.create(user=user, group=g)
        user.clear_permission_cache(self.tenant)

    def _second_visit(self):
        """op2 worked visit 1; op holds visit 2."""
        StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.step, visit_number=1,
                                     assigned_to=self.op2, status="COMPLETED", completed_by=self.op2,
                                     started_at=timezone.now(), exited_at=timezone.now())
        return StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.step, visit_number=2,
                                            assigned_to=self.op, status="IN_PROGRESS", started_at=timezone.now())

    def test_a_hand_off_applies_the_repeat_visit_rule(self):
        from Tracker.services.mes.in_flight import hand_off_candidates
        from Tracker.services.mes.lifecycle import RevisitRefused, reassign_execution
        from Tracker.services.mes.step_gates import set_gates_from_flags
        set_gates_from_flags(self.step, revisit_assignment="DIFFERENT")
        visit2 = self._second_visit()
        refusal = {c.user_id: c.revisit_refusal for c in hand_off_candidates(visit2)}
        self.assertTrue(refusal[self.op2.id])
        with self.assertRaises(RevisitRefused):
            reassign_execution(visit2, by=self.op, to=self.op2, reason="cover")   # no override: refused
        reassign_execution(visit2, by=self.lead, to=self.op2, reason="only one trained")
        visit2.refresh_from_db()
        self.assertEqual(visit2.assigned_to_id, self.op2.id)
        self.assertIn("revisit_override", visit2.training_authorization)

    def test_training_is_not_enforced_where_the_gate_is_off(self):
        from Tracker.models import TrainingRequirement, TrainingType
        from Tracker.services.mes.lifecycle import reassign_execution
        from Tracker.services.mes.step_gates import floor_rows, set_step_gates
        set_step_gates(self.step, [r for r in floor_rows() if r["gate"] != "training_not_authorized"])
        tt = TrainingType.objects.create(tenant=self.tenant, name="Lap74")
        TrainingRequirement.objects.create(tenant=self.tenant, training_type=tt, step=self.step)
        ex = StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.step,
                                          assigned_to=self.op, status="IN_PROGRESS", started_at=timezone.now())
        reassign_execution(ex, by=self.lead, to=self.op2, reason="cover")
        ex.refresh_from_db()
        self.assertEqual(ex.assigned_to_id, self.op2.id)
        self.assertNotIn("override", ex.training_authorization)
        self.assertFalse(ex.training_authorization["training_gate"])

    def test_closing_open_visits_is_audited(self):
        from auditlog.models import LogEntry
        from Tracker.services.mes.parts import close_open_visits
        ex = StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.step,
                                          assigned_to=self.op, status="IN_PROGRESS", started_at=timezone.now())
        self.assertEqual(close_open_visits(self.part, "ROLLED_BACK"), [ex.id])
        ex.refresh_from_db()
        self.assertEqual(ex.status, "ROLLED_BACK")
        self.assertIsNotNone(ex.exited_at)
        self.assertTrue(LogEntry.objects.get_for_object(ex).filter(action=LogEntry.Action.UPDATE).exists())


class LocationTests(TenantTestCase):

    def _lot(self, n, **kw):
        from Tracker.models import Material, MaterialLot
        m = Material.objects.create(tenant=self.tenant_a, name=f"Shim {n}")
        return MaterialLot.objects.create(
            tenant=self.tenant_a, material=m, lot_number=n, quantity=Decimal("5"),
            quantity_remaining=Decimal(kw.pop("remaining", "5")), unit_of_measure="EA",
            received_date=timezone.localdate(), received_by=self.user_a, status=kw.pop("status", "ACCEPTED"), **kw)

    def test_a_name_cant_be_another_locations_code(self):
        from Tracker.services.mes.locations import label_clash
        StorageLocation.objects.create(tenant=self.tenant_a, name="Aisle 1", code="A1")
        self.assertTrue(label_clash(self.tenant_a, name="A1"))
        self.assertTrue(label_clash(self.tenant_a, code="aisle 1"))
        self.assertIsNone(label_clash(self.tenant_a, name="Bin 7", code="B7"))

    def test_a_rename_keeps_the_move_history_and_a_reused_name_doesnt_inherit_it(self):
        from Tracker.services.mes.locations import location_contents, move_lot
        rack = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 74")
        move_lot(self._lot("L74"), to=rack, user=self.user_a, reason="put away")
        StorageLocation.objects.filter(pk=rack.pk).update(name="Rack 74 renamed")
        fresh = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 74")
        self.assertEqual([m["direction"] for m in location_contents(self.tenant_a, rack.pk)["moves"]], ["IN"])
        self.assertEqual(location_contents(self.tenant_a, fresh.pk)["moves"], [])

    def test_deleting_a_location_that_has_held_stock_says_so(self):
        from Tracker.services.mes.locations import delete_refusal
        rack = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 74b")
        self.assertIsNone(delete_refusal(rack))
        self._lot("L74b", location=rack, remaining="0", status="CONSUMED")
        self.assertEqual(delete_refusal(rack), "Rack 74b has held stock; make it inactive instead.")

    def test_archiving_by_patch_reads_the_same_refusal(self):
        rack = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 74c")
        self._lot("L74c", location=rack, remaining="0", status="CONSUMED")
        from Tracker.serializers.mes_standard import StorageLocationSerializer
        s = StorageLocationSerializer(rack, data={"archived": True}, partial=True,
                                      context={"request": mock.Mock(tenant=self.tenant_a, user=self.user_a)})
        self.assertFalse(s.is_valid())
        self.assertEqual(s.errors["archived"], ["Rack 74c has held stock; make it inactive instead."])


class TenancyConfirmTests(TenantTestCase):

    def test_first_time_sso_sign_up_gets_the_admin_preset(self):
        from Tracker.adapters import TenantSocialAccountAdapter
        from Tracker.services.core.user import preset_group
        user = get_user_model().objects.create_user(username="sso74@x.test", email="sso74@x.test",
                                                    tenant=self.tenant_a)
        request = mock.Mock(_created_tenant=True)
        TenantSocialAccountAdapter()._assign_default_groups(request, user, self.tenant_a, mock.Mock())
        self.assertTrue(UserRole.objects.filter(user=user, group=preset_group(self.tenant_a, "tenant_admin")).exists())

    def test_an_email_longer_than_a_username_is_refused(self):
        from Tracker.services.core.user import EMAIL_MAX, EMAIL_TOO_LONG, email_refusal
        self.assertEqual(email_refusal("a" * (EMAIL_MAX - 11) + "@example.com"), EMAIL_TOO_LONG)
        self.assertIsNone(email_refusal("fine74@example.com"))

    def test_a_chat_session_is_filed_in_the_working_tenant(self):
        from Tracker.models.dms import ChatSession
        from Tracker.viewsets.dms import ChatSessionViewSet
        serializer = mock.Mock()
        view = ChatSessionViewSet()
        view.request = mock.Mock(user=self.user_a, tenant=self.tenant_b)
        view.perform_create(serializer)
        serializer.save.assert_called_once_with(user=self.user_a, tenant=self.tenant_b)
        self.assertNotIn("save", ChatSession.__dict__)   # no home-tenant fallback
