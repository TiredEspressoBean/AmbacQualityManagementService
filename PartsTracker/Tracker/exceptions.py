"""
Custom exceptions and exception handler for consistent API responses.

HTTP Status Code Standards:
- 400 Bad Request: Invalid input, validation errors, missing required fields
- 401 Unauthorized: Not authenticated (no valid credentials provided)
- 403 Forbidden: Authenticated but not authorized (lacks permission)
- 404 Not Found: Resource doesn't exist or not accessible in current scope
- 409 Conflict: Action conflicts with current state (e.g., duplicate)
- 422 Unprocessable Entity: Valid syntax but semantic errors
"""

from rest_framework.views import exception_handler
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    NotAuthenticated,
    PermissionDenied,
)
from rest_framework import status
from django.http import Http404
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError


class TenantContextRequired(APIException):
    """Raised when a request requires tenant context but none is available."""
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = 'This endpoint requires a tenant context. Provide X-Tenant-ID header.'
    default_code = 'tenant_context_required'


class TenantAccessDenied(APIException):
    """Raised when user doesn't have access to the requested tenant."""
    status_code = status.HTTP_403_FORBIDDEN
    default_detail = "You don't have permission to access this tenant."
    default_code = 'tenant_access_denied'


class TenantSuspended(APIException):
    """Raised when tenant is suspended and cannot perform the operation."""
    status_code = status.HTTP_403_FORBIDDEN
    default_detail = 'This tenant is suspended. Please contact support.'
    default_code = 'tenant_suspended'


class ResourceNotFound(APIException):
    """Raised when a requested resource is not found within tenant scope."""
    status_code = status.HTTP_404_NOT_FOUND
    default_detail = 'The requested resource was not found.'
    default_code = 'not_found'


class ResourceConflict(APIException):
    """Raised when action conflicts with current state (e.g., duplicate slug)."""
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'This action conflicts with the current state.'
    default_code = 'conflict'


def custom_exception_handler(exc, context):
    """
    Custom exception handler that ensures consistent HTTP status codes.

    Key behaviors:
    - NotAuthenticated always returns 401 (not 403)
    - AuthenticationFailed always returns 401
    - PermissionDenied always returns 403
    - Http404 always returns 404

    Response format:
    {
        "detail": "Human-readable error message",
        "code": "machine_readable_error_code"  # optional
    }
    """
    raw_blockers = None  # a start refusal's blockers, kept typed (see below)
    # Handle Django's PermissionDenied
    if isinstance(exc, DjangoPermissionDenied):
        exc = PermissionDenied(detail=str(exc) if str(exc) else None)

    # A service's Django ValidationError is a refusal with a reason, not a crash: without
    # this it reached the client as a bare 500. Views that catch it themselves are
    # unaffected; this covers the ones that let it propagate.
    if isinstance(exc, DjangoValidationError):
        body = {'detail': '; '.join(exc.messages)}
        # A start gate's refusal carries each blocker's stable code, who clears it and
        # what the floor is waiting on (services/mes/gates.py), for the operator screen.
        blockers = getattr(exc, 'blockers', None)
        if blockers:
            # Each refusal is a sentence: joined as sentences, not "….; …".
            body['detail'] = ' '.join(
                m if m.rstrip().endswith(('.', '!', '?')) else f"{m}." for m in exc.messages)
            body['code'] = str(blockers[0].code)
            body['blockers'] = raw_blockers = [b.to_dict() for b in blockers]
            # The andon: a refused start calls whoever clears it (services/mes/andon.py).
            from Tracker.services.mes.andon import call_for
            from Tracker.utils.tenant_context import current_tenant_var
            call_for(blockers, current_tenant_var.get())
        exc = DRFValidationError(body)

    # A status change a service refused (part_status.StatusChangeRefused) is a refusal
    # with a reason, like a Django ValidationError: an action that didn't catch it sent
    # a bare 500 (reman round 4, 12). One home, so every action answers alike.
    from Tracker.services.mes.part_status import StatusChangeRefused
    if isinstance(exc, StatusChangeRefused):
        exc = DRFValidationError({'detail': str(exc)})

    # A work-start refusal (lifecycle.StartGateError) that reached here — a hand-off the
    # repeat-visit rule refused sent a bare 500. Answered as the start paths answer it
    # (start_gate_refusal), through DRF's handler so the request's transaction rolls back.
    raw_body = None
    from Tracker.services.mes.lifecycle import StartGateError
    if isinstance(exc, StartGateError):
        from Tracker.viewsets.mixins.start_gate import start_gate_refusal
        refusal = start_gate_refusal(exc)
        if refusal is not None:
            raw_body, code = refusal
            exc = APIException(detail=raw_body)
            exc.status_code = code

    # Handle Django's Http404
    if isinstance(exc, Http404):
        exc = ResourceNotFound(detail=str(exc) if str(exc) else None)

    # Call DRF's default exception handler first
    response = exception_handler(exc, context)

    if response is not None:
        # Ensure NotAuthenticated returns 401, not 403
        # DRF returns 403 for NotAuthenticated when using SessionAuthentication
        if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
            response.status_code = status.HTTP_401_UNAUTHORIZED
            # Add WWW-Authenticate header for proper 401 response
            response['WWW-Authenticate'] = 'Bearer realm="api"'

        # Add error code to response if available
        # A ValidationError raised with a plain message (or list) has list data; only a
        # dict body can carry `code`. Indexing a list by 'code' used to crash the handler.
        if not isinstance(response.data, dict):
            pass
        elif hasattr(exc, 'default_code') and 'code' not in response.data:
            response.data['code'] = exc.default_code
        elif hasattr(exc, 'get_codes'):
            codes = exc.get_codes()
            if isinstance(codes, str):
                response.data['code'] = codes
            elif isinstance(codes, dict) and len(codes) == 1:
                # For single-field errors, extract the code
                response.data['code'] = list(codes.values())[0]
                if isinstance(response.data['code'], list):
                    response.data['code'] = response.data['code'][0]

    # DRF's ValidationError turns every value into a string ("False" for a flag): the
    # start refusal's blockers go back as they were built. Last, since response.data is
    # the exception's own detail, which get_codes() above walks.
    if response is not None and raw_blockers is not None and isinstance(response.data, dict):
        response.data['blockers'] = raw_blockers
    # Likewise a start refusal's body (its `missing` list) goes back as built.
    if response is not None and raw_body is not None:
        response.data = raw_body

    return response
