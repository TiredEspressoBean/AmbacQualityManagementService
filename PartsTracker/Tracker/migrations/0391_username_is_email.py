"""Every account's username becomes its email (one person, one identifier).

User.save now keeps the two equal; this aligns accounts written before. An account with
no email keeps its username, and one whose email is already another account's username
is left (logged) rather than failing the migration.
"""
from django.db import migrations
from django.db.models import F


def align(apps, schema_editor):
    User = apps.get_model("Tracker", "User")
    users = User._default_manager
    taken = set(users.values_list("username", flat=True))
    for user in users.exclude(email="").exclude(email__isnull=True).exclude(username=F("email")).only("id", "username", "email"):
        if user.email in taken:
            print(f"  username_is_email: account {user.id} left — {user.email!r} is another account's username")
            continue
        taken.discard(user.username)
        taken.add(user.email)
        users.filter(pk=user.pk).update(username=user.email)


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0390_notification_delivery_defaults"),
    ]

    operations = [
        migrations.RunPython(align, migrations.RunPython.noop),
    ]
