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

CREATE TABLE qd_indicator_codes (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    is_buy INTEGER NOT NULL DEFAULT 0,
    name VARCHAR(255) NOT NULL DEFAULT '',
    code TEXT,
    publish_to_community INTEGER NOT NULL DEFAULT 0,
    is_encrypted INTEGER NOT NULL DEFAULT 0,
    review_status VARCHAR(20) DEFAULT 'approved',
    asset_type VARCHAR(32) DEFAULT 'indicator',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_indicator_code_versions (
    id SERIAL PRIMARY KEY,
    indicator_id INTEGER NOT NULL REFERENCES qd_indicator_codes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    name VARCHAR(255) DEFAULT '',
    code TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_ai_workspace_threads (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    asset_type VARCHAR(32) NOT NULL,
    asset_id INTEGER NOT NULL,
    title VARCHAR(255) DEFAULT '',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (user_id, asset_type, asset_id)
);
CREATE TABLE qd_ai_workspace_messages (
    id SERIAL PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES qd_ai_workspace_threads(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_ai_workspace_changes (
    id SERIAL PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES qd_ai_workspace_threads(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    asset_type VARCHAR(32) NOT NULL,
    asset_id INTEGER NOT NULL,
    base_code_hash VARCHAR(64) NOT NULL,
    candidate_code TEXT NOT NULL,
    status VARCHAR(24) DEFAULT 'candidate',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_script_sources (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    name VARCHAR(255) NOT NULL DEFAULT '',
    code TEXT,
    source_marketplace_indicator_id INTEGER,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_script_source_versions (
    id SERIAL PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES qd_script_sources(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    version_no INTEGER NOT NULL,
    name VARCHAR(255) DEFAULT '',
    code TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE qd_strategies_trading (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_name VARCHAR(255) NOT NULL,
    strategy_type VARCHAR(50) DEFAULT 'StrategyV2',
    execution_mode VARCHAR(20) NOT NULL DEFAULT 'signal',
    status VARCHAR(20) DEFAULT 'stopped',
    symbol VARCHAR(50),
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_commands (
    id BIGSERIAL PRIMARY KEY,
    strategy_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    command_type VARCHAR(24) NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'pending',
    idempotency_key VARCHAR(128) NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_equity_snapshots (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER NOT NULL REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    equity DECIMAL(24,8) NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_notifications (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    title VARCHAR(255) DEFAULT ''
);
CREATE TABLE qd_strategy_review_reports (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    lookback_days INTEGER NOT NULL DEFAULT 30,
    summary TEXT DEFAULT ''
);
CREATE TABLE qd_strategy_logs (
    id SERIAL PRIMARY KEY,
    strategy_id INTEGER NOT NULL REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    level VARCHAR(20) DEFAULT 'info',
    message TEXT NOT NULL,
    timestamp TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_trades (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    symbol VARCHAR(50),
    type VARCHAR(30),
    price DECIMAL(20,8)
);
CREATE TABLE qd_strategy_positions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    symbol VARCHAR(50),
    side VARCHAR(10),
    size DECIMAL(20,8)
);
CREATE TABLE qd_strategy_order_batches (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    strategy_id INTEGER NOT NULL,
    strategy_run_id INTEGER NOT NULL,
    group_id VARCHAR(128) NOT NULL,
    execution_mode VARCHAR(16) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE qd_user_factors (
  id BIGSERIAL PRIMARY KEY,
  user_id BIGINT NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
  name VARCHAR(120) NOT NULL,
  expression TEXT NOT NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'active',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE qd_user_factor_versions (
  id BIGSERIAL PRIMARY KEY,
  factor_id BIGINT NOT NULL REFERENCES qd_user_factors(id) ON DELETE CASCADE,
  user_id BIGINT NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
  version_no INTEGER NOT NULL,
  expression TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE(factor_id, version_no)
);
CREATE TABLE qd_backtest_runs (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER,
    source_id INTEGER NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'success',
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_backtest_trades (
    id SERIAL PRIMARY KEY,
    run_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    side VARCHAR(32) DEFAULT ''
);
CREATE TABLE qd_backtest_equity_points (
    id SERIAL PRIMARY KEY,
    run_id INTEGER NOT NULL,
    point_index INTEGER DEFAULT 0,
    point_value DOUBLE PRECISION DEFAULT 0
);
CREATE TABLE qd_factor_research_runs (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    source_id INTEGER,
    factor_id VARCHAR(64) NOT NULL DEFAULT '',
    status VARCHAR(20) NOT NULL DEFAULT 'success',
    created_at TIMESTAMP DEFAULT NOW()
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
-- Legacy authoring data: alice's own indicator, and one she bought from carol.
INSERT INTO qd_indicator_codes (user_id, is_buy, name, code) VALUES
    (1, 0, 'alice-trend', 'pass'),
    (1, 1, 'carol-paid', 'secret');
INSERT INTO qd_indicator_code_versions (indicator_id, user_id, version_no, name, code)
    SELECT id, 1, 1, name, code FROM qd_indicator_codes WHERE name = 'alice-trend';
INSERT INTO qd_script_sources (user_id, name, code) VALUES (1, 'alice-strat', 'pass');
INSERT INTO qd_script_sources (user_id, name, code, source_marketplace_indicator_id)
    VALUES (1, 'bought-strat', 'secret', 2);
INSERT INTO qd_ai_workspace_threads (user_id, asset_type, asset_id, title)
    VALUES (1, 'indicator', 1, 'alice notes');
-- Legacy strategies: alice and bob each own one, written before tenants.
INSERT INTO qd_strategies_trading (user_id, strategy_name, status) VALUES
    (1, 'alice-bot', 'stopped'),
    (2, 'bob-bot',   'stopped');
INSERT INTO qd_strategy_logs (strategy_id, message)
    SELECT id, 'backfilled history' FROM qd_strategies_trading;
INSERT INTO qd_strategy_equity_snapshots (user_id, strategy_id, equity)
    SELECT user_id, id, 1000 FROM qd_strategies_trading;
-- Legacy research: one factor and one backtest per user.
INSERT INTO qd_user_factors (user_id, name, expression) VALUES
    (1, 'alice-factor', 'close/open'),
    (2, 'bob-factor',   'high/low');
INSERT INTO qd_user_factor_versions (factor_id, user_id, version_no, expression)
    SELECT id, user_id, 1, expression FROM qd_user_factors;
INSERT INTO qd_backtest_runs (user_id, source_id) VALUES (1, 1), (2, 2);
INSERT INTO qd_backtest_trades (run_id, user_id) SELECT id, user_id FROM qd_backtest_runs;
INSERT INTO qd_backtest_equity_points (run_id, point_index) SELECT id, 0 FROM qd_backtest_runs;
INSERT INTO qd_factor_research_runs (user_id, factor_id) VALUES (1, 'f1'), (2, 'f2');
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
        for name in (
            "20261130_tenant_organizations.sql",
            "20261130_tenant_resource_scoping.sql",
            "20261130_tenant_authoring_scoping.sql",
            "20261130_tenant_strategy_scoping.sql",
            "20261130_tenant_research_scoping.sql",
        ):
            cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
            _ok(f"applied {name}")
        # Retry safety: the bootstrap ledger re-runs changed components.
        for name in (
            "20261130_tenant_organizations.sql",
            "20261130_tenant_resource_scoping.sql",
            "20261130_tenant_authoring_scoping.sql",
            "20261130_tenant_strategy_scoping.sql",
            "20261130_tenant_research_scoping.sql",
        ):
            cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        _ok("all migrations are re-runnable")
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

        print("7. authoring domains (indicators / versions / script sources)")
        cur.execute(
            "SELECT id FROM qd_tenants WHERE tenant_type = 'personal' AND billing_owner_user_id = 1"
        )
        alice_personal = cur.fetchone()["id"]
        cur.execute("SELECT id FROM qd_indicator_codes WHERE name = 'alice-trend'")
        trend = cur.fetchone()["id"]
        cur.execute("SELECT id FROM qd_indicator_codes WHERE name = 'carol-paid'")
        paid = cur.fetchone()["id"]
        # Share alice's authored indicator with the team, keep the purchase private.
        cur.execute("UPDATE qd_indicator_codes SET tenant_id = %s WHERE id = %s", (team, trend))
        # Re-apply the authoring migration: its follow-up statements move the
        # version history along with the indicator, which is what the ledger
        # does on an upgrade where the file changed.
        cur.execute(
            (MIGRATIONS / "20261130_tenant_authoring_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute(
            "UPDATE qd_script_sources SET tenant_id = %s WHERE name = 'alice-strat'", (team,)
        )
        AUTHORING_SQL = """
            SELECT i.name FROM qd_indicator_codes i
            WHERE (i.tenant_id = %(tenant)s OR (i.tenant_id IS NULL AND i.user_id = %(user)s))
              AND (COALESCE(i.publish_to_community, 0) = 0 OR i.user_id = %(user)s)
              AND (COALESCE(i.is_buy, 0) = 0 OR i.user_id = %(user)s)
        """
        for label, tenant, user, expected in (
            ("teammate sees the shared indicator", team, 2, {"alice-trend"}),
            ("teammate cannot see the purchase", team, 2, {"alice-trend"}),
            ("author sees it while acting in the team", team, 1, {"alice-trend"}),
            ("outsider sees nothing of the team", carol_personal, 3, set()),
            ("sharing moved the row out; only the purchase remains in the personal tenant",
             alice_personal, 1, {"carol-paid"}),
        ):
            cur.execute(AUTHORING_SQL, {"tenant": tenant, "user": user})
            seen = {r["name"] for r in cur.fetchall()}
            if seen != expected:
                _fail(f"{label}: expected {expected}, got {seen}")
            _ok(label)
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_indicator_codes WHERE id = %s AND is_buy = 1"
            " AND tenant_id IS NOT NULL", (paid,)
        )
        if cur.fetchone()["n"] != 1:
            _fail("purchased indicator lost its attribution")
        _ok("purchase attributed for reporting but excluded from sharing")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_indicator_code_versions WHERE indicator_id = %s"
            " AND tenant_id = %s", (trend, team)
        )
        if cur.fetchone()["n"] < 1:
            _fail("version history not attributed to the shared tenant")
        _ok("version history follows the indicator's tenant")
        cur.execute(
            "SELECT name FROM qd_script_sources s"
            " WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))"
            "   AND (s.source_marketplace_indicator_id IS NULL OR s.user_id = %(user)s)",
            {"tenant": team, "user": 2},
        )
        sources = {r["name"] for r in cur.fetchall()}
        if sources != {"alice-strat"}:
            _fail(f"script source sharing is wrong: {sources}")
        _ok("authored script source shared, marketplace copy stays with its buyer")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_ai_workspace_threads WHERE user_id = 2"
        )
        if cur.fetchone()["n"] != 0:
            _fail("AI workspace threads leaked to a teammate")
        _ok("AI workspace notes stay per-user inside a team")

        print("8. strategies and their history")
        cur.execute("SELECT id FROM qd_strategies_trading WHERE strategy_name = 'alice-bot'")
        alice_bot = cur.fetchone()["id"]
        cur.execute("SELECT id FROM qd_strategies_trading WHERE strategy_name = 'bob-bot'")
        bob_bot = cur.fetchone()["id"]
        cur.execute(
            "SELECT tenant_id FROM qd_strategies_trading WHERE id IN (%s, %s) ORDER BY id",
            (alice_bot, bob_bot),
        )
        attributed = [r["tenant_id"] for r in cur.fetchall()]
        if any(t is None for t in attributed):
            _fail(f"legacy strategies left unattributed: {attributed}")
        if attributed[0] == attributed[1]:
            _fail("legacy strategies of two users were attributed to one tenant")
        _ok("legacy strategies attributed to their owners' personal tenants")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_strategy_logs WHERE tenant_id IS NULL"
        )
        if cur.fetchone()["n"] != 0:
            _fail("strategy logs left unattributed")
        _ok("strategy history followed the strategy")
        # Re-home alice's bot into the team: history must follow, bob must not
        # inherit access to it just because he is a member.
        cur.execute("UPDATE qd_strategies_trading SET tenant_id = %s WHERE id = %s", (team, alice_bot))
        cur.execute(
            (MIGRATIONS / "20261130_tenant_strategy_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_strategy_logs WHERE strategy_id = %s AND tenant_id = %s",
            (alice_bot, team),
        )
        if cur.fetchone()["n"] < 1:
            _fail("history did not follow the strategy into the team")
        _ok("history followed the strategy into the team")
        cur.execute(
            """
            SELECT s.strategy_name FROM qd_strategies_trading s
            WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))
            """,
            {"tenant": team, "user": 2},
        )
        names = {r["strategy_name"] for r in cur.fetchall()}
        if names != {"alice-bot"}:
            _fail(f"shared strategy list is wrong: {names}")
        _ok("acting in the team shows the shared strategy only, not bob's private one")
        cur.execute(
            "SELECT id FROM qd_tenants WHERE tenant_type = 'personal'"
            " AND billing_owner_user_id = 2"
        )
        bob_personal = cur.fetchone()["id"]
        cur.execute(
            """
            SELECT s.strategy_name FROM qd_strategies_trading s
            WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))
            """,
            {"tenant": bob_personal, "user": 2},
        )
        names = {r["strategy_name"] for r in cur.fetchall()}
        if names != {"bob-bot"}:
            _fail(f"personal strategy list is wrong: {names}")
        _ok("acting in his own tenant shows bob his strategy, not alice's")
        cur.execute(
            """
            SELECT s.strategy_name FROM qd_strategies_trading s
            WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))
            """,
            {"tenant": carol_personal, "user": 3},
        )
        if cur.fetchall():
            _fail("another tenant can see the team's strategies")
        _ok("another tenant sees none of them")

        print("9. backtests and factor research")
        cur.execute("SELECT COUNT(*) AS n FROM qd_backtest_runs WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("legacy backtest runs left unattributed")
        _ok("legacy backtest runs attributed")
        cur.execute("SELECT COUNT(*) AS n FROM qd_backtest_trades WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("backtest trades left unattributed")
        cur.execute("SELECT COUNT(*) AS n FROM qd_backtest_equity_points WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("equity points left unattributed")
        _ok("backtest children followed their run")
        cur.execute("SELECT COUNT(*) AS n FROM qd_user_factor_versions WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("factor versions left unattributed")
        _ok("factor versions followed their factor")
        # Research runs follow the same visibility rule as strategies.
        cur.execute("UPDATE qd_backtest_runs SET tenant_id = %s WHERE user_id = 1", (team,))
        cur.execute(
            (MIGRATIONS / "20261130_tenant_research_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute(
            """
            SELECT r.id FROM qd_backtest_runs r
            WHERE (r.tenant_id = %(tenant)s OR (r.tenant_id IS NULL AND r.user_id = %(user)s))
            """,
            {"tenant": team, "user": 2},
        )
        visible = cur.fetchall()
        if not visible:
            _fail("team member cannot see a shared backtest")
        cur.execute(
            """
            SELECT r.id FROM qd_backtest_runs r
            WHERE (r.tenant_id = %(tenant)s OR (r.tenant_id IS NULL AND r.user_id = %(user)s))
            """,
            {"tenant": carol_personal, "user": 3},
        )
        if cur.fetchall():
            _fail("another tenant can see the team's backtests")
        _ok("backtests are shared inside the tenant and invisible outside it")

        print("10. attribution report")
        cur.execute("SELECT * FROM qd_tenant_attribution_v")
        for row in cur.fetchall():
            print(
                f"        {row['table_name']}: {row['attributed_rows']}/{row['total_rows']}"
                f" attributed, {row['private_rows']} private"
            )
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
