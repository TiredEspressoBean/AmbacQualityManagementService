"""Extending one item's life limit — a tool, a part, a core (user ruling 2026-11-11).

An extension is an approval request, the tier for accepting recorded work: whoever asks
names the new hard limit and why; someone OTHER than the requester, holding life-limit
authority (`change_lifelimitdefinition`), approves it; only then is the limit raised,
with both on the record. No supervisor override, and the requester can't approve their
own (this type isn't self-approvable). A reset after refurbishment stays direct.

The asked-for limit waits on the tracking (`pending_hard_limit`); one request is open
per tracking at a time.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

EXTENSION_TYPE = 'LIFE_LIMIT_EXTENSION'
AUTHORITY = 'change_lifelimitdefinition'


def _item(tracking):
    """The object a tracking is on (LifeTracking has content_type + object_id, no
    generic accessor)."""
    model = tracking.content_type.model_class() if tracking.content_type_id else None
    if model is None:
        return None
    manager = getattr(model, 'unscoped', None) or model._default_manager
    return manager.filter(tenant_id=tracking.tenant_id, pk=tracking.object_id).first()  # tenant-safe: explicit tenant filter


def item_page(tracking) -> str | None:
    """The page an item's life is shown on — its Life section, where an extension is
    decided: a tool's equipment page, else the part's (a core's is its part's)."""
    item = _item(tracking)
    name = type(item).__name__ if item is not None else ''
    if name == 'Equipments':
        return f"/editor/equipment/{item.pk}/edit"
    if name == 'Parts':
        return f"/details/Parts/{item.pk}"
    if name == 'Core' and getattr(item, 'part_id', None):
        return f"/details/Parts/{item.part_id}"
    return None


def item_label(tracking) -> str | None:
    """What a tracking is ON, when it isn't the page's own item: a core's limits shown
    on its part's page say they're the core's."""
    if tracking.content_type_id is None or tracking.content_type.model != 'core':
        return None
    item = _item(tracking)
    if item is not None:
        return f"Core {item.serial_number or item.core_number}"
    return None


def request_title(tracking) -> str:
    """An extension request's title: what's asked ("GW Die life: raise to 4"), or, once
    decided, the limit it was about."""
    from Tracker.services.life_tracking.life_tracking import amount
    name = tracking.definition.name
    # The request's content_object may be a copy loaded before the limit was asked for.
    tracking.refresh_from_db(fields=['pending_hard_limit'])
    if tracking.pending_hard_limit is not None:
        return f"{name}: raise to {amount(tracking.pending_hard_limit)}"
    return f"{name}: life limit extension"


def open_request(tracking):
    """The tracking's extension request awaiting a decision, or None."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest
    return (ApprovalRequest.objects  # tenant-safe: .objects auto-scopes
            .filter(content_type=ContentType.objects.get_for_model(tracking),
                    object_id=str(tracking.pk), approval_type=EXTENSION_TYPE, status='PENDING')
            .order_by('-requested_at').first())


def _item_trackings(tracking) -> list:
    """The same item's trackings against every version of `tracking`'s definition — a
    version is the same limit (user ruling 2026-12-09) — `tracking` included. A request
    made on one version's row survived a reset of another's (reman round 6, 2)."""
    from Tracker.models import LifeTracking
    versions = {v.pk for v in tracking.definition.get_version_history()} | {tracking.definition_id}
    return list(LifeTracking.objects.filter(  # tenant-safe: .objects auto-scopes
        content_type_id=tracking.content_type_id, object_id=tracking.object_id,
        definition_id__in=versions))


def _reset_since(tracking, request) -> bool:
    """The item was reset after `request` was made — on any version's tracking of it
    (_item_trackings: its reset history)."""
    from django.utils.dateparse import parse_datetime
    asked = getattr(request, 'requested_at', None)
    if asked is None:
        return False
    for row in _item_trackings(tracking):
        for entry in row.reset_history or []:
            at = parse_datetime(entry.get('at') or '')
            if at is not None and at > asked:
                return True
    return False


def lapse_on_reset(tracking, user) -> None:
    """A reset starts a fresh life (user ruling 2026-12-16): an extension still waiting
    lapses — its request closed as lapsed, recorded, the asked-for limit cleared — on any
    version's tracking of the item (_item_trackings; reman round 6, 2)."""
    for row in _item_trackings(tracking):
        request = open_request(row)
        if request is not None:
            request.status = 'CANCELLED'
            request.notes = (f"{request.notes}\n" if request.notes else "") + (
                "Lapsed: the tool was reset; request again for the new life.")
            request.save(update_fields=['status', 'notes'])
        if row.pending_hard_limit is not None:
            row.pending_hard_limit = None
            row.save(update_fields=['pending_hard_limit', 'updated_at'])
    tracking.refresh_from_db(fields=['pending_hard_limit'])


def request_extension(tracking, user, *, hard_limit, reason: str):
    """Ask for `tracking`'s hard limit to be raised to `hard_limit`. Returns the
    ApprovalRequest. Raises ValidationError for a missing reason, a limit that doesn't
    raise it, or a request already open."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest, GroupApproverAssignment, TenantGroup
    from Tracker.services.core.approval import notify_approvers
    from Tracker.services.life_tracking.life_tracking import amount

    # A lot's shelf life extends through extend_shelf_life, which moves its use-by date
    # with it (reman round 5, 9): raised here, the record's date and the lot's split.
    if tracking.content_type.model == 'materiallot':
        raise ValidationError("A lot's shelf life is extended on the lot, with the new use-by "
                              "date (Extend shelf life).")
    reason = (reason or '').strip()
    if len(reason) < 10:
        raise ValidationError("Say why it's safe to run longer (at least 10 characters).")
    try:
        new_limit = Decimal(str(hard_limit))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("The new hard limit is a number.")
    current = tracking.effective_hard_limit
    if current is not None and new_limit <= current:
        raise ValidationError(f"An extension raises the limit: it's {amount(current)} now.")
    if open_request(tracking) is not None:
        raise ValidationError("An extension for this limit is already waiting for approval.")

    tenant = tracking.tenant
    with transaction.atomic():
        approval = ApprovalRequest.objects.create(
            tenant=tenant,
            approval_number=ApprovalRequest.generate_approval_number(tenant),
            content_type=ContentType.objects.get_for_model(tracking),
            object_id=str(tracking.pk),
            approval_type=EXTENSION_TYPE,
            requested_by=user if (user and user.is_authenticated) else None,
            reason=f"{reason} (raise {tracking.definition.name} to {amount(new_limit)})",
            flow_type="ANY",
        )
        for group in (TenantGroup.objects
                      .filter(tenant=tenant, permissions__codename=AUTHORITY).distinct()):
            GroupApproverAssignment.objects.create(approval_request=approval, group=group)
        tracking.pending_hard_limit = new_limit
        tracking.save(update_fields=['pending_hard_limit', 'updated_at'])
    notify_approvers(approval)
    return approval


def _current_tracking(tracking):
    """`(tracking, lapsed)`: the same item's tracking against the current version of its
    definition — made, at the count carried, where missing — and whether the revision
    changed the hard limit (an extension decided now lapses). The tracking itself, not
    lapsed, while its definition is current."""
    from Tracker.models import LifeTracking
    from Tracker.services.life_tracking.life_tracking import carried_count, carried_overrides
    definition = tracking.definition
    if definition.is_current_version and not definition.archived:
        return tracking, False
    current = definition.get_version_history()[-1]
    if current.pk == definition.pk or not current.is_current_version or current.archived:
        return tracking, False
    obj = tracking.tracked_object
    carried = carried_count(obj, current)
    now, _ = LifeTracking.for_object(
        obj, current, accumulated=carried if carried is not None else Decimal(0),
        **carried_overrides(obj, current))
    return now, current.hard_limit != definition.hard_limit


def decided(tracking, request, approved: bool) -> None:
    """The cascade's call when an extension request is decided: approved, the hard
    limit is raised (approved by the approver, the request keeping who asked);
    otherwise the asked-for limit is dropped and nothing changes."""
    from Tracker.services.life_tracking.life_tracking import amount, apply_life_override
    # The request's content_object may be a copy loaded before the limit was asked
    # for (cached when the approvers were notified): read the row as it is now.
    tracking.refresh_from_db()
    pending = tracking.pending_hard_limit
    tracking.pending_hard_limit = None
    tracking.save(update_fields=['pending_hard_limit', 'updated_at'])
    # Reset since it was asked for: a fresh life, which the request didn't cover (user
    # ruling 2026-12-16; reman round 5, 6). Nothing is applied.
    if approved and _reset_since(tracking, request):
        request.notes = (f"{request.notes}\n" if request.notes else "") + (
            "The tool was reset after this was asked for; request again for the new life.")
        request.save(update_fields=['notes'])
        return
    # The limit was revised while this waited: it lands on the current version's
    # tracking of the same item — or lapses, when the revision changed the hard limit
    # (the carry rule, life_tracking.carried_overrides). It landed on the superseded
    # tracking nothing reads (reman hunt round 3, 8).
    tracking, lapsed = _current_tracking(tracking)
    if approved and pending is not None and lapsed:
        request.notes = (f"{request.notes}\n" if request.notes else "") + (
            f"{tracking.definition.name} was revised to "
            f"{amount(tracking.definition.hard_limit)} before this was decided; the "
            "extension lapsed. Ask again against the new limit if it's still needed.")
        request.save(update_fields=['notes'])
        return
    if approved and pending is not None:
        from Tracker.services.life_tracking.tool_life import plan_capacity_changed
        was_blocked = tracking.is_blocked
        apply_life_override(tracking, hard_limit=pending,
                            soft_limit=tracking.soft_limit_override,  # kept as it was
                            reason=(request.reason or '')[:200],
                            approved_by=request.get_primary_approver())
        if tracking.is_blocked != was_blocked:
            plan_capacity_changed(tracking)
