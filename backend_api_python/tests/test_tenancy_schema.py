"""Static invariants for the tenancy migrations.

These run without PostgreSQL so a schema regression fails in every CI job, not
only in the release gate. Live database verification lives in
``tests/integration`` (see docs/architecture/TENANT_ISOLATION_TESTS.md).
"""
from __future__ import annotations

import re
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
ORGS = MIGRATIONS / "20261130_tenant_organizations.sql"
SCOPING = MIGRATIONS / "20261130_tenant_resource_scoping.sql"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_tenancy_migrations_exist():
    assert ORGS.exists(), "organizations migration missing"
    assert SCOPING.exists(), "resource scoping migration missing"


def test_organizations_from_scratch_are_idempotent():
    sql = _read(ORGS)
    for table in ("qd_tenants", "qd_tenant_members", "qd_tenant_invites", "qd_tenant_audit"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    # Every index must be retry-safe too.
    index_statements = re.findall(r"CREATE (?:UNIQUE )?INDEX[^;]+;", sql)
    assert index_statements
    for statement in index_statements:
        assert "IF NOT EXISTS" in statement


def test_upgrade_never_drops_or_rewrites_user_data():
    """Legacy data must be *attributed*, never deleted or overwritten."""
    for path in (ORGS, SCOPING):
        sql = _read(path).upper()
        assert "DROP TABLE" not in sql
        assert "TRUNCATE" not in sql
        assert "DELETE FROM" not in sql
        # The only UPDATEs allowed are the additive attribution ones.
        for statement in re.findall(r"UPDATE [^;]+;", sql):
            assert "SET TENANT_ID" in statement or "SET STATUS" in statement or "SET ROLE" in statement


def test_tenant_columns_stay_nullable():
    """NULL means 'not yet attributed' and is a supported, visible state."""
    sql = _read(SCOPING).upper()
    assert "ADD COLUMN IF NOT EXISTS TENANT_ID INTEGER REFERENCES QD_TENANTS(ID) ON DELETE CASCADE" in sql
    assert "TENANT_ID INTEGER NOT NULL" not in sql


def test_watchlist_uniqueness_moves_to_tenant_scope():
    sql = _read(SCOPING)
    assert "DROP CONSTRAINT IF EXISTS uq_watchlist_user_asset" in sql
    assert "uq_watchlist_tenant_asset" in sql
    # Legacy rows keep their original per-user uniqueness.
    assert "uq_watchlist_legacy_user_asset" in sql
    assert "WHERE tenant_id IS NULL" in sql


def test_watchlist_backfill_targets_personal_tenants_only():
    sql = _read(SCOPING)
    update = re.search(r"UPDATE qd_watchlist AS w(.*?);", sql, re.S).group(1)
    assert "tenant_type = 'personal'" in update
    assert "billing_owner_user_id = w.user_id" in update
    assert "w.tenant_id IS NULL" in update, "must only touch unattributed rows"


def test_universe_backfill_skips_system_universes():
    sql = _read(SCOPING)
    update = re.search(r"UPDATE qd_universes AS u(.*?);", sql, re.S).group(1)
    assert "u.is_system = FALSE" in update


def test_single_owner_per_tenant_is_enforced_by_the_database():
    sql = _read(ORGS)
    owner_index = re.search(
        r"CREATE UNIQUE INDEX IF NOT EXISTS uq_tenant_members_single_owner.*?;", sql, re.S
    )
    assert owner_index, "partial unique index on owner missing"
    assert "WHERE role = 'owner' AND status = 'active'" in owner_index.group(0)


def test_invite_tokens_are_stored_as_hashes_only():
    sql = _read(ORGS)
    invites = re.search(r"CREATE TABLE IF NOT EXISTS qd_tenant_invites \((.*?)\n\);", sql, re.S).group(1)
    assert "token_hash" in invites
    assert re.search(r"^\s+token\s", invites, re.M) is None, "no plaintext token column allowed"


def test_membership_status_constrained():
    sql = _read(ORGS)
    members = re.search(r"CREATE TABLE IF NOT EXISTS qd_tenant_members \((.*?)\n\);", sql, re.S).group(1)
    assert "role IN ('owner', 'admin', 'member', 'viewer')" in members
    assert "status IN ('active', 'suspended')" in members


def test_personal_tenant_is_unique_per_user():
    sql = _read(ORGS)
    assert "uq_tenants_personal_owner_code" in sql
    assert "WHERE tenant_type = 'personal'" in sql


def test_one_pending_invite_per_email_per_tenant():
    sql = _read(ORGS)
    idx = re.search(r"CREATE UNIQUE INDEX IF NOT EXISTS uq_tenant_invites_pending.*?;", sql, re.S)
    assert idx and "status = 'pending'" in idx.group(0)


def test_migrations_are_registered_in_bootstrap_order():
    """Registration order matters: orgs before scoping (scoping reads tenants)."""
    db_py = (Path(__file__).resolve().parent.parent / "app" / "utils" / "db.py").read_text(encoding="utf-8")
    orgs_at = db_py.index("tenant-organizations-20261130")
    scoping_at = db_py.index("tenant-resource-scoping-20261130")
    assert orgs_at < scoping_at
    # Backfill components must be able to re-run on an upgraded database.
    assert "baseline_table" in db_py[orgs_at:scoping_at + 400]


def test_attribution_view_exists_for_operators():
    sql = _read(SCOPING)
    assert "CREATE OR REPLACE VIEW qd_tenant_attribution_v" in sql
    # Reported per table (two branches of the UNION).
    view = sql.split("CREATE OR REPLACE VIEW qd_tenant_attribution_v", 1)[1]
    assert "FROM qd_watchlist" in view and "FROM qd_universes" in view
    assert view.count("tenant_id IS NULL") == 2


AUTHORING = MIGRATIONS / "20261130_tenant_authoring_scoping.sql"
STRATEGY = MIGRATIONS / "20261130_tenant_strategy_scoping.sql"


def test_authoring_and_strategy_migrations_exist():
    assert AUTHORING.exists(), "authoring scoping migration missing"
    assert STRATEGY.exists(), "strategy scoping migration missing"


def test_every_strategy_child_table_carries_a_tenant_column():
    """A child row that loses its tenant is a row the runtime cannot scope."""
    sql = _read(STRATEGY)
    children = (
        "qd_strategy_commands",
        "qd_strategy_equity_snapshots",
        "qd_strategy_notifications",
        "qd_strategy_review_reports",
        "qd_strategy_logs",
        "qd_strategy_trades",
        "qd_strategy_positions",
        "qd_strategy_order_batches",
    )
    for table in children:
        block = sql.split(f"ALTER TABLE {table}", 1)
        assert len(block) == 2, f"{table} has no tenant column"
        assert "ADD COLUMN IF NOT EXISTS tenant_id" in block[1][:200], table
        assert f"idx_{table.replace('qd_', '', 1)}_tenant" in sql or f"{table}(tenant_id)" in sql


def test_strategy_history_follows_its_strategy():
    """Attribution must survive a strategy being re-homed into a team."""
    sql = _read(STRATEGY)
    for table in (
        "qd_strategy_commands",
        "qd_strategy_logs",
        "qd_strategy_equity_snapshots",
        "qd_strategy_trades",
        "qd_strategy_positions",
        "qd_strategy_order_batches",
    ):
        statement = sql.split(f"UPDATE {table} AS", 1)[1].split(";", 1)[0]
        assert "IS DISTINCT FROM" in statement, f"{table} does not follow a re-home"


def test_strategy_backfill_targets_personal_tenants_only():
    sql = _read(STRATEGY)
    backfill = sql.split("UPDATE qd_strategies_trading AS s", 1)[1].split(";", 1)[0]
    assert "tenant_type = 'personal'" in backfill
    assert "billing_owner_user_id = s.user_id" in backfill


def test_strategy_view_replaces_rather_than_extending():
    """CREATE OR REPLACE VIEW cannot add columns; the migration must drop."""
    sql = _read(STRATEGY)
    drop = sql.index("DROP VIEW IF EXISTS qd_tenant_attribution_v")
    create = sql.index("CREATE OR REPLACE VIEW qd_tenant_attribution_v")
    assert drop < create


def test_strategy_migration_is_registered_after_authoring():
    db_py = (Path(__file__).resolve().parent.parent / "app" / "utils" / "db.py").read_text(encoding="utf-8")
    authoring_at = db_py.index("tenant-authoring-scoping-20261130")
    strategy_at = db_py.index("tenant-strategy-scoping-20261130")
    assert authoring_at < strategy_at
    assert "qd_strategies_trading" in db_py[strategy_at:strategy_at + 400]


def test_backfill_task_covers_every_migrated_domain():
    task = (Path(__file__).resolve().parent.parent / "app" / "tasks" / "tenancy.py").read_text(encoding="utf-8")
    for table in (
        "qd_watchlist",
        "qd_universes",
        "qd_indicator_codes",
        "qd_script_sources",
        "qd_strategies_trading",
        "qd_user_factors",
        "qd_backtest_runs",
        "qd_factor_research_runs",
        "qd_manual_positions",
        "qd_exchange_credentials",
        "qd_oauth_links",
    ):
        assert f'("{table}", "user_id")' in task, table
    # History inherits through the migration cascade, not through owner rows.
    assert "qd_strategy_logs" not in task


RESEARCH = MIGRATIONS / "20261130_tenant_research_scoping.sql"


def test_research_migration_exists():
    assert RESEARCH.exists(), "research scoping migration missing"


def test_research_tables_carry_a_tenant_column():
    sql = _read(RESEARCH)
    for table in (
        "qd_user_factors",
        "qd_user_factor_versions",
        "qd_backtest_runs",
        "qd_backtest_trades",
        "qd_backtest_equity_points",
        "qd_factor_research_runs",
    ):
        block = sql.split(f"ALTER TABLE {table}", 1)
        assert len(block) == 2, f"{table} has no tenant column"
        assert "ADD COLUMN IF NOT EXISTS tenant_id" in block[1][:200], table


def test_research_children_follow_their_parent():
    sql = _read(RESEARCH)
    for table in ("qd_user_factor_versions", "qd_backtest_trades", "qd_backtest_equity_points"):
        statement = sql.split(f"UPDATE {table} AS", 1)[1].split(";", 1)[0]
        assert "IS DISTINCT FROM" in statement, f"{table} does not follow its parent"


def test_equity_points_inherit_only_from_their_run():
    """The table has no user_id, so the run is the sole source of ownership."""
    sql = _read(RESEARCH)
    statement = sql.split("UPDATE qd_backtest_equity_points AS", 1)[1].split(";", 1)[0]
    assert "user_id" not in statement.replace("tenant_id", "")
    assert "qd_backtest_runs" in statement


def test_research_view_replaces_rather_than_extending():
    sql = _read(RESEARCH)
    drop = sql.index("DROP VIEW IF EXISTS qd_tenant_attribution_v")
    create = sql.index("CREATE OR REPLACE VIEW qd_tenant_attribution_v")
    assert drop < create


def test_research_migration_is_registered_last():
    db_py = (Path(__file__).resolve().parent.parent / "app" / "utils" / "db.py").read_text(encoding="utf-8")
    strategy_at = db_py.index("tenant-strategy-scoping-20261130")
    research_at = db_py.index("tenant-research-scoping-20261130")
    assert strategy_at < research_at
    assert "qd_backtest_runs" in db_py[research_at:research_at + 400]


PORTFOLIO = MIGRATIONS / "20261130_tenant_portfolio_scoping.sql"


def test_portfolio_migration_exists():
    assert PORTFOLIO.exists(), "portfolio scoping migration missing"


def test_portfolio_tables_carry_a_tenant_column():
    sql = _read(PORTFOLIO)
    for table in (
        "qd_manual_positions",
        "qd_position_alerts",
        "qd_position_monitors",
        "qd_portfolio_rebalance_plans",
        "qd_portfolio_rebalance_orders",
    ):
        block = sql.split(f"ALTER TABLE {table}", 1)
        assert len(block) == 2, f"{table} has no tenant column"
        assert "ADD COLUMN IF NOT EXISTS tenant_id" in block[1][:200], table


def test_rebalance_plan_follows_its_strategy_first():
    """A plan generated for a strategy must not be attributed to the owner."""
    sql = _read(PORTFOLIO)
    block = sql.split("UPDATE qd_portfolio_rebalance_plans AS b", 1)[1]
    strategy_pass = block.split(";", 1)[0]
    owner_pass = block.split(";", 2)[1]
    assert "qd_strategies_trading" in strategy_pass
    assert "tenant_type = 'personal'" not in strategy_pass
    assert "tenant_type = 'personal'" in owner_pass
    assert block.index(strategy_pass) < block.index(owner_pass)


def test_execution_tables_are_deliberately_left_unscoped():
    """Credentials and live orders are not team property."""
    sql = _read(PORTFOLIO)
    for table in ("qd_quick_trades", "qd_position_reservations", "pending_orders"):
        assert f"ALTER TABLE {table}" not in sql, table


def test_portfolio_migration_is_registered_after_research():
    db_py = (Path(__file__).resolve().parent.parent / "app" / "utils" / "db.py").read_text(encoding="utf-8")
    research_at = db_py.index("tenant-research-scoping-20261130")
    portfolio_at = db_py.index("tenant-portfolio-scoping-20261130")
    assert research_at < portfolio_at
    assert "qd_manual_positions" in db_py[portfolio_at:portfolio_at + 400]


PRIVATE = MIGRATIONS / "20261130_tenant_private_scoping.sql"


def test_private_migration_exists():
    assert PRIVATE.exists(), "private scoping migration missing"


def test_private_tables_are_attributed_to_personal_tenants_only():
    """A credential is never a team asset, whatever the owner's memberships."""
    sql = _read(PRIVATE)
    blocks = sql.split("UPDATE ")
    for table in ("qd_exchange_credentials", "qd_credits_log", "qd_mfa_challenges", "qd_oauth_links"):
        block = next(b for b in blocks if b.startswith(table + " AS r"))
        assert "tenant_type = 'personal'" in block
        assert "billing_owner_user_id = r.user_id" in block


def test_private_rows_survive_tenant_deletion():
    """Attribution is reporting metadata; it must not delete the credential."""
    sql = _read(PRIVATE)
    assert "REFERENCES qd_tenants(id) ON DELETE SET NULL" in sql
    assert "REFERENCES qd_tenants(id) ON DELETE CASCADE" not in sql


def test_private_view_reports_every_row_as_private():
    sql = _read(PRIVATE)
    view = sql.split("CREATE OR REPLACE VIEW qd_tenant_attribution_v", 1)[1]
    for table in ("qd_exchange_credentials", "qd_credits_log"):
        block = view.split(f"FROM {table}", 1)[0].rsplit("UNION ALL", 1)[-1]
        assert f"'{table}'" in block
        # total_rows is echoed into private_rows for a P table.
        assert "COUNT(*)" in block and "is_buy" not in block


def test_private_migration_is_registered_after_portfolio():
    db_py = (Path(__file__).resolve().parent.parent / "app" / "utils" / "db.py").read_text(encoding="utf-8")
    portfolio_at = db_py.index("tenant-portfolio-scoping-20261130")
    private_at = db_py.index("tenant-private-scoping-20261130")
    assert portfolio_at < private_at
    assert "qd_exchange_credentials" in db_py[private_at:private_at + 400]


# --------------------------------------------------------------------------- #
# `S` domains: shared infrastructure, never tenant data
# --------------------------------------------------------------------------- #

S_TABLES = (
    "qd_agent_idempotency",
    "qd_event_inbox",
    "qd_execution_stream_health",
    "qd_fundamental_sync_items",
    "qd_login_attempts",
    "qd_oauth_states",
    "qd_process_leases",
    "qd_strategy_runtime_leases",
    "qd_strategy_shard_leases",
    "qd_verification_codes",
    "qd_worker_heartbeats",
    "strategy_runtime_events",
    "strategy_runtime_locks",
    "strategy_runtime_state",
)


def test_shared_tables_never_gain_a_tenant_column():
    """Leases and queues are infrastructure: scoping them would break workers."""
    text = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(MIGRATIONS.glob("20261130_tenant_*.sql"))
    )
    for table in S_TABLES:
        assert f"ALTER TABLE {table}" not in text, table
        assert f"FROM {table}" not in text, table


def test_shared_tables_are_absent_from_the_attribution_report():
    sql = _read(PRIVATE)
    view = sql.split("CREATE OR REPLACE VIEW qd_tenant_attribution_v", 1)[1]
    for table in S_TABLES:
        assert f"FROM {table}\n" not in view, table


def test_every_tenant_column_references_the_tenant_table():
    """A stray INTEGER column would let a dangling id survive."""
    for path in sorted(MIGRATIONS.glob("20261130_tenant_*.sql")):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "ADD COLUMN IF NOT EXISTS tenant_id" in line:
                assert "REFERENCES qd_tenants(id)" in line, (path.name, line)


def test_shared_tables_are_only_read_as_aggregates_in_routes():
    """An S table may reach a response as a count, never as an owner id."""
    import re

    source = (
        Path(__file__).resolve().parent.parent / "app" / "openapi" / "routes" / "health.py"
    ).read_text(encoding="utf-8")
    block = source.split("FROM qd_worker_heartbeats", 1)[0].rsplit("SELECT", 1)[-1]
    assert "COUNT(" in block
    assert not re.search(r"\buser_id\b|\bowner_id\b", block)
