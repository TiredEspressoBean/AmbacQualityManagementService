"""Who may receive a notification — the one rule every send path applies to its
resolved users (rule fires, escalation steps, schedules).

- Only working members of the event's tenant: an inactive account, or a member
  suspended here, gets nothing. Removing someone suspends their membership and leaves
  their roles and their own rules in place, so the filter is at delivery.
- A portal customer gets an event only about a record they can open (for_user on the
  event's source). An event with no record to check isn't sent to them: whoever picked
  them — a rule's recipients, a group, an escalation step — could otherwise forward one
  customer's records to another's people. Staff see the tenant's records.
"""
from __future__ import annotations


def working_members(users, tenant) -> list:
    """`users` (deduplicated, order kept) less anyone not an active, unsuspended member
    of `tenant`."""
    from Tracker.models import User
    from Tracker.services.core.tenant_membership import active_member_q

    users = list({u.pk: u for u in users if u is not None}.values())
    if not users:
        return []
    keep = set(User.objects.filter(  # tenant-safe: membership filter
        active_member_q(tenant), is_active=True, pk__in=[u.pk for u in users],
    ).values_list('pk', flat=True))
    return [u for u in users if u.pk in keep]


def may_see_record(user, tenant, source_ct_id, source_oid) -> bool:
    """Whether `user` may be told about the event's record: staff always; a portal
    user only when for_user lets them open it."""
    from Tracker.services.core.user import is_portal_user
    if not is_portal_user(user):
        return True
    if not source_ct_id or not source_oid:
        return False
    from django.contrib.contenttypes.models import ContentType
    model = ContentType.objects.get_for_id(source_ct_id).model_class()
    if model is None or not hasattr(model.objects, 'for_user'):
        return False
    user._current_tenant = tenant
    try:
        return model.objects.for_user(user).filter(pk=source_oid).exists()
    except (ValueError, TypeError):
        return False


def event_recipients(users, tenant, source_ct_id, source_oid) -> list:
    """The users of `users` an event about (source_ct_id, source_oid) may reach."""
    return [u for u in working_members(users, tenant)
            if may_see_record(u, tenant, source_ct_id, source_oid)]
