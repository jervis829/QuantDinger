-- Step 8 of the tenancy rollout: backtests and factor research.
--
-- Research artifacts are the last purely additive domain before positions:
-- nothing here moves money or opens an order, so the rule can be simple.
--
-- 1. Authored factors (`qd_user_factors`) are shared content, like indicators
--    and script sources. Their version history follows the factor.
-- 2. A backtest run belongs to the tenant that submitted it. Its trades and
--    equity points are children of the run and follow it.
-- 3. Legacy rows are attributed to the owner's personal tenant only.
--
-- The interesting case is *reading someone else's strategy*: a teammate can
-- already see a shared strategy, and a backtest of it is team knowledge. What
-- must not happen is a backtest of a licensed source leaking to a teammate who
-- never bought that source - that rule lives in `script_source`, which the
-- backtest resolves before running, so it needs no new predicate here.
--
-- Everything is additive and nullable; every statement is re-runnable.

-- =============================================================================
-- 1. Custom factors
-- =============================================================================

ALTER TABLE qd_user_factors
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_user_factors_tenant
    ON qd_user_factors(tenant_id);

UPDATE qd_user_factors AS f
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE f.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = f.user_id;

ALTER TABLE qd_user_factor_versions
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_user_factor_versions_tenant
    ON qd_user_factor_versions(tenant_id);

-- First attribution, then the cascade (same two-pass shape as step 7) so a
-- factor that is later re-homed keeps its history readable to the team.
UPDATE qd_user_factor_versions AS v
SET tenant_id = f.tenant_id
FROM qd_user_factors AS f
WHERE v.factor_id = f.id
  AND f.tenant_id IS NOT NULL
  AND v.tenant_id IS DISTINCT FROM f.tenant_id;

-- =============================================================================
-- 2. Backtest runs
-- =============================================================================

ALTER TABLE qd_backtest_runs
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_backtest_runs_tenant
    ON qd_backtest_runs(tenant_id);

UPDATE qd_backtest_runs AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_backtest_trades
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_backtest_trades_tenant
    ON qd_backtest_trades(tenant_id);

UPDATE qd_backtest_trades AS d
SET tenant_id = r.tenant_id
FROM qd_backtest_runs AS r
WHERE d.run_id = r.id
  AND r.tenant_id IS NOT NULL
  AND d.tenant_id IS DISTINCT FROM r.tenant_id;

-- Equity points carry no owner column at all: the run is their only owner.
ALTER TABLE qd_backtest_equity_points
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_backtest_equity_points_tenant
    ON qd_backtest_equity_points(tenant_id);

UPDATE qd_backtest_equity_points AS p
SET tenant_id = r.tenant_id
FROM qd_backtest_runs AS r
WHERE p.run_id = r.id
  AND r.tenant_id IS NOT NULL
  AND p.tenant_id IS DISTINCT FROM r.tenant_id;

-- =============================================================================
-- 3. Factor research runs
-- =============================================================================

ALTER TABLE qd_factor_research_runs
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_factor_research_runs_tenant
    ON qd_factor_research_runs(tenant_id);

UPDATE qd_factor_research_runs AS f
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE f.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = f.user_id;

-- =============================================================================
-- 4. Attribution report
-- =============================================================================
-- DROP + CREATE because CREATE OR REPLACE VIEW cannot add columns.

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
FROM qd_strategy_positions
UNION ALL
SELECT 'qd_backtest_runs', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_backtest_runs
UNION ALL
SELECT 'qd_factor_research_runs', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_factor_research_runs
UNION ALL
SELECT 'qd_user_factors', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_user_factors;
