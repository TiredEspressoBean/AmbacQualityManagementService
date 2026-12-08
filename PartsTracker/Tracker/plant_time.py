"""The plant's clock as Django's current timezone, for a request and for background work.

A plant works on `Tenant.default_timezone`. With UTC as the current zone, every date
read off an instant, every `|date` in a template, every DRF datetime and every
`make_aware` without a zone was UTC's — an evening in New York already tomorrow (user
ruling 2026-12-08: activate the plant's zone rather than fix each site).

- `PlantTimeMiddleware` — after TenantMiddleware (which it reads `request.tenant` from
  and does not change), for every request.
- `plant_time(tenant)` — a context manager for background work, beside
  `tenant_context()`; `PlantTimeTask` uses it for every tenant-scoped Celery task.

Stored values are unchanged: the database stays UTC, and so does anything that says so
explicitly.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from django.utils import timezone

# (tenant id, zone) of the innermost plant_time: a nested entry for the same tenant
# reuses the zone rather than looking the tenant up again.
_active: ContextVar = ContextVar('plant_time_active', default=None)


@contextmanager
def plant_time(tenant):
    """The tenant's timezone (a Tenant or an id; None leaves the zone as it is) as the
    current one while the block runs; the previous zone is restored after, on an
    exception too."""
    if tenant is None:
        yield
        return
    tenant_id = str(getattr(tenant, 'id', tenant))
    active = _active.get()
    if active is not None and active[0] == tenant_id:
        tz = active[1]
    else:
        from django.core.exceptions import ValidationError
        from Tracker.services.core.clock import plant_tz
        try:
            tz = plant_tz(tenant)
        except (ValueError, ValidationError):
            # Not a tenant id at all: the zone stays as it is. Picking a zone must never
            # be why tenant_context() fails.
            yield
            return
    previous = timezone.get_current_timezone()
    token = _active.set((tenant_id, tz))
    timezone.activate(tz)
    try:
        yield
    finally:
        timezone.activate(previous)
        _active.reset(token)


class PlantTimeMiddleware:
    """Activate the request's tenant's timezone for the rest of the request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tenant = getattr(request, 'tenant', None)
        if tenant is None:
            return self.get_response(request)
        from Tracker.services.core.clock import plant_tz
        timezone.activate(plant_tz(tenant))
        try:
            return self.get_response(request)
        finally:
            timezone.deactivate()
