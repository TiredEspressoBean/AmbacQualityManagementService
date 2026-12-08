"""Batch 12 (2026-12-08): the inventory round-3 re-hunt. Each test failed on the code
before its fix.

The counts are driven as CycleCountPage drives them: every Save, scan and Submit resends
EVERY line with the value the counter has entered (Submit saves first).
"""
from datetime import date, timedelta
from decimal import Decimal

from Tracker.tests.test_inventory_hunt_1208 import _CountFixture


class _PageCount(_CountFixture):
    """The count page's saves: the whole list each time."""

    def _save(self, c, values=None):
        """Save the page: every line, with `values` ({id: counted}) entered over what
        the counter had before."""
        from Tracker.services.mes import cycle_count as cc
        c.refresh_from_db()
        values = {str(k): v for k, v in (values or {}).items()}
        cc.record_count(c, [{"kind": l["kind"], "id": l["id"],
                             "counted": values.get(l["id"], l.get("counted"))} for l in c.lines])
        c.refresh_from_db()
        return c

    def _submit(self, c):
        from Tracker.services.mes import cycle_count as cc
        self._save(c)
        cc.submit_count(c, self.user)
        c.refresh_from_db()
        return c

    def _apply(self, c):
        from Tracker.services.mes import cycle_count as cc
        reasons = {f"{v['kind']}:{v['id']}": "NOT_BOOKED" for v in cc.variances(c)
                   if not v["left_alone"]}
        cc.apply_count(c, self.user, note="real", reasons=reasons)
        c.refresh_from_db()
        return c


# --- 1: the reading is kept through resaves (batch 10 regression) -------------------------

class ReadingKeptThroughResavesTests(_PageCount):

    def test_a_draw_between_counting_and_submit_comes_off(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        lot = self._lot("R1", qty="10", where="Rack R1")
        c = cc.start_count(self.tenant, self.user, location="Rack R1")
        self._save(c, {lot.id: 7})                 # counted 7 against 10
        adjust_quantity(lot, new_quantity=Decimal(8), reason="drawn for a job", user=self.user)
        self._apply(self._submit(c))               # Submit resends the 7
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(5))

    def test_a_move_after_counting_is_left_alone(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import move_lot, seed_location
        lot = self._lot("R2", qty="10", where="Rack R2")
        seed_location(self.tenant, "Rack R2B")
        c = cc.start_count(self.tenant, self.user, location="Rack R2")
        self._save(c, {lot.id: 9})
        move_lot(lot, to="Rack R2B", user=self.user, reason="needed on line 2")
        self._save(c)                               # saved again, nothing changed
        [v] = [v for v in cc.variances(c) if v["id"] == str(lot.id)]
        self.assertTrue(v["moved_since"])
        self._apply(self._submit(c))
        lot.refresh_from_db()
        self.assertEqual((lot.location.name, lot.quantity_remaining), ("Rack R2B", Decimal(10)))

    def test_sent_back_and_resubmitted_unchanged_keeps_the_reading(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        lot = self._lot("R3", qty="10", where="Rack R3")
        c = cc.start_count(self.tenant, self.user, location="Rack R3")
        self._save(c, {lot.id: 7})
        self._submit(c)
        adjust_quantity(lot, new_quantity=Decimal(8), reason="drawn for a job", user=self.user)
        cc.send_back(c, self.user, "check the bin again")
        self._apply(self._submit(c))               # recounted the same: 7
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(5))

    def test_a_recount_takes_a_new_reading(self):
        """The other side: a count CHANGED after a draw is read against the system then."""
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        lot = self._lot("R4", qty="10", where="Rack R4")
        c = cc.start_count(self.tenant, self.user, location="Rack R4")
        self._save(c, {lot.id: 7})
        adjust_quantity(lot, new_quantity=Decimal(8), reason="drawn for a job", user=self.user)
        self._save(c, {lot.id: 6})                 # recounted after the draw: 6 against 8
        self._apply(self._submit(c))
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(6))

    def test_a_found_lot_used_up_since_doesnt_fail_the_save(self):
        """A resend re-ran the scan's move check on an unchanged find: one used up since
        made every later Save fail."""
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.material_lot import adjust_quantity
        self._lot("R5-HOME", qty="5", where="Rack R5")
        stray = self._lot("R5", qty="4", where="Rack Elsewhere")
        c = cc.start_count(self.tenant, self.user, location="Rack R5")
        cc.record_count(c, [{"kind": "LOT", "id": str(stray.id), "counted": 4}])   # scanned
        adjust_quantity(stray, new_quantity=Decimal(0), reason="drawn for a job", user=self.user)
        self._save(c)
        self._apply(self._submit(c))
        line = next(l for l in c.lines if l["id"] == str(stray.id))
        self.assertTrue(line["status_changed"])


# --- 2: overlapping counts don't correct the same difference twice -------------------------

class OverlappingCountsTests(_PageCount):

    def test_a_location_count_and_an_item_count(self):
        from Tracker.services.mes import cycle_count as cc
        lot = self._lot("O1", qty="10", where="Rack O1")
        walk = cc.start_count(self.tenant, self.user, location="Rack O1")
        item = cc.start_count(self.tenant, self.user, material=self.bar.id)
        self._save(walk, {lot.id: 7})
        self._save(item, {lot.id: 7})
        self._apply(self._submit(walk))
        self._apply(self._submit(item))
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(7))
        line = next(l for l in item.lines if l["id"] == str(lot.id))
        self.assertTrue(line["recounted"])

    def test_a_second_count_of_the_same_scope_before_the_first_is_applied(self):
        from Tracker.services.mes import cycle_count as cc
        lot = self._lot("O2", qty="10", where="Rack O2")
        first = cc.start_count(self.tenant, self.user, location="Rack O2")
        self._save(first, {lot.id: 7})
        self._submit(first)
        second = cc.start_count(self.tenant, self.user, location="Rack O2")
        self._save(second, {lot.id: 7})
        self._submit(second)
        self._apply(first)
        self._apply(second)
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(7))

    def test_a_count_taken_after_the_other_applied_is_applied(self):
        """Counted after the other count's correction: its reading already has it."""
        from Tracker.services.mes import cycle_count as cc
        lot = self._lot("O3", qty="10", where="Rack O3")
        first = cc.start_count(self.tenant, self.user, material=self.bar.id)
        self._save(first, {lot.id: 7})
        self._apply(self._submit(first))
        walk = cc.start_count(self.tenant, self.user, location="Rack O3")
        self._save(walk, {lot.id: 6})
        self._apply(self._submit(walk))
        lot.refresh_from_db()
        self.assertEqual(lot.quantity_remaining, Decimal(6))


# --- 3: a returned piece isn't delivered -------------------------------------------------

class ReturnedPieceIsStillOwedTests(_CountFixture):

    def test_a_partial_reject_returned_is_owed_again(self):
        from Tracker.models import MaterialLot
        from Tracker.services.mes.material_lot import (
            receive_expected_lot, record_expected_receipt, reopen_remainder,
            split_material_lot,
        )
        due = date.today() + timedelta(days=5)
        a = record_expected_receipt(tenant=self.tenant, quantity=Decimal(100), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-RP", erp_po_line="1")
        receive_expected_lot(a, received_by=self.user, quantity=Decimal(80), remainder="CLOSED")
        a.refresh_from_db()
        MaterialLot.objects.filter(pk=a.pk).update(status="ACCEPTED")
        a.refresh_from_db()
        piece = split_material_lot(a, Decimal(10))
        MaterialLot.objects.filter(pk=piece.pk).update(status="RETURNED", quantity_remaining=0)
        record_expected_receipt(tenant=self.tenant, quantity=Decimal(10), promised_date=due,
                                material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                erp_po_number="PO-RP", erp_po_line="1", replaces=piece)
        a.refresh_from_db()
        expected = reopen_remainder(a, user=self.user, reason="the rest is still owed")
        self.assertEqual(expected.quantity, Decimal(20))


class ReReleasedLineOwesItsOwnGapTests(_CountFixture):
    """5a (user's option 2): PO 4500777/10 imported for 100 and received in full, then
    re-imported for 50 ('Expected again'), 40 received and closed. The dialog said 10
    still owed; the server said nothing was (Max 50 − 140 delivered)."""

    def _import(self, qty):
        from Tracker.services.mes.material_lot import upsert_expected_receipt
        lot, outcome = upsert_expected_receipt(
            tenant=self.tenant, erp_po_number="4500777", erp_po_line="10", quantity=Decimal(qty),
            promised_date=date.today() + timedelta(days=5), material=self.bar,
            supplier=self.acme, unit_of_measure="EA")
        return lot, outcome

    def test_the_re_release_owes_its_own_gap(self):
        from Tracker.serializers.mes_standard import MaterialLotSerializer
        from Tracker.services.mes.material_lot import (
            IMPORT_REOPENED, receive_expected_lot, reopen_remainder,
        )
        first, _ = self._import(100)
        receive_expected_lot(first, received_by=self.user, quantity=Decimal(100))
        second, outcome = self._import(50)
        self.assertEqual(outcome, IMPORT_REOPENED, "fixture: not expected again")
        receive_expected_lot(second, received_by=self.user, quantity=Decimal(40), remainder="CLOSED")
        second.refresh_from_db()
        self.assertEqual(Decimal(MaterialLotSerializer(second).data["still_owed"]), Decimal(10))
        expected = reopen_remainder(second, user=self.user, reason="the slip says 10 follow")
        self.assertEqual(expected.quantity, Decimal(10))

    def test_a_single_release_still_sums_the_line(self):
        """One release, delivered in two: the first delivery closed short is owed nothing
        once the second brought the rest — and the lot says so, so the dialog agrees."""
        from Tracker.serializers.mes_standard import MaterialLotSerializer
        from Tracker.services.mes.material_lot import (
            receive_expected_lot, record_expected_receipt,
        )
        due = date.today() + timedelta(days=5)
        a = record_expected_receipt(tenant=self.tenant, quantity=Decimal(100), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-SR", erp_po_line="1")
        receive_expected_lot(a, received_by=self.user, quantity=Decimal(60), remainder="CLOSED")
        c = record_expected_receipt(tenant=self.tenant, quantity=Decimal(40), promised_date=due,
                                    material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                    erp_po_number="PO-SR", erp_po_line="1")
        receive_expected_lot(c, received_by=self.user, quantity=Decimal(40))
        a.refresh_from_db()
        self.assertEqual(Decimal(MaterialLotSerializer(a).data["still_owed"]), Decimal(0))


# --- 4: an item count's listed lot is counted where it is --------------------------------

class ItemCountListedLotMovedTests(_PageCount):

    def test_a_lot_moved_since_the_snapshot_isnt_moved_back(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import move_lot, seed_location
        lot = self._lot("I4", qty="10", where="Rack I4A")
        seed_location(self.tenant, "Rack I4B")
        c = cc.start_count(self.tenant, self.user, material=self.bar.id)
        move_lot(lot, to="Rack I4B", user=self.user, reason="put away")
        self._save(c, {lot.id: 10})                # entered on its row where it was found
        self.assertEqual([v for v in cc.variances(c) if v["id"] == str(lot.id)], [])
        self._apply(self._submit(c))
        lot.refresh_from_db()
        self.assertEqual(lot.location.name, "Rack I4B")
