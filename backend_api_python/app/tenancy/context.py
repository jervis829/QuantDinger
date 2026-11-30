"""Request-scoped tenant context.

Resolution order for one request:

1. Explicit binding by ``tenant_required(...)`` (the decorator used by
   organization routes). The bound context wins and is validated.
2. ``g.tenant_context`` set by :func:`bind_tenant_context` earlier in the
   request (e.g. by ``login_required``).
3. Personal tenant of the authenticated user, looked up in ``qd_tenants``.

There is deliberately **no** fallback to a global or "all tenants" scope. When
steps 1-3 cannot produce an active tenant membership,
:func:`require_tenant` raises :class:`MissingTenantContext`.

The context is stored on Flask's ``g`` so it is per request and cleared
automatically. ``bind_tenant_context`` is a context manager so background
workers can scope a unit of work without an HTTP request.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from flask import g, has_app_context, has_request_context, request

from app.tenancy.errors import MissingTenantContext, TenantForbidden
from app.tenancy.roles import has_permission, normalize_role, permissions_for_role
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

# Header a client may send to select the active organization. It is only a
# *selector*: the membership lookup below still decides whether the user may
# act in it.
TENANT_HEADER = "X-Tenant-Id"

_worker_state = threading.local()


@dataclass(frozen=True)
class TenantContext:
    """The active tenant for one unit of work."""

    tenant_id: int
    tenant_type: str
    slug: str
    name: str
    role: str
    user_id: int
    status: str = "active"

    @property
    def is_personal(self) -> bool:
        return self.tenant_type == "personal"

    @property
    def permissions(self) -> int:
        return permissions_for_role(self.role)

    def allows(self, permission: int) -> bool:
        return self.status == "active" and has_permission(self.permissions, permission)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "tenant_type": self.tenant_type,
            "slug": self.slug,
            "name": self.name,
            "role": self.role,
            "permissions": self.permissions,
        }


def _store(context: Optional[TenantContext]) -> None:
    if has_app_context():
        g.tenant_context = context
    else:
        _worker_state.context = context


def _load(context: Optional[TenantContext]) -> Optional[TenantContext]:
    if has_app_context():
        return getattr(g, "tenant_context", None)
    return getattr(_worker_state, "context", None)


def current_tenant() -> Optional[TenantContext]:
    """Return the active tenant, or ``None`` when none is bound."""
    return _load(None)


def current_tenant_id() -> Optional[int]:
    """Return the active tenant id, or ``None`` when none is bound."""
    context = current_tenant()
    return context.tenant_id if context else None


def require_tenant() -> TenantContext:
    """Return the active tenant or raise the fail-closed error."""
    context = current_tenant()
    if context is None or context.tenant_id <= 0 or context.status != "active":
        raise MissingTenantContext()
    return context


# --------------------------------------------------------------------------- #
# Membership lookup
# --------------------------------------------------------------------------- #

def load_membership(user_id: int, tenant_id: int) -> Optional[TenantContext]:
    """Return the user's active membership in ``tenant_id``, or ``None``.

    Only active memberships of active tenants are returned. A suspended
    membership or archived tenant resolves to ``None`` so the caller fails
    closed instead of honouring a stale grant.
    """
    if not user_id or not tenant_id:
        return None
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT t.id AS tenant_id, t.tenant_type, t.slug, t.name, t.status,
                   m.role, m.status AS member_status, m.user_id
            FROM qd_tenant_members m
            JOIN qd_tenants t ON t.id = m.tenant_id
            WHERE m.tenant_id = ? AND m.user_id = ?
            """,
            (int(tenant_id), int(user_id)),
        )
        row = cur.fetchone()
        cur.close()
    if not row:
        return None
    if str(row.get("status") or "") != "active":
        return None
    if str(row.get("member_status") or "") != "active":
        return None
    return TenantContext(
        tenant_id=int(row["tenant_id"]),
        tenant_type=str(row.get("tenant_type") or "team"),
        slug=str(row.get("slug") or ""),
        name=str(row.get("name") or ""),
        role=normalize_role(row.get("role")),
        user_id=int(row.get("user_id") or user_id),
        status="active",
    )


def load_personal_membership(user_id: int) -> Optional[TenantContext]:
    """Return the user's own personal tenant membership, if provisioned."""
    if not user_id:
        return None
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT t.id AS tenant_id
            FROM qd_tenants t
            JOIN qd_tenant_members m
              ON m.tenant_id = t.id AND m.user_id = t.billing_owner_user_id
            WHERE t.tenant_type = 'personal'
              AND t.status = 'active'
              AND t.billing_owner_user_id = ?
              AND m.status = 'active'
            """,
            (int(user_id),),
        )
        row = cur.fetchone()
        cur.close()
    if not row:
        return None
    return load_membership(user_id, int(row["tenant_id"]))


def list_memberships(user_id: int) -> list[TenantContext]:
    """Return every active membership of a user, personal first."""
    if not user_id:
        return []
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT t.id AS tenant_id, t.tenant_type, t.slug, t.name,
                   m.role, m.user_id
            FROM qd_tenant_members m
            JOIN qd_tenants t ON t.id = m.tenant_id
            WHERE m.user_id = ?
              AND m.status = 'active'
              AND t.status = 'active'
            ORDER BY (t.tenant_type = 'personal') DESC, m.id ASC
            """,
            (int(user_id),),
        )
        rows = cur.fetchall() or []
        cur.close()
    return [
        TenantContext(
            tenant_id=int(row["tenant_id"]),
            tenant_type=str(row.get("tenant_type") or "team"),
            slug=str(row.get("slug") or ""),
            name=str(row.get("name") or ""),
            role=normalize_role(row.get("role")),
            user_id=int(row.get("user_id") or user_id),
        )
        for row in rows
    ]


# --------------------------------------------------------------------------- #
# Binding
# --------------------------------------------------------------------------- #

@contextmanager
def bind_tenant_context(context: TenantContext) -> Iterator[TenantContext]:
    """Bind ``context`` for the enclosed block and restore the previous one."""
    previous = _load(None)
    _store(context)
    try:
        yield context
    finally:
        _store(previous)


def worker_context(user_id: int, tenant_id: Optional[int]) -> TenantContext:
    """Resolve the context a worker must bind before touching one row.

    A background job has no request, so it cannot inherit a tenant. It knows,
    however, which row it is working on. This turns ``(owner, row tenant)`` into
    a context: the row's own tenant when it has one, otherwise the owner's
    personal tenant (the row predates the migration).

    Raises :class:`MissingTenantContext` when neither resolves, so the job
    fails loudly instead of running unscoped.
    """
    try:
        owner = int(user_id or 0)
        tenant = int(tenant_id or 0)
    except (TypeError, ValueError):
        raise MissingTenantContext()
    if owner <= 0:
        raise MissingTenantContext()
    context = (
        load_membership(owner, tenant) if tenant > 0 else load_personal_membership(owner)
    )
    if context is None:
        raise MissingTenantContext()
    return context


@contextmanager
def bind_row_tenant(user_id: int, tenant_id: Optional[int]) -> Iterator[TenantContext]:
    """Bind :func:`worker_context` for the enclosed block."""
    with bind_tenant_context(worker_context(user_id, tenant_id)) as context:
        yield context


def requested_tenant_id() -> Optional[int]:
    """Return the tenant id selected by the request, if any.

    Accepted sources, in order: the ``X-Tenant-Id`` header (OAuth-style, used
    by API clients) and Flask's ``g`` when a middleware already parsed it.
    """
    if not has_request_context():
        return None
    raw = request.headers.get(TENANT_HEADER)
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise TenantForbidden("tenant.invalid_selection", code="tenant.invalid_request", status_code=400)
    return value if value > 0 else None


def resolve_context(user_id: int) -> Optional[TenantContext]:
    """Resolve the active tenant for ``user_id`` without mutating global state.

    Returns ``None`` when nothing can be resolved; callers that require a
    tenant must call :func:`require_tenant` instead of using a ``None`` result.
    """
    if not user_id:
        return None
    selected = requested_tenant_id()
    if selected:
        context = load_membership(int(user_id), int(selected))
        if context is None:
            # Do not reveal whether the tenant exists.
            raise TenantForbidden()
        return context
    return load_personal_membership(int(user_id))


def ensure_context(user_id: int) -> Optional[TenantContext]:
    """Bind the resolved tenant on ``g`` and return it (idempotent)."""
    existing = current_tenant()
    if existing is not None and int(existing.user_id) == int(user_id or 0):
        return existing
    context = resolve_context(user_id)
    _store(context)
    return context


def clear_context() -> None:
    _store(None)
