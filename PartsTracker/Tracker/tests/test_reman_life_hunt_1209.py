"""Reman and life-tracking hunt, 2026-12-09 (batch 18). Each test failed on the code
before its fix. General cases, not only Ambac's shape.

R1. A quantity-N unpositioned BOM line: each harvested component fills one slot.
R2. A new life-limit version copies live part-type links only (and a new BOM revision,
    live lines only — sibling).
R3. A part added to a running load is in the load (hours counted once).
R4. Shelf life in months or years: dates and limits converted in the definition's unit.
R5. (test_reman) A repair offered at two checks, pre-approved at one, doesn't strand.
R6. A deleted shelf-life definition doesn't apply to new lots.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from Tracker.models import (
    BOM, BOMLine, MaterialLot, Parts, PartTypes, Processes, ProcessStep, StepExecution, Steps,
    Tenant, WorkOrder,
)
from Tracker.models.life_tracking import LifeLimitDefinition, PartTypeLifeLimit
from Tracker.tests.base import TenantContextMixin


class _T(TenantContextMixin, TestCase):
    slug = "rl18"

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="RL18", slug=self.slug, tier="PRO")
        self.set_tenant_context(self.tenant)
        self.user = get_user_model().objects.create_user(
            username=f"{self.slug}-u", email=f"{self.slug}@x.test", password="x",
            tenant=self.tenant)
        self.today = timezone.now().date()


# --- R1 --------------------------------------------------------------------------------------

class SlotsTakeOneComponentEachTests(_T):
    slug = "rl18-slots"

    def setUp(self):
        super().setUp()
        from Tracker.services.reman.core_part import create_core
        t = self.tenant
        self.core_type = PartTypes.objects.create(tenant=t, name="Pump")
        self.plunger = PartTypes.objects.create(tenant=t, name="Plunger", can_recover=True)
        proc = Processes.objects.create(tenant=t, name="Reman", part_type=self.core_type,
                                        status="APPROVED")
        step = Steps.objects.create(tenant=t, part_type=self.core_type, name="Assemble")
        ProcessStep.objects.create(process=proc, step=step, order=1)
        bom = BOM.objects.create(tenant=t, part_type=self.core_type, revision='A',
                                 bom_type='ASSEMBLY', status='RELEASED', is_current_version=True)
        BOMLine.objects.create(tenant=t, bom=bom, component_type=self.plunger,
                               quantity=Decimal(4), source='BUY', line_number=1)
        wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-R1", quantity=1,
                                      workorder_status="IN_PROGRESS", process=proc)
        self.core = create_core(tenant=t, core_number="CORE-R1", core_type=self.core_type,
                                fulfilment_mode='REPAIR_RETURN', status='IN_REBUILD',
                                work_order=wo, step=step, received_date=self.today,
                                received_by=self.user)

    def _harvest(self, grade):
        from Tracker.models import HarvestedComponent
        return HarvestedComponent.objects.create(
            tenant=self.tenant, core=self.core, component_type=self.plunger,
            condition_grade=grade, disassembled_by=self.user)

    def _resolutions(self):
        from Tracker.services.reman.rebuild import resolve_rebuild_plan
        self.core.refresh_from_db()
        return sorted(s.resolution for s in resolve_rebuild_plan(self.core).slots)

    def test_one_recovered_fills_one_of_four(self):
        self._harvest('A')
        self.assertEqual(self._resolutions(), ['REPLACE_BUY'] * 3 + ['REUSE'])

    def test_a_graded_c_one_is_reconditioned_once(self):
        self._harvest('A')
        self._harvest('C')
        self.assertEqual(self._resolutions(), ['RECONDITION', 'REPLACE_BUY', 'REPLACE_BUY', 'REUSE'])


# --- R2 --------------------------------------------------------------------------------------

class VersionCopiesLiveLinksTests(_T):
    slug = "rl18-links"

    def test_an_archived_part_type_link_isnt_revived(self):
        from Tracker.services.life_tracking.life_limit_definition import (
            create_new_life_limit_definition_version,
        )
        t = self.tenant
        d = LifeLimitDefinition.objects.create(tenant=t, name="Cycles", unit="cycles",
                                               unit_label="Cycles", hard_limit=Decimal(100))
        live_pt = PartTypes.objects.create(tenant=t, name="Valve")
        gone_pt = PartTypes.objects.create(tenant=t, name="Old valve")
        PartTypeLifeLimit.objects.create(tenant=t, definition=d, part_type=live_pt)
        PartTypeLifeLimit.objects.create(tenant=t, definition=d, part_type=gone_pt, archived=True)
        new = create_new_life_limit_definition_version(d, user=self.user,
                                                       change_description="limit raised")
        self.assertEqual(list(new.part_type_links.filter(archived=False)
                              .values_list('part_type__name', flat=True)), ["Valve"])
        self.assertEqual(new.part_type_links.count(), 1)

    def test_a_deleted_bom_line_isnt_revived(self):
        from Tracker.services.mes.bom import create_new_bom_version
        t = self.tenant
        assy = PartTypes.objects.create(tenant=t, name="Assy")
        comp = PartTypes.objects.create(tenant=t, name="Comp")
        old = PartTypes.objects.create(tenant=t, name="Dropped")
        bom = BOM.objects.create(tenant=t, part_type=assy, revision='A', bom_type='ASSEMBLY',
                                 status='RELEASED', is_current_version=True)
        BOMLine.objects.create(tenant=t, bom=bom, component_type=comp, quantity=1,
                               source='BUY', line_number=1)
        BOMLine.objects.create(tenant=t, bom=bom, component_type=old, quantity=1,
                               source='BUY', line_number=2, archived=True)
        new = create_new_bom_version(bom, user=self.user, change_description="rev B")
        self.assertEqual(list(new.lines.values_list('component_type__name', flat=True)), ["Comp"])


# --- R3 --------------------------------------------------------------------------------------

class JoinedARunningLoadTests(_T):
    slug = "rl18-load"

    def test_a_part_added_to_a_running_load_is_in_it(self):
        from Tracker.models import BatchExecution
        from Tracker.services.life_tracking.tool_life import in_load
        t = self.tenant
        pt = PartTypes.objects.create(tenant=t, name="Shaft")
        step = Steps.objects.create(tenant=t, part_type=pt, name="Furnace")
        wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-R3", quantity=2,
                                      workorder_status="IN_PROGRESS")
        p = Parts.objects.create(tenant=t, ERP_id="R3-1", part_type=pt, work_order=wo, step=step)
        start = timezone.now() - timedelta(hours=2)
        batch = BatchExecution.objects.create(tenant=t, work_order=wo, step=step,
                                              started_by=self.user)
        BatchExecution.objects.filter(pk=batch.pk).update(started_at=start)
        batch.parts.add(p)
        visit = StepExecution.objects.create(tenant=t, part=p, step=step, visit_number=1,
                                             status="IN_PROGRESS")
        StepExecution.objects.filter(pk=visit.pk).update(started_at=start + timedelta(minutes=30))
        visit.refresh_from_db()
        self.assertTrue(in_load(visit))


# --- R4 and R6 -------------------------------------------------------------------------------

class ShelfLifeUnitsTests(_T):
    slug = "rl18-shelf"

    def _definition(self, unit, limit, archived=False):
        d = LifeLimitDefinition.objects.create(
            tenant=self.tenant, name=f"Shelf {unit}", unit=unit, unit_label=unit.title(),
            is_calendar_based=True, hard_limit=Decimal(limit), archived=archived)
        pt = PartTypes.objects.create(tenant=self.tenant, name=f"Adhesive {unit}")
        PartTypeLifeLimit.objects.create(tenant=self.tenant, definition=d, part_type=pt)
        return pt

    def _lot(self, pt, made_days_ago, expires_days_after=None):
        made = self.today - timedelta(days=made_days_ago)
        return MaterialLot.objects.create(
            tenant=self.tenant, lot_number=f"L-{pt.pk}", material_type=pt,
            received_date=self.today, received_by=self.user, quantity=Decimal(5),
            quantity_remaining=Decimal(5), unit_of_measure="EA", manufacture_date=made,
            expiration_date=(made + timedelta(days=expires_days_after))
            if expires_days_after is not None else None)

    def test_a_supplier_date_past_is_expired_under_a_months_definition(self):
        from Tracker.services.life_tracking import shelf_life
        lot = self._lot(self._definition("months", 12), made_days_ago=400, expires_days_after=300)
        shelf_life.attach_shelf_life(lot)
        with self.assertRaisesMessage(ValueError, "shelf-life expired"):
            shelf_life.assert_lot_usable(lot)

    def test_a_supplier_date_past_is_expired_under_a_years_definition(self):
        from Tracker.services.life_tracking import shelf_life
        lot = self._lot(self._definition("years", 1), made_days_ago=400, expires_days_after=200)
        shelf_life.attach_shelf_life(lot)
        with self.assertRaisesMessage(ValueError, "shelf-life expired"):
            shelf_life.assert_lot_usable(lot)

    def test_the_expiry_mirror_counts_months(self):
        from Tracker.services.life_tracking import shelf_life
        lot = self._lot(self._definition("months", 12), made_days_ago=30)
        shelf_life.attach_shelf_life(lot)
        lot.refresh_from_db()
        self.assertEqual(lot.expiration_date, lot.manufacture_date + timedelta(days=365))
        shelf_life.assert_lot_usable(lot)

    def test_an_extension_is_written_in_months(self):
        from Tracker.services.life_tracking import shelf_life
        lot = self._lot(self._definition("months", 12), made_days_ago=30)
        lt = shelf_life.attach_shelf_life(lot)
        new_date = lot.manufacture_date + timedelta(days=609)
        shelf_life.extend_shelf_life(lot, new_date, "re-tested", approved_by=self.user)
        lt.refresh_from_db()
        self.assertAlmostEqual(float(lt.hard_limit_override), 609 / 30.44, places=1)

    def test_a_deleted_definition_doesnt_apply(self):
        from Tracker.services.life_tracking.shelf_life import resolve_lot_shelf_life_definition
        lot = self._lot(self._definition("days", 90, archived=True), made_days_ago=1)
        self.assertIsNone(resolve_lot_shelf_life_definition(lot))
