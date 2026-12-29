"""TrainingRecord.expiry_derived: whether the expiry was calculated (completion + the
type's validity) or typed in, so correcting the completion date or the type recalculates
a calculated one (ruling 12/28). Existing records: an expiry equal to completion + the
type's validity is read as calculated."""
from datetime import timedelta

from django.db import migrations, models


def mark_derived(apps, schema_editor):
    records = apps.get_model('Tracker', 'TrainingRecord')._default_manager   # every tenant's
    derived = []
    for rec in (records.filter(expires_date__isnull=False, training_type__validity_period_days__gt=0)
                .select_related('training_type').only('id', 'completed_date', 'expires_date',
                                                      'training_type__validity_period_days')):
        if rec.expires_date == rec.completed_date + timedelta(days=rec.training_type.validity_period_days):
            derived.append(rec.pk)
    records.filter(pk__in=derived).update(expiry_derived=True)


class Migration(migrations.Migration):

    dependencies = [
        ('Tracker', '0393_externalcontact_unsubscribed_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='trainingrecord',
            name='expiry_derived',
            field=models.BooleanField(default=False, editable=False, help_text="The expiry was calculated (completion + the type's validity), not typed in: correcting the completion date or the training type recalculates it."),
        ),
        migrations.RunPython(mark_derived, migrations.RunPython.noop),
    ]
