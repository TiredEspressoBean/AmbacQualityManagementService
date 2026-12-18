"""Batch 59 — proofs for batch 58's three disposition readers (2026-12-17). Each failed
on f2866d59, before 58 put them on QuarantineDisposition.open(): a deleted (archived)
return-to-supplier disposition still read as the lot waiting to go back. API destroy
archives a disposition; it doesn't close it.
"""
from Tracker.tests.test_receiving_phase4 import _Fixture


class DeletedReturnToSupplierTests(_Fixture):

    def _rejected_with_deleted_disposition(self):
        lot = self._lot(lot_number="L-59")
        self.client.post(f"/api/MaterialLots/{lot.id}/reject/", {"whole_lot": True}, format="json")
        lot.refresh_from_db()
        d = lot.dispositions.get()
        self.assertEqual((lot.status, d.disposition_type), ("REJECTED", "RETURN_TO_SUPPLIER"))
        d.delete()
        return lot

    def test_the_lot_list_doesnt_read_it_as_awaiting_return(self):
        lot = self._rejected_with_deleted_disposition()
        # The list / detail annotate _awaiting_return (MaterialLotViewSet.get_queryset).
        self.assertFalse(self.client.get(f"/api/MaterialLots/{lot.id}/").json()["awaiting_return"])

    def test_the_serializer_alone_doesnt_read_it_as_awaiting_return(self):
        from Tracker.serializers.mes_standard import MaterialLotSerializer
        lot = self._rejected_with_deleted_disposition()
        # Not annotated: the serializer's own fallback query.
        self.assertFalse(MaterialLotSerializer().get_awaiting_return(lot))

    def test_it_cant_be_shipped_back_on_a_deleted_decision(self):
        lot = self._rejected_with_deleted_disposition()
        resp = self.client.post(f"/api/MaterialLots/{lot.id}/ship-back/", {}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        lot.refresh_from_db()
        self.assertEqual(lot.status, "REJECTED")
