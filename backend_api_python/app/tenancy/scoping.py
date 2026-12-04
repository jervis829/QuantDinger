"""SQL scoping primitives shared by domain services.

Three visibility tiers exist while a domain is being migrated:

``TENANT``
    Rows created after the migration carry ``tenant_id`` and are visible to
    every active member of that tenant.

``LEGACY``
    Rows with ``tenant_id IS NULL`` were created before the tenant columns
    existed. They remain owned by their original ``user_id`` and are visible
    only to that user, through their personal tenant. Nothing is rewritten at
    upgrade time; a row is attributed when its owner next writes it.

``PRIVATE``
    Rows that must never be shared even inside a team, because the row itself
    is a *licence* (a marketplace purchase) or belongs to one person's session.
    They are matched on ``user_id`` alone, whatever their tenant says.

All three are exposed through :func:`scope` so a query gets its predicate and
its parameter tuple from **one call**. That removes the ordering hazard of
composing two kinds of placeholder in one statement: the tuple is guaranteed to
match the predicate it was built with.

Example::

    clause, params = scope("w")
    cur.execute(f"SELECT ... FROM qd_watchlist w WHERE {clause} AND w.asset_id = ?",
                (*params, asset_id))
"""
from __future__ import annotations

from dataclasses import dataclass

from app.tenancy.context import current_tenant_id, require_tenant
from app.tenancy.errors import MissingTenantContext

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

# Per-user only, independent of tenant: marketplace licences and session data.
PRIVATE_OWNED_ONLY = "({owner_col} = ?)"


def _qualify(alias: str, column: str) -> str:
    """Render ``alias.column`` for a code-constant identifier pair.

    Callers sometimes pass a pre-qualified column (``"w.user_id"``); both forms
    are accepted so existing call sites keep working.
    """
    column = str(column)
    if "." in column or not alias:
        return column
    return f"{alias}.{column}"


def tenant_predicate(
    tenant_column: str = "tenant_id",
    owner_column: str = "user_id",
    alias: str = "",
) -> str:
    """Return the shared-or-legacy ownership predicate.

    Identifiers are code constants, never user input. Prefer :func:`scope`,
    which also returns the matching parameters.
    """
    return TENANT_OR_LEGACY.format(
        tenant_col=_qualify(alias, tenant_column),
        owner_col=_qualify(alias, owner_column),
    )


def owner_predicate(owner_column: str = "user_id", alias: str = "") -> str:
    """Return the legacy-only predicate (visible to the owner, nobody else)."""
    return LEGACY_OWNED_ONLY.format(owner_col=_qualify(alias, owner_column))


def private_predicate(owner_column: str = "user_id", alias: str = "") -> str:
    """Return the per-user predicate used for licences and sessions."""
    return PRIVATE_OWNED_ONLY.format(owner_col=_qualify(alias, owner_column))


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


def private_params() -> tuple[int]:
    """Return ``(user_id,)`` for :func:`private_predicate`."""
    return (scoped_params()[1],)


@dataclass(frozen=True)
class ScopeClause:
    """A predicate plus exactly the parameters it needs, in positional order."""

    sql: str
    params: tuple

    def __iter__(self):
        """Allow ``clause, params = scope(...)`` at call sites."""
        yield self.sql
        yield self.params

    def with_params(self, *extra) -> tuple:
        """Return this clause's parameters followed by query-specific ones."""
        return (*self.params, *extra)


def scope(
    alias: str = "",
    *,
    tenant_column: str = "tenant_id",
    owner_column: str = "user_id",
) -> ScopeClause:
    """Return the shared-or-legacy predicate and its parameter tuple."""
    return ScopeClause(
        tenant_predicate(tenant_column, owner_column, alias=alias),
        scoped_params(),
    )


def private_scope(alias: str = "", *, owner_column: str = "user_id") -> ScopeClause:
    """Return the per-user-only predicate and its parameter tuple."""
    return ScopeClause(
        private_predicate(owner_column, alias=alias),
        private_params(),
    )


def tenant_scope_params(
    tenant_column: str = "tenant_id",
    owner_column: str = "user_id",
) -> tuple[str, tuple[int, int]]:
    """Deprecated convenience form; use :func:`scope`."""
    return tenant_predicate(tenant_column, owner_column), scoped_params()


def ownership_scope(
    user_id: int | None = None,
    alias: str = "",
    *,
    tenant_column: str = "tenant_id",
    owner_column: str = "user_id",
) -> ScopeClause:
    """Ownership predicate for domains that a worker also touches.

    Most services are only reachable from a request, so :func:`scope` - which
    insists on a tenant - is the right choice there. Strategy rows are
    different: the trading runtime reads and writes them from a worker that
    has no request context, and it already knows which owner it is acting
    for.

    The rule stays fail-closed. With a tenant active, the tenant predicate
    applies and teammates share the row. Without one, the predicate collapses
    to ``owner_column = user_id`` - the pre-tenancy rule, which is never wider
    than the tenant rule. If neither a tenant nor an owner is available the
    call raises :class:`MissingTenantContext` rather than returning every row.
    """
    if current_tenant_id() is not None:
        return scope(alias, tenant_column=tenant_column, owner_column=owner_column)
    if user_id is None:
        raise MissingTenantContext()
    return ScopeClause(
        owner_predicate(owner_column, alias=alias),
        (int(user_id),),
    )
