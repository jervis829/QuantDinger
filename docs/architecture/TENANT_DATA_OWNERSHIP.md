# Tenant data ownership inventory

Status: **v1, rollout complete - steps 1-10** (QuantDinger 5.6.1).
Scope: every durable table in `migrations/init.sql`, every human/agent API
surface, and every background worker. This is the checklist the migration
follows; update a row when its domain is migrated.

## 1. Ownership model

A row belongs to a **tenant** (`tenant_id`). The **user** (`user_id`) records
who acted. Before tenancy every row was implicitly owned by a user; that is
still true for personal tenants, which contain exactly one member.

Four classes are used below:

| Class | Meaning | Tenant column | Visibility |
| --- | --- | --- | --- |
| **D** | Domain data. Belongs to a tenant and may be shared with its members. | `tenant_id` (required for new rows) | Active members of the owning tenant |
| **P** | Private per-account data. Never shared, even inside a team tenant. | `tenant_id` (kept equal to the owner's personal tenant) | The owning `user_id` only |
| **G** | Global catalog / platform reference data. No owner. | none | Everyone (subject to market visibility) |
| **S** | System runtime state: leases, heartbeats, inboxes, coordination. No owner. | none | Process roles only |

Rules:

1. Anything that is money, credentials, identity, or personal receipts is
   **P**, not **D**. Sharing a broker credential with a team is not a default
   we enable implicitly.
2. Anything a team would reasonably open together (strategies, universes,
   watchlists, research, backtests) is **D**.
3. A **S** table must never be filtered by tenant; it is not user-facing.
4. Adding a new table means adding a row here *and* classifying it.
   Unclassified user data is treated as **P** until reviewed.

## 2. Table inventory

107 tables. Counts: 60 **D**, 24 **P**, 9 **G**, 14 **S**.

| Table | Class | Current owner column |
| --- | --- | --- |
| `pending_orders` | D | user_id |
| `qd_account_positions` | D | user_id |
| `qd_ai_decisions` | D | user_id |
| `qd_ai_strategy_decisions` | D | user_id |
| `qd_ai_workspace_changes` | D | user_id |
| `qd_ai_workspace_messages` | D | user_id |
| `qd_ai_workspace_threads` | D | user_id |
| `qd_analysis_memory` | D | user_id |
| `qd_analysis_tasks` | D | user_id |
| `qd_backtest_equity_points` | D | — |
| `qd_backtest_runs` | D | user_id |
| `qd_backtest_trades` | D | user_id |
| `qd_execution_events` | D | user_id |
| `qd_execution_fee_components` | D | — |
| `qd_execution_fee_projections` | D | — |
| `qd_execution_owner_projections` | D | owner_id |
| `qd_factor_research_runs` | D | user_id |
| `qd_grid_actor_events` | D | — |
| `qd_grid_actor_state` | D | owner_id |
| `qd_grid_cells` | D | — |
| `qd_grid_resting_orders` | D | — |
| `qd_indicator_code_versions` | D | user_id |
| `qd_indicator_codes` | D | user_id |
| `qd_indicator_signal_alerts` | D | user_id |
| `qd_live_order_binding_identifiers` | D | — |
| `qd_live_order_bindings` | D | user_id |
| `qd_manual_positions` | D | user_id |
| `qd_portfolio_rebalance_orders` | D | — |
| `qd_portfolio_rebalance_plans` | D | user_id |
| `qd_position_alerts` | D | user_id |
| `qd_position_monitors` | D | user_id |
| `qd_position_reservations` | D | user_id |
| `qd_quick_trades` | D | user_id |
| `qd_script_source_versions` | D | user_id |
| `qd_script_sources` | D | user_id |
| `qd_strategies_trading` | D | user_id |
| `qd_strategy_broker_activities` | D | user_id |
| `qd_strategy_commands` | D | user_id |
| `qd_strategy_equity_snapshots` | D | user_id |
| `qd_strategy_event_subscriptions` | D | — |
| `qd_strategy_funding_fees` | D | user_id |
| `qd_strategy_logs` | D | — |
| `qd_strategy_notifications` | D | user_id |
| `qd_strategy_order_batches` | D | user_id |
| `qd_strategy_positions` | D | user_id |
| `qd_strategy_review_reports` | D | user_id |
| `qd_strategy_trades` | D | user_id |
| `qd_strategy_virtual_accounts` | D | user_id |
| `qd_strategy_virtual_orders` | D | user_id |
| `qd_strategy_virtual_positions` | D | user_id |
| `qd_strategy_virtual_trades` | D | user_id |
| `qd_universe_members` | D | — |
| `qd_universe_snapshots` | D | user_id |
| `qd_universes` | D | user_id |
| `qd_user_factor_versions` | D | user_id |
| `qd_user_factors` | D | user_id |
| `qd_watchlist` | D | user_id |
| `strategy_order_fills` | D | — |
| `strategy_order_intents` | D | — |
| `strategy_runs` | D | user_id |
| `qd_agent_audit` | P | user_id |
| `qd_agent_jobs` | P | user_id |
| `qd_agent_notional_reservations` | P | user_id |
| `qd_agent_paper_orders` | P | user_id |
| `qd_agent_tokens` | P | user_id |
| `qd_credits_log` | P | user_id |
| `qd_exchange_credentials` | P | user_id |
| `qd_fundamental_sync_jobs` | P | user_id |
| `qd_fundamental_sync_schedules` | P | user_id |
| `qd_indicator_comments` | P | user_id |
| `qd_indicator_purchases` | P | — |
| `qd_membership_fulfillments` | P | user_id |
| `qd_membership_orders` | P | user_id |
| `qd_mfa_challenges` | P | user_id |
| `qd_oauth_links` | P | user_id |
| `qd_referral_reward_accounts` | P | user_id |
| `qd_referral_reward_ledger` | P | user_id |
| `qd_referral_withdrawals` | P | user_id |
| `qd_script_templates` | P | — |
| `qd_security_logs` | P | user_id |
| `qd_stripe_orders` | P | user_id |
| `qd_usdt_orders` | P | user_id |
| `qd_user_client_sessions` | P | user_id |
| `qd_user_mfa` | P | user_id |
| `qd_advertisement_config` | G | — |
| `qd_billing_plans` | G | — |
| `qd_exchange_order_pnl` | G | — |
| `qd_fundamental_snapshots` | G | — |
| `qd_market_assets` | G | — |
| `qd_market_symbol_aliases` | G | — |
| `qd_market_symbols` | G | — |
| `qd_market_sync_runs` | G | — |
| `qd_users` | G | — |
| `qd_agent_idempotency` | S | — |
| `qd_event_inbox` | S | — |
| `qd_execution_stream_health` | S | — |
| `qd_fundamental_sync_items` | S | — |
| `qd_login_attempts` | S | — |
| `qd_oauth_states` | S | — |
| `qd_process_leases` | S | owner_id |
| `qd_strategy_runtime_leases` | S | owner_id |
| `qd_strategy_shard_leases` | S | owner_id |
| `qd_verification_codes` | S | — |
| `qd_worker_heartbeats` | S | — |
| `strategy_runtime_events` | S | — |
| `strategy_runtime_locks` | S | — |
| `strategy_runtime_state` | S | — |

### Migration order (dependency-safe)

Banking-shaped domains go last because a mistake there moves money.

1. **watchlist, universes, universe_snapshots** - lowest risk, already
   user-scoped, no exchange side effects. **Migrated in this change.**
2. **indicators, AI workspace, script sources** - authored content.
   **Migrated in this change.** Three visibility tiers apply (see below).
3. **strategies, script sources/versions, strategy logs/notifications** - the
   runtime reads these; requires the worker checklist in section 4.
   **Migrated in this change.** Strategy history cascades from the definition.
4. **backtests, factor research, universes/research artifacts** - read-mostly.
   **Migrated in this change.** Runs are team knowledge; children follow.
5. **portfolio, positions, alerts, rebalance** - read-heavy, order-adjacent.
   **Migrated in this change.** Execution state stays credential-keyed.
6. **`P` domains** (credentials, billing, referrals, MFA, agent tokens) -
   tenant column for reporting only; access stays user-scoped.
   **Migrated in this change.** Attributed to the personal tenant, never a team.
7. **`S` domains** - never tenant-scoped; only audited for accidental `user_id`
   leakage into responses. **Audited in this change**; see below.

## 3. API surface inventory

| Surface | Routes | Tenant handling |
| --- | --- | --- |
| `/api/tenants/*` | list/create tenants, members, roles, ownership transfer, invites | **New.** All handlers resolve membership in the service layer. |
| `/api/market/watchlist/*` | get, add, remove, prices | **Migrated.** `@tenant_required()` + tenant predicate in `watchlist.py`. |
| `/api/universes/*` | CRUD, clone, members, snapshot | **Migrated.** tenant predicate; system universes remain global. |
| `/api/agent/v1/research/*` | universes, watchlist | **Migrated.** Agent acts in the owner's personal tenant. |
| `/api/indicator/*` | indicator IDE: list, save, versions, restore, delete, AI workspace | **Migrated.** `@tenant_required()`; authored rows shared with the tenant, purchases stay with the buyer. |
| `/api/strategies/script-sources/*` | script source CRUD, versions, compile | **Migrated.** tenant predicate; marketplace-derived copies stay with the buyer. |
| `/api/agent/v1/indicators/*` | agent indicator read/write | **Migrated.** Acts in the token owner's tenant; tenancy errors map to the agent envelope. |
| `/api/strategies/*`, `/api/strategies/executors/*` | strategy CRUD, start/stop, commands | **Migrated.** `@tenant_required()`; teammates share a strategy, its history and its control. |
| `/api/strategies/review-report*`, `/api/strategy-evolution/*` | review and parameter search | **Migrated.** Reads script sources through the owner's tenant. |
| `/api/backtest/*` | backtest jobs, runs, cancellation | **Migrated.** Runs are tenant-scoped; a teammate's successful run counts as a cache hit. |
| `/api/factors/*`, `/api/factor-research/*` | custom factors, research runs | **Migrated.** Authored factors are shared; versions follow the factor. |
| `/api/backtest/*`, `/api/factors/*` | research jobs | Pending (step 4) |
| `/api/portfolio/*` | manual positions, monitors, alerts, groups | **Migrated.** `@tenant_required()`; the team book is shared, execution state is not. |
| `/api/account/*`, broker adapters | credentials, positions, orders | **Attributed only.** `P` semantics: the column exists for reporting, access stays user-scoped. |
| `/api/billing/*`, `/api/credentials/*`, `/api/users/*` | money and identity | **`P` domains.** Attributed to the personal tenant; every read is `user_id`-scoped. |
| `/api/admin/*`, `/api/users/*` | platform admin | **Not tenant-scoped by design.** Platform role != tenant membership. |

### Authoring visibility tiers

`qd_indicator_codes` is dual-purpose: it holds both private IDE rows and
community-market rows. Authoring reads therefore use a predicate that has three
tiers, and the community browser (`community_service.py`) is deliberately **not**
tenant-scoped.

| Tier | Detected by | Visible to |
| --- | --- | --- |
| Tenant-authored | `tenant_id = <acting tenant>` | every active member of that tenant |
| Legacy / unattributed | `tenant_id IS NULL` | the original `user_id` only |
| Licence | `is_buy = 1`, or `qd_script_sources.source_marketplace_indicator_id IS NOT NULL` | the buyer only, even inside a team |

A licence row is attributed to the buyer's personal tenant so reporting can see
it, but the sharing predicate always adds `user_id = <caller>`. Sharing the row
would grant unlicensed access; sharing the code would leak a paid artifact. The
origin column decides this, not `metadata.code_hidden`, which is a display hint.

Conversation tables (`qd_ai_workspace_threads/_messages/_changes`) are always
per-user: they are one person's notes about a shared asset, not team
documentation. They carry `tenant_id` for attribution only.

Re-homing a row into a team cascades: the authoring migration re-points version
history at the indicator's tenant, so a teammate who can read the code can also
read its revisions. A purchase never cascades.

### `P` and `S` domains (steps 9-10)

Two kinds of table never become team property, and the migration keeps them
that way on purpose.

**`P` - personal.** Credentials, money, identity, security. They gain a
`tenant_id` for one reason only: so the ownership report can say "every row has
an owner". That column is written to the owner's **personal** tenant even when
the owner runs a team, every read stays scoped to `user_id`, and the reference
is `ON DELETE SET NULL` so deleting a tenant can never delete a credential. In
the report their `private_rows` equals `total_rows`: a drop there is a bug.

**`S` - shared.** Leases, queues, heartbeats, idempotency keys, runtime state.
They get no column at all. Scoping a lease table by tenant would let two
teammates hold the same runtime lease, which is worse than the leak it would
pretend to prevent. The audit rule is narrower: an `S` table may reach a
response only as an aggregate. `/api/health/...` groups worker heartbeats by
role and returns counts - never a `user_id` - and the schema tests pin both
that and the absence of `tenant_id` from every tenancy migration.

Execution state (`qd_quick_trades`, `qd_position_reservations`, pending orders,
live-order bindings) sits between the two: it belongs to a *credential*, so it
follows the strategy or credential row rather than gaining a predicate of its
own. Two teammates sharing a team do not share one exchange API key, so they
must not share its order book either.

### Strategy ownership and the runtime

A strategy is the first migrated domain whose rows control something with side
effects. Its ownership is settled before anything executes:

- `qd_strategies_trading.tenant_id` names the owning tenant. A member can read
  and, with `PERM_WRITE`, start, stop, edit and delete it.
- Everything recorded *about* the strategy follows it: commands, equity
  snapshots, notifications, logs, trades, positions, order batches and review
  reports. The migration re-points those rows whenever a strategy moves, so a
  teammate who may see a bot may also see why it did what it did.
- Pre-tenancy strategies are attributed to the owner's **personal** tenant.
  Upgrading a single-user install never widens who can see a running bot.

Workers are the awkward case: they have no request and therefore no tenant.
Two rules cover them, and neither one widens access:

| Situation | Rule |
| --- | --- |
| The job has the row | `bind_row_tenant(row.user_id, row.tenant_id)` before touching tenant-scoped services; a row with no tenant resolves to the owner's personal tenant. |
| The job has only an owner (runtime code load) | Read with `ownership_scope(owner)`: owner-scoped when no tenant is bound, team-shared when one is. |
| Neither tenant nor owner resolves | `tenant.context_required`; the job fails instead of running unscoped. |

`strategy.py` exposes the predicate as `strategy_scope(strategy_id, user_id)` so
the read, the status update, the restart and the delete cannot drift apart.

Every migrated handler carries `@login_required` then `@tenant_required()`.
Order matters: the tenant context depends on `g.user_id`, which only
`login_required` establishes.

## 4. Worker inventory

A worker must scope a unit of work explicitly; there is no HTTP request to
supply a tenant. Background work uses `bind_tenant_context(...)` and never
"the first tenant it finds".

| Worker | Reads/writes | Tenant plan |
| --- | --- | --- |
| `trading-worker` (runtimes, reconciliation) | D: strategies, positions, orders | Iterate per strategy; bind the strategy's `tenant_id`. **Done** - `bind_row_tenant` on the source load; every row read stays owner- or tenant-scoped. |
| `strategy-dispatcher-worker` | D: shards, universes | Bind tenant from the shard payload. Global discovery stays global, execution binds. |
| `strategy-evaluator-worker` | S: leases, inbox; D: strategies | Leases stay global (**S**); business reads bind tenant. Step 3. |
| `kafka-audit-worker` | S: events | No tenant filtering; validate `tenant_id` presence in event contracts. |
| `scheduler-worker` | D: portfolio, deployment, payments | Bind tenant per schedule row. Step 5. |
| `celery-worker`: backtest/factor jobs | D: runs, artifacts | Bind the submitter's tenant at execution start; a run persists under `current_tenant_id()`. **Done.** |
| `celery-worker`: `quantdinger.tasks.expire_tenant_invites` | D: invites | **New.** Global sweep; writes only status transitions. |
| `celery-worker`: `quantdinger.tasks.backfill_tenant_ownership` | D/P: attribution | **New.** Batched, `SKIP LOCKED`, idempotent. |
| `portfolio-monitor` | D/P: positions, alerts, watchlist | Watchlist reads already tenant-scoped. Positions in step 5. |
| `grid-fill-poller` | D: grid orders | Bind from the strategy owner. Step 3. |
| `migration` | schema | Applies tenancy components in order (orgs, then scoping). |

Guard for every worker: **if a job row has no resolvable tenant, the job fails
with `tenant.context_required` rather than running unscoped.** Queue the
failure for audit; do not silently skip.

## 5. Attribution rules for legacy rows

| Situation | Rule |
| --- | --- |
| Row has `tenant_id` | Authoritative; visible to that tenant's active members. |
| Row has `tenant_id IS NULL` and a `user_id` | Visible and writable only by that `user_id` (their personal tenant). Attributed lazily on next write, or by the backfill task. |
| Row has `tenant_id IS NULL` and no owner | **G** or **S** by definition; must not be reachable through a tenant-scoped query. |
| Team tenant deleted | Archived, not dropped; memberships stop resolving, so access ends. |
| User leaves a team | Membership row deleted; their `user_id`-owned legacy rows stay with them, shared rows stay with the tenant. |

## 6. Verification hooks

- Unit/route tests: `tests/test_tenancy_context.py`, `tests/test_tenant_isolation.py`.
- Schema invariants: `tests/test_tenancy_schema.py` (migration text + DDL review).
- Release gate: `tests/release_gate/` runs the isolation suite against the
  candidate image.
