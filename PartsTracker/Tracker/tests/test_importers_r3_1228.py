"""Importers round 3: the stock signature rule's edges — a lot at receiving, an item
switched between part and material, Needs inspection on accepted stock, a baseline that a
"no change" row never renews once UQMES touched the lot — plus percent exports, delivery
keys, inactive current locations, NaN and blank units."""
from datetime import date
from decimal import Decimal
from unittest import mock

from Tracker.models import BOM, BOMLine, Material, MaterialLot, PartTypes, StorageLocation
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class StockEdgeTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal", ERP_id="SEAL-3", can_buy=True)
        Material.objects.create(tenant=self.tenant_a, name="Shim", part_number="SHIM-3")

    def _run(self, rows):
        from Tracker.services.mes.stock_import import import_stock_rows
        with tenant_context(self.tenant_a.id):
            return import_stock_rows(tenant=self.tenant_a, rows=rows, user=self.user_a)

    def _lot(self, n):
        return MaterialLot.objects.get(tenant=self.tenant_a, lot_number=n)

    def test_a_lot_at_receiving_isnt_rewritten(self):
        row = {"lot_number": "R3-1", "item": "SEAL-3", "quantity": "10", "needs_inspection": "Yes"}
        with mock.patch("Tracker.services.qms.receiving_inspection.resolve_receiving_step",
                        return_value=object()), \
                mock.patch("Tracker.services.qms.receiving_inspection.route_received_lot"):
            self._run([row])
            body = self._run([{**row, "quantity": "12"}])
        self.assertEqual(body["errors"], 1, body)
        self.assertIn("at receiving", body["rows"][0]["detail"])
        self.assertEqual(self._lot("R3-1").quantity, Decimal(10))

    def test_switching_the_item_between_part_and_material_is_one_change(self):
        self._run([{"lot_number": "R3-2", "item": "SEAL-3", "quantity": "5"}])
        body = self._run([{"lot_number": "R3-2", "item": "SHIM-3", "quantity": "5"}])
        self.assertEqual((body["updated"], body["errors"]), (1, 0), body)
        lot = self._lot("R3-2")
        self.assertEqual((lot.material.part_number, lot.material_type_id), ("SHIM-3", None))

    def test_needs_inspection_on_accepted_stock_is_refused(self):
        self._run([{"lot_number": "R3-3", "item": "SEAL-3", "quantity": "5"}])
        with mock.patch("Tracker.services.qms.receiving_inspection.resolve_receiving_step",
                        return_value=object()):
            body = self._run([{"lot_number": "R3-3", "item": "SEAL-3", "quantity": "5",
                               "needs_inspection": "Yes"}])
        self.assertEqual(body["errors"], 1, body)
        self.assertIn("Already loaded as accepted stock", body["rows"][0]["detail"])

    def test_a_no_change_row_never_renews_a_touched_lots_baseline(self):
        row = {"lot_number": "R3-4", "item": "SEAL-3", "quantity": "5"}
        self._run([row])
        lot = self._lot("R3-4")
        lot.heat_number = "H-3"
        lot.save()                                     # touched in UQMES
        self._run([{**row, "item": "seal-3"}])         # agrees (same signature, other case)
        self._run([{**row, "unit": "EA"}])             # agrees on values, new signature
        body = self._run([{**row, "quantity": "6"}])
        self.assertEqual(body["errors"], 1, body)
        self.assertIn("changed in UQMES", body["rows"][0]["detail"])

    def test_a_lot_in_a_retired_location_can_be_updated_but_not_moved_into_one(self):
        old = StorageLocation.objects.create(tenant=self.tenant_a, name="Old rack")
        self._run([{"lot_number": "R3-5", "item": "SEAL-3", "quantity": "5", "location": "Old rack"}])
        StorageLocation.objects.filter(pk=old.pk).update(is_active=False)
        body = self._run([{"lot_number": "R3-5", "item": "SEAL-3", "quantity": "7", "location": "Old rack"}])
        self.assertEqual((body["updated"], body["errors"]), (1, 0), body)
        self._run([{"lot_number": "R3-6", "item": "SEAL-3", "quantity": "1"}])
        body = self._run([{"lot_number": "R3-6", "item": "SEAL-3", "quantity": "1", "location": "Old rack"}])
        self.assertEqual(body["errors"], 1, body)

    def test_nan_is_not_a_quantity(self):
        body = self._run([{"lot_number": "R3-7", "item": "SEAL-3", "quantity": "nan"}])
        self.assertEqual(body["errors"], 1, body)

    def test_a_blank_unit_leaves_the_loaded_one(self):
        self._run([{"lot_number": "R3-8", "item": "SEAL-3", "quantity": "5", "unit": "BOX"}])
        self._run([{"lot_number": "R3-8", "item": "SEAL-3", "quantity": "6"}])
        self.assertEqual(self._lot("R3-8").unit_of_measure, "BOX")


class ExportAndKeyTests(TenantTestCase):

    def test_a_usage_percentage_exports_with_its_sign(self):
        from Tracker.viewsets.mes_standard import BOMLineViewSet
        pump = PartTypes.objects.create(tenant=self.tenant_a, name="Pump 3", ERP_id="P-3")
        bolt = Material.objects.create(tenant=self.tenant_a, name="Bolt 3", part_number="B-3")
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=pump, revision="A")
        line = BOMLine.objects.create(tenant=self.tenant_a, bom=bom, material=bolt, quantity=1,
                                      line_number=1, is_optional=True, usage_percent=Decimal("0.50"))
        data = [{"id": line.pk}]
        vs = BOMLineViewSet()
        with tenant_context(self.tenant_a.id):
            vs._fill_virtual_columns(BOMLine, data, ["usage_percent__pct", "bom__part_type__ref"],
                                     vs.export_virtual_columns)
        self.assertEqual((data[0]["usage_percent__pct"], data[0]["bom__part_type__ref"]), ("0.5%", "P-3"))

    def test_one_delivery_in_two_cases_is_one_delivery(self):
        from Tracker.models.mes_standard import delivery_key
        self.assertEqual(delivery_key("po-77", "10a", ""), delivery_key("PO-77 ", "10A", "1"))
        from Tracker.services.mes.expected_receipt_import import import_expected_rows
        Material.objects.create(tenant=self.tenant_a, name="Rod", part_number="ROD-3")
        rows = [{"po": "PO-77", "line": "10a", "item": "ROD-3", "quantity": "1", "promised": "2027-01-10"},
                {"po": "PO-77", "line": "10A", "item": "ROD-3", "quantity": "2", "promised": "2027-01-10"}]
        with tenant_context(self.tenant_a.id):
            body = import_expected_rows(tenant=self.tenant_a, rows=rows)
        self.assertEqual(body["errors"], 2, body)


class RoundFourTests(TenantTestCase):
    """Importers round 4: the filled workbook carries every column its BOM sheet reads;
    lots UQMES made are UQMES's; opening balances aren't receipts."""

    def test_the_filled_workbook_bom_sheet_round_trips_a_half_percent_line(self):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from Tracker.services.core.master_workbook import SHEETS, _existing_rows, _viewset
        from Tracker.services.mes.bom_import import import_bom_rows
        pump = PartTypes.objects.create(tenant=self.tenant_a, name="Pump R4", ERP_id="P-R4")
        Material.objects.create(tenant=self.tenant_a, name="Bolt R4", part_number="B-R4")
        with tenant_context(self.tenant_a.id):
            import_bom_rows([{"part_type": "P-R4", "material": "B-R4", "quantity": "1",
                              "is_optional": "yes", "usage_percent": "0.5%"}],
                            tenant=self.tenant_a, user=self.user_a)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["view_bomline", "view_bom", "add_bom",
                                                                    "change_bom", "add_bomline", "change_bomline",
                                                                    "full_tenant_access"])
        req = Request(APIRequestFactory().get("/"))
        req.user, req.tenant = self.user_a, self.tenant_a
        self.user_a._current_tenant = self.tenant_a
        sheet = next(s for s in SHEETS if s.title == "BOMs")
        with tenant_context(self.tenant_a.id):
            columns, rows = _existing_rows(sheet, _viewset(sheet, req), req)
            labels = {c.lower() for c in columns}
            self.assertTrue({"part_type", "usage_percent", "revision"} <= labels, columns)
            body = import_bom_rows([dict(zip(columns, r)) for r in rows], tenant=self.tenant_a, user=self.user_a)
        self.assertEqual(body["summary"]["unchanged"], 1, body)
        line = BOM.objects.get(part_type=pump, archived=False).lines.get(archived=False)
        self.assertEqual(line.usage_percent, Decimal("0.5"))

    def _run(self, rows):
        from Tracker.services.mes.stock_import import import_stock_rows
        with tenant_context(self.tenant_a.id):
            return import_stock_rows(tenant=self.tenant_a, rows=rows, user=self.user_a)

    def test_a_lot_uqmes_received_isnt_the_sheets(self):
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal R4", ERP_id="SEAL-R4", can_buy=True)
        lot = MaterialLot.objects.create(tenant=self.tenant_a, lot_number="WALK-1",
                                         material_type=PartTypes.objects.get(ERP_id="SEAL-R4"),
                                         quantity=Decimal(5), quantity_remaining=Decimal(5),
                                         status="ACCEPTED", received_by=self.user_a)
        body = self._run([{"lot_number": "WALK-1", "item": "SEAL-R4", "quantity": "9"}])
        self.assertEqual(body["in_use"], 1, body)
        lot.refresh_from_db()
        self.assertEqual((lot.quantity, lot.import_signature), (Decimal(5), ""))

    def test_a_held_accepted_lot_is_changed_in_uqmes_not_at_receiving(self):
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal R4b", ERP_id="SEAL-R4B", can_buy=True)
        self._run([{"lot_number": "HELD-1", "item": "SEAL-R4B", "quantity": "5"}])
        MaterialLot.objects.filter(lot_number="HELD-1").update(status="QUARANTINE", held_from="ACCEPTED")
        body = self._run([{"lot_number": "HELD-1", "item": "SEAL-R4B", "quantity": "6"}])
        self.assertIn("changed in UQMES", body["rows"][0]["detail"])

    def test_opening_balances_arent_receipts(self):
        from Tracker.services.mes.receipt_export import receipt_rows
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal R4c", ERP_id="SEAL-R4C", can_buy=True)
        self._run([{"lot_number": "OPEN-1", "item": "SEAL-R4C", "quantity": "5"}])
        with tenant_context(self.tenant_a.id):
            lots = [r["Our Lot"] for r in receipt_rows(self.tenant_a, date(2000, 1, 1), date(2100, 1, 1))]
        self.assertNotIn("OPEN-1", lots)

    def test_an_exact_erp_id_wins(self):
        from Tracker.services.mes.bom_import import _part_type
        a = PartTypes.objects.create(tenant=self.tenant_a, name="Gear", ERP_id="X-1")
        PartTypes.objects.create(tenant=self.tenant_a, name="X-1", ERP_id="Y-2")
        with tenant_context(self.tenant_a.id):
            self.assertEqual(_part_type("X-1", "part_type").pk, a.pk)


class StepRefTests(TenantTestCase):

    def test_a_bare_name_never_finds_a_superseded_step(self):
        from rest_framework import serializers
        from Tracker.models import Steps
        from Tracker.services.step_refs import resolve_step_ref
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="PT 3")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Old name")
        with tenant_context(self.tenant_a.id):
            step.create_new_version(name="New name", change_description="renamed")
            with self.assertRaises(serializers.ValidationError):
                resolve_step_ref("Old name")
