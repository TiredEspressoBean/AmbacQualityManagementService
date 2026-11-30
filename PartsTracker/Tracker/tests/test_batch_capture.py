"""3a: batch-scope substep capture write path.

A BATCH-scope substep's capture binds to a BatchExecution (not a per-part
StepExecution), which is exactly what seal_batch requires. Before the write
path existed, seal always failed; now a batch capture lands a SubstepCompletion
on the batch and the batch can seal.
"""
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from Tracker.models import (
    BatchExecution,
    MeasurementDefinition,
    MeasurementResult,
    PartsStatus,
    PartTypes,
    Parts,
    Processes,
    ProcessStep,
    QualityReports,
    StepExecutionMeasurement,
    Steps,
    Substep,
    SubstepCompletion,
    Tenant,
    WorkOrder,
    WorkOrderStatus,
)
from Tracker.services.dwi.batch_lifecycle import seal_batch
from Tracker.services.dwi.operator_capture import submit_substep
from Tracker.tests.base import TenantContextMixin, TenantTestCase, VectorTestCase
from Tracker.tests.base import make_disposition


class BatchCaptureWritePathTests(TenantContextMixin, VectorTestCase):
    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(
            name="Batch Cap", slug="batch-cap", tier="PRO"
        )
        self.set_tenant_context(self.tenant)
        User = get_user_model()
        self.user = User.objects.create_user(
            username="op-batch", email="b@b.test", password="x", tenant=self.tenant,
        )
        self.part_type = PartTypes.objects.create(tenant=self.tenant, name="Widget")
        self.process = Processes.objects.create(
            tenant=self.tenant, name="P", part_type=self.part_type,
        )
        self.step = Steps.objects.create(
            tenant=self.tenant, part_type=self.part_type, name="Heat Treat", step_type="TASK",
        )
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        # A required BATCH-scope substep — the once-per-lot capture.
        self.batch_substep = Substep.objects.create(
            tenant=self.tenant, step=self.step, order=0, title="Confirm cycle",
            scope="batch", is_optional=False,
        )
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-BC-1",
            workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=2, process=self.process,
        )
        self.parts = [
            Parts.objects.create(
                tenant=self.tenant, ERP_id=f"P-BC-{i}", part_type=self.part_type,
                work_order=self.wo, step=self.step,
            )
            for i in range(2)
        ]
        self.batch = BatchExecution.objects.create(
            tenant=self.tenant, work_order=self.wo, step=self.step, started_by=self.user,
        )
        self.batch.parts.set(self.parts)

    def test_the_wrong_part_comes_out_of_a_sealed_batch_with_a_reason(self):
        """Corrections #6 (user decision 2026-10-22): no unseal; the part leaves the batch
        and its batch-done work no longer counts for it."""
        from django.utils import timezone
        from Tracker.models import RecordEdit
        from Tracker.services.dwi.batch_lifecycle import remove_part_from_sealed_batch
        wrong = self.parts[1]
        with self.assertRaisesMessage(ValidationError, "isn't sealed"):
            remove_part_from_sealed_batch(batch=self.batch, part=wrong, user=self.user, reason="x")
        self.batch.sealed_at = timezone.now()
        self.batch.save(update_fields=["sealed_at"])
        with self.assertRaisesMessage(ValidationError, "Say why"):
            remove_part_from_sealed_batch(batch=self.batch, part=wrong, user=self.user, reason=" ")
        remove_part_from_sealed_batch(batch=self.batch, part=wrong, user=self.user,
                                      reason="Wrong serial loaded into the furnace")
        self.assertEqual(list(self.batch.parts.all()), [self.parts[0]])
        wrong.refresh_from_db()
        self.assertEqual(wrong.step_id, self.step.id)
        self.assertTrue(RecordEdit.objects.filter(object_id=self.batch.id, field_name="parts",
                                                  old_value="P-BC-1").exists())
        with self.assertRaisesMessage(ValidationError, "isn't in this batch"):
            remove_part_from_sealed_batch(batch=self.batch, part=wrong, user=self.user, reason="again")

    def test_a_half_entered_load_is_drafted_on_the_batch_until_confirmed(self):
        """Batch drafts (2026-11-03): a load's in-progress captures survive walking away,
        read back through the load's capture state, and leave the draft on confirm."""
        from django.utils import timezone
        from Tracker.services.dwi.operator_capture import (
            build_batch_capture_state, save_batch_capture_draft,
        )
        node = str(uuid4())
        save_batch_capture_draft(self.batch, self.batch_substep, {node: True})
        self.batch.refresh_from_db()
        self.assertEqual(build_batch_capture_state(self.batch), {str(self.batch_substep.id): {node: True}})

        per_part = Substep.objects.create(tenant=self.tenant, step=self.step, order=1,
                                          title="Per part", scope="sampled")
        with self.assertRaises(ValidationError):
            save_batch_capture_draft(self.batch, per_part, {node: True})

        submit_substep(substep=self.batch_substep, batch_execution=self.batch, user=self.user,
                       captures=[{"node_id": node, "kind": "attestation", "confirm": True}])
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.capture_draft, {}, "confirmed: no longer work in progress")

        self.batch.sealed_at = timezone.now()
        self.batch.save(update_fields=["sealed_at"])
        with self.assertRaisesMessage(ValidationError, "sealed"):
            save_batch_capture_draft(self.batch, self.batch_substep, {node: False})

    def _attest(self, substep):
        return submit_substep(substep=substep, batch_execution=self.batch, user=self.user,
                              captures=[{"node_id": str(uuid4()), "kind": "attestation", "confirm": True}])

    def test_the_seal_point_seals_on_confirm_and_the_rest_waits_for_complete(self):
        """Three phases (2026-11-03): the substep flagged seals_load closes the load;
        what follows it is done at completion, which is what stamps completed_at."""
        from Tracker.services.dwi.batch_lifecycle import complete_batch, keep_one_seal_point
        from Tracker.services.dwi.operator_capture import save_batch_capture_draft
        self.batch_substep.seals_load = True
        self.batch_substep.save(update_fields=["seals_load"])
        unload = Substep.objects.create(tenant=self.tenant, step=self.step, order=1,
                                        title="Unload and check", scope="batch", is_optional=False)

        self._attest(self.batch_substep)
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.sealed_at, "confirming the seal point seals the load")
        with self.assertRaisesMessage(ValidationError, "loading checks are final"):
            self._attest(self.batch_substep)
        save_batch_capture_draft(self.batch, unload, {"n": True})  # completion phase: open

        with self.assertRaisesMessage(ValidationError, "Unload and check"):
            complete_batch(batch=self.batch, user=self.user)
        self._attest(unload)
        complete_batch(batch=self.batch, user=self.user)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.completed_by, self.user)
        with self.assertRaisesMessage(ValidationError, "complete"):
            self._attest(unload)

        # One seal point per step: flagging another moves it.
        unload.seals_load = True
        unload.save(update_fields=["seals_load"])
        keep_one_seal_point(unload)
        self.batch_substep.refresh_from_db()
        self.assertFalse(self.batch_substep.seals_load)

    def test_unflagged_the_load_seals_with_seal_and_completes_bare(self):
        from Tracker.services.dwi.batch_lifecycle import complete_batch
        with self.assertRaisesMessage(ValidationError, "Seal the load"):
            complete_batch(batch=self.batch, user=self.user)
        self._attest(self.batch_substep)
        seal_batch(batch=self.batch, user=self.user)
        complete_batch(batch=self.batch, user=self.user)
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.completed_at)

    def test_membership_is_corrected_freely_until_the_parts_step_completes(self):
        """User decision 2026-11-03: a forgotten piece goes in, a wrong one comes out, no
        reason needed, while the parts' step is still being worked; recorded."""
        from django.utils import timezone
        from Tracker.models import QuarantineDisposition, StepExecution
        from Tracker.services.dwi.batch_lifecycle import (
            add_parts_to_batch, membership_changes, remove_part_from_batch,
        )
        forgotten = Parts.objects.create(tenant=self.tenant, ERP_id="P-BC-9", part_type=self.part_type,
                                         work_order=self.wo, step=self.step)
        elsewhere = Parts.objects.create(tenant=self.tenant, ERP_id="P-BC-X", part_type=self.part_type,
                                         work_order=self.wo, step=Steps.objects.create(
                                             tenant=self.tenant, part_type=self.part_type, name="Other", step_type="TASK"))
        self.batch.sealed_at = timezone.now()
        self.batch.save(update_fields=["sealed_at"])
        add_parts_to_batch(batch=self.batch, parts=[forgotten], user=self.user)  # running: still open
        self.assertIn(forgotten, self.batch.parts.all())
        with self.assertRaisesMessage(ValidationError, "isn't at"):
            add_parts_to_batch(batch=self.batch, parts=[elsewhere], user=self.user)

        for p in self.parts:
            StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step, status="IN_PROGRESS")
        self.assertEqual(remove_part_from_batch(batch=self.batch, part=self.parts[1], user=self.user), "REMOVED")
        self.assertEqual([(c["serial"], c["change"]) for c in membership_changes(self.batch)],
                         [("P-BC-9", "added"), ("P-BC-1", "removed")])

        # A load contained by a failed cycle holds a newcomer too.
        from Tracker.models import NCR
        NCR.objects.create(tenant=self.tenant, batch_execution=self.batch, step=self.step)
        late = Parts.objects.create(tenant=self.tenant, ERP_id="P-BC-8", part_type=self.part_type,
                                    work_order=self.wo, step=self.step, part_status="IN_PROGRESS")
        add_parts_to_batch(batch=self.batch, parts=[late], user=self.user)
        late.refresh_from_db()
        self.assertEqual(late.part_status, "QUARANTINED")

        # A completed load takes no new parts.
        self.batch.completed_at = timezone.now()
        self.batch.save(update_fields=["completed_at"])
        another = Parts.objects.create(tenant=self.tenant, ERP_id="P-BC-7", part_type=self.part_type,
                                       work_order=self.wo, step=self.step)
        with self.assertRaisesMessage(ValidationError, "complete"):
            add_parts_to_batch(batch=self.batch, parts=[another], user=self.user)

    def test_a_loading_load_started_by_mistake_is_discarded(self):
        """User decision 2026-11-03: a one-part load had no way out. Discard (before seal)
        frees its parts, voids its loading captures, archives it, records it."""
        from django.utils import timezone
        from Tracker.models import BatchExecution, RecordEdit
        from Tracker.services.dwi.batch_lifecycle import (
            assert_no_open_batch_overlap, discard_batch,
        )
        submit_substep(substep=self.batch_substep, batch_execution=self.batch, user=self.user,
                       captures=[{"node_id": str(uuid4()), "kind": "attestation", "confirm": True}])
        discard_batch(batch=self.batch, user=self.user)
        self.assertTrue(BatchExecution.unscoped.get(pk=self.batch.pk).archived)
        self.assertFalse(SubstepCompletion.objects.filter(batch_execution=self.batch, is_voided=False).exists())
        self.assertEqual(RecordEdit.objects.get(object_id=self.batch.id).old_value, "P-BC-0, P-BC-1")
        assert_no_open_batch_overlap(step=self.step, parts=self.parts)  # free for a new load

        sealed = BatchExecution.objects.create(tenant=self.tenant, work_order=self.wo, step=self.step,
                                               started_by=self.user)
        BatchExecution.objects.filter(pk=sealed.pk).update(sealed_at=timezone.now())
        sealed.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "sealed"):
            discard_batch(batch=sealed, user=self.user)

    def test_discard_and_release_puts_the_visits_back_in_the_queue(self):
        """'I shouldn't have started this at all': the parts' visits at this step go
        back unassigned and unstarted, recorded; their visits elsewhere stay."""
        from django.utils import timezone
        from Tracker.models import RecordEdit, StepExecution
        from Tracker.services.dwi.batch_lifecycle import RELEASED_WITH_LOAD, discard_batch
        other_step = Steps.objects.create(tenant=self.tenant, part_type=self.part_type,
                                          name="Elsewhere", step_type="TASK")
        here = [StepExecution.objects.create(tenant=self.tenant, part=p, step=self.step,
                                             assigned_to=self.user, status="IN_PROGRESS",
                                             started_at=timezone.now()) for p in self.parts]
        there = StepExecution.objects.create(tenant=self.tenant, part=self.parts[0], step=other_step,
                                             assigned_to=self.user, status="IN_PROGRESS",
                                             started_at=timezone.now())
        self.assertEqual(discard_batch(batch=self.batch, user=self.user, release=True), 2)
        for v in here:
            v.refresh_from_db()
            self.assertEqual((v.assigned_to_id, v.status, v.started_at), (None, "PENDING", None))
            self.assertTrue(RecordEdit.objects.filter(object_id=v.id, reason=RELEASED_WITH_LOAD).exists())
        there.refresh_from_db()
        self.assertEqual(there.assigned_to_id, self.user.id)

    def test_a_loads_parts_cant_be_rewritten_by_patch(self):
        from rest_framework.test import APIClient
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        c = APIClient()
        c.force_authenticate(user=self.user)
        c.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        r = c.patch(f"/api/BatchExecutions/{self.batch.id}/", {"parts": []}, format="json")
        self.assertEqual(r.status_code, 405, r.content)
        self.assertEqual(self.batch.parts.count(), 2)

    def test_seal_fails_without_batch_completion(self):
        with self.assertRaises(ValidationError):
            seal_batch(batch=self.batch, user=self.user)

    def test_batch_capture_writes_completion_and_enables_seal(self):
        result = submit_substep(
            substep=self.batch_substep,
            batch_execution=self.batch,
            user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "attestation", "confirm": True}],
        )
        self.assertIsNotNone(result.completion_id)
        self.assertIsNone(result.quality_report_id)  # batch substeps don't make a QR

        # The completion binds to the batch, not a step_execution.
        comp = SubstepCompletion.objects.get(
            batch_execution=self.batch, substep=self.batch_substep,
        )
        self.assertIsNone(comp.step_execution_id)
        self.assertFalse(comp.is_voided)

        # With the completion present, the batch now seals.
        seal_batch(batch=self.batch, user=self.user)
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.sealed_at)

    def test_batch_measurement_binds_to_batch_not_a_part(self):
        """Phase 2: a BATCH-scope measurement (one cycle reading for the whole
        load — wash temp, cure time) persists, keyed on the batch. It has no
        step_execution because it belongs to no single part."""
        md = MeasurementDefinition.objects.create(
            tenant=self.tenant, label="Bath temperature", type="NUMERIC",
            unit="C", nominal=60.0, upper_tol=5.0, lower_tol=5.0, step=self.step,
        )
        submit_substep(
            substep=self.batch_substep,
            batch_execution=self.batch,
            user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(md.id), "value_numeric": 61.0}],
        )
        sem = StepExecutionMeasurement.objects.get(batch_execution=self.batch)
        self.assertIsNone(sem.step_execution_id)
        self.assertEqual(sem.batch_execution_id, self.batch.id)
        self.assertTrue(sem.is_within_spec)  # 61 within 60±5


class BatchInspectionRecordTests(TenantContextMixin, VectorTestCase):
    """Phase 2: a BATCH-scope *inspection* substep now produces a QualityReports
    keyed on the batch. Before, `not is_batch` skipped report creation and a
    batch inspection recorded nothing."""

    def setUp(self):
        super().setUp()
        self.tenant = Tenant.objects.create(name="Batch Insp", slug="batch-insp", tier="PRO")
        self.set_tenant_context(self.tenant)
        User = get_user_model()
        self.user = User.objects.create_user(
            username="op-bi", email="bi@b.test", password="x", tenant=self.tenant,
        )
        self.part_type = PartTypes.objects.create(tenant=self.tenant, name="Widget")
        self.process = Processes.objects.create(
            tenant=self.tenant, name="P", part_type=self.part_type,
        )
        self.step = Steps.objects.create(
            tenant=self.tenant, part_type=self.part_type, name="Passivate", step_type="TASK",
        )
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        self.batch_insp = Substep.objects.create(
            tenant=self.tenant, step=self.step, order=0, title="Bath verification",
            scope="batch", is_optional=False, is_inspection_point=True,
        )
        self.md = MeasurementDefinition.objects.create(
            tenant=self.tenant, label="Bath pH", type="NUMERIC",
            unit="pH", nominal=7.0, upper_tol=0.5, lower_tol=0.5, step=self.step,
        )
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant, ERP_id="WO-BI-1",
            workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=3, process=self.process,
        )
        self.parts = [
            Parts.objects.create(
                tenant=self.tenant, ERP_id=f"P-BI-{i}", part_type=self.part_type,
                work_order=self.wo, step=self.step,
            )
            for i in range(3)
        ]
        self.batch = BatchExecution.objects.create(
            tenant=self.tenant, work_order=self.wo, step=self.step, started_by=self.user,
        )
        self.batch.parts.set(self.parts)

    def test_batch_inspection_creates_report_keyed_on_batch(self):
        result = submit_substep(
            substep=self.batch_insp,
            batch_execution=self.batch,
            user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 7.1}],
        )
        self.assertIsNotNone(result.quality_report_id)

        qr = QualityReports.objects.get(batch_execution=self.batch, substep=self.batch_insp)
        self.assertIsNone(qr.step_execution_id)   # batch provenance, not part
        self.assertIsNone(qr.part_id)
        self.assertEqual(qr.status, "PASS")       # 7.1 within 7.0±0.5
        # The reading promoted to a MeasurementResult under the batch report.
        self.assertEqual(MeasurementResult.objects.filter(report=qr).count(), 1)

    def test_failing_batch_cycle_contains_the_load(self):
        """A bad cycle marks the report FAIL and contains the whole load:
        in-production member parts are quarantined under ONE NCR for the load,
        each with its own decision to make (no orphaned part=None one)."""
        from Tracker.models import NCR, QuarantineDisposition
        # Members are actively in production at the cycle.
        for p in self.parts:
            p.part_status = PartsStatus.IN_PROGRESS
            p.save(update_fields=["part_status"])

        submit_substep(
            substep=self.batch_insp,
            batch_execution=self.batch,
            user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 9.0}],  # out of spec
        )
        qr = QualityReports.objects.get(batch_execution=self.batch, substep=self.batch_insp)
        self.assertEqual(qr.status, "FAIL")

        # Every in-production member is held.
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual(p.part_status, PartsStatus.QUARANTINED)

        # One NCR for the load; a decision per held part, none without a part.
        ncr = NCR.objects.get(batch_execution=self.batch)
        self.assertEqual(qr.ncr_id, ncr.id)
        disps = QuarantineDisposition.objects.filter(ncr=ncr)
        self.assertEqual(sorted(disps.values_list("part_id", flat=True)), sorted(p.id for p in self.parts))

    def test_failing_batch_cycle_leaves_terminal_parts_but_still_opens_disposition(self):
        """Parts already past the step (completed) aren't retroactively un-
        completed, but the load's NCR still opens, with a decision on each as a record."""
        from Tracker.models import NCR
        for p in self.parts:
            p.part_status = PartsStatus.COMPLETED
            p.save(update_fields=["part_status"])

        submit_substep(
            substep=self.batch_insp, batch_execution=self.batch, user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 9.0}],
        )
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual(p.part_status, PartsStatus.COMPLETED)  # not un-completed
        ncr = NCR.objects.get(batch_execution=self.batch)
        self.assertEqual(ncr.dispositions.count(), len(self.parts))

    def test_failing_batch_cycle_holds_stock_and_leaves_what_shipped(self):
        """Ruling 2026-11-11 (ISO 9001 8.7): a failed cycle holds every member but the ones
        gone for good, so a stocked member can't ship; a shipped one is left where it is —
        with no decision of its own in a mixed load (a "decide for all"
        would reach it)."""
        from Tracker.models import NCR
        stocked, shipped, working = self.parts
        for p, status in ((stocked, PartsStatus.IN_STOCK), (shipped, PartsStatus.SHIPPED),
                          (working, PartsStatus.ON_HOLD)):
            p.part_status = status
            p.save(update_fields=["part_status"])
        submit_substep(
            substep=self.batch_insp, batch_execution=self.batch, user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 9.0}],
        )
        for p, status in ((stocked, PartsStatus.QUARANTINED), (shipped, PartsStatus.SHIPPED),
                          (working, PartsStatus.QUARANTINED)):
            p.refresh_from_db()
            self.assertEqual(p.part_status, status, p.ERP_id)
        ncr = NCR.objects.get(batch_execution=self.batch)
        by_part = {d.part_id: d for d in ncr.dispositions.all()}
        self.assertEqual(set(by_part), {stocked.id, working.id})
        self.assertTrue(by_part[stocked.id].held)

    def test_a_failed_load_names_where_its_shipped_member_went(self):
        """Walk 2026-11-30: a shipped member of a failed load has no decision, so the NCR
        is the only place an escape after delivery starts — it says which shipment and
        customer; and the part finds its load's NCR (its page's notice)."""
        from Tracker.models import NCR, Companies, CustomerShipment
        from Tracker.services.qms.ncr import members
        stocked, shipped, _ = self.parts
        customer = Companies.objects.create(tenant=self.tenant, name="Midwest Fleet",
                                            is_customer=True)
        shipment = CustomerShipment.objects.create(tenant=self.tenant, customer=customer)
        Parts.objects.filter(pk=shipped.pk).update(part_status=PartsStatus.SHIPPED,
                                                   customer_shipment=shipment)
        Parts.objects.filter(pk=stocked.pk).update(part_status=PartsStatus.IN_STOCK)
        submit_substep(
            substep=self.batch_insp, batch_execution=self.batch, user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 9.0}],
        )
        ncr = NCR.objects.get(batch_execution=self.batch)
        row = next(r for r in members(ncr) if r["part_id"] == shipped.pk)
        self.assertEqual((row["held"], row["disposition_id"], row["part_status"]),
                         (False, None, PartsStatus.SHIPPED))
        self.assertEqual((row["shipment_number"], row["customer_name"]),
                         (shipment.shipment_number, "Midwest Fleet"))
        self.assertEqual(list(NCR.objects.filter(batch_execution__parts=shipped)), [ncr])

    def test_failing_batch_cycle_disposition_is_idempotent(self):
        """Re-capturing a still-failing cycle doesn't pile up NCRs or decisions."""
        from Tracker.models import NCR, QuarantineDisposition
        for p in self.parts:
            p.part_status = PartsStatus.IN_PROGRESS
            p.save(update_fields=["part_status"])
        for _ in range(2):
            submit_substep(
                substep=self.batch_insp, batch_execution=self.batch, user=self.user,
                captures=[{"node_id": str(uuid4()), "kind": "measurement",
                           "measurement_definition_id": str(self.md.id), "value_numeric": 9.0}],
            )
        self.assertEqual(NCR.objects.filter(batch_execution=self.batch).count(), 1)
        self.assertEqual(QuarantineDisposition.objects.filter(ncr__batch_execution=self.batch).count(),
                         len(self.parts))

    def test_batch_disposition_serializes_affected_parts(self):
        """A part's disposition lists the rest of its NCR's parts (with status) so the
        form can show what else the failed load covers."""
        from Tracker.models import QuarantineDisposition
        from Tracker.serializers.qms import QuarantineDispositionSerializer
        for p in self.parts:
            p.part_status = PartsStatus.IN_PROGRESS
            p.save(update_fields=["part_status"])
        submit_substep(
            substep=self.batch_insp, batch_execution=self.batch, user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 9.0}],
        )
        disp = QuarantineDisposition.objects.filter(ncr__batch_execution=self.batch).first()
        affected = QuarantineDispositionSerializer(disp).data["affected_parts"]
        self.assertEqual({row["erp_id"] for row in affected}, {p.ERP_id for p in self.parts})
        # All held (were IN_PROGRESS) → QUARANTINED in the affected list.
        self.assertTrue(all(row["part_status"] == "QUARANTINED" for row in affected))

    def test_part_disposition_has_empty_affected_parts(self):
        """A disposition alone on its NCR lists no other parts."""
        from Tracker.models import QuarantineDisposition
        from Tracker.serializers.qms import QuarantineDispositionSerializer
        disp = make_disposition(
            tenant=self.tenant, part=self.parts[0], step=self.step, assigned_to=self.user,
        )
        self.assertEqual(QuarantineDispositionSerializer(disp).data["affected_parts"], [])

    def _capture(self, ph):
        return submit_substep(
            substep=self.batch_insp, batch_execution=self.batch, user=self.user,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": ph}],
        )

    def test_repeat_capture_converges_on_one_batch_report(self):
        """One record per capture (user ruling 2026-11-17): the same reading sent again
        is not recorded again; a different one is refused — changing it is a void and
        re-capture."""
        from django.core.exceptions import ValidationError
        from Tracker.models import StepExecutionMeasurement
        self._capture(7.0)
        self._capture(7.0)   # the runtime re-sends its prefilled captures on Complete
        self.assertEqual(StepExecutionMeasurement.objects.filter(
            batch_execution=self.batch, measurement_definition=self.md).count(), 1)
        with self.assertRaisesMessage(ValidationError,
                                      "Bath verification was already recorded as 7; void it "
                                      "and re-capture to change it."):
            self._capture(7.2)
        self.assertEqual(
            QualityReports.objects.filter(batch_execution=self.batch, substep=self.batch_insp).count(),
            1,
        )

    def test_constraint_refuses_both_provenance_modes(self):
        from django.db import IntegrityError, transaction
        se = self.parts[0].step_executions.create(
            tenant=self.tenant, step=self.step, visit_number=1,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            QualityReports.objects.create(
                tenant=self.tenant, step=self.step, detected_by=self.user, status="PENDING",
                step_execution=se, batch_execution=self.batch, substep=self.batch_insp,
            )

    def test_measurement_target_constraint_refuses_neither(self):
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            StepExecutionMeasurement.objects.create(
                tenant=self.tenant, measurement_definition=self.md, value=7.0,
                recorded_by=self.user,  # no step_execution, no batch_execution
            )


class BatchQueryableApiTests(TenantTestCase):
    """Phase 2.5: batch reports/measurements are reachable over the API — by
    batch id, and (the traveler read pattern) by a member part. Before this,
    the QR/SEM viewsets had no batch filter, so batch data was write-only.

    Authenticated as superuser to isolate filter behavior from the permission
    gate (a separate concern), scoped to tenant_a via the X-Tenant-ID header.
    """

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.part_type = PartTypes.objects.create(tenant=t, name="Widget")
        self.process = Processes.objects.create(tenant=t, name="P", part_type=self.part_type)
        self.step = Steps.objects.create(
            tenant=t, part_type=self.part_type, name="Passivate", step_type="TASK",
        )
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        self.substep = Substep.objects.create(
            tenant=t, step=self.step, order=0, title="Bath check",
            scope="batch", is_inspection_point=True,
        )
        self.md = MeasurementDefinition.objects.create(
            tenant=t, label="pH", type="NUMERIC", unit="pH",
            nominal=7.0, upper_tol=0.5, lower_tol=0.5, step=self.step,
        )
        self.wo = WorkOrder.objects.create(
            tenant=t, ERP_id="WO-BQ", workorder_status=WorkOrderStatus.IN_PROGRESS,
            quantity=2, process=self.process,
        )
        self.parts = [
            Parts.objects.create(
                tenant=t, ERP_id=f"P-BQ-{i}", part_type=self.part_type,
                work_order=self.wo, step=self.step,
            )
            for i in range(2)
        ]
        self.batch = BatchExecution.objects.create(
            tenant=t, work_order=self.wo, step=self.step, started_by=self.user_a,
        )
        self.batch.parts.set(self.parts)
        submit_substep(
            substep=self.substep, batch_execution=self.batch, user=self.user_a,
            captures=[{"node_id": str(uuid4()), "kind": "measurement",
                       "measurement_definition_id": str(self.md.id), "value_numeric": 7.1}],
        )
        self.batch_qr = QualityReports.objects.get(
            batch_execution=self.batch, substep=self.substep,
        )
        self.authenticate_superuser(tenant=t)

    def _rows(self, resp):
        data = resp.json()
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_report_queryable_by_batch(self):
        resp = self.client.get(f"/api/QualityReports/?batch_execution={self.batch.id}")
        self.assertEqual(resp.status_code, 200)
        ids = [row["id"] for row in self._rows(resp)]
        self.assertIn(str(self.batch_qr.id), ids)

    def test_report_queryable_by_member_part(self):
        # The traveler's read: "batch reports for this part" via the members M2M.
        resp = self.client.get(f"/api/QualityReports/?batch_execution__parts={self.parts[0].id}")
        self.assertEqual(resp.status_code, 200)
        ids = [row["id"] for row in self._rows(resp)]
        self.assertIn(str(self.batch_qr.id), ids)

    def test_batch_report_absent_from_part_scoped_query(self):
        # A batch report has part=null, so the pre-existing WO-scoped query
        # (part__work_order) does NOT surface it — which is exactly why the
        # batch filter had to be added.
        resp = self.client.get(f"/api/QualityReports/?part__work_order={self.wo.id}")
        self.assertEqual(resp.status_code, 200)
        ids = [row["id"] for row in self._rows(resp)]
        self.assertNotIn(str(self.batch_qr.id), ids)

    def test_measurement_queryable_by_batch(self):
        resp = self.client.get(f"/api/StepExecutionMeasurements/?batch_execution={self.batch.id}")
        self.assertEqual(resp.status_code, 200)
        rows = self._rows(resp)
        self.assertGreaterEqual(len(rows), 1)
        self.assertTrue(all(row["batch_execution"] == str(self.batch.id) for row in rows))

    def test_traveler_names_a_bulk_material_lot(self):
        """A bulk-Material lot has no material_type. The traveler read that field, sent
        material_name: null, and the generated client rejected the whole traveler —
        hiding a part's step history and its void action (2026-10-13)."""
        from datetime import date
        from decimal import Decimal
        from Tracker.models import Material, MaterialLot, MaterialUsage
        bar = Material.objects.create(tenant=self.tenant_a, name="Bar stock", unit_of_measure="KG")
        lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number="BAR-1", material=bar, quantity=Decimal(10),
            quantity_remaining=Decimal(9), unit_of_measure="KG", status="ACCEPTED",
            received_date=date.today())
        MaterialUsage.objects.create(tenant=self.tenant_a, lot=lot, part=self.parts[0], work_order=self.wo,
                                     step=self.step, qty_consumed=Decimal(1), consumed_by=self.user_a)
        resp = self.client.get(f"/api/Parts/{self.parts[0].id}/traveler/")
        self.assertEqual(resp.status_code, 200)
        entry = next(e for e in resp.json()["traveler"] if e["step_id"] == str(self.step.id))
        self.assertEqual(entry["materials_used"][0]["material_name"], "Bar stock")

    def test_traveler_surfaces_batch_cycle_on_member_part(self):
        """The read-side payoff: a member part's traveler shows the shared cycle
        at its step — verdict, member count, and the cycle reading — without
        attributing the shared value to the part itself."""
        resp = self.client.get(f"/api/Parts/{self.parts[0].id}/traveler/")
        self.assertEqual(resp.status_code, 200)
        entry = next(e for e in resp.json()["traveler"] if e["step_id"] == str(self.step.id))
        self.assertEqual(len(entry["batch_cycles"]), 1)
        cycle = entry["batch_cycles"][0]
        self.assertEqual(cycle["part_count"], 2)          # shared with the sibling
        self.assertEqual(cycle["quality_status"], "PASS")  # pH 7.1 within 7.0±0.5
        self.assertIn("pH", [m["label"] for m in cycle["measurements"]])
        # The part's own per-part measurements stay empty — the reading is the
        # cycle's, not this part's.
        self.assertEqual(entry["measurements"], [])

    def test_traveler_lists_the_cycle_check_not_a_logger_trace(self):
        """A logger posting readings against the load (no substep) feeds SPC; the
        traveler still lists only the reading checked at the cycle's substep."""
        for v in (7.0, 7.2, 7.3):
            StepExecutionMeasurement.objects.create(
                tenant=self.tenant_a, batch_execution=self.batch, measurement_definition=self.md,
                value=v, recorded_by=self.user_a)
        resp = self.client.get(f"/api/Parts/{self.parts[0].id}/traveler/")
        self.assertEqual(resp.status_code, 200)
        entry = next(e for e in resp.json()["traveler"] if e["step_id"] == str(self.step.id))
        self.assertEqual([m["actual_value"] for m in entry["batch_cycles"][0]["measurements"]], [7.1])
