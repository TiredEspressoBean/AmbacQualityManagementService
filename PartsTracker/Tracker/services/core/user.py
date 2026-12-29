"""
User aggregate services.

State transitions and group-membership mutations for the User model.

Pure accessors (display_name, has_group, get_tenant_groups, etc.) and
private helpers (_resolve_tenant) stay on the model.
"""
from __future__ import annotations

from django.core.cache import cache


EMAIL_TAKEN = ("This email already has an account; ask an administrator to add them to "
               "this organisation.")


EMAIL_MAX = 150   # the username's length: the username IS the email (User.save)
EMAIL_TOO_LONG = f"An email address may be at most {EMAIL_MAX} characters — it is also the sign-in name."


def email_refusal(email, *, exclude=None) -> str | None:
    """Why `email` can't be an account's email, or None: longer than a username may be
    (the username is the email — a longer one failed the save with a database error), or
    already another account's (email_taken). The rule every account-creating or
    email-changing path reads."""
    if len((email or '').strip()) > EMAIL_MAX:
        return EMAIL_TOO_LONG
    if email_taken(email, exclude=exclude):
        return EMAIL_TAKEN
    return None


def email_taken(email, *, exclude=None) -> bool:
    """One account per email, platform-wide (as an email or a username): the rule every
    path that makes an account, or changes its email, reads."""
    from django.contrib.auth import get_user_model
    from django.db.models import Q
    email = (email or '').strip()
    if not email:
        return False
    qs = get_user_model().objects.filter(Q(email__iexact=email) | Q(username__iexact=email))  # tenant-safe: platform-wide uniqueness, existence only
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.exists()


def password_problems(password, user=None) -> list:
    """What AUTH_PASSWORD_VALIDATORS say is wrong with `password`, or [] — the one check
    every path that sets a password reads (sign-up, tenant create, invitation accept;
    the reset confirm's SetPasswordForm runs the same validators)."""
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    try:
        validate_password(password, user=user)
    except ValidationError as e:
        return list(e.messages)
    return []


def is_portal_user(user) -> bool:
    """A customer's person (a PORTAL account), who sees only their own company's people —
    by the account type, never by a group's name (groups are renamable)."""
    return getattr(user, 'user_type', None) == 'PORTAL'


def company_refusal(user, company, *, home_tenant_id=None) -> str | None:
    """Why `company` can't be `user`'s parent company, or None: it must belong to the
    person's HOME organisation (User.save's rule — a company of another tenant made
    every later save of the account fail, sign-in included). `home_tenant_id` for an
    account not created yet."""
    if company is None:
        return None
    home = home_tenant_id if user is None else user.tenant_id
    if home is not None and company.tenant_id != home:
        return ("That company belongs to another organisation than this person's home one; "
                "their company is set by their own organisation.")
    return None


def deactivate_user(user) -> None:
    """Switch the account off everywhere, and cancel its pending invitations — an
    invitation activates the account it sets up, so a live one would turn it back on."""
    from Tracker.services.core.sign_in import cancel_pending_invitations
    user.is_active = False
    user.save()
    cancel_pending_invitations(user)


def reactivate_user(user) -> None:
    """Set user.is_active = True and persist."""
    user.is_active = True
    user.save()


def clear_user_permission_cache(user, tenant=None) -> None:
    """Delete the cached permission set for this user in the given tenant.

    Call after any role or group-permission change.
    """
    tenant = tenant or user.tenant
    if tenant:
        cache.delete(f'user_{user.id}_tenant_{tenant.id}_perms')


def preset_group(tenant, key):
    """`tenant`'s built-in group for preset `key` (presets.GROUP_PRESETS), by its
    preset_key — never by name, which an admin may change or give to another group.
    TenantGroup.DoesNotExist when the tenant has none (deleted)."""
    from Tracker.models import TenantGroup
    return TenantGroup.objects.get(tenant=tenant, preset_key=key)  # tenant-safe: explicit tenant filter


def preset_groups_named(tenant, preset_names):
    """`tenant`'s built-in groups for the presets CALLED `preset_names` in presets.py
    (what starter data names), found by preset_key: a renamed built-in still counts, a
    custom group given the name doesn't. A queryset."""
    from Tracker.models import TenantGroup
    from Tracker.presets import GROUP_PRESETS
    keys = [k for k, p in GROUP_PRESETS.items() if p['name'] in set(preset_names)]
    return TenantGroup.objects.filter(tenant=tenant, preset_key__in=keys)  # tenant-safe: explicit tenant filter


def add_user_to_tenant_group(user, group_or_name, tenant=None, granted_by=None):
    """Add *user* to a TenantGroup within *tenant*.

    Args:
        user: User instance.
        group_or_name: TenantGroup instance or group name string.
        tenant: Tenant instance. Defaults to user's resolved tenant.
        granted_by: User who granted the membership (for audit trail).

    Returns:
        UserRole instance (created or existing).

    Raises:
        ValueError: If tenant cannot be resolved.
        TenantGroup.DoesNotExist: If group_name does not exist in tenant.
    """
    from Tracker.models import TenantGroup, UserRole

    tenant = user._resolve_tenant(tenant)
    if not tenant:
        raise ValueError("Tenant must be specified for group membership")

    if isinstance(group_or_name, str):
        group = TenantGroup.objects.get(name=group_or_name, tenant=tenant)
    else:
        group = group_or_name

    role, _ = UserRole.objects.get_or_create(
        user=user,
        group=group,
        defaults={'granted_by': granted_by},
    )
    if hasattr(user, '_cached_tenant_group_names'):
        delattr(user, '_cached_tenant_group_names')
    clear_user_permission_cache(user, tenant)
    return role


def remove_user_from_tenant_group(user, group_or_name, tenant=None) -> int:
    """Remove *user* from a TenantGroup within *tenant*.

    Args:
        user: User instance.
        group_or_name: TenantGroup instance or group name string.
        tenant: Tenant instance. Defaults to user's resolved tenant.

    Returns:
        Number of role assignments deleted (0 or 1).
    """
    from Tracker.models import UserRole

    tenant = user._resolve_tenant(tenant)
    if not tenant:
        return 0

    if isinstance(group_or_name, str):
        filter_kwargs = {'user': user, 'group__name': group_or_name, 'group__tenant': tenant}
    else:
        filter_kwargs = {'user': user, 'group': group_or_name}

    deleted_count, _ = UserRole.objects.filter(**filter_kwargs).delete()
    if hasattr(user, '_cached_tenant_group_names'):
        delattr(user, '_cached_tenant_group_names')
    clear_user_permission_cache(user, tenant)
    return deleted_count


def grant_group_to_user(user, group_name, tenant=None, granted_by=None):
    """Add *user* to a TenantGroup, creating the group if it does not exist.

    Preferred over add_user_to_tenant_group when callers use group name
    constants (Groups.PRODUCTION_OPERATOR, etc.) and auto-creation is
    acceptable.

    Args:
        user: User instance.
        group_name: Group name string.
        tenant: Tenant instance. Defaults to user's resolved tenant.
        granted_by: User who granted the membership (for audit trail).

    Returns:
        Tuple of (UserRole, created_boolean).

    Raises:
        ValueError: If tenant cannot be resolved.
    """
    from Tracker.models import TenantGroup, UserRole

    tenant = user._resolve_tenant(tenant)
    if not tenant:
        raise ValueError("Tenant must be specified for group membership")

    group, _ = TenantGroup.objects.get_or_create(
        name=group_name,
        tenant=tenant,
        defaults={'description': f'Auto-created group: {group_name}', 'is_custom': True},
    )

    role, created = UserRole.objects.get_or_create(
        user=user,
        group=group,
        defaults={'granted_by': granted_by},
    )
    if hasattr(user, '_cached_tenant_group_names'):
        delattr(user, '_cached_tenant_group_names')
    clear_user_permission_cache(user, tenant)
    return role, created


def revoke_group_from_user(user, group_name, tenant=None) -> int:
    """Remove *user* from *group_name* in *tenant*.

    Thin alias for remove_user_from_tenant_group with consistent naming.

    Returns:
        Number of memberships deleted (0 or 1).
    """
    return remove_user_from_tenant_group(user, group_name, tenant)
