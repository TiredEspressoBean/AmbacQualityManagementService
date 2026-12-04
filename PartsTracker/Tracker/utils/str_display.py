"""Pieces for a model's ``__str__``: what a person reads where the record is named
(audit history, pickers, admin), so an enum shows its label and a time shows as a
time ("Production", "Dec 2, 2026, 3:18 PM"), not PRODUCTION or a raw ISO stamp."""
from datetime import date, datetime


def label(obj, field: str) -> str:
    """A choice field's label; the raw value for a field without choices."""
    getter = getattr(obj, f"get_{field}_display", None)
    value = getter() if callable(getter) else getattr(obj, field, None)
    return "" if value is None else str(value)


def when(value) -> str:
    """A date or a datetime, the app's way; a datetime on the server's clock."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        from django.utils import timezone
        local = timezone.localtime(value) if timezone.is_aware(value) else value
        return f"{local:%b} {local.day}, {local.year}, {local.hour % 12 or 12}:{local:%M} {local:%p}"
    if isinstance(value, date):
        return f"{value:%b} {value.day}, {value.year}"
    return str(value)
