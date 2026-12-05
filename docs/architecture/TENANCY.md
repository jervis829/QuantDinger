# Organization tenancy

QuantDinger 5.6.1 is single-owner-per-user: every durable row carries a
`user_id`, and "tenant isolation" in existing docs means "one user cannot read
another user's rows". This document defines the organization model that
replaces that assumption, and the rules the rollout follows.

Companion documents:

- [Tenant data ownership inventory](TENANT_DATA_OWNERSHIP.md) - per-table, per-API,
  per-worker checklist.
- [Tenant isolation test design](TENANT_ISOLATION_TESTS.md) - the invariants and
  how each is proven.

## 1. Model

```
qd_tenants           one row per organization (tenant_type: personal | team)
  └─ qd_tenant_members   user + role + status  (unique per tenant+user)
  └─ qd_tenant_invites   pending email invitations (hashed tokens)
  └─ qd_tenant_audit     append-only access-change trail
```

A **personal** tenant is created for every user and holds exactly one member.
It preserves today's behaviour: private data stays private. A **team** tenant
is created explicitly and has an owner, admins, members, viewers, invitations,
shared resources, and organization-level billing ownership
(`qd_tenants.billing_owner_user_id`).

Every authenticated request resolves exactly one **active tenant**:

1. `X-Tenant-Id` header, validated against the caller's memberships.
2. Otherwise the caller's personal tenant.

There is no third option. If neither resolves, tenant-scoped code raises
`MissingTenantContext`.

## 2. Non-negotiable rules

| Rule | Why |
| --- | --- |
| **Fail closed.** No tenant context means an error, never an unscoped query. | A default scope is how cross-tenant leaks happen. |
| **Tenant is authoritative; user is the actor.** Queries filter `tenant_id`; `user_id` records who acted. | "Who owns this" must not depend on which member is looking. |
| **Platform admin is not tenant access.** `qd_users.role = 'admin'` grants platform operations only. | Support staff must not read customer trading data by default. |
| **Selection is not authorization.** A supplied tenant id is checked against memberships. | Prevents client-side tenant switching as a bypass. |
| **Legacy rows are attributed, never orphaned.** `tenant_id` stays NULL-able; NULL means "not yet attributed" and remains visible only to its `user_id` owner. | The upgrade must not lose or expose existing data. |
| **Money and secrets stay private.** Broker credentials, billing receipts, MFA, and agent tokens are per-user (`P` class) even inside a team. | Sharing a broker credential is never an implicit default. |
| **One owner per tenant.** Enforced by a partial unique index, plus service checks that refuse to demote or remove the last owner. | A tenant without an administrator is unmanageable. |

## 3. Roles

| Role | View | Write | Manage members | Manage billing | Manage tenant |
| --- | --- | --- | --- | --- | --- |
| `owner` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `admin` | ✓ | ✓ | ✓ | | |
| `member` | ✓ | ✓ | | | |
| `viewer` | ✓ | | | | |

`role` is authoritative; `qd_tenant_members.permissions` caches the bitmask at
write time so the audit trail can show what a member could do when an action
happened. Ownership moves only through `POST /api/tenants/{id}/transfer-ownership`
- never through an invitation or a role edit.

## 4. Invitations

- Stored as SHA-256 hashes; the plaintext token is returned **once** by the
  create/resend response and never logged or persisted.
- Bound to the normalized email address; acceptance requires the signed-in
  account email to match, so a forwarded link cannot be redeemed by another
  account.
- Pending invitations count against the tenant's `member_limit` at issue time.
- Pending invitations are marked `expired` by
  `quantdinger.tasks.expire_tenant_invites` (every 5 minutes); acceptance
  re-checks expiry so a missed sweep cannot widen the window.
- Revoking, re-inviting the same address, and accepting are all recorded in
  `qd_tenant_audit`.

## 5. Where the code lives

| Path | Responsibility |
| --- | --- |
| `app/tenancy/context.py` | Resolution, `TenantContext`, binding/unbinding, membership lookups |
| `app/tenancy/decorators.py` | `@tenant_required()`, `@permission_required()` |
| `app/tenancy/scoping.py` | The shared-or-legacy SQL predicate and its parameters |
| `app/tenancy/roles.py` | Role definitions and permission bits |
| `app/services/tenant_service.py` | Provisioning, teams, members, roles, transfer, archive |
| `app/services/tenant_invite_service.py` | Invitations, acceptance, expiry |
| `app/routes/tenant.py` | `/api/tenants/...` |
| `app/tasks/tenancy.py` | Invite expiry and ownership backfill |

Services never read `g`; they call `require_tenant()`. Routes never compute
permissions; they delegate. That split is what makes the same code usable from
a worker with `bind_tenant_context(...)`.

### Background jobs

A job outlives the request that created it, and both execution paths (the local
thread pool and the Celery worker) resume it with no tenant context. Rather than
teach every runner to bind one, `agent_jobs.submit_job` records the active
tenant id in the stored payload as `__tenantId` and wraps the runner in
`job_tenant_scope(...)`. The Celery task applies the same wrapper, because it
re-reads the row in a different process.

Two rules follow from that:

- A job that names a tenant either resolves it or fails loudly. A revoke that
  happens while the job is queued must not silently widen the scope.
- A job with no tenant (queued before this, or submitted outside a tenant
  context) falls back to the submitter's personal tenant, and if even that
  cannot be read it runs unbound - every scoped query inside the runner then
  fails closed on its own.

## 6. Migration path

| Step | Scope | State |
| --- | --- | --- |
| 0 | Ownership inventory and test design | **Done** |
| 1 | Organizations, memberships, roles, audit (`20261130_tenant_organizations.sql`) | **Done** |
| 2 | Tenant context, fail-closed decorators, `/api/tenants` API | **Done** |
| 3 | Invitations, expiry worker, acceptance flow | **Done** |
| 4 | Attribution migration for watchlist + universes, backfill task | **Done** |
| 5 | First domain migrations: watchlists, universes, agent research | **Done** |
| 6 | Indicators, AI workspace, script sources (`20261130_tenant_authoring_scoping.sql`) | **Done** |
| 7 | Strategies and the trading runtime (`20261130_tenant_strategy_scoping.sql`) | **Done** |
| 8 | Backtests, factor research (`20261130_tenant_research_scoping.sql`) | **Done** |
| 9 | Portfolio, positions, alerts (`20261130_tenant_portfolio_scoping.sql`) | **Done** |
| 10 | `P` domains: credentials, billing, referrals, agent tokens (`20261130_tenant_private_scoping.sql`) | **Done** |

All ten steps are complete. The end state is five rules, and every table in
the inventory follows exactly one of them:

| Rule | What it means |
| --- | --- |
| **Shared** | `tenant_id` names the owning tenant; every active member sees the row. Most domains. |
| **Cascaded** | The row has no audience of its own and follows its parent (strategy history, backtest children, factor versions, rebalance orders). |
| **Licensed** | Attributed to the buyer's personal tenant, but reads always match `user_id`: purchases, marketplace-derived sources. |
| **Personal** | `P` domains. Attributed for reporting only; every read is `user_id`-scoped; the FK is `ON DELETE SET NULL`. |
| **Global** | `S` domains and system reference data. No column at all; never scoped, never widened. |

Each step keeps the system runnable: new columns are additive and nullable,
read paths accept both attributed and unattributed rows, and no step rewrites
user data destructively.

## 7. Operating notes

- **Nothing is enabled by default that costs money.** No payment provider, no
  live trading gate, and no external mail relay is turned on by this work.
  Invitation email is attempted only when SMTP is already configured; if it is
  not, the API still returns the one-time accept link with
  `email_sent: false`.
- **Schema is applied the normal way.** Both migrations are registered in
  `app/utils/db.py` in dependency order and are retry-safe; `init.sql` remains
  the canonical schema for fresh installs.
- **Backup/restore keeps ownership.** A `pg_dump`/restore of a migrated
  database was verified to preserve row counts, tenant attribution, and the
  owner-per-tenant invariant.
- **Attribution is auditable.** `SELECT * FROM qd_tenant_attribution_v` reports
  attributed and unattributed rows per migrated table; the backfill task drives
  `unattributed_rows` to zero.
