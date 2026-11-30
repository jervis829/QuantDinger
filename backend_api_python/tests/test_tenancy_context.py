"""Tenant context resolution and fail-closed behaviour.

Invariants covered: I1 (no context -> no data), I3 (tenant selection is not a
bypass), I5 (platform admin is not tenant access).
"""
from __future__ import annotations

import pytest
from flask import Flask, g

from app.tenancy import context as ctx
from app.tenancy.decorators import tenant_required
from app.tenancy.errors import MissingTenantContext, TenantForbidden
from app.tenancy.roles import (
    PERM_MANAGE_BILLING,
    PERM_MANAGE_MEMBERS,
    PERM_MANAGE_TENANT,
    PERM_WRITE,
    permissions_for_role,
    role_at_least,
)


class _Cursor:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many or []
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._many)

    def close(self):
        pass


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        pass


@pytest.fixture
def app_ctx():
    app = Flask(__name__)
    with app.app_context():
        yield app


# --------------------------------------------------------------------------- #
# Roles
# --------------------------------------------------------------------------- #

def test_role_bits_are_monotonic():
    assert permissions_for_role("owner") & PERM_MANAGE_BILLING
    assert not permissions_for_role("admin") & PERM_MANAGE_BILLING
    assert not permissions_for_role("member") & PERM_MANAGE_MEMBERS
    assert permissions_for_role("viewer") == 1
    assert not permissions_for_role("member") & PERM_MANAGE_TENANT


def test_unknown_roles_degrade_to_viewer():
    assert permissions_for_role("superuser") == permissions_for_role("viewer")
    assert permissions_for_role(None) == permissions_for_role("viewer")


def test_role_ranking():
    assert role_at_least("owner", "admin")
    assert role_at_least("admin", "member")
    assert not role_at_least("viewer", "member")


# --------------------------------------------------------------------------- #
# Fail closed
# --------------------------------------------------------------------------- #

def test_require_tenant_raises_without_context(app_ctx):
    with pytest.raises(MissingTenantContext):
        ctx.require_tenant()


def test_archived_tenant_is_not_a_context():
    context = ctx.TenantContext(
        tenant_id=1, tenant_type="team", slug="acme", name="Acme",
        role="owner", user_id=42, status="archived",
    )
    with ctx.bind_tenant_context(context):
        with pytest.raises(MissingTenantContext):
            ctx.require_tenant()


def test_zero_tenant_id_is_rejected():
    context = ctx.TenantContext(
        tenant_id=0, tenant_type="personal", slug="p-1", name="Solo",
        role="owner", user_id=1,
    )
    with ctx.bind_tenant_context(context):
        with pytest.raises(MissingTenantContext):
            ctx.require_tenant()


def test_bind_restores_previous_context(app_ctx):
    outer = ctx.TenantContext(1, "personal", "p-1", "Solo", "owner", 1)
    inner = ctx.TenantContext(2, "team", "acme", "Acme", "member", 1)
    with ctx.bind_tenant_context(outer):
        assert ctx.current_tenant_id() == 1
        with ctx.bind_tenant_context(inner):
            assert ctx.current_tenant_id() == 2
        assert ctx.current_tenant_id() == 1
    assert ctx.current_tenant() is None


def test_membership_lookup_ignores_suspended_member(monkeypatch):
    # Row exists but the member is suspended: must not become a context.
    cursor = _Cursor(one={
        "tenant_id": 5, "tenant_type": "team", "slug": "acme", "name": "Acme",
        "status": "active", "role": "member", "member_status": "suspended", "user_id": 7,
    })
    monkeypatch.setattr(ctx, "get_db_connection", lambda: _Connection(cursor))
    assert ctx.load_membership(7, 5) is None


def test_membership_lookup_ignores_archived_tenant(monkeypatch):
    cursor = _Cursor(one={
        "tenant_id": 5, "tenant_type": "team", "slug": "acme", "name": "Acme",
        "status": "archived", "role": "owner", "member_status": "active", "user_id": 7,
    })
    monkeypatch.setattr(ctx, "get_db_connection", lambda: _Connection(cursor))
    assert ctx.load_membership(7, 5) is None


def test_membership_lookup_returns_role(monkeypatch):
    cursor = _Cursor(one={
        "tenant_id": 5, "tenant_type": "team", "slug": "acme", "name": "Acme",
        "status": "active", "role": "admin", "member_status": "active", "user_id": 7,
    })
    monkeypatch.setattr(ctx, "get_db_connection", lambda: _Connection(cursor))
    context = ctx.load_membership(7, 5)
    assert context is not None
    assert context.role == "admin"
    assert context.allows(PERM_WRITE)
    assert not context.allows(PERM_MANAGE_BILLING)


# --------------------------------------------------------------------------- #
# Selection cannot be a bypass (I3)
# --------------------------------------------------------------------------- #

def test_selecting_a_foreign_tenant_raises_forbidden(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(ctx, "load_membership", lambda user_id, tenant_id: None)
    with app.test_request_context("/api/market/watchlist/get", headers={"X-Tenant-Id": "999"}):
        with pytest.raises(TenantForbidden):
            ctx.resolve_context(7)


def test_selecting_a_tenant_is_not_silently_ignored(monkeypatch):
    calls = {}

    def fake_membership(user_id, tenant_id):
        calls["args"] = (user_id, tenant_id)
        return ctx.TenantContext(tenant_id, "team", "acme", "Acme", "member", user_id)

    monkeypatch.setattr(ctx, "load_membership", fake_membership)
    monkeypatch.setattr(
        ctx, "load_personal_membership",
        lambda user_id: pytest.fail("must not fall back to personal tenant"),
    )
    app = Flask(__name__)
    with app.test_request_context("/", headers={"X-Tenant-Id": "12"}):
        resolved = ctx.resolve_context(7)
    assert resolved.tenant_id == 12
    assert calls["args"] == (7, 12)


def test_invalid_tenant_header_is_a_400_not_a_default():
    app = Flask(__name__)
    with app.test_request_context("/", headers={"X-Tenant-Id": "not-a-number"}):
        with pytest.raises(TenantForbidden) as exc:
            ctx.requested_tenant_id()
    assert exc.value.status_code == 400


# --------------------------------------------------------------------------- #
# Decorator behaviour
# --------------------------------------------------------------------------- #

def _build_app(monkeypatch, *, context):
    app = Flask(__name__)

    @app.route("/scoped")
    @tenant_required()
    def scoped():
        return {"tenant": ctx.current_tenant_id(), "role": ctx.require_tenant().role}

    @app.route("/write")
    @tenant_required(permission=PERM_WRITE)
    def write():
        return {"ok": True}

    monkeypatch.setattr(ctx, "ensure_context", lambda user_id: context)
    return app


def test_decorator_binds_context(monkeypatch):
    context = ctx.TenantContext(3, "personal", "p-7", "Solo", "owner", 7)
    app = _build_app(monkeypatch, context=context)
    with app.test_request_context("/scoped"):
        g.user_id = 7
        response = app.view_functions["scoped"]()
    assert response == {"tenant": 3, "role": "owner"}


def test_decorator_fails_closed_when_no_tenant(monkeypatch):
    app = _build_app(monkeypatch, context=None)
    with app.test_request_context("/scoped"):
        g.user_id = 7
        body, status = app.view_functions["scoped"]()
    assert status == 400
    assert body.get_json()["msg"] == "tenant.context_required"


def test_decorator_enforces_permission(monkeypatch):
    viewer = ctx.TenantContext(3, "team", "acme", "Acme", "viewer", 7)
    app = _build_app(monkeypatch, context=viewer)
    with app.test_request_context("/write"):
        g.user_id = 7
        body, status = app.view_functions["write"]()
    assert status == 403
    assert body.get_json()["msg"] == "tenant.forbidden"


def test_personal_tenant_owner_can_write(monkeypatch):
    owner = ctx.TenantContext(3, "personal", "p-7", "Solo", "owner", 7)
    app = _build_app(monkeypatch, context=owner)
    with app.test_request_context("/write"):
        g.user_id = 7
        body = app.view_functions["write"]()
    assert body == {"ok": True}
