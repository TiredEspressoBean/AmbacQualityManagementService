import json

from django.conf import settings
from django.contrib.auth import login, logout, authenticate
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie, csrf_exempt, csrf_protect
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status
from Tracker.authentication import TenantMembershipSessionAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from dj_rest_auth.views import LoginView, PasswordResetView, PasswordResetConfirmView
from dj_rest_auth.registration.views import RegisterView

from Tracker.throttling import ClientIPScopedRateThrottle


# ---------------------------------------------------------------------------
# Rate-limited auth views — wrap dj-rest-auth's bundled views with a
# ScopedRateThrottle so the unauthenticated, abuse-prone auth endpoints
# (credential brute-force, account spam, reset-email bombing, email
# enumeration) are bounded per client IP. Routed explicitly in urls.py BEFORE
# the dj_rest_auth includes so they take precedence.
# ---------------------------------------------------------------------------

class ThrottledLoginView(LoginView):
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = 'login'

    # drf-spectacular otherwise infers the *request* serializer (LoginRequest,
    # which requires email/password) as the 200 response, so the generated
    # Zodios client rejects the real `{ key }` body and treats a successful
    # login as a failure. Declare the actual token response.
    # When the tenant sets a system-use notice and requires it acknowledged
    # (Settings → Organization), the sign-in must carry `acknowledged_notice: true`;
    # each acknowledged sign-in is recorded. See services/core/sign_in_notice.py.
    @extend_schema(
        responses=inline_serializer(
            name='RestAuthToken',
            fields={'key': serializers.CharField()},
        )
    )
    def post(self, request, *args, **kwargs):
        from Tracker.services.core.sign_in_notice import (
            notice_for, record_acknowledgement, sign_in_tenant,
        )
        acknowledged = request.data.get('acknowledged_notice') in (True, 'true', 'on')
        refusal = {'acknowledged_notice': ['Acknowledge the notice to sign in.'],
                   'code': 'notice_not_acknowledged'}
        tenant = sign_in_tenant(request)
        _, requires_ack = notice_for(tenant)
        if requires_ack and not acknowledged:
            return Response(refusal, status=status.HTTP_400_BAD_REQUEST)

        # dj-rest-auth's post, split so the notice can be checked between the
        # credential check and the session/token being issued.
        self.request = request
        self.serializer = self.get_serializer(data=request.data)
        self.serializer.is_valid(raise_exception=True)
        signing_in = self.serializer.validated_data['user']
        from Tracker.services.core.tenant_membership import active_member_q
        from Tracker.models import User as _User
        member_here = tenant is not None and _User.objects.filter(  # tenant-safe: membership filter
            active_member_q(tenant), pk=signing_in.pk).exists()
        if not member_here:
            # No organization resolved from the address (a shared SaaS domain), or one the
            # person isn't an active member of (a client-sent X-Tenant-ID can name any):
            # ask now, after the password, with their own organization's notice (user
            # decision 2026-10-28). The text is returned only to someone whose password
            # was right.
            tenant = getattr(signing_in, 'tenant', None)
            text, requires_ack = notice_for(tenant)
            if requires_ack and not acknowledged:
                return Response({**refusal, 'notice': text}, status=status.HTTP_400_BAD_REQUEST)
        self.login()
        response = self.get_response()
        if requires_ack:
            record_acknowledgement(tenant, self.user, request)
        return response


@extend_schema(
    responses=inline_serializer(
        name='SignInNotice',
        fields={'text': serializers.CharField(), 'requires_ack': serializers.BooleanField(),
                'email_enabled': serializers.BooleanField(
                    help_text="Whether this deployment sends email: the sign-in page offers an "
                              "emailed reset link, or says to ask an administrator.")},
    ),
)
@api_view(['GET'])
@authentication_classes([])
@permission_classes([])
def sign_in_notice(request):
    """The system-use notice for the sign-in page; empty text when the tenant has none."""
    from Tracker.services.core.sign_in_notice import notice_for, sign_in_tenant
    text, requires_ack = notice_for(sign_in_tenant(request))
    from django.conf import settings
    return Response({'text': text, 'requires_ack': requires_ack,
                     'email_enabled': bool(getattr(settings, 'EMAIL_ENABLED', False))})


class ThrottledPasswordResetView(PasswordResetView):
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = 'password_reset'

    # drf-spectacular otherwise infers the *request* serializer (which requires
    # `email`) as the 200 response, so the generated Zodios client rejects the
    # real `{ detail }` body and treats a successful reset request as a failure.
    @extend_schema(
        responses=inline_serializer(
            name='PasswordResetResponse',
            fields={'detail': serializers.CharField()},
        )
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class ThrottledPasswordResetConfirmView(PasswordResetConfirmView):
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = 'password_reset'

    # Same drf-spectacular inference issue as above — the real response is
    # `{ detail }`, not the request serializer's fields.
    @extend_schema(
        responses=inline_serializer(
            name='PasswordResetConfirmResponse',
            fields={'detail': serializers.CharField()},
        )
    )
    def post(self, request, *args, **kwargs):
        # The link's own lifetime first (an issued one's chosen days, an emailed one's
        # day), before the password is touched: the token alone only knows the ceiling.
        from Tracker.services.core.sign_in import reset_refusal
        refusal = reset_refusal(request.data.get('token', ''))
        if refusal:
            return Response({'detail': refusal, 'token': [refusal]}, status=status.HTTP_400_BAD_REQUEST)
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            # Any reset — an emailed link or one an administrator issued — signs the person
            # out everywhere else (services/core/sign_in.after_password_reset).
            from allauth.account.utils import url_str_to_user_pk
            from django.contrib.auth import get_user_model
            from Tracker.services.core.sign_in import after_password_reset
            from Tracker.throttling import get_client_ip
            try:
                user = get_user_model().objects.get(pk=url_str_to_user_pk(request.data.get('uid', '')))
            except Exception:  # noqa: BLE001 - the reset itself already succeeded
                user = None
            if user is not None:
                after_password_reset(user, token=request.data.get('token', ''),
                                     remote_addr=get_client_ip(request))
        return response


class PasswordResetCheckView(APIView):
    """Whether a reset link still works, for the Reset password page to ask when it opens:
    a used or expired link says so in place of the form (services/core/sign_in)."""
    authentication_classes = []
    permission_classes = []
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = 'password_reset'

    @extend_schema(
        request=inline_serializer(name='PasswordResetCheckInput', fields={
            'uid': serializers.CharField(), 'token': serializers.CharField()}),
        responses=inline_serializer(name='PasswordResetCheck', fields={
            'valid': serializers.BooleanField(),
            'detail': serializers.CharField(allow_null=True,
                                            help_text="Why the link can't be used (null when it can).")}),
    )
    def post(self, request):
        from Tracker.services.core.sign_in import reset_link_state
        detail = reset_link_state(request.data.get('uid', ''), request.data.get('token', ''))
        return Response({'valid': detail is None, 'detail': detail})


class ThrottledRegisterView(RegisterView):
    """dj-rest-auth's registration, closed where the account adapter is (it never asks):
    accounts come from SignupView (SaaS) or an invitation (TenantAccountAdapter)."""
    throttle_classes = [ClientIPScopedRateThrottle]
    throttle_scope = 'registration'

    def create(self, request, *args, **kwargs):
        from allauth.account.adapter import get_adapter
        from rest_framework.exceptions import PermissionDenied
        if not get_adapter(request).is_open_for_signup(request):
            raise PermissionDenied("Sign-up isn't open here — ask your administrator for an invitation.")
        return super().create(request, *args, **kwargs)


def spa_sign_in_redirect(request, *args, **kwargs):
    """allauth's own password pages, sent to the SPA's sign-in: one sign-in path, with
    the app's notice, link rules and throttling (PartsTrackerApp/urls.py)."""
    # Relative: the SPA and /accounts/ share an origin behind the proxy.
    from django.shortcuts import redirect
    return redirect("/login")


@ensure_csrf_cookie
def get_csrf_token(request):
    return JsonResponse({'detail': 'CSRF cookie set'})


@csrf_protect
def login_view(request):
    """
    Login endpoint - requires CSRF token.
    Frontend must call /api/csrf/ first to get a CSRF cookie, then include
    the token in the X-CSRFToken header for this request.
    """
    if request.method == "POST":
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

        username = data.get("username", "").strip()
        password = data.get("password", "")

        if not username or not password:
            return JsonResponse({"success": False, "error": "Missing credentials"}, status=400)

        user = authenticate(username=username, password=password)
        if user:
            login(request, user)
            return JsonResponse({"success": True})
        return JsonResponse({"success": False, "error": "Invalid credentials"}, status=401)
    return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)


def logout_view(request):
    logout(request)
    return JsonResponse({"success": True})


@extend_schema(
    operation_id="get_user_permissions",
    description="Get the current user's permissions within their current tenant context",
    request=None,
    responses={
        200: {
            "type": "object",
            "properties": {
                "permissions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of permission codenames the user has in the current tenant"
                },
                "tenant": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "slug": {"type": "string"}
                    },
                    "nullable": True,
                    "description": "Current tenant context"
                },
                "groups": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of TenantGroup names the user belongs to"
                },
                "is_superuser": {
                    "type": "boolean",
                    "description": "Whether the user is a superuser (has all permissions)"
                }
            }
        },
        401: {"description": "Authentication required"}
    }
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_user_permissions(request):
    """
    Get the current user's permissions within their current tenant context.

    This endpoint is used by the frontend to:
    - Determine which UI elements to show based on permissions
    - Check if user can perform specific actions before attempting them
    - Display tenant and group information

    The permissions returned are tenant-scoped - the same user may have
    different permissions in different tenants.
    """
    user = request.user
    tenant = getattr(request, 'tenant', None)

    # Get tenant-scoped permissions
    if user.is_superuser:
        # Superusers have all permissions
        from django.contrib.auth.models import Permission
        permissions = list(Permission.objects.values_list('codename', flat=True))
    else:
        permissions = user.get_tenant_permissions()

    # Get user's groups in this tenant
    groups = []
    if tenant:
        from Tracker.models import UserRole
        group_names = UserRole.objects.filter(
            user=user,
            group__tenant=tenant
        ).values_list('group__name', flat=True)
        groups = list(group_names)

    # Build tenant info
    tenant_info = None
    if tenant:
        tenant_info = {
            'id': str(tenant.id),
            'name': tenant.name,
            'slug': tenant.slug,
        }

    return Response({
        'permissions': permissions,
        'tenant': tenant_info,
        'groups': groups,
        'is_superuser': user.is_superuser,
    })


@extend_schema(operation_id="get_user_api_token",
               description="Get or create an API token for the current session-authenticated user", request=None,
               responses={200: {"type": "object",
                                "properties": {"token": {"type": "string", "description": "The API token"},
                                               "created": {"type": "boolean",
                                                           "description": "Whether a new token was created"}}},
                          401: {"description": "Authentication required"},
                          500: {"description": "Internal server error"}})
@api_view(['POST'])
@permission_classes([IsAuthenticated])  # overrides global defaults (no DjangoModelPermissions here)



@authentication_classes([TenantMembershipSessionAuthentication])  # browser session + tenant-membership check
@csrf_protect  # POST must include X-CSRFToken
def get_user_api_token(request):
    """
    Get or create an API token for the current session-authenticated user.
    This endpoint allows frontend to get API tokens for making authenticated API calls.
    """
    try:
        # Get or create a token, rotating it once it nears the configured TTL so
        # the caller always receives a token with a full validity window and old
        # keys don't linger (ExpiringTokenAuthentication enforces the hard TTL).
        token, created = Token.objects.get_or_create(user=request.user)
        ttl_seconds = getattr(settings, "API_TOKEN_TTL_SECONDS", 0)
        if not created and ttl_seconds:
            from datetime import timedelta
            renew_after = timedelta(seconds=ttl_seconds) * 0.8
            if (timezone.now() - token.created) >= renew_after:
                token.delete()
                token = Token.objects.create(user=request.user)
                created = True

        return Response({"token": token.key, "created": created}, status=status.HTTP_200_OK)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Token creation failed: {e}")
        return Response({"detail": "Failed to get API token"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
