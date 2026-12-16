"""Quality hunt part 2, round 5 — 2026-12-16 (batch 42). Each test failed on the code
before its fix.

1: a corrected verdict on the lot that tipped a switch reverts the switch, either way.
2: a piece a partial reject gave its own disposition has left its delivery. 3: no partial
reject while a whole-lot request is open. 4: declining a request closes only its own
disposition; confirming one with no disposition is refused.
"""
from decimal import Decimal

from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt2r4_1215 import WithdrawnVerdictTests
from Tracker.tests.test_receiving_hunt_1110 import _Fixture as _HuntFixture


# --- 1 ---------------------------------------------------------------------------------------

class CorrectedTippingLotTests(WithdrawnVerdictTests):

    def test_fail_to_pass_on_the_tipping_lot_reverts_tightened(self):
        from Tracker.services.qms import severity_switching as sw
        from Tracker.services.qms.receiving_inspection import evaluate_lot_acceptance
        sw.update_after_lot(self._report("FAIL", defectives_found=3))
        tipping = self._report("PENDING", defectives_found=3)
        evaluate_lot_acceptance(tipping)
        self.assertEqual(self._severity(), "TIGHTENED")
        tipping.defectives_found = 0                                   # a typo: it passed
        tipping.save(update_fields=["defectives_found"])
        evaluate_lot_acceptance(tipping)
        tipping.refresh_from_db()
        self.assertEqual(tipping.status, "PASS")
        self.assertEqual(self._severity(), "NORMAL")

    def test_pass_to_fail_on_the_tipping_lot_counts_in_the_regime_it_left(self):
        from Tracker.services.qms import severity_switching as sw
        from Tracker.services.qms.receiving_inspection import evaluate_lot_acceptance
        for _ in range(9):
            sw.update_after_lot(self._report("PASS", defectives_found=0))
        tipping = self._report("PENDING", defectives_found=0)
        evaluate_lot_acceptance(tipping)                               # the tenth accept
        self.assertEqual(self._severity(), "REDUCED")
        tipping.defectives_found = 3                                   # it failed after all
        tipping.save(update_fields=["defectives_found"])
        evaluate_lot_acceptance(tipping)
        self.assertEqual(self._severity(), "NORMAL")
        # Counted in the normal regime it was decided in: one more reject is two in five.
        sw.update_after_lot(self._report("FAIL", defectives_found=3))
        self.assertEqual(self._severity(), "TIGHTENED")


# --- 2, 3, 4 ---------------------------------------------------------------------------------

class DeliveryAndRequestTests(_HuntFixture):

    def test_a_partial_rejects_piece_has_left_its_delivery(self):                        # 2
        from unittest.mock import patch
        from Tracker.services.qms import receiving_inspection as ri
        from Tracker.services.qms.disposition import correct_decision
        from Tracker.services.qms.lot_reject import reject_lot
        lot = self._lot()
        child, d, _ = reject_lot(self._report(lot), self.qa, rejected_quantity=Decimal(10))
        child.refresh_from_db()
        self.assertFalse(child.follows_parent)
        with patch.object(self.qa, "has_tenant_perm", return_value=True):
            correct_decision(d, disposition_type="USE_AS_IS", user=self.qa,
                             reason="Within tolerance on re-check",
                             customer_approval={"reference": "CONC-42"})
        child.refresh_from_db()
        self.assertEqual(child.status, "ACCEPTED")
        ri.place_manual_hold(child, self.qa, "Suspect plating")      # held on its own
        child.refresh_from_db()
        self.assertEqual(child.status, "QUARANTINE")

    def test_no_partial_reject_while_a_whole_lot_request_is_open(self):                  # 3
        from Tracker.services.qms.lot_reject import reject_lot
        lot = self._lot()
        report = self._report(lot)
        reject_lot(report, self.inspector, whole_lot=True)           # a request
        lot.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "decline or confirm the open request first"):
            reject_lot(report, self.qa, rejected_quantity=Decimal(10))

    def test_confirming_a_request_with_no_disposition_is_refused(self):                  # 4
        from Tracker.models import QuarantineDisposition
        from Tracker.services.qms.lot_reject import confirm_whole_lot_reject, reject_lot
        lot = self._lot()
        reject_lot(self._report(lot), self.inspector, whole_lot=True)
        QuarantineDisposition.objects.filter(material_lot=lot).update(current_state="CLOSED")  # tenant-safe: fixture
        lot.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "no open decision to confirm"):
            confirm_whole_lot_reject(lot, self.qa)
        lot.refresh_from_db()
        self.assertNotEqual(lot.status, "REJECTED")

    def test_declining_a_request_closes_only_its_own_disposition(self):                  # 4
        from Tracker.services.qms.lot_reject import decline_whole_lot_request, reject_lot
        lot = self._lot()
        reject_lot(self._report(lot), self.inspector, whole_lot=True)
        lot.refresh_from_db()
        other = make_disposition(tenant=self.tenant, material_lot=lot,
                                 disposition_type="USE_AS_IS", current_state="IN_PROGRESS")
        decline_whole_lot_request(lot, self.qa, "Within spec")
        other.refresh_from_db()
        self.assertEqual(other.current_state, "IN_PROGRESS")
