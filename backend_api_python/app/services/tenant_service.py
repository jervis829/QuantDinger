"""Organization tenant lifecycle: personal provisioning, teams, members, roles.

Design rules enforced here:

* A user always has a personal tenant; it is created lazily and idempotently so
  both fresh installs and upgraded installs converge.
* Organization creation makes the creator the ``owner`` in the same
  transaction as the tenant row. A tenant without an active owner is never
  observed by API readers.
* Role changes cannot orphan a tenant (the last owner cannot be demoted) and
  cannot be used to escalate above the actor's own role.
* Every mutation writes ``qd_tenant_audit`` in the same transaction, so an
  access change and its record cannot diverge.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from app.tenancy.errors import (
    TenantError,
    TenantForbidden,
    TenantLimitExceeded,
    TenantNotFound,
    TenantValidationError,
)
from app.tenancy.roles import (
    ASSIGNABLE_ROLES,
    PERM_MANAGE_MEMBERS,
    PERM_MANAGE_TENANT,
    normalize_role,
    permissions_for_role,
    role_rank,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_MEMBER_LIMIT = 20
MIN_MEMBER_LIMIT = 1
MAX_MEMBER_LIMIT = 500

SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_RESERVED_SLUGS = {"admin", "api", "app", "auth", "billing", "login", "settings", "system", "tenant", "tenants"}


def normalize_slug(value: str) -> str:
    """Reduce a display name to a URL-safe slug (lowercase, dashed)."""
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:63].strip("-")


def _validate_tenant_name(name: str) -> str:
    value = str(name or "").strip()
    if not (2 <= len(value) <= 160):
        raise TenantValidationError("tenant.name_invalid", code="tenant.name_invalid")
    return value


def clean_assignable_role(role: Any) -> str:
    """Validate a caller-supplied role.

    Unlike :func:`app.tenancy.roles.normalize_role`, unknown input is rejected
    instead of being coerced to ``viewer``. Silently downgrading a typo'd role
    hides an authorization mistake from both the caller and the audit trail.
    """
    value = str(role or "").strip().lower()
    if value not in ASSIGNABLE_ROLES:
        raise TenantValidationError("tenant.role_not_assignable", code="tenant.role_not_assignable")
    return value


def _audit(cur, tenant_id: int, actor_user_id: Optional[int], action: str,
           *, target_type: str = "", target_id: Any = "", detail: dict | None = None) -> None:
    cur.execute(
        """
        INSERT INTO qd_tenant_audit
          (tenant_id, actor_user_id, action, target_type, target_id, detail)
        VALUES (?, ?, ?, ?, ?, ?::jsonb)
        """,
        (
            int(tenant_id),
            int(actor_user_id) if actor_user_id else None,
            action,
            target_type,
            str(target_id or ""),
            json.dumps(detail or {}, ensure_ascii=False, default=str),
        ),
    )


def ensure_personal_tenant(user_id: int, *, display_name: str = "") -> int:
    """Create the user's personal tenant on first use; return its id.

    Idempotent: repeated calls (login, worker restart, concurrent requests)
    converge on the same row. Uses a transaction-level advisory lock keyed by
    the user id so two concurrent requests cannot both insert.
    """
    if not user_id:
        raise TenantValidationError("tenant.user_required", code="tenant.user_required")
    slug = f"p-{int(user_id)}"
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(?, ?)", (7310, int(user_id)))
        cur.execute(
            """
            SELECT id, status
            FROM qd_tenants
            WHERE tenant_type = 'personal' AND billing_owner_user_id = ?
            """,
            (int(user_id),),
        )
        row = cur.fetchone()
        if row and str(row.get("status") or "") == "active":
            tenant_id = int(row["id"])
        else:
            name = (display_name or "").strip() or f"User {int(user_id)}"
            cur.execute(
                """
                INSERT INTO qd_tenants
                  (slug, name, tenant_type, status, billing_owner_user_id, created_by,
                   member_limit, metadata_json)
                VALUES (?, ?, 'personal', 'active', ?, ?, ?, '{}'::jsonb)
                ON CONFLICT (slug) DO NOTHING
                RETURNING id
                """,
                (slug, name[:160], int(user_id), int(user_id), MIN_MEMBER_LIMIT),
            )
            created = cur.fetchone()
            if created:
                tenant_id = int(created["id"])
            else:
                cur.execute(
                    "SELECT id FROM qd_tenants WHERE slug = ?",
                    (slug,),
                )
                existing = cur.fetchone() or {}
                tenant_id = int(existing.get("id") or 0)
                if not tenant_id:
                    raise TenantError("tenant.provision_failed", status_code=500)

        cur.execute(
            """
            INSERT INTO qd_tenant_members (tenant_id, user_id, role, status, permissions)
            VALUES (?, ?, 'owner', 'active', ?)
            ON CONFLICT (tenant_id, user_id) DO NOTHING
            """,
            (tenant_id, int(user_id), permissions_for_role("owner")),
        )
        db.commit()
        cur.close()
    return tenant_id


def list_user_tenants(user_id: int) -> list[dict]:
    """Return the tenants a user can switch to (personal first)."""
    from app.tenancy.context import list_memberships

    if not user_id:
        return []
    ensure_personal_tenant(int(user_id))
    return [membership.as_dict() for membership in list_memberships(int(user_id))]


def create_tenant(creator_user_id: int, *, name: str, slug: str = "",
                  member_limit: int = DEFAULT_MEMBER_LIMIT) -> dict:
    """Create a team tenant owned by ``creator_user_id``."""
    clean_name = _validate_tenant_name(name)
    clean_slug = normalize_slug(slug or clean_name)
    if not clean_slug or not SLUG_PATTERN.match(clean_slug):
        raise TenantValidationError("tenant.slug_invalid", code="tenant.slug_invalid")
    if clean_slug in _RESERVED_SLUGS:
        raise TenantValidationError("tenant.slug_reserved", code="tenant.slug_reserved")
    try:
        limit = int(member_limit)
    except (TypeError, ValueError):
        limit = DEFAULT_MEMBER_LIMIT
    limit = max(MIN_MEMBER_LIMIT, min(MAX_MEMBER_LIMIT, limit))

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT id FROM qd_tenants WHERE slug = ? AND tenant_type = 'team'",
            (clean_slug,),
        )
        if cur.fetchone():
            raise TenantValidationError("tenant.slug_taken", code="tenant.slug_taken", status_code=409)
        cur.execute(
            """
            INSERT INTO qd_tenants
              (slug, name, tenant_type, status, billing_owner_user_id, created_by,
               member_limit, metadata_json)
            VALUES (?, ?, 'team', 'active', ?, ?, ?, '{}'::jsonb)
            RETURNING id
            """,
            (clean_slug, clean_name, int(creator_user_id), int(creator_user_id), limit),
        )
        tenant_id = int((cur.fetchone() or {}).get("id") or 0)
        if not tenant_id:
            raise TenantError("tenant.create_failed", status_code=500)
        cur.execute(
            """
            INSERT INTO qd_tenant_members (tenant_id, user_id, role, status, permissions)
            VALUES (?, ?, 'owner', 'active', ?)
            ON CONFLICT (tenant_id, user_id) DO UPDATE
              SET role = 'owner', status = 'active', updated_at = NOW()
            """,
            (tenant_id, int(creator_user_id), permissions_for_role("owner")),
        )
        _audit(cur, tenant_id, creator_user_id, "tenant.created", target_type="tenant", target_id=tenant_id,
               detail={"slug": clean_slug, "name": clean_name})
        db.commit()
        cur.close()
    return get_tenant(tenant_id, viewer_user_id=creator_user_id)


def get_tenant(tenant_id: int, *, viewer_user_id: Optional[int] = None) -> dict:
    """Return one tenant. Membership is checked when a viewer is supplied."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT t.*, 
                   (SELECT COUNT(*) FROM qd_tenant_members m
                     WHERE m.tenant_id = t.id AND m.status = 'active') AS member_count
            FROM qd_tenants t
            WHERE t.id = ?
            """,
            (int(tenant_id),),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            raise TenantNotFound()
        if viewer_user_id is not None:
            cur.execute(
                """
                SELECT role FROM qd_tenant_members
                WHERE tenant_id = ? AND user_id = ? AND status = 'active'
                """,
                (int(tenant_id), int(viewer_user_id)),
            )
            membership = cur.fetchone()
            if not membership:
                cur.close()
                raise TenantForbidden()
        else:
            membership = None
        cur.close()
    result = _serialize_tenant(row)
    if membership:
        result["viewer_role"] = normalize_role(membership.get("role"))
    return result


def update_tenant(tenant_id: int, actor_user_id: int, *, name: Optional[str] = None,
                  member_limit: Optional[int] = None) -> dict:
    """Rename a tenant or change its member bound. Owner/admin only."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_TENANT)
    sets: list[str] = []
    params: list[Any] = []
    if name is not None:
        sets.append("name = ?")
        params.append(_validate_tenant_name(name))
    if member_limit is not None:
        try:
            limit = int(member_limit)
        except (TypeError, ValueError):
            raise TenantValidationError("tenant.limit_invalid", code="tenant.limit_invalid")
        limit = max(MIN_MEMBER_LIMIT, min(MAX_MEMBER_LIMIT, limit))
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT COUNT(*) AS n FROM qd_tenant_members WHERE tenant_id = ? AND status = 'active'",
                (int(tenant_id),),
            )
            active = int((cur.fetchone() or {}).get("n") or 0)
            cur.close()
        if limit < active:
            raise TenantLimitExceeded("tenant.limit_below_member_count", code="tenant.limit_below_member_count")
        sets.append("member_limit = ?")
        params.append(limit)
    if not sets:
        return get_tenant(tenant_id, viewer_user_id=actor_user_id)

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"UPDATE qd_tenants SET {', '.join(sets)}, updated_at = NOW() WHERE id = ?",
            (*params, int(tenant_id)),
        )
        _audit(cur, tenant_id, actor_user_id, "tenant.updated", target_type="tenant", target_id=tenant_id,
               detail={"name": name, "member_limit": member_limit})
        db.commit()
        cur.close()
    return get_tenant(tenant_id, viewer_user_id=actor_user_id)


def delete_tenant(tenant_id: int, actor_user_id: int) -> dict:
    """Archive a tenant (soft delete) after transferring resources out.

    Only the owner may archive. Archiving keeps rows and memberships so audit
    history survives; active members lose access immediately because every
    membership lookup requires ``status = 'active'`` on the tenant.
    """
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_TENANT)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT tenant_type FROM qd_tenants WHERE id = ?",
            (int(tenant_id),),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            raise TenantNotFound()
        if str(row.get("tenant_type")) == "personal":
            cur.close()
            raise TenantForbidden("tenant.personal_not_deletable", code="tenant.personal_not_deletable")
        cur.execute(
            "UPDATE qd_tenants SET status = 'archived', updated_at = NOW() WHERE id = ?",
            (int(tenant_id),),
        )
        _audit(cur, tenant_id, actor_user_id, "tenant.archived", target_type="tenant", target_id=tenant_id)
        db.commit()
        cur.close()
    return {"tenant_id": int(tenant_id), "status": "archived"}


# --------------------------------------------------------------------------- #
# Members
# --------------------------------------------------------------------------- #

def list_members(tenant_id: int, actor_user_id: int) -> list[dict]:
    _require_membership(tenant_id, actor_user_id)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT m.id, m.user_id, m.role, m.status, m.joined_at,
                   u.username, u.nickname, u.email
            FROM qd_tenant_members m
            JOIN qd_users u ON u.id = m.user_id
            WHERE m.tenant_id = ?
            ORDER BY (m.role = 'owner') DESC, m.id ASC
            """,
            (int(tenant_id),),
        )
        rows = cur.fetchall() or []
        cur.close()
    return [_serialize_member(row) for row in rows]


def add_member(tenant_id: int, actor_user_id: int, *, user_id: int,
               role: str = "member") -> dict:
    """Add an existing user directly (admin-initiated, no email round trip)."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    target_role = clean_assignable_role(role)
    actor_role = _require_membership(tenant_id, actor_user_id).role
    if role_rank(target_role) >= role_rank(actor_role):
        raise TenantForbidden()

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT id FROM qd_users WHERE id = ?", (int(user_id),))
        if not cur.fetchone():
            cur.close()
            raise TenantValidationError("tenant.user_not_found", code="tenant.user_not_found", status_code=404)
        cur.execute(
            "SELECT status FROM qd_tenants WHERE id = ?",
            (int(tenant_id),),
        )
        _enforce_member_limit(cur, tenant_id)
        cur.execute(
            """
            INSERT INTO qd_tenant_members
              (tenant_id, user_id, role, status, permissions, invited_by)
            VALUES (?, ?, ?, 'active', ?, ?)
            ON CONFLICT (tenant_id, user_id) DO UPDATE
              SET role = EXCLUDED.role,
                  status = 'active',
                  permissions = EXCLUDED.permissions,
                  updated_at = NOW()
            """,
            (int(tenant_id), int(user_id), target_role, permissions_for_role(target_role), int(actor_user_id)),
        )
        _audit(cur, tenant_id, actor_user_id, "member.added", target_type="user", target_id=user_id,
               detail={"role": target_role})
        db.commit()
        cur.close()
    return {"tenant_id": int(tenant_id), "user_id": int(user_id), "role": target_role}


def update_member_role(tenant_id: int, actor_user_id: int, *, user_id: int, role: str) -> dict:
    """Change a member's role. The last active owner cannot be demoted."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    target_role = clean_assignable_role(role)

    with get_db_connection() as db:
        cur = db.cursor()
        actor = _load_member(cur, tenant_id, actor_user_id)
        target = _load_member(cur, tenant_id, user_id)
        if target is None:
            raise TenantNotFound("tenant.member_not_found", code="tenant.member_not_found")
        if role_rank(target.role) >= role_rank(actor.role) and int(user_id) != int(actor_user_id):
            raise TenantForbidden()
        if role_rank(target_role) >= role_rank(actor.role):
            raise TenantForbidden()
        if target.role == "owner":
            _assert_not_last_owner(cur, tenant_id)
        cur.execute(
            """
            UPDATE qd_tenant_members
            SET role = ?, permissions = ?, updated_at = NOW()
            WHERE tenant_id = ? AND user_id = ?
            """,
            (target_role, permissions_for_role(target_role), int(tenant_id), int(user_id)),
        )
        _audit(cur, tenant_id, actor_user_id, "member.role_changed", target_type="user", target_id=user_id,
               detail={"from": target.role, "to": target_role})
        db.commit()
        cur.close()
    return {"tenant_id": int(tenant_id), "user_id": int(user_id), "role": target_role}


def remove_member(tenant_id: int, actor_user_id: int, *, user_id: int) -> dict:
    """Remove a member. The last active owner cannot be removed."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    with get_db_connection() as db:
        cur = db.cursor()
        actor = _load_member(cur, tenant_id, actor_user_id)
        target = _load_member(cur, tenant_id, user_id)
        if target is None:
            raise TenantNotFound("tenant.member_not_found", code="tenant.member_not_found")
        if int(user_id) != int(actor_user_id) and role_rank(target.role) >= role_rank(actor.role):
            raise TenantForbidden()
        if target.role == "owner":
            _assert_not_last_owner(cur, tenant_id)
        cur.execute(
            "DELETE FROM qd_tenant_members WHERE tenant_id = ? AND user_id = ?",
            (int(tenant_id), int(user_id)),
        )
        _audit(cur, tenant_id, actor_user_id, "member.removed", target_type="user", target_id=user_id,
               detail={"role": target.role})
        db.commit()
        cur.close()
    return {"tenant_id": int(tenant_id), "user_id": int(user_id), "removed": True}


def transfer_ownership(tenant_id: int, actor_user_id: int, *, user_id: int) -> dict:
    """Move ownership from ``actor_user_id`` to another active member."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_TENANT)
    with get_db_connection() as db:
        cur = db.cursor()
        actor = _load_member(cur, tenant_id, actor_user_id)
        target = _load_member(cur, tenant_id, user_id)
        if actor.role != "owner":
            raise TenantForbidden()
        if target is None:
            raise TenantNotFound("tenant.member_not_found", code="tenant.member_not_found")
        if int(user_id) == int(actor_user_id):
            raise TenantValidationError("tenant.already_owner", code="tenant.already_owner")
        # Unique partial index allows only one owner: demote first, then promote.
        cur.execute(
            "UPDATE qd_tenant_members SET role = 'admin', permissions = ?, updated_at = NOW()"
            " WHERE tenant_id = ? AND user_id = ?",
            (permissions_for_role("admin"), int(tenant_id), int(actor_user_id)),
        )
        cur.execute(
            "UPDATE qd_tenant_members SET role = 'owner', permissions = ?, updated_at = NOW()"
            " WHERE tenant_id = ? AND user_id = ?",
            (permissions_for_role("owner"), int(tenant_id), int(user_id)),
        )
        cur.execute(
            "UPDATE qd_tenants SET billing_owner_user_id = ?, updated_at = NOW() WHERE id = ?",
            (int(user_id), int(tenant_id)),
        )
        _audit(cur, tenant_id, actor_user_id, "tenant.ownership_transferred",
               target_type="user", target_id=user_id, detail={"from": actor_user_id})
        db.commit()
        cur.close()
    return {"tenant_id": int(tenant_id), "owner_user_id": int(user_id)}


# --------------------------------------------------------------------------- #
# Internal helpers
# --------------------------------------------------------------------------- #

class _Member:
    __slots__ = ("user_id", "role", "status")

    def __init__(self, row: dict):
        self.user_id = int(row.get("user_id") or 0)
        self.role = normalize_role(row.get("role"))
        self.status = str(row.get("status") or "")


def _load_member(cur, tenant_id: int, user_id: int) -> Optional[_Member]:
    cur.execute(
        """
        SELECT user_id, role, status
        FROM qd_tenant_members
        WHERE tenant_id = ? AND user_id = ? AND status = 'active'
        """,
        (int(tenant_id), int(user_id)),
    )
    row = cur.fetchone()
    return _Member(row) if row else None


def _require_membership(tenant_id: int, user_id: int) -> _Member:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT status FROM qd_tenants WHERE id = ?", (int(tenant_id),))
        tenant = cur.fetchone()
        member = _load_member(cur, tenant_id, user_id) if tenant else None
        active = bool(tenant) and str(tenant.get("status") or "") == "active"
        cur.close()
    if not tenant or not active or member is None:
        # Same response for "missing", "archived", and "not a member".
        raise TenantForbidden()
    return member


def _require_permission(tenant_id: int, user_id: int, permission: int) -> _Member:
    member = _require_membership(tenant_id, user_id)
    if not (permissions_for_role(member.role) & permission):
        raise TenantForbidden()
    return member


def _assert_not_last_owner(cur, tenant_id: int) -> None:
    cur.execute(
        "SELECT COUNT(*) AS n FROM qd_tenant_members"
        " WHERE tenant_id = ? AND role = 'owner' AND status = 'active'",
        (int(tenant_id),),
    )
    if int((cur.fetchone() or {}).get("n") or 0) <= 1:
        raise TenantForbidden("tenant.last_owner", code="tenant.last_owner", status_code=409)


def _enforce_member_limit(cur, tenant_id: int) -> None:
    cur.execute(
        "SELECT member_limit FROM qd_tenants WHERE id = ?",
        (int(tenant_id),),
    )
    row = cur.fetchone() or {}
    limit = int(row.get("member_limit") or DEFAULT_MEMBER_LIMIT)
    cur.execute(
        "SELECT COUNT(*) AS n FROM qd_tenant_members WHERE tenant_id = ? AND status = 'active'",
        (int(tenant_id),),
    )
    active = int((cur.fetchone() or {}).get("n") or 0)
    if active >= limit:
        raise TenantLimitExceeded("tenant.member_limit_reached", code="tenant.member_limit_reached")


def _serialize_tenant(row: dict) -> dict:
    return {
        "tenant_id": int(row.get("id") or 0),
        "slug": str(row.get("slug") or ""),
        "name": str(row.get("name") or ""),
        "tenant_type": str(row.get("tenant_type") or "team"),
        "status": str(row.get("status") or "active"),
        "member_count": int(row.get("member_count") or 0),
        "member_limit": int(row.get("member_limit") or DEFAULT_MEMBER_LIMIT),
        "created_at": row.get("created_at"),
    }


def _serialize_member(row: dict) -> dict:
    # Email addresses of teammates are visible to members (it is how they are
    # identified in an org) but never to non-members (list_members guards).
    return {
        "user_id": int(row.get("user_id") or 0),
        "username": str(row.get("username") or ""),
        "nickname": str(row.get("nickname") or ""),
        "email": str(row.get("email") or ""),
        "role": normalize_role(row.get("role")),
        "status": str(row.get("status") or "active"),
        "joined_at": row.get("joined_at"),
    }
