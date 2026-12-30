"""Work at a vendor is fixed in time, like running work: an assembly with a part out at a
vendor, pegged after a component work order still in work, must still plan — the peg
can't move a start that is a fact (it made the whole tenant's solve INFEASIBLE)."""
from datetime import timedelta

from django.test import TestCase

from Tracker.models import (
    Companies, Equipments, OutsideProcessShipment, Parts, PartsStatus, Processes, ProcessStep, StepExecution,
    Steps, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.test_scheduling_ops_83_1230 import MORNING, _Solving


class VendorPartUnderAPeggedAssemblyTests(_Solving, TestCase):

    def test_an_assembly_with_a_part_at_a_vendor_still_plans(self):
        Equipments.objects.filter(pk=self.machine.pk).update(runs_unattended=True)
        vendor = Companies.objects.create(tenant=self.tenant, name="Plater 85")
        plate = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Plate85", step_type="TASK",
                                     is_outside_process=True, outside_supplier=vendor,
                                     outside_process_lead_days=2)
        assembly = Processes.objects.create(tenant=self.tenant, name="Asm85", part_type=self.pt)
        ProcessStep.objects.create(process=assembly, step=plate, order=1)
        parent = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-85asm", quantity=1, process=assembly,
                                          workorder_status=WorkOrderStatus.IN_PROGRESS)
        out = Parts.objects.create(tenant=self.tenant, ERP_id="ASM85-1", part_type=self.pt, work_order=parent,
                                   step=plate, part_status=PartsStatus.AT_OUTSIDE_PROCESS)
        shipment = OutsideProcessShipment.objects.create(tenant=self.tenant, supplier=vendor, step=plate,
                                                         status="SENT", shipped_at=MORNING - timedelta(days=1))
        StepExecution.objects.create(tenant=self.tenant, part=out, step=plate, status="IN_PROGRESS",
                                     started_at=MORNING - timedelta(days=1), outside_process_shipment=shipment)
        # A component still in work, pegged to the assembly.
        child = self._wo("WO-85comp")
        WorkOrder.objects.filter(pk=child.work_order_id).update(pegged_to_workorder=parent)
        self._solve(MORNING)   # asserts it planned
