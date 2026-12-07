"""NotificationTask's IN_APP and SMS channels were placeholders: IN_APP's sender only
logged, SMS had no sender, and no code creates either. In-app delivery is
NotificationOutbox's 'in_app' channel. Choices only: no column change."""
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
                choices=[("EMAIL", "Email")],
                default="EMAIL",
                max_length=20,
            ),
        ),
    ]
