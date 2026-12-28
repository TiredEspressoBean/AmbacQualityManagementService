"""The keys of `Tenant.settings` an organisation's admin may write, and their shapes.

`Tenant.settings` also holds system state (`seeded_presets`, the demo's
`last_reset_at`) and platform-set values (`features`, `limits`). Those are never taken
from the settings PATCH: a wrong-typed `seeded_presets` stopped group seeding — which
runs before the web service starts — for every tenant. Unknown keys are dropped, not
refused: the branding page sends the whole bag back with its change.

Each editable key is checked for the shape its reader needs, so a bad value is a 400
at the write rather than a failure at every later read (a non-text sign-in notice
broke sign-in).
"""
from __future__ import annotations

from rest_framework.exceptions import ValidationError


def _tolerance(value):
    if value in (None, ""):
        return None
    from Tracker.services.csv_utils import parse_finite_decimal
    try:
        number = parse_finite_decimal(value, "Over-receipt tolerance")
    except ValueError as exc:
        raise ValidationError({"settings": {"over_receipt_tolerance_pct": str(exc)}})
    if number < 0:
        raise ValidationError({"settings": {"over_receipt_tolerance_pct": "Can't be negative."}})
    return float(number)


def _text(key, limit):
    def check(value):
        if value is None:
            return ""
        if not isinstance(value, str) or len(value) > limit:
            raise ValidationError({"settings": {key: f"Text of at most {limit} characters."}})
        return value
    return check


def _flag(key):
    def check(value):
        if not isinstance(value, bool):
            raise ValidationError({"settings": {key: "True or false."}})
        return value
    return check


def _scalar(v) -> bool:
    return v is None or isinstance(v, (str, bool, int, float))


def _cycle_count(value):
    """{interval_days: {A,B,C}, tolerance_pct: {A,B,C}, tolerance_units} — count_policy
    falls back per value it can't read, so only the containers are checked here."""
    if not isinstance(value, dict) or any(
            k in value and not (isinstance(value[k], dict) and all(_scalar(v) for v in value[k].values()))
            for k in ("interval_days", "tolerance_pct")) \
            or not _scalar(value.get("tolerance_units")):
        raise ValidationError({"settings": {"cycle_count": "Intervals and tolerances per class A, B, C."}})
    return value


def _branding(value):
    if not isinstance(value, dict) or not all(isinstance(k, str) and _scalar(v) for k, v in value.items()):
        raise ValidationError({"settings": {"branding": "An object of colours, theme and tagline."}})
    return value


EDITABLE = {
    "over_receipt_tolerance_pct": _tolerance,
    "sign_in_notice": _text("sign_in_notice", 4000),
    "sign_in_notice_requires_ack": _flag("sign_in_notice_requires_ack"),
    "cycle_count": _cycle_count,
    "branding": _branding,
}


def editable_settings(data) -> dict:
    """The admin-editable part of a settings PATCH body, each value checked; other keys
    dropped. ValidationError (400) for a bad shape."""
    if not isinstance(data, dict):
        raise ValidationError({"settings": "Must be an object of settings."})
    return {key: EDITABLE[key](value) for key, value in data.items() if key in EDITABLE}
