"""Tenant-wide status for the background solve / dispatch.

The task id used to live only in the requesting browser tab, so a running solve was
invisible to everyone else — a second planner saw a board that wasn't changing and no
reason why. Recording it against the tenant lets every client poll the same answer.

Two things make the estimate honest rather than decorative:

* **CP-SAT runs to a wall-clock cap.** `solver_time_limit_seconds` bounds the solve, so
  the finish time is known, not guessed. It can end early by proving optimality, which
  is why the UI should say "at most", never "exactly".

* **A run can die.** If the worker is down the task sits in the queue indefinitely — that
  happened in development: a solve was queued, the worker was killed, and the task only
  executed hours later when a worker came back. A naive in-flight flag would have shown
  every client "solving…" for those hours, and a permanently-spinning indicator is worse
  than none because people stop believing it. Hence `_is_stale`.
"""
from __future__ import annotations

from datetime import timedelta

# The time a run may take beyond the solve's own cap: loading the shop, writing back,
# CP-SAT overrunning slightly (a 120s limit measured 122.3s — it checks the clock between
# search nodes). The one margin: Celery's limits (tasks.solve_task_options) and the
# "this run died" judgement read it — a shorter grace here read a live run as dead, and
# auto-resolve queued a second one.
TASK_MARGIN_SECONDS = 600
# Celery's hard limit is the soft one plus 60s; past that the run is gone.
_GRACE_SECONDS = TASK_MARGIN_SECONDS + 60


def _limit_seconds(config) -> int:
    """The in-flight run's own limit, recorded when it started — not today's setting: a
    planner lengthening the limit mid-run made a short run read alive for hours, and
    shortening it read a long one dead."""
    own = getattr(config, 'active_run_limit_seconds', None)
    return int(own or getattr(config, 'solver_time_limit_seconds', 180) or 180)


def _is_stale(config, now) -> bool:
    """Past its cap plus grace with nothing recorded — the worker almost certainly died."""
    started = getattr(config, 'active_run_started_at', None)
    if started is None:
        return True
    return now > started + timedelta(seconds=_limit_seconds(config) + _GRACE_SECONDS)


def in_flight(config) -> str | None:
    """The kind of run truly in flight for the tenant ('solve', 'draft', 'dispatch'), or
    None — not merely marked: a finished run's marker stays until someone polls, and a
    dead one is past its limits (current_run clears or flags both)."""
    if config is None or not getattr(config, 'active_run_task_id', ''):
        return None
    run = current_run(config)
    return run.get('kind') if run.get('running') and not run.get('stale') else None


_RUN_WORDS = {'solve': "A solve", 'draft': "A what-if solve", 'dispatch': "A Dispatch"}


def activity_refusal(config, kinds=('solve', 'draft', 'dispatch')) -> str | None:
    """Why something can't start now: one activity at a time (user ruling 12/29). A run
    of one of `kinds` in flight refuses it — so the single run marker is never
    overwritten by another kind, and nothing a landing run replaces is lost."""
    kind = in_flight(config)
    if kind in kinds:
        return f"{_RUN_WORDS.get(kind, 'A run')} is running; wait for it to land."
    return None


def start_run(tenant, kind: str, queue):
    """Start a run of `kind` unless one is in flight: `(task, None)`, or `(None, why)`.
    The check, the queueing and the marker happen under a lock on the tenant's config
    row, so two clicks at once can't both pass the check and both start."""
    from django.db import transaction
    from Tracker.models.scheduling import OptimizationConfig
    OptimizationConfig.objects.get_or_create(tenant=tenant)
    with transaction.atomic():
        config = OptimizationConfig.objects.select_for_update().get(tenant=tenant)  # tenant-safe: explicit tenant filter
        refusal = activity_refusal(config)
        if refusal:
            return None, refusal
        task = queue()
        mark_started(config, task.id, kind)
    return task, None


def mark_started(config, task_id: str, kind: str) -> None:
    """Record a queued run so every client can see it, not just the requester — with
    its own time limit, which judges whether it died."""
    from django.utils import timezone

    config.active_run_task_id = task_id or ''
    config.active_run_kind = kind
    config.active_run_started_at = timezone.now()
    config.active_run_limit_seconds = int(getattr(config, 'solver_time_limit_seconds', 180) or 180)
    config.save(update_fields=['active_run_task_id', 'active_run_kind', 'active_run_limit_seconds',
                               'active_run_started_at'])


def mark_finished(config, *, task_id: str | None = None) -> None:
    """Clear the in-flight marker. Safe to call when nothing is recorded.

    `task_id`: clear it only if it is still that run's — in the database, not the
    in-memory row: a poll read the row, a new run was marked, and the poll then cleared
    the new run's marker."""
    if task_id is not None:
        from Tracker.models.scheduling import OptimizationConfig
        OptimizationConfig.all_tenants.filter(  # tenant-safe: the caller's own config row
            pk=config.pk, active_run_task_id=task_id,
        ).update(active_run_task_id='', active_run_kind='', active_run_started_at=None)
        return
    if not config.active_run_task_id and config.active_run_started_at is None:
        return
    config.active_run_task_id = ''
    config.active_run_kind = ''
    config.active_run_started_at = None
    config.save(update_fields=['active_run_task_id', 'active_run_kind',
                               'active_run_started_at'])


def current_run(config) -> dict:
    """What this tenant has in flight, for any client that asks.

    Returns `{running, kind, task_id, state, seconds_elapsed, seconds_remaining,
    limit_seconds, stale}`. `state` distinguishes QUEUED from STARTED where the result
    backend knows — "queued four minutes ago and never started" is the signature of a
    worker that isn't running, and is worth saying out loud rather than showing a
    spinner that never resolves.
    """
    from celery.result import AsyncResult
    from django.utils import timezone

    task_id = getattr(config, 'active_run_task_id', '') or ''
    if not task_id:
        return {'running': False}

    now = timezone.now()
    started = config.active_run_started_at
    limit = _limit_seconds(config)
    elapsed = int((now - started).total_seconds()) if started else 0

    res = AsyncResult(task_id)
    if res.ready():
        # Finished while nobody was polling — clear it so the next reader sees the truth.
        mark_finished(config, task_id=task_id)   # only if still this run's (in the DB)
        return {'running': False, 'last_state': res.state}

    if _is_stale(config, now):
        # Don't clear it: the task may still be sitting in the queue and could yet run.
        # Say it's stale and let a human decide, rather than silently forgetting a job
        # that might still fire.
        return {
            'running': False, 'stale': True, 'kind': config.active_run_kind,
            'task_id': task_id, 'seconds_elapsed': elapsed, 'limit_seconds': limit,
            'state': res.state,
        }

    return {
        'running': True,
        'stale': False,
        'kind': config.active_run_kind,
        'task_id': task_id,
        'state': res.state,          # PENDING = queued, STARTED = a worker has it
        'seconds_elapsed': elapsed,
        # "At most": the cap is a ceiling, and proving optimality ends it sooner.
        'seconds_remaining': max(0, limit - elapsed),
        'limit_seconds': limit,
    }
