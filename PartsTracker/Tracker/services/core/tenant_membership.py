"""Per-tenant membership: the source of truth for tenant access.

See ``Tracker.models.TenantMembership`` for the model rationale. This module
centralizes the access check (previously duplicated and divergent between
``TenantMiddleware`` and the DRF auth classes) and the membership lifecycle
(ensure / suspend / reactivate), plus a backfill used by the data migration.
"""
from __future__ import annotations

from django.utils import timezone


def user_is_tenant_member(user, tenant) -> bool:
    """Return True if *user* may access *tenant*.

    - Superusers / SaaS-vendor staff: always (cross-tenant support access).
    - Otherwise: an ACTIVE ``TenantMembership`` must exist.

    Self-heals: if no membership row exists yet but the user qualifies under
    the legacy derivation (home tenant, or a ``UserRole`` in the tenant), an
    ACTIVE membership is created lazily so access is preserved during and after
    rollout. A SUSPENDED row is authoritative — access is denied even for the
    user's home tenant (that is the whole point of per-tenant suspension).
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    if user.is_superuser or user.is_staff:
        return True
    if tenant is None:
        return False

    from Tracker.models import TenantMembership

    membership = TenantMembership.objects.filter(user=user, tenant=tenant).first()
    if membership is not None:
        return membership.status == TenantMembership.Status.ACTIVE

    # No row yet — fall back to the legacy derivation and heal forward.
    if _legacy_has_access(user, tenant):
        ensure_membership(
            user, tenant, is_home=(getattr(user, 'tenant_id', None) == tenant.id)
        )
        return True
    return False


def _legacy_has_access(user, tenant) -> bool:
    from Tracker.models import UserRole

    if getattr(user, 'tenant_id', None) == tenant.id:
        return True
    return UserRole.objects.filter(user=user, group__tenant=tenant).exists()


def ensure_membership(user, tenant, *, is_home: bool = False):
    """Idempotently ensure an ACTIVE membership exists for (user, tenant).

    Does NOT reactivate a SUSPENDED row — suspension is sticky until an admin
    explicitly reactivates. Only promotes ``is_home`` when asserted.
    """
    from Tracker.models import TenantMembership

    membership, created = TenantMembership.objects.get_or_create(
        user=user, tenant=tenant,
        defaults={'status': TenantMembership.Status.ACTIVE, 'is_home': is_home},
    )
    if not created and is_home and not membership.is_home:
        membership.is_home = True
        membership.save(update_fields=['is_home', 'updated_at'])
    return membership


def suspend_membership(user, tenant, *, by=None):
    """Suspend *user*'s access to *tenant* (tenant-scoped; account stays active).

    Creates a SUSPENDED row if none exists, so the suspension is durable even
    for a user who previously had only legacy-derived (home/role) access.
    """
    from Tracker.models import TenantMembership

    membership, _ = TenantMembership.objects.get_or_create(
        user=user, tenant=tenant,
        defaults={'is_home': (getattr(user, 'tenant_id', None) == tenant.id)},
    )
    membership.status = TenantMembership.Status.SUSPENDED
    membership.suspended_at = timezone.now()
    membership.suspended_by = by
    membership.save(update_fields=['status', 'suspended_at', 'suspended_by', 'updated_at'])
    _clear_perm_cache(user, tenant)
    return membership


def reactivate_membership(user, tenant):
    """Restore *user*'s access to *tenant*."""
    from Tracker.models import TenantMembership

    membership, _ = TenantMembership.objects.get_or_create(
        user=user, tenant=tenant,
        defaults={'is_home': (getattr(user, 'tenant_id', None) == tenant.id)},
    )
    membership.status = TenantMembership.Status.ACTIVE
    membership.suspended_at = None
    membership.suspended_by = None
    membership.save(update_fields=['status', 'suspended_at', 'suspended_by', 'updated_at'])
    _clear_perm_cache(user, tenant)
    return membership


def membership_status(user, tenant) -> str:
    """'ACTIVE' / 'SUSPENDED' from *user*'s membership row in *tenant*, or 'NONE'."""
    from Tracker.models import TenantMembership
    row = (TenantMembership.objects.filter(user=user, tenant=tenant)  # tenant-safe: explicit tenant filter
           .values_list('status', flat=True).first())
    return row or 'NONE'


def member_user_ids(tenant):
    """User ids with a membership (any status) in *tenant* — for list scoping.

    Returns all members, suspended included, so a tenant admin can still see and
    reactivate a suspended user.
    """
    from Tracker.models import TenantMembership

    return TenantMembership.objects.filter(tenant=tenant).values_list('user_id', flat=True)


# Role management inside a tenant is gated softly, by permissions, never by a group's name
# or by a group having to exist (user ruling 12/28): preset groups stay renamable and
# deletable, and nothing here can lock a tenant out.

def _codenames(group) -> set:
    return set(group.permissions.values_list('codename', flat=True))


def _missing(actor, perms: set, tenant) -> set:
    if actor.is_superuser:
        return set()
    return perms - actor.get_tenant_permissions(tenant)


def group_grant_refusal(actor, group) -> str | None:
    """Why `actor` may not add someone to, or take someone out of, `group`, or None: a
    role's members are changed only by someone holding every permission it carries."""
    if _missing(actor, _codenames(group), group.tenant):
        return f"You can only change who has {group.name} if you hold all its permissions yourself."
    return None


def permission_grant_refusal(actor, codenames, tenant) -> str | None:
    """Why `actor` may not put `codenames` on (or take them off) a group, or None: only
    permissions they hold themselves."""
    missing = _missing(actor, set(codenames), tenant)
    if missing:
        return ("You can only give a role permissions you hold yourself (not: "
                + ", ".join(sorted(missing)[:5]) + ("…" if len(missing) > 5 else "") + ").")
    return None


def member_change_refusal(actor, target, tenant) -> str | None:
    """Why `actor` may not suspend, reactivate, remove or change the roles of `target` in
    `tenant`, or None: only someone holding every permission the target holds there."""
    if tenant is None or not _missing(actor, target.get_tenant_permissions(tenant), tenant):
        return None
    return "You can only change the access of someone whose permissions you hold yourself."


# The lockout guard (user ruling 12/28) — the only protective rule: User Management and
# group management never leave a tenant with no one able to manage users. System paths
# (demo regenerate, reset) don't read it.
USER_MANAGER_PERMS = frozenset({'change_tenantgroup', 'add_user'})
LOCKOUT = "This would leave no one able to manage users here."


def user_managers(tenant, *, without_users=(), without_roles=(), without_groups=(),
                  without_perms=()) -> set:
    """Ids of active members who would hold USER_MANAGER_PERMS after a change: `without_*`
    takes out users, (user_id, group_id) role rows, whole groups, or (group_id, codename)
    permissions."""
    from Tracker.models import UserRole
    active = active_member_q(tenant, 'user__')
    held: dict = {}
    # Switched-on internal accounts only: a switched-off or portal account can't manage.
    rows = (UserRole.objects.filter(active, group__tenant=tenant,  # tenant-safe: explicit tenant filter
                                    group__permissions__codename__in=USER_MANAGER_PERMS,
                                    user__is_active=True)
            .exclude(user__user_type='PORTAL')
            .values_list('user_id', 'group_id', 'group__permissions__codename'))
    gone_roles, gone_perms = set(without_roles), set(without_perms)
    for user_id, group_id, codename in rows:
        if (user_id in without_users or (user_id, group_id) in gone_roles
                or group_id in without_groups or (group_id, codename) in gone_perms):
            continue
        held.setdefault(user_id, set()).add(codename)
    return {u for u, perms in held.items() if perms >= USER_MANAGER_PERMS}


def lockout_refusal(tenant, **without) -> str | None:
    """LOCKOUT when the change would leave no user manager, else None. A tenant that has
    none already isn't blocked from changing (nothing to protect)."""
    if tenant is None or not user_managers(tenant):
        return None
    return None if user_managers(tenant, **without) else LOCKOUT


def tenant_user_q(tenant, path: str = ''):
    """A Q selecting users who belong to *tenant* — a membership (any status), or the
    home tenant for an account not yet signed in (its membership row heals on first
    access). `path`: the lookup to the user from the queried model ('user__' for an
    invitation). The one rule the invitation list and links read (security hotfix
    12/17: they read every tenant's users)."""
    from django.db.models import Q
    if tenant is None:
        return Q(pk__in=[])
    return Q(**{f'{path}id__in': member_user_ids(tenant)}) | Q(**{f'{path}tenant': tenant})


def is_tenant_user(user, tenant) -> bool:
    from Tracker.models import User
    return User.objects.filter(tenant_user_q(tenant), pk=user.pk).exists()


def active_member_q(tenant, path: str = ''):
    """A Q selecting users who belong to *tenant* and are not suspended here — a member
    (tenant_user_q: a membership, or the home tenant before the row heals) whose row
    here isn't SUSPENDED. The one rule for picking a person to act in this tenant: a
    removed user keeps their roles and stays is_active, so only the suspension marks
    them as gone."""
    from django.db.models import Q
    from Tracker.models import TenantMembership
    if tenant is None:
        return Q(pk__in=[])
    tenant_id = getattr(tenant, 'pk', tenant)
    suspended = TenantMembership.objects.filter(  # tenant-safe: explicit tenant filter
        tenant_id=tenant_id, status=TenantMembership.Status.SUSPENDED).values('user_id')
    return tenant_user_q(tenant_id, path) & ~Q(**{f'{path}id__in': suspended})


def active_staff(tenant):
    """The tenant's working staff: active internal members, not suspended here, and not
    an outside contact (`contact_role` set) — who an "all staff" requirement or
    recipient means, and who may be handed work. Members by membership, not only by home
    tenant. A queryset of Users."""
    from Tracker.models import User

    return (User.objects.filter(active_member_q(tenant), user_type='INTERNAL', is_active=True,  # tenant-safe: membership filter
                                contact_role='')
            .distinct())


def is_active_staff(user, tenant) -> bool:
    """`user` is in active_staff(tenant)."""
    return user is not None and active_staff(tenant).filter(pk=user.pk).exists()


def active_role_members(tenant, role_name):
    """The working staff (active_staff) in the `role_name` group of `tenant` — who a
    template's role makes an approver. Suspended members and inactive users became
    required approvers, so every request stalled after staff turnover (approvals hunt
    2026-12-09, A1). A queryset of Users."""
    tenant_id = getattr(tenant, 'pk', tenant)
    return (active_staff(tenant_id)
            .filter(user_roles__group__name=role_name, user_roles__group__tenant_id=tenant_id)
            .distinct())


def _clear_perm_cache(user, tenant):
    try:
        from Tracker.services.core.user import clear_user_permission_cache
        clear_user_permission_cache(user, tenant)
    except Exception:  # cache clearing is best-effort, never block the write
        pass


def backfill_memberships(User=None, UserRole=None, TenantMembership=None) -> int:
    """Create membership rows from the legacy derivation (home FK + UserRoles).

    Idempotent. Used by the data migration (which passes historical model
    classes) and by tests/manual runs (which use the real models). Returns the
    number of rows created.
    """
    if User is None:
        from django.contrib.auth import get_user_model
        User = get_user_model()
    if UserRole is None or TenantMembership is None:
        from Tracker.models import UserRole as _UR, TenantMembership as _TM
        UserRole = UserRole or _UR
        TenantMembership = TenantMembership or _TM

    created = 0
    # Home memberships (one per user with a home tenant).
    for user_id, tenant_id in (
        User.objects.exclude(tenant__isnull=True).values_list('id', 'tenant_id')
    ):
        _, was_created = TenantMembership.objects.get_or_create(
            user_id=user_id, tenant_id=tenant_id,
            defaults={'status': 'ACTIVE', 'is_home': True},
        )
        created += int(was_created)

    # Role-derived memberships (consultants / cross-tenant members).
    for user_id, tenant_id in (
        UserRole.objects.values_list('user_id', 'group__tenant_id').distinct()
    ):
        if tenant_id is None:
            continue
        _, was_created = TenantMembership.objects.get_or_create(
            user_id=user_id, tenant_id=tenant_id,
            defaults={'status': 'ACTIVE'},
        )
        created += int(was_created)

    return created
