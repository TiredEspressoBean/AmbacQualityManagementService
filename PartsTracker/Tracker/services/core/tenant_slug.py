"""Tenant slug validation shared by the signup/admin serializers and the
subdomain resolver in ``TenantMiddleware``.

In SaaS mode a tenant slug becomes a live subdomain under
``TENANT_BASE_DOMAIN`` (e.g. ``acme`` -> ``acme.uqmes.com``), so a slug must be
a valid DNS label AND must not collide with reserved infrastructure
subdomains. Both rules live here so the middleware and the serializers can't
drift apart (previously the middleware hardcoded ``['www', 'api']`` while the
serializers enforced neither).
"""
from __future__ import annotations

import re

from django.conf import settings

# RFC-1035 DNS label: lowercase alphanumerics + hyphens, 1-63 chars, no
# leading/trailing hyphen. Underscores are intentionally rejected — they're
# invalid in hostnames even though Django's SlugField permits them.
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def reserved_slugs() -> set[str]:
    """The set of slugs that may not be used as a tenant slug. Sourced from
    ``settings.RESERVED_TENANT_SLUGS`` so it's tunable per deployment."""
    return {s.lower() for s in getattr(settings, "RESERVED_TENANT_SLUGS", [])}


def is_reserved_slug(slug: str | None) -> bool:
    return (slug or "").lower() in reserved_slugs()


def validate_tenant_slug(value: str | None) -> str:
    """Return the normalized (lower-cased) slug, or raise ``ValueError`` with a
    user-facing message. For slugs that will become subdomains."""
    slug = (value or "").strip().lower()
    if not _DNS_LABEL.match(slug):
        raise ValueError(
            "Organization URL must be a valid subdomain: lowercase letters, "
            "digits, and hyphens only (no underscores), 1-63 characters, and "
            "may not start or end with a hyphen."
        )
    if slug in reserved_slugs():
        raise ValueError(
            f"'{slug}' is reserved and cannot be used as an organization URL."
        )
    return slug


# Slugs no self-service organisation may take, though they aren't reserved subdomains:
# "demo" is the demo tenant's — regenerated and wiped by slug — and an install without
# one would hand it to whoever signed up as "Demo".
SELF_SERVICE_FORBIDDEN = frozenset({"demo"})


def self_service_slug_refusal(slug: str) -> str | None:
    if (slug or "").lower() in SELF_SERVICE_FORBIDDEN:
        return f"'{slug}' can't be used as an organization URL."
    return None


def unique_tenant_slug(name: str) -> str:
    """A free slug made from an organisation's name that passes validate_tenant_slug:
    underscores become hyphens, it fits a DNS label with room for a suffix, an empty or
    reserved one falls back, and a taken one is suffixed."""
    from django.utils.text import slugify
    from Tracker.models import Tenant
    base = slugify(name or "").replace("_", "-").strip("-")[:50].strip("-") or "org"
    slug, counter = base, 1
    while True:
        try:
            validate_tenant_slug(slug)
            if not self_service_slug_refusal(slug) and not Tenant.objects.filter(slug=slug).exists():
                return slug
        except ValueError:
            pass
        slug = f"{base}-{counter}"
        counter += 1


def create_self_service_tenant(name: str, slug: str | None = None):
    """The one path a self-service organisation is created by — the signup form and a
    first Microsoft sign-in alike. `slug` is an already validated, free one, or None to
    make one from the name."""
    from Tracker.models import Tenant
    name = (name or "").strip()[:100] or "My organisation"
    return Tenant.objects.create(
        name=name, slug=slug or unique_tenant_slug(name),
        tier=Tenant.Tier.STARTER, status=Tenant.Status.ACTIVE, is_active=True)
