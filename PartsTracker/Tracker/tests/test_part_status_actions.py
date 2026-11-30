"""A part's status changes by hand only through a dedicated action (user rulings
2026-11-30): Scrap, Hold, Release and Correct status, each with its reason recorded on the
part. The status field itself is read-only, a new unit starts Pending, and the old free
"set status" (bulk_set_status) is gone."""
from django.contrib.contenttypes.models import ContentType

from Tracker.models import (
    Parts, PartsStatus, PartTypes, Processes, ProcessStep, RecordEdit, StepExecution, Steps,
    WorkOrder,
)
from Tracker.services.mes.part_status import (
    StatusChangeRefused, correct_status, hold_parts, release_parts, scrap_parts,
)
from Tracker.tests.base import TenantTestCase, make_disposition

S = PartsStatus
_WORKER = ["view_parts", "add_parts", "change_parts", "full_tenant_access"]


class _Fixture(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="Injector")
        self.process = Processes.objects.create(tenant=t, name="Build", part_type=self.pt,
                                                status="APPROVED")
        self.step = Steps.objects.create(tenant=t, name="Assemble", part_type=self.pt)
        self.step2 = Steps.objects.create(tenant=t, name="Test", part_type=self.pt)
        ProcessStep.objects.create(process=self.process, step=self.step, order=1)
        ProcessStep.objects.create(process=self.process, step=self.step2, order=2)
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-PSA", quantity=2,
                                           workorder_status="IN_PROGRESS", process=self.process)
        self.part = self._part("PSA-1")

    def _part(self, erp, status=S.IN_PROGRESS):
        return Parts.objects.create(tenant=self.tenant_a, ERP_id=erp, part_type=self.pt,
                                    work_order=self.wo, step=self.step, part_status=status)

    def _edits(self, part):
        return list(RecordEdit.objects.filter(
            content_type=ContentType.objects.get_for_model(Parts), object_id=part.id,
            field_name="part_status").order_by("edited_at"))


class ScrapTests(_Fixture):

    def test_scrap_records_its_reason_and_ends_the_visit(self):
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=self.part,
                                             step=self.step, visit_number=1,
                                             status="IN_PROGRESS")
        [r] = scrap_parts(self.tenant_a.id, [self.part.id], reason="cracked nozzle",
                          user=self.user_a)
        self.assertTrue(r.ok, r.error)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.SCRAPPED)
        [edit] = self._edits(self.part)
        self.assertEqual((edit.old_value, edit.new_value, edit.reason, edit.edited_by_id),
                         (S.IN_PROGRESS, S.SCRAPPED, "cracked nozzle", self.user_a.id))
        visit.refresh_from_db()
        self.assertEqual(visit.status, "CANCELLED")

    def test_a_scrap_needs_a_reason(self):
        with self.assertRaises(StatusChangeRefused):
            scrap_parts(self.tenant_a.id, [self.part.id], reason="  ", user=self.user_a)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.IN_PROGRESS)

    def test_a_shipped_unit_is_not_scrapped(self):
        shipped = self._part("PSA-SHIP", S.SHIPPED)
        [r] = scrap_parts(self.tenant_a.id, [shipped.id], reason="returned", user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn("nothing to scrap", r.error)

    def test_a_unit_damaged_on_the_shelf_can_be_scrapped(self):
        for i, status in enumerate((S.IN_STOCK, S.AWAITING_PICKUP)):
            p = self._part(f"PSA-SHELF{i}", status)
            [r] = scrap_parts(self.tenant_a.id, [p.id], reason="dropped", user=self.user_a)
            self.assertTrue(r.ok, r.error)
            p.refresh_from_db()
            self.assertEqual(p.part_status, S.SCRAPPED)

    def test_an_open_disposition_decides_instead(self):
        disp = make_disposition(tenant=self.tenant_a, part=self.part, step=self.step,
                                assigned_to=self.user_a)
        [r] = scrap_parts(self.tenant_a.id, [self.part.id], reason="bad", user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn(disp.disposition_number, r.error)


class HoldReleaseTests(_Fixture):

    def test_release_returns_the_status_it_had_before_the_hold(self):
        stock = self._part("PSA-STK", S.IN_STOCK)
        [r] = hold_parts(self.tenant_a.id, [stock.id], reason="label check", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        stock.refresh_from_db()
        self.assertEqual(stock.part_status, S.ON_HOLD)
        [r] = release_parts(self.tenant_a.id, [stock.id], reason="labels fine", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        stock.refresh_from_db()
        self.assertEqual(stock.part_status, S.IN_STOCK)
        self.assertEqual([(e.new_value, e.reason) for e in self._edits(stock)],
                         [(S.ON_HOLD, "label check"), (S.IN_STOCK, "labels fine")])

    def test_a_quarantined_or_finished_unit_is_not_held(self):
        for i, status in enumerate((S.QUARANTINED, S.SHIPPED, S.SCRAPPED, S.ON_HOLD)):
            p = self._part(f"PSA-NH{i}", status)
            [r] = hold_parts(self.tenant_a.id, [p.id], reason="why not", user=self.user_a)
            self.assertFalse(r.ok, status)
            p.refresh_from_db()
            self.assertEqual(p.part_status, status)

    def test_release_keeps_the_visit_a_rework_unit_was_on(self):
        """Review 2026-11-30: a release back to REWORK_NEEDED cancelled the rework visit."""
        rework = self._part("PSA-RW", S.REWORK_NEEDED)
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=rework, step=self.step,
                                             visit_number=1, status="IN_PROGRESS")
        hold_parts(self.tenant_a.id, [rework.id], reason="fixture loose", user=self.user_a)
        [r] = release_parts(self.tenant_a.id, [rework.id], reason="tightened", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        rework.refresh_from_db()
        visit.refresh_from_db()
        self.assertEqual((rework.part_status, visit.status), (S.REWORK_NEEDED, "IN_PROGRESS"))

    def test_an_open_disposition_blocks_a_hold(self):
        disp = make_disposition(tenant=self.tenant_a, part=self.part, step=self.step,
                                assigned_to=self.user_a)
        [r] = hold_parts(self.tenant_a.id, [self.part.id], reason="x", user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn(disp.disposition_number, r.error)

    def test_release_needs_a_hold(self):
        [r] = release_parts(self.tenant_a.id, [self.part.id], reason="go", user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn("isn't on hold", r.error)


class CorrectStatusTests(_Fixture):

    def test_a_correction_moves_between_the_ordinary_statuses_with_its_reason(self):
        [r] = correct_status(self.tenant_a.id, [self.part.id], S.IN_STOCK,
                             reason="finished last week, never booked in", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.IN_STOCK)
        [edit] = self._edits(self.part)
        self.assertEqual(edit.reason, "finished last week, never booked in")

    def test_an_event_status_is_never_set_by_a_correction(self):
        for status in (S.SHIPPED, S.COMPLETED, S.QUARANTINED, S.SCRAPPED, S.ON_HOLD,
                       S.READY_FOR_NEXT_STEP, S.AWAITING_QA, S.REWORK_NEEDED):
            [r] = correct_status(self.tenant_a.id, [self.part.id], status,
                                 reason="wrong", user=self.user_a)
            self.assertFalse(r.ok, status)
            self.assertIn("set by its own action", r.error)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.IN_PROGRESS)
        self.assertEqual(self._edits(self.part), [])

    def test_nor_left_by_one(self):
        held = self._part("PSA-Q", S.QUARANTINED)
        [r] = correct_status(self.tenant_a.id, [held.id], S.IN_PROGRESS, reason="wrong",
                             user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn("set by its own action", r.error)

    def test_a_correction_out_of_work_ends_the_open_visit(self):
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=self.part,
                                             step=self.step, visit_number=1,
                                             status="IN_PROGRESS")
        [r] = correct_status(self.tenant_a.id, [self.part.id], S.IN_STOCK,
                             reason="finished last week, never booked in", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        visit.refresh_from_db()
        self.assertEqual(visit.status, "CANCELLED")
        self.assertIsNotNone(visit.exited_at)

    def test_back_to_pending_keeps_an_unstarted_visit_and_refuses_a_started_one(self):
        """Review 2026-11-30: closing a PENDING arrival visit lost its assignee and
        sampling and made the next start a visit too many."""
        arrival = StepExecution.objects.create(tenant=self.tenant_a, part=self.part,
                                               step=self.step, visit_number=1, status="PENDING")
        [r] = correct_status(self.tenant_a.id, [self.part.id], S.PENDING,
                             reason="not actually started", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        arrival.refresh_from_db()
        self.assertEqual(arrival.status, "PENDING")
        started = self._part("PSA-STARTED")
        StepExecution.objects.create(tenant=self.tenant_a, part=started, step=self.step,
                                     visit_number=1, status="IN_PROGRESS")
        [r] = correct_status(self.tenant_a.id, [started.id], S.PENDING, reason="x",
                             user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn("has started its step", r.error)

    def test_back_to_work_needs_a_step_and_an_open_order(self):
        shelf = Parts.objects.create(tenant=self.tenant_a, ERP_id="PSA-NOSTEP", part_type=self.pt,
                                     work_order=self.wo, part_status=S.IN_STOCK)
        [r] = correct_status(self.tenant_a.id, [shelf.id], S.IN_PROGRESS, reason="x",
                             user=self.user_a)
        self.assertEqual((r.ok, r.error), (False, "In Progress needs a step."))
        stocked = self._part("PSA-DONEWO", S.IN_STOCK)
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="COMPLETED")
        [r] = correct_status(self.tenant_a.id, [stocked.id], S.IN_PROGRESS, reason="x",
                             user=self.user_a)
        self.assertFalse(r.ok)
        self.assertIn("is complete", r.error)

    def test_cancel_is_allowed_and_final(self):
        [r] = correct_status(self.tenant_a.id, [self.part.id], S.CANCELLED,
                             reason="entered twice", user=self.user_a)
        self.assertTrue(r.ok, r.error)
        [r] = correct_status(self.tenant_a.id, [self.part.id], S.IN_PROGRESS,
                             reason="it exists after all", user=self.user_a)
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "A cancelled part stays cancelled.")


class StatusActionApiTests(_Fixture):
    """The server gates: anyone who works parts may hold; release is a lead's, correct
    status is correct_part_status, scrap is change_ncr."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        self.grant_tenant_permissions(self.user_a, self.tenant_a, _WORKER)
        self.lead = get_user_model().objects.create_user(
            username="psa-lead", email="lead@psa.test", password="x", tenant=self.tenant_a)
        self.grant_tenant_permissions(self.lead, self.tenant_a, _WORKER + [
            "clear_workorder_hold", "correct_part_status", "change_ncr", "view_recordedit",
            "force_advance_part",
            "view_workorder", "add_workorder", "change_workorder"])

    def _post(self, action, **body):
        return self.client.post(f"/api/Parts/{action}/", {"ids": [str(self.part.id)], **body},
                                format="json")

    def test_an_operator_may_hold_but_not_release_correct_or_scrap(self):
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self._post("hold", reason="fixture loose")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["results"][0]["ok"], r.content)
        for action, extra in (("release", {}), ("correct_status", {"status": "IN_STOCK"}),
                              ("scrap", {})):
            r = self._post(action, reason="because", **extra)
            self.assertEqual(r.status_code, 403, f"{action}: {r.content}")
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.ON_HOLD)

    def test_force_advance_is_a_leads(self):
        """Walk 2026-11-30: bulk_increment had no gate of its own (any change_parts
        holder) while the screen read group names that don't exist."""
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/Parts/bulk_increment/", {"ids": [str(self.part.id)]},
                             format="json")
        self.assertEqual(r.status_code, 403, r.content)
        self.authenticate_as(self.lead, self.tenant_a)
        r = self.client.post("/api/Parts/bulk_increment/", {"ids": [str(self.part.id)]},
                             format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_force_advance_never_moves_a_unit_that_has_left(self):
        # It moved a shipped unit on and overwrote SHIPPED — an un-shipment (walk 2026-11-30).
        from Tracker.models import StepTransitionLog
        self.authenticate_as(self.lead, self.tenant_a)
        for i, status in enumerate((S.SHIPPED, S.RMA_CLOSED, S.SCRAPPED, S.CANCELLED, S.DISMANTLED)):
            p = self._part(f"PSA-FA-{i}", status)
            r = self.client.post("/api/Parts/bulk_increment/", {"ids": [str(p.id)]}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            res = r.json()["results"][0]
            self.assertFalse(res["ok"], (status, res))
            self.assertIn("can't be moved on", res["error"])
            p.refresh_from_db()
            self.assertEqual((p.part_status, p.step_id), (status, self.step.id))
            self.assertFalse(StepTransitionLog.objects.filter(part=p).exists())

    def test_a_lead_releases_and_corrects(self):
        self.authenticate_as(self.lead, self.tenant_a)
        self.assertTrue(self._post("hold", reason="fixture loose").json()["results"][0]["ok"])
        r = self._post("release", reason="fixture tightened")
        self.assertTrue(r.json()["results"][0]["ok"], r.content)
        r = self._post("correct_status", status="IN_STOCK", reason="booked in on paper")
        self.assertTrue(r.json()["results"][0]["ok"], r.content)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.IN_STOCK)

    def test_a_blank_reason_is_refused(self):
        self.authenticate_as(self.lead, self.tenant_a)
        r = self._post("hold", reason="")
        self.assertEqual(r.status_code, 400, r.content)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.IN_PROGRESS)

    def test_staff_get_no_way_out_of_a_terminal_status_by_rollback(self):
        """Set up so the rollback would otherwise go through: a completed visit at the
        step before, the open one here (review 2026-11-30: with no visits it was refused
        for a different reason, so it proved nothing)."""
        from django.utils import timezone
        scrapped = Parts.objects.create(tenant=self.tenant_a, ERP_id="PSA-RB", part_type=self.pt,
                                        work_order=self.wo, step=self.step2,
                                        part_status=S.SCRAPPED)
        StepExecution.objects.create(tenant=self.tenant_a, part=scrapped, step=self.step,
                                     visit_number=1, status="COMPLETED", next_step=self.step2,
                                     exited_at=timezone.now())
        StepExecution.objects.create(tenant=self.tenant_a, part=scrapped, step=self.step2,
                                     visit_number=1, status="IN_PROGRESS")
        self.lead.is_staff = True
        self.lead.save(update_fields=["is_staff"])
        self.authenticate_as(self.lead, self.tenant_a)
        r = self.client.post("/api/Parts/bulk_rollback/",
                             {"ids": [str(scrapped.id)], "reason": "scrapped the wrong one"},
                             format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["results"][0]["ok"], r.content)
        self.assertIn("terminal status", r.json()["results"][0]["error"])
        scrapped.refresh_from_db()
        self.assertEqual(scrapped.part_status, S.SCRAPPED)

    def test_record_edits_by_a_content_type_name_is_a_400_not_a_500(self):
        self.authenticate_as(self.lead, self.tenant_a)
        r = self.client.get("/api/RecordEdits/",
                            {"content_type": "parts", "object_id": str(self.part.id)})
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.get("/api/RecordEdits/",
                            {"content_type": "12", "object_id": "not-a-uuid"})
        self.assertEqual(r.status_code, 400, r.content)

    def test_split_is_no_way_round_scrap_or_an_ncr(self):
        self.authenticate_as(self.lead, self.tenant_a)
        for reason, says in (("scrap", "Scrap it with Scrap"), ("quarantine", "Raise an NCR")):
            r = self.client.post(f"/api/Parts/{self.part.id}/split_from_lot/",
                                 {"reason": reason}, format="json")
            self.assertEqual(r.status_code, 400, r.content)
            self.assertIn(says, r.content.decode())
        self.part.refresh_from_db()
        self.assertEqual((self.part.part_status, self.part.split_from_lot), (S.IN_PROGRESS, False))

    def test_a_shipped_unit_is_not_sent_to_rework(self):
        # It comes back through Receive return…; the refusal leaves no failure behind
        # (walk 2026-11-30).
        from Tracker.models import QualityReports
        self.authenticate_as(self.lead, self.tenant_a)
        p = self._part("PSA-RWK-SHIP", S.SHIPPED)
        r = self.client.post(f"/api/Parts/{p.id}/split_from_lot/",
                             {"reason": "rework", "notes": "leaks at the tip"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("customer return", r.content.decode())
        p.refresh_from_db()
        self.assertEqual((p.part_status, p.split_from_lot), (S.SHIPPED, False))
        self.assertFalse(QualityReports.objects.filter(part=p).exists())

    def test_the_old_free_set_status_is_gone(self):
        self.authenticate_as(self.lead, self.tenant_a)
        r = self._post("bulk_set_status", status="COMPLETED")
        self.assertIn(r.status_code, (404, 405), r.content)

    def test_an_edit_ignores_part_status(self):
        self.authenticate_as(self.lead, self.tenant_a)
        r = self.client.patch(f"/api/Parts/{self.part.id}/", {"part_status": "COMPLETED"},
                              format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.part.refresh_from_db()
        self.assertEqual(self.part.part_status, S.IN_PROGRESS)

    def test_bulk_add_parts_starts_every_unit_pending(self):
        self.authenticate_as(self.lead, self.tenant_a)
        r = self.client.post(f"/api/WorkOrders/{self.wo.id}/bulk_add_parts/", {
            "part_type": str(self.pt.id), "step": str(self.step.id), "quantity": 2,
            "part_status": "COMPLETED"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        made = Parts.objects.filter(id__in=r.json()["created_part_ids"])
        self.assertEqual(set(made.values_list("part_status", flat=True)), {S.PENDING})


class SplitQuarantineTests(_Fixture):

    def test_a_finished_unit_is_not_quarantined_by_a_split(self):
        from Tracker.models import PartSplitReason
        from Tracker.services.mes.splits import split_part_from_lot
        for i, status in enumerate((S.SHIPPED, S.SCRAPPED, S.CANCELLED, S.COMPLETED)):
            p = self._part(f"PSA-SPL{i}", status)
            with self.assertRaises(ValueError, msg=status) as ctx:
                split_part_from_lot(part=p, reason=PartSplitReason.QUARANTINE, user=self.user_a)
            self.assertIn("can't be quarantined", str(ctx.exception))
            p.refresh_from_db()
            self.assertEqual((p.part_status, p.split_from_lot), (status, False))
