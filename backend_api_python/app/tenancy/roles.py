"""Tenant roles and the capability bits they grant.

``qd_tenant_members.role`` is the authoritative permission source. The
``permissions`` integer column caches the resolved bitmask so audit records can
show what a member could do at the time an action happened.

Roles are intentionally few. Organization need for finer control is expressed
as new capabilities on an existing role, not as new roles, until a real use
case appears.
"""
from __future__ import annotations

PERM_VIEW = 1 << 0            # read shared resources
PERM_WRITE = 1 << 1           # create/modify shared resources
PERM_MANAGE_MEMBERS = 1 << 2  # invite, change role, remove members
PERM_MANAGE_BILLING = 1 << 3  # organization-level billing/plan changes
PERM_MANAGE_TENANT = 1 << 4   # rename, transfer ownership, delete tenant

TENANT_ROLES = ("owner", "admin", "member", "viewer")

# Roles that an invitation or a membership edit may assign. Ownership moves
# only through an explicit transfer operation (step 7), never via invite.
ASSIGNABLE_ROLES = ("admin", "member", "viewer")

ROLE_PERMISSIONS = {
    "owner": PERM_VIEW | PERM_WRITE | PERM_MANAGE_MEMBERS | PERM_MANAGE_BILLING | PERM_MANAGE_TENANT,
    "admin": PERM_VIEW | PERM_WRITE | PERM_MANAGE_MEMBERS,
    "member": PERM_VIEW | PERM_WRITE,
    "viewer": PERM_VIEW,
}

# Higher is more privileged. Used to stop a member from editing a peer or
# superior, and to require equal-or-higher role for role changes.
_ROLE_RANK = {"viewer": 0, "member": 10, "admin": 20, "owner": 30}


def normalize_role(role: str | None) -> str:
    value = str(role or "").strip().lower()
    return value if value in TENANT_ROLES else "viewer"


def permissions_for_role(role: str | None) -> int:
    return int(ROLE_PERMISSIONS.get(normalize_role(role), PERM_VIEW))


def role_rank(role: str | None) -> int:
    return int(_ROLE_RANK.get(normalize_role(role), 0))


def role_at_least(role: str | None, minimum: str) -> bool:
    """Return whether ``role`` ranks at or above ``minimum``."""
    return role_rank(role) >= role_rank(minimum)


def has_permission(permissions: int, permission: int) -> bool:
    return (int(permissions or 0) & int(permission)) == int(permission)
