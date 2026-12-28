"""Importers: a file is read as written (encoding, the export's guard), names find the live
current row, an export loads back untouched, and a sheet's numbers are whole numbers."""
import io
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from openpyxl import load_workbook
from rest_framework.test import APITestCase

from Tracker.models import Companies, MaterialLot, PartTypes
from Tracker.tests.base import TenantTestCase
from Tracker.tests.io_base import ImportExportTestCase
from Tracker.tests.test_master_workbook import MasterWorkbookTests
from Tracker.utils.tenant_context import reset_current_tenant, set_current_tenant_id, tenant_context


# --- 1. A file's text, read as written -----------------------------------------------------

class EncodingTests(TenantTestCase):

    def test_excel_windows_csv_keeps_its_symbols(self):
        from Tracker.services.csv_utils import decode_file_content
        for text in ("name\nRing Ø 25 mm\n", "name\nShim ½ in\n", "name\nSeal 70°F µm\n"):
            for enc in ("cp1252", "utf-8", "utf-8-sig"):
                self.assertEqual(decode_file_content(text.encode(enc)).lstrip("﻿"), text, enc)


# --- 2 / 3. Names and ids find the live, current row ----------------------------------------

class CompanyByNameTests(TenantTestCase):

    def test_an_edited_company_is_found_by_its_name(self):
        from Tracker.services.core.companies import company_by_name
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme Seals")
        current = acme.create_new_version(description="new address")
        self.assertEqual(company_by_name(self.tenant_a, "acme seals").pk, current.pk)

    def test_a_deleted_company_isnt(self):
        from Tracker.services.core.companies import company_by_name
        gone = Companies.objects.create(tenant=self.tenant_a, name="Gone Co")
        gone.delete()
        with self.assertRaisesMessage(ValueError, "No company named"):
            company_by_name(self.tenant_a, "Gone Co")

    def test_an_old_versions_id_is_the_same_company(self):
        from Tracker.serializers.csv_import import BaseCSVImportSerializer
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme Id")
        current = acme.create_new_version(description="edited")
        acme.refresh_from_db()
        qs = Companies.objects.filter(archived=False)
        self.assertEqual(BaseCSVImportSerializer._current_of(acme, qs).pk, current.pk)


# --- 4. The filled workbook loads back untouched -------------------------------------------

class FilledWorkbookRoundTripTests(APITestCase):
    _run = MasterWorkbookTests._run
    _workbook = MasterWorkbookTests._workbook
    _blank = MasterWorkbookTests._blank
    _put = staticmethod(MasterWorkbookTests._put)

    @classmethod
    def setUpTestData(cls):
        from Tracker.models import Tenant
        cls.tenant = Tenant.objects.create(name="Round trip", slug="importers-r1-roundtrip")
        token = set_current_tenant_id(cls.tenant.id)
        try:
            cls.admin = get_user_model().objects.create_user(
                username="rt-admin", email="rt-admin@x.test", password="x", tenant=cls.tenant,
                is_staff=True)
            cls.admin.is_superuser = True
            cls.admin.save(update_fields=["is_superuser"])
        finally:
            reset_current_tenant(token)

    def setUp(self):
        self.client.force_authenticate(user=self.admin)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        self._token = set_current_tenant_id(self.tenant.id)

    def tearDown(self):
        reset_current_tenant(self._token)

    def test_what_the_export_writes_loads_back_unchanged(self):
        self.assertTrue(self._run(self._workbook(), dry_run=False).json()["loaded"])
        # Shapes the export used to write that the import refused:
        made = PartTypes.objects.create(tenant=self.tenant, name="Made Here", can_buy=False)
        MaterialLot.objects.create(tenant=self.tenant, lot_number="L-MADE", material_type=made,
                                   quantity=Decimal(5), quantity_remaining=Decimal(5),
                                   unit_of_measure="EA", status="ACCEPTED", received_date=date.today())
        seal = PartTypes.objects.filter(tenant=self.tenant, ERP_id="SEAL-1").first()
        MaterialLot.objects.create(tenant=self.tenant, lot_number="L-NOLINE", material_type=seal,
                                   quantity=Decimal(5), quantity_remaining=Decimal(5),
                                   unit_of_measure="EA", status="ON_ORDER", erp_po_number="PO-9",
                                   erp_po_line="", promised_date=date.today() + timedelta(days=9))
        wb = load_workbook(io.BytesIO(self.client.get("/api/MasterWorkbook/template/?filled=true").content))
        body = self._run(wb, dry_run=False).json()
        self.assertTrue(body["loaded"], body)
        self.assertEqual((body["totals"]["created"], body["totals"]["updated"]), (0, 0), body)


# --- 5. The export's formula guard comes off on import ---------------------------------------

class GuardRoundTripTests(ImportExportTestCase):
    endpoint = "Companies"
    tenant_slug = "importers-r1-guard"

    @classmethod
    def build_fixtures(cls):
        Companies.objects.create(tenant=cls.tenant, name="-40 SEAL Co", description="@ 70F rated")

    def test_a_guarded_value_loads_back_as_itself(self):
        from Tracker.services.spreadsheet_safety import csv_safe, csv_unguard
        self.assertEqual(csv_unguard(csv_safe("-40 SEAL Co")), "-40 SEAL Co")
        self.assertEqual(csv_unguard("'quoted on purpose"), "'quoted on purpose")
        content = self.export("csv").decode("utf-8-sig")
        self.assertIn("'-40 SEAL Co", content)
        body = self.import_csv(content)
        self.assertEqual(body["summary"].get("updated", 0), 0, body)
        self.assertEqual(Companies.objects.filter(tenant=self.tenant, name="-40 SEAL Co").count(), 1)


# --- 6. BOM import ---------------------------------------------------------------------------

class BomImportTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pump = PartTypes.objects.create(tenant=self.tenant_a, name="Pump")
        self.made = PartTypes.objects.create(tenant=self.tenant_a, name="Housing", can_buy=False)

    def _run(self, rows):
        from Tracker.services.mes.bom_import import import_bom_rows
        with tenant_context(self.tenant_a.id):
            return import_bom_rows(rows, tenant=self.tenant_a, user=self.user_a)

    def test_a_blank_source_on_a_part_we_dont_buy_is_refused(self):
        body = self._run([{"part_type": "Pump", "component_type": "Housing", "quantity": "1"}])
        self.assertEqual(body["summary"]["errors"], 1, body)

    def test_a_revision_on_the_first_row_only_is_one_bom(self):
        from Tracker.models import BOM, Material
        Material.objects.create(tenant=self.tenant_a, name="Bolt", part_number="B-1")
        Material.objects.create(tenant=self.tenant_a, name="Nut", part_number="N-1")
        body = self._run([{"part_type": "Pump", "material": "B-1", "quantity": "4", "revision": "C"},
                          {"part_type": "Pump", "material": "N-1", "quantity": "4"}])
        self.assertEqual(body["summary"]["errors"], 0, body)
        bom = BOM.objects.get(part_type=self.pump, archived=False)
        self.assertEqual((bom.revision, bom.lines.filter(archived=False).count()), ("C", 2))

    def test_disagreeing_revisions_and_unknown_types_are_refused(self):
        body = self._run([{"part_type": "Pump", "material": "X", "quantity": "1", "revision": "A"},
                          {"part_type": "Pump", "material": "Y", "quantity": "1", "revision": "B"},
                          {"part_type": "Pump", "material": "Z", "quantity": "1", "bom_type": "KIT"}])
        self.assertEqual(body["summary"]["errors"], 3, body)

    def test_a_discarded_draft_neither_blocks_nor_hides_the_released_bom(self):
        from Tracker.models import BOM
        from Tracker.services.mes.bom import create_new_bom_version, discard_bom
        released = BOM.objects.create(tenant=self.tenant_a, part_type=self.pump, revision="A",
                                      status="RELEASED")
        draft = create_new_bom_version(released, user=self.user_a, change_description="try")
        discard_bom(draft)
        released.refresh_from_db()
        self.assertTrue(released.is_current_version)
        create_new_bom_version(released, user=self.user_a, change_description="again")


# --- 7 / 4c. Sampling import ------------------------------------------------------------------

class SamplingImportTests(TenantTestCase):

    def _run(self, rows):
        from Tracker.services.mes.sampling_import import import_sampling_rows
        with tenant_context(self.tenant_a.id):
            return import_sampling_rows(rows, tenant=self.tenant_a, user=self.user_a)

    def test_a_materials_plan_needs_no_part_type(self):
        from Tracker.models import Material, Steps
        bar = Material.objects.create(tenant=self.tenant_a, name="Bar stock", part_number="BAR-1")
        Steps.objects.create(tenant=self.tenant_a, name="Receive bar", step_type="RECEIVING",
                             material=bar)
        body = self._run([{"step": "Receive bar", "ruleset": "Bar plan", "rule_type": "PERCENTAGE",
                           "value": "10"}])
        self.assertEqual(body["summary"]["errors"], 0, body)

    def test_a_deleted_draft_doesnt_keep_the_link(self):
        from Tracker.models import SamplingRuleSet, Steps
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Gear")
        Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Hob")
        in_force = SamplingRuleSet.objects.create(tenant=self.tenant_a, part_type=pt,
                                                  step=Steps.objects.get(name="Hob"),
                                                  name="Hob plan", active=True)
        stale = SamplingRuleSet.objects.create(tenant=self.tenant_a, part_type=pt, step=in_force.step,
                                               name="Hob plan", active=False, supersedes=in_force)
        stale.delete()
        row = {"part_type": "Gear", "step": "Hob", "ruleset": "Hob plan", "rule_type": "EVERY_NTH_PART",
               "value": "5"}
        self._run([row])
        self._run([row])
        live = SamplingRuleSet.objects.filter(supersedes=in_force, archived=False)
        self.assertEqual(live.count(), 1)


# --- 8 / 9 / 16. Opening stock ----------------------------------------------------------------

class StockImportTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        PartTypes.objects.create(tenant=self.tenant_a, name="Seal", ERP_id="SEAL-1", can_buy=True)

    def _run(self, rows):
        from Tracker.services.mes.stock_import import import_stock_rows
        with tenant_context(self.tenant_a.id):
            return import_stock_rows(tenant=self.tenant_a, rows=rows, user=self.user_a)

    def test_a_deleted_lots_number_is_named(self):
        row = {"lot_number": "L-1", "item": "SEAL-1", "quantity": "10"}
        self._run([row])
        MaterialLot.objects.get(lot_number="L-1").delete()
        body = self._run([row])
        self.assertEqual(body["errors"], 1, body)
        self.assertIn("deleted lot", body["rows"][0]["detail"])

    def test_an_unchanged_row_passes_after_the_lot_was_inspected(self):
        row = {"lot_number": "L-2", "item": "SEAL-1", "quantity": "10", "needs_inspection": "Yes"}
        with mock.patch("Tracker.services.qms.receiving_inspection.resolve_receiving_step",
                        return_value=object()), \
                mock.patch("Tracker.services.qms.receiving_inspection.route_received_lot"):
            self._run([row])
            MaterialLot.objects.filter(lot_number="L-2").update(status="ACCEPTED")   # inspected
            body = self._run([row])
        self.assertEqual((body["unchanged"], body["errors"]), (1, 0), body)

    def test_a_deleted_location_is_named_never_revived(self):
        """Importers round 2: someone deleted it on purpose; a sheet doesn't undo that."""
        from Tracker.models import StorageLocation
        StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 9").delete()
        body = self._run([{"lot_number": "L-3", "item": "SEAL-1", "quantity": "1", "location": "Rack 9"}])
        self.assertEqual(body["errors"], 1, body)
        self.assertIn("was deleted", body["rows"][0]["detail"])
        self.assertTrue(StorageLocation.objects.get(tenant=self.tenant_a, name="Rack 9").archived)


# --- 10 / 12. Choices and whole numbers --------------------------------------------------------

class ParserTests(TenantTestCase):

    def test_a_choice_by_label_or_code_and_nothing_else(self):
        from Tracker.models import OrdersStatus
        from Tracker.services.csv_utils import parse_choice
        self.assertEqual(parse_choice("In progress", OrdersStatus.choices, "order status"), "IN_PROGRESS")
        self.assertEqual(parse_choice("in_progress", OrdersStatus.choices, "order status"), "IN_PROGRESS")
        with self.assertRaises(ValueError):
            parse_choice("Shipped-ish", OrdersStatus.choices, "order status")

    def test_a_whole_number_is_whole(self):
        from Tracker.services.csv_utils import parse_integer
        self.assertEqual(parse_integer("2.0"), 2)
        self.assertIsNone(parse_integer("2.5"))
        self.assertIsNone(parse_integer(2.5))


# --- 14. The ERP receipts sheet reads the receiving outcome ------------------------------------

class ReceiptOutcomeTests(TenantTestCase):

    def test_accepted_stock_scrapped_later_was_accepted(self):
        from Tracker.services.mes.receipt_export import receipt_rows
        from Tracker.services.qms.lot_reject import reject_remainder
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["reject_whole_lot"])
        vendor = Companies.objects.create(tenant=self.tenant_a, name="Scrap Co")
        lot = MaterialLot.objects.create(tenant=self.tenant_a, lot_number="R-1", supplier=vendor,
                                         quantity=Decimal(8), quantity_remaining=Decimal(8),
                                         unit_of_measure="EA", status="ACCEPTED", received_date=date.today())
        reject_remainder(lot, self.user_a, disposition_type="SCRAP", description="Dropped",
                         supplier_caused=False)
        with tenant_context(self.tenant_a.id):
            row = next(r for r in receipt_rows(self.tenant_a, date.today(), date.today())
                       if r["Our Lot"] == "R-1")
        self.assertEqual((row["Accepted"], row["Rejected"]), (Decimal(8), Decimal(0)))


# --- 15. 3D processing goes through the storage --------------------------------------------------

class ModelProcessingStorageTests(TenantTestCase):

    def test_it_works_on_a_storage_with_no_paths(self):
        from django.core.files.base import ContentFile
        from django.core.files.storage import InMemoryStorage
        from Tracker.models import ThreeDModel
        from Tracker.services.model_processor import ProcessingResult
        from Tracker.tasks import process_3d_model
        storage = InMemoryStorage()   # like S3: no .path
        field = ThreeDModel._meta.get_field("file")

        def fake_process(_self, input_path, output_path=None):
            with open(output_path, "wb") as f:
                f.write(b"glTF-binary")
            return ProcessingResult(success=True, output_path=output_path, face_count=12,
                                    vertex_count=8, original_size=4, final_size=11, original_format="stl")

        with mock.patch.object(field, "storage", storage):
            pt = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
            model = ThreeDModel(tenant=self.tenant_a, name="Body", part_type=pt)
            model.file.save("body.stl", ContentFile(b"solid"), save=False)
            original = model.file.name
            with mock.patch("Tracker.services.model_processor.ModelProcessor.process", fake_process):
                model.save()
                result = process_3d_model.run(str(model.id))
            model.refresh_from_db()
            self.assertEqual(result["status"], "success", result)
            self.assertTrue(model.file.name.endswith(".glb"))
            self.assertTrue(storage.exists(model.file.name))      # the .glb, through the storage
            self.assertFalse(storage.exists(original))             # the original removed there too
