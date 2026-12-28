"""Who reads which audit-log entries (services/core/audit_visibility.py).

Every staff role held view_logentry, and the endpoint filtered only by the actor's
tenant — so anyone could browse every record's field history, the record's own row
security notwithstanding, and a password change showed both hashes.
"""
from auditlog.models import LogEntry
from django.contrib.contenttypes.models import ContentType

from Tracker.models import Orders, Parts, PartTypes, User
from Tracker.tests.base import TenantTestCase

LINE = ['view_logentry', 'view_parts', 'full_tenant_access']


class AuditVisibilityTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        part_type = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        self.part = Parts.objects.create(tenant=self.tenant_a, ERP_id="AUD-1", part_type=part_type)
        self.part_ct = ContentType.objects.get_for_model(Parts)
        self.entry = LogEntry.objects.create(
            content_type=self.part_ct, object_pk=str(self.part.pk), object_repr="AUD-1",
            action=LogEntry.Action.UPDATE, changes={"part_status": ["PENDING", "IN_PROGRESS"]},
            actor=self.user_a)

    def _get(self, perms, url):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, perms)
        self.authenticate_as(self.user_a)
        return self.client.get(url)

    def _one_record(self, pk=None):
        return (f"/api/auditlog/?content_type={self.part_ct.pk}"
                f"&object_pk={pk or self.part.pk}")

    def test_a_line_role_reads_the_history_of_a_record_it_can_open(self):
        resp = self._get(LINE, self._one_record())
        self.assertEqual(resp.status_code, 200, resp.content)
        # In, among the part's own creation (made with no actor, so shown too).
        self.assertIn(self.entry.id, [e["id"] for e in resp.json()["results"]])

    def test_a_line_role_cannot_browse_the_trail(self):
        resp = self._get(LINE, "/api/auditlog/")
        self.assertEqual(resp.status_code, 403, resp.content)

    def test_the_browse_permission_opens_the_trail(self):
        resp = self._get(LINE + ['view_auditlog'], "/api/auditlog/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn(self.entry.id, [e["id"] for e in resp.json()["results"]])

    def test_history_of_a_record_the_reader_cannot_open_is_hidden(self):
        """Without full_tenant_access a reader sees only parts on their own orders —
        and now only those parts' history."""
        resp = self._get(['view_logentry', 'view_parts'], self._one_record())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["results"], [])

    def test_a_hidden_record_is_found_once_it_is_on_the_readers_order(self):
        order = Orders.objects.create(tenant=self.tenant_a, name="Mine", customer=self.user_a)
        self.part.order = order
        self.part.save(update_fields=["order"])
        resp = self._get(['view_logentry', 'view_parts'], self._one_record())
        self.assertIn(self.entry.id, [e["id"] for e in resp.json()["results"]])

    def _system_entry(self, part, repr_="system"):
        """A change nobody made in a request (a task, a command, an import): no actor."""
        return LogEntry.objects.create(
            content_type=self.part_ct, object_pk=str(part.pk), object_repr=repr_,
            action=LogEntry.Action.UPDATE, changes={"part_status": ["IN_PROGRESS", "COMPLETED"]},
            actor=None)

    def test_a_records_history_includes_changes_made_by_no_one(self):
        """Walk 2026-12-02: a received and held lot read "No recorded changes" while its
        trail held four entries, every one actor-less (made outside a request)."""
        system = self._system_entry(self.part)
        resp = self._get(LINE, self._one_record())
        self.assertEqual(resp.status_code, 200, resp.content)
        ids = {e["id"] for e in resp.json()["results"]}
        self.assertTrue({self.entry.id, system.id} <= ids, ids)

    def test_another_tenants_system_changes_stay_hidden(self):
        """The record must be one the reader can open in their tenant: another tenant's
        part, asked for by its pk, shows nothing — actor-less or not."""
        self.switch_tenant_context(self.tenant_b)
        theirs = Parts.objects.create(tenant=self.tenant_b, ERP_id="AUD-B",
                                      part_type=PartTypes.objects.create(tenant=self.tenant_b, name="B"))
        self.switch_tenant_context(self.tenant_a)
        self._system_entry(theirs)
        resp = self._get(LINE, self._one_record(theirs.pk))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["results"], [])

    def test_the_browse_list_follows_the_records_tenant(self):
        """Every entry carries the tenant its change belongs to, so an actor-less change
        to this tenant's record is browsable here, and nowhere else."""
        system = self._system_entry(self.part)
        self.assertEqual(system.additional_data["tenant_id"], str(self.tenant_a.id))
        resp = self._get(LINE + ['view_auditlog'], "/api/auditlog/")
        self.assertEqual(resp.status_code, 200, resp.content)
        ids = [e["id"] for e in resp.json()["results"]]
        self.assertIn(self.entry.id, ids)
        self.assertIn(system.id, ids)
        from Tracker.services.core.audit_visibility import tenant_entries_q
        self.assertFalse(LogEntry.objects.filter(tenant_entries_q(self.tenant_b), pk=system.pk).exists())

    def test_an_access_entry_shows_what_was_done_not_who_the_person_is(self):
        """Walk 2026-12-02: a document's history listed "User Citizenship: USA" and
        "User Us Person: True" from a view's stored payload. The trail keeps it (an
        export-control review reads it); the API shows the verb only."""
        LogEntry.objects.create(
            content_type=self.part_ct, object_pk=str(self.part.pk), object_repr="AUD-1",
            action=LogEntry.Action.ACCESS, actor=self.user_a,
            changes={"action_type": "document_view", "user_citizenship": "USA",
                     "user_us_person": True, "itar_controlled": False})
        resp = self._get(LINE, self._one_record())
        access = [e for e in resp.json()["results"] if e["action"] == LogEntry.Action.ACCESS]
        self.assertEqual(len(access), 1, resp.content)
        self.assertEqual(access[0]["changes"], {"action_type": "document_view"})
        self.assertEqual(access[0]["changes_display"], [{"field": "access", "old": None, "new": "Viewed"}])
        self.assertNotIn("USA", resp.content.decode())

    def test_a_single_entry_for_a_hidden_record_is_not_found(self):
        resp = self._get(['view_logentry', 'view_parts'], f"/api/auditlog/{self.entry.id}/")
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_a_stored_password_hash_is_masked_on_read(self):
        """Rows written before credentials were excluded are not rewritten; the API
        masks them."""
        user_ct = ContentType.objects.get_for_model(User)
        LogEntry.objects.create(
            content_type=user_ct, object_pk=str(self.user_a.pk), object_repr="a",
            action=LogEntry.Action.UPDATE,
            changes={"password": ["pbkdf2_sha256$old", "pbkdf2_sha256$new"]}, actor=self.user_a)
        resp = self._get(LINE + ['view_user', 'view_auditlog'],
                         f"/api/auditlog/?content_type={user_ct.pk}&object_pk={self.user_a.pk}")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.content.decode()
        self.assertNotIn("pbkdf2_sha256", body)
        row = resp.json()["results"][0]
        self.assertEqual(row["changes"]["password"], ["[redacted]", "[redacted]"])
        self.assertIn({"field": "password", "old": "[redacted]", "new": "[redacted]"},
                      row["changes_display"])

    def test_a_new_password_change_is_not_logged(self):
        user_ct = ContentType.objects.get_for_model(User)
        self.user_a.set_password("a-new-password-123")
        self.user_a.save()
        latest = (LogEntry.objects.filter(content_type=user_ct, object_pk=str(self.user_a.pk))
                  .order_by("-timestamp").first())
        if latest is not None:
            self.assertNotIn("password", latest.changes_dict or {})


class CorrectionReasonVisibilityTests(TenantTestCase):
    """Correction reasons (RecordEdit) are read per record, under the record's own
    visibility — the same rule as its audit history."""

    def setUp(self):
        super().setUp()
        from Tracker.models import RecordEdit
        part_type = PartTypes.objects.create(tenant=self.tenant_a, name="Body")
        self.part = Parts.objects.create(tenant=self.tenant_a, ERP_id="COR-1", part_type=part_type)
        self.part_ct = ContentType.objects.get_for_model(Parts)
        self.edit = RecordEdit.objects.create(
            tenant=self.tenant_a, content_type=self.part_ct, object_id=self.part.id,
            field_name="customer_shipment", old_value="SHP-1", new_value="",
            reason="Shipped against the wrong order", edited_by=self.user_a)

    def _get(self, perms, url):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, perms)
        self.authenticate_as(self.user_a)
        return self.client.get(url)

    def _url(self):
        return f"/api/RecordEdits/?content_type={self.part_ct.pk}&object_id={self.part.pk}"

    def test_a_reader_who_can_open_the_record_sees_why_it_was_corrected(self):
        resp = self._get(['view_recordedit', 'view_parts', 'full_tenant_access'], self._url())
        self.assertEqual(resp.status_code, 200, resp.content)
        row, = resp.json()
        self.assertEqual(row["reason"], "Shipped against the wrong order")
        self.assertEqual(row["field_name"], "customer_shipment")

    def test_a_record_the_reader_cannot_open_is_refused(self):
        resp = self._get(['view_recordedit', 'view_parts'], self._url())
        self.assertEqual(resp.status_code, 403, resp.content)

    def test_there_is_no_listing_across_records(self):
        resp = self._get(['view_recordedit', 'view_parts', 'full_tenant_access'], "/api/RecordEdits/")
        self.assertEqual(resp.status_code, 400, resp.content)
