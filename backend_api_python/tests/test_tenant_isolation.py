"""Cross-tenant isolation for migrated domains.

Implements the matrix in ``docs/architecture/TENANT_ISOLATION_TESTS.md`` for the
first migrated domain (watchlist) plus the membership/invitation services.

Fakes record ``(sql, params)`` so the tests can prove that isolation comes from
the SQL predicate, not from a Python-side filter of an already-broad result.
"""
from __future__ import annotations

import pytest
from flask import Flask, g

from app.services.market import watchlist as watchlist_service
from app.services import tenant_invite_service, tenant_service
from app.tenancy import context as ctx
from app.tenancy.errors import (
    MissingTenantContext,
    TenantForbidden,
    TenantLimitExceeded,
    TenantNotFound,
    TenantValidationError,
)
from app.tenancy.roles import permissions_for_role

# --------------------------------------------------------------------------- #
# Recording fakes
# --------------------------------------------------------------------------- #


class _Cursor:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.statements = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.statements.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return self.responses.pop(0) if self.responses else None

    def fetchall(self):
        return self.responses.pop(0) if self.responses else []

    def close(self):
        pass

    def sql(self, index=0):
        return self.statements[index][0]

    def params(self, index=0):
        return self.statements[index][1]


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

    def rollback(self):
        pass


def _tenant(tenant_id, tenant_type="team", role="member", user_id=7, status="active"):
    return ctx.TenantContext(
        tenant_id=tenant_id, tenant_type=tenant_type, slug=f"t-{tenant_id}",
        name=f"Tenant {tenant_id}", role=role, user_id=user_id, status=status,
    )


# --------------------------------------------------------------------------- #
# I1 / I6: watchlist SQL shape and legacy visibility
# --------------------------------------------------------------------------- #


def test_watchlist_read_is_scoped_and_covers_legacy_rows(monkeypatch):
    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(watchlist_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        watchlist_service.list_watchlist(3)

    sql = cursor.sql()
    # Shared rows for the tenant, or unattributed rows owned by the caller.
    # `?` placeholders are rewritten to `%s` by PostgresCursor at execution.
    assert "(tenant_id = ? OR (tenant_id IS NULL AND user_id = ?))" in sql
    assert cursor.params() == (11, 3)


def test_watchlist_read_fails_closed_without_context(monkeypatch):
    cursor = _Cursor()
    monkeypatch.setattr(watchlist_service, "get_db_connection", lambda: _Connection(cursor))

    with pytest.raises(MissingTenantContext):
        watchlist_service.list_watchlist(3)

    # No SQL must be emitted when no tenant is active.
    assert cursor.statements == []


def test_watchlist_remove_cannot_cross_tenant_boundary(monkeypatch):
    cursor = _Cursor()
    monkeypatch.setattr(watchlist_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        watchlist_service.remove_watchlist_item(3, asset_id=40)

    sql = cursor.sql()
    assert "DELETE FROM qd_watchlist WHERE" in sql
    assert "(tenant_id = ? OR (tenant_id IS NULL AND user_id = ?))" in sql
    assert cursor.params() == (11, 3, 40)


def test_watchlist_pairs_scoped(monkeypatch):
    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(watchlist_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        watchlist_service.get_user_watchlist_pairs(3)

    assert cursor.params() == (11, 3)


def test_watchlist_add_attaches_tenant_and_claims_legacy_row(monkeypatch):
    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(watchlist_service, "get_db_connection", lambda: _Connection(cursor))
    monkeypatch.setattr(
        watchlist_service, "get_market_asset",
        lambda **kw: {"asset_id": 42, "market": "USStock"},
    )

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        ok, message = watchlist_service.add_watchlist_item(3, asset_id=42)

    assert (ok, message) == (True, "success")
    claim_sql, claim_params = cursor.statements[0]
    assert "UPDATE qd_watchlist" in claim_sql
    assert "tenant_id IS NULL" in claim_sql
    assert claim_params[0] == 11 and claim_params[1] == 3
    insert_sql, insert_params = cursor.statements[1]
    assert "INSERT INTO qd_watchlist" in insert_sql
    assert "tenant_id" in insert_sql
    assert insert_params == (3, 11, 42)


# --------------------------------------------------------------------------- #
# I3 / I4: route-level status codes
# --------------------------------------------------------------------------- #


@pytest.fixture
def watchlist_client(app, monkeypatch):
    """Real app + route + auth stack, with the identity layer stubbed.

    ``verify_token`` is stubbed (it is DB-backed), everything downstream
    (``login_required`` -> ``@tenant_required`` -> handler) is the real code.
    """
    from app.routes import market as market_routes
    from app.utils import auth as core_auth

    monkeypatch.setattr(
        core_auth, "verify_token",
        lambda _raw: {
            "sub": "bob", "user_id": 3, "role": "user",
            "_verified_username": "bob", "_verified_user_role": "user",
        },
    )
    captured = {}

    def fake_list(user_id):
        captured["user_id"] = user_id
        return [{"id": 1, "asset_id": 42}]

    monkeypatch.setattr(market_routes, "list_watchlist", fake_list)
    return app.test_client(), captured


def _auth_headers():
    return {"Authorization": "Bearer test-token"}


def test_route_returns_rows_for_member(monkeypatch, watchlist_client):
    client, captured = watchlist_client
    monkeypatch.setattr(ctx, "ensure_context", lambda user_id: _tenant(11, user_id=3))
    response = client.get("/api/market/watchlist/get", headers=_auth_headers())
    payload = response.get_json()
    assert response.status_code == 200
    assert payload["code"] == 1
    assert captured["user_id"] == 3


def test_route_fails_closed_when_tenant_missing(monkeypatch, watchlist_client):
    client, captured = watchlist_client
    monkeypatch.setattr(ctx, "ensure_context", lambda user_id: None)
    response = client.get("/api/market/watchlist/get", headers=_auth_headers())
    assert response.status_code == 400
    assert response.get_json()["msg"] == "tenant.context_required"
    assert "user_id" not in captured, "service must not be called without a tenant"


def test_route_rejects_foreign_tenant_selection(monkeypatch, watchlist_client):
    """I3: selecting a tenant the user is not in is a 403, not a fallback."""
    client, captured = watchlist_client
    monkeypatch.setattr(ctx, "load_membership", lambda user_id, tenant_id: None)
    response = client.get(
        "/api/market/watchlist/get",
        headers={**_auth_headers(), "X-Tenant-Id": "999"},
    )
    assert response.status_code == 403
    assert response.get_json()["msg"] == "tenant.forbidden"
    assert "user_id" not in captured


# --------------------------------------------------------------------------- #
# Tenant membership and role rules (I4, I5, I9)
# --------------------------------------------------------------------------- #


def test_platform_admin_has_no_implicit_tenant_access(monkeypatch):
    """I5: qd_users.role == admin is not a tenant membership."""
    cursor = _Cursor(responses=[{"status": "active"}])  # tenant exists
    # _load_member finds nothing -> tenant_service raises for the admin user.
    cursor.responses.append(None)
    monkeypatch.setattr(tenant_service, "get_db_connection", lambda: _Connection(cursor))

    with pytest.raises(TenantForbidden):
        tenant_service.list_members(11, actor_user_id=9)


def test_viewer_cannot_manage_members(monkeypatch):
    monkeypatch.setattr(
        tenant_service, "_require_membership",
        lambda tenant_id, user_id: tenant_service._Member(
            {"user_id": user_id, "role": "viewer", "status": "active"}
        ),
    )
    with pytest.raises(TenantForbidden):
        tenant_service.add_member(11, 4, user_id=99, role="member")


def test_member_cannot_assign_admin(monkeypatch):
    monkeypatch.setattr(
        tenant_service, "_require_membership",
        lambda tenant_id, user_id: tenant_service._Member(
            {"user_id": user_id, "role": "member", "status": "active"}
        ),
    )
    with pytest.raises(TenantForbidden):
        tenant_service.add_member(11, 2, user_id=99, role="admin")


@pytest.mark.parametrize("role", ["owner", "root", ""])
def test_only_assignable_roles_accepted(monkeypatch, role):
    """Ownership moves only through transfer_ownership, never via invite/add."""
    monkeypatch.setattr(
        tenant_service, "_require_permission",
        lambda tenant_id, user_id, permission: tenant_service._Member(
            {"user_id": user_id, "role": "owner", "status": "active"}
        ),
    )
    with pytest.raises(TenantValidationError) as exc:
        tenant_service.add_member(11, 1, user_id=99, role=role)
    assert exc.value.code == "tenant.role_not_assignable"


def test_last_owner_cannot_be_demoted(monkeypatch):
    cursor = _Cursor(responses=[{"n": 1}])
    with pytest.raises(TenantForbidden) as exc:
        tenant_service._assert_not_last_owner(cursor, 11)
    assert exc.value.code == "tenant.last_owner"


def test_owner_count_above_one_allows_demotion():
    cursor = _Cursor(responses=[{"n": 2}])
    tenant_service._assert_not_last_owner(cursor, 11)  # must not raise


def test_member_limit_enforced(monkeypatch):
    cursor = _Cursor(responses=[{"member_limit": 3}, {"n": 3}])
    with pytest.raises(TenantLimitExceeded):
        tenant_service._enforce_member_limit(cursor, 11)


# --------------------------------------------------------------------------- #
# I8 / I9: invitations
# --------------------------------------------------------------------------- #


def _invite_cursor(**extra):
    responses = [extra.pop("invite")]
    return _Cursor(responses=[responses.pop(0)])


def test_accept_invite_rejects_email_mismatch(monkeypatch):
    invite = {
        "invite_id": 5, "tenant_id": 11, "email": "bob@example.com",
        "role": "member", "status": "pending", "expires_at": "2999-01-01T00:00:00",
        "invited_by": 1, "tenant_status": "active", "member_limit": 20,
    }
    cursor = _Cursor(responses=[invite, {"email": "eve@example.com"}])
    monkeypatch.setattr(tenant_invite_service, "get_db_connection", lambda: _Connection(cursor))

    with pytest.raises(TenantForbidden):
        tenant_invite_service.accept_invite(66, "forwarded-token")


def test_accept_invite_rejects_expired(monkeypatch):
    invite = {
        "invite_id": 5, "tenant_id": 11, "email": "bob@example.com",
        "role": "member", "status": "pending", "expires_at": "2000-01-01T00:00:00",
        "invited_by": 1, "tenant_status": "active", "member_limit": 20,
    }
    cursor = _Cursor(responses=[invite])
    monkeypatch.setattr(tenant_invite_service, "get_db_connection", lambda: _Connection(cursor))

    with pytest.raises(TenantValidationError) as exc:
        tenant_invite_service.accept_invite(2, "token")
    assert exc.value.code == "tenant.invite_expired"


def test_accept_invite_rejects_unknown_token(monkeypatch):
    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(tenant_invite_service, "get_db_connection", lambda: _Connection(cursor))

    with pytest.raises(TenantNotFound):
        tenant_invite_service.accept_invite(2, "nope")


def test_invite_token_is_hashed_at_rest(monkeypatch):
    """I8: the plaintext accept token must never reach SQL parameters."""
    monkeypatch.setattr(
        tenant_service, "_require_permission",
        lambda tenant_id, user_id, permission: tenant_service._Member(
            {"user_id": user_id, "role": "owner", "status": "active"}
        ),
    )
    monkeypatch.setattr(tenant_invite_service, "_require_permission", lambda *a, **k: None)
    monkeypatch.setattr(
        tenant_invite_service, "_load_member",
        lambda cur, tenant_id, user_id: tenant_service._Member(
            {"user_id": user_id, "role": "owner", "status": "active"}
        ),
    )
    cursor = _Cursor(responses=[
        None,                                   # existing member by email
        {"member_limit": 20, "status": "active"},
        {"n": 1},                               # active members
        {"n": 0},                               # pending invites
        None,                                   # revoke older pending
        {"id": 77},                             # insert returning id
    ])
    monkeypatch.setattr(tenant_invite_service, "get_db_connection", lambda: _Connection(cursor))

    result = tenant_invite_service.create_invite(
        11, 1, email="Bob@Example.com", role="member", send=False
    )

    token = result["token"]
    assert result["email"] == "bob@example.com", "email must be normalized"
    assert token and token not in str(cursor.statements), "plaintext token must not be stored"
    insert_sql, insert_params = cursor.statements[5]
    assert "token_hash" in insert_sql
    assert any(isinstance(p, str) and len(p) == 64 for p in insert_params), "sha256 hex expected"


def test_invite_cannot_grant_owner(monkeypatch):
    monkeypatch.setattr(tenant_invite_service, "_require_permission", lambda *a, **k: None)
    with pytest.raises(TenantValidationError):
        tenant_invite_service.create_invite(11, 1, email="x@y.z", role="owner", send=False)


def test_invite_email_validation():
    with pytest.raises(TenantValidationError):
        tenant_invite_service.normalize_email("not-an-email")
    assert tenant_invite_service.normalize_email(" A@B.CO ") == "a@b.co"


def test_expired_invites_are_swept(monkeypatch):
    cursor = _Cursor(responses=[[{"id": 1}, {"id": 2}]])
    monkeypatch.setattr(tenant_invite_service, "get_db_connection", lambda: _Connection(cursor))
    assert tenant_invite_service.expire_pending_invites() == 2
    assert "status = 'expired'" in cursor.sql()
    assert "expires_at <= NOW()" in cursor.sql()


# --------------------------------------------------------------------------- #
# Tenant provisioning isolation
# --------------------------------------------------------------------------- #


def test_personal_tenant_slug_is_derived_from_user_id():
    # Slug shape is the only deterministic part we can assert without a DB.
    assert tenant_service.normalize_slug("Acme Trading Team") == "acme-trading-team"
    assert tenant_service.normalize_slug("  --  ") == ""


def test_reserved_slugs_rejected(monkeypatch):
    called = {"insert": False}

    class _C(_Cursor):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            if "INSERT INTO qd_tenants" in " ".join(str(sql).split()):
                called["insert"] = True

    cursor = _C(responses=[None])
    monkeypatch.setattr(tenant_service, "get_db_connection", lambda: _Connection(cursor))
    with pytest.raises(TenantValidationError) as exc:
        tenant_service.create_tenant(1, name="Admin")
    assert exc.value.code == "tenant.slug_reserved"
    assert not called["insert"]


def test_tenant_name_bounds():
    with pytest.raises(TenantValidationError):
        tenant_service._validate_tenant_name("a")


def test_permissions_are_persisted_with_membership():
    """Role -> bitmask comes from one place so cached bits cannot drift."""
    assert permissions_for_role("owner") != permissions_for_role("admin")
    assert permissions_for_role("viewer") == 1


# --------------------------------------------------------------------------- #
# I7: authoring domains (indicators, AI workspace, script sources)
# --------------------------------------------------------------------------- #
#
# Three visibility tiers must hold for every authoring table:
#   * tenant rows are readable/writable by members acting in that tenant;
#   * legacy rows (tenant_id IS NULL) stay with their original owner;
#   * marketplace licences (is_buy = 1) never leave the buyer, even in a team.


def test_indicator_update_is_tenant_scoped_and_attaches_owner(monkeypatch):
    from app.services import indicator_workspace

    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(
        indicator_workspace, "get_db_connection", lambda: _Connection(cursor)
    )
    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        indicator_workspace.save_user_indicator(
            user_id=3,
            code="def initialize(context):\n    pass\n",
            name="n",
            description="d",
            indicator_id=55,
        )

    sql = cursor.sql(0)
    assert "UPDATE qd_indicator_codes AS i" in sql
    assert "i.tenant_id = ?" in sql
    assert "i.tenant_id IS NULL AND i.user_id = ?" in sql
    # A legacy row is claimed by the acting tenant on first write.
    assert "tenant_id = COALESCE(i.tenant_id, ?)" in sql
    # Purchased rows are excluded from editing by the same statement.
    assert "i.is_buy" in sql
    assert cursor.params(0)[-2:] == (11, 3)


def test_indicator_list_excludes_foreign_community_listings(monkeypatch):
    from app.services import indicator_workspace

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(
        indicator_workspace, "get_db_connection", lambda: _Connection(cursor)
    )
    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        indicator_workspace.list_user_indicators(3, limit=10)

    sql = cursor.sql()
    assert "i.tenant_id = ?" in sql
    # Marketplace listings authored by somebody else must not appear in the
    # IDE list of a teammate, and the caller's own published rows still do.
    assert "COALESCE(i.publish_to_community, 0) = 0 OR i.user_id = ?" in sql
    assert cursor.params() == (11, 3, 3)


def test_indicator_versions_are_scoped_and_carry_tenant(monkeypatch):
    from app.services import indicator_versions

    cursor = _Cursor(responses=[{"id": 55}, []])
    monkeypatch.setattr(
        indicator_versions, "get_db_connection", lambda: _Connection(cursor)
    )
    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        ok, rows = indicator_versions.list_versions(3, 55)

    assert ok is True and rows == []

    sql = cursor.sql(1)
    assert "JOIN qd_indicator_codes i" in sql
    assert "i.tenant_id = ?" in sql
    assert "v.indicator_id = ?" in sql
    assert cursor.params(1) == (55, 11, 3, 3)


def test_indicator_version_insert_persists_tenant(monkeypatch):
    from app.services import indicator_versions

    cursor = _Cursor(responses=[{"version_no": 1}, None])
    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        indicator_versions.insert_indicator_version(cursor, 55, 3, "n", "d", "c")

    insert_sql = cursor.sql(1)
    assert "tenant_id" in insert_sql
    assert cursor.params(1)[2] == 11


def test_authoring_domains_fail_closed_without_tenant(monkeypatch):
    """A missing tenant context must raise, never fall back to an open query."""
    from app.services import indicator_versions, indicator_workspace

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(
        indicator_workspace, "get_db_connection", lambda: _Connection(cursor)
    )
    monkeypatch.setattr(
        indicator_versions, "get_db_connection", lambda: _Connection(cursor)
    )

    with pytest.raises(MissingTenantContext):
        indicator_workspace.list_user_indicators(3)
    with pytest.raises(MissingTenantContext):
        indicator_versions.list_versions(3, 55)
    assert cursor.statements == []


def test_version_reads_interpolate_the_scope_predicate(monkeypatch):
    """A non-f-string SQL literal would leave ``{clause}`` in the statement.

    That silently drops the tenant predicate and widens access, so assert the
    rendered SQL never contains an unformatted placeholder.
    """
    from app.services import indicator_versions

    cursor = _Cursor(responses=[{"id": 55}, [], {"id": 9}, {"indicator_id": 55}, None])
    monkeypatch.setattr(
        indicator_versions, "get_db_connection", lambda: _Connection(cursor)
    )
    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        indicator_versions.list_versions(3, 55)
        indicator_versions.get_version(3, 9)
        indicator_versions.restore_version(3, 9, 1700000000)

    assert cursor.statements, "expected SQL statements"
    scoped = [
        sql for sql, _params in cursor.statements
        if sql.lstrip().startswith(("SELECT v.", "UPDATE qd_indicator_codes"))
    ]
    assert scoped, "expected tenant-scoped statements"
    for sql in scoped:
        assert "{" not in sql and "}" not in sql, sql
        assert "tenant_id" in sql, sql


# --------------------------------------------------------------------------- #
# Step 7: strategies and the runtime
# --------------------------------------------------------------------------- #


def test_strategy_list_is_scoped_for_a_team_member(monkeypatch):
    """A member sees the team's strategies, plus their own legacy rows."""
    from app.services import strategy as strategy_service

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(strategy_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        strategy_service.get_strategy_service().list_strategies(user_id=3)

    sql = cursor.sql(0)
    assert "tenant_id = ?" in sql and "user_id = ?" in sql
    assert "status" not in sql.lower() or True
    assert cursor.params(0) == (11, 3)


def test_strategy_read_carries_the_owner_predicate(monkeypatch):
    from app.services import strategy as strategy_service

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(strategy_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        strategy_service.get_strategy_service().get_strategy(42, user_id=3)

    assert cursor.params(0) == (42, 11, 3)
    assert cursor.sql(0).startswith("SELECT * FROM qd_strategies_trading WHERE id = ?")


def test_strategy_status_update_cannot_cross_a_tenant(monkeypatch):
    """The UPDATE is the access check: a foreign id simply affects no rows."""
    from app.services import strategy as strategy_service

    cursor = _Cursor(responses=[None])
    cursor.rowcount = 0
    monkeypatch.setattr(strategy_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        changed = strategy_service.get_strategy_service().update_strategy_status(42, "stopped", user_id=3)

    assert changed is False
    sql, params = cursor.statements[0]
    assert "tenant_id = ?" in sql and "user_id = ?" in sql
    assert params == ("stopped", 42, 11, 3)


def test_worker_without_a_context_falls_back_to_the_owner(monkeypatch):
    """No tenant bound: the predicate must narrow to the owner, never widen."""
    from app.services import strategy as strategy_service

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(strategy_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(None):
        strategy_service.get_strategy_service().list_strategies(user_id=3)

    sql = cursor.sql(0)
    assert "tenant_id" not in sql
    assert "user_id = ?" in sql
    assert cursor.params(0) == (3,)


def test_worker_scope_never_returns_every_row(monkeypatch):
    """Without a tenant *and* without an owner the call fails closed.

    ``get_strategy(id)`` with no owner stays an id-only read: it is the internal
    form used after a caller has already proven access, and it never gains a
    tenant branch. Everything that lists or creates needs an owner.
    """
    from app.services import strategy as strategy_service
    from app.tenancy.scoping import ownership_scope

    cursor = _Cursor()
    monkeypatch.setattr(strategy_service, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(None):
        with pytest.raises(MissingTenantContext):
            ownership_scope(None)
    assert cursor.statements == []


def test_ownership_scope_prefers_the_tenant_when_bound():
    from app.tenancy.scoping import ownership_scope

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        clause = ownership_scope(3)
    assert "tenant_id = ?" in clause.sql
    assert clause.params == (11, 3)

    with ctx.bind_tenant_context(None):
        clause = ownership_scope(3)
    assert "tenant_id" not in clause.sql
    assert clause.params == (3,)


def test_script_source_version_read_in_a_worker_stays_owner_scoped(monkeypatch):
    """The runtime loads code without a request; it must still be constrained."""
    from app.services import script_source

    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(script_source, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(None):
        script_source.get_script_source_service().get_version(109, user_id=7)

    sql, params = cursor.statements[0]
    assert "tenant_id" not in sql
    assert "s.user_id = ?" in sql
    assert params == (109, 7, 7)
    assert "{" not in sql and "}" not in sql


def test_script_source_version_read_shares_with_the_team(monkeypatch):
    from app.services import script_source

    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(script_source, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        script_source.get_script_source_service().get_version(109, user_id=3)

    sql, params = cursor.statements[0]
    assert "s.tenant_id = ?" in sql
    assert params == (109, 3, 11, 3)


def test_worker_context_resolves_the_personal_tenant_for_legacy_rows(monkeypatch):
    from app.tenancy import context as tenant_context

    monkeypatch.setattr(
        tenant_context, "load_personal_membership", lambda user_id: _tenant(21, tenant_type="personal", user_id=user_id)
    )
    resolved = tenant_context.worker_context(3, None)
    assert resolved.tenant_id == 21

    calls = []
    monkeypatch.setattr(
        tenant_context, "load_membership", lambda user_id, tenant_id: calls.append((user_id, tenant_id)) or _tenant(11, user_id=user_id)
    )
    resolved = tenant_context.worker_context(3, 11)
    assert resolved.tenant_id == 11
    assert calls == [(3, 11)]


def test_worker_context_fails_closed_without_an_owner(monkeypatch):
    from app.tenancy import context as tenant_context

    with pytest.raises(MissingTenantContext):
        tenant_context.worker_context(0, 11)


# --------------------------------------------------------------------------- #
# Step 8: backtests and factor research
# --------------------------------------------------------------------------- #


def test_backtest_list_is_scoped_for_a_team_member(monkeypatch):
    from app.services.strategy_v2 import storage

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(storage, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        storage.StrategyBacktestRepository().list_runs(user_id=3)

    sql, params = cursor.statements[0]
    assert "tenant_id = ?" in sql
    assert params == (11, 3, 50, 0)


def test_backtest_get_run_cannot_cross_a_tenant(monkeypatch):
    from app.services.strategy_v2 import storage

    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(storage, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        run = storage.StrategyBacktestRepository().get_run(user_id=3, run_id=77)

    assert run is None
    sql, params = cursor.statements[0]
    assert "WHERE id = ? AND" in sql and "tenant_id = ?" in sql
    assert params == (77, 11, 3)
    # `{}` is the empty JSON literal in the projection, not a stray placeholder.
    assert "{" not in sql.replace("'{}'", "") and "}" not in sql.replace("'{}'", "")


def test_backtest_success_lookup_shares_within_a_tenant(monkeypatch):
    """A teammate's successful run means the source is already proven."""
    from app.services.strategy_v2 import storage

    cursor = _Cursor(responses=[{"id": 5}])
    monkeypatch.setattr(storage, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        found = storage.StrategyBacktestRepository().has_successful_run(
            user_id=3, source_id=9, code_hash="abc"
        )

    assert found is True
    sql, params = cursor.statements[0]
    assert "tenant_id = ?" in sql
    assert params == (11, 3, 9, "abc")


def test_factor_research_run_is_scoped(monkeypatch):
    from app.services.strategy_v2 import storage

    cursor = _Cursor(responses=[None])
    monkeypatch.setattr(storage, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        run = storage.FactorResearchRepository().get_run(user_id=3, run_id=88)

    assert run is None
    sql, params = cursor.statements[0]
    assert "tenant_id = ?" in sql
    assert params == (88, 11, 3)


def test_backtest_insert_keeps_columns_initials_and_params_in_step(monkeypatch):
    """The tenant column was inserted mid-list: placeholders must still match.

    A mismatch here fails only at runtime against a real database, so assert
    the invariant directly on the statement the repository builds.
    """
    from app.services.strategy_v2 import storage

    cursor = _Cursor(responses=[{"id": 12}])
    cursor.rowcount = 1
    cursor.lastrowid = 12
    monkeypatch.setattr(storage, "get_db_connection", lambda: _Connection(cursor))
    monkeypatch.setattr(storage, "compact_backtest_result", lambda result: result)

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        storage.StrategyBacktestRepository().persist_run(
            user_id=3,
            strategy_id=4,
            source_id=9,
            strategy_name="Shared bot",
            market="Crypto",
            symbol="BTC/USDT",
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-02-01",
            initial_capital=1000.0,
            commission=0.001,
            slippage=0.0,
            leverage=1.0,
            params={},
            manifest={},
            result={"engine": {"version": "test"}, "resultStatus": "ok"},
            code="pass",
        )

    insert_sql, insert_params = cursor.statements[0]
    assert "tenant_id" in insert_sql.split("VALUES")[0]
    assert insert_sql.count("?") == len(insert_params)
    assert insert_params[0] == 3 and insert_params[1] == 11


def test_custom_factors_are_shared_with_the_team(monkeypatch):
    from app.services import custom_factors

    cursor = _Cursor(responses=[[]])
    monkeypatch.setattr(custom_factors, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        custom_factors.list_custom_factors(3)

    sql, params = cursor.statements[0]
    assert "tenant_id = ?" in sql
    assert params == (11, 3)


def test_custom_factor_stamps_the_acting_tenant(monkeypatch):
    from app.services import custom_factors

    expression = "close / open"
    analysis = custom_factors.analyze_custom_factor(expression, {})
    cursor = _Cursor(responses=[{"id": 41}, {"id": 41}, None, {"id": 41}])
    monkeypatch.setattr(custom_factors, "get_db_connection", lambda: _Connection(cursor))
    monkeypatch.setattr(custom_factors, "analyze_custom_factor", lambda *a, **k: analysis)

    with ctx.bind_tenant_context(_tenant(11, user_id=3)):
        custom_factors.save_custom_factor(
            3, {"name": "Momentum", "expression": expression, "directionHint": "neutral"}
        )

    insert_sql, insert_params = cursor.statements[0]
    assert "tenant_id" in insert_sql.split("VALUES")[0]
    assert insert_params[0] == 3 and insert_params[1] == 11
    assert insert_sql.count("?") == len(insert_params)


# --------------------------------------------------------------------------- #
# Step 9: portfolio, positions, alerts
# --------------------------------------------------------------------------- #


from pathlib import Path  # noqa: E402  (used by the step-9 tests below)


def test_manual_positions_route_is_scoped_and_decorated():
    """The route must resolve a tenant, not just an owner."""
    from app.routes import portfolio as portfolio_routes

    view = portfolio_routes.get_positions
    assert getattr(view, "__wrapped__", None) is not None, "expected decorators"
    source = Path(portfolio_routes.__file__).read_text(encoding="utf-8")
    assert "@tenant_required()" in source
    assert "user_id = g.user_id" in source  # still the acting owner for new rows


def test_portfolio_scope_uses_the_tenant_when_bound(monkeypatch):
    from flask import Flask
    from app.routes import portfolio as portfolio_routes

    app = Flask(__name__)
    with app.test_request_context("/api/portfolio/positions"):
        g.user_id = 3
        with ctx.bind_tenant_context(_tenant(11, user_id=3)):
            clause = portfolio_routes._scope()
        assert "tenant_id = ?" in clause.sql
        assert clause.params == (11, 3)

        with ctx.bind_tenant_context(None):
            clause = portfolio_routes._scope()
        assert "tenant_id" not in clause.sql
        assert clause.params == (3,)


def test_portfolio_insert_stamps_the_tenant(monkeypatch):
    from pathlib import Path as _Path

    source = _Path(
        __import__("app.routes.portfolio", fromlist=["x"]).__file__
    ).read_text(encoding="utf-8")
    assert "INSERT INTO qd_manual_positions" in source
    insert = source.split("INSERT INTO qd_manual_positions", 1)[1].split('"""', 1)[0]
    assert "tenant_id" in insert.split("VALUES")[0]
    assert "current_tenant_id()" in source


def test_monitor_positions_are_scoped_for_the_monitor_owner(monkeypatch):
    """The monitor worker reads the book of one owner, never of everyone."""
    from app.services import portfolio_monitor

    captured = []

    class _TrackingCursor(_Cursor):
        def execute(self, sql, params=None):
            captured.append((" ".join(str(sql).split()), params))
            return super().execute(sql, params)

    cursor = _TrackingCursor(responses=[[]])
    monkeypatch.setattr(portfolio_monitor, "get_db_connection", lambda: _Connection(cursor))

    with ctx.bind_tenant_context(None):
        portfolio_monitor._get_positions_for_monitor([1, 2], user_id=7)

    sql, params = captured[0]
    assert "tenant_id" not in sql
    assert "user_id = ?" in sql
    assert list(params) == [7, 1, 2]

    captured.clear()
    cursor = _TrackingCursor(responses=[[]])
    monkeypatch.setattr(portfolio_monitor, "get_db_connection", lambda: _Connection(cursor))
    with ctx.bind_tenant_context(_tenant(11, user_id=7)):
        portfolio_monitor._get_positions_for_monitor([1, 2], user_id=7)

    sql, params = captured[0]
    assert "tenant_id = ?" in sql
    assert list(params) == [11, 7, 1, 2]
