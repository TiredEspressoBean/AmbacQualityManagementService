"""MaterialLot.follows_parent: a piece split off before its parent's decision follows
it (inventory hunt 2026-12-08 #2); and MaterialLot's own managers (the QuerySet rules)
keep SecureModel's default and base manager, `unscoped`.

Backfill: an existing piece still in its parent's pre-decision status, with no
disposition of its own, keeps following — what `following_children` matched before.
Others don't. (A piece of accepted stock that happens to share its held parent's status
can't be told apart from history; it is backfilled as following, as it was treated.)
"""
from django.db import migrations, models

FOLLOW_FROM = ("RECEIVED", "AWAITING_INSPECTION", "QUARANTINE", "REJECTED")


def backfill(apps, schema_editor):
    MaterialLot = apps.get_model("Tracker", "MaterialLot")
    rows = MaterialLot._base_manager
    for child in (rows.filter(parent_lot__isnull=False, status__in=FOLLOW_FROM,
                              dispositions__isnull=True)
                  .select_related("parent_lot").only("id", "status", "parent_lot__status")):
        if child.parent_lot.status == child.status:
            rows.filter(pk=child.pk).update(follows_parent=True)


class Migration(migrations.Migration):

    dependencies = [
        ('Tracker', '0341_archive_affinities_of_archived_machines'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='materiallot',
            options={'base_manager_name': 'unscoped', 'default_manager_name': 'unscoped', 'ordering': ['-received_date'], 'permissions': [('reject_whole_lot', 'Can reject a whole lot back to the vendor'), ('accept_incomplete_sample', 'Can accept a lot whose inspection sample is unfinished'), ('hold_materiallot', 'Can place a hold on a material lot'), ('chase_materiallot', 'Can chase a late delivery'), ('inspect_materiallot', 'Can accept or reject an incoming lot')], 'verbose_name': 'Material Lot', 'verbose_name_plural': 'Material Lots'},
        ),
        migrations.AddField(
            model_name='materiallot',
            name='follows_parent',
            field=models.BooleanField(default=False, help_text="Split off before its parent's decision, so it follows that decision"),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
