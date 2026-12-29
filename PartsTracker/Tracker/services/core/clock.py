"""The plant's clock: what "today" and "now" mean for a tenant.

A shop works on the clock on its wall. `Tenant.default_timezone` (organization
settings) is that clock. `timezone.now().date()` is the UTC day and `date.today()` is
the server's, and both disagree with the plant's every evening in a zone behind UTC —
so a lot received at 8 pm in a UTC-5 plant was dated tomorrow, a certificate expiring
"today" read as expired a few hours early, and a CAPA due today went overdue at 7 pm.

Use these instead, for any date a person reads or a rule compares:

    from Tracker.services.core.clock import tenant_today, tenant_now
    received_date = tenant_today(lot.tenant)
    if cert.expiry_date < tenant_today(cert.tenant): ...

`tenant` may be a Tenant, a tenant id, or None (the current request / task tenant from
the tenant ContextVar). With no tenant at all it falls back to the server's current
timezone — the old behaviour — rather than raising.

Timestamps (`created_at`, `approved_at`, …) stay aware datetimes in UTC; only the DAY a
person means is resolved on the plant's clock.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from django.utils import timezone


def plant_tz(tenant=None):
    """The tenant's timezone (`Tenant.default_timezone`), or the server's if none."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    tenant = _resolve(tenant)
    name = getattr(tenant, 'default_timezone', None)
    if not name:
        return timezone.get_current_timezone()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.get_current_timezone()


def tenant_now(tenant=None) -> datetime:
    """Now, as an aware datetime on the plant's clock."""
    return timezone.now().astimezone(plant_tz(tenant))


def tenant_today(tenant=None) -> date:
    """Today, on the plant's clock."""
    return tenant_now(tenant).date()


def plant_datetime(moment, tenant=None, tz=None):
    """An instant on the plant's clock, for printing: `strftime` and f-string formats on
    a stored datetime print UTC's wall clock. None stays None."""
    if moment is None:
        return None
    return moment.astimezone(tz or plant_tz(tenant))


def plant_date(moment, tenant=None, tz=None):
    """The plant's date of an instant (a stored, aware datetime), or None. `.date()` on
    one is UTC's: an evening in New York is already tomorrow. Pass `tz` (`plant_tz`)
    when calling it per row."""
    if moment is None:
        return None
    return moment.astimezone(tz or plant_tz(tenant)).date()


def plant_year(tenant=None) -> int:
    """This year, on the plant's clock — what a record number's year prefix reads. UTC's
    year turns at 19:00 on Dec 31 in New York, and numbers took next year's prefix
    (batch 61, 6)."""
    return tenant_today(tenant).year


def plant_at(day, t, tenant=None, tz=None) -> datetime:
    """The instant of wall-clock time `t` on the plant's `day`, aware. The zone is
    attached rather than applied with `make_aware`, so zoneinfo resolves the offset for
    that wall time: a 06:00 shift stays 06:00 across a DST change."""
    return datetime.combine(day, t).replace(tzinfo=tz or plant_tz(tenant))


def plant_midnight(day, tenant=None, tz=None) -> datetime:
    """The instant the plant's `day` begins: midnight on its wall clock, aware. The one
    home for `make_aware(datetime.combine(day, time.min), plant_tz(...))` and its local
    copies (batch 61) — combined in the server zone, a New York midnight was 19:00 the
    evening before. `day` may be a date, or an aware datetime (its PLANT day is taken)."""
    from datetime import time
    zone = tz or plant_tz(tenant)
    if isinstance(day, datetime):
        day = day.astimezone(zone).date() if day.tzinfo else day.date()
    return plant_at(day, time.min, tz=zone)


def last_plant_days(days: int, tenant=None, tz=None):
    """The last `days` plant days, today included: (first day, today, the first day's
    midnight, tomorrow's midnight). The one window every "last N days" figure reads —
    `now - N days` covered part of an extra day and `today - N` a whole one, so two
    panels labelled "N days" gave two totals."""
    zone = tz or plant_tz(tenant)
    today = timezone.now().astimezone(zone).date()
    first = today - timedelta(days=max(days, 1) - 1)
    return first, today, plant_midnight(first, tz=zone), plant_midnight(today + timedelta(days=1), tz=zone)


def _resolve(tenant):
    """A Tenant from a Tenant, an id, or the current tenant ContextVar."""
    if tenant is not None and hasattr(tenant, 'default_timezone'):
        return tenant
    tenant_id = tenant
    if tenant_id is None:
        from Tracker.utils.tenant_context import get_current_tenant_id
        tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return None
    from Tracker.models import Tenant
    return Tenant.objects.filter(pk=tenant_id).only('id', 'default_timezone').first()
