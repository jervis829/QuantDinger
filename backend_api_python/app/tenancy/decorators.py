"""Route decorators for organization-scoped endpoints.

These are thin: they resolve the tenant context, bind it for the request, and
translate tenant failures into the standard human API envelope. All business
decisions stay in ``app/services``.
"""
from __future__ import annotations

from functools import wraps
from typing import Any, Callable, Optional

from flask import g, jsonify

from app.tenancy import context as tenant_context
from app.tenancy.errors import TenantError, TenantForbidden
from app.tenancy.roles import has_permission
from app.utils.logger import get_logger

logger = get_logger(__name__)


def tenant_error_response(exc: TenantError):
    """Render a :class:`TenantError` as the human API error envelope."""
    return jsonify({"code": 0, "msg": exc.code, "data": None}), exc.status_code


def tenant_required(func: Optional[Callable] = None, *, permission: Optional[int] = None):
    """Require an active tenant context.

    Apply **after** ``@login_required`` so ``g.user_id`` is authoritative::

        @market_blp.route("/watchlist/get", methods=["GET"])
        @login_required
        @tenant_required()
        def get_watchlist():
            ...

    When ``permission`` is given, the caller's role must grant it. Use
    :func:`permission_required` below for the readable form.
    """

    def decorator(f: Callable) -> Callable:
        @wraps(f)
        def decorated(*args, **kwargs):
            user_id = getattr(g, "user_id", None)
            try:
                if not user_id:
                    # No authenticated identity: same fail-closed response as
                    # "no tenant", never a fallback scope.
                    tenant_context.require_tenant()
                # Re-resolve on every request so a revoked membership cannot be
                # served from a context bound earlier in the request.
                context = tenant_context.ensure_context(int(user_id))
                if context is None:
                    tenant_context.require_tenant()
                if permission is not None and not has_permission(context.permissions, permission):
                    raise TenantForbidden()
            except TenantError as exc:
                return tenant_error_response(exc)
            g.tenant_id = context.tenant_id
            # Bind explicitly for the duration of the view so the context does
            # not depend on a side effect of ensure_context(); unwinding also
            # guarantees no tenant leaks into a subsequent call in the same
            # thread.
            with tenant_context.bind_tenant_context(context):
                return f(*args, **kwargs)

        return decorated

    if func is not None:
        return decorator(func)
    return decorator


def permission_required(permission: int):
    """Require a specific tenant capability on top of an active context."""
    return tenant_required(permission=permission)


def tenant_scope() -> Any:
    """Return the active tenant id for service calls, or fail closed."""
    return tenant_context.require_tenant().tenant_id
