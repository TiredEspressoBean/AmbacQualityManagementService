"""Every account's username becomes its email (one person, one identifier).

User.save now keeps the two equal; this aligns accounts written before. An account with
no email keeps its username. Repeated until nothing changes, so an account whose email
is freed by another's alignment later in a pass still aligns. An account with no email
that holds another account's email as its username gives it up (its username gets its
id appended) — otherwise User.save, which sets username = email, could never save the
account whose email it is (it couldn't even sign in).
"""
from django.db import migrations
from django.db.models import F


def align(apps, schema_editor):
    User = apps.get_model("Tracker", "User")
    users = User._default_manager
    for _ in range(10):
        taken = set(users.values_list("username", flat=True))
        changed = False
        for user in (users.exclude(email="").exclude(email__isnull=True)
                     .exclude(username=F("email")).only("id", "username", "email")):
            if user.email in taken:
                holder = users.filter(username=user.email).exclude(pk=user.pk).first()
                if holder is not None and not holder.email:
                    users.filter(pk=holder.pk).update(username=f"{holder.username}#{holder.pk}")
                    taken.discard(user.email)
                else:
                    continue   # its holder aligns to its own email in this pass or the next
            taken.discard(user.username)
            taken.add(user.email)
            users.filter(pk=user.pk).update(username=user.email)
            changed = True
        if not changed:
            break


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0390_notification_delivery_defaults"),
    ]

    operations = [
        migrations.RunPython(align, migrations.RunPython.noop),
    ]
