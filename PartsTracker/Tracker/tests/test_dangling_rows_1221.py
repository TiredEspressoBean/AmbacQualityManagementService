"""The demo wipe leaves nothing pointing at a row it deleted, and purge_dangling_rows
clears what earlier wipes left."""
import io

from django.core.management import call_command
from django.db import connection

from Tracker.models import Equipments, Parts, PartsStatus, PartTypes, StepExecution, Steps
from Tracker.models.qms import StepExecutionEquipment
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class DanglingRowsTests(TenantTestCase):

    def _linked_visit(self, tenant, name):
        with tenant_context(tenant.id):
            pt = PartTypes.objects.create(tenant=tenant, name=f"PT {name}")
            step = Steps.objects.create(tenant=tenant, part_type=pt, name=f"Step {name}")
            part = Parts.objects.create(tenant=tenant, ERP_id=f"P-{name}", part_type=pt,
                                        step=step, part_status=PartsStatus.IN_PROGRESS)
            visit = StepExecution.objects.create(tenant=tenant, part=part, step=step)
            machine = Equipments.objects.create(tenant=tenant, name=f"M-{name}")
            return StepExecutionEquipment.objects.create(step_execution=visit, equipment=machine,
                                                         role="PRODUCTION")

    def test_the_demo_wipe_takes_a_visits_equipment_links_with_it(self):
        from Tracker.management.commands.seed_demo import Command
        mine = self._linked_visit(self.tenant_a, "a")
        theirs = self._linked_visit(self.tenant_b, "b")
        with tenant_context(self.tenant_a.id):
            Command(stdout=io.StringIO())._clear_tenant_data_inner(self.tenant_a)
        self.assertFalse(StepExecutionEquipment.objects.filter(pk=mine.pk).exists())
        self.assertTrue(StepExecutionEquipment.objects.filter(pk=theirs.pk).exists())

    def test_purge_removes_links_left_by_an_earlier_wipe(self):
        link = self._linked_visit(self.tenant_a, "old")
        keep = self._linked_visit(self.tenant_a, "live")
        with connection.cursor() as cur:   # as the wipe did: delete the visit, FKs off
            cur.execute("SET session_replication_role = 'replica';")
            cur.execute('DELETE FROM "Tracker_stepexecution" WHERE id = %s', [link.step_execution_id])
            cur.execute("SET session_replication_role = 'origin';")
        out = io.StringIO()
        call_command("purge_dangling_rows", stdout=out)
        self.assertTrue(StepExecutionEquipment.objects.filter(pk=link.pk).exists())  # counted only
        self.assertIn("StepExecutionEquipment orphaned by step_execution: 1", out.getvalue())
        call_command("purge_dangling_rows", "--apply", stdout=io.StringIO())
        self.assertFalse(StepExecutionEquipment.objects.filter(pk=link.pk).exists())
        self.assertTrue(StepExecutionEquipment.objects.filter(pk=keep.pk).exists())

    def test_archived_current_rows_are_counted_never_changed(self):
        from Tracker.models import BOM
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT bom")
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=pt, revision="A", archived=True)
        for args in ((), ("--apply",)):
            out = io.StringIO()
            call_command("purge_dangling_rows", *args, stdout=out)
            self.assertIn("BOM archived but still current (count only): 1", out.getvalue())
        bom.refresh_from_db()
        self.assertTrue(bom.is_current_version)
