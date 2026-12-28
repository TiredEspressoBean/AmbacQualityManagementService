"""Who may read a queued task's status: the user who started it, in the tenant they
started it in. A Celery result is readable by id, and an id is not a capability — the
one rule every status endpoint reads (CSV import, master workbook, users sheet, demo
regenerate)."""
from __future__ import annotations

OWNER_TTL = 60 * 60 * 24


def _key(task_id) -> str:
    return f"task-owner:{task_id}"


def _owner(tenant, user) -> str:
    return f"{getattr(tenant, 'id', tenant)}:{getattr(user, 'id', user)}"


def record_task_owner(task_id, *, tenant, user) -> None:
    from django.core.cache import cache
    cache.set(_key(task_id), _owner(tenant, user), OWNER_TTL)


def is_task_owner(task_id, *, tenant, user) -> bool:
    from django.core.cache import cache
    return cache.get(_key(task_id)) == _owner(tenant, user)
