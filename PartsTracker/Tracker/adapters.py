"""
Custom allauth adapters for tenant-aware user creation.

Handles multiple onboarding flows:
- Invitation: User invited to existing tenant
- Self-service: User creates new tenant (becomes admin)
- Subdomain: Tenant resolved from request by middleware
- SSO (Microsoft/Azure AD): User signs in via corporate identity provider
"""

from allauth.account.adapter import DefaultAccountAdapter
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
import logging

logger = logging.getLogger(__name__)


class TenantAccountAdapter(DefaultAccountAdapter):
    """
    Adapter that assigns tenant to new users based on signup context.

    Priority order:
    1. Invitation token in session → inherit tenant from invitation
    2. Tenant in request (from middleware) → use that tenant
    3. Self-service signup → create new tenant, user becomes admin
    """

    def is_open_for_signup(self, request):
        """Closed: a password account is made by the one signup path (SignupView — SaaS
        only, slug validated, its owner made Tenant Admin) or an invitation, never by
        allauth's own signup (/auth/registration/, /accounts/signup/), which made a tenant
        with no admin in any mode."""
        return False

    def save_user(self, request, user, form, commit=True):
        """Assign tenant to user during signup."""
        user = super().save_user(request, user, form, commit=False)

        tenant = self._resolve_tenant(request, user, form)
        if tenant:
            user.tenant = tenant

        if commit:
            user.save()
            self._assign_default_groups(request, user, tenant)

        return user

    def _resolve_tenant(self, request, user, form):
        """
        Determine tenant for new user.

        Returns Tenant instance or None.
        """
        # 1. Check for invitation
        tenant = self._tenant_from_invitation(request)
        if tenant:
            return tenant

        # 2. Check request (set by TenantMiddleware from subdomain)
        tenant = getattr(request, 'tenant', None)
        if tenant:
            return tenant

        # 3. Self-service: create new tenant
        tenant = self._create_tenant_for_user(request, user, form)
        return tenant

    def _tenant_from_invitation(self, request):
        """Get tenant from invitation token in session."""
        from Tracker.models import UserInvitation

        token = request.session.get('invitation_token')
        if not token:
            return None

        try:
            invitation = UserInvitation.objects.select_related('user__tenant').get(
                token=token,
                accepted_at__isnull=True
            )
            if invitation.is_valid():
                return invitation.user.tenant
        except UserInvitation.DoesNotExist:
            pass

        return None

    def _create_tenant_for_user(self, request, user, form):
        """
        Create new tenant for self-service signup.

        User becomes the first admin of their new tenant.
        """
        from Tracker.models import Tenant
        from django.utils.text import slugify

        # Get organization name from form or generate from email
        org_name = getattr(form, 'cleaned_data', {}).get('organization_name')
        if not org_name:
            # Generate from email domain: john@acme.com -> "Acme"
            email_domain = user.email.split('@')[-1].split('.')[0]
            org_name = email_domain.title()

        # Generate unique slug
        base_slug = slugify(org_name)
        slug = base_slug
        counter = 1
        while Tenant.objects.filter(slug=slug).exists():
            slug = f"{base_slug}-{counter}"
            counter += 1

        tenant = Tenant.objects.create(
            name=org_name,
            slug=slug,
        )

        # Mark this as self-service signup so we know to make them admin
        request._created_tenant = True

        return tenant

    def _assign_default_groups(self, request, user, tenant):
        """Assign default group memberships after user creation."""
        from Tracker.services.core.user import add_user_to_tenant_group

        if not tenant:
            return

        # If they created their own tenant, make them admin
        if getattr(request, '_created_tenant', False):
            add_user_to_tenant_group(user, 'Tenant Admin', tenant=tenant)


class TenantSocialAccountAdapter(DefaultSocialAccountAdapter):
    """
    Adapter for social account (SSO) logins with tenant awareness.

    Handles Microsoft/Azure AD SSO login flows:
    - Existing user: Link social account, preserve tenant
    - New user with matching email domain: Assign to tenant with that domain
    - New user (no matching tenant): Create new tenant (self-service)
    """

    def is_open_for_signup(self, request, sociallogin):
        """An SSO identity may make its account (allauth defers this to the closed
        password signup otherwise); _resolve_tenant_for_sso decides where it lands, and
        refuses outside an invitation, a subdomain tenant, or SaaS self-service."""
        return True

    def pre_social_login(self, request, sociallogin):
        """
        Called after successful SSO auth but before login/signup completes.

        An SSO identity signs in as an existing account only when it is already connected
        to it (sociallogin.is_existing). Never by its email: the Microsoft provider verifies
        no address, and with AZURE_TENANT_ID=common any directory can claim any email, so
        linking by it let anyone sign in as anyone. An existing user connects Microsoft
        from a signed-in session instead (allauth's connect flow).
        """
        if sociallogin.is_existing:
            return
        from django.core.exceptions import PermissionDenied
        from Tracker.models import User
        email = (sociallogin.account.extra_data.get('mail')
                 or sociallogin.account.extra_data.get('userPrincipalName', '') or '').strip()
        if email and User.objects.filter(email__iexact=email).exists():  # tenant-safe: platform-wide account lookup, existence only
            # Not a new account to create beside the existing one, and not a link: sign in
            # with the password and connect Microsoft from there.
            logger.warning("SSO login refused: %s belongs to an account it isn't connected to", email)
            raise PermissionDenied(
                "An account with this email already exists. Sign in with your password, "
                "then connect Microsoft from your profile.")

    def save_user(self, request, sociallogin, form=None):
        """
        Create new user from social login with tenant assignment.
        """
        user = super().save_user(request, sociallogin, form)

        # Assign tenant if not already set
        if not user.tenant:
            tenant = self._resolve_tenant_for_sso(request, user, sociallogin)
            if tenant:
                user.tenant = tenant
                user.save(update_fields=['tenant'])
                self._assign_default_groups(request, user, tenant, sociallogin)

        return user

    def _resolve_tenant_for_sso(self, request, user, sociallogin):
        """
        Determine tenant for SSO user.

        Priority:
        1. Invitation in session
        2. Tenant from request (subdomain)
        3. Create new tenant (self-service, SaaS only)
        Never by the email's domain: the claim is unverified.
        """
        from Tracker.models import Tenant, UserInvitation
        from django.utils.text import slugify

        # 1. Check for invitation
        token = request.session.get('invitation_token')
        if token:
            try:
                invitation = UserInvitation.objects.select_related('user__tenant').get(
                    token=token,
                    accepted_at__isnull=True
                )
                if invitation.is_valid():
                    logger.info(f"SSO user {user.email} joining tenant from invitation")
                    return invitation.user.tenant
            except UserInvitation.DoesNotExist:
                pass

        # 2. Check request tenant (from subdomain middleware)
        if getattr(request, 'tenant', None):
            logger.info(f"SSO user {user.email} joining tenant from subdomain")
            return request.tenant

        # No joining a tenant by the email's domain: the claim is unverified, so any
        # directory could name a domain and land in that tenant (allowed_domains).
        email_domain = user.email.split('@')[-1].lower()

        # 3. Create new tenant (self-service SSO signup) — only where self-service signup
        # is allowed (SaaS); a dedicated install has one tenant, joined by invitation.
        from django.conf import settings as dj_settings
        if not getattr(dj_settings, 'SAAS_MODE', False):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("Ask an administrator for an invitation to sign in here.")
        # Use organization info from Azure AD if available
        extra_data = sociallogin.account.extra_data
        org_name = extra_data.get('companyName') or \
                   extra_data.get('organization', {}).get('displayName') or \
                   email_domain.split('.')[0].title()

        base_slug = slugify(org_name)
        slug = base_slug
        counter = 1
        while Tenant.objects.filter(slug=slug).exists():
            slug = f"{base_slug}-{counter}"
            counter += 1

        tenant = Tenant.objects.create(
            name=org_name,
            slug=slug,
        )

        # Mark that we created the tenant so user becomes admin
        request._created_tenant = True
        logger.info(f"Created new tenant {tenant.slug} for SSO user {user.email}")

        return tenant

    def _assign_default_groups(self, request, user, tenant, sociallogin):
        """Assign groups after SSO signup."""
        from Tracker.services.core.user import add_user_to_tenant_group

        if not tenant:
            return

        # If they created their own tenant via SSO, make them admin
        if getattr(request, '_created_tenant', False):
            add_user_to_tenant_group(user, 'Tenant Admin', tenant=tenant)
            logger.info(f"Assigned Tenant Admin group to SSO user {user.email}")

    def populate_user(self, request, sociallogin, data):
        """
        Populate user fields from social account data.

        Called during user creation to set initial field values.
        """
        user = super().populate_user(request, sociallogin, data)

        # Extract additional fields from Microsoft/Azure AD
        extra_data = sociallogin.account.extra_data

        # Microsoft Graph API returns these fields
        if not user.first_name:
            user.first_name = extra_data.get('givenName', '')
        if not user.last_name:
            user.last_name = extra_data.get('surname', '')
        if not user.email:
            user.email = extra_data.get('mail') or extra_data.get('userPrincipalName', '')

        # Optional: Store job title if your User model has this field
        # user.job_title = extra_data.get('jobTitle', '')

        return user
