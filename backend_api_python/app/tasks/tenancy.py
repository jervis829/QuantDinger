"""Scheduled tenancy maintenance.

Both tasks are idempotent and safe to run concurrently with API traffic:

``expire_tenant_invites``
    Marks pending invitations past ``expires_at`` as expired. Acceptance also
    re-checks expiry, so a missed sweep cannot widen an invitation window.

``backfill_tenant_ownership``
    Attributes legacy rows (``tenant_id IS NULL``) to their owner's personal
    tenant in bounded batches. The upgrade migration performs the same backfill
    once; this task exists for rows inserted by workers during a rolling
    upgrade and for operators who deliberately skipped migrations.
"""
from __future__ import annotations

import os

from app.celery_app import celery_app

# Domains already migrated to tenant ownership: (table, owner column).
# Strategy history is deliberately absent: those rows inherit their strategy's
# tenant through the migration's cascade, and attributing them from `user_id`
# here would fight that rule if a strategy is re-homed between runs.
_TENANT_SCOPED_TABLES = (
    ("qd_watchlist", "user_id"),
    ("qd_universes", "user_id"),
    ("qd_universe_snapshots", "user_id"),
    ("qd_indicator_codes", "user_id"),
    ("qd_script_sources", "user_id"),
    ("qd_strategies_trading", "user_id"),
    ("qd_user_factors", "user_id"),
    ("qd_backtest_runs", "user_id"),
    ("qd_factor_research_runs", "user_id"),
    ("qd_manual_positions", "user_id"),
    # `P` domains: attributed to the owner's personal tenant for reporting,
    # never to a team. Access to all of them stays user-scoped.
    ("qd_exchange_credentials", "user_id"),
    ("qd_credits_log", "user_id"),
    ("qd_mfa_challenges", "user_id"),
    ("qd_oauth_links", "user_id"),
    ("qd_agent_tokens", "user_id"),
    ("qd_indicator_purchases", "buyer_id"),
    ("qd_referral_reward_accounts", "user_id"),
    ("qd_referral_reward_ledger", "user_id"),
    ("qd_referral_withdrawals", "user_id"),
    ("qd_security_logs", "user_id"),
    ("qd_membership_orders", "user_id"),
)


def backfill_batch_size() -> int:
    try:
        value = int(os.getenv("TENANT_BACKFILL_BATCH_SIZE", "2000"))
    except (TypeError, ValueError):
        value = 2000
    return max(1, min(50_000, value))


@celery_app.task(name="quantdinger.tasks.expire_tenant_invites")
def expire_tenant_invites() -> dict:
    from app.services.tenant_invite_service import expire_pending_invites

    expired = expire_pending_invites(limit=500)
    return {"expired": int(expired)}


@celery_app.task(name="quantdinger.tasks.backfill_tenant_ownership")
def backfill_tenant_ownership() -> dict:
    from app.utils.db import get_db_connection
    from app.utils.logger import get_logger

    logger = get_logger(__name__)
    batch = backfill_batch_size()
    results: dict[str, int] = {}
    with get_db_connection() as db:
        for table, owner_column in _TENANT_SCOPED_TABLES:
            cur = db.cursor()
            try:
                # Identifiers come from the static tuple above, never from input.
                cur.execute(
                    f"""
                    WITH pending AS (
                        SELECT t.id
                        FROM {table} AS t
                        JOIN qd_tenants AS n
                          ON n.tenant_type = 'personal'
                         AND n.billing_owner_user_id = t.{owner_column}
                        WHERE t.tenant_id IS NULL
                        LIMIT ?
                        FOR UPDATE OF t SKIP LOCKED
                    )
                    UPDATE {table} AS t
                    SET tenant_id = n.id
                    FROM pending, qd_tenants AS n
                    WHERE t.id = pending.id
                      AND n.tenant_type = 'personal'
                      AND n.billing_owner_user_id = t.{owner_column}
                    """,
                    (batch,),
                )
                updated = int(cur.rowcount or 0)
                db.commit()
                results[table] = updated
            except Exception as exc:  # noqa: BLE001 - one domain must not stop the rest
                db.rollback()
                logger.warning("tenant backfill failed for %s: %s", table, type(exc).__name__)
                results[table] = -1
            finally:
                cur.close()
    return results
