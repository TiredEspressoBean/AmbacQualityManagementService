"""Importers round 2: a stock row matching what was LOADED is unchanged (never re-resolved,
never re-applied over UQMES's own changes); one row per delivery; the receipts sheet
records what was taken into stock; names find live current rows only and group by the
record; percentages, "NA" text and identifiers survive the trip."""
import io
from datetime import date, timedelta
from decimal import Decimal

from Tracker.models import BOM, Companies, Material, MaterialLot, PartTypes
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class StockSignatureTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal", ERP_id="SEAL-1", can_buy=True)
        self.vendor = Companies.objects.create(tenant=self.tenant_a, name="Vendor 69", is_supplier=True)

    def _run(self, rows):
        from Tracker.services.mes.stock_import import import_stock_rows
        with tenant_context(self.tenant_a.id):
            return import_stock_rows(tenant=self.tenant_a, rows=rows, user=self.user_a)

    def _lot(self, number):
        return MaterialLot.objects.get(tenant=self.tenant_a, lot_number=number)

    def test_a_loaded_row_is_unchanged_after_a_move_and_isnt_reapplied(self):
        row = {"lot_number": "S-1", "item": "SEAL-1", "quantity": "10", "location": "Bin A"}
        self._run([row])
        from Tracker.models import StorageLocation
        bin_b = StorageLocation.objects.create(tenant=self.tenant_a, name="Bin B")
        lot = self._lot("S-1")
        lot.location = bin_b             # moved in UQMES
        lot.heat_number = "H-77"         # typed in since
        lot.save()
        body = self._run([row])
        self.assertEqual((body["unchanged"], body["errors"]), (1, 0), body)
        lot.refresh_from_db()
        self.assertEqual((lot.location_id, lot.heat_number), (bin_b.id, "H-77"))

    def test_a_changed_row_applies_only_while_the_lot_is_untouched(self):
        self._run([{"lot_number": "S-2", "item": "SEAL-1", "quantity": "10"}])
        body = self._run([{"lot_number": "S-2", "item": "SEAL-1", "quantity": "12"}])
        self.assertEqual(body["updated"], 1, body)
        self.assertEqual(self._lot("S-2").quantity, Decimal(12))
        lot = self._lot("S-2")
        lot.heat_number = "H-1"
        lot.save()
        body = self._run([{"lot_number": "S-2", "item": "SEAL-1", "quantity": "15"}])
        self.assertEqual(body["errors"], 1, body)
        self.assertIn("changed in UQMES since it was loaded", body["rows"][0]["detail"])

    def test_an_unchanged_row_naming_a_since_deleted_supplier_is_unchanged(self):
        row = {"lot_number": "S-3", "item": "SEAL-1", "quantity": "5", "supplier": "Vendor 69"}
        self._run([row])
        self.vendor.delete()
        body = self._run([row])
        self.assertEqual((body["unchanged"], body["errors"]), (1, 0), body)

    def test_case_and_spacing_dont_change_the_signature(self):
        from Tracker.services.mes.stock_import import row_signature
        self.assertEqual(row_signature({"lot_number": "S-4", "item": "SEAL-1", "quantity": "10"}),
                         row_signature({"lot_number": " s-4 ", "item": "seal-1", "quantity": "10.0"}))


class DeliveryRowTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.item = Material.objects.create(tenant=self.tenant_a, name="Bar", part_number="BAR-69")
        soon = date.today() + timedelta(days=5)
        for n, qty, when in (("D-1", 6, soon), ("D-2", 4, soon + timedelta(days=3))):
            MaterialLot.objects.create(tenant=self.tenant_a, lot_number=n, material=self.item,
                                       quantity=Decimal(qty), quantity_remaining=Decimal(qty),
                                       status="ON_ORDER", erp_po_number="PO-69", erp_po_line="1",
                                       promised_date=when, unit_of_measure="EA")
        self.soon = soon

    def _upsert(self, qty, when=None, po="PO-69"):
        from Tracker.services.mes.material_lot import upsert_expected_receipt
        with tenant_context(self.tenant_a.id):
            return upsert_expected_receipt(tenant=self.tenant_a, erp_po_number=po, erp_po_line="1",
                                           quantity=Decimal(qty), promised_date=when or self.soon,
                                           material=self.item)

    def test_the_delivery_total_reads_back_unchanged(self):
        lot, outcome = self._upsert(10)
        self.assertEqual(outcome, "UNCHANGED")

    def test_a_new_total_lands_on_the_newest_lot(self):
        lot, outcome = self._upsert(12, po="po-69")   # same order, any case
        self.assertEqual((outcome, lot.lot_number), ("UPDATED", "D-2"))
        self.assertEqual(MaterialLot.objects.get(lot_number="D-1").quantity, Decimal(6))
        self.assertEqual(MaterialLot.objects.get(lot_number="D-2").quantity, Decimal(6))

    def test_a_total_below_the_older_lots_is_refused(self):
        with self.assertRaises(ValueError):
            self._upsert(5)


class ReceiptsConcessionTests(TenantTestCase):

    def test_a_concession_is_taken_into_stock(self):
        from Tracker.models import QuarantineDisposition
        from Tracker.services.qms.supplier_scorecard import piece_rejected
        lot = MaterialLot.objects.create(tenant=self.tenant_a, lot_number="C-69", quantity=Decimal(5),
                                         quantity_remaining=Decimal(5), unit_of_measure="EA",
                                         status="ACCEPTED", received_date=date.today())
        with tenant_context(self.tenant_a.id):
            QuarantineDisposition.objects.create(
                tenant=self.tenant_a, material_lot=lot, disposition_type="USE_AS_IS",
                decision_authorized_by=self.user_a)
        lots = MaterialLot.objects.filter(pk=lot.pk)
        self.assertTrue(lots.filter(piece_rejected()).exists())                          # scorecard
        self.assertFalse(lots.filter(piece_rejected(concession_is_reject=False)).exists())  # receipts


class NameTests(TenantTestCase):

    def test_a_deleted_records_old_version_isnt_matched(self):
        from Tracker.serializers.csv_import import BaseCSVImportSerializer
        acme = Companies.objects.create(tenant=self.tenant_a, name="Gone Again", is_customer=True)
        current = acme.create_new_version(description="v2")
        current.delete()
        ser = BaseCSVImportSerializer.__new__(BaseCSVImportSerializer)
        ser.tenant = self.tenant_a
        qs = Companies.objects.filter(tenant=self.tenant_a, archived=False)
        self.assertIsNone(ser._unique_match(qs, "name", "Gone Again", "company", Companies))

    def test_a_deleted_part_types_lots_arent_stock_items(self):
        from Tracker.services.mes.expected_receipt_import import stock_item_lots
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Old seal", can_buy=True)
        MaterialLot.objects.create(tenant=self.tenant_a, lot_number="P-69", material_type=pt,
                                   quantity=Decimal(1), quantity_remaining=Decimal(1), status="ACCEPTED")
        pt.delete()
        self.assertFalse(stock_item_lots(MaterialLot.objects.filter(lot_number="P-69")).exists())


class BomImportR2Tests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pump = PartTypes.objects.create(tenant=self.tenant_a, name="Pump", ERP_id="PUMP-100")
        Material.objects.create(tenant=self.tenant_a, name="Bolt", part_number="B-69")
        Material.objects.create(tenant=self.tenant_a, name="Nut", part_number="N-69")

    def _run(self, rows, user=None):
        from Tracker.services.mes.bom_import import import_bom_rows
        with tenant_context(self.tenant_a.id):
            return import_bom_rows(rows, tenant=self.tenant_a, user=user or self.user_a)

    def test_one_bom_named_two_ways_is_one_bom(self):
        body = self._run([{"part_type": "PUMP-100", "material": "B-69", "quantity": "1", "revision": "A"},
                          {"part_type": "Pump", "material": "N-69", "quantity": "2", "revision": "B"}])
        self.assertEqual(body["summary"]["errors"], 2, body)   # one BOM, two revisions: refused

    def test_a_fraction_without_its_sign_is_asked_about(self):
        body = self._run([{"part_type": "Pump", "material": "B-69", "quantity": "1",
                           "is_optional": "yes", "usage_percent": "0.25"}])
        self.assertIn("did you mean 25%", str(body))
        body = self._run([{"part_type": "Pump", "material": "B-69", "quantity": "1",
                           "is_optional": "yes", "usage_percent": "0.5%"}])
        self.assertEqual(body["summary"]["errors"], 0, body)

    def test_an_unchanged_draft_is_unchanged(self):
        rows = [{"part_type": "Pump", "material": "B-69", "quantity": "1"}]
        self._run(rows)
        body = self._run(rows)
        self.assertEqual(body["summary"]["unchanged"], 1, body)

    def test_changing_an_existing_bom_needs_the_change_permission(self):
        from django.contrib.auth import get_user_model
        clerk = get_user_model().objects.create_user(username="clerk69", email="c69@x.test",
                                                     password="x", tenant=self.tenant_a)
        self.grant_tenant_permissions(clerk, self.tenant_a, ["add_bom"])
        self._run([{"part_type": "Pump", "material": "B-69", "quantity": "1"}])
        clerk._current_tenant = self.tenant_a
        body = self._run([{"part_type": "Pump", "material": "B-69", "quantity": "3"}], user=clerk)
        self.assertEqual(body["summary"]["errors"], 1, body)


class ParserR2Tests(TenantTestCase):

    def test_na_text_survives_an_xlsx(self):
        from openpyxl import Workbook
        from Tracker.services.csv_utils import parse_excel_file
        wb = Workbook()
        ws = wb.active
        ws.append(["lot_number", "heat_number"])
        ws.append(["NA", "N/A"])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        rows, _ = parse_excel_file(buf)
        self.assertEqual((rows[0]["lot_number"], rows[0]["heat_number"]), ("NA", "N/A"))

    def test_the_bom_sheet_writes_identifiers(self):
        from Tracker.viewsets.mes_standard import _BOM_SHEET
        cols = dict(_BOM_SHEET)
        self.assertEqual((cols.get("component_type__ref"), cols.get("material__ref")),
                         ("component_type", "material"))
