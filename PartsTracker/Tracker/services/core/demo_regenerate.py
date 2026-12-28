"""
Demo tenant regeneration — wipe + reseed back to a known state.

ONE specific tenant is supported: the one with `slug='demo'`. All entry
points refuse to operate on anything else. Two reasons:

  1. This is a hard-destructive operation. Wiping a real customer's
     tenant by accident is catastrophic.
  2. The reseed runs `seed_demo`, which encodes the *demo's* preset
     personas, orders, and parts. Running it on a real tenant would
     pollute that tenant with demo data.

Used by `TenantViewSet.regenerate_demo_data` (sync trigger) and the
matching Celery task (async path for the actual reseed).
"""
from __future__ import annotations

from typing import Any, Dict, TYPE_CHECKING

from django.core.management import call_command

if TYPE_CHECKING:
    from Tracker.models import Tenant


# The one tenant slug that may ever be regenerated. Hard-coded — *not*
# read from settings — because settings can be mis-configured per env
# but this guard must survive any config drift.
DEMO_TENANT_SLUG = "demo"


class DemoRegenerationRefused(Exception):
    """Raised when the regenerate target isn't the demo tenant."""


def regenerate_demo_data(tenant: "Tenant", *, acting_user) -> Dict[str, Any]:
    """Wipe + reseed the demo tenant.

    Args:
        tenant: must have `slug == 'demo'`. Anything else raises.
        acting_user: user who triggered the regen — recorded in the
            return summary for the audit log entry the viewset writes.

    Returns:
        dict with `{ok: True, slug, triggered_by_user_id, ...}`. Never
        returns on a non-demo tenant.

    The seed_demo management command itself owns the wipe order (it
    handles FK dependencies internally). We just kick it off here so
    the same trigger works both from `manage.py seed_demo` and from
    the API surface.
    """
    # By slug: self-service sign-up can never take "demo" (tenant_slug.
    # SELF_SERVICE_FORBIDDEN), so the slug is the demo's. (is_demo isn't set by seed_demo,
    # so it can't be the test here.)
    if tenant is None or getattr(tenant, "slug", None) != DEMO_TENANT_SLUG:
        raise DemoRegenerationRefused(
            f"regenerate_demo_data refuses non-demo tenant "
            f"(got slug={getattr(tenant, 'slug', None)!r}). "
            f"Only slug='{DEMO_TENANT_SLUG}' is supported."
        )

    # `seed_demo` defaults to clear+reseed (no --no-clear). It already
    # uses tenant_context internally, so the wipe is naturally scoped.
    call_command("seed_demo", verbosity=0)

    # Invalidate web sessions of demo-tenant users so already-open browsers
    # don't keep a stale session against freshly reseeded data, which can
    # wedge requests with a tenant/permission mismatch. Scoped to demo users —
    # other tenants' sessions are untouched. Bounced users just log in again
    # against the clean state.
    sessions_invalidated = _flush_tenant_user_sessions(tenant)

    # Media wipe: out-of-scope for this first cut. Demo media tends to
    # be a small set of seed assets that don't accumulate quickly; if
    # screenshots build up over time we'll wire S3-prefix deletion as
    # a follow-up. Flagging clearly in the return so the caller can
    # surface "media not wiped" if they want.
    return {
        "ok": True,
        "slug": tenant.slug,
        "triggered_by_user_id": getattr(acting_user, "id", None),
        "media_wiped": False,
        "sessions_invalidated": sessions_invalidated,
        "notes": "DB-only reseed; uploaded media (photos, 3D models, generated PDFs) retained.",
    }


def _flush_tenant_user_sessions(tenant: "Tenant") -> int:
    """Delete the web sessions WORKING IN ``tenant``: the session's chosen organisation
    is it, or none is chosen and the user is homed there (the middleware lands them
    there). A guest working in their own organisation keeps their session — a demo
    reseed logged them out of their real work.

    Django doesn't index sessions by user, so we scan unexpired sessions — fine at demo
    scale. Returns the count deleted.
    """
    from django.contrib.auth import get_user_model
    from django.contrib.sessions.models import Session
    from django.utils import timezone

    from Tracker.services.core.tenant_membership import tenant_user_q

    User = get_user_model()
    members = {str(uid) for uid in User.objects.filter(tenant_user_q(tenant)).values_list("id", flat=True)}
    homed = {str(uid) for uid in User.objects.filter(tenant=tenant).values_list("id", flat=True)}
    if not members:
        return 0
    demo_id = str(tenant.id)

    deleted = 0
    for session in Session.objects.filter(expire_date__gte=timezone.now()):
        data = session.get_decoded()
        uid, chosen = data.get("_auth_user_id"), data.get("active_tenant_id")
        if uid in members and (chosen == demo_id or (not chosen and uid in homed)):
            session.delete()
            deleted += 1
    return deleted
