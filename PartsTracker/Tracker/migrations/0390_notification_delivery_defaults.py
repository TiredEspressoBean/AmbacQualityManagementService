"""Notification delivery defaults.

1. Turn on the tenant-wide notification default rows seeded "off". The seeder wrote a
   tenant-wide TenantNotificationDefault row per channel with enabled=default_on, so
   the two default-off events (workorder.held, order.shipped) got enabled=False rows
   that vetoed every rule's channel: the "Held work orders" starter rule and
   order.shipped rule recipients received nothing. "Off by default" means no rule asks
   for the event; the seeder now writes these rows enabled. Only tenant-wide rows
   (role NULL) of those two events are touched.
2. NotificationRule.min_gap_seconds defaults to 0, and personal rules carrying the old
   3600 default go to 0: "Subscribe to event" sent no gap, and the cooldown is per
   rule and recipient, not per record, so a second record within the hour was dropped.
"""
from django.db import migrations, models

DEFAULT_OFF_EVENTS = ("workorder.held", "order.shipped")


def forward(apps, schema_editor):
    # Every tenant's rows: the historical default manager is unscoped.
    defaults = apps.get_model("Tracker", "TenantNotificationDefault")._default_manager
    defaults.filter(
        event_code__in=DEFAULT_OFF_EVENTS, role__isnull=True, enabled=False,
    ).update(enabled=True)
    rules = apps.get_model("Tracker", "NotificationRule")._default_manager
    rules.filter(scope_kind="personal", min_gap_seconds=3600).update(min_gap_seconds=0)


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0389_purge_credential_audit_entries"),
    ]

    operations = [
        migrations.AlterField(
            model_name="notificationrule",
            name="min_gap_seconds",
            field=models.PositiveIntegerField(
                default=0,
                help_text=(
                    "Per-(rule, recipient) cooldown. Recipients will not receive "
                    "another notification from this rule until this many seconds "
                    "have passed. 0 disables dedup."
                ),
            ),
        ),
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
