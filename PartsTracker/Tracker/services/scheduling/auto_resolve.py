"""Periodic auto-resolve: re-solve tenants whose live schedule needs it.

Two things make a schedule need re-solving, and only one of them is an event:

**Drift.** The staleness signals (`Tracker/signals.py`) mark the active
`ScheduleResult` out-of-date when the world changes under it (a quality hold, new
demand, lost capacity, a material receipt, …).

**The roll.** Nothing has to happen at all. The detailed window is anchored at the
moment of the solve, so a plan solved with a 30-day horizon covers only 20 days of
future a week and a half later, and work that was beyond the window has since come
into it. Waiting for a staleness event would leave a tenant with a silently
shrinking plan and newly-eligible orders nobody scheduled — the plan doesn't go
wrong, it just runs out.

This module is the half that *acts*; the `tick_auto_resolve` beat (settings.py)
calls it. Opt-in per tenant via `OptimizationConfig.auto_resolve` (default OFF —
nothing on the floor changes without a human). `auto_resolve_min_interval_minutes`
is an anti-churn floor covering both triggers, so a burst of changes — or a roll
landing right after a stale flag — still batches into one re-solve.
"""
from __future__ import annotations

from datetime import timedelta

# Re-plan once the live schedule's remaining coverage falls to this fraction of the
# configured window. At 2/3, a 30-day horizon rolls after ~10 days: often enough that
# the far end is never guesswork nobody revisited, rarely enough that a shop with
# LIVE auto-resolve isn't re-solving every night for no reason.
_ROLL_COVERAGE_FRACTION = 2 / 3

# After a solve that found no plan, wait this many anti-churn intervals before trying
# again: the same inputs fail the same way, and each attempt is a full solve.
_FAILED_BACKOFF = 4


def due_auto_resolve_tenant_ids():
    """Tenant ids that opted into LIVE auto-resolve and are due a re-solve — because
    their live schedule went stale, or because its window has rolled — and whose last
    solve is older than their anti-churn interval.

    Runs outside request context (beat task), so reads are cross-tenant via
    `all_tenants` with explicit `tenant_id` filtering — there is no tenant
    ContextVar set. `OptimizationConfig` is one row per tenant.
    """
    from django.utils import timezone
    from Tracker.models.scheduling import (
        AutoResolveMode, OptimizationConfig, ScheduleResult,
    )

    from Tracker.services.scheduling.run_status import in_flight

    now = timezone.now()
    due = []
    for cfg in OptimizationConfig.all_tenants.filter(auto_resolve=AutoResolveMode.LIVE):  # tenant-safe: a beat task over every tenant by design
        # A solve already in flight (a long overnight one): another queued behind it
        # would only redo it. Truly in flight (run_status.in_flight): a finished run nobody
        # polled is cleared, not counted until its limit; a stale marker's worker died.
        if in_flight(cfg):
            continue
        interval = timedelta(minutes=cfg.auto_resolve_min_interval_minutes)
        # Back off after a failed attempt: a failed solve keeps the live plan, stale,
        # so without this the same failing plan was re-solved every tick.
        last = (ScheduleResult.all_tenants
                .filter(tenant_id=cfg.tenant_id, is_draft=False)
                .order_by('-created_at').values('is_active', 'created_at').first())
        if (last is not None and not last['is_active']
                and last['created_at'] > now - interval * _FAILED_BACKOFF):
            continue
        # created_at is the schedule's last solve time; wait the interval past it so
        # a stale flag that flipped seconds after the solve doesn't re-solve at once.
        cutoff = now - interval
        schedule = (
            ScheduleResult.all_tenants.in_force().filter(
                tenant_id=cfg.tenant_id, created_at__lte=cutoff,
            ).first()
        )
        if schedule is None:
            continue
        if schedule.is_stale or _window_has_rolled(schedule, cfg, now):
            due.append(cfg.tenant_id)
    return due


def _window_has_rolled(schedule, cfg, now) -> bool:
    """Has the live plan's remaining coverage shrunk past the roll threshold?

    Measured against the CONFIGURED window, not the schedule's own span: widening
    `horizon_days` should itself trigger a roll, because the plan no longer reaches
    as far as the tenant now asks it to.
    """
    configured = timedelta(days=max(1, cfg.horizon_days))
    remaining = schedule.horizon_end - now
    return remaining <= configured * _ROLL_COVERAGE_FRACTION


def run_due_auto_resolves(queue=None):
    """Queue a live re-solve for every due tenant. Returns the tenant ids queued.

    Uses the existing `run_solve_task` (takes a tenant id, re-fetches — the async
    convention). `draft=False`, so the solve supersedes the live schedule; the
    frozen zone + planner pins keep committed near-term work in place.

    `queue` is an injectable seam for tests (default: `run_solve_task.delay`) — a
    one-arg callable taking the tenant id string. It exists so tests need not
    patch the Celery task object, which corrupts eager-result state for the run.
    """
    from Tracker.models.scheduling import OptimizationConfig
    from Tracker.services.scheduling.run_status import mark_started

    if queue is None:
        # At the planner's time limit, like a solve from the board.
        from Tracker.tasks import queue_solve as queue
    ids = due_auto_resolve_tenant_ids()
    for tenant_id in ids:
        task = queue(str(tenant_id))
        # Recorded like a board solve, so every client sees it running and the next
        # tick doesn't queue another behind it.
        task_id = getattr(task, 'id', None)
        if task_id:
            cfg = OptimizationConfig.all_tenants.filter(tenant_id=tenant_id).first()
            if cfg is not None:
                mark_started(cfg, task_id, 'solve')
    return ids
