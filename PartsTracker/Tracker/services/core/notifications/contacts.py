"""External contacts: archiving one handles what points at it; a contact may stop the
emails with their unsubscribe link."""
from __future__ import annotations

import secrets

from django.db import transaction
from django.utils import timezone


@transaction.atomic
def archive_external_contact(contact) -> None:
    """Archive `contact` (the API's delete) and unlink it from every rule and schedule
    that names it: the editors hide an archived contact, so a link left behind could
    never be removed — and it kept being emailed."""
    contact.notification_rules.clear()
    contact.notification_schedules.clear()
    contact.delete()


def contact_for_token(token: str):
    """The live contact an unsubscribe link names, or None (unknown, used, deleted).

    Cross-tenant by design: the link is public and carries no tenant, so the token is
    looked up across tenants (`unscoped`) — it is a 256-bit secret, issued per contact
    and cleared when used."""
    from Tracker.models import ExternalContact
    if not token:
        return None
    return (ExternalContact.unscoped  # tenant-safe: public link; the token is the credential
            .select_related("tenant").filter(unsubscribe_token=token, archived=False).order_by("pk").first())


def unsubscribe_link_token(contact) -> str:
    """The contact's unsubscribe token, issuing one if they have none (a contact created
    before tokens were issued), so every email to them carries a working link."""
    if not contact.unsubscribe_token:
        contact.unsubscribe_token = secrets.token_urlsafe(32)
        type(contact).unscoped.filter(pk=contact.pk).update(  # tenant-safe: this contact's own row
            unsubscribe_token=contact.unsubscribe_token)
    return contact.unsubscribe_token


@transaction.atomic
def unsubscribe(contact) -> None:
    """The contact turns emails off: disabled, the token cleared (one use), the time
    recorded; the audit entry says it was the contact, by their link. An admin may switch
    them back on, which issues a fresh token."""
    from Tracker.utils.tenant_context import tenant_context
    with tenant_context(contact.tenant_id):
        contact._audit_by = {"by": "unsubscribe link", "contact_email": contact.email}
        contact.enabled = False
        contact.unsubscribe_token = ""
        contact.unsubscribed_at = timezone.now()
        contact.save(update_fields=["enabled", "unsubscribe_token", "unsubscribed_at", "updated_at"])
