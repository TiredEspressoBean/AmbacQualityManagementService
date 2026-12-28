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
