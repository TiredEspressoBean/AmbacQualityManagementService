"""External contacts: archiving one handles what points at it."""
from __future__ import annotations

from django.db import transaction


@transaction.atomic
def archive_external_contact(contact) -> None:
    """Archive `contact` (the API's delete) and unlink it from every rule and schedule
    that names it: the editors hide an archived contact, so a link left behind could
    never be removed — and it kept being emailed."""
    contact.notification_rules.clear()
    contact.notification_schedules.clear()
    contact.delete()
