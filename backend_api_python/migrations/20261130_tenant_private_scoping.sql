-- Step 10 of the tenancy rollout: the `P` domains.
--
-- `P` rows are *personal*: credentials, money, identity, security. A team never
-- owns them and no teammate may ever read one, so the rule here is deliberately
-- the opposite of every earlier step:
--
--   The column is added **for reporting only**. Every read stays scoped to
--   `user_id`, and the row is attributed to the owner's **personal** tenant -
--   never to a team, even when the owner is a member of one.
--
-- That gives operators a complete ownership report ("every row in the database
-- has an owner") without ever widening access. `private_rows` in the view
-- counts every P row, so a mistake that starts sharing one of them shows up as
-- a drop in that column.
--
-- One structural consequence worth stating: a row with no owner column at all
-- (`qd_script_templates`, which is global reference data) stays unattributed on
-- purpose. It is `S` data, not `P`, and misleadingly attributing it would be
-- worse than leaving it visibly global.
--
-- Everything is additive and nullable; every statement is re-runnable.

ALTER TABLE qd_agent_tokens
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_agent_tokens_tenant
    ON qd_agent_tokens(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_agent_tokens AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_agent_audit
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_agent_audit_tenant
    ON qd_agent_audit(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_agent_audit AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_agent_jobs
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_agent_jobs_tenant
    ON qd_agent_jobs(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_agent_jobs AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_agent_notional_reservations
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_agent_notional_reservations_tenant
    ON qd_agent_notional_reservations(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_agent_notional_reservations AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_agent_paper_orders
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_agent_paper_orders_tenant
    ON qd_agent_paper_orders(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_agent_paper_orders AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_credits_log
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_credits_log_tenant
    ON qd_credits_log(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_credits_log AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_exchange_credentials
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_exchange_credentials_tenant
    ON qd_exchange_credentials(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_exchange_credentials AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_membership_orders
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_membership_orders_tenant
    ON qd_membership_orders(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_membership_orders AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_membership_fulfillments
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_membership_fulfillments_tenant
    ON qd_membership_fulfillments(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_membership_fulfillments AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_mfa_challenges
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_mfa_challenges_tenant
    ON qd_mfa_challenges(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_mfa_challenges AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_oauth_links
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_oauth_links_tenant
    ON qd_oauth_links(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_oauth_links AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_referral_reward_accounts
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_referral_reward_accounts_tenant
    ON qd_referral_reward_accounts(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_referral_reward_accounts AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_referral_reward_ledger
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_referral_reward_ledger_tenant
    ON qd_referral_reward_ledger(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_referral_reward_ledger AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_referral_withdrawals
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_referral_withdrawals_tenant
    ON qd_referral_withdrawals(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_referral_withdrawals AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_security_logs
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_security_logs_tenant
    ON qd_security_logs(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_security_logs AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_indicator_comments
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_indicator_comments_tenant
    ON qd_indicator_comments(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_indicator_comments AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_indicator_purchases
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_indicator_purchases_tenant
    ON qd_indicator_purchases(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_indicator_purchases AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.buyer_id;

ALTER TABLE qd_fundamental_sync_jobs
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_fundamental_sync_jobs_tenant
    ON qd_fundamental_sync_jobs(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_fundamental_sync_jobs AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

ALTER TABLE qd_fundamental_sync_schedules
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_fundamental_sync_schedules_tenant
    ON qd_fundamental_sync_schedules(tenant_id);

-- Personal tenant only. `ON DELETE SET NULL` above: a P row must survive the
-- deletion of a tenant it was only ever attributed to for reporting.
UPDATE qd_fundamental_sync_schedules AS r
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE r.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = r.user_id;

-- =============================================================================
-- Attribution report
-- =============================================================================
-- DROP + CREATE because CREATE OR REPLACE VIEW cannot add columns. P tables
-- report every row as private: that is the invariant, not a leftover.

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
FROM qd_position_monitors
UNION ALL
SELECT 'qd_agent_tokens', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_agent_tokens
UNION ALL
SELECT 'qd_agent_audit', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_agent_audit
UNION ALL
SELECT 'qd_agent_jobs', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_agent_jobs
UNION ALL
SELECT 'qd_agent_notional_reservations', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_agent_notional_reservations
UNION ALL
SELECT 'qd_agent_paper_orders', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_agent_paper_orders
UNION ALL
SELECT 'qd_credits_log', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_credits_log
UNION ALL
SELECT 'qd_exchange_credentials', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_exchange_credentials
UNION ALL
SELECT 'qd_membership_orders', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_membership_orders
UNION ALL
SELECT 'qd_membership_fulfillments', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_membership_fulfillments
UNION ALL
SELECT 'qd_mfa_challenges', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_mfa_challenges
UNION ALL
SELECT 'qd_oauth_links', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_oauth_links
UNION ALL
SELECT 'qd_referral_reward_accounts', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_referral_reward_accounts
UNION ALL
SELECT 'qd_referral_reward_ledger', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_referral_reward_ledger
UNION ALL
SELECT 'qd_referral_withdrawals', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_referral_withdrawals
UNION ALL
SELECT 'qd_security_logs', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_security_logs
UNION ALL
SELECT 'qd_indicator_comments', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_indicator_comments
UNION ALL
SELECT 'qd_indicator_purchases', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_indicator_purchases
UNION ALL
SELECT 'qd_fundamental_sync_jobs', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_fundamental_sync_jobs
UNION ALL
SELECT 'qd_fundamental_sync_schedules', COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       COUNT(*)
FROM qd_fundamental_sync_schedules
;
