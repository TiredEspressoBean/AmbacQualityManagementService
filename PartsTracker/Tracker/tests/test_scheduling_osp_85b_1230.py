"""85b: work at a vendor needs nobody here. A part out on a SENT shipment has an open,
started visit — whoever recorded the shipment holds it — but Dispatch keeps nobody on its
row, nobody is booked busy for it, it isn't in anyone's Resume list, and no board edit
moves it (running.work_now's AT_VENDOR, read by edits.task_refusal)."""
from datetime import timedelta
from unittest import mock

from django.test import TestCase

from Tracker.models import (
    Companies, OutsideProcessShipment, Parts, PartsStatus, Processes, ProcessStep, ScheduledTask, StepExecution,
    Steps, StepTiming, WorkOrder, WorkOrderStatus,
)
from Tracker.tests.test_scheduling_ops_83_1230 import MORNING, _Solving


class WorkAtAVendorNeedsNobodyTests(_Solving, TestCase):

    def setUp(self):
        super().setUp()
        vendor = Companies.objects.create(tenant=self.tenant, name="Plater 85b")
        self.plate = Steps.objects.create(tenant=self.tenant, part_type=self.pt, name="Plate85b", step_type="TASK",
                                          is_outside_process=True, outside_supplier=vendor,
                                          outside_process_lead_days=2)
        # A timing on the vendor step: read as crewed, it books its shipper for 10 hours.
        StepTiming.objects.create(tenant=self.tenant, step=self.plate, cycle_time_minutes=600)
        process = Processes.objects.create(tenant=self.tenant, name="Out85b", part_type=self.pt)
        ProcessStep.objects.create(process=process, step=self.plate, order=1)
        wo = WorkOrder.objects.create(tenant=self.tenant, ERP_id="WO-85b", quantity=1, process=process,
                                      workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.out = Parts.objects.create(tenant=self.tenant, ERP_id="OUT85b-1", part_type=self.pt, work_order=wo,
                                        step=self.plate, part_status=PartsStatus.AT_OUTSIDE_PROCESS)
        shipment = OutsideProcessShipment.objects.create(tenant=self.tenant, supplier=vendor, step=self.plate,
                                                         status="SENT")
        OutsideProcessShipment.objects.filter(pk=shipment.pk).update(shipped_at=MORNING - timedelta(hours=1))
        StepExecution.objects.create(tenant=self.tenant, part=self.out, step=self.plate, status="IN_PROGRESS",
                                     assigned_to=self.op, started_at=MORNING - timedelta(hours=1),
                                     outside_process_shipment=shipment)

    def test_dispatch_keeps_nobody_on_a_part_at_a_vendor(self):
        from Tracker.services.scheduling.dispatch import dispatch_operators
        self._solve(MORNING)
        with mock.patch("django.utils.timezone.now", return_value=MORNING + timedelta(minutes=5)):
            dispatch_operators(self.tenant)
        row = ScheduledTask.objects.get(schedule__is_active=True, part=self.out, step=self.plate)
        self.assertIsNone(row.assigned_operator_id)

    def test_no_board_edit_moves_it(self):
        """Drag, machine, operator, merge: each refused with the vendor's reason. Undo of an
        edit that touched it leaves it where it is."""
        from Tracker.models import ScheduleEdit, StepEquipmentAffinity
        from Tracker.services.scheduling.edits import undo_last
        from Tracker.services.scheduling.manual_move import (
            MoveRejected, move_task, reassign_machine, reassign_operator, regroup_batch,
        )
        self._solve(MORNING)
        row = ScheduledTask.objects.get(schedule__is_active=True, part=self.out, step=self.plate)
        before = (row.start_time, row.end_time, row.machine_id, row.assigned_operator_id)
        # The machine is one of the step's, so only the vendor rule can refuse it.
        StepEquipmentAffinity.objects.create(tenant=self.tenant, step=self.plate, equipment=self.machine)
        with mock.patch("django.utils.timezone.now", return_value=MORNING + timedelta(minutes=5)):
            for label, edit in (("drag", lambda: move_task(row, MORNING + timedelta(hours=3))),
                                ("machine", lambda: reassign_machine(row, self.machine)),
                                ("operator", lambda: reassign_operator(row, self.op)),
                                ("merge", lambda: regroup_batch([row], merge=True)),
                                ("split", lambda: regroup_batch([row], merge=False))):
                with self.subTest(label), self.assertRaisesRegex(MoveRejected, "vendor"):
                    edit()
                row.refresh_from_db()
            # An edit recorded before it went out, putting it three hours later: undone, the
            # vendor row stays at its return.
            ScheduleEdit.objects.create(tenant=self.tenant, schedule=row.schedule, kind='move', payload=[{
                'task': str(row.id), 'start_time': (MORNING + timedelta(hours=3)).isoformat(),
                'end_time': (MORNING + timedelta(hours=4)).isoformat(), 'is_pinned': True,
                'machine': None, 'operator': self.op.id, 'operator_pinned': True}])
            undo_last(row.schedule)
        row.refresh_from_db()
        self.assertEqual((row.start_time, row.end_time, row.machine_id, row.assigned_operator_id), before)

    def test_nobody_is_booked_busy_for_it(self):
        from Tracker.services.scheduling import data
        from Tracker.services.scheduling.running import running_busy
        busy = running_busy(self.tenant, data.get_step_timings(self.tenant),
                            data.get_step_labor_models(self.tenant), MORNING)
        self.assertNotIn(self.op.id, busy)

    def test_it_isnt_in_the_shippers_resume_list(self):
        from Tracker.services.mes.in_flight import in_flight
        items = in_flight(self.tenant, user=self.op).items
        self.assertNotIn(self.out.id, {i.part_id for i in items})
