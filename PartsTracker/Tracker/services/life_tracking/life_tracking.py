"""
LifeTracking aggregate services.

Increment usage, reset after overhaul, or apply per-instance
engineering overrides to service limits.
"""
from __future__ import annotations

from decimal import Decimal

from django.utils import timezone

from Tracker.models import LifeTracking


def amount(value) -> str:
    """A count or limit as people write it: 2, 2.5 — not 2.00."""
    if value is None:
        return ''
    text = f"{Decimal(str(value)).normalize():f}"
    return text


def carried_count(obj, definition):
    """What `obj` has used against earlier versions of `definition`: the newest earlier
    version's tracking's count, or None. A revised limit (raised, say) is the same
    limit, so its count carries over rather than starting again from zero."""
    from django.contrib.contenttypes.models import ContentType
    ct = ContentType.objects.get_for_model(obj)
    previous = definition.previous_version
    while previous is not None:
        old = LifeTracking.objects.filter(  # tenant-safe: generic FK to a scoped object
            content_type=ct, object_id=obj.pk, definition=previous).first()
        if old is not None:
            return old.accumulated
        previous = previous.previous_version
    return None


def carried_overrides(obj, definition) -> dict:
    """The approved extension `obj` had against the newest earlier version of
    `definition`, as tracking fields to start the new one with — or {}. It carries
    unless the revision changed the hard limit: a new limit is a new decision, and the
    extension lapses (user ruling 2026-12-15). It was dropped on every revision."""
    from django.contrib.contenttypes.models import ContentType
    ct = ContentType.objects.get_for_model(obj)
    previous = definition.previous_version
    while previous is not None:
        old = LifeTracking.objects.filter(  # tenant-safe: generic FK to a scoped object
            content_type=ct, object_id=obj.pk, definition=previous).first()
        if old is not None:
            if old.hard_limit_override is None or previous.hard_limit != definition.hard_limit:
                return {}
            # Who approved it travels with it, as copy_shelf_life carries it (round 3, 7).
            return {'hard_limit_override': old.hard_limit_override,
                    'soft_limit_override': old.soft_limit_override,
                    'override_reason': old.override_reason,
                    'override_approved_by': old.override_approved_by,
                    'expires_on': old.expires_on}   # the date it meant (round 4, 9)
        previous = previous.previous_version
    return {}


def increment_life_tracking(tracking: LifeTracking, value) -> LifeTracking:
    """Add to accumulated value. `value` may be negative for corrections."""
    tracking.accumulated += Decimal(str(value))
    tracking.save(update_fields=['accumulated', 'updated_at', 'cached_status'])
    return tracking


def reset_life_tracking(
    tracking: LifeTracking,
    user=None,
    reason: str = '',
) -> LifeTracking:
    """Zero the accumulated value (e.g. after rebuild/overhaul).

    A reset starts a fresh life (user ruling 2026-12-16): an extension approved for the
    old life goes with it — hard and soft overrides, the reason and approver cleared,
    kept in the reset entry — so a refurbished tool runs to the standard limit until a
    new extension is approved.

    Appends an entry to `reset_history` for audit. django-auditlog also
    captures the change automatically.
    """
    history_entry = {
        'at': timezone.now().isoformat(),
        'from_value': float(tracking.accumulated),
        'reason': reason,
        'user_id': str(user.pk) if user else None,
        # Shown on the item's Life section ("reset by … — why").
        'by': (user.get_full_name() or user.get_username()) if user else '',
    }
    if tracking.hard_limit_override is not None or tracking.soft_limit_override is not None:
        history_entry['cleared_extension'] = {
            'hard_limit': float(tracking.hard_limit_override) if tracking.hard_limit_override is not None else None,
            'soft_limit': float(tracking.soft_limit_override) if tracking.soft_limit_override is not None else None,
            'reason': tracking.override_reason,
            'approved_by': str(tracking.override_approved_by_id) if tracking.override_approved_by_id else None,
        }
    tracking.reset_history = tracking.reset_history + [history_entry]
    tracking.accumulated = Decimal('0')
    tracking.source = LifeTracking.Source.RESET
    tracking.hard_limit_override = None
    tracking.soft_limit_override = None
    tracking.override_reason = ''
    tracking.override_approved_by = None
    tracking.save()
    # An extension still waiting lapses with the old life (reman round 5, 6).
    from Tracker.services.life_tracking.extension import lapse_on_reset
    lapse_on_reset(tracking, user)
    return tracking


def apply_life_override(
    tracking: LifeTracking,
    hard_limit=None,
    soft_limit=None,
    reason: str = '',
    approved_by=None,
    expires_on=None,
) -> LifeTracking:
    """Set per-instance limit overrides (engineering-approved extended service).

    Pass None to clear an override. `expires_on`: the use-by date the new limit means,
    for a calendar record that expires on a date (shelf life); without one, the record
    goes by its limit — a date kept from before would outrank the new limit.
    """
    tracking.hard_limit_override = hard_limit
    tracking.soft_limit_override = soft_limit
    tracking.override_reason = reason
    tracking.override_approved_by = approved_by
    tracking.expires_on = expires_on
    tracking.save()
    return tracking
