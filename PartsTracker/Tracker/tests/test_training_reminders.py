"""Training notification schedules (user-approved brief 2026-11-30): the register nags.

One calculation (`services.training.training_due`) feeds the Training → Due view and the
"Training due" reminder schedule; schedules deliver in-app as well as by email.
"""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import JobRole, NotificationOutbox, TrainingType
from Tracker.services.core.clock import tenant_today
from Tracker.services.core.notifications.schedule import fire_schedule
from Tracker.services.core.notifications.scheduled_content import get_provider
from Tracker.services.training import (
    DUE_EXPIRING, DUE_BELOW_LEVEL, DUE_MISSING, DUE_OVERDUE, build_training_matrix, create_training_record,
    create_training_requirement, training_due,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.notifications.factories import make_tenant_schedule


class _Fixture(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.today = tenant_today(t)
        self.role = JobRole.objects.create(tenant=t, name="Assembler")
        self.cmm = TrainingType.objects.create(tenant=t, name="CMM Operation",
                                               validity_period_days=365)
        self.harass = TrainingType.objects.create(tenant=t, name="Harassment Prevention",
                                                  validity_period_days=730, completion_only=True)
        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", email="alice@tr.test", password="x",
                                              tenant=t, first_name="Alice", job_role=self.role)
        self.bob = User.objects.create_user(username="bob", email="bob@tr.test", password="x",
                                            tenant=t, first_name="Bob")
        self._joined(self.alice, days_ago=400)
        self._joined(self.bob, days_ago=400)
        self._joined(self.user_a, days_ago=400)

    def _joined(self, user, *, days_ago):
        user.date_joined = timezone.now() - timedelta(days=days_ago)
        user.save(update_fields=["date_joined"])

    def _record(self, user, tt, *, completed_days_ago=10, level=3, expires=None):
        return create_training_record(
            tenant=self.tenant_a, user=user, training_type=tt, level=level,
            completed_date=self.today - timedelta(days=completed_days_ago),
            **({"expires_date": expires} if expires is not None else {}))

    def _due(self, **kw):
        kw.setdefault("expiring_within_days", None)
        return {(i.user_name, i.training_name): i for i in training_due(self.tenant_a, **kw)}


class TrainingDueTests(_Fixture):

    def test_role_requirement_missing_overdue_and_expiring(self):
        create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)
        self.assertEqual(self._due()[("Alice", "CMM Operation")].status, DUE_MISSING)

        self._record(self.alice, self.cmm, completed_days_ago=400,
                     expires=self.today - timedelta(days=5))
        item = self._due()[("Alice", "CMM Operation")]
        self.assertEqual((item.status, item.days, item.status_text), (DUE_OVERDUE, 5, "Overdue 5 days"))

        self._record(self.alice, self.cmm, expires=self.today + timedelta(days=20))
        self.assertNotIn(("Alice", "CMM Operation"), self._due())
        item = self._due(expiring_within_days=30)[("Alice", "CMM Operation")]
        self.assertEqual((item.status, item.days), (DUE_EXPIRING, 20))
        # Bob has no role: nothing of CMM falls on him.
        self.assertNotIn(("Bob", "CMM Operation"), self._due())

    def test_an_all_staff_requirement_falls_on_every_active_staff_user(self):
        create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True)
        due = self._due()
        for name in ("Alice", "Bob"):
            self.assertEqual(due[(name, "Harassment Prevention")].status, DUE_MISSING)
        self.bob.is_active = False
        self.bob.save(update_fields=["is_active"])
        self.assertNotIn(("Bob", "Harassment Prevention"), self._due())
        # The matrix shows the same gap.
        rows = {o["name"]: o for o in build_training_matrix(self.tenant_a)["operators"]}
        self.assertEqual(rows["Alice"]["gap_count"], 1)

    def test_a_new_hire_is_not_missing_until_the_grace_period_ends(self):
        self.harass.complete_within_days = 30
        self.harass.save(update_fields=["complete_within_days"])
        req = create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True)
        # A long-standing requirement: the grace runs from joining.
        type(req).objects.filter(pk=req.pk).update(created_at=timezone.now() - timedelta(days=400))
        self._joined(self.bob, days_ago=10)
        self.assertNotIn(("Bob", "Harassment Prevention"), self._due())
        self._joined(self.bob, days_ago=45)
        item = self._due()[("Bob", "Harassment Prevention")]
        self.assertEqual((item.status, item.days), (DUE_MISSING, 15))

    def test_completion_only_is_satisfied_by_any_in_date_record(self):
        create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True,
                                    min_level=4)
        self._record(self.bob, self.harass, level=1)
        self.assertNotIn(("Bob", "Harassment Prevention"), self._due())
        self.assertIn(("Alice", "Harassment Prevention"), self._due())
        # A levelled type still asks for its level. Held in date below it, it is below
        # the level, not missing (walk 2026-12-02).
        req = create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)
        self._record(self.alice, self.cmm, level=1)
        item = self._due()[("Alice", "CMM Operation")]
        self.assertEqual((item.status, item.held_level, item.required_level),
                         (DUE_BELOW_LEVEL, 1, req.min_level))
        self.assertEqual(item.status_text, f"Below required level (L1 of L{req.min_level})")


class TrainingDueProviderTests(_Fixture):

    def setUp(self):
        super().setUp()
        create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)
        self.provider = get_provider("training_due")

    def _build(self, recipient, **params):
        vp = self.provider.validate_params(params, tenant=self.tenant_a)
        return self.provider.build_content(validated_params=vp, tenant=self.tenant_a,
                                           recipient=recipient)

    def test_own_gives_each_person_theirs_and_nothing_due_sends_nothing(self):
        content = self._build(self.alice, audience="own")
        self.assertIn("CMM Operation", content.subject)
        self.assertIn("Missing", content.text)
        self.assertEqual(content.action_url, "/quality/training/due")
        self.assertIsNone(self._build(self.bob, audience="own"))

    def test_everyone_lists_the_whole_register_by_person_for_a_recorder(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["change_trainingrecord"])
        content = self._build(self.user_a, audience="everyone")
        self.assertIn("1 person", content.subject)
        self.assertIn("Alice", content.text)

    def test_everyones_list_isnt_sent_to_someone_who_doesnt_record_training(self):
        # Sent to all staff, the rest get their own — as the Due view (walk 2026-12-01).
        self.assertIsNone(self._build(self.bob, audience="everyone"))
        own = self._build(self.alice, audience="everyone")
        self.assertIn("Your training", own.subject)
        self.assertNotIn("Bob", own.text)

    def test_params_narrow_to_types_and_reject_another_tenants(self):
        self.assertIsNone(self._build(self.alice, audience="own",
                                      training_type_ids=[str(self.harass.id)]))
        other = TrainingType.all_tenants.create(tenant=self.tenant_b, name="Elsewhere")
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.provider.validate_params({"training_type_ids": [str(other.id)]}, tenant=self.tenant_a)


class DueReviewFixTests(_Fixture):
    """Review of a420115e: who is listed, from when, and on which record."""

    def test_a_suspended_person_is_neither_listed_nor_in_the_matrix(self):
        from Tracker.services.core.tenant_membership import suspend_membership
        create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True)
        suspend_membership(self.bob, self.tenant_a)
        self.assertNotIn(("Bob", "Harassment Prevention"), self._due())
        names = {o["name"] for o in build_training_matrix(self.tenant_a)["operators"]}
        self.assertNotIn("Bob", names)

    def test_a_new_requirement_gives_long_standing_staff_the_grace_period_too(self):
        self.harass.complete_within_days = 30
        self.harass.save(update_fields=["complete_within_days"])
        req = create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True)
        # Bob joined 400 days ago; the requirement is new: not missing yet.
        self.assertNotIn(("Bob", "Harassment Prevention"), self._due())
        type(req).objects.filter(pk=req.pk).update(created_at=timezone.now() - timedelta(days=40))
        item = self._due()[("Bob", "Harassment Prevention")]
        self.assertEqual((item.status, item.days), (DUE_MISSING, 10))

    def test_the_longest_lasting_record_at_the_level_decides(self):
        create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)
        # Qualified, lapsed; a later Trainee-level record still in date.
        self._record(self.alice, self.cmm, completed_days_ago=400, level=3,
                     expires=self.today - timedelta(days=5))
        self._record(self.alice, self.cmm, completed_days_ago=10, level=1,
                     expires=self.today + timedelta(days=300))
        item = self._due(expiring_within_days=30)[("Alice", "CMM Operation")]
        self.assertEqual((item.status, item.days), (DUE_OVERDUE, 5))
        # A qualified renewal that outlasts a shorter one: in date, not expiring.
        self._record(self.alice, self.cmm, completed_days_ago=5, level=3,
                     expires=self.today + timedelta(days=200))
        self._record(self.alice, self.cmm, completed_days_ago=300, level=4,
                     expires=self.today + timedelta(days=3))
        self.assertNotIn(("Alice", "CMM Operation"), self._due(expiring_within_days=30))

    def test_a_requirement_on_an_old_version_is_refused(self):
        from django.core.exceptions import ValidationError
        new = self.harass.create_new_version(change_description="v2", description="Updated")
        old = TrainingType.all_tenants.get(pk=self.harass.pk)
        self.assertFalse(old.is_current_version)
        with self.assertRaises(ValidationError):
            create_training_requirement(tenant=self.tenant_a, training_type=old, all_staff=True)
        create_training_requirement(tenant=self.tenant_a, training_type=new, all_staff=True)


class InAppScheduleTests(_Fixture):

    def setUp(self):
        super().setUp()
        create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)

    def _due_schedule(self, **kw):
        sched = make_tenant_schedule(self.tenant_a, provider_kind="training_due",
                                     provider_params={"audience": "own"}, **kw)
        sched.last_fired_at = timezone.now() - timedelta(days=365)
        sched.save(update_fields=["last_fired_at"])
        return sched

    @patch("Tracker.services.core.notifications.tasks.dispatch_outbox_row.delay")
    def test_in_app_delivers_once_per_window_and_is_dispatched(self, delay):
        from Tracker.services.core.notifications.schedule import _render_and_deliver
        sched = self._due_schedule(channels=["in_app"], recipient_users=[self.alice, self.bob])
        window = timezone.now()
        with self.captureOnCommitCallbacks(execute=True):
            _render_and_deliver(sched, fire_window_start=window)
        rows = list(NotificationOutbox.objects.filter(event_code="schedule:training_due"))
        self.assertEqual([(r.user_id, r.channel) for r in rows], [(self.alice.id, "in_app")])
        self.assertEqual(rows[0].rendered_action_url, "/quality/training/due")
        delay.assert_called_once_with(str(rows[0].id))
        # It shows in Alice's feed.
        self.authenticate_as(self.alice, self.tenant_a)
        feed = self.client.get("/api/notifications/feed/").json()
        self.assertIn("CMM Operation", str(feed))
        # The same window again (a retried fire): the idempotency key holds it to one.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(_render_and_deliver(sched, fire_window_start=window), [])
        self.assertEqual(NotificationOutbox.objects.filter(event_code="schedule:training_due").count(), 1)

    @patch("Tracker.services.core.notifications.tasks.dispatch_outbox_row.delay")
    def test_both_channels_write_one_row_each(self, delay):
        sched = self._due_schedule(channels=["in_app", "email"], recipient_users=[self.alice])
        with self.captureOnCommitCallbacks(execute=True):
            fire_schedule(sched.id)
        self.assertEqual(
            sorted(NotificationOutbox.objects.filter(event_code="schedule:training_due")
                   .values_list("channel", flat=True)), ["email", "in_app"])
        self.assertEqual(delay.call_count, 2)

    @patch("Tracker.services.core.notifications.tasks.dispatch_outbox_row.delay")
    def test_all_staff_recipient_resolves_at_fire_without_the_suspended(self, delay):
        from Tracker.services.core.tenant_membership import suspend_membership
        create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True)
        sched = self._due_schedule(channels=["in_app"])
        sched.recipient_all_staff = True
        sched.save(update_fields=["recipient_all_staff"])
        suspend_membership(self.bob, self.tenant_a)
        with self.captureOnCommitCallbacks(execute=True):
            fire_schedule(sched.id)
        got = set(NotificationOutbox.objects.filter(event_code="schedule:training_due")
                  .values_list("user_id", flat=True))
        self.assertIn(self.alice.id, got)
        self.assertNotIn(self.bob.id, got)

    def test_the_fire_schedule_command_delivers_now_inline(self):
        from io import StringIO
        from django.core.management import call_command
        sched = self._due_schedule(channels=["in_app"], recipient_users=[self.alice])
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):  # the command's commit, in a test
            call_command("fire_schedule", str(sched.id), stdout=out)
        row = NotificationOutbox.objects.get(event_code="schedule:training_due")
        self.assertEqual(row.status, "sent")
        self.assertIn("alice", out.getvalue())


class ScheduleApiTests(_Fixture):

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            "view_notificationschedule", "add_notificationschedule",
            "change_notificationschedule", "view_training_matrix", "view_trainingrecord",
            "change_trainingrecord", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)

    def _body(self, **kw):
        body = {"name": "Mandated training", "provider_kind": "training_due",
                "provider_params": {"audience": "own"}, "cadence": "weekly", "day_of_week": 0,
                "time_of_day": "08:00:00", "channels": ["in_app"]}
        body.update(kw)
        return body

    def test_a_training_reminder_is_created_with_checked_params_and_listed_by_report(self):
        r = self.client.post("/api/notifications/schedules/tenant/",
                             self._body(recipient_all_staff=True), format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["provider_params"]["include_missing"], True)
        self.assertIs(r.json()["recipient_all_staff"], True)
        r = self.client.post("/api/notifications/schedules/tenant/", self._body(provider_params={"audience": "all"}),
                             format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.post("/api/notifications/schedules/tenant/", self._body(channels=["sms"]), format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.get("/api/notifications/schedules/tenant/", {"provider_kind": "training_due"})
        self.assertEqual(r.json()["count"] if isinstance(r.json(), dict) else len(r.json()), 1)

    def test_the_register_cant_be_scheduled_on_a_personal_or_customer_schedule(self):
        # Anyone may keep a personal schedule: training_due there would hand them the
        # whole register (review 2026-11-30, HIGH).
        from Tracker.models import Companies
        self.authenticate_as(self.bob, self.tenant_a)
        r = self.client.post("/api/notifications/schedules/personal/",
                             self._body(provider_params={"audience": "everyone"}), format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.authenticate_as(self.user_a, self.tenant_a)
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme")
        self.grant_tenant_permissions(self.alice, self.tenant_a, [
            "view_notificationschedule", "add_notificationschedule", "full_tenant_access"])
        self.authenticate_as(self.alice, self.tenant_a)
        r = self.client.post("/api/notifications/schedules/customer/",
                             self._body(scope_customer=str(acme.id),
                                        provider_params={"audience": "everyone"}), format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_an_enable_toggle_doesnt_re_judge_saved_params(self):
        sched = make_tenant_schedule(self.tenant_a, provider_kind="customer_active_orders",
                                     provider_params={})
        r = self.client.patch(f"/api/notifications/schedules/tenant/{sched.id}/", {"enabled": False},
                              format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_preview_shows_what_one_person_would_get_and_writes_nothing(self):
        create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)
        url = "/api/notifications/schedules/tenant/preview/"
        body = {"provider_kind": "training_due", "provider_params": {"audience": "own"}}
        r = self.client.post(url, {**body, "recipient": self.alice.id}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("CMM Operation", r.json()["subject"])
        r = self.client.post(url, {**body, "recipient": self.bob.id}, format="json")
        self.assertIs(r.json()["nothing_due"], True)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.authenticate_as(self.bob, self.tenant_a)
        self.assertEqual(self.client.post(url, {**body, "recipient": self.bob.id},
                                          format="json").status_code, 403)

    def test_due_is_everyones_for_a_recorder_and_your_own_for_anyone_else(self):
        create_training_requirement(tenant=self.tenant_a, training_type=self.cmm, job_role=self.role)
        create_training_requirement(tenant=self.tenant_a, training_type=self.harass, all_staff=True)
        r = self.client.get("/api/TrainingDue/", {"training_type": str(self.cmm.id)})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([(i["user_name"], i["status"]) for i in r.json()], [("Alice", "MISSING")])
        self.assertEqual(self.client.get("/api/TrainingDue/", {"training_type": "nope"}).status_code, 400)
        self.authenticate_as(self.bob, self.tenant_a)
        r = self.client.get("/api/TrainingDue/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual({i["user_name"] for i in r.json()}, {"Bob"})

    def test_a_completion_only_record_reads_completed(self):
        rec = self._record(self.bob, self.harass)
        r = self.client.get(f"/api/TrainingRecords/{rec.id}/")
        self.assertEqual(r.json()["level_display"], "Completed")


class FollowUpTests(_Fixture):
    """Walk of e3bb351b: reminders follow a training's versions; the personal order
    digest is the owner's company's."""

    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            "view_notificationschedule", "add_notificationschedule",
            "change_notificationschedule", "full_tenant_access"])
        self.authenticate_as(self.user_a, self.tenant_a)

    def _reminder(self, type_ids):
        r = self.client.post("/api/notifications/schedules/tenant/", {
            "name": "CMM", "provider_kind": "training_due", "cadence": "weekly", "day_of_week": 0,
            "time_of_day": "08:00:00", "channels": ["in_app"],
            "provider_params": {"training_type_ids": type_ids}}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_a_reminder_follows_its_training_to_a_new_version(self):
        sched = self._reminder([str(self.cmm.id)])
        new = self.cmm.create_new_version(change_description="v2", description="Revised")
        r = self.client.get(f"/api/notifications/schedules/tenant/{sched['id']}/")
        self.assertEqual(r.json()["provider_params"]["training_type_ids"], [str(new.id)])

    def test_an_old_version_id_is_saved_as_the_current_one(self):
        old_id = str(self.cmm.id)
        new = self.cmm.create_new_version(change_description="v2", description="Revised")
        sched = self._reminder([old_id])
        self.assertEqual(sched["provider_params"]["training_type_ids"], [str(new.id)])

    @patch("Tracker.services.core.notifications.tasks.dispatch_outbox_row.delay")
    def test_a_customer_users_order_digest_is_of_their_company(self, delay):
        from Tracker.models import Companies, NotificationSchedule
        acme = Companies.objects.create(tenant=self.tenant_a, name="Acme", is_customer=True)
        buyer = get_user_model().objects.create_user(
            username="buyer", email="buyer@acme.test", password="x", tenant=self.tenant_a,
            user_type="PORTAL", parent_company=acme)
        body = {"name": "My orders", "provider_kind": "customer_active_orders", "cadence": "weekly",
                "day_of_week": 0, "time_of_day": "08:00:00", "channels": ["in_app", "email"]}
        self.authenticate_as(buyer, self.tenant_a)
        r = self.client.post("/api/notifications/schedules/personal/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertNotIn("customer_id", r.json()["provider_params"])
        sched = NotificationSchedule.objects.get(pk=r.json()["id"])
        sched.last_fired_at = timezone.now() - timedelta(days=365)
        sched.save(update_fields=["last_fired_at"])
        from Tracker.services.core.notifications.scheduled_content import RenderedContent
        with patch("Tracker.services.core.notifications.scheduled_content.customer_active_orders."
                   "CustomerActiveOrdersProvider.build_content",
                   return_value=RenderedContent(subject="Your orders", html="", text="")) as build:
            with self.captureOnCommitCallbacks(execute=True):
                fire_schedule(sched.id)
        self.assertEqual(str(build.call_args.kwargs["validated_params"]["customer_id"]), str(acme.id))
        self.assertEqual(sorted(NotificationOutbox.objects.filter(user=buyer)
                                .values_list("channel", flat=True)), ["email", "in_app"])
        # Staff have no company: no order digest to have.
        self.authenticate_as(self.bob, self.tenant_a)
        r = self.client.post("/api/notifications/schedules/personal/", body, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("customer accounts", r.content.decode())
