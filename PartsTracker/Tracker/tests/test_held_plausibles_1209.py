"""Held plausibles checked for value, 2026-12-09 (batch 20). Each test failed on the
code before its fix.

H1. Editing a tool (a new equipment version) carries its life count: a die blocked at
    its hard limit, then renamed, passed the start gate with life 0.
H2. Releasing a torn-down core — into rebuild, or to inventory — closes its teardown
    visit (one movement rule); a stranded part relocated by a process change too.
"""
from datetime import date
from decimal import Decimal

from Tracker.models import (
    Equipments, EquipmentType, Processes, ProcessStep, PartTypes, StepEdge, StepExecution,
    Steps, WorkOrder,
)
from Tracker.models.life_tracking import LifeLimitDefinition, LifeTracking
from Tracker.tests.base import TenantTestCase


class ToolLifeFollowsTheToolTests(TenantTestCase):

    def test_a_renamed_die_at_its_limit_is_still_blocked(self):
        from Tracker.services.life_tracking import tool_life
        from Tracker.services.mes.equipment import create_new_equipment_version
        t = self.tenant_a
        die_type = EquipmentType.objects.create(tenant=t, name="Press die")
        die = Equipments.objects.create(tenant=t, name="Die #7", equipment_type=die_type)
        shots = LifeLimitDefinition.objects.create(
            tenant=t, name="Shots", unit="cycles", unit_label="Cycles",
            hard_limit=Decimal(100), equipment_type=die_type)
        LifeTracking.for_object(die, shots, accumulated=Decimal(100))
        self.assertTrue(tool_life.at_hard_limit(die))
        renamed = create_new_equipment_version(die, user=self.user_a,
                                               change_description="Renamed", name="Die #7B")
        self.assertNotEqual(renamed.pk, die.pk)
        self.assertTrue(tool_life.at_hard_limit(renamed))


class ReleaseClosesTheTeardownVisitTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.services.reman.core_part import create_core
        t = self.tenant_a
        self.core_type = PartTypes.objects.create(tenant=t, name="Injector")
        proc = Processes.objects.create(tenant=t, name="Reman", part_type=self.core_type,
                                        status="APPROVED")
        self.strip = Steps.objects.create(tenant=t, part_type=self.core_type, name="Strip")
        self.clean = Steps.objects.create(tenant=t, part_type=self.core_type, name="Clean")
        ProcessStep.objects.create(process=proc, step=self.strip, order=1)
        ProcessStep.objects.create(process=proc, step=self.clean, order=2)
        StepEdge.objects.create(process=proc, from_step=self.strip, to_step=self.clean)
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-H2", quantity=1,
                                           workorder_status="IN_PROGRESS", process=proc)
        self.create_core = create_core

    def _core(self, mode, number):
        core = self.create_core(tenant=self.tenant_a, core_number=number, core_type=self.core_type,
                                fulfilment_mode=mode, status='DISASSEMBLED', work_order=self.wo,
                                step=self.strip, received_date=date.today(),
                                received_by=self.user_a)
        StepExecution.objects.create(tenant=self.tenant_a, part=core.part, step=self.strip,
                                     visit_number=1, status="IN_PROGRESS")
        return core

    def _open_visits(self, core):
        return StepExecution.objects.filter(part=core.part, exited_at__isnull=True)

    def test_into_rebuild(self):
        from Tracker.services.reman.release import release_core_to_rebuild
        core = self._core('REPAIR_RETURN', 'CORE-H2A')
        release_core_to_rebuild(core, self.user_a)
        core.part.refresh_from_db()
        self.assertEqual(core.part.step, self.clean)
        self.assertFalse(self._open_visits(core).filter(step=self.strip).exists())

    def test_to_inventory(self):
        from Tracker.services.reman.release import release_core_to_inventory
        core = self._core('EXCHANGE', 'CORE-H2B')
        release_core_to_inventory(core, self.user_a)
        self.assertFalse(self._open_visits(core).exists())
