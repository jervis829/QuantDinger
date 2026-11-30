-- Step 9 of the tenancy rollout: portfolio, positions and alerts.
--
-- This is the read-heavy, order-adjacent domain: the manual book a person
-- tracks, the monitors that watch it, and the alerts that fire on it. None of
-- these rows place an order by themselves - execution stays keyed to the
-- credentials that own it (see section 3) - so the rule is the same one used
-- for every other authored domain:
--
-- 1. A manual position belongs to the tenant that recorded it. A teammate sees
--    the team's book and can keep it current.
-- 2. Alerts and monitors belong to the tenant, and point at positions in the
--    same tenant; the join in the query already carries both sides.
-- 3. Rebalance plans follow the strategy they were generated for, so a plan
--    cannot outlive the strategy's audience.
-- 4. Pre-tenancy rows are attributed to the owner's personal tenant only.
--
-- Deliberately **not** tenant-scoped:
--
--   * `qd_quick_trades`, `qd_position_reservations`, `pending_orders` and the
--     live-order bindings. Those rows are the state of a *credential*: one
--     exchange account, one set of API keys, one order book. Sharing them
--     between teammates would let one person cancel or reconcile another's
--     live order. They stay provider/owner keyed, exactly like the `P` domains,
--     and inherit their tenant through the strategy or credential row.
--
-- Everything is additive and nullable; every statement is re-runnable.

-- =============================================================================
-- 1. Manual positions
-- =============================================================================

ALTER TABLE qd_manual_positions
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_manual_positions_tenant
    ON qd_manual_positions(tenant_id);

UPDATE qd_manual_positions AS p
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE p.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = p.user_id;

-- =============================================================================
-- 2. Alerts and monitors
-- =============================================================================

ALTER TABLE qd_position_alerts
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_position_alerts_tenant
    ON qd_position_alerts(tenant_id);

-- An alert is scoped by its own tenant; the position it watches is in the same
-- tenant by construction (both are written from one request context). Rows
-- whose position was already attributed inherit that tenant so a shared
-- position never shows an alert nobody can open.
UPDATE qd_position_alerts AS a
SET tenant_id = p.tenant_id
FROM qd_manual_positions AS p
WHERE a.tenant_id IS NULL
  AND a.position_id = p.id
  AND p.tenant_id IS NOT NULL;

UPDATE qd_position_alerts AS a
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE a.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = a.user_id;

ALTER TABLE qd_position_monitors
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_position_monitors_tenant
    ON qd_position_monitors(tenant_id);

UPDATE qd_position_monitors AS m
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE m.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = m.user_id;

-- =============================================================================
-- 3. Rebalance plans follow their strategy
-- =============================================================================
-- A plan is generated *for* a strategy, so its audience is that strategy's
-- audience. Plans without a strategy (portfolio-level) fall back to the owner.

ALTER TABLE qd_portfolio_rebalance_plans
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_portfolio_rebalance_plans_tenant
    ON qd_portfolio_rebalance_plans(tenant_id);

UPDATE qd_portfolio_rebalance_plans AS b
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE b.tenant_id IS NULL
  AND b.strategy_id = s.id
  AND s.tenant_id IS NOT NULL;

UPDATE qd_portfolio_rebalance_plans AS b
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE b.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = b.user_id;

-- Follow the strategy if it is later re-homed into a team, so a plan never
-- shows an audience the strategy no longer has.
UPDATE qd_portfolio_rebalance_plans AS b
SET tenant_id = s.tenant_id
FROM qd_strategies_trading AS s
WHERE b.strategy_id = s.id
  AND s.tenant_id IS NOT NULL
  AND b.tenant_id IS DISTINCT FROM s.tenant_id;

ALTER TABLE qd_portfolio_rebalance_orders
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_portfolio_rebalance_orders_tenant
    ON qd_portfolio_rebalance_orders(tenant_id);

UPDATE qd_portfolio_rebalance_orders AS o
SET tenant_id = b.tenant_id
FROM qd_portfolio_rebalance_plans AS b
WHERE o.plan_id = b.plan_id
  AND b.tenant_id IS NOT NULL
  AND o.tenant_id IS DISTINCT FROM b.tenant_id;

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
FROM qd_user_factors
UNION ALL
SELECT 'qd_manual_positions', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_manual_positions
UNION ALL
SELECT 'qd_position_alerts', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_position_alerts
UNION ALL
SELECT 'qd_position_monitors', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL), 0::bigint
FROM qd_position_monitors;
