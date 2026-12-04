"""Tenant errors with stable machine-readable codes.

Route handlers translate these into the human API envelope
(``{"code": 0, "msg": <code>, "data": null}``) exactly like ``UniverseError``.
"""
from __future__ import annotations


class TenantError(Exception):
    """Base class for tenant failures that are safe to show to a client."""

    code = "tenant.error"
    status_code = 400

    def __init__(self, message: str = "", *, code: str | None = None, status_code: int | None = None):
        super().__init__(message or self.code)
        self.detail = message or ""
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code


class MissingTenantContext(TenantError):
    """No active tenant could be resolved for an authenticated request.

    This is the fail-closed signal. Handlers must return an error, never an
    unscoped query result.
    """

    code = "tenant.context_required"
    status_code = 400


class TenantNotFound(TenantError):
    code = "tenant.not_found"
    status_code = 404


class TenantForbidden(TenantError):
    """The caller is authenticated but is not an active member of the tenant.

    Deliberately does not distinguish "tenant exists" from "not a member" in
    the response body so callers cannot enumerate tenant ids.
    """

    code = "tenant.forbidden"
    status_code = 403


class TenantLimitExceeded(TenantError):
    code = "tenant.limit_exceeded"
    status_code = 409


class TenantValidationError(TenantError):
    code = "tenant.invalid_request"
    status_code = 400
