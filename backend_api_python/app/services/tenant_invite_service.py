"""Tenant invitations: issue, resend, revoke, accept, expire.

Security properties:

* Only a SHA-256 hash of the accept token is stored. The plaintext is returned
  once by :func:`create_invite` and stored by :func:`accept_invite`'s caller;
  it is never written to logs or to the audit table.
* An invitation is bound to one normalized email address. Acceptance requires
  the signed-in user's verified account email to match, so a forwarded token
  cannot be redeemed by a different account.
* Pending invitations count against the tenant's member limit at issue time so
  a tenant cannot over-issue seats and then fail every acceptance.
* Expired invitations are marked by :func:`expire_pending_invites`, which the
  maintenance task runs; acceptance also re-checks ``expires_at`` so a stale
  sweep cannot widen the window.
"""
from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.tenancy.errors import (
    TenantForbidden,
    TenantLimitExceeded,
    TenantNotFound,
    TenantValidationError,
)
from app.tenancy.roles import ASSIGNABLE_ROLES, PERM_MANAGE_MEMBERS, normalize_role, permissions_for_role, role_rank
from app.services.tenant_service import (
    _audit,
    _load_member,
    _require_permission,
    clean_assignable_role,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_INVITE_TTL_HOURS = 72
MAX_INVITE_TTL_HOURS = 24 * 30
RESEND_COOLDOWN_SECONDS = 60


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    value = str(email or "").strip().lower()
    if "@" not in value or len(value) > 320 or value.startswith("@") or value.endswith("@"):
        raise TenantValidationError("tenant.email_invalid", code="tenant.email_invalid")
    return value


def _ttl_hours() -> int:
    try:
        configured = int(os.getenv("TENANT_INVITE_TTL_HOURS", str(DEFAULT_INVITE_TTL_HOURS)))
    except (TypeError, ValueError):
        configured = DEFAULT_INVITE_TTL_HOURS
    return max(1, min(MAX_INVITE_TTL_HOURS, configured))


def create_invite(tenant_id: int, actor_user_id: int, *, email: str, role: str = "member",
                  send: bool = True) -> dict:
    """Create a pending invitation. Returns the plaintext token exactly once."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    target_email = normalize_email(email)
    target_role = clean_assignable_role(role)

    token = secrets.token_urlsafe(32)
    expires_at = _now() + timedelta(hours=_ttl_hours())

    with get_db_connection() as db:
        cur = db.cursor()
        actor = _load_member(cur, tenant_id, actor_user_id)
        if actor is None:
            raise TenantForbidden()
        if role_rank(target_role) >= role_rank(actor.role):
            raise TenantForbidden()

        # Already a member? Do not create a duplicate seat.
        cur.execute(
            """
            SELECT m.user_id, m.status
            FROM qd_tenant_members m
            JOIN qd_users u ON u.id = m.user_id
            WHERE m.tenant_id = ? AND lower(u.email) = ?
            """,
            (int(tenant_id), target_email),
        )
        existing_member = cur.fetchone()
        if existing_member and str(existing_member.get("status")) == "active":
            raise TenantValidationError("tenant.already_member", code="tenant.already_member", status_code=409)

        cur.execute(
            "SELECT member_limit, status FROM qd_tenants WHERE id = ?",
            (int(tenant_id),),
        )
        tenant_row = cur.fetchone() or {}
        if str(tenant_row.get("status") or "") != "active":
            raise TenantNotFound()
        limit = int(tenant_row.get("member_limit") or 20)
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_tenant_members WHERE tenant_id = ? AND status = 'active'",
            (int(tenant_id),),
        )
        active = int((cur.fetchone() or {}).get("n") or 0)
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_tenant_invites WHERE tenant_id = ? AND status = 'pending'",
            (int(tenant_id),),
        )
        pending = int((cur.fetchone() or {}).get("n") or 0)
        if active + pending >= limit:
            raise TenantLimitExceeded("tenant.member_limit_reached", code="tenant.member_limit_reached")

        # Replace an older pending invitation for the same address.
        cur.execute(
            """
            UPDATE qd_tenant_invites
            SET status = 'revoked', revoked_at = NOW(), updated_at = NOW()
            WHERE tenant_id = ? AND lower(email) = ? AND status = 'pending'
            """,
            (int(tenant_id), target_email),
        )
        cur.execute(
            """
            INSERT INTO qd_tenant_invites
              (tenant_id, email, role, token_hash, invited_by, status, expires_at, last_sent_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            RETURNING id
            """,
            (int(tenant_id), target_email, target_role, _hash_token(token),
             int(actor_user_id), expires_at, _now()),
        )
        invite_id = int((cur.fetchone() or {}).get("id") or 0)
        _audit(cur, tenant_id, actor_user_id, "invite.created", target_type="invite", target_id=invite_id,
               detail={"email_domain": target_email.rsplit("@", 1)[-1], "role": target_role})
        db.commit()
        cur.close()

    delivered, delivery_error = False, ""
    if send:
        delivered, delivery_error = _send_invite_email(tenant_id, target_email, token)

    return {
        "invite_id": invite_id,
        "tenant_id": int(tenant_id),
        "email": target_email,
        "role": target_role,
        "expires_at": expires_at,
        "token": token,
        "email_sent": delivered,
        "email_error": delivery_error,
    }


def list_invites(tenant_id: int, actor_user_id: int) -> list[dict]:
    """List invitations. Pending first; tokens are never returned."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, email, role, status, expires_at, created_at, accepted_at,
                   revoked_at, send_count
            FROM qd_tenant_invites
            WHERE tenant_id = ?
            ORDER BY (status = 'pending') DESC, id DESC
            LIMIT 200
            """,
            (int(tenant_id),),
        )
        rows = cur.fetchall() or []
        cur.close()
    return [
        {
            "invite_id": int(row.get("id") or 0),
            "email": str(row.get("email") or ""),
            "role": normalize_role(row.get("role")),
            "status": str(row.get("status") or "pending"),
            "expires_at": row.get("expires_at"),
            "created_at": row.get("created_at"),
            "accepted_at": row.get("accepted_at"),
            "revoked_at": row.get("revoked_at"),
            "send_count": int(row.get("send_count") or 0),
        }
        for row in rows
    ]


def revoke_invite(tenant_id: int, actor_user_id: int, *, invite_id: int) -> dict:
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            UPDATE qd_tenant_invites
            SET status = 'revoked', revoked_at = NOW(), updated_at = NOW()
            WHERE id = ? AND tenant_id = ? AND status = 'pending'
            RETURNING id
            """,
            (int(invite_id), int(tenant_id)),
        )
        revoked = cur.fetchone()
        if not revoked:
            cur.close()
            raise TenantNotFound("tenant.invite_not_found", code="tenant.invite_not_found")
        _audit(cur, tenant_id, actor_user_id, "invite.revoked", target_type="invite", target_id=invite_id)
        db.commit()
        cur.close()
    return {"invite_id": int(invite_id), "status": "revoked"}


def resend_invite(tenant_id: int, actor_user_id: int, *, invite_id: int, send: bool = True) -> dict:
    """Rotate the token of a pending invitation and email it again."""
    _require_permission(tenant_id, actor_user_id, PERM_MANAGE_MEMBERS)
    token = secrets.token_urlsafe(32)
    expires_at = _now() + timedelta(hours=_ttl_hours())

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, email, last_sent_at
            FROM qd_tenant_invites
            WHERE id = ? AND tenant_id = ? AND status = 'pending'
            """,
            (int(invite_id), int(tenant_id)),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            raise TenantNotFound("tenant.invite_not_found", code="tenant.invite_not_found")
        last_sent = row.get("last_sent_at")
        if last_sent and (_now() - _as_naive(last_sent)).total_seconds() < RESEND_COOLDOWN_SECONDS:
            cur.close()
            raise TenantLimitExceeded("tenant.invite_resend_too_soon", code="tenant.invite_resend_too_soon")
        cur.execute(
            """
            UPDATE qd_tenant_invites
            SET token_hash = ?, expires_at = ?, last_sent_at = NOW(),
                send_count = send_count + 1, updated_at = NOW()
            WHERE id = ? AND tenant_id = ? AND status = 'pending'
            """,
            (_hash_token(token), expires_at, int(invite_id), int(tenant_id)),
        )
        _audit(cur, tenant_id, actor_user_id, "invite.resent", target_type="invite", target_id=invite_id)
        db.commit()
        cur.close()

    delivered, error = (False, "")
    if send:
        delivered, error = _send_invite_email(tenant_id, str(row.get("email") or ""), token)
    return {
        "invite_id": int(invite_id),
        "email": str(row.get("email") or ""),
        "expires_at": expires_at,
        "token": token,
        "email_sent": delivered,
        "email_error": error,
    }


def accept_invite(user_id: int, token: str) -> dict:
    """Redeem an invitation for the signed-in user.

    Fails closed on: unknown/consumed token, expired invitation, revoked
    invitation, archived tenant, email mismatch, and a full tenant.
    """
    raw = str(token or "").strip()
    if not raw:
        raise TenantValidationError("tenant.invite_token_required", code="tenant.invite_token_required")
    token_hash = _hash_token(raw)

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT i.id AS invite_id, i.tenant_id, i.email, i.role, i.status,
                   i.expires_at, i.invited_by, t.status AS tenant_status, t.member_limit
            FROM qd_tenant_invites i
            JOIN qd_tenants t ON t.id = i.tenant_id
            WHERE i.token_hash = ?
            FOR UPDATE OF i
            """,
            (token_hash,),
        )
        invite = cur.fetchone()
        if not invite or str(invite.get("status")) != "pending":
            cur.close()
            raise TenantNotFound("tenant.invite_invalid", code="tenant.invite_invalid")
        if str(invite.get("tenant_status") or "") != "active":
            cur.close()
            raise TenantNotFound("tenant.invite_invalid", code="tenant.invite_invalid")
        if _as_naive(invite.get("expires_at")) <= _now():
            cur.execute(
                "UPDATE qd_tenant_invites SET status = 'expired', updated_at = NOW() WHERE id = ?",
                (int(invite["invite_id"]),),
            )
            db.commit()
            cur.close()
            raise TenantValidationError("tenant.invite_expired", code="tenant.invite_expired", status_code=410)

        cur.execute("SELECT lower(COALESCE(email, '')) AS email FROM qd_users WHERE id = ?", (int(user_id),))
        user_row = cur.fetchone() or {}
        user_email = str(user_row.get("email") or "").strip().lower()
        if user_email != str(invite.get("email") or "").strip().lower():
            cur.close()
            raise TenantForbidden()

        tenant_id = int(invite["tenant_id"])
        role = normalize_role(invite.get("role"))
        if role not in ASSIGNABLE_ROLES:
            cur.close()
            raise TenantValidationError("tenant.role_not_assignable", code="tenant.role_not_assignable")

        existing = _load_member(cur, tenant_id, int(user_id))
        if existing is not None:
            # Idempotent acceptance: the seat is already occupied.
            cur.execute(
                """
                UPDATE qd_tenant_invites
                SET status = 'accepted', accepted_by = ?, accepted_at = NOW(), updated_at = NOW()
                WHERE id = ?
                """,
                (int(user_id), int(invite["invite_id"])),
            )
            db.commit()
            cur.close()
            return {"tenant_id": tenant_id, "role": existing.role, "already_member": True}

        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_tenant_members WHERE tenant_id = ? AND status = 'active'",
            (tenant_id,),
        )
        active = int((cur.fetchone() or {}).get("n") or 0)
        if active >= int(invite.get("member_limit") or 20):
            cur.close()
            raise TenantLimitExceeded("tenant.member_limit_reached", code="tenant.member_limit_reached")

        cur.execute(
            """
            INSERT INTO qd_tenant_members
              (tenant_id, user_id, role, status, permissions, invited_by)
            VALUES (?, ?, ?, 'active', ?, ?)
            ON CONFLICT (tenant_id, user_id) DO UPDATE
              SET role = EXCLUDED.role, status = 'active',
                  permissions = EXCLUDED.permissions, updated_at = NOW()
            """,
            (tenant_id, int(user_id), role, permissions_for_role(role), invite.get("invited_by")),
        )
        cur.execute(
            """
            UPDATE qd_tenant_invites
            SET status = 'accepted', accepted_by = ?, accepted_at = NOW(), updated_at = NOW()
            WHERE id = ?
            """,
            (int(user_id), int(invite["invite_id"])),
        )
        _audit(cur, tenant_id, int(user_id), "invite.accepted", target_type="invite",
               target_id=invite["invite_id"], detail={"role": role})
        db.commit()
        cur.close()
    return {"tenant_id": tenant_id, "role": role, "already_member": False}


def expire_pending_invites(*, limit: int = 500) -> int:
    """Mark expired pending invitations. Safe to run from any scheduler."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            UPDATE qd_tenant_invites
            SET status = 'expired', updated_at = NOW()
            WHERE id IN (
                SELECT id FROM qd_tenant_invites
                WHERE status = 'pending' AND expires_at <= NOW()
                ORDER BY id
                LIMIT ?
            )
            RETURNING id
            """,
            (max(1, int(limit)),),
        )
        rows = cur.fetchall() or []
        db.commit()
        cur.close()
    return len(rows)


def lookup_invite_preview(token: str) -> Optional[dict]:
    """Return non-sensitive preview data for an invitation link.

    Deliberately omits tenant internals beyond name and role so an attacker
    holding a link learns nothing about the organization's membership.
    """
    raw = str(token or "").strip()
    if not raw:
        return None
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT i.role, i.status, i.expires_at, t.name AS tenant_name
            FROM qd_tenant_invites i
            JOIN qd_tenants t ON t.id = i.tenant_id
            WHERE i.token_hash = ?
            """,
            (_hash_token(raw),),
        )
        row = cur.fetchone()
        cur.close()
    if not row or str(row.get("status")) != "pending" or _as_naive(row.get("expires_at")) <= _now():
        return None
    return {
        "tenant_name": str(row.get("tenant_name") or ""),
        "role": normalize_role(row.get("role")),
        "expires_at": row.get("expires_at"),
    }


# --------------------------------------------------------------------------- #
# Email delivery (best effort; never raises, never logs the token)
# --------------------------------------------------------------------------- #

def _send_invite_email(tenant_id: int, email: str, token: str) -> tuple[bool, str]:
    try:
        from app.services.email_service import get_email_service

        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT name FROM qd_tenants WHERE id = ?", (int(tenant_id),))
            tenant_row = cur.fetchone() or {}
            cur.close()
        frontend = (os.getenv("FRONTEND_URL") or "http://localhost:8888").split(",")[0].strip().rstrip("/")
        accept_url = f"{frontend}/tenant/invite?token={token}"
        service = get_email_service()
        if not service.is_configured():
            return False, "email_not_configured"
        subject = f"Join {tenant_row.get('name') or 'a QuantDinger organization'}"
        body = (
            f"<p>You have been invited to join <strong>{_escape(tenant_row.get('name') or 'a QuantDinger organization')}</strong>.</p>"
            f"<p><a href=\"{_escape(accept_url)}\">Accept the invitation</a></p>"
            "<p>This link expires soon and can only be used by the invited email address.</p>"
        )
        ok, message = service.send_email(email, subject, body)
        return bool(ok), "" if ok else str(message or "send_failed")
    except Exception as exc:  # pragma: no cover - delivery is best effort
        logger.warning("tenant invite email failed: %s", type(exc).__name__)
        return False, "send_failed"


def _escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _as_naive(value) -> datetime:
    """Normalize a DB timestamp to naive UTC for comparisons."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return _now()
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    return _now()
