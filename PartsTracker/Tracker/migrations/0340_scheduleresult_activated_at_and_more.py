"""ScheduleResult.activated_at (when it went live) and one live schedule per tenant.

Backfill: a schedule that went live is one that is live now or carries tasks (a solve
that found no plan writes none) — its activated_at is its created_at, the best record
there is. A committed draft therefore keeps its solve time for history; new commits
record the commit. One that never went live stays empty.

Before the constraint: a tenant with more than one active schedule (two solves that
finished together) keeps its newest; the others are made inactive and stale rather
than the migration failing.
"""
from django.db import migrations, models
from django.db.models import Count, Exists, OuterRef


def backfill_and_dedupe(apps, schema_editor):
    ScheduleResult = apps.get_model("Tracker", "ScheduleResult")
    ScheduledTask = apps.get_model("Tracker", "ScheduledTask")
    rows = ScheduleResult._base_manager
    went_live = (rows.filter(is_draft=False)
                 .filter(models.Q(is_active=True)
                         | Exists(ScheduledTask._base_manager.filter(schedule=OuterRef("pk")))))
    for row in went_live.only("id", "created_at"):
        rows.filter(pk=row.pk).update(activated_at=row.created_at)

    dupes = (rows.filter(is_active=True).values("tenant_id")
             .annotate(n=Count("id")).filter(n__gt=1))
    for d in dupes:
        keep = (rows.filter(tenant_id=d["tenant_id"], is_active=True)
                .order_by("-created_at").values_list("id", flat=True).first())
        (rows.filter(tenant_id=d["tenant_id"], is_active=True).exclude(pk=keep)
         .update(is_active=False, is_stale=True))


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0339_notificationtask_drop_in_app_channel"),
    ]

    operations = [
        migrations.AddField(
            model_name="scheduleresult",
            name="activated_at",
            field=models.DateTimeField(
                blank=True, db_index=True, null=True,
                help_text="When this schedule went live (solved live, committed or restored); "
                          "empty for one that never did."),
        ),
        migrations.RunPython(backfill_and_dedupe, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="scheduleresult",
            constraint=models.UniqueConstraint(
                condition=models.Q(("is_active", True)), fields=("tenant",),
                name="one_active_schedule_per_tenant"),
        ),
    ]
