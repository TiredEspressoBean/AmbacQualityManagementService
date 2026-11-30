from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('Tracker', '0327_parts_correct_part_status'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='parts',
            options={'permissions': [('resolve_step_decision', 'Can resolve a manual decision-point step (choose the routing branch)'), ('correct_part_status', "Can correct a part's recorded status"), ('force_advance_part', 'Can force a part on to its next step')], 'verbose_name': 'Part', 'verbose_name_plural': 'Parts'},
        ),
    ]
