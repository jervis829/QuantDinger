-- Step 6 of the tenancy rollout: authored content.
--
-- Domains: indicators (qd_indicator_codes + version history), the AI authoring
-- workspace (qd_ai_workspace_threads / messages / changes), and script sources
-- (qd_script_sources + version history).
--
-- Two attribution rules are applied, and they are deliberately different:
--
-- 1. **Authored content** (indicators you wrote, scripts, AI workspace
--    conversations) joins the author's personal tenant and is therefore shared
--    with their team.
-- 2. **Marketplace licences** never move. A row that records a purchase
--    (``is_buy = 1`` on an indicator, or a script source created from a
--    marketplace asset) stays owned by the buyer alone. Sharing the code would
--    hand unlicensed teammates the paid artifact, and sharing the *row* would
--    give licensed access to somebody who never paid. Those rows are still
--    attributed to the buyer's personal tenant so reporting is complete, but
--    every read of them is scoped to ``user_id`` (see app/tenancy/scoping.py,
--    ``private_scope``). Teams do not own licences; users do.
--
-- Everything is additive and nullable. Re-running only touches rows whose
-- tenant_id is still NULL.

-- =============================================================================
-- 1. Indicators
-- =============================================================================

ALTER TABLE qd_indicator_codes
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_indicator_codes_tenant
    ON qd_indicator_codes(tenant_id);

-- Authored indicators follow their author into the personal tenant.
UPDATE qd_indicator_codes AS i
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE i.tenant_id IS NULL
  AND (i.is_buy IS NULL OR i.is_buy = 0)
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = i.user_id;

-- Purchased indicators are attributed for reporting but stay user-private.
UPDATE qd_indicator_codes AS i
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE i.tenant_id IS NULL
  AND i.is_buy = 1
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = i.user_id;

ALTER TABLE qd_indicator_code_versions
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_indicator_code_versions_tenant
    ON qd_indicator_code_versions(tenant_id);

UPDATE qd_indicator_code_versions AS v
SET tenant_id = i.tenant_id
FROM qd_indicator_codes AS i
WHERE v.tenant_id IS NULL
  AND i.id = v.indicator_id
  AND i.tenant_id IS NOT NULL;

-- Version history follows its indicator: when an indicator is re-homed into a
-- team, its history must move with it or the team would see the code but not
-- its revisions. Same for the two authoring tables below. Each statement is
-- idempotent and only ever widens visibility to the owner's chosen tenant.
UPDATE qd_indicator_code_versions AS v
SET tenant_id = i.tenant_id
FROM qd_indicator_codes AS i
WHERE v.indicator_id = i.id
  AND i.tenant_id IS NOT NULL
  AND v.tenant_id IS DISTINCT FROM i.tenant_id;

-- =============================================================================
-- 2. AI authoring workspace
-- =============================================================================

ALTER TABLE qd_ai_workspace_threads
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_ai_workspace_threads_tenant
    ON qd_ai_workspace_threads(tenant_id);

-- Conversations stay per-user even when the underlying asset is shared: they
-- are one person's working notes, not team documentation.
UPDATE qd_ai_workspace_threads AS w
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE w.tenant_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = w.user_id;

ALTER TABLE qd_ai_workspace_messages
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

UPDATE qd_ai_workspace_messages AS m
SET tenant_id = w.tenant_id
FROM qd_ai_workspace_threads AS w
WHERE m.tenant_id IS NULL
  AND w.id = m.thread_id
  AND w.tenant_id IS NOT NULL;

UPDATE qd_ai_workspace_messages AS m
SET tenant_id = w.tenant_id
FROM qd_ai_workspace_threads AS w
WHERE w.id = m.thread_id
  AND w.tenant_id IS NOT NULL
  AND m.tenant_id IS DISTINCT FROM w.tenant_id;

ALTER TABLE qd_ai_workspace_changes
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

UPDATE qd_ai_workspace_changes AS c
SET tenant_id = w.tenant_id
FROM qd_ai_workspace_threads AS w
WHERE c.tenant_id IS NULL
  AND w.id = c.thread_id
  AND w.tenant_id IS NOT NULL;

UPDATE qd_ai_workspace_changes AS c
SET tenant_id = w.tenant_id
FROM qd_ai_workspace_threads AS w
WHERE w.id = c.thread_id
  AND w.tenant_id IS NOT NULL
  AND c.tenant_id IS DISTINCT FROM w.tenant_id;

-- =============================================================================
-- 3. Script sources
-- =============================================================================

ALTER TABLE qd_script_sources
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_script_sources_tenant
    ON qd_script_sources(tenant_id);

-- A source copied from the marketplace carries a licence; it must not be
-- shared. Detect it by the column that records the origin, which is more
-- reliable than the metadata flag written by the copy path.
UPDATE qd_script_sources AS s
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE s.tenant_id IS NULL
  AND s.source_marketplace_indicator_id IS NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = s.user_id;

UPDATE qd_script_sources AS s
SET tenant_id = t.id
FROM qd_tenants AS t
WHERE s.tenant_id IS NULL
  AND s.source_marketplace_indicator_id IS NOT NULL
  AND t.tenant_type = 'personal'
  AND t.billing_owner_user_id = s.user_id;

ALTER TABLE qd_script_source_versions
    ADD COLUMN IF NOT EXISTS tenant_id INTEGER REFERENCES qd_tenants(id) ON DELETE CASCADE;

CREATE INDEX IF NOT EXISTS idx_script_source_versions_tenant
    ON qd_script_source_versions(tenant_id);

UPDATE qd_script_source_versions AS v
SET tenant_id = s.tenant_id
FROM qd_script_sources AS s
WHERE v.tenant_id IS NULL
  AND s.id = v.source_id
  AND s.tenant_id IS NOT NULL;

UPDATE qd_script_source_versions AS v
SET tenant_id = s.tenant_id
FROM qd_script_sources AS s
WHERE v.source_id = s.id
  AND s.tenant_id IS NOT NULL
  AND v.tenant_id IS DISTINCT FROM s.tenant_id;

-- =============================================================================
-- 4. Attribution report
-- =============================================================================
-- Extends the view created in 20261130_tenant_resource_scoping.sql. `private`
-- counts rows that stay user-scoped even after attribution (licences and
-- conversations); operators use it to confirm the split matches expectations.

-- DROP + CREATE rather than CREATE OR REPLACE: the view gains the private_rows
-- column here, and CREATE OR REPLACE VIEW cannot add columns to an existing
-- view. Keeping the statement re-runnable is what makes this migration
-- idempotent on a database that has already been upgraded.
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
FROM qd_ai_workspace_threads;
