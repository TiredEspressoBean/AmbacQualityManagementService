"""Reports hunt round 4 — 2026-12-17 (batch 55). Each test failed on the code before its
change (batch 54's, b2e6c7c3).

Items 1 and 2 were edges of batch 53's own fixes, fixed at the source: why a visit was
opened is recorded on it (StepExecution.opened_by_cause), and a lot's release decision
is stamped by the service that makes it (inventory.release_decision) — the records read
those facts rather than infer them from a status.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import NCR, Parts, PartsStatus, StepExecution
from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep


# --- 1: why a step was revisited ------------------------------------------------------------

class RevisitCauseTests(_AtAStep):

    def setUp(self):
        super().setUp()
        from Tracker.models import ProcessStep, Steps
        process = self.wo.process
        self.next = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Assemble",
                                         undo_window_minutes=60, rollback_requires_approval=False)
        self.rework = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Rework",
                                           step_type="REWORK")
        self.done = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Done",
                                         is_terminal=True, terminal_status="completed")
        ProcessStep.objects.create(process=process, step=self.next, order=2)
        ProcessStep.objects.create(process=process, step=self.done, order=3)

    def _visit(self, part, step):
        return StepExecution.objects.create(
            tenant=self.tenant_a, part=part, step=step, visit_number=1, status="IN_PROGRESS",
            training_authorization={'authorized': True, 'missing': [], 'verified': []})

    def _maps(self, part):
        """Per step: visits and how the traveler words the revisits. Read from the old
        shape too (a `corrected` count the template turned into words), so the proof fails
        on the wording before the change, not on a missing key."""
        from Tracker.reports.adapters.work_order_traveler import WorkOrderTravelerAdapter
        maps = WorkOrderTravelerAdapter()._trace_maps(part, self.tenant_a)
        for slot in maps.values():
            if "revisit" not in slot and slot["visits"] > 1:
                slot["revisit"] = ("reworked" if slot["visits"] - 1 - slot.get("corrected", 0) > 0
                                   else "corrected")
        return maps

    def test_a_rollbacks_revisit_reads_corrected_at_the_step_it_returns_to(self):
        from Tracker.services.mes.parts import advance_part_step, rollback_part_step
        part = self._part("P-R4-1", PartsStatus.IN_PROGRESS)
        self._visit(part, self.step)
        advance_part_step(part, operator=self.user_a, skip_gate_check=True)
        part.refresh_from_db()
        self.assertEqual(part.step_id, self.next.pk)
        res = rollback_part_step(part, operator=self.user_a, reason="scanned the wrong unit")
        self.assertTrue(res["success"], res)
        maps = self._maps(part)
        # The rollback reopened the PREVIOUS step: that revisit is the correction.
        self.assertEqual((maps[self.step.id]["visits"], maps[self.step.id]["revisit"]), (2, "corrected"))

    def test_re_inspection_after_rework_reads_reworked(self):
        from Tracker.services.mes.parts import arrival_visit
        from Tracker.services.mes.splits import move_split_part_to_rework
        part = self._part("P-R4-2", PartsStatus.QUARANTINED)
        self._visit(part, self.step)
        move_split_part_to_rework(part, self.rework, self.user_a, why="failed the check")
        StepExecution.objects.filter(part=part, step=self.rework).update(  # tenant-safe: fixture
            status="COMPLETED", exited_at=timezone.now())
        Parts.objects.filter(pk=part.pk).update(step=self.step)  # tenant-safe: fixture
        part.refresh_from_db()
        arrival_visit(part, self.step)   # back to the check after the rework
        self.assertEqual(self._maps(part)[self.step.id]["revisit"], "reworked")

    def test_a_revisit_from_before_the_cause_was_recorded_reads_plainly(self):
        part = self._part("P-R4-3", PartsStatus.IN_PROGRESS)
        for n in (1, 2):
            StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                         visit_number=n, status="COMPLETED", exited_at=timezone.now())
        self.assertEqual(self._maps(part)[self.step.id]["revisit"], "")


# --- 2, 4, 9: the receiving inspection record ---------------------------------------------------

class ReceivingRecordTests(_AtAStep):

    def _lot(self, n, status="AWAITING_INSPECTION", **kw):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(tenant=self.tenant_a, lot_number=n, quantity=Decimal(10),
                                          quantity_remaining=Decimal(10), unit_of_measure="EA",
                                          status=status, received_date=date.today(), **kw)

    def test_a_returned_piece_back_in_stock_isnt_a_release(self):                      # 2
        from Tracker.reports.adapters.receiving_inspection_record import _status_events
        from Tracker.services.mes import inventory
        lot = self._lot("L-R4-2")
        inventory.mark_lot_accepted(lot)
        # Drawn, then a usage corrected back (consumption._after_return: IN_USE → ACCEPTED)
        # — a status flip, no decision.
        for status in ("IN_USE", "ACCEPTED"):
            lot.status = status
            lot.save(update_fields=["status"])
        self.assertEqual([e.what for e in _status_events(lot)], ["Accepted"])

    def test_a_concession_says_so(self):                                               # 2
        from Tracker.reports.adapters.receiving_inspection_record import _status_events
        from Tracker.services.mes import inventory
        lot = self._lot("L-R4-2C", status="REJECTED")
        inventory.accept_on_concession(lot)
        self.assertEqual([e.what for e in _status_events(lot)], ["Accepted on concession"])

    def test_stock_held_after_release_isnt_waiting_for_inspection(self):               # 4
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        lot = self._lot("L-R4-4", status="QUARANTINE", hold_reason="MANUAL",
                        hold_reasons=["MANUAL"], held_from="ACCEPTED")
        ctx = build_receiving_inspection_record_context(lot, self.tenant_a)
        self.assertEqual(ctx.held_reasons, [])
        self.assertTrue(ctx.held_from_stock)

    def test_a_voided_check_on_the_run_prints_as_voided(self):                         # 9
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import MaterialLot, Substep, SubstepCompletion, SubstepResponse
        from Tracker.reports.adapters.receiving_inspection_record import (
            build_receiving_inspection_record_context)
        lot = self._lot("L-R4-9")
        run = StepExecution.objects.create(
            tenant=self.tenant_a, step=self.step, status="IN_PROGRESS",
            subject_content_type=ContentType.objects.get_for_model(MaterialLot), subject_id=lot.id)
        sub = Substep.objects.create(tenant=self.tenant_a, step=self.step, order=0, title="Packaging intact")
        SubstepResponse.objects.create(tenant=self.tenant_a, step_execution=run, substep=sub,
                                       node_id="n1", kind="text", value_text="Yes",
                                       responded_by=self.user_a)
        c = SubstepCompletion.objects.create(tenant=self.tenant_a, step_execution=run, substep=sub,
                                             completed_by=self.user_a)
        c.void(self.user_a, "Checked the wrong lot")
        [row] = build_receiving_inspection_record_context(lot, self.tenant_a).checklist
        self.assertTrue(row.answer.startswith("Voided (was: Yes)"), row.answer)
        self.assertIn("Checked the wrong lot", row.answer)


# --- 3, 5: what an NCR covers, and how it closed -------------------------------------------------

class NcrCountTests(_AtAStep):

    def _ctx(self, ncr):
        from Tracker.reports.adapters.ncr import NcrAdapter
        return NcrAdapter().build_context({"id": ncr.pk}, self.user_a, self.tenant_a)

    def test_a_part_re_decided_during_rework_is_one_item(self):                        # 3
        part = self._part("P-R4-3A", PartsStatus.QUARANTINED)
        first = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=first.ncr)
        ctx = self._ctx(first.ncr)
        self.assertEqual(ctx.covers, 1)
        self.assertEqual([d.first_of_member for d in ctx.decisions], [True, False])

    def test_the_traveler_counts_open_ncrs_not_rows(self):                             # 3
        from Tracker.reports.adapters.work_order_traveler import WorkOrderTravelerAdapter
        part = self._part("P-R4-3B", PartsStatus.QUARANTINED)
        self._part("P-R4-3C", PartsStatus.IN_PROGRESS)
        first = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=first.ncr)
        serials = WorkOrderTravelerAdapter()._serials(self.wo, self.tenant_a)["serials"]
        row = next(s for s in serials if s.serial == "P-R4-3B")
        self.assertEqual(row.open_ncrs, 1)

    def test_closed_with_only_a_moot_row_says_what_ended_it(self):                     # 5
        from Tracker.services.qms.disposition import decide_disposition
        part = self._part("P-R4-5", PartsStatus.QUARANTINED)
        other = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        scrap = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(scrap, disposition_type="SCRAP", authorized_by=self.user_a)
        NCR.objects.filter(pk=other.ncr_id).update(state="CLOSED")
        ctx = self._ctx(NCR.objects.get(pk=other.ncr_id))
        self.assertFalse(ctx.closed_without_decision)
        [said] = ctx.closed_ended_otherwise
        self.assertIn(f"ended under {scrap.disposition_number}", said)


# --- 6: the hold tag names what holds the part ---------------------------------------------------

class HoldTagTests(_AtAStep):

    def test_the_tag_names_the_undecided_finding_holding_the_part(self):
        from Tracker.reports.adapters.hold_tag import build_part_tag
        part = self._part("P-R4-6", PartsStatus.QUARANTINED)
        holding = make_disposition(tenant=self.tenant_a, part=part, step=self.step)   # undecided
        make_disposition(tenant=self.tenant_a, part=part, step=self.step, disposition_type="REWORK",
                         decision_authorized_by=self.user_a, current_state="IN_PROGRESS")
        tag = build_part_tag(part, self.tenant_a)
        self.assertEqual(tag.record_number, holding.ncr.ncr_number)


# --- 7: a record renewed early -------------------------------------------------------------------

class TrainingRenewedEarlyTests(_AtAStep):

    def test_an_expiring_record_renewed_early_isnt_counted_again(self):
        from Tracker.models import TrainingRecord, TrainingType
        from Tracker.reports.adapters.training_record import TrainingRecordAdapter
        tt = TrainingType.objects.create(tenant=self.tenant_a, name="Soldering")
        today = date.today()
        TrainingRecord.objects.create(tenant=self.tenant_a, user=self.user_a, training_type=tt,
                                      completed_date=today - timedelta(days=355),
                                      expires_date=today + timedelta(days=10))      # expiring soon
        TrainingRecord.objects.create(tenant=self.tenant_a, user=self.user_a, training_type=tt,
                                      completed_date=today - timedelta(days=2),
                                      expires_date=today + timedelta(days=363))     # the renewal
        ctx = TrainingRecordAdapter().build_context({"user_id": self.user_a.pk}, self.user_a, self.tenant_a)
        self.assertEqual(ctx.current_count, 1)
        self.assertIn("RENEWED", [r.status for r in ctx.records])


# --- 8: a customer approval doesn't outlive its decision ------------------------------------------

class CustomerApprovalTests(_AtAStep):

    def test_a_use_as_is_corrected_to_scrap_drops_its_customer_approval(self):
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        part = self._part("P-R4-8", PartsStatus.QUARANTINED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "ENG-55"})
        d.refresh_from_db()
        self.assertTrue(d.customer_approval_received)
        from unittest.mock import patch
        with patch.object(self.user_a, "has_tenant_perm", return_value=True):   # a QA manager
            correct_decision(d, disposition_type="SCRAP", user=self.user_a,
                             reason="It was cracked after all")
        d.refresh_from_db()
        self.assertEqual((d.disposition_type, d.requires_customer_approval, d.customer_approval_received,
                          d.customer_approval_reference), ("SCRAP", False, False, ""))
