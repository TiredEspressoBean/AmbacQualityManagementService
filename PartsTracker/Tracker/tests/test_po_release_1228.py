"""An expected delivery is PO + line + release (user decision 2026-12-21): a new release is a
new delivery, one delivery twice in a file is refused, and what follows a delivery keeps
its release."""
from datetime import date, timedelta
from decimal import Decimal

from Tracker.models import MaterialLot, PartTypes
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class PoReleaseTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal", ERP_id="SEAL-R", can_buy=True)

    def _import(self, rows):
        from Tracker.services.mes.expected_receipt_import import import_expected_rows
        with tenant_context(self.tenant_a.id):
            return import_expected_rows(tenant=self.tenant_a, rows=rows)

    def _row(self, release, promised, qty="100"):
        return {"po": "PO-R", "line": "10", "release": release, "item": "SEAL-R",
                "quantity": qty, "promised": promised}

    def test_two_releases_are_two_deliveries(self):
        body = self._import([self._row("", "2027-01-15"), self._row("2", "2027-02-15")])
        self.assertEqual([r["outcome"] for r in body["rows"]], ["CREATED", "CREATED"], body)
        lots = MaterialLot.objects.filter(erp_po_number="PO-R").order_by("promised_date")
        self.assertEqual([(l.erp_po_release, str(l.promised_date)) for l in lots],
                         [("", "2027-01-15"), ("2", "2027-02-15")])
        again = self._import([self._row("1", "2027-01-15"), self._row("2", "2027-03-01")])
        self.assertEqual([r["outcome"] for r in again["rows"]], ["UNCHANGED", "UPDATED"], again)

    def test_one_delivery_twice_in_a_file_is_refused(self):
        body = self._import([self._row("", "2027-01-15"), self._row("1", "2027-02-15")])
        self.assertEqual(body["errors"], 2, body)
        self.assertIn("rows 1, 2", body["rows"][0]["detail"])
        self.assertFalse(MaterialLot.objects.filter(erp_po_number="PO-R").exists())

    def test_a_back_order_keeps_its_release_and_the_line_query_is_per_release(self):
        from Tracker.services.mes.material_lot import record_expected_receipt, still_owed
        seal = PartTypes.objects.get(ERP_id="SEAL-R")
        r1 = record_expected_receipt(tenant=self.tenant_a, quantity=Decimal(50),
                                     promised_date=date.today() + timedelta(days=5),
                                     material_type=seal, erp_po_number="PO-R", erp_po_line="10")
        r2 = record_expected_receipt(tenant=self.tenant_a, quantity=Decimal(70),
                                     promised_date=date.today() + timedelta(days=30),
                                     material_type=seal, erp_po_number="PO-R", erp_po_line="10",
                                     erp_po_release="2")
        self.assertEqual(list(MaterialLot.objects.on_delivery_line("PO-R", "10", "1")), [r1])
        self.assertEqual(list(MaterialLot.objects.on_delivery_line_of(r2)), [r2])
        # Received short with the rest back-ordered: the remainder is on release 2.
        from Tracker.services.mes.material_lot import receive_expected_lot
        receive_expected_lot(r2, quantity=Decimal(40), received_by=self.user_a,
                             remainder="BACKORDERED")
        rest = MaterialLot.objects.on_delivery_line("PO-R", "10", "2").filter(status="ON_ORDER").get()
        self.assertEqual((rest.quantity, rest.erp_po_release), (Decimal(30), "2"))
        r1.refresh_from_db()
        self.assertEqual(still_owed(r1), Decimal(0))   # release 1 owes nothing of release 2's

    def test_the_po_reads_with_its_release(self):
        from Tracker.services.mes.material_lot import delivery_label, po_reference
        lot = MaterialLot(erp_po_number="4500123", erp_po_line="10", erp_po_release="2")
        self.assertEqual(po_reference(lot), "4500123 / 10 / release 2")
        self.assertEqual(delivery_label("4500123", "10", "1"), "PO 4500123 line 10")
