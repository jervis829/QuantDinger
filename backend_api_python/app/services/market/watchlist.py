"""Logical-asset watchlist business logic.

Ownership (tenant rollout, step 5)
----------------------------------
A watchlist entry belongs to a **tenant**. Personal tenants are single-user, so
behaviour is unchanged for solo accounts. In a team tenant the list is shared by
all active members, which is the point of an organization watchlist.

Legacy rows (``tenant_id IS NULL``) were created before the tenant columns
existed and stay private to their original ``user_id`` owner. Both tiers are
covered by one predicate, see :mod:`app.tenancy.scoping`.

A call without an active tenant context raises
:class:`app.tenancy.errors.MissingTenantContext`; it never degrades into an
unscoped query.
"""

import re
from typing import Optional

from app.services.market.assets import AssetResolutionError, get_asset_capabilities, get_market_asset
from app.tenancy.context import require_tenant
from app.tenancy.scoping import scoped_params, tenant_predicate
from app.utils.db import get_db_connection

VALID_MARKETS = frozenset({
    "Crypto", "USStock", "CNStock", "HKStock", "Forex", "Futures", "MOEX",
})
CN_A_SHARE_PATTERN = re.compile(r"^\d{6}$")


def normalize_symbol(symbol: str) -> str:
    return (symbol or "").strip().upper()


def validate_watchlist_pair(market: str, symbol: str) -> Optional[str]:
    """Validate a market/symbol pair before resolving it to a logical asset."""
    if market not in VALID_MARKETS:
        return f"Unsupported market '{market}'. Must be one of: {', '.join(sorted(VALID_MARKETS))}"
    if not symbol:
        return "Empty symbol"
    if CN_A_SHARE_PATTERN.match(symbol) and market != "CNStock":
        return f"Symbol '{symbol}' looks like a Chinese A-share code; market must be CNStock, not {market}"
    if symbol.endswith(".HK") and market != "HKStock":
        return f"Symbol '{symbol}' looks like a Hong Kong stock; market must be HKStock, not {market}"
    if market == "Crypto" and "/" not in symbol:
        return f"Crypto symbol '{symbol}' must be a BASE/QUOTE pair (e.g. BTC/USDT)."
    return None


def list_watchlist(user_id: int) -> list[dict]:
    """Return the active tenant's logical assets without venue bindings.

    ``user_id`` is retained for call-site compatibility and audit context; the
    tenant predicate is what actually scopes the result.
    """
    require_tenant()
    predicate = tenant_predicate()
    params = scoped_params()
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT w.id, w.asset_id, a.asset_key, a.market, a.symbol, a.name,
                   a.asset_class, a.product_type, a.underlying_market,
                   a.underlying_symbol, w.created_at, w.updated_at
            FROM qd_watchlist w
            JOIN qd_market_assets a ON a.id = w.asset_id AND a.is_active = 1
            WHERE {predicate}
            ORDER BY w.id DESC
            """,
            params,
        )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()

    for row in rows:
        try:
            capabilities = get_asset_capabilities(int(row.get("asset_id") or 0))
        except AssetResolutionError:
            capabilities = {"market_types": [], "exchange_ids": [], "contexts": []}
        row["market_types"] = capabilities.get("market_types") or []
        row["exchange_ids"] = capabilities.get("exchange_ids") or []
        row["product_count"] = len(capabilities.get("contexts") or [])
    return rows


def add_watchlist_item(
    user_id: int,
    *,
    asset_id: int = 0,
) -> tuple[bool, str]:
    """Persist one catalog-backed logical asset for the active tenant."""
    if int(asset_id or 0) <= 0:
        return False, "market.assetIdRequired"

    try:
        asset = get_market_asset(asset_id=int(asset_id))
    except AssetResolutionError as exc:
        return False, str(exc)
    if not asset:
        return False, "market.assetNotFound"
    if asset.get('market') == 'Futures':
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime('%Y%m%d')
        contexts = get_asset_capabilities(int(asset['asset_id'])).get('contexts') or []
        def active_contract(context):
            meta = context.get('product_meta') or {}
            expiry = str(meta.get('expiry') or '')
            last_trade = str(meta.get('last_trade_date') or expiry).replace('-', '')
            return bool(re.fullmatch(r'\d{8}', expiry) and expiry >= today and last_trade >= today)
        if not any(active_contract(context) for context in contexts):
            return False, "market.assetNotFound"

    tenant = require_tenant()
    with get_db_connection() as db:
        cur = db.cursor()
        # Legacy unattributed rows have no tenant to scope on. Claim the asset
        # for this tenant when the caller is the original owner, and leave other
        # users' legacy rows untouched.
        cur.execute(
            """
            UPDATE qd_watchlist w
            SET tenant_id = ?, updated_at = NOW()
            WHERE w.user_id = ? AND w.asset_id = ? AND w.tenant_id IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM qd_watchlist x
                  WHERE x.tenant_id = ? AND x.asset_id = ?
              )
            """,
            (
                int(tenant.tenant_id), int(user_id), asset["asset_id"],
                int(tenant.tenant_id), asset["asset_id"],
            ),
        )
        cur.execute(
            """
            INSERT INTO qd_watchlist (user_id, tenant_id, asset_id, created_at, updated_at)
            VALUES (?, ?, ?, NOW(), NOW())
            ON CONFLICT (tenant_id, asset_id) WHERE tenant_id IS NOT NULL
            DO UPDATE SET updated_at = NOW()
            """,
            (int(user_id), int(tenant.tenant_id), asset["asset_id"]),
        )
        db.commit()
        cur.close()
    return True, "success"


def remove_watchlist_item(
    user_id: int,
    *,
    asset_id: int = 0,
) -> bool:
    """Remove one logical asset from the active tenant's watchlist."""
    resolved_asset_id = int(asset_id or 0)
    if resolved_asset_id <= 0:
        return False

    require_tenant()
    with get_db_connection() as db:
        cur = db.cursor()
        predicate = tenant_predicate()
        params = (*scoped_params(), resolved_asset_id)
        cur.execute(
            f"DELETE FROM qd_watchlist WHERE {predicate} AND asset_id = ?",
            params,
        )
        deleted = int(cur.rowcount or 0)
        db.commit()
        cur.close()
    return deleted > 0


def get_user_watchlist_pairs(user_id: int) -> list[dict]:
    """Return the active tenant's logical assets for quote-source resolution."""
    require_tenant()
    predicate = tenant_predicate()
    params = scoped_params()
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT a.id AS asset_id, a.market, a.symbol, a.product_type,
                   a.underlying_market, a.underlying_symbol
            FROM qd_watchlist w
            JOIN qd_market_assets a ON a.id = w.asset_id AND a.is_active = 1
            WHERE {predicate}
            ORDER BY w.id DESC
            """,
            params,
        )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()
    return rows
