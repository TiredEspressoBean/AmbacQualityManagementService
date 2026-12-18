"""Batch 59 — status meanings in one table per field (2026-12-17). The test below failed
on the code before its change (batch 58's, 855946ff): a reader that spelled "finished"
as COMPLETED alone counted shipped and in-stock units as still at their step.
"""
from Tracker.models import Orders, Parts, PartsStatus, PartTypes, Steps
from Tracker.tests.base import TenantTestCase


class StepDistributionTests(TenantTestCase):

    def test_an_ended_unit_isnt_at_a_step(self):
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        machining = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Machine")
        ship = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Ship")
        order = Orders.objects.create(tenant=self.tenant_a, name="ORD-59", order_status="IN_PROGRESS")
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U-1", part_type=pt, order=order,
                             step=machining, part_status=PartsStatus.IN_PROGRESS)
        for sn, status in (("U-2", PartsStatus.SHIPPED), ("U-3", PartsStatus.IN_STOCK),
                           ("U-4", PartsStatus.SCRAPPED)):
            Parts.objects.create(tenant=self.tenant_a, ERP_id=sn, part_type=pt, order=order,
                                 step=ship, part_status=status)
        rows = {r["name"]: r["count"] for r in order.get_step_distribution()}
        self.assertEqual(rows, {"Machine": 1})
