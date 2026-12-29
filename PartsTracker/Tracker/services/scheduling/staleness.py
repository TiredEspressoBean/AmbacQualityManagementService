"""Mark a tenant's active committed schedule stale from outside a solve.

`ScheduleResult.is_stale` is an advisory UI flag ("schedule out of date —
re-solve"). It is set when a fresh solve supersedes the active plan, by the
reactive signals in `Tracker/signals.py`, and by service paths that change the
schedulable set without going through a `post_save` the signals watch — notably
bulk `.update()` / `bulk_update` quarantines in `services/qms/` (quality_gate,
batch_disposition), which the `Parts` disruption signal never sees.

Keeping the mechanism in one place means every path trips the flag identically.
"""
from __future__ import annotations


def mark_active_schedule_stale(tenant_id) -> None:
    """Flip the tenant's active, committed schedule to stale.

    Bulk `.update()` (intentionally) bypasses auditlog and save signals —
    `is_stale` is an advisory UI flag, not an audited business fact, and this
    avoids re-entrancy. Drafts are what-if scenarios that never went live, so
    they are left alone.
    """
    if not tenant_id:
        return
    from django.utils import timezone
    from Tracker.models import OptimizationConfig, ScheduleResult
    # all_tenants + explicit tenant_id: callers run in varied contexts (requests,
    # signals, beat tasks); don't depend on the tenant ContextVar being set.
    ScheduleResult.all_tenants.filter(
        tenant_id=tenant_id, is_active=True, is_draft=False, is_stale=False,
    ).update(is_stale=True)
    # When: a draft solved before this, or a plan restored, is out of date too when it
    # goes live (scenario.go_live).
    OptimizationConfig.all_tenants.filter(tenant_id=tenant_id).update(plan_changed_at=timezone.now())


def out_of_date(schedule) -> bool:
    """Whether `schedule` is out of date as it goes live: something that marks a plan
    stale happened after it was solved (OptimizationConfig.plan_changed_at), or it was
    edited after solving (a board edit not undone)."""
    from Tracker.models import OptimizationConfig
    changed = (OptimizationConfig.all_tenants.filter(tenant_id=schedule.tenant_id)  # tenant-safe: explicit tenant_id
               .values_list('plan_changed_at', flat=True).first())
    # Against when its data was READ (the solve's horizon start), not when the row was
    # written: a change during a long solve made after it read the shop is missed by it.
    # The exact read time where recorded: horizon_start is floored to the minute, and a
    # change earlier in that minute, already read, made every such plan stale.
    read_at = schedule.data_read_at or schedule.horizon_start or schedule.created_at
    if changed is not None and changed > read_at:
        return True
    return schedule.edits.filter(undone_at__isnull=True).exists()
