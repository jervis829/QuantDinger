"""Organization tenancy for QuantDinger.

Every authenticated user acts inside exactly one *active tenant* per request.
A tenant is either:

* ``personal`` - auto-provisioned container for a single user's private data.
  This preserves the historical "each row belongs to a user" behaviour.
* ``team`` - an organization with members, roles, invitations, and shared
  resources.

The non-negotiable rules (see ``docs/architecture/TENANCY.md``):

1. **Fail closed.** A data path that needs tenant ownership must raise
   :class:`app.tenancy.errors.MissingTenantContext` when no tenant is active.
   It must never fall back to "all data" or "any user".
2. **Tenant is authoritative, user is the actor.** Queries filter by
   ``tenant_id``; ``user_id`` records who acted.
3. **Platform admins are not implicit tenant members.** The ``qd_users.role``
   admin flag grants platform operations, not access to another tenant's data.
4. **Legacy rows are attributed, never orphaned.** The upgrade keeps
   ``tenant_id`` NULL-able; NULL means "not yet attributed" and stays visible
   only to the owning user through their personal tenant.
"""

from app.tenancy.errors import (
    MissingTenantContext,
    TenantError,
    TenantForbidden,
    TenantLimitExceeded,
    TenantNotFound,
    TenantValidationError,
)
from app.tenancy.context import (
    TenantContext,
    bind_tenant_context,
    current_tenant,
    current_tenant_id,
    require_tenant,
)
from app.tenancy.decorators import tenant_required
from app.tenancy.roles import (
    ASSIGNABLE_ROLES,
    PERM_MANAGE_BILLING,
    PERM_MANAGE_MEMBERS,
    PERM_MANAGE_TENANT,
    PERM_VIEW,
    PERM_WRITE,
    ROLE_PERMISSIONS,
    TENANT_ROLES,
    permissions_for_role,
    role_at_least,
)

__all__ = [
    "ASSIGNABLE_ROLES",
    "MissingTenantContext",
    "PERM_MANAGE_BILLING",
    "PERM_MANAGE_MEMBERS",
    "PERM_MANAGE_TENANT",
    "PERM_VIEW",
    "PERM_WRITE",
    "ROLE_PERMISSIONS",
    "TENANT_ROLES",
    "TenantContext",
    "TenantError",
    "TenantForbidden",
    "TenantLimitExceeded",
    "TenantNotFound",
    "TenantValidationError",
    "bind_tenant_context",
    "current_tenant",
    "current_tenant_id",
    "permissions_for_role",
    "require_tenant",
    "role_at_least",
    "tenant_required",
]
