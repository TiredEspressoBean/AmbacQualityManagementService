"""Batch 71 fix-up — notifications round 2: an event's record comes from its own
declaration (portal users hear of their own orders), a rule's channel delivers, a deleted
contact is unlinked and never mailed, a removed owner's personal rule forwards nothing,
the digest links and support address, plant-clock times, step orders 0..n-1."""
from datetime import datetime, timezone as dt_timezone
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from Tracker.models import (
    Companies, EscalationInstance, ExternalContact, NotificationOutbox, Orders, Tenant,
    TenantMembership,
)
from Tracker.tests.base import TenantContextMixin
from Tracker.tests.notifications.factories import (
    make_customer_rule, make_event_payload, make_personal_rule, make_tenant_group,
    make_tenant_rule, make_user_in_groups,
)


def _emit(tenant, code, **fields):
    from Tracker.services.core.notifications import emit
    emit(code, tenant=tenant, payload=make_event_payload(code, **fields))


class _Base(TenantContextMixin, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.tenant = Tenant.objects.create(name="N71b", slug="n71b")
        self.set_tenant_context(self.tenant)
        self.acme = Companies.objects.create(tenant=self.tenant, name="Acme", description="")
        self.staff = make_user_in_groups(self.tenant, make_tenant_group(self.tenant, "QA Manager"))
        from django.contrib.auth.models import Permission
        customers = make_tenant_group(self.tenant, "Customer71b", is_custom=True)
        customers.permissions.add(Permission.objects.get(codename="view_orders"))
        self.portal = make_user_in_groups(self.tenant, customers, user_type="PORTAL", parent_company=self.acme)


class SourceAndChannelTests(_Base):

    def test_a_portal_user_hears_of_their_own_order_shipping(self):
        order = Orders.objects.create(tenant=self.tenant, name="ORD-71b", company=self.acme,
                                      customer=self.portal, order_status="PENDING")
        make_tenant_rule(self.tenant, "order.shipped", channels=["email"], recipient_users=[self.portal])
        _emit(self.tenant, "order.shipped", id=str(order.id), customer_id=str(self.acme.id))
        self.assertTrue(NotificationOutbox.objects.filter(user=self.portal).exists())

    def test_a_rules_channel_outside_the_events_defaults_delivers(self):
        make_tenant_rule(self.tenant, "order.shipped", channels=["in_app"], recipient_users=[self.staff])
        _emit(self.tenant, "order.shipped", customer_id=str(self.acme.id))
        self.assertEqual(list(NotificationOutbox.objects.filter(user=self.staff)
                              .values_list("channel", flat=True)), ["in_app"])


class ContactTests(_Base):

    def test_a_deleted_contact_is_unlinked_and_never_mailed(self):
        from Tracker.services.core.notifications.contacts import archive_external_contact
        contact = ExternalContact.objects.create(tenant=self.tenant, customer=self.acme,
                                                 name="B", email="b@acme.test")
        rule = make_customer_rule(self.tenant, self.acme, "order.shipped", recipient_external=[contact])
        self.assertEqual(rule.effective_external_recipients(), [contact])
        ExternalContact.objects.filter(pk=contact.pk).update(archived=True)
        self.assertEqual(rule.effective_external_recipients(), [])      # read through the link
        ExternalContact.objects.filter(pk=contact.pk).update(archived=False)
        archive_external_contact(contact)
        self.assertFalse(rule.recipient_external.exists())


class OwnerGoneTests(_Base):

    def test_a_suspended_owners_personal_rule_starts_no_forwarding(self):
        from Tracker.models import EscalationPolicy, EscalationStep
        from Tracker.tests.notifications.test_escalation_runner import _make_quality_report
        rule = make_personal_rule(self.tenant, self.staff, "ncr.opened")
        policy = EscalationPolicy.objects.create(tenant=self.tenant, rule=rule, enabled=True)
        EscalationStep.objects.create(tenant=self.tenant, policy=policy, order=0, delay_seconds=60)
        TenantMembership.objects.update_or_create(
            user=self.staff, tenant=self.tenant, defaults={"status": TenantMembership.Status.SUSPENDED})
        qr = _make_quality_report(self.tenant, self.acme)
        _emit(self.tenant, "ncr.opened", id=str(qr.id))
        self.assertFalse(EscalationInstance.objects.filter(policy=policy).exists())


class RenderTests(_Base):

    def test_an_evening_new_york_instant_shows_on_the_plant_clock(self):
        from Tracker.services.core.notifications.render import _plant_times
        self.tenant.default_timezone = "America/New_York"
        self.tenant.save()
        shown = _plant_times({"shipped_at": "2026-12-28T00:30:00+00:00", "due": "2026-12-28"}, self.tenant.id)
        self.assertEqual(shown["shipped_at"], "Dec 27, 2026 19:30 EST")
        self.assertEqual(shown["due"], "2026-12-28")

    def test_step_orders_are_stored_zero_to_n(self):
        from Tracker.serializers.notifications import TenantRuleSerializer
        ser = TenantRuleSerializer(data={
            "name": "esc", "event_code": "ncr.opened", "channels": ["in_app"],
            "escalation": {"enabled": True, "steps": [{"order": 2, "delay_seconds": 60},
                                                      {"order": 0, "delay_seconds": 30}]},
        }, context={"request": mock.Mock(user=self.staff, tenant=self.tenant)})
        self.assertTrue(ser.is_valid(), ser.errors)
        rule = ser.save()
        self.assertEqual(list(rule.escalation_policy.steps.order_by("order")
                              .values_list("order", "delay_seconds")), [(0, 30), (1, 60)])
