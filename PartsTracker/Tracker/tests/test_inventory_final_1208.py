"""Batch 13 (2026-12-08), from the Fable final check of the inventory slice. Each test
failed on the code before its fix.

1. Receiving records what was ordered on every receipt, and what a PO line still owes
   is worked out from those recorded facts, per delivery, rather than guessed from the
   line's largest recorded order.
2. An applied item count credits only the lines actually counted.
"""
from datetime import date, timedelta
from decimal import Decimal
from importlib import import_module

from Tracker.tests.test_inventory_hunt_1208 import _CountFixture


class _Line(_CountFixture):
    """A PO line of bar stock from Acme."""

    def _expect(self, qty, po="PO-F", line="1", **kw):
        from Tracker.services.mes.material_lot import record_expected_receipt
        return record_expected_receipt(tenant=self.tenant, quantity=Decimal(qty),
                                       promised_date=date.today() + timedelta(days=5),
                                       material=self.bar, unit_of_measure="ft", supplier=self.acme,
                                       erp_po_number=po, erp_po_line=line, **kw)

    def _receive(self, lot, qty, remainder=None):
        from Tracker.services.mes.material_lot import receive_expected_lot
        receive_expected_lot(lot, received_by=self.user, quantity=Decimal(qty), remainder=remainder)
        lot.refresh_from_db()
        return lot

    def _return_piece(self, lot, qty):
        """A piece of `lot` rejected and sent back, with a replacement expected."""
        from Tracker.models import MaterialLot
        from Tracker.services.mes.material_lot import split_material_lot
        piece = split_material_lot(lot, Decimal(qty))
        MaterialLot.objects.filter(pk=piece.pk).update(status="RETURNED", quantity_remaining=0)
        return self._expect(qty, replaces=piece)

    def _on_order(self, po="PO-F"):
        from django.db.models import Sum
        from Tracker.models import MaterialLot
        return MaterialLot.objects.filter(tenant=self.tenant, erp_po_number=po,
                                          status="ON_ORDER").aggregate(q=Sum("quantity"))["q"] or 0


class ReceiptRecordsTheOrderTests(_Line):

    def test_an_exact_delivery_records_what_was_ordered(self):
        lot = self._receive(self._expect(50), 50)
        self.assertEqual(lot.ordered_quantity, Decimal(50))


class StillOwedFromRecordedFactsTests(_Line):

    def test_a_replacement_closed_short_after_an_exact_delivery(self):
        """Fable: 100 of 100 exact; a piece of 10 returned and replaced; the replacement
        came 8 and was closed short by mistake. Reopening said nothing was owed."""
        from Tracker.services.mes.material_lot import reopen_remainder, still_owed
        a = self._receive(self._expect(100), 100)
        r = self._receive(self._return_piece(a, 10), 8, remainder="CLOSED")
        self.assertEqual(still_owed(r), Decimal(2))
        self.assertEqual(reopen_remainder(r, user=self.user, reason="2 more coming").quantity,
                         Decimal(2))

    def test_a_replacement_doesnt_reopen_its_deliverys_shortfall(self):
        """The mirror: the delivery came 100 of 120 and was closed — its 20 stays closed;
        reopening the replacement owes the replacement's 2, not 22."""
        from Tracker.services.mes.material_lot import still_owed
        a = self._receive(self._expect(120), 100, remainder="CLOSED")
        r = self._receive(self._return_piece(a, 10), 8, remainder="CLOSED")
        self.assertEqual((still_owed(r), still_owed(a)), (Decimal(2), Decimal(20)))

    def test_corrected_down_after_the_remainder_arrived(self):
        """Fable plausible 2: 100 of 120, the rest back-ordered and since received; the
        delivery corrected to 90. The 10 now owed went nowhere — nothing left on order to
        grow."""
        from Tracker.models import MaterialLot
        from Tracker.services.mes.material_lot import correct_receipt
        a = self._receive(self._expect(120), 100, remainder="BACKORDERED")
        rest = MaterialLot.objects.get(tenant=self.tenant, erp_po_number="PO-F", status="ON_ORDER")
        self._receive(rest, 20)
        correct_receipt(a, new_quantity=Decimal(90), reason="keyed 100, 90 came", user=self.user)
        self.assertEqual(self._on_order(), 10)


class BackfillOrderedQuantityTests(_Line):

    def test_received_deliveries_on_a_po_line_get_their_quantity(self):
        from django.apps import apps
        from Tracker.models import MaterialLot
        migration = import_module("Tracker.migrations.0345_backfill_materiallot_ordered_quantity")
        exact = self._lot("BF-1", qty="40")
        MaterialLot.objects.filter(pk=exact.pk).update(erp_po_number="PO-BF", erp_po_line="1",
                                                       ordered_quantity=None)
        no_po = self._lot("BF-2", qty="15")
        open_ = self._expect(30, po="PO-BF2")
        for _ in range(2):   # idempotent
            migration.backfill(apps, None)
        got = {l.lot_number: l.ordered_quantity
               for l in MaterialLot.objects.filter(pk__in=[exact.pk, no_po.pk, open_.pk])}
        self.assertEqual(got, {"BF-1": Decimal(40), "BF-2": None, open_.lot_number: None})


class ItemCountCreditsOnlyCountedLinesTests(_CountFixture):
    """User ruling: an item count over shelves A and B, B left blank — B stays due."""

    def test_a_blank_line_leaves_its_shelf_due(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.count_cadence import count_status
        a = self._lot("IC-A", qty="10", where="Shelf A")
        self._lot("IC-B", qty="10", where="Shelf B")
        c = cc.start_count(self.tenant, self.user, material=self.bar.id)
        cc.record_count(c, [{"kind": "LOT", "id": str(a.id), "counted": 10}])
        cc.submit_count(c, self.user)
        cc.apply_count(c, self.user, note="", reasons={})
        status = count_status(self.tenant, "MATERIAL", self.bar.id)
        last = {d.location: d.last_counted for d in status.locations}
        self.assertIsNotNone(last["Shelf A"])
        self.assertIsNone(last["Shelf B"])
