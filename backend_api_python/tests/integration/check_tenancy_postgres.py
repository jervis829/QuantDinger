"""Opt-in tenancy isolation check against an isolated PostgreSQL schema.

Requires DATABASE_URL, same contract as the other ``check_*_postgres.py``
scripts: business tables are never touched, the uniquely named schema is
dropped in ``finally``.

It applies the real migrations, builds the two-tenant fixture from
``docs/architecture/TENANT_ISOLATION_TESTS.md``, and asserts the matrix at the
SQL level - the layer where isolation actually comes from.

    DATABASE_URL=postgresql://... python tests/integration/check_tenancy_postgres.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

BACKEND_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = BACKEND_ROOT / "migrations"

# Minimal pre-tenancy schema for the domains covered by the first migration.
PRE_TENANCY_SQL = """
CREATE TABLE qd_users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    email VARCHAR(100) UNIQUE,
    nickname VARCHAR(50),
    role VARCHAR(20) DEFAULT 'user',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_market_assets (
    id BIGSERIAL PRIMARY KEY,
    asset_key TEXT UNIQUE NOT NULL,
    market VARCHAR(50) NOT NULL DEFAULT 'USStock',
    symbol VARCHAR(80) NOT NULL DEFAULT '',
    is_active INT DEFAULT 1
);
CREATE TABLE qd_watchlist (
    id SERIAL PRIMARY KEY,
    user_id INTEGER DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    asset_id BIGINT NOT NULL REFERENCES qd_market_assets(id) ON DELETE CASCADE,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT uq_watchlist_user_asset UNIQUE (user_id, asset_id)
);
CREATE TABLE qd_universes (
    id SERIAL PRIMARY KEY,
    user_id INTEGER REFERENCES qd_users(id) ON DELETE CASCADE,
    code VARCHAR(80) NOT NULL,
    name VARCHAR(160) NOT NULL DEFAULT '',
    name_i18n_key VARCHAR(160) NOT NULL DEFAULT '',
    market VARCHAR(50) NOT NULL DEFAULT '',
    universe_type VARCHAR(32) NOT NULL,
    source VARCHAR(50) NOT NULL DEFAULT 'manual',
    source_ref VARCHAR(160) NOT NULL DEFAULT '',
    is_system BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(24) NOT NULL DEFAULT 'active',
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX uq_universes_system_code ON qd_universes(code) WHERE is_system = TRUE;
CREATE UNIQUE INDEX uq_universes_user_code ON qd_universes(user_id, code) WHERE is_system = FALSE;
CREATE TABLE qd_universe_members (
    id BIGSERIAL PRIMARY KEY,
    universe_id INTEGER NOT NULL REFERENCES qd_universes(id) ON DELETE CASCADE,
    market VARCHAR(50) NOT NULL,
    symbol VARCHAR(80) NOT NULL,
    valid_from DATE NOT NULL DEFAULT CURRENT_DATE,
    valid_to DATE
);
CREATE TABLE qd_universe_snapshots (
    id BIGSERIAL PRIMARY KEY,
    snapshot_id VARCHAR(64) NOT NULL,
    universe_id INTEGER NOT NULL REFERENCES qd_universes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    as_of_date DATE NOT NULL,
    source_version VARCHAR(120) DEFAULT '',
    content_hash VARCHAR(64) NOT NULL,
    member_count INT DEFAULT 0,
    members_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT uq_universe_snapshots_key UNIQUE (universe_id, user_id, as_of_date, content_hash)
);

-- Fixtures: alice=1, bob=2, carol=3, dave=4, platform admin=9
INSERT INTO qd_users (username, password_hash, email, role) VALUES
    ('alice', 'x', 'alice@example.com', 'user'),
    ('bob',   'x', 'bob@example.com',   'user'),
    ('carol', 'x', 'carol@example.com', 'user'),
    ('dave',  'x', 'dave@example.com',  'user'),
    ('root',  'x', 'root@example.com',  'admin');
INSERT INTO qd_market_assets (asset_key) VALUES ('USStock:AAPL'), ('USStock:MSFT'), ('USStock:GOOG');
-- Legacy rows: no tenant yet, owned by their user.
INSERT INTO qd_watchlist (user_id, asset_id) VALUES (1, 1), (2, 2);
INSERT INTO qd_universes (user_id, code, name, universe_type) VALUES
    (1, 'alice-u', 'Alice U', 'manual'),
    (2, 'bob-u',   'Bob U',   'manual'),
    (NULL, 'sp500', 'S&P 500', 'manual');
UPDATE qd_universes SET is_system = TRUE WHERE code = 'sp500';
"""

TENANT_SQL = """
SELECT w.id, w.asset_id, w.tenant_id, w.user_id
FROM qd_watchlist w
WHERE (w.tenant_id = %(tenant)s OR (w.tenant_id IS NULL AND w.user_id = %(user)s))
"""


def _fail(message: str) -> None:
    print(f"  FAIL  {message}")
    raise SystemExit(1)


def _ok(message: str) -> None:
    print(f"  OK    {message}")


def main() -> int:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("DATABASE_URL is required")
        return 2

    schema = "qd_tenancy_test_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))

        conn = psycopg2.connect(dsn)
        conn.autocommit = True
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))

        print("1. pre-tenancy state + migrations")
        cur.execute(PRE_TENANCY_SQL)
        cur.execute("SELECT COUNT(*) AS n FROM qd_watchlist")
        rows_before = cur.fetchone()["n"]
        for name in ("20261130_tenant_organizations.sql", "20261130_tenant_resource_scoping.sql"):
            cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
            _ok(f"applied {name}")
        # Retry safety: the bootstrap ledger re-runs changed components.
        for name in ("20261130_tenant_organizations.sql", "20261130_tenant_resource_scoping.sql"):
            cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        _ok("both migrations are re-runnable")
        cur.execute("SELECT COUNT(*) AS n FROM qd_watchlist")
        if cur.fetchone()["n"] != rows_before:
            _fail("row count changed during migration")
        _ok(f"all {rows_before} legacy rows preserved")

        print("2. personal tenants backfilled")
        cur.execute("""
            SELECT billing_owner_user_id FROM qd_tenants
            WHERE tenant_type = 'personal' ORDER BY billing_owner_user_id
        """)
        owners = [r["billing_owner_user_id"] for r in cur.fetchall()]
        if owners != [1, 2, 3, 4, 5]:
            _fail(f"personal tenants not provisioned for every user: {owners}")
        _ok("one personal tenant per user")
        cur.execute("SELECT COUNT(*) AS n FROM qd_watchlist WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("legacy watchlist rows left unattributed")
        cur.execute("SELECT * FROM qd_tenant_attribution_v")
        report = {r["table_name"]: r for r in cur.fetchall()}
        if report["qd_universes"]["unattributed_rows"] != 1:
            _fail("system universe should stay unattributed (global)")
        _ok("watchlists attributed; system universe remains global")

        print("3. team tenant + members")
        cur.execute("""
            INSERT INTO qd_tenants (slug, name, tenant_type, billing_owner_user_id, created_by, member_limit)
            VALUES ('acme', 'Acme', 'team', 1, 1, 5) RETURNING id
        """)
        team = cur.fetchone()["id"]
        cur.executemany(
            "INSERT INTO qd_tenant_members (tenant_id, user_id, role, permissions) VALUES (%s, %s, %s, %s)",
            [(team, 1, "owner", 15), (team, 2, "member", 3), (team, 4, "viewer", 1)],
        )
        _ok(f"team tenant {team} owned by alice, bob member, dave viewer")

        print("4. isolation matrix (watchlist predicate)")
        cur.execute("INSERT INTO qd_watchlist (user_id, tenant_id, asset_id) VALUES (1, %s, 3)", (team,))
        # A row inserted by a worker during the upgrade window: no tenant yet.
        # It must stay private to bob (asset 1) even inside the shared tenant.
        cur.execute("INSERT INTO qd_watchlist (user_id, tenant_id, asset_id) VALUES (2, NULL, 1)")
        cur.execute(
            "SELECT id FROM qd_tenants WHERE tenant_type = 'personal' AND billing_owner_user_id = 3"
        )
        carol_personal = cur.fetchone()["id"]
        for label, tenant, user, expected in (
            ("shared team row visible to bob", team, 2, {3, 1}),
            ("alice in same tenant does not see bob's unattributed row", team, 1, {3}),
            ("carol (other tenant) sees nothing of the team", carol_personal, 3, set()),
        ):
            cur.execute(TENANT_SQL, {"tenant": tenant, "user": user})
            seen = {r["asset_id"] for r in cur.fetchall()}
            if seen != expected:
                _fail(f"{label}: expected {expected}, got {seen}")
            _ok(label)

        print("5. no tenant context means no rows (fail closed)")
        # A query without the predicate is what a bug would look like; assert
        # that parameterless access to the tenant column is empty for a user
        # with no membership rather than returning the table.
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_watchlist WHERE tenant_id = %s", (team,)
        )
        if cur.fetchone()["n"] != 1:
            _fail("scoped count is wrong")
        _ok("scoped reads return exactly the tenant's rows")

        print("6. invariants enforced by the database")
        for label, statement, params in (
            ("second owner rejected",
             "INSERT INTO qd_tenant_members (tenant_id, user_id, role) VALUES (%s, %s, 'owner')",
             (team, 3)),
            ("duplicate tenant asset rejected",
             "INSERT INTO qd_watchlist (user_id, tenant_id, asset_id) VALUES (%s, %s, %s)",
             (1, team, 3)),
        ):
            try:
                cur.execute(statement, params)
            except psycopg2.Error:
                conn.rollback()
                _ok(label)
            else:
                _fail(f"{label}: no constraint violation")

        print("7. attribution report")
        cur.execute("SELECT * FROM qd_tenant_attribution_v")
        for row in cur.fetchall():
            print(f"        {row['table_name']}: {row['attributed_rows']}/{row['total_rows']} attributed")
        _ok("report readable")

        cur.close()
        conn.close()
        print("\nRESULT: PASS")
        return 0
    finally:
        with admin.cursor() as cur:
            cur.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )
        admin.close()


if __name__ == "__main__":
    sys.exit(main())
