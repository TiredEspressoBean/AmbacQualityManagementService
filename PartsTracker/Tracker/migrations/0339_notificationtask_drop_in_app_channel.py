"""NotificationTask's IN_APP channel was a placeholder (its sender only logged). No code
creates IN_APP tasks; in-app delivery is NotificationOutbox's 'in_app' channel. Choices
only: no column change."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0338_notificationtask_skipped"),
    ]

    operations = [
        migrations.AlterField(
            model_name="notificationtask",
            name="channel_type",
            field=models.CharField(
                choices=[("EMAIL", "Email"), ("SMS", "SMS")],
                default="EMAIL",
                max_length=20,
            ),
        ),
    ]
