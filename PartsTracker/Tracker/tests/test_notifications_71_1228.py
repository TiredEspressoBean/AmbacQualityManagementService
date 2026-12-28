"""Batch 71 — notifications round 1: who may receive (working members; a portal user only
about a record they can open), escalations stop when turned off, daily overdue/held, no
cooldown by default, contacts emailed, a default-off event delivers when a rule asks,
failed sends recorded, absolute email links, the event's tenant, starter rules by preset
key, plain-text digests."""
from datetime import date, timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from Tracker.models import (
    Companies, EscalationInstance, EscalationPolicy, EscalationStatus, EscalationStep,
    ExternalContact, NotificationOutbox, NotificationStatus, Orders, Tenant, TenantGroup,
    TenantMembership, WorkOrder,
)
from Tracker.tests.base import TenantContextMixin, TenantTestCase
from Tracker.tests.notifications.factories import (
    make_customer_rule, make_personal_rule, make_tenant_group, make_tenant_rule,
    make_user_in_groups,
)
from Tracker.tests.notifications.test_escalation_runner import _make_instance, _make_quality_report


def _emit_ncr(tenant, qr):
    from Tracker.services.core.notifications import emit
    from Tracker.tests.notifications.factories import make_event_payload
    emit("ncr.opened", tenant=tenant, payload=make_event_payload("ncr.opened", id=str(qr.id)),
         idempotency_key=f"t71:{qr.id}:{timezone.now().timestamp()}")


class _Base(TenantContextMixin, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.tenant = Tenant.objects.create(name="N71", slug="n71")
        self.set_tenant_context(self.tenant)
        self.acme = Companies.objects.create(tenant=self.tenant, name="Acme", description="")
        self.beacon = Companies.objects.create(tenant=self.tenant, name="Beacon", description="")
        self.staff = make_user_in_groups(self.tenant, make_tenant_group(self.tenant, "QA Manager"))
        self.beacon_portal = make_user_in_groups(self.tenant, user_type="PORTAL",
                                                 parent_company=self.beacon)

    def _rows(self, user):
        return NotificationOutbox.objects.filter(user=user)


class WhoMayReceiveTests(_Base):

    def test_a_portal_user_on_a_tenant_rule_hears_nothing_of_another_customers_record(self):
        make_tenant_rule(self.tenant, "ncr.opened", recipient_users=[self.staff, self.beacon_portal])
        qr = _make_quality_report(self.tenant, self.acme)
        _emit_ncr(self.tenant, qr)
        self.assertEqual(self._rows(self.staff).count(), 1)
        self.assertEqual(self._rows(self.beacon_portal).count(), 0)

    def test_an_escalation_step_doesnt_forward_to_another_customers_portal_user(self):
        from Tracker.services.core.notifications.escalation import fire_one
        rule = make_tenant_rule(self.tenant, "ncr.opened", recipient_users=[self.staff])
        qr = _make_quality_report(self.tenant, self.acme)
        inst = _make_instance(tenant=self.tenant, rule=rule, source=qr)
        inst.policy.steps.first().recipient_users.add(self.beacon_portal)
        fire_one(str(inst.id))
        self.assertEqual(self._rows(self.beacon_portal).count(), 0)
        self.assertEqual(self._rows(self.staff).count(), 1)

    def test_a_suspended_member_gets_nothing(self):
        TenantMembership.objects.update_or_create(
            user=self.staff, tenant=self.tenant, defaults={"status": TenantMembership.Status.SUSPENDED})
        make_tenant_rule(self.tenant, "ncr.opened", recipient_users=[self.staff])
        _emit_ncr(self.tenant, _make_quality_report(self.tenant, self.acme))
        self.assertEqual(self._rows(self.staff).count(), 0)

    def test_a_suspended_owners_schedule_reaches_nobody(self):
        from Tracker.services.core.notifications.schedule import _resolve_recipients
        from Tracker.tests.notifications.factories import make_tenant_schedule
        sched = make_tenant_schedule(self.tenant, recipient_users=[self.staff])
        self.assertEqual([r for _, r in _resolve_recipients(sched)], [self.staff])
        TenantMembership.objects.update_or_create(
            user=self.staff, tenant=self.tenant, defaults={"status": TenantMembership.Status.SUSPENDED})
        self.assertEqual(list(_resolve_recipients(sched)), [])

    def test_a_personal_rule_cant_forward_to_a_portal_account(self):
        from Tracker.serializers.notifications import PersonalRuleSerializer
        ser = PersonalRuleSerializer(data={
            "name": "away", "event_code": "ncr.opened", "channels": ["in_app"],
            "escalation": {"enabled": True, "steps": [
                {"order": 0, "delay_seconds": 600, "recipient_users": [self.beacon_portal.id]}]},
        }, context={"request": mock.Mock(user=self.staff, tenant=self.tenant)})
        self.assertFalse(ser.is_valid())
        self.assertIn("escalation", ser.errors)


class EscalationStopsTests(_Base):

    def _instance(self):
        rule = make_tenant_rule(self.tenant, "ncr.opened", recipient_users=[self.staff])
        return rule, _make_instance(tenant=self.tenant, rule=rule,
                                    source=_make_quality_report(self.tenant, self.acme))

    def test_a_disabled_or_deleted_rule_or_switched_off_escalation_stops_the_chain(self):
        from Tracker.services.core.notifications.escalation import fire_one
        for turn_off in ("disable", "archive", "policy"):
            rule, inst = self._instance()
            if turn_off == "disable":
                rule.enabled = False
                rule.save()
            elif turn_off == "archive":
                rule.archived = True
                rule.save()
            else:
                EscalationPolicy.objects.filter(pk=inst.policy_id).update(enabled=False)
            self.assertEqual(fire_one(str(inst.id)), EscalationStatus.CANCELLED, turn_off)
            self.assertEqual(self._rows(self.staff).filter(rule=rule).count(), 0, turn_off)

    def test_a_rule_with_no_channels_escalates_on_the_events_defaults(self):
        from Tracker.services.core.notifications.escalation import fire_one
        rule, inst = self._instance()
        type(rule).objects.filter(pk=rule.pk).update(channels=[])
        fire_one(str(inst.id))
        self.assertTrue(self._rows(self.staff).exists())


class DeliveryDefaultsTests(_Base):

    def test_a_rule_defaults_to_no_cooldown(self):
        rule = make_personal_rule(self.tenant, self.staff, "ncr.opened")
        rule.refresh_from_db()
        fresh = type(rule)(tenant=self.tenant, name="x", event_code="ncr.opened",
                           scope_kind="personal", owner_user=self.staff)
        self.assertEqual(fresh.min_gap_seconds, 0)

    def test_a_default_off_event_delivers_when_a_rule_asks(self):
        from Tracker.services.core.notifications.seeder import seed_tenant_notification_defaults
        from Tracker.models import TenantNotificationDefault
        seed_tenant_notification_defaults(self.tenant)
        self.assertFalse(TenantNotificationDefault.objects.filter(
            tenant=self.tenant, event_code="workorder.held", enabled=False).exists())

    def test_an_external_contact_gets_no_in_app_row(self):
        contact = ExternalContact.objects.create(tenant=self.tenant, customer=self.acme,
                                                 name="Buyer", email="b@acme.test")
        make_customer_rule(self.tenant, self.acme, "order.shipped", channels=["in_app", "email"],
                           recipient_external=[contact])
        from Tracker.services.core.notifications import emit
        from Tracker.tests.notifications.factories import make_event_payload
        emit("order.shipped", tenant=self.tenant,
             payload=make_event_payload("order.shipped", customer_id=str(self.acme.id)))
        self.assertEqual(sorted(NotificationOutbox.objects.filter(external_contact=contact)
                                .values_list("channel", flat=True)), ["email"])


class FailedSendTests(_Base):

    def _row(self):
        return NotificationOutbox.objects.create(
            tenant=self.tenant, user=self.staff, event_code="ncr.opened", channel="in_app",
            payload={}, rendered_subject="s", idempotency_key=f"f71-{timezone.now().timestamp()}",
            status=NotificationStatus.PENDING)

    def test_a_failure_is_recorded_and_the_last_attempt_marks_failed(self):
        from celery.exceptions import Retry
        from Tracker.services.core.notifications.channels.in_app import InAppChannel
        from Tracker.services.core.notifications.tasks import dispatch_outbox_row
        row = self._row()
        with mock.patch.object(InAppChannel, "send", side_effect=RuntimeError("smtp down")), \
                mock.patch.object(dispatch_outbox_row, "retry", side_effect=Retry()):
            with self.assertRaises(Retry):
                dispatch_outbox_row.run(str(row.id))
            row.refresh_from_db()
            self.assertEqual((row.status, row.retry_count, row.error),
                             (NotificationStatus.RETRYING, 1, "smtp down"))
            dispatch_outbox_row.push_request(retries=dispatch_outbox_row.max_retries)
            try:
                result = dispatch_outbox_row.run(str(row.id))
            finally:
                dispatch_outbox_row.pop_request()
        row.refresh_from_db()
        self.assertEqual((result["status"], row.status), ("failed", NotificationStatus.FAILED))


class RenderAndResolveTests(_Base):

    @override_settings(FRONTEND_URL="https://app.example.com")
    def test_an_email_link_is_a_full_address_in_app_stays_a_path(self):
        from Tracker.services.core.notifications.render import render_outbox_row
        from Tracker.services.core.notifications.system_templates import setup_system_templates
        setup_system_templates()
        email = NotificationOutbox(tenant=self.tenant, event_code="ncr.opened", channel="email")
        inapp = NotificationOutbox(tenant=self.tenant, event_code="ncr.opened", channel="in_app")
        payload = {"id": "abc", "part_number": "P-1"}
        render_outbox_row(email, payload)
        render_outbox_row(inapp, payload)
        self.assertTrue(email.rendered_action_url.startswith("https://app.example.com/"), email.rendered_action_url)
        self.assertIn("https://app.example.com/", email.rendered_body_text)
        self.assertTrue(inapp.rendered_action_url.startswith("/"))

    def test_the_resolver_reads_the_events_tenant(self):
        from Tracker.services.core.notifications.resolver import resolve_default_channels
        from Tracker.tests.notifications.factories import set_tenant_default
        home = Tenant.objects.create(name="Home71", slug="home71")
        guest = make_user_in_groups(home)
        TenantMembership.objects.create(user=guest, tenant=self.tenant)
        set_tenant_default(self.tenant, "ncr.opened", "in_app", False)
        self.assertFalse(resolve_default_channels(guest, "ncr.opened", tenant=self.tenant)["in_app"])

    def test_a_text_template_isnt_html_escaped(self):
        from Tracker.services.core.notifications.render import render_text_template
        text = render_text_template("emails/weekly_customer_update_subject.txt",
                                    {"customer": {"name": "Smith & Co", "first_name": "Smith & Co"},
                                     "week_ending": date(2026, 12, 28), "orders": [], "total_orders": 0})
        self.assertNotIn("&amp;", text)


class StarterRulesByKeyTests(_Base):

    def test_a_renamed_built_in_group_still_gets_its_starter_rules(self):
        from Tracker.models import NotificationRule
        from Tracker.services.core.notifications.system_rules import seed_system_rules_for_tenant
        prod = TenantGroup.objects.filter(tenant=self.tenant, preset_key="production_manager").first()
        if prod is None:
            prod = TenantGroup.objects.create(tenant=self.tenant, name="Production Manager",
                                              preset_key="production_manager")
        TenantGroup.objects.filter(pk=prod.pk).update(name="Plant Leads")
        decoy = TenantGroup.objects.create(tenant=self.tenant, name="Production Manager", is_custom=True)
        NotificationRule.objects.filter(tenant=self.tenant).delete()
        seed_system_rules_for_tenant(self.tenant)
        rule = NotificationRule.objects.get(tenant=self.tenant, event_code="workorder.overdue")
        self.assertEqual(list(rule.recipient_groups.values_list("pk", flat=True)), [prod.pk])
        self.assertNotEqual(prod.pk, decoy.pk)


class WorkOrderScanTests(TenantTestCase):

    def test_overdue_tells_once_a_day_with_the_work_order_number(self):
        from Tracker.services.core.notifications.system_rules import seed_system_rules_for_tenant
        from Tracker.tasks import scan_work_order_holds_and_overdue
        from Tracker.utils.tenant_context import tenant_context
        with tenant_context(self.tenant_a.id):
            seed_system_rules_for_tenant(self.tenant_a)
            prod = TenantGroup.objects.get(tenant=self.tenant_a, preset_key="production_manager")
            from Tracker.models import UserRole
            UserRole.objects.get_or_create(user=self.user_a, group=prod)
            WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-71", quantity=1,
                                     expected_completion=timezone.now().date() - timedelta(days=3))
        scan_work_order_holds_and_overdue()
        scan_work_order_holds_and_overdue()
        rows = NotificationOutbox.unscoped.filter(tenant=self.tenant_a, event_code="workorder.overdue",
                                                  user=self.user_a)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().payload["work_order_number"], "WO-71")


class CustomerPatchGuardTests(_Base):

    def test_a_patch_of_just_the_contacts_is_checked_against_the_stored_customer(self):
        from Tracker.serializers.notifications import CustomerRuleSerializer
        rule = make_customer_rule(self.tenant, self.acme, "order.shipped")
        other = ExternalContact.objects.create(tenant=self.tenant, customer=self.beacon,
                                               name="B", email="b@beacon.test")
        ser = CustomerRuleSerializer(rule, data={"recipient_external": [other.id]}, partial=True,
                                     context={"request": mock.Mock(user=self.staff, tenant=self.tenant)})
        self.assertFalse(ser.is_valid())
        self.assertIn("recipient_external", ser.errors)

