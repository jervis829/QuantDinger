"""Organization tenant, membership, and invitation APIs.

Mounted at ``/api/tenants``. Response envelope follows the human API
convention (``code``/``msg``/``data``); tenant failures return their stable
machine-readable codes (``tenant.*``) as ``msg`` so the frontend can localize.

Access rules are enforced in ``app.services.tenant_service``; routes only
translate HTTP <-> service calls.
"""
from __future__ import annotations

from flask import g, jsonify, request

from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.services import tenant_invite_service, tenant_service
from app.tenancy.errors import TenantError
from app.utils.auth import login_required
from app.utils.logger import get_logger

logger = get_logger(__name__)

tenant_blp = Blueprint("tenant", __name__)


def _success(data=None, *, status: int = 200):
    return jsonify({"code": 1, "msg": "success", "data": data}), status


def _failure(exc: TenantError):
    return jsonify({"code": 0, "msg": exc.code, "data": None}), exc.status_code


def _user_id() -> int:
    return int(getattr(g, "user_id", 0) or 0)


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# Tenant selection & lifecycle
# --------------------------------------------------------------------------- #

@tenant_blp.route("", methods=["GET"])
@login_required
def list_my_tenants():
    """List the organizations (and personal workspace) the user belongs to."""
    try:
        return _success(tenant_service.list_user_tenants(_user_id()))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("list tenants failed")
        return jsonify({"code": 0, "msg": "tenant.list_failed", "data": None}), 500


@tenant_blp.route("/current", methods=["GET"])
@login_required
def get_current_tenant():
    """Return the tenant the request is acting in.

    Honours ``X-Tenant-Id``; falls back to the personal tenant. A selection the
    caller does not belong to returns 403 rather than a default tenant, so a
    client can never silently read a different workspace.
    """
    from app.tenancy.context import ensure_context

    try:
        context = ensure_context(_user_id())
        if context is None:
            return jsonify({"code": 0, "msg": "tenant.context_required", "data": None}), 400
        return _success({**context.as_dict(), "user_id": context.user_id})
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("get current tenant failed")
        return jsonify({"code": 0, "msg": "tenant.context_failed", "data": None}), 500


@tenant_blp.route("", methods=["POST"])
@login_required
def create_tenant():
    """Create an organization; the caller becomes its owner."""
    try:
        payload = request.get_json(silent=True) or {}
        created = tenant_service.create_tenant(
            _user_id(),
            name=str(payload.get("name") or ""),
            slug=str(payload.get("slug") or ""),
            member_limit=_int(payload.get("member_limit"), tenant_service.DEFAULT_MEMBER_LIMIT),
        )
        return _success(created, status=201)
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("create tenant failed")
        return jsonify({"code": 0, "msg": "tenant.create_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>", methods=["GET"])
@login_required
def get_tenant(tenant_id: int):
    try:
        return _success(tenant_service.get_tenant(tenant_id, viewer_user_id=_user_id()))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("get tenant failed")
        return jsonify({"code": 0, "msg": "tenant.read_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>", methods=["PUT", "PATCH"])
@login_required
def update_tenant(tenant_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        return _success(
            tenant_service.update_tenant(
                tenant_id,
                _user_id(),
                name=payload.get("name") if "name" in payload else None,
                member_limit=payload.get("member_limit") if "member_limit" in payload else None,
            )
        )
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("update tenant failed")
        return jsonify({"code": 0, "msg": "tenant.update_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>", methods=["DELETE"])
@login_required
def archive_tenant(tenant_id: int):
    try:
        return _success(tenant_service.delete_tenant(tenant_id, _user_id()))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("archive tenant failed")
        return jsonify({"code": 0, "msg": "tenant.delete_failed", "data": None}), 500


# --------------------------------------------------------------------------- #
# Members
# --------------------------------------------------------------------------- #

@tenant_blp.route("/<int:tenant_id>/members", methods=["GET"])
@login_required
def list_members(tenant_id: int):
    try:
        return _success(tenant_service.list_members(tenant_id, _user_id()))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("list tenant members failed")
        return jsonify({"code": 0, "msg": "tenant.members_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/members", methods=["POST"])
@login_required
def add_member(tenant_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        return _success(
            tenant_service.add_member(
                tenant_id,
                _user_id(),
                user_id=_int(payload.get("user_id")),
                role=str(payload.get("role") or "member"),
            ),
            status=201,
        )
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("add tenant member failed")
        return jsonify({"code": 0, "msg": "tenant.member_add_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/members/<int:user_id>", methods=["PUT", "PATCH"])
@login_required
def update_member(tenant_id: int, user_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        return _success(
            tenant_service.update_member_role(
                tenant_id, _user_id(), user_id=user_id, role=str(payload.get("role") or "")
            )
        )
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("update tenant member failed")
        return jsonify({"code": 0, "msg": "tenant.member_update_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/members/<int:user_id>", methods=["DELETE"])
@login_required
def remove_member(tenant_id: int, user_id: int):
    try:
        return _success(tenant_service.remove_member(tenant_id, _user_id(), user_id=user_id))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("remove tenant member failed")
        return jsonify({"code": 0, "msg": "tenant.member_remove_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/transfer-ownership", methods=["POST"])
@login_required
def transfer_ownership(tenant_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        return _success(
            tenant_service.transfer_ownership(tenant_id, _user_id(), user_id=_int(payload.get("user_id")))
        )
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("transfer ownership failed")
        return jsonify({"code": 0, "msg": "tenant.transfer_failed", "data": None}), 500


# --------------------------------------------------------------------------- #
# Invitations
# --------------------------------------------------------------------------- #

@tenant_blp.route("/<int:tenant_id>/invites", methods=["GET"])
@login_required
def list_invites(tenant_id: int):
    try:
        return _success(tenant_invite_service.list_invites(tenant_id, _user_id()))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("list invites failed")
        return jsonify({"code": 0, "msg": "tenant.invites_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/invites", methods=["POST"])
@login_required
def create_invite(tenant_id: int):
    """Create an invitation.

    The accept token is returned **once** in this response. It is also emailed
    when SMTP is configured. If delivery fails the response still succeeds and
    reports ``email_sent: false`` so an operator can copy the link manually.
    """
    try:
        payload = request.get_json(silent=True) or {}
        send = payload.get("send")
        return _success(
            tenant_invite_service.create_invite(
                tenant_id,
                _user_id(),
                email=str(payload.get("email") or ""),
                role=str(payload.get("role") or "member"),
                send=True if send is None else bool(send),
            ),
            status=201,
        )
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("create invite failed")
        return jsonify({"code": 0, "msg": "tenant.invite_create_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/invites/<int:invite_id>", methods=["DELETE"])
@login_required
def revoke_invite(tenant_id: int, invite_id: int):
    try:
        return _success(tenant_invite_service.revoke_invite(tenant_id, _user_id(), invite_id=invite_id))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("revoke invite failed")
        return jsonify({"code": 0, "msg": "tenant.invite_revoke_failed", "data": None}), 500


@tenant_blp.route("/<int:tenant_id>/invites/<int:invite_id>/resend", methods=["POST"])
@login_required
def resend_invite(tenant_id: int, invite_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        send = payload.get("send")
        return _success(
            tenant_invite_service.resend_invite(
                tenant_id, _user_id(), invite_id=invite_id,
                send=True if send is None else bool(send),
            )
        )
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("resend invite failed")
        return jsonify({"code": 0, "msg": "tenant.invite_resend_failed", "data": None}), 500


@tenant_blp.route("/invites/preview", methods=["GET"])
def preview_invite():
    """Public: show which organization an invitation link is for."""
    try:
        preview = tenant_invite_service.lookup_invite_preview(request.args.get("token") or "")
        if not preview:
            return jsonify({"code": 0, "msg": "tenant.invite_invalid", "data": None}), 404
        return _success(preview)
    except Exception:
        logger.exception("preview invite failed")
        return jsonify({"code": 0, "msg": "tenant.invite_invalid", "data": None}), 500


@tenant_blp.route("/invites/accept", methods=["POST"])
@login_required
def accept_invite():
    """Accept an invitation for the signed-in user.

    The invitation email must match the account email; a forwarded link is
    rejected by the service layer.
    """
    try:
        payload = request.get_json(silent=True) or {}
        token = payload.get("token") or request.args.get("token") or ""
        return _success(tenant_invite_service.accept_invite(_user_id(), str(token)))
    except TenantError as exc:
        return _failure(exc)
    except Exception:
        logger.exception("accept invite failed")
        return jsonify({"code": 0, "msg": "tenant.invite_accept_failed", "data": None}), 500
