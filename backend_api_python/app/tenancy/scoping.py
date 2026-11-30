"""SQL scoping primitives shared by domain services.

Two visibility tiers exist while a domain is being migrated:

``TENANT``
    Rows created after the migration carry ``tenant_id`` and are visible to
    every active member of that tenant.

``LEGACY``
    Rows with ``tenant_id IS NULL`` were created before the tenant columns
    existed. They remain owned by their original ``user_id`` and are visible
    only to that user, through their personal tenant. Nothing is rewritten at
    upgrade time; a row is attributed when its owner next writes it.

Both tiers are expressed as one predicate so a single query cannot accidentally
apply only one of them::

    WHERE (...tenant predicate...) AND qd_watchlist.asset_id = ?

Callers pass ``scoped_params()`` in the same order as the placeholders appear.
"""
from __future__ import annotations

from app.tenancy.context import require_tenant

# `?` placeholders are converted to `%s` by PostgresCursor, matching the rest
# of the codebase.
TENANT_OR_LEGACY = (
    "({tenant_col} = ?"
    " OR ({tenant_col} IS NULL AND {owner_col} = ?))"
)

# Legacy-only view, for rows a migration deliberately left unattributed and
# that must never be shown to teammates (private per-user data such as
# credentials or billing receipts).
LEGACY_OWNED_ONLY = "({owner_col} = ?)"


def tenant_predicate(tenant_column: str = "tenant_id", owner_column: str = "user_id") -> str:
    """Return the shared-or-legacy ownership predicate.

    Identifiers are code constants, never user input.
    """
    return TENANT_OR_LEGACY.format(tenant_col=tenant_column, owner_col=owner_column)


def owner_predicate(owner_column: str = "user_id") -> str:
    return LEGACY_OWNED_ONLY.format(owner_col=owner_column)


def scoped_params() -> tuple[int, int]:
    """Return ``(tenant_id, user_id)`` for :func:`tenant_predicate`.

    Raises :class:`app.tenancy.errors.MissingTenantContext` when no tenant is
    active, so a missing context can never degrade into an unscoped query.
    """
    from flask import g, has_app_context

    context = require_tenant()
    user_id = getattr(g, "user_id", None) if has_app_context() else None
    if not user_id:
        user_id = context.user_id
    return int(context.tenant_id), int(user_id)


def tenant_scope_params(tenant_column: str = "tenant_id", owner_column: str = "user_id") -> tuple[str, tuple[int, int]]:
    """Convenience: return both the predicate and its parameters."""
    return tenant_predicate(tenant_column, owner_column), scoped_params()
