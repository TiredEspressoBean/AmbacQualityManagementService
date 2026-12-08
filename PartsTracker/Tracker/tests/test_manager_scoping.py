"""Every tenant-scoped model's `objects` is scoped — at runtime, and by construction.

A custom manager that overrode `get_queryset` without calling `super()` built a fresh,
UNSCOPED queryset: `Equipments.objects`, `LifeTracking.objects` and
`CalibrationRecord.objects` read every tenant's rows (found 2026-12-08), while call sites
and comments trusted them to auto-scope — a planner could put a task on another tenant's
machine, an operator bind another tenant's gauge to a reading.

- the runtime checks cover every concrete SecureModel: its `objects` is a SecureManager,
  raises without a tenant context, and its default/base manager is an unscoped one (what
  Django internals use, as SecureModel intends); a row of tenant B is invisible from A
  for a representative set;
- the AST lint fails on any SecureManager subclass whose `get_queryset` doesn't build on
  `super().get_queryset()`, so the next custom manager can't repeat it;
- the two exposed paths are pinned end to end.
"""
import ast
import os

from django.apps import apps
from django.test import TestCase

from Tracker.models.core import SecureManager, SecureModel, TenantContextRequired, UnscopedSecureManager
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_measurement_blocks_out_of_service_equipment import (
    OutOfServiceEquipmentBlocksMeasurementTests as _GaugeFixture,
)
from Tracker.utils.tenant_context import reset_current_tenant, set_current_tenant_id


def _secure_models():
    return [m for m in apps.get_models() if issubclass(m, SecureModel)]


class EveryModelIsScopedTests(TestCase):

    def test_objects_is_a_secure_manager(self):
        bad = [m.__name__ for m in _secure_models() if not isinstance(m.objects, SecureManager)]
        self.assertFalse(bad, f"`objects` isn't a SecureManager: {bad}")

    def test_objects_raises_without_a_tenant(self):
        token = set_current_tenant_id(None)
        try:
            unscoped = []
            for m in _secure_models():
                try:
                    m.objects.all().exists()
                except TenantContextRequired:
                    continue
                unscoped.append(m.__name__)
        finally:
            reset_current_tenant(token)
        self.assertFalse(unscoped, f"`objects` read without a tenant context: {unscoped}")

    def test_django_internals_use_an_unscoped_manager(self):
        """SecureModel points the default and base managers at `unscoped`; a concrete
        Meta that doesn't carry that made the raising `objects` Django's default."""
        bad = [f"{m.__name__} (default={m._default_manager.name}, base={m._base_manager.name})"
               for m in _secure_models()
               if not isinstance(m._default_manager, UnscopedSecureManager)
               or not isinstance(m._base_manager, UnscopedSecureManager)]
        self.assertFalse(bad, f"default/base manager isn't unscoped: {bad}")


class CrossTenantRowsInvisibleTests(TenantTestCase):
    """A tenant-B row can't be read through `objects` from tenant A."""

    def test_b_rows_are_not_seen_from_a(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import (
            CalibrationRecord, Companies, Equipments, LifeLimitDefinition, LifeTracking, MaterialLot,
            Parts, PartTypes, WorkOrder,
        )
        from datetime import date
        b = self.tenant_b
        rows = {}
        rows[Equipments] = Equipments.all_tenants.create(tenant=b, name="B-machine")
        rows[Companies] = Companies.all_tenants.create(tenant=b, name="B-co", description="")
        pt = PartTypes.all_tenants.create(tenant=b, name="B-part")
        rows[PartTypes] = pt
        rows[WorkOrder] = WorkOrder.all_tenants.create(tenant=b, ERP_id="B-WO", quantity=1)
        rows[Parts] = Parts.all_tenants.create(tenant=b, ERP_id="B-P1", part_type=pt)
        rows[MaterialLot] = MaterialLot.all_tenants.create(
            tenant=b, lot_number="B-LOT", quantity=1, quantity_remaining=1, unit_of_measure="EA",
            status="ACCEPTED", received_date=date.today(), received_by=self.user_b)
        rows[CalibrationRecord] = CalibrationRecord.all_tenants.create(
            tenant=b, equipment=rows[Equipments], calibration_date=date.today(),
            due_date=date.today(), result=CalibrationRecord.CalibrationResult.PASS)
        definition = LifeLimitDefinition.all_tenants.create(tenant=b, name="Cycles", unit="CYCLES",
                                                            unit_label="cycles")
        rows[LifeTracking] = LifeTracking.all_tenants.create(
            tenant=b, definition=definition, override_reason="",
            content_type=ContentType.objects.get_for_model(Equipments), object_id=str(rows[Equipments].pk))
        token = set_current_tenant_id(self.tenant_a.id)
        try:
            seen = [model.__name__ for model, row in rows.items()
                    if model.objects.filter(pk=row.pk).exists()]
        finally:
            reset_current_tenant(token)
        self.assertFalse(seen, f"tenant B rows visible from tenant A: {seen}")


class ReassignForeignMachineTests(TenantTestCase):
    """A planner put a task on ANOTHER tenant's machine: the endpoint's lookup trusted
    `Equipments.objects` to scope."""

    def test_another_tenants_machine_is_unknown(self):
        from django.utils import timezone
        from datetime import timedelta
        from Tracker.models import (
            Equipments, Parts, PartTypes, ScheduledTask, ScheduleResult, Steps,
        )
        a = self.tenant_a
        token = set_current_tenant_id(a.id)
        try:
            pt = PartTypes.objects.create(tenant=a, name="A-part")
            step = Steps.objects.create(tenant=a, part_type=pt, name="Turn", step_type="TASK")
            part = Parts.objects.create(tenant=a, ERP_id="A-P1", part_type=pt, step=step)
            now = timezone.now()
            sched = ScheduleResult.objects.create(tenant=a, horizon_start=now,
                                                  horizon_end=now + timedelta(days=5), is_active=True)
            task = ScheduledTask.objects.create(tenant=a, schedule=sched, part=part, step=step,
                                                start_time=now, end_time=now + timedelta(hours=1))
        finally:
            reset_current_tenant(token)
        foreign = Equipments.all_tenants.create(tenant=self.tenant_b, name="B-CNC", is_schedulable=True)
        self.authenticate_superuser(a)
        r = self.client.post(f"/api/ScheduledTasks/{task.id}/reassign-machine/",
                             {"machine_id": str(foreign.id)}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        task.refresh_from_db()
        self.assertIsNone(task.machine_id)


class ExportContextCommandTests(TenantTestCase):
    """`manage.py export_context` built a report's context with no tenant context: once
    `Equipments.objects` scoped, the calibration-due report raised from the CLI."""

    def test_a_scoped_report_builds_in_the_users_tenant(self):
        from io import StringIO
        from django.core.management import call_command
        token = set_current_tenant_id(None)
        try:
            call_command("export_context", "calibration_due", "--user-id", str(self.user_a.id),
                         stdout=StringIO())
        finally:
            reset_current_tenant(token)


class ForeignGaugeTests(_GaugeFixture):
    """An operator capture bound ANOTHER tenant's gauge to a reading: its lookup trusted
    `Equipments.objects` to scope (the comment said a foreign id resolves to None)."""

    def test_another_tenants_gauge_is_not_bound(self):
        from Tracker.models import Equipments, StepExecutionMeasurement, Tenant
        from Tracker.services.dwi.operator_capture import _handle_measurement
        other = Tenant.objects.create(name="Other", slug="other-gauge", tier="PRO")
        foreign = Equipments.all_tenants.create(tenant=other, name="Their micrometer")
        _handle_measurement({'kind': 'measurement', 'measurement_definition_id': self.md.pk,
                             'value_numeric': 10.01, 'value_string': '', 'equipment_id': foreign.pk},
                            substep=self.substep, step_execution=self.step_execution, user=self.user)
        reading = StepExecutionMeasurement.objects.filter(step_execution=self.step_execution).first()
        self.assertIsNotNone(reading)
        self.assertIsNone(reading.equipment_id)


class ManagerGetQuerysetLintTests(TestCase):
    """A SecureManager subclass's `get_queryset` builds on `super().get_queryset()`."""

    def test_every_secure_manager_calls_super(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        bad = []
        scanned = 0
        for dirpath, _, files in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root)
            if any(p in rel_dir.split(os.sep) for p in ('tests', 'migrations', '__pycache__')):
                continue
            for fn in files:
                if not fn.endswith('.py'):
                    continue
                path = os.path.join(dirpath, fn)
                with open(path, encoding='utf-8') as fh:
                    tree = ast.parse(fh.read())
                managers = {'SecureManager'}
                classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
                changed = True
                while changed:   # subclasses of subclasses, within the file
                    changed = False
                    for c in classes:
                        if c.name not in managers and any(
                                isinstance(b, ast.Name) and b.id in managers for b in c.bases):
                            managers.add(c.name)
                            changed = True
                for c in classes:
                    if c.name == 'SecureManager' or c.name not in managers:
                        continue
                    scanned += 1
                    for fnode in c.body:
                        if isinstance(fnode, ast.FunctionDef) and fnode.name == 'get_queryset':
                            calls_super = any(
                                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                                and n.func.attr == 'get_queryset'
                                and isinstance(n.func.value, ast.Call)
                                and isinstance(n.func.value.func, ast.Name)
                                and n.func.value.func.id == 'super'
                                for n in ast.walk(fnode))
                            if not calls_super:
                                bad.append(f"{os.path.relpath(path, root)}: {c.name}")
        self.assertGreater(scanned, 3, "the lint found no SecureManager subclasses to check")
        self.assertFalse(bad, "SecureManager subclass whose get_queryset doesn't call "
                              f"super().get_queryset() — it drops the tenant scoping: {bad}")
