# Tenant isolation test design

Companion to [Tenant data ownership inventory](TENANT_DATA_OWNERSHIP.md). This
document defines *how* isolation is proven, so tests stay comparable as domains
are migrated one by one.

## 1. What must be true

| # | Invariant | Failure mode it prevents |
| --- | --- | --- |
| I1 | A request with no resolvable tenant fails with `tenant.context_required` and returns no rows. | "Fail open" default queries returning another user's data. |
| I2 | A member of tenant A cannot read tenant B rows, even with the correct row id. | IDOR / enumeration across organizations. |
| I3 | A non-member selecting `X-Tenant-Id: B` is rejected with 403, not silently given their own tenant. | Client-side tenant switching as an access-control bypass. |
| I4 | A `viewer` cannot mutate; a `member` cannot manage membership. | Role confusion inside a tenant. |
| I5 | Platform admin role does not grant tenant data access. | Support/ops overreach. |
| I6 | Legacy rows (`tenant_id IS NULL`) remain visible to their original `user_id` and invisible to teammates. | Data loss or data leak during the upgrade. |
| I7 | Removing a member or archiving a tenant revokes access on the next request (no cached grant). | Stale authorization. |
| I8 | An invitation can only be accepted by the invited email, once, before expiry. | Forwarded-link account takeover. |
| I9 | The last owner of a tenant cannot be demoted or removed. | Orphaned tenant with no administrator. |
| I10 | Agent tokens act only inside their owner's tenant and cannot widen scope. | Machine credential used as a tenant pivot. |

## 2. Test layers

```
L1 unit        pure functions: roles, predicates, slug/email normalization, invite hashing
L2 service     tenant_service / tenant_invite_service against a fake cursor
L3 route       Flask test client with monkeypatched auth -> status codes + envelope
L4 SQL static  migration text: no destructive rewrite, NULL-ability, index presence
L5 live PG     opt-in integration run against isolated schema (like tests/integration/*)
```

Most migrations are proven at L1-L4 in CI. L5 runs in the release gate because
it needs a real PostgreSQL, matching the existing `tests/integration` pattern
that creates a uniquely named schema and drops it in `finally`.

## 3. Fixtures

A canonical two-tenant world, reused by every domain once it is migrated:

| Fixture | Value |
| --- | --- |
| `alice` | user 1, owner of team tenant `acme` (`T1`) |
| `bob` | user 2, member of `T1`; also owner of personal tenant `P2` |
| `carol` | user 3, owner of personal tenant `P3`, **not** in `T1` |
| `dave` | user 4, viewer in `T1` |
| `admin` | user 9, platform admin, **not** in `T1` |
| legacy row | created with `tenant_id IS NULL`, owned by `bob` |

Every domain test asserts the same matrix:

| Actor | Own tenant row | Other tenant's row | Legacy row (bob's) |
| --- | --- | --- | --- |
| alice | 200 | 404 | 404 |
| bob | 200 | 404 | 200 |
| carol | 200 (her tenant) | 404 | 404 |
| dave | 200 read / 403 write | 404 | 404 |
| admin | 404 unless a member | 404 | 404 |
| no context | 400 `tenant.context_required` | 400 | 400 |

404 (not 403) for cross-tenant reads is deliberate: it avoids confirming that
a row exists in another organization. Only *selection* of a tenant the user is
not a member of returns 403, because the caller supplied the id.

## 4. Matrix per migration step

Each migrated domain must add, at minimum:

1. **Read isolation** - list and get endpoints under the matrix above.
2. **Write isolation** - a teammate can update the shared row; an outsider
   gets 404 and the row is unchanged afterwards.
3. **Fail-closed** - with `g.tenant_context` cleared and the personal-tenant
   lookup returning nothing, the handler returns 400 and performs **no** SQL
   against the domain table (assert on the recorded statements).
4. **Legacy visibility** - an unattributed row is visible to its owner and
   invisible to a teammate in the same team tenant.
5. **Query shape** - the emitted SQL contains the tenant predicate exactly once
   per business table (catches a forgotten `AND` in a subquery).

## 5. Anti-patterns the suite explicitly rejects

- Asserting only HTTP status without checking the emitted SQL. A 404 can come
  from a broad query plus a Python filter; that still leaks on `list`.
- Sharing a tenant between the "attacker" and "victim" fixtures. Isolation
  tests must cross a tenant boundary, not a user boundary inside one tenant.
- Relying on the platform admin role as a superuser fixture. It is the exact
  assumption invariant I5 exists to catch.
- Mocking `get_db_connection` with a mock that records nothing. Fakes must
  record `(sql, params)` so the predicate and parameter order are assertable.
- Testing invitation acceptance with a token captured from a log. The token is
  returned once by the API; tests use that response, proving logs never carry
  it.

## 6. Release gate

The gate fails the release when any of these change without an updated test:

- `migrations/20261130_tenant_*.sql`
- `app/tenancy/**`
- `app/services/tenant_service.py`, `app/services/tenant_invite_service.py`
- a service listed in the inventory as migrated (`watchlist.py`,
  `universe.py`, `indicator_workspace.py`, `indicator_versions.py`,
  `indicator_params.py`, `indicator_ai_workspace.py`,
  `strategy_ai_workspace.py`, `script_source.py`, `strategy.py`,
  `custom_factors.py`, `strategy_v2/storage.py`, `portfolio_monitor.py`,
  `routes/portfolio.py`)
- `app/tenancy/scoping.py` (`tenant_predicate`, `ownership_scope`,
  `private_scope`) - the single place the three visibility tiers are defined
- `app/tasks/tenancy.py` (`_TENANT_SCOPED_TABLES`) - the backfill list must
  cover every migrated domain and nothing that inherits through a cascade

## 7. Live PostgreSQL procedure (L5)

Mirrors `tests/integration/check_agent_billing_postgres.py`:

1. Create schema `qd_tenancy_test_<uuid>`; set `search_path`.
2. Apply `init.sql` and every tenancy migration, in registration order
   (organizations, resource, authoring, strategy, research, portfolio,
   private).
3. Insert the fixture users/tenants/memberships above, including one tenant
   indicator, one purchase, one script source, one marketplace copy, one
   strategy per user with history, one backtest, one factor and one manual
   position with an alert, plus private rows (a credential, a credits entry).
4. Run the matrix with real `PostgresCursor` (placeholder conversion included).
5. Assert `qd_tenant_attribution_v` shows zero unattributed rows after the
   backfill task runs, and that the `private_rows` column counts licences
   (`is_buy = 1`, marketplace-derived script sources) per table.
6. Drop the schema in `finally`; never touch business tables.

The script is `tests/integration/check_tenancy_postgres.py`. It also proves the
cascade rules: moving an indicator or a strategy into a team drags its version
history / logs / rebalance plans along, while a purchase never moves and a
credential never follows the team.
