"""A discarded draft revision hands "current" back to the version it was made from — a
process draft archived when its change dies, a document draft deleted — so the record
doesn't read as having no version in force. One rule: versioning.hand_back_current."""
from django.core.files.uploadedfile import SimpleUploadedFile

from Tracker.models import BOM, Documents, PartTypes, Processes
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class ProcessDraftHandBackTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Injector")
        self.src = Processes.objects.create(tenant=self.tenant_a, name="Build", part_type=pt,
                                            status="APPROVED")

    def _draft(self, **kw):
        from Tracker.services.mes.processes import create_new_process_version
        with tenant_context(self.tenant_a.id):
            return create_new_process_version(self.src, user=self.user_a,
                                              change_description="try", **kw)

    def _archive(self, draft):
        from Tracker.services.mes.processes import archive_draft
        with tenant_context(self.tenant_a.id):
            archive_draft(draft)

    def test_a_dead_revision_gives_current_back(self):
        draft = self._draft()
        self.src.refresh_from_db()
        self.assertFalse(self.src.is_current_version)
        self._archive(draft)
        self.src.refresh_from_db()
        draft.refresh_from_db()
        self.assertTrue(self.src.is_current_version)
        self.assertEqual((draft.archived, draft.is_current_version), (True, False))

    def test_a_fork_that_never_superseded_leaves_the_source_as_it_was(self):
        draft = self._draft(supersede_source=False, allow_multiple_drafts=True)
        self._archive(draft)
        self.src.refresh_from_db()
        self.assertTrue(self.src.is_current_version)
        self.assertFalse(self.src.archived)

    def test_an_archived_predecessor_is_not_revived(self):
        draft = self._draft()
        Processes.objects.filter(pk=self.src.pk).update(archived=True)
        self._archive(draft)
        self.src.refresh_from_db()
        self.assertFalse(self.src.is_current_version)


class DocumentDraftHandBackTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.doc = Documents.objects.create(
            tenant=self.tenant_a, file_name="WI-7 Lap", classification="INTERNAL",
            status="RELEASED", file=SimpleUploadedFile("wi.pdf", b"%PDF-1.4 test"),
            uploaded_by=self.user_a)
        self.grant_tenant_permissions(
            self.user_a, self.tenant_a,
            ['view_documents', 'add_documents', 'change_documents', 'delete_documents',
             'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)

    def test_deleting_a_draft_revision_gives_current_back(self):
        r = self.client.post(f"/api/Documents/{self.doc.id}/revise/",
                             {"change_justification": "new torque"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.doc.refresh_from_db()
        self.assertFalse(self.doc.is_current_version)
        r = self.client.delete(f"/api/Documents/{r.json()['id']}/")
        self.assertEqual(r.status_code, 204, r.content)
        self.doc.refresh_from_db()
        self.assertTrue(self.doc.is_current_version)

    def test_deleting_a_released_document_revives_nothing(self):
        from Tracker.services.core.documents import discard_document
        newer = self.doc.create_new_version(change_justification="v2")
        Documents.objects.filter(pk=newer.pk).update(status="RELEASED")
        newer.refresh_from_db()
        with tenant_context(self.tenant_a.id):
            discard_document(newer)
        self.doc.refresh_from_db()
        self.assertFalse(self.doc.is_current_version)


class BomArchiveTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pump = PartTypes.objects.create(tenant=self.tenant_a, name="Pump")

    def _import(self):
        from Tracker.models import Material
        from Tracker.services.mes.bom_import import import_bom_rows
        Material.objects.get_or_create(tenant=self.tenant_a, name="Bolt", part_number="B-1")
        with tenant_context(self.tenant_a.id):
            return import_bom_rows([{"part_type": "Pump", "material": "B-1", "quantity": "4",
                                     "revision": "A"}], tenant=self.tenant_a, user=self.user_a)

    def test_a_discarded_first_draft_gives_up_current(self):
        from Tracker.services.mes.bom import discard_bom
        first = BOM.objects.create(tenant=self.tenant_a, part_type=self.pump, revision="A")
        with tenant_context(self.tenant_a.id):
            discard_bom(first)
        first.refresh_from_db()
        self.assertEqual((first.archived, first.is_current_version), (True, False))
        body = self._import()
        self.assertEqual(body["summary"]["errors"], 0, body)

    def test_a_uniqueness_conflict_is_a_row_error_not_a_500(self):
        from Tracker.services.csv_utils import CONFLICT_DETAIL
        # An archived row still holding the current slot, as discards left them.
        BOM.objects.create(tenant=self.tenant_a, part_type=self.pump, revision="A",
                           archived=True)
        body = self._import()
        self.assertEqual(body["summary"]["errors"], 1, body)
        self.assertIn(CONFLICT_DETAIL, str(body))

    def test_patch_cannot_archive_a_bom(self):
        """DELETE is the one way a BOM is archived — it hands "current" back."""
        from Tracker.serializers.mes_standard import BOMSerializer
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=self.pump, revision="A")
        s = BOMSerializer(bom, data={"archived": True}, partial=True)
        self.assertTrue(s.is_valid(), s.errors)
        with tenant_context(self.tenant_a.id):
            s.save()
        bom.refresh_from_db()
        self.assertFalse(bom.archived)
