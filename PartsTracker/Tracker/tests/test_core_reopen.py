"""Reopen core: a QA Manager undoes a scrap or return made by mistake (user ruling
2026-12-01). The core goes back to the stage it was at before, read from its history."""
from datetime import date

from django.contrib.auth import get_user_model

from Tracker.models import (
    Companies, CustomerShipment, PartsStatus, PartTypes, RecordEdit, WorkOrder,
)
from Tracker.services.reman.core import reopen_core, scrap_core
from Tracker.services.reman.core_part import create_core
from Tracker.tests.base import TenantTestCase


class CoreReopenTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.core_type = PartTypes.objects.create(tenant=t, name="Injector Core", ID_prefix="INJ")
        self.customer = Companies.objects.create(tenant=t, name="Fleet Co")
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-REOPEN", quantity=1,
                                           workorder_status="IN_PROGRESS")

    def _core(self, status="RECEIVED", work_order=None, number="CORE-R1"):
        return create_core(tenant=self.tenant_a, core_number=number, core_type=self.core_type,
                           received_date=date.today(), received_by=self.user_a,
                           condition_grade="B", status=status, work_order=work_order)

    def _teardown(self, core):
        core.status = "IN_DISASSEMBLY"
        core.save()
        return core

    def test_reopening_a_scrap_restores_the_stage_grade_and_part(self):
        core = self._teardown(self._core(work_order=self.wo))
        scrap_core(core, reason="Thought the body was cracked")
        core.refresh_from_db()
        self.assertEqual((core.status, core.condition_grade), ("SCRAPPED", "SCRAP"))
        reopen_core(core, self.user_a, "It was a casting mark, not a crack")
        core.refresh_from_db()
        core.part.refresh_from_db()
        self.assertEqual((core.status, core.condition_grade), ("IN_DISASSEMBLY", "B"))
        # The scrap note stays; the reopen follows it (walk 2026-12-01).
        self.assertTrue(core.condition_notes.endswith("Reopened: It was a casting mark, not a crack"))
        self.assertNotEqual(core.part.part_status, PartsStatus.SCRAPPED)
        edit = RecordEdit.objects.get(object_id=core.id, field_name="status")
        self.assertEqual((edit.old_value, edit.new_value), ("SCRAPPED", "IN_DISASSEMBLY"))
        self.assertIn("casting mark", edit.reason)

    def test_refusals(self):
        core = self._teardown(self._core())
        scrap_core(core)
        core.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "Say why"):
            reopen_core(core, self.user_a, "  ")
        live = self._core(number="CORE-R2")
        with self.assertRaisesMessage(ValueError, "only a scrapped or returned core"):
            reopen_core(live, self.user_a, "why not")
        # Received straight into scrap: nothing earlier on record.
        born_scrapped = self._core(status="SCRAPPED", number="CORE-R3")
        with self.assertRaisesMessage(ValueError, "earlier stage isn't on record"):
            reopen_core(born_scrapped, self.user_a, "mistake")

    def test_a_core_that_left_on_a_shipment_is_refused(self):
        core = self._core(number="CORE-R4")
        core.status = "REBUILT"
        core.save()
        core.status = "RETURNED"
        core.save()
        shipment = CustomerShipment.objects.create(tenant=self.tenant_a, customer=self.customer)
        core.part.customer_shipment = shipment
        core.part.save(update_fields=["customer_shipment"])
        with self.assertRaisesMessage(ValueError, "Void the shipment first"):
            reopen_core(core, self.user_a, "wrong unit")

    def test_the_order_its_scrap_closed_reopens_with_it(self):
        # Scrapping the only core on a cores-only order cancels the order: undoing the
        # scrap undoes that too (ruling 2026-12-01).
        core = self._teardown(self._core(work_order=self.wo, number="CORE-R5"))
        scrap_core(core)
        self.wo.refresh_from_db()
        self.assertEqual((self.wo.workorder_status, self.wo.auto_closed_by_id),
                         ("CANCELLED", core.part_id))
        core.refresh_from_db()
        reopen_core(core, self.user_a, "Scrapped the wrong unit")
        self.wo.refresh_from_db()
        self.assertEqual((self.wo.workorder_status, self.wo.auto_closed_by_id, self.wo.true_completion),
                         ("IN_PROGRESS", None, None))
        self.assertTrue(RecordEdit.objects.filter(object_id=self.wo.id, field_name="workorder_status",
                                                  new_value="IN_PROGRESS").exists())

    def test_a_core_on_an_order_closed_otherwise_is_refused(self):
        core = self._teardown(self._core(work_order=self.wo, number="CORE-R7"))
        other = self._core(number="CORE-R8")
        scrap_core(core)
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="CANCELLED",
                                                       auto_closed_by=other.part)
        core.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "closed order"):
            reopen_core(core, self.user_a, "mistake")

    def test_only_a_qa_manager_reopens_through_the_api(self):
        from Tracker.presets import GROUP_PRESETS
        core = self._teardown(self._core(number="CORE-R6"))
        scrap_core(core)
        url = f"/api/Cores/{core.id}/reopen/"
        for i, (role, code) in enumerate((("Operator", 403), ("QA Manager", 200))):
            user = get_user_model().objects.create_user(
                username=f"reopen-{i}", email=f"reopen{i}@t.test", password="x", tenant=self.tenant_a)
            perms = next(p['permissions'] for p in GROUP_PRESETS.values() if p['name'] == role)
            self.grant_tenant_permissions(user, self.tenant_a, list(perms))
            self.authenticate_as(user, self.tenant_a)
            if code == 200:
                self.assertEqual(self.client.post(url, {"reason": ""}, format="json").status_code, 400)
            r = self.client.post(url, {"reason": "scrapped the wrong one"}, format="json")
            self.assertEqual(r.status_code, code, (role, r.content))
        core.refresh_from_db()
        self.assertEqual(core.status, "IN_DISASSEMBLY")
