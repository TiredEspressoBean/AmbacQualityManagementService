"""Progress of a long background job (an import, a workbook run), readable while it runs.

A job that runs inside one transaction can't report progress through Celery's result
backend: with the django-db backend the PROGRESS row is written on the job's own
connection, so it stays uncommitted until the end (and a dry run rolls it back) — the
status endpoint showed nothing until the job finished. Progress is also written to the
cache, which no transaction holds, and the status endpoints read it from there.
"""
from __future__ import annotations

PROGRESS_TTL = 3600


def _key(task_id) -> str:
    return f"task-progress:{task_id}"


def report_progress(task, meta: dict) -> None:
    """Record `meta` as `task`'s progress (a bound Celery task)."""
    from django.core.cache import cache
    task_id = getattr(getattr(task, 'request', None), 'id', None)
    if task_id:
        try:
            cache.set(_key(task_id), meta, PROGRESS_TTL)
        except Exception:  # noqa: BLE001 - progress is a courtesy; the job goes on
            pass
    try:
        task.update_state(state='PROGRESS', meta=meta)
    except Exception:  # noqa: BLE001 - no result backend (eager/tests): the cache has it
        pass


def job_status(task_id, result):
    """(status, progress) for a job whose AsyncResult is `result`: the backend's status,
    except that a job still PENDING / STARTED by the backend but with progress recorded
    is PROGRESS with it."""
    status = result.status
    progress = result.info if status == 'PROGRESS' else None
    if status in ('PENDING', 'STARTED', 'PROGRESS'):
        from django.core.cache import cache
        try:
            cached = cache.get(_key(task_id))
        except Exception:  # noqa: BLE001
            cached = None
        if cached:
            return 'PROGRESS', cached
    return status, progress
