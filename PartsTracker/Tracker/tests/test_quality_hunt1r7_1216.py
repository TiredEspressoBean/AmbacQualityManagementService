"""Quality hunt part 1, round 7 — 2026-12-16 (batch 47, hotfix). Each test failed on the
code before its change (batch 45's, 4e8f293c), except the guard that an undone rework
still refuses a hand close.

A rework whose 2e close was refused (containment missing on a Major NCR) stayed open for
good: "rework not done" was judged from the record's state. It is now a fact read off
the effect record and the part's visits (part_decisions.rework_done).
"""
from django.utils import timezone

from Tracker.models import Parts, QuarantineDisposition, StepExecution
from Tracker.tests import test_disposition_rework_routing as routing
from Tracker.tests.base import make_disposition


class DoneReworkClosesTests(routing.DispositionReworkRoutingTests):

    def _sent_to_rework_and_reworked(self):
        """An operator's Send to rework (a Major NCR, no containment), reworked, passed
        and back at the check — and 2e's close refused for the missing containment."""
        from Tracker.services.mes.parts import _close_open_rework_disposition
        from Tracker.services.mes.splits import split_part_from_lot
        from Tracker.services.qms.disposition import note_moved, record_operator_rework
        StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.task_step,
                                     visit_number=1, status="IN_PROGRESS", started_at=timezone.now())
        Parts.objects.filter(pk=self.part.pk).update(part_status="IN_PROGRESS")
        self.part.refresh_from_db()
        d = record_operator_rework(self.part, self.user, "Burr on the bore")
        split_part_from_lot(part=self.part, reason="rework", user=self.user,
                            rework_target_step=self.rework_step, notes="Burr on the bore")
        note_moved(d)
        # The rework visit done and passed; the part back at the check.
        StepExecution.objects.filter(part=self.part, step=self.rework_step, exited_at__isnull=True).update(
            status="COMPLETED", started_at=timezone.now(), exited_at=timezone.now())
        Parts.objects.filter(pk=self.part.pk).update(step=self.task_step, part_status="IN_PROGRESS")
        self.part.refresh_from_db()
        _close_open_rework_disposition(self.part, self.user)
        d.refresh_from_db()
        self.assertNotEqual(d.current_state, "CLOSED")   # refused: containment missing
        return d

    def test_recording_containment_closes_the_done_rework(self):
        from Tracker.services.qms.ncr import record_containment
        d = self._sent_to_rework_and_reworked()
        record_containment(d.ncr, action="Rest of the lot checked for burrs", user=self.user)
        d.refresh_from_db()
        self.assertEqual(d.current_state, "CLOSED")

    def test_qa_can_close_a_done_rework_by_hand(self):
        from Tracker.models import NCR
        from Tracker.services.qms.disposition import complete_disposition_resolution
        d = self._sent_to_rework_and_reworked()
        # Containment written straight onto the NCR: no retry, so QA's own Close is tried.
        NCR.objects.filter(pk=d.ncr_id).update(containment_action="Lot checked",
                                               containment_completed_at=timezone.now())
        complete_disposition_resolution(QuarantineDisposition.objects.get(pk=d.pk), self.user)
        d.refresh_from_db()
        self.assertEqual(d.current_state, "CLOSED")

    def _rework_passed(self):
        """The rework visit done and passed; the part back at the check."""
        StepExecution.objects.filter(part=self.part, step=self.rework_step, exited_at__isnull=True).update(
            status="COMPLETED", started_at=timezone.now(), exited_at=timezone.now())
        Parts.objects.filter(pk=self.part.pk).update(step=self.task_step, part_status="IN_PROGRESS")
        self.part.refresh_from_db()

    def test_2e_closes_an_earlier_rework_done_by_the_same_pass(self):
        # A first rework whose re-inspection failed at the rework step, a second decided
        # there and done: the pass finishes both.
        from Tracker.services.mes.parts import _close_open_rework_disposition
        from Tracker.services.qms.disposition import route_after_decision
        first = self._rework_disposition()
        route_after_decision(first, self.user)
        second = make_disposition(tenant=self.tenant, part=self.part, step=self.rework_step,
                                  disposition_type="REWORK", severity="MINOR", description="again")
        self._rework_passed()
        _close_open_rework_disposition(self.part, self.user)
        states = set(QuarantineDisposition.objects.filter(pk__in=[first.pk, second.pk])
                     .values_list("current_state", flat=True))
        self.assertEqual(states, {"CLOSED"})

    def test_a_reopened_done_rework_closes_by_hand(self):
        from Tracker.services.mes.parts import _close_open_rework_disposition
        from Tracker.services.qms.disposition import (
            complete_disposition_resolution, reopen_disposition, route_after_decision,
        )
        d = self._rework_disposition()
        route_after_decision(d, self.user)
        self._rework_passed()
        _close_open_rework_disposition(self.part, self.user)
        reopen_disposition(QuarantineDisposition.objects.get(pk=d.pk), self.user, "Closed too soon")
        complete_disposition_resolution(QuarantineDisposition.objects.get(pk=d.pk), self.user)
        d.refresh_from_db()
        self.assertEqual(d.current_state, "CLOSED")

    def test_an_undone_rework_still_refuses_a_hand_close(self):                    # guard
        from Tracker.services.qms.disposition import complete_disposition_resolution, route_after_decision
        disp = self._rework_disposition()
        route_after_decision(disp, self.user)
        with self.assertRaisesMessage(ValueError, "closes itself"):
            complete_disposition_resolution(QuarantineDisposition.objects.get(pk=disp.pk), self.user)
