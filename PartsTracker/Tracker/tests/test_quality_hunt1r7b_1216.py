"""Quality hunt part 1, round 7 (effect-record edges) — 2026-12-16 (batch 48). Each test
failed on the code before its change (batch 46's, 0820ab16).
"""
from Tracker.models import Parts, PartsStatus, QuarantineDisposition, WorkOrder
from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt1r6_1216 import _Held, _as_qa


def _effect(d):
    return QuarantineDisposition.objects.get(pk=d.pk).effect


class EffectEdgeTests(_Held):

    def test_a_decision_superseded_while_waiting_gets_its_record(self):              # 1
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        first = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        second = make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=first.ncr)
        decide_disposition(first, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-48"})          # waits on the twin
        decide_disposition(second, disposition_type="REWORK", authorized_by=self.user_a)
        e = _effect(first)
        self.assertEqual((e or {}).get("kind"), "NO_EFFECT")
        self.assertEqual(e.get("governed_by"), str(second.pk))

    def test_a_moot_close_clears_the_effect(self):                                   # 2
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        rework = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(rework, disposition_type="REWORK", authorized_by=self.user_a)
        scrap = make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=rework.ncr)
        decide_disposition(scrap, disposition_type="SCRAP", authorized_by=self.user_a)
        rework.refresh_from_db()
        self.assertEqual((rework.current_state, rework.effect), ("CLOSED", None))
        self.assertIn("It had been carried out", rework.resolution_notes)

    def test_send_to_rework_doesnt_join_a_carried_out_release(self):                 # 3
        from Tracker.services.qms.disposition import decide_disposition, record_operator_rework
        part = self._held()
        released = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(released, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-48"})
        part.refresh_from_db()
        d = record_operator_rework(part, self.user_a, "Found a burr after all")
        self.assertNotEqual(d.pk, released.pk)
        self.assertEqual(_effect(released)["kind"], "RELEASED")

    def test_a_corrections_reopen_is_kept_when_the_corrected_decision_waits(self):   # 4
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()                                   # the order's only unit
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        self.assertEqual(WorkOrder.objects.get(pk=self.wo.pk).workorder_status, "CANCELLED")
        make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=d.ncr)  # undecided twin
        self._correct(d, "USE_AS_IS")
        e = _effect(d)
        self.assertEqual((e or {}).get("kind"), "WAITING")
        self.assertEqual(e["reopened_order"]["status"], "CANCELLED")

    def test_a_carried_out_rework_governing_again_isnt_counted_twice(self):          # 5
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        rework = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(rework, disposition_type="REWORK", authorized_by=self.user_a)
        # Held again at the same step by a second finding, decided use as is: the rework
        # still governs.
        Parts.objects.filter(pk=part.pk).update(part_status=PartsStatus.QUARANTINED)
        later = make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=rework.ncr)
        decide_disposition(later, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-48"})
        part.refresh_from_db()
        self.assertEqual((part.part_status, part.total_rework_count), (PartsStatus.REWORK_NEEDED, 1))
