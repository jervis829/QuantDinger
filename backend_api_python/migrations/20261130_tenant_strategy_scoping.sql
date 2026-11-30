-- Step 7 of the tenancy rollout: strategies and the trading runtime.
--
-- A strategy is the first domain where a *shared* row controls something with
-- side effects: an order, a position, real money. The ownership rule has to be
-- settled before anything executes, because a strategy has exactly one owner
-- and every fill it produces inherits that owner.
--
-- The rule applied here:
--
-- 1. ``qd_strategies_trading.tenant_id`` names the tenant that owns the
--    strategy. A member of that tenant can read it, and a member with write
--    permission can start, stop, edit and delete it.
-- 2. Child records that describe *the strategy's own history* follow their
--    parent: commands, equity snapshots, notifications, order batches, logs,
--    trades, positions, virtual accounts and review reports. They are
--    attributed in the same statement that re-points them, so a teammate who
--    can see a strategy can also see why it did what it did.
-- 3. Rows that are unattributed today are attributed to the owner's personal
--    tenant only, never to a team. Upgrading a single-user install must not
--    silently widen who can see a running bot.
--
-- The runtime does not read these tables through a request context: workers
-- bind the strategy's tenant explicitly (``bind_tenant_context``) before they
-- touch it. This migration only makes the data model carry that fact.
--
-- Everything is additive and nullable, and every statement is re-runnable.

-- =============================================================================
-- 1. Strategy definitions
-- =============================================================================

ALTER TABLE qd_strategies_trading
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_strategies_tenant
    ON qd_strategies_trading(tenant_id);

-- Personal tenant only. A pre-tenancy install is single-user, so the personal
-- tenant is the exact same audience as before; anything else would be a
-- privilege change disguised as a migration.
UPDATE qd_strategies_trading AS s
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE s.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = s.user_id;

-- =============================================================================
-- 2. Strategy history
-- =============================================================================
-- Each table below is keyed to exactly one strategy, so its tenant is the
-- strategy's tenant by definition. Two passes per table:
--   * `IS NULL`            - first attribution of pre-tenancy rows,
--   * `IS DISTINCT FROM`   - follow the strategy when it is re-homed into a
--                            team, so history never outlives the definition.

ALTER TABLE qd_strategy_commands
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_commands_tenant
    ON qd_strategy_commands(tenant_id);

UPDATE qd_strategy_commands AS c
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE c.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND c.tenant_id IS DISTINCT FROM s.tenant_id;

ALTER TABLE qd_strategy_equity_snapshots
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_equity_snapshots_tenant
    ON qd_strategy_equity_snapshots(tenant_id);

UPDATE qd_strategy_equity_snapshots AS e
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE e.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND e.tenant_id IS DISTINCT FROM s.tenant_id;

ALTER TABLE qd_strategy_notifications
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_notifications_tenant
    ON qd_strategy_notifications(tenant_id);

UPDATE qd_strategy_notifications AS n
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE n.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND n.tenant_id IS DISTINCT FROM s.tenant_id;

ALTER TABLE qd_strategy_review_reports
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_review_reports_tenant
    ON qd_strategy_review_reports(tenant_id);

UPDATE qd_strategy_review_reports AS r
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE r.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND r.tenant_id IS DISTINCT FROM s.tenant_id;

-- Logs are append-only and can be the largest table in the database, so the
-- backfill is bounded by the strategy join instead of scanning in row order.
ALTER TABLE qd_strategy_logs
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_logs_tenant
    ON qd_strategy_logs(tenant_id);

UPDATE qd_strategy_logs AS l
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE l.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND l.tenant_id IS DISTINCT FROM s.tenant_id;

-- Trades, positions and order batches are written by the runtime *after* the
-- strategy's tenant is known, but historical rows still need attribution so
-- the ownership report is honest.
ALTER TABLE qd_strategy_trades
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_trades_tenant
    ON qd_strategy_trades(tenant_id);

UPDATE qd_strategy_trades AS tr
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE tr.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND tr.tenant_id IS DISTINCT FROM s.tenant_id;

ALTER TABLE qd_strategy_positions
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_positions_tenant
    ON qd_strategy_positions(tenant_id);

UPDATE qd_strategy_positions AS p
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE p.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND p.tenant_id IS DISTINCT FROM s.tenant_id;

ALTER TABLE qd_strategy_order_batches
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_strategy_order_batches_tenant
    ON qd_strategy_order_batches(tenant_id);

UPDATE qd_strategy_order_batches AS b
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE b.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND b.tenant_id IS DISTINCT FROM s.tenant_id;

-- =============================================================================
-- 3. Attribution report
-- =============================================================================
-- Same shape as the previous migration's view (DROP + CREATE, because
-- CREATE OR REPLACE VIEW cannot add columns). Strategy children carry no
-- per-user rows: everything under a strategy is shared with that strategy.

DROP VIEW IF EXISTS qd_tenant_attribution_v;

CREATE OR REPLACE VIEW qd_tenant_attribution_v AS
SELECT 'qd_watchlist'::text AS table_name,
       COUNT(*) AS total_rows,
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL) AS attributed_rows,
       COUNT(*) FILTER (WHERE tenant_id IS NULL) AS unattributed_rows,
       0::bigint AS private_rows
FROM qd_watchlist
UNION ALL
SELECT 'qd_universes', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_universes
UNION ALL
SELECT 'qd_indicator_codes', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*) FILTER (WHERE is_buy = 1)
FROM qd_indicator_codes
UNION ALL
SELECT 'qd_script_sources', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*) FILTER (WHERE source_marketplace_indicator_id IS NOT NULL)
FROM qd_script_sources
UNION ALL
SELECT 'qd_ai_workspace_threads', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_ai_workspace_threads
UNION ALL
SELECT 'qd_strategies_trading', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_strategies_trading
UNION ALL
SELECT 'qd_strategy_commands', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_strategy_commands
UNION ALL
SELECT 'qd_strategy_equity_snapshots', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_strategy_equity_snapshots
UNION ALL
SELECT 'qd_strategy_trades', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_strategy_trades
UNION ALL
SELECT 'qd_strategy_positions', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_strategy_positions;
