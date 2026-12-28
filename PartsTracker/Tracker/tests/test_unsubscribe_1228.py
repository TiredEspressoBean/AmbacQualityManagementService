"""External-contact unsubscribe: the link shows whose emails stop (GET changes nothing),
POST stops them once, a stopped contact gets nothing, the email carries the footer and
List-Unsubscribe, and switching the contact back on issues a fresh link."""
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Tracker.models import Companies, ExternalContact, NotificationOutbox, NotificationStatus, Tenant
from Tracker.tests.base import TenantContextMixin


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", EMAIL_ENABLED=True,
                   FRONTEND_URL="https://app.example.com", PUBLIC_API_URL="https://api.example.com")
class UnsubscribeTests(TenantContextMixin, TestCase):

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()   # the throttle's counters
        self.tenant = Tenant.objects.create(name="Unsub Co", slug="unsub-co")
        self.set_tenant_context(self.tenant)
        self.acme = Companies.objects.create(tenant=self.tenant, name="Acme")
        self.contact = ExternalContact.objects.create(
            tenant=self.tenant, customer=self.acme, name="Buyer", email="buyer@acme.test",
            unsubscribe_token="tok-unsub-1228")
        self.client = APIClient()
        self.url = "/api/notifications/unsubscribe/tok-unsub-1228/"

    def test_get_shows_whose_emails_and_changes_nothing(self):
        r = self.client.get(self.url)
        self.assertEqual((r.status_code, r.json()), (200, {"organization": "Unsub Co", "email": "buyer@acme.test"}))
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.enabled)

    def test_post_stops_once_and_the_link_is_then_spent(self):
        self.assertEqual(self.client.post(self.url).status_code, 200)
        self.contact.refresh_from_db()
        self.assertEqual((self.contact.enabled, self.contact.unsubscribe_token), (False, ""))
        self.assertIsNotNone(self.contact.unsubscribed_at)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_a_wrong_token_finds_nothing(self):
        self.assertEqual(self.client.get("/api/notifications/unsubscribe/nope/").status_code, 404)

    def test_the_audit_entry_names_the_link(self):
        from auditlog.models import LogEntry
        self.client.post(self.url)
        entry = LogEntry.objects.get_for_object(self.contact).order_by("-timestamp").first()
        self.assertEqual({k: entry.additional_data.get(k) for k in ("by", "contact_email")},
                         {"by": "unsubscribe link", "contact_email": "buyer@acme.test"})

    def _row(self):
        return NotificationOutbox.objects.create(
            tenant=self.tenant, external_contact=self.contact, event_code="order.shipped",
            channel="email", payload={}, rendered_subject="Shipped", rendered_body_text="Body",
            rendered_body_html="<html><body><p>Body</p></body></html>",
            idempotency_key=f"unsub-{NotificationOutbox.objects.count()}", status=NotificationStatus.PENDING)

    def test_the_email_carries_the_footer_and_list_unsubscribe(self):
        from Tracker.services.core.notifications.tasks import dispatch_outbox_row
        dispatch_outbox_row.run(str(self._row().id))
        msg = mail.outbox[-1]
        self.assertIn("https://app.example.com/unsubscribe/tok-unsub-1228", msg.body)
        self.assertIn("Unsub Co lists you as a contact", msg.body)
        self.assertEqual(msg.extra_headers["List-Unsubscribe"],
                         "<https://api.example.com/api/notifications/unsubscribe/tok-unsub-1228/>")
        self.assertEqual(msg.extra_headers["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        html = msg.alternatives[0][0]
        self.assertLess(html.index("Unsubscribe</a>"), html.index("</body>"))

    def test_a_contact_who_unsubscribed_gets_nothing_even_already_queued(self):
        from Tracker.services.core.notifications.tasks import dispatch_outbox_row
        row = self._row()
        self.client.post(self.url)
        dispatch_outbox_row.run(str(row.id))
        row.refresh_from_db()
        self.assertEqual(row.status, NotificationStatus.SUPPRESSED)
        self.assertEqual(mail.outbox, [])

    def test_switching_back_on_issues_a_fresh_link(self):
        from Tracker.serializers.notifications import ExternalContactSerializer
        self.client.post(self.url)
        self.contact.refresh_from_db()
        ser = ExternalContactSerializer(self.contact, data={"enabled": True}, partial=True)
        self.assertTrue(ser.is_valid(), ser.errors)
        ser.save()
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.enabled)
        self.assertNotIn(self.contact.unsubscribe_token, ("", "tok-unsub-1228"))
        self.assertIsNone(self.contact.unsubscribed_at)
