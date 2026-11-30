"""Part step-remapping when a WorkOrder migrates to a new process version.

Steps carry a stable `identity_id`. On migration, parts whose step survives
(unchanged → no-op, or modified → ported to the new row) auto-port by identity;
parts stranded at a *removed* step need a RELOCATE / HOLD / SCRAP resolution or
the migration is rejected (`StrandedPartsNeedResolution`).
"""
import uuid

from django.test import TestCase

from Tracker.models import (
    PartTypes,
    Parts,
    PartsStatus,
    Processes,
    ProcessStep,
    Steps,
    Tenant,
    WorkOrder,
    WorkOrderStatus,
)
from Tracker.services.change_control.part_remap import (
    HOLD,
    RELOCATE,
    SCRAP,
    StrandedPartsNeedResolution,
    remap_workorder_parts,
)
from Tracker.services.change_control.process_change import (
    ProcessChangeMigrationDisposition,
    _apply_workorder_migrations,
)
from Tracker.tests.base import TenantContextMixin


class ProcessMigrationRemapTests(TenantContextMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Mig", slug="mig-remap", tier="PRO")
        self.set_tenant_context(self.tenant)
        self.pt = PartTypes.objects.create(tenant=self.tenant, name="Widget")

        self.old_proc = Processes.objects.create(tenant=self.tenant, name="Proc-old", part_type=self.pt)
        self.new_proc = Processes.objects.create(tenant=self.tenant, name="Proc-new", part_type=self.pt)

        self.id_u = uuid.uuid4()  # unchanged
        self.id_m = uuid.uuid4()  # modified
        self.id_r = uuid.uuid4()  # removed

        def mkstep(name, ident):
            return Steps.objects.create(
                tenant=self.tenant, part_type=self.pt, name=name,
                step_type="TASK", identity_id=ident,
            )

        # Unchanged step: the SAME row in both versions.
        self.step_u = mkstep("Unchanged", self.id_u)
        # Modified step: distinct rows sharing an identity_id.
        self.step_m_old = mkstep("Modified", self.id_m)
        self.step_m_new = mkstep("Modified (v2)", self.id_m)
        # Removed step: old version only.
        self.step_r = mkstep("Removed", self.id_r)

        ProcessStep.objects.create(process=self.old_proc, step=self.step_u, order=1)
        ProcessStep.objects.create(process=self.old_proc, step=self.step_m_old, order=2)
        ProcessStep.objects.create(process=self.old_proc, step=self.step_r, order=3)
        ProcessStep.objects.create(process=self.new_proc, step=self.step_u, order=1)
        ProcessStep.objects.create(process=self.new_proc, step=self.step_m_new, order=2)

        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-MIG-1",
            workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=3, process=self.old_proc,
        )

        def mkpart(erp, step):
            return Parts.objects.create(
                tenant=self.tenant, ERP_id=erp, part_type=self.pt,
                work_order=self.wo, step=step, part_status=PartsStatus.IN_PROGRESS,
            )

        self.part_u = mkpart("P-U", self.step_u)
        self.part_m = mkpart("P-M", self.step_m_old)
        self.part_r = mkpart("P-R", self.step_r)

        from django.contrib.auth import get_user_model
        self.user = get_user_model().objects.create_user(
            username="mig-lead", email="lead@mig.test", password="x", tenant=self.tenant)

    def test_ports_modified_leaves_unchanged_flags_removed(self):
        unresolved = remap_workorder_parts(self.wo, self.new_proc, None)

        self.part_u.refresh_from_db()
        self.part_m.refresh_from_db()
        self.assertEqual(self.part_u.step_id, self.step_u.id, "unchanged step is a no-op")
        self.assertEqual(self.part_m.step_id, self.step_m_new.id, "modified step ports to v2")
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["part_id"], str(self.part_r.id))

    def test_a_finished_unit_at_a_removed_step_is_not_stranded(self):
        """Review 2026-11-30: a shipped (or stocked) unit counted as stranded, so its
        SCRAP aborted the migration and its HOLD raised an NCR on a delivered unit."""
        for i, status in enumerate((PartsStatus.SHIPPED, PartsStatus.IN_STOCK,
                                    PartsStatus.AWAITING_PICKUP)):
            Parts.objects.create(tenant=self.tenant, ERP_id=f"P-GONE{i}", part_type=self.pt,
                                 work_order=self.wo, step=self.step_r, part_status=status)
        unresolved = remap_workorder_parts(self.wo, self.new_proc, None)
        self.assertEqual([u["part_id"] for u in unresolved], [str(self.part_r.id)])

    def test_relocate_resolution_moves_part(self):
        resolutions = {
            str(self.part_r.id): {"action": RELOCATE, "target_step_id": str(self.step_u.id)},
        }
        unresolved = remap_workorder_parts(self.wo, self.new_proc, resolutions)

        self.assertEqual(unresolved, [])
        self.part_r.refresh_from_db()
        self.assertEqual(self.part_r.step_id, self.step_u.id)

    def test_relocate_to_step_outside_new_version_rejected(self):
        # step_r is not in the new version — not a valid relocate target.
        resolutions = {
            str(self.part_r.id): {"action": RELOCATE, "target_step_id": str(self.step_r.id)},
        }
        with self.assertRaises(ValueError):
            remap_workorder_parts(self.wo, self.new_proc, resolutions)

    def _visit(self, part, step):
        from Tracker.models import StepExecution
        return StepExecution.objects.create(
            tenant=self.tenant, part=part, step=step, visit_number=1, status="IN_PROGRESS")

    def test_hold_resolution_raises_an_ncr_that_says_why(self):
        """F (ruling 2026-11-30): a held stranded unit is held by an NCR naming the change
        and the removed step, and the visit it was on is ended."""
        from Tracker.services.qms.ncr import open_ncr_for_part
        visit = self._visit(self.part_r, self.step_r)
        remap_workorder_parts(self.wo, self.new_proc, {str(self.part_r.id): {"action": HOLD}},
                              user=self.user, why="process change PCO-0007")

        self.part_r.refresh_from_db()
        self.assertIsNone(self.part_r.step_id)
        self.assertEqual(self.part_r.part_status, PartsStatus.QUARANTINED)
        ncr = open_ncr_for_part(self.part_r)
        self.assertIsNotNone(ncr, "the hold is an NCR, not a bare status")
        self.assertIn("PCO-0007", ncr.description)
        self.assertIn("Removed", ncr.description)
        visit.refresh_from_db()
        self.assertIsNotNone(visit.exited_at, "the visit at the removed step is ended")

    def test_hold_joins_the_open_ncr_a_unit_already_has(self):
        from Tracker.services.qms.ncr import open_ncr_for_part, raise_ncr_for_parts
        first = raise_ncr_for_parts([self.part_r], user=self.user, description="burr on seat")
        remap_workorder_parts(self.wo, self.new_proc, {str(self.part_r.id): {"action": HOLD}},
                              user=self.user)
        self.part_r.refresh_from_db()
        self.assertEqual(open_ncr_for_part(self.part_r).pk, first.pk)

    def test_hold_on_a_unit_in_decided_rework_raises_its_own_ncr(self):
        """An open NCR whose decision is made (rework under way) holds nothing: the held
        unit gets a new NCR naming the change, not a silent join (review 2026-11-30)."""
        from Tracker.services.qms.ncr import open_ncr_for_part
        from Tracker.tests.base import make_disposition
        Parts.objects.filter(pk=self.part_r.pk).update(part_status=PartsStatus.REWORK_IN_PROGRESS)
        decided = make_disposition(tenant=self.tenant, part=self.part_r, step=self.step_r,
                                   disposition_type="REWORK", current_state="IN_PROGRESS")
        self.part_r.refresh_from_db()
        remap_workorder_parts(self.wo, self.new_proc, {str(self.part_r.id): {"action": HOLD}},
                              user=self.user, why="process change PCO-0009")
        self.part_r.refresh_from_db()
        self.assertEqual(self.part_r.part_status, PartsStatus.QUARANTINED)
        ncr = open_ncr_for_part(self.part_r)
        self.assertNotEqual(ncr.pk, decided.ncr_id)
        self.assertIn("PCO-0009", ncr.description)

    def test_a_held_unit_re_pointed_by_the_change_releases_from_its_finished_visit(self):
        """Review 2026-11-30: a held unit whose visit finished at X, re-pointed to X\u2032 by
        the change, found no finished visit at X\u2032 on Release."""
        from django.utils import timezone
        from Tracker.models import StepExecution
        from Tracker.services.mes.part_status import hold_parts, release_parts
        [r] = hold_parts(self.tenant.id, [self.part_m.id], reason="gauge suspect", user=self.user)
        self.assertTrue(r.ok, r.error)
        StepExecution.objects.create(tenant=self.tenant, part=self.part_m, step=self.step_m_old,
                                     visit_number=1, status="COMPLETED",
                                     exited_at=timezone.now())
        remap_workorder_parts(self.wo, self.new_proc, {str(self.part_r.id): {"action": SCRAP}},
                              user=self.user)
        WorkOrder.objects.filter(pk=self.wo.pk).update(process=self.new_proc)
        self.part_m.refresh_from_db()
        self.assertEqual(self.part_m.step_id, self.step_m_new.id)
        [r] = release_parts(self.tenant.id, [self.part_m.id], reason="gauge fine", user=self.user)
        self.assertTrue(r.ok, r.error)
        self.part_m.refresh_from_db()
        # Carried on from the finished visit: past the step (the last one here), not left
        # In Progress at X\u2032 with no visit.
        self.assertEqual(self.part_m.part_status, PartsStatus.COMPLETED)

    def test_scrap_resolution_is_a_scrap_with_its_reason(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import RecordEdit
        visit = self._visit(self.part_r, self.step_r)
        remap_workorder_parts(self.wo, self.new_proc, {str(self.part_r.id): {"action": SCRAP}},
                              user=self.user, why="process change PCO-0007")

        self.part_r.refresh_from_db()
        self.assertIsNone(self.part_r.step_id)
        self.assertEqual(self.part_r.part_status, PartsStatus.SCRAPPED)
        edit = RecordEdit.objects.get(
            content_type=ContentType.objects.get_for_model(Parts), object_id=self.part_r.id,
            field_name="part_status")
        self.assertEqual(edit.new_value, PartsStatus.SCRAPPED)
        self.assertIn("PCO-0007", edit.reason)
        self.assertEqual(edit.edited_by, self.user)
        visit.refresh_from_db()
        self.assertIsNotNone(visit.exited_at)

    def test_migration_rejected_when_stranded_unresolved(self):
        with self.assertRaises(StrandedPartsNeedResolution) as ctx:
            _apply_workorder_migrations(
                old_version=self.old_proc,
                new_version=self.new_proc,
                disposition=ProcessChangeMigrationDisposition.MIGRATE_ALL,
                selected_workorder_ids=[],
                resolutions=None,
            )
        self.assertEqual(len(ctx.exception.stranded), 1)
        self.assertEqual(ctx.exception.stranded[0]["part_id"], str(self.part_r.id))

    def test_impact_analysis_surfaces_portable_and_stranded(self):
        from Tracker.services.change_control.impact_analysis import (
            affected_workorders_with_impact,
        )
        rows = affected_workorders_with_impact(
            target_process=self.old_proc,
            proposed_change_diff={},
            new_process=self.new_proc,
        )
        row = next(r for r in rows if r["wo_id"] == str(self.wo.id))
        self.assertEqual(row["portable_count"], 2)  # unchanged + modified
        self.assertEqual(len(row["stranded"]), 1)
        self.assertEqual(row["stranded"][0]["part_id"], str(self.part_r.id))
