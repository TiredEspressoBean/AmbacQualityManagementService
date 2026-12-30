"""84b: a rework split stays on the same part type; the release inbox is release authority
and only ever lists what the caller may see; staging is gated on staging's own permission."""
from Tracker.models import PartTypes, Parts, Processes, ProcessStatus, ProcessStep, Steps, WorkOrder
from Tracker.tests.base import TenantTestCase


class ReworkSplitPartTypeTests(TenantTestCase):

    def test_a_rework_split_onto_another_part_types_process_is_refused(self):
        from Tracker.services.mes.work_order import split_work_order
        pt, other_pt = (PartTypes.objects.create(tenant=self.tenant_a, name=n) for n in ("Inj84b", "Pump84b"))
        s = Steps.objects.create(tenant=self.tenant_a, name="Turn84b", part_type=pt)
        proc = Processes.objects.create(tenant=self.tenant_a, name="P84b", part_type=pt)
        ProcessStep.objects.create(process=proc, step=s, order=1)
        reman = Processes.objects.create(tenant=self.tenant_a, name="R84b", part_type=other_pt,
                                         status=ProcessStatus.APPROVED, is_remanufactured=True)
        ProcessStep.objects.create(process=reman, step=Steps.objects.create(
            tenant=self.tenant_a, name="Re84b", part_type=other_pt), order=1)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-84b", quantity=1, process=proc)
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P84b-1", part_type=pt, work_order=wo, step=s)
        with self.assertRaises(ValueError):
            split_work_order(wo, reason="REWORK", actor=self.user_a, new_erp_id="WO-84b-R",
                             part_ids=[part.id], target_process_id=reman.id)


class ReleaseQueueGateTests(TenantTestCase):

    def test_the_release_inbox_needs_release_authority(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_workorder', 'view_orders', 'view_parts'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.assertEqual(self.client.get("/api/WorkOrders/release_queue/").status_code, 403)


class MarkStagedGateTests(TenantTestCase):

    def test_staging_takes_the_staging_permission_not_work_centre_authoring(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['change_materialstaging', 'view_workcenter',
                                                                   'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/WorkCenters/mark-staged/", {}, format="json")
        self.assertNotEqual(r.status_code, 403, r.content)   # 400 for the missing fields, not refused
