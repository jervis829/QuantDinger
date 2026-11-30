-- Organization tenants: organizations, memberships, roles, and invitations.
--
-- Upgrade path is additive only. Existing rows keep their current `user_id`
-- owner ("legacy ownership"); nothing is rewritten or deleted here. A tenant
-- column that is added by this component stays NULL until an explicit backfill
-- component runs, so every reader must treat NULL as "not yet attributed".
--
-- A separate migration adds the per-domain tenant columns
-- (20261130_tenant_resource_scoping.sql) once memberships exist.

-- =============================================================================
-- 1. Organizations
-- =============================================================================

CREATE TABLE IF NOT EXISTS qd_tenants (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(63) NOT NULL,
    name VARCHAR(160) NOT NULL,
    -- 'personal' is auto-created for every user; 'team' is created explicitly.
    tenant_type VARCHAR(16) NOT NULL DEFAULT 'team'
        CHECK (tenant_type IN ('personal', 'team')),
    status VARCHAR(16) NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'suspended', 'archived')),
    -- Billing owner. Organization-level billing keeps a single payer per tenant.
    billing_owner_user_id INTEGER REFERENCES qd_users(id) ON DELETE SET NULL,
    -- Per-tenant bound that also gates shared-resource fan-out.
    member_limit INTEGER NOT NULL DEFAULT 20,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_by INTEGER REFERENCES qd_users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_tenants_slug ON qd_tenants(slug);

-- One personal tenant per user. Partial index keeps team rows unaffected.
CREATE UNIQUE INDEX IF NOT EXISTS uq_tenants_personal_owner_code
    ON qd_tenants(billing_owner_user_id)
    WHERE tenant_type = 'personal';

CREATE INDEX IF NOT EXISTS idx_tenants_type_status
    ON qd_tenants(tenant_type, status);

-- =============================================================================
-- 2. Memberships
-- =============================================================================

CREATE TABLE IF NOT EXISTS qd_tenant_members (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES qd_tenants(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    -- owner   : full control, billing, membership management, deletes tenant
    -- admin   : manage members/invites/resources, cannot transfer ownership
    -- member  : read/write shared resources
    -- viewer  : read-only shared resources
    role VARCHAR(16) NOT NULL DEFAULT 'member'
        CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    status VARCHAR(16) NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'suspended')),
    -- Cached permission bitmask. The role is authoritative; this column only
    -- records what was granted when the row was last written so audit can tell
    -- whether a permission revision changed access.
    permissions INTEGER NOT NULL DEFAULT 0,
    invited_by INTEGER REFERENCES qd_users(id) ON DELETE SET NULL,
    joined_at TIMESTAMP NOT NULL DEFAULT NOW(),
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_tenant_members_tenant_user UNIQUE (tenant_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_tenant_members_user
    ON qd_tenant_members(user_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_tenant_members_tenant_role
    ON qd_tenant_members(tenant_id, role);

-- Exactly one owner per tenant.
CREATE UNIQUE INDEX IF NOT EXISTS uq_tenant_members_single_owner
    ON qd_tenant_members(tenant_id)
    WHERE role = 'owner' AND status = 'active';

-- =============================================================================
-- 3. Invitations
-- =============================================================================

CREATE TABLE IF NOT EXISTS qd_tenant_invites (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES qd_tenants(id) ON DELETE CASCADE,
    -- Normalized lowercase address. Never returned to non-managers.
    email VARCHAR(320) NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT 'member'
        CHECK (role IN ('admin', 'member', 'viewer')),
    -- Only the SHA-256 of the accept token is stored (same rule as agent
    -- tokens). The plaintext token is returned once, at creation time.
    token_hash VARCHAR(128) NOT NULL,
    invited_by INTEGER REFERENCES qd_users(id) ON DELETE SET NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'accepted', 'revoked', 'expired')),
    expires_at TIMESTAMP NOT NULL,
    accepted_by INTEGER REFERENCES qd_users(id) ON DELETE SET NULL,
    accepted_at TIMESTAMP,
    revoked_at TIMESTAMP,
    last_sent_at TIMESTAMP,
    send_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_tenant_invites_token_hash
    ON qd_tenant_invites(token_hash);
-- One live invitation per (tenant, email); history rows stay for audit.
CREATE UNIQUE INDEX IF NOT EXISTS uq_tenant_invites_pending
    ON qd_tenant_invites(tenant_id, lower(email))
    WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_tenant_invites_email_status
    ON qd_tenant_invites(lower(email), status);

-- =============================================================================
-- 4. Audit trail
-- =============================================================================

CREATE TABLE IF NOT EXISTS qd_tenant_audit (
    id BIGSERIAL PRIMARY KEY,
    tenant_id INTEGER NOT NULL REFERENCES qd_tenants(id) ON DELETE CASCADE,
    actor_user_id INTEGER REFERENCES qd_users(id) ON DELETE SET NULL,
    action VARCHAR(64) NOT NULL,
    target_type VARCHAR(32) NOT NULL DEFAULT '',
    target_id VARCHAR(64) NOT NULL DEFAULT '',
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tenant_audit_tenant
    ON qd_tenant_audit(tenant_id, created_at DESC);

-- =============================================================================
-- 5. Backfill personal tenants for existing users
-- =============================================================================
-- Legacy users keep owning exactly what they own today; their personal tenant
-- is only a container for that ownership. Resource rows are *not* reassigned
-- here -- see 20261130_tenant_resource_scoping.sql for the attribution rule.

INSERT INTO qd_tenants (slug, name, tenant_type, status, billing_owner_user_id, created_by)
SELECT
    'p-' || u.id,
    COALESCE(NULLIF(BTRIM(u.nickname), ''), u.username),
    'personal',
    'active',
    u.id,
    u.id
FROM qd_users AS u
WHERE NOT EXISTS (
    SELECT 1
    FROM qd_tenants AS t
    WHERE t.tenant_type = 'personal'
      AND t.billing_owner_user_id = u.id
);

INSERT INTO qd_tenant_members (tenant_id, user_id, role, status, permissions)
SELECT t.id, t.billing_owner_user_id, 'owner', 'active', 15
FROM qd_tenants AS t
WHERE t.tenant_type = 'personal'
  AND t.billing_owner_user_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM qd_tenant_members AS m
      WHERE m.tenant_id = t.id
        AND m.user_id = t.billing_owner_user_id
  );
