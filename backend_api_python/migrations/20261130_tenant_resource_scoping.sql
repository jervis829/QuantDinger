-- Step 4 of the tenancy rollout: attribute shared resources to a tenant.
--
-- Applied domains in this component: watchlists (``qd_watchlist``) and strategy
-- universes (``qd_universes``, with ``qd_universe_snapshots`` following its
-- parent universe).
--
-- Attribution rule
-- ----------------
-- * Existing rows are attributed to their owner's *personal* tenant. They keep
--   their ``user_id`` and stay visible only to that user, which is exactly the
--   access rule that applied before this migration.
-- * New rows written through tenant-aware code paths carry the active tenant;
--   a team tenant makes them visible to every active member.
-- * ``tenant_id`` stays NULL-able on purpose. A NULL row means "not yet
--   attributed" (for example a row inserted by a worker during the upgrade
--   window) and remains visible only to its ``user_id`` owner.
--
-- Nothing is deleted. Re-running this component is safe: the backfill only
-- touches rows whose ``tenant_id`` is still NULL.

-- =============================================================================
-- 1. Watchlist
-- =============================================================================

ALTER TABLE qd_watchlist
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_watchlist_tenant
    ON qd_watchlist(tenant_id);

-- Uniqueness moves from "per user" to "per tenant".
--
-- The legacy constraint must be dropped, not kept: with it in place a user who
-- belongs to a team tenant could not add an asset they already track in their
-- personal tenant (same user_id + asset_id). The legacy rule is re-expressed as
-- a partial index over unattributed rows so old data stays collision-free while
-- it waits for attribution.
ALTER TABLE qd_watchlist
    DROP CONSTRAINT IF EXISTS uq_watchlist_user_asset;

CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_tenant_asset
    ON qd_watchlist(tenant_id, asset_id)
    WHERE tenant_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_legacy_user_asset
    ON qd_watchlist(user_id, asset_id)
    WHERE tenant_id IS NULL;

UPDATE qd_watchlist AS w
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE w.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = w.user_id;

-- =============================================================================
-- 2. Strategy universes
-- =============================================================================

ALTER TABLE qd_universes
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_universes_tenant
    ON qd_universes(tenant_id, updated_at DESC);

-- A tenant may not hold two custom universes with the same code. System
-- universes stay global and are excluded.
CREATE UNIQUE INDEX IF NOT EXISTS uq_universes_tenant_code
    ON qd_universes(tenant_id, code)
    WHERE is_system = FALSE AND tenant_id IS NOT NULL;

UPDATE qd_universes AS u
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE u.tenant_id IS NULL
  AND u.is_system = FALSE
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = u.user_id;

-- Snapshots inherit the universe's tenant for query convenience; the universe
-- row stays the authority.
ALTER TABLE qd_universe_snapshots
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_universe_snapshots_tenant
    ON qd_universe_snapshots(tenant_id);

UPDATE qd_universe_snapshots AS s
SET tenant_id = u.tenant_id
FROM qd_universes AS u
WHERE s.tenant_id IS NULL
  AND u.id = s.universe_id
  AND u.tenant_id IS NOT NULL;

-- =============================================================================
-- 3. Attribution report
-- =============================================================================
-- Left in place as a queryable view so operators can confirm the upgrade kept
-- every legacy row reachable by exactly one owner.

-- The column list is part of this migration's contract: a later migration
-- that appends columns must DROP the view first, because
-- CREATE OR REPLACE VIEW cannot add columns.
CREATE OR REPLACE VIEW qd_tenant_attribution_v AS
SELECT 'qd_watchlist'::text AS table_name,
       COUNT(*) AS total_rows,
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL) AS attributed_rows,
       COUNT(*) FILTER (WHERE tenant_id IS NULL) AS unattributed_rows,
       0::bigint AS private_rows
FROM qd_watchlist
UNION ALL
SELECT 'qd_universes',
       COUNT(*),
       COUNT(*) FILTER (WHERE tenant_id IS NOT NULL),
       COUNT(*) FILTER (WHERE tenant_id IS NULL),
       0::bigint
FROM qd_universes;
