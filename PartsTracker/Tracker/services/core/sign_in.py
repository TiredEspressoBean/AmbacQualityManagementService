"""Getting someone signed in without email: invitations and admin-issued reset links.

The rule (user ruling 2026-11-19): no sign-in path depends on email. An invitation
and a reset link are both links an administrator hands over in person; email sends
them too where it's configured. They work the same way: one behaviour to learn.

- **Lifetime.** Whoever issues a link says how many days it works for: 1 to 30,
  7 unless they say otherwise (LINK_DAYS_DEFAULT — the bulk-user page and the
  workbook's later invites use it). A reset link sent by EMAIL (nobody chose its
  lifetime) works for EMAIL_RESET_DAYS.
- **Once.** An invitation is used up when accepted; a reset link when the password
  is set (its token hashes the old password).
- **One live invitation per person.** Accepting one, or resending, cancels the rest
  (cancelled = expired now). While one is pending, sending (Copy access link) returns
  the same link; Resend makes a new one for the days chosen.
- **An invitation only sets up an account that isn't set up** (no usable password):
  never a new password on a working one. A set-up account gets a reset link.
- **A reset link** is the same link the "forgot password" email carries (allauth's uid
  and token, so the existing Reset password page takes it). Issued only by someone who
  manages users (add_user) in the person's home organisation (_reach_refusal), never for
  oneself, and only for an account that's set up. Kept as a PasswordResetLink: who, for whom,
  when, until when, used when (the token as a hash).
- **Any password reset signs the person out everywhere else**: their browser sessions
  and their API tokens.
"""
from __future__ import annotations

import hashlib
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

LINK_DAYS_DEFAULT = 7
LINK_DAYS_MAX = 30          # settings.PASSWORD_RESET_TIMEOUT is this, so no token outlives it
EMAIL_RESET_DAYS = 1

ALREADY_SET_UP = "This account is already set up — sign in, or ask your administrator for a reset link."
INVITE_EXPIRED = "This invitation has expired"
INVITE_REPLACED = "This invitation link was replaced by a newer one. Ask for the latest link."
INVITE_INVALID = "This invitation link isn't valid — check you have the whole link, or ask for a new one."
NOT_SET_UP = "Not set up yet — send an invitation instead."
LINK_EXPIRED = "This reset link has expired. Ask for a new one."
LINK_USED = "This reset link has already been used. Ask for a new one."
# An emailed link that was used (its token hashed the old password), or a mangled one.
LINK_INVALID = "This reset link is no longer valid — it may already have been used. Ask for a new one."


def link_days(value) -> int:
    """How long a link works, from what the issuer typed (blank: the default)."""
    if value in (None, ""):
        return LINK_DAYS_DEFAULT
    try:
        days = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Valid for is a number of days, 1 to {LINK_DAYS_MAX}.")
    if not 1 <= days <= LINK_DAYS_MAX:
        raise ValueError(f"Valid for is 1 to {LINK_DAYS_MAX} days.")
    return days


def is_set_up(user) -> bool:
    """Whether the account is set up: it has a usable password. The one rule for which
    link a person gets — set up: a reset link; not: an invitation — used by both actions
    and the User Management menu (via the row's is_set_up). Whether they've signed in
    yet doesn't enter into it. A user created without a password has an unusable (or,
    through the API, empty) one."""
    return bool(user.password) and user.has_usable_password()


def cancel_pending_invitations(user, *, keep=None) -> int:
    """Every pending invitation of `user` but `keep`, cancelled (expired now)."""
    from Tracker.models import UserInvitation
    now = timezone.now()
    pending = UserInvitation.objects.filter(user=user, accepted_at__isnull=True, expires_at__gt=now)
    if keep is not None:
        pending = pending.exclude(pk=keep.pk)
    return pending.update(expires_at=now)


def create_invitation(user, *, invited_by, days: int = LINK_DAYS_DEFAULT):
    """A new invitation for `user`, working for `days`, replacing any pending one."""
    from Tracker.models import UserInvitation
    cancel_pending_invitations(user)
    return UserInvitation.objects.create(
        user=user, invited_by=invited_by, token=UserInvitation.generate_token(),
        expires_at=timezone.now() + timedelta(days=days))


def invitation_refusal(invitation) -> str | None:
    """Why an invitation link can't set the account up, or None. A cancelled link is told
    apart from an expired one by what's recorded: a newer invitation for the same person
    (resend and send both replace through create_invitation)."""
    from Tracker.models import UserInvitation
    # Accepted: the account is set up — what the invitee needs is where to go next.
    if invitation.accepted_at or is_set_up(invitation.user):
        return ALREADY_SET_UP
    if invitation.is_valid():
        return _reach_refusal_now(invitation.user, issuer=invitation.invited_by,
                                  what="send an invitation")
    newer = UserInvitation.objects.filter(  # tenant-safe: by the user FK
        user_id=invitation.user_id, sent_at__gt=invitation.sent_at).exists()
    return INVITE_REPLACED if newer else INVITE_EXPIRED


def live_pending_invitation(user):
    """`user`'s pending invitation if its link would work when used, else None — the
    one rule every "hand back the existing invitation" path reads; a dead one (replaced,
    its issuer gone) is left for create_invitation to replace."""
    from Tracker.models import UserInvitation
    pending = UserInvitation.objects.filter(  # tenant-safe: keyed to the user
        user=user, accepted_at__isnull=True, expires_at__gt=timezone.now()).first()
    return pending if pending is not None and not invitation_refusal(pending) else None


def invitation_url(invitation) -> str:
    return f"{settings.FRONTEND_URL}/signup?token={invitation.token}"


NOT_THIS_TENANT = "That person isn't a member of this organisation."
HOME_ELSEWHERE = ("This person's home organisation is another one; their password is set "
                  "there, or they can use Forgot password.")
SWITCHED_OFF = "This account is switched off — a platform administrator can switch it back on."
ISSUER_GONE = ("Whoever issued this link no longer manages users here, so it doesn't work. "
               "Ask for a new one.")
USER_MANAGER_PERM = "add_user"


def _reach_refusal(target, *, issuer, tenant, what: str) -> str | None:
    """Why `issuer` can't have a link that sets `target`'s password, or None (user ruling
    12/28). A password is the account's everywhere, so it is set only by the person's
    HOME organisation: an issuer holding the user-management permission there, for
    someone homed there and not suspended there. A guest or consultant homed elsewhere is
    reset by their own organisation, never by one they visit; a platform account (staff /
    superuser) only by a platform superuser. The one rule the invitation and reset links
    share, at issue and again at use (_reach_refusal_now)."""
    from Tracker.models import TenantMembership
    from Tracker.services.core.tenant_membership import is_tenant_user
    if not target.is_active:
        return SWITCHED_OFF
    # A platform account first: it may have no home organisation at all, and it's a
    # platform superuser's to reach, whatever tenant the link names.
    if target.is_staff or target.is_superuser:
        if issuer.is_active and issuer.is_superuser:
            return None
        return f"This is a platform account; only a platform administrator can {what} for it."
    if tenant is None or not is_tenant_user(target, tenant):
        return NOT_THIS_TENANT
    # The issuer as they stand NOW (this runs again when the link is used): switched
    # on, and an ACTIVE member here — a removed admin keeps their roles, so the role
    # alone let a kept copy of a link they issued take the account over.
    if not issuer.is_active:
        return ISSUER_GONE
    if issuer.is_superuser:
        return None
    from Tracker.services.core.tenant_membership import user_is_tenant_member
    if not user_is_tenant_member(issuer, tenant):
        return ISSUER_GONE
    if target.is_staff or target.is_superuser:
        return f"This is a platform account; only a platform administrator can {what} for it."
    if target.tenant_id != tenant.id:
        return HOME_ELSEWHERE
    if TenantMembership.objects.filter(  # tenant-safe: explicit tenant filter
            user=target, tenant=tenant, status=TenantMembership.Status.SUSPENDED).exists():
        return "This person's access here is suspended — restore it first."
    if not issuer.has_tenant_perm(USER_MANAGER_PERM, tenant):
        # An order invite reaches the portal account it made (user ruling 12/28): a
        # customer's person never signed in, invited by someone who may invite viewers.
        if (target.user_type == 'PORTAL' and target.last_login is None and not is_set_up(target)
                and issuer.has_tenant_perm('add_orderviewer', tenant)):
            return None
        return f"Only someone who manages users in {tenant.name} can {what} for this person."
    return None


def _reach_refusal_now(target, *, issuer, what: str) -> str | None:
    """_reach_refusal again when a link is USED (invitation accepted, reset confirmed),
    in the person's home organisation: they may have been switched off, suspended,
    re-homed or made platform staff since, or the issuer may have lost the right."""
    if issuer is None:
        return SWITCHED_OFF if not target.is_active else None
    return _reach_refusal(target, issuer=issuer, tenant=target.tenant, what=what)


def invitation_link_refusal(target, *, issuer, tenant) -> str | None:
    """Why `issuer` may not have an invitation link for `target`, or None: the link sets
    the account's password (_reach_refusal), and an account switched off stays off
    (accepting doesn't switch it on)."""
    return _reach_refusal(target, issuer=issuer, tenant=tenant, what="send an invitation")


def reset_link_refusal(target, *, issuer, tenant) -> str | None:
    """Why `issuer` may not have a reset link for `target`, or None. The caller has
    already checked `issuer` may invite (add_user)."""
    if target.pk == issuer.pk:
        return "You can't issue a reset link for yourself — use Change password on your profile."
    if not is_set_up(target):
        return NOT_SET_UP
    return _reach_refusal(target, issuer=issuer, tenant=tenant, what="issue a reset link")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def reset_link(target, *, issuer, days: int = LINK_DAYS_DEFAULT, remote_addr=None) -> dict:
    """The reset link for `target`: the email path's own link, valid once, for `days`.
    Kept as a PasswordResetLink (and in the audit log): who, for whom, when, until when."""
    from allauth.account.forms import default_token_generator
    from allauth.account.utils import user_pk_to_url_str
    from Tracker.models import PasswordResetLink
    from Tracker.services.core.access_log import record_access
    token = default_token_generator.make_token(target)
    expires_at = timezone.now() + timedelta(days=days)
    # A new link kills the older ones, as Resend does for invitations (ruling 11/19).
    (PasswordResetLink.objects.filter(user=target, used_at__isnull=True)  # tenant-safe: by the user FK
     .exclude(token_hash=_hash(token)).update(expires_at=timezone.now()))
    # The same account in the same second gives the same token: that's one link, re-issued.
    PasswordResetLink.objects.update_or_create(
        token_hash=_hash(token), defaults={'user': target, 'issued_by': issuer, 'expires_at': expires_at})
    record_access(obj=target, user=issuer, action_type='password_reset_link_issued',
                  payload={'for_user': target.pk, 'expires_at': expires_at.isoformat()},
                  remote_addr=remote_addr)
    return {'reset_url': f"{settings.FRONTEND_URL}/reset-password/{user_pk_to_url_str(target)}/{token}/",
            'expires_at': expires_at}


def _token_age(token: str) -> timedelta | None:
    """How long ago a reset token was made (Django's tokens carry their own timestamp)."""
    from allauth.account.forms import default_token_generator as gen
    from django.utils.http import base36_to_int
    try:
        made = base36_to_int((token or "").split("-")[0])
    except ValueError:
        return None
    return timedelta(seconds=gen._num_seconds(gen._now()) - made)


def reset_refusal(token: str) -> str | None:
    """Why a reset link can't be used now, beyond the token's own check: an issued link
    past its chosen lifetime, or already used; an emailed one past EMAIL_RESET_DAYS."""
    from Tracker.models import PasswordResetLink
    link = PasswordResetLink.objects.filter(token_hash=_hash(token or "")).select_related(  # tenant-safe: by the token's own hash
        'user', 'issued_by').first()
    if link is not None:
        if link.used_at is not None:
            return LINK_USED
        if timezone.now() > link.expires_at:
            return LINK_EXPIRED
        # An issued link: the issuer's reach is judged again now it's used.
        return _reach_refusal_now(link.user, issuer=link.issued_by, what="issue a reset link")
    age = _token_age(token)
    if age is not None and age > timedelta(days=EMAIL_RESET_DAYS):
        return LINK_EXPIRED
    return None


def reset_link_state(uid: str, token: str) -> str | None:
    """Why a reset link can't be used, checked when the page opens (so a spent or expired
    link says so before anyone types a password), or None when it works."""
    from allauth.account.forms import default_token_generator
    from allauth.account.utils import url_str_to_user_pk
    from django.contrib.auth import get_user_model
    refusal = reset_refusal(token)
    if refusal:
        return refusal
    try:
        user = get_user_model().objects.get(pk=url_str_to_user_pk(uid or ""))
    except Exception:  # noqa: BLE001 - a malformed or unknown uid is just a bad link
        return LINK_INVALID
    return None if default_token_generator.check_token(user, token or "") else LINK_INVALID


def sign_out_everywhere(user) -> int:
    """End every browser session and API token of `user`. Returns sessions ended.
    (Django already refuses a session whose password hash went stale; this also ends
    the API tokens, which a password change doesn't touch.)"""
    from django.contrib.sessions.models import Session
    from rest_framework.authtoken.models import Token
    Token.objects.filter(user=user).delete()
    ended = 0
    uid = str(user.pk)
    for session in Session.objects.filter(expire_date__gte=timezone.now()):
        if session.get_decoded().get("_auth_user_id") == uid:
            session.delete()
            ended += 1
    return ended


def after_password_reset(user, *, token: str = "", remote_addr=None) -> None:
    """A password was reset (an emailed or an issued link): an issued link is marked
    used, and the person is signed out everywhere else."""
    from Tracker.models import PasswordResetLink
    from Tracker.services.core.access_log import record_access
    PasswordResetLink.objects.filter(token_hash=_hash(token), used_at__isnull=True).update(
        used_at=timezone.now())
    sign_out_everywhere(user)
    record_access(obj=user, user=user, action_type='password_reset',
                  payload={'for_user': user.pk}, remote_addr=remote_addr)
