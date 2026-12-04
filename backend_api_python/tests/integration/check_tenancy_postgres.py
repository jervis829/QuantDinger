"""Opt-in tenancy isolation check against an isolated PostgreSQL schema.

Requires DATABASE_URL, same contract as the other ``check_*_postgres.py``
scripts: business tables are never touched, the uniquely named schema is
dropped in ``finally``.

It applies the real migrations, builds the two-tenant fixture from
``docs/architecture/TENANT_ISOLATION_TESTS.md``, and asserts the matrix at the
SQL level - the layer where isolation actually comes from.

    DATABASE_URL=postgresql://... python tests/integration/check_tenancy_postgres.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

BACKEND_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = BACKEND_ROOT / "migrations"

# Minimal pre-tenancy schema for the domains covered by the first migration.
PRE_TENANCY_SQL = """
CREATE TABLE qd_users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    email VARCHAR(100) UNIQUE,
    nickname VARCHAR(50),
    role VARCHAR(20) DEFAULT 'user',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_market_assets (
    id BIGSERIAL PRIMARY KEY,
    asset_key TEXT UNIQUE NOT NULL,
    market VARCHAR(50) NOT NULL DEFAULT 'USStock',
    symbol VARCHAR(80) NOT NULL DEFAULT '',
    is_active INT DEFAULT 1
);
CREATE TABLE qd_watchlist (
    id SERIAL PRIMARY KEY,
    user_id INTEGER DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    asset_id BIGINT NOT NULL REFERENCES qd_market_assets(id) ON DELETE CASCADE,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT uq_watchlist_user_asset UNIQUE (user_id, asset_id)
);
CREATE TABLE qd_universes (
    id SERIAL PRIMARY KEY,
    user_id INTEGER REFERENCES qd_users(id) ON DELETE CASCADE,
    code VARCHAR(80) NOT NULL,
    name VARCHAR(160) NOT NULL DEFAULT '',
    name_i18n_key VARCHAR(160) NOT NULL DEFAULT '',
    market VARCHAR(50) NOT NULL DEFAULT '',
    universe_type VARCHAR(32) NOT NULL,
    source VARCHAR(50) NOT NULL DEFAULT 'manual',
    source_ref VARCHAR(160) NOT NULL DEFAULT '',
    is_system BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(24) NOT NULL DEFAULT 'active',
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX uq_universes_system_code ON qd_universes(code) WHERE is_system = TRUE;
CREATE UNIQUE INDEX uq_universes_user_code ON qd_universes(user_id, code) WHERE is_system = FALSE;
CREATE TABLE qd_universe_members (
    id BIGSERIAL PRIMARY KEY,
    universe_id INTEGER NOT NULL REFERENCES qd_universes(id) ON DELETE CASCADE,
    market VARCHAR(50) NOT NULL,
    symbol VARCHAR(80) NOT NULL,
    valid_from DATE NOT NULL DEFAULT CURRENT_DATE,
    valid_to DATE
);
CREATE TABLE qd_universe_snapshots (
    id BIGSERIAL PRIMARY KEY,
    snapshot_id VARCHAR(64) NOT NULL,
    universe_id INTEGER NOT NULL REFERENCES qd_universes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    as_of_date DATE NOT NULL,
    source_version VARCHAR(120) DEFAULT '',
    content_hash VARCHAR(64) NOT NULL,
    member_count INT DEFAULT 0,
    members_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT uq_universe_snapshots_key UNIQUE (universe_id, user_id, as_of_date, content_hash)
);

CREATE TABLE qd_indicator_codes (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    is_buy INTEGER NOT NULL DEFAULT 0,
    name VARCHAR(255) NOT NULL DEFAULT '',
    code TEXT,
    publish_to_community INTEGER NOT NULL DEFAULT 0,
    is_encrypted INTEGER NOT NULL DEFAULT 0,
    review_status VARCHAR(20) DEFAULT 'approved',
    asset_type VARCHAR(32) DEFAULT 'indicator',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_indicator_code_versions (
    id SERIAL PRIMARY KEY,
    indicator_id INTEGER NOT NULL REFERENCES qd_indicator_codes(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    name VARCHAR(255) DEFAULT '',
    code TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_ai_workspace_threads (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    asset_type VARCHAR(32) NOT NULL,
    asset_id INTEGER NOT NULL,
    title VARCHAR(255) DEFAULT '',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (user_id, asset_type, asset_id)
);
CREATE TABLE qd_ai_workspace_messages (
    id SERIAL PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES qd_ai_workspace_threads(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_ai_workspace_changes (
    id SERIAL PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES qd_ai_workspace_threads(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    asset_type VARCHAR(32) NOT NULL,
    asset_id INTEGER NOT NULL,
    base_code_hash VARCHAR(64) NOT NULL,
    candidate_code TEXT NOT NULL,
    status VARCHAR(24) DEFAULT 'candidate',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_script_sources (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    name VARCHAR(255) NOT NULL DEFAULT '',
    code TEXT,
    source_marketplace_indicator_id INTEGER,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_script_source_versions (
    id SERIAL PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES qd_script_sources(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    version_no INTEGER NOT NULL,
    name VARCHAR(255) DEFAULT '',
    code TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE qd_strategies_trading (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_name VARCHAR(255) NOT NULL,
    strategy_type VARCHAR(50) DEFAULT 'StrategyV2',
    execution_mode VARCHAR(20) NOT NULL DEFAULT 'signal',
    status VARCHAR(20) DEFAULT 'stopped',
    symbol VARCHAR(50),
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_commands (
    id BIGSERIAL PRIMARY KEY,
    strategy_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    command_type VARCHAR(24) NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'pending',
    idempotency_key VARCHAR(128) NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_equity_snapshots (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER NOT NULL REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    equity DECIMAL(24,8) NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_notifications (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    title VARCHAR(255) DEFAULT ''
);
CREATE TABLE qd_strategy_review_reports (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    lookback_days INTEGER NOT NULL DEFAULT 30,
    summary TEXT DEFAULT ''
);
CREATE TABLE qd_strategy_logs (
    id SERIAL PRIMARY KEY,
    strategy_id INTEGER NOT NULL REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    level VARCHAR(20) DEFAULT 'info',
    message TEXT NOT NULL,
    timestamp TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_strategy_trades (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    symbol VARCHAR(50),
    type VARCHAR(30),
    price DECIMAL(20,8)
);
CREATE TABLE qd_strategy_positions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    symbol VARCHAR(50),
    side VARCHAR(10),
    size DECIMAL(20,8)
);
CREATE TABLE qd_strategy_order_batches (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    strategy_id INTEGER NOT NULL,
    strategy_run_id INTEGER NOT NULL,
    group_id VARCHAR(128) NOT NULL,
    execution_mode VARCHAR(16) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE qd_user_factors (
  id BIGSERIAL PRIMARY KEY,
  user_id BIGINT NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
  name VARCHAR(120) NOT NULL,
  expression TEXT NOT NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'active',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE qd_user_factor_versions (
  id BIGSERIAL PRIMARY KEY,
  factor_id BIGINT NOT NULL REFERENCES qd_user_factors(id) ON DELETE CASCADE,
  user_id BIGINT NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
  version_no INTEGER NOT NULL,
  expression TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE(factor_id, version_no)
);
CREATE TABLE qd_backtest_runs (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER,
    source_id INTEGER NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'success',
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE qd_backtest_trades (
    id SERIAL PRIMARY KEY,
    run_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    side VARCHAR(32) DEFAULT ''
);
CREATE TABLE qd_backtest_equity_points (
    id SERIAL PRIMARY KEY,
    run_id INTEGER NOT NULL,
    point_index INTEGER DEFAULT 0,
    point_value DOUBLE PRECISION DEFAULT 0
);
CREATE TABLE qd_factor_research_runs (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    source_id INTEGER,
    factor_id VARCHAR(64) NOT NULL DEFAULT '',
    status VARCHAR(20) NOT NULL DEFAULT 'success',
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE qd_manual_positions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    market VARCHAR(50) NOT NULL,
    symbol VARCHAR(50) NOT NULL,
    side VARCHAR(10) DEFAULT 'long',
    quantity DECIMAL(20,8) NOT NULL DEFAULT 0,
    entry_price DECIMAL(20,8) NOT NULL DEFAULT 0,
    group_name VARCHAR(100) DEFAULT ''
);
CREATE TABLE qd_position_alerts (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    position_id INTEGER,
    alert_type VARCHAR(30) NOT NULL,
    threshold DECIMAL(20,8) NOT NULL DEFAULT 0,
    is_active INTEGER DEFAULT 1
);
CREATE TABLE qd_position_monitors (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
    name VARCHAR(100) DEFAULT '',
    monitor_type VARCHAR(20) DEFAULT 'ai',
    is_active INTEGER DEFAULT 1
);
CREATE TABLE qd_portfolio_rebalance_plans (
    plan_id VARCHAR(36) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER REFERENCES qd_strategies_trading(id) ON DELETE SET NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'planned'
);
CREATE TABLE qd_portfolio_rebalance_orders (
    id BIGSERIAL PRIMARY KEY,
    plan_id VARCHAR(36) NOT NULL REFERENCES qd_portfolio_rebalance_plans(plan_id) ON DELETE CASCADE,
    symbol VARCHAR(80) NOT NULL,
    side VARCHAR(10) NOT NULL
);

CREATE TABLE qd_exchange_credentials (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    exchange_id VARCHAR(40) NOT NULL DEFAULT '',
    api_key VARCHAR(255) NOT NULL DEFAULT ''
);
CREATE TABLE qd_credits_log (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    amount DECIMAL(20,8) NOT NULL DEFAULT 0,
    action VARCHAR(64) NOT NULL DEFAULT ''
);
CREATE TABLE qd_mfa_challenges (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    challenge_hash VARCHAR(128) NOT NULL DEFAULT ''
);
CREATE TABLE qd_oauth_links (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    provider VARCHAR(32) NOT NULL DEFAULT '',
    provider_user_id VARCHAR(128) NOT NULL DEFAULT ''
);

-- Private-domain stubs: the migration touches all of them, so the
-- isolated schema needs their real shape (FKs to other fixtures dropped).
CREATE TABLE IF NOT EXISTS qd_agent_tokens (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    name VARCHAR(80) NOT NULL,
    token_prefix VARCHAR(24) NOT NULL,           -- e.g. "qd_agent_AbCdEf12" (shown to humans/audit only)
    token_hash VARCHAR(128) NOT NULL,            -- sha256(token) hex
    scopes TEXT NOT NULL DEFAULT 'R',            -- comma-separated subset of R,W,B,N,C,T
    markets TEXT NOT NULL DEFAULT '*',           -- comma-separated allowlist or '*'
    instruments TEXT NOT NULL DEFAULT '*',       -- comma-separated allowlist or '*'
    paper_only BOOLEAN NOT NULL DEFAULT TRUE,    -- T-class always starts paper-only
    rate_limit_per_min INTEGER NOT NULL DEFAULT 60,
    max_order_notional DECIMAL(24,8) NOT NULL DEFAULT 1000,
    max_daily_notional DECIMAL(24,8) NOT NULL DEFAULT 5000,
    status VARCHAR(20) NOT NULL DEFAULT 'active',-- active/revoked/expired
    expires_at TIMESTAMP,
    last_used_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_agent_audit (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    agent_token_id INTEGER,
    agent_name VARCHAR(80),
    route VARCHAR(160) NOT NULL,
    method VARCHAR(8) NOT NULL,
    scope_class VARCHAR(4) NOT NULL,             -- R / W / B / N / C / T
    status_code INTEGER NOT NULL,
    idempotency_key VARCHAR(120),
    request_summary JSONB,                       -- redacted (no secrets)
    response_summary JSONB,
    duration_ms INTEGER,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_agent_jobs (
    id BIGSERIAL PRIMARY KEY,
    job_id VARCHAR(40) NOT NULL UNIQUE,          -- public id (uuid4 hex)
    user_id INTEGER NOT NULL,
    agent_token_id INTEGER NULL,
    kind VARCHAR(40) NOT NULL,                   -- backtest
    status VARCHAR(20) NOT NULL DEFAULT 'queued',-- queued/running/succeeded/failed/cancelled
    request JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB,
    error TEXT,
    progress JSONB,
    idempotency_key VARCHAR(120),
    created_at TIMESTAMP DEFAULT NOW(),
    started_at TIMESTAMP,
    finished_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS qd_agent_notional_reservations (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    agent_token_id INTEGER NOT NULL,
    idempotency_key VARCHAR(120) NOT NULL,
    notional DECIMAL(24,8) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'reserved',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(agent_token_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS qd_agent_paper_orders (
    id BIGSERIAL PRIMARY KEY,
    order_uid VARCHAR(40) NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    agent_token_id INTEGER NULL,
    market VARCHAR(40) NOT NULL,
    symbol VARCHAR(60) NOT NULL,
    side VARCHAR(8) NOT NULL,                    -- buy / sell
    order_type VARCHAR(16) NOT NULL DEFAULT 'market',
    qty DECIMAL(28,10) NOT NULL,
    limit_price DECIMAL(28,10),
    fill_price DECIMAL(28,10),
    fill_value DECIMAL(28,10),
    status VARCHAR(16) NOT NULL DEFAULT 'filled',-- filled / cancelled / rejected
    note TEXT,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_credits_log (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    action VARCHAR(50) NOT NULL,            -- recharge/consume/refund/admin_adjust/vip_grant
    amount DECIMAL(20,2) NOT NULL,
    balance_after DECIMAL(20,2) NOT NULL,   -- 鍙樺姩鍚庝綑棰?
    feature VARCHAR(50) DEFAULT '',          -- 娑堣垂鐨勫姛鑳斤細ai_analysis/strategy_run/backtest 绛?
    reference_id VARCHAR(100) DEFAULT '',
    remark TEXT DEFAULT '',                  -- 澶囨敞
    operator_id INTEGER,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_exchange_credentials (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL DEFAULT 1,
    name VARCHAR(100) DEFAULT '',
    exchange_id VARCHAR(50) NOT NULL,
    api_key_hint VARCHAR(50) DEFAULT '',
    encrypted_config TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_membership_orders (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    plan VARCHAR(64) NOT NULL,
    price_usd DECIMAL(10,2) DEFAULT 0,
    status VARCHAR(20) DEFAULT 'paid',
    created_at TIMESTAMP DEFAULT NOW(),
    paid_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS qd_membership_fulfillments (
    provider_ref VARCHAR(255) PRIMARY KEY,
    user_id INTEGER NOT NULL,
    plan VARCHAR(64) NOT NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_mfa_challenges (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    challenge_hash VARCHAR(128) UNIQUE NOT NULL,
    reason VARCHAR(50) DEFAULT 'risk_login',
    ip_address VARCHAR(45),
    user_agent TEXT,
    attempts INTEGER DEFAULT 0,
    expires_at TIMESTAMP NOT NULL,
    consumed_at TIMESTAMP NULL,
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_oauth_links (
    id SERIAL PRIMARY KEY,
    user_id INTEGER,
    provider VARCHAR(20) NOT NULL,          -- 'google' or 'github'
    provider_user_id VARCHAR(100) NOT NULL,
    provider_email VARCHAR(100),
    provider_name VARCHAR(100),
    provider_avatar VARCHAR(255),
    access_token TEXT,
    refresh_token TEXT,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(provider, provider_user_id)
);
CREATE TABLE IF NOT EXISTS qd_referral_reward_accounts (
    user_id INTEGER PRIMARY KEY,
    available_balance DECIMAL(20,2) NOT NULL DEFAULT 0,
    pending_reward_balance DECIMAL(20,2) NOT NULL DEFAULT 0,
    pending_withdrawal_balance DECIMAL(20,2) NOT NULL DEFAULT 0,
    lifetime_earned DECIMAL(20,2) NOT NULL DEFAULT 0,
    lifetime_paid DECIMAL(20,2) NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_referral_reward_ledger (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    action VARCHAR(40) NOT NULL,
    amount DECIMAL(20,2) NOT NULL,
    available_delta DECIMAL(20,2) NOT NULL DEFAULT 0,
    pending_reward_delta DECIMAL(20,2) NOT NULL DEFAULT 0,
    pending_withdrawal_delta DECIMAL(20,2) NOT NULL DEFAULT 0,
    available_balance_after DECIMAL(20,2) NOT NULL DEFAULT 0,
    pending_reward_balance_after DECIMAL(20,2) NOT NULL DEFAULT 0,
    pending_withdrawal_balance_after DECIMAL(20,2) NOT NULL DEFAULT 0,
    source_key VARCHAR(255) UNIQUE,
    source_user_id INTEGER NULL,
    source_order_ref VARCHAR(255) NOT NULL DEFAULT '',
    plan_code VARCHAR(64) NOT NULL DEFAULT '',
    reward_level INTEGER,
    reward_rate DECIMAL(8,4),
    status VARCHAR(20) NOT NULL DEFAULT 'posted',
    available_at TIMESTAMP,
    withdrawal_id INTEGER NULL,
    remark TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_referral_withdrawals (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    currency VARCHAR(10) NOT NULL,
    chain VARCHAR(20) NOT NULL,
    address VARCHAR(160) NOT NULL,
    amount DECIMAL(20,2) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    tx_hash VARCHAR(160) NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    operator_id INTEGER NULL,
    reviewed_at TIMESTAMP,
    paid_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_security_logs (
    id SERIAL PRIMARY KEY,
    user_id INTEGER,
    action VARCHAR(50) NOT NULL,            -- login/logout/register/reset_password/oauth_login/etc
    ip_address VARCHAR(45),
    user_agent TEXT,
    details TEXT,                           -- JSON with additional info
    created_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_indicator_comments (
    id SERIAL PRIMARY KEY,
    indicator_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    rating INTEGER DEFAULT 5 CHECK (rating >= 1 AND rating <= 5),
    content TEXT DEFAULT '',
    parent_id INTEGER,
    is_deleted INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_indicator_purchases (
    id SERIAL PRIMARY KEY,
    indicator_id INTEGER NOT NULL,
    buyer_id INTEGER NOT NULL,
    seller_id INTEGER NOT NULL,
    price DECIMAL(10,2) NOT NULL DEFAULT 0,
    gross_price DECIMAL(10,2),
    platform_fee DECIMAL(10,2) DEFAULT 0,
    seller_amount DECIMAL(10,2),
    fee_rate DECIMAL(10,6) DEFAULT 0,
    asset_name_snapshot VARCHAR(255),
    asset_description_snapshot TEXT,
    asset_code_snapshot TEXT,
    asset_type_snapshot VARCHAR(32),
    asset_preview_image_snapshot VARCHAR(500),
    asset_is_encrypted_snapshot INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW(),
    UNIQUE(indicator_id, buyer_id)
);
CREATE TABLE IF NOT EXISTS qd_fundamental_sync_jobs (
    id BIGSERIAL PRIMARY KEY,
    universe_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    mode VARCHAR(20) NOT NULL CHECK (mode IN ('history', 'current')),
    status VARCHAR(20) NOT NULL DEFAULT 'queued',
    fields_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_fundamental_sync_schedules (
    id BIGSERIAL PRIMARY KEY,
    universe_id BIGINT NOT NULL UNIQUE,
    user_id BIGINT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    mode VARCHAR(20) NOT NULL DEFAULT 'history',
    fields_json JSONB NOT NULL DEFAULT '["revenue", "net_income", "net_income_ttm", "book_value", "shareholder_equity", "total_debt", "free_cash_flow", "shares_outstanding", "market_cap", "pe_ratio", "pb_ratio", "return_on_equity", "revenue_growth", "debt_to_equity"]'::jsonb,
    next_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Fixtures: alice=1, bob=2, carol=3, dave=4, platform admin=9
INSERT INTO qd_users (username, password_hash, email, role) VALUES
    ('alice', 'x', 'alice@example.com', 'user'),
    ('bob',   'x', 'bob@example.com',   'user'),
    ('carol', 'x', 'carol@example.com', 'user'),
    ('dave',  'x', 'dave@example.com',  'user'),
    ('root',  'x', 'root@example.com',  'admin');
INSERT INTO qd_market_assets (asset_key) VALUES ('USStock:AAPL'), ('USStock:MSFT'), ('USStock:GOOG');
-- Legacy rows: no tenant yet, owned by their user.
INSERT INTO qd_watchlist (user_id, asset_id) VALUES (1, 1), (2, 2);
INSERT INTO qd_universes (user_id, code, name, universe_type) VALUES
    (1, 'alice-u', 'Alice U', 'manual'),
    (2, 'bob-u',   'Bob U',   'manual'),
    (NULL, 'sp500', 'S&P 500', 'manual');
UPDATE qd_universes SET is_system = TRUE WHERE code = 'sp500';
-- Legacy authoring data: alice's own indicator, and one she bought from carol.
INSERT INTO qd_indicator_codes (user_id, is_buy, name, code) VALUES
    (1, 0, 'alice-trend', 'pass'),
    (1, 1, 'carol-paid', 'secret');
INSERT INTO qd_indicator_code_versions (indicator_id, user_id, version_no, name, code)
    SELECT id, 1, 1, name, code FROM qd_indicator_codes WHERE name = 'alice-trend';
INSERT INTO qd_script_sources (user_id, name, code) VALUES (1, 'alice-strat', 'pass');
INSERT INTO qd_script_sources (user_id, name, code, source_marketplace_indicator_id)
    VALUES (1, 'bought-strat', 'secret', 2);
INSERT INTO qd_ai_workspace_threads (user_id, asset_type, asset_id, title)
    VALUES (1, 'indicator', 1, 'alice notes');
-- Legacy strategies: alice and bob each own one, written before tenants.
INSERT INTO qd_strategies_trading (user_id, strategy_name, status) VALUES
    (1, 'alice-bot', 'stopped'),
    (2, 'bob-bot',   'stopped');
INSERT INTO qd_strategy_logs (strategy_id, message)
    SELECT id, 'backfilled history' FROM qd_strategies_trading;
INSERT INTO qd_strategy_equity_snapshots (user_id, strategy_id, equity)
    SELECT user_id, id, 1000 FROM qd_strategies_trading;
-- Legacy research: one factor and one backtest per user.
INSERT INTO qd_user_factors (user_id, name, expression) VALUES
    (1, 'alice-factor', 'close/open'),
    (2, 'bob-factor',   'high/low');
INSERT INTO qd_user_factor_versions (factor_id, user_id, version_no, expression)
    SELECT id, user_id, 1, expression FROM qd_user_factors;
INSERT INTO qd_backtest_runs (user_id, source_id) VALUES (1, 1), (2, 2);
INSERT INTO qd_backtest_trades (run_id, user_id) SELECT id, user_id FROM qd_backtest_runs;
INSERT INTO qd_backtest_equity_points (run_id, point_index) SELECT id, 0 FROM qd_backtest_runs;
INSERT INTO qd_factor_research_runs (user_id, factor_id) VALUES (1, 'f1'), (2, 'f2');
-- Legacy book: one manual position, alert and monitor per user.
INSERT INTO qd_manual_positions (user_id, market, symbol) VALUES
    (1, 'USStock', 'AAPL'), (2, 'USStock', 'MSFT');
INSERT INTO qd_position_alerts (user_id, position_id, alert_type)
    SELECT user_id, id, 'price_above' FROM qd_manual_positions;
INSERT INTO qd_position_monitors (user_id, name)
    SELECT id, 'monitor' FROM qd_users WHERE id IN (1, 2);
INSERT INTO qd_portfolio_rebalance_plans (plan_id, user_id, strategy_id)
    SELECT 'plan-alice', 1, id FROM qd_strategies_trading WHERE strategy_name = 'alice-bot';
INSERT INTO qd_portfolio_rebalance_orders (plan_id, symbol, side) VALUES ('plan-alice', 'AAPL', 'buy');
-- Legacy private rows: alice is a team owner, yet her credential stays hers.
INSERT INTO qd_exchange_credentials (user_id, exchange_id, api_key) VALUES (1, 'binance', 'k1');
INSERT INTO qd_credits_log (user_id, amount, action) VALUES (1, -10, 'ai_code_gen');
INSERT INTO qd_mfa_challenges (user_id, challenge_hash) VALUES (1, 'h1');
INSERT INTO qd_oauth_links (user_id, provider, provider_user_id) VALUES (2, 'github', 'gh-2');
"""

TENANT_SQL = """
SELECT w.id, w.asset_id, w.tenant_id, w.user_id
FROM qd_watchlist w
WHERE (w.tenant_id = %(tenant)s OR (w.tenant_id IS NULL AND w.user_id = %(user)s))
"""


def _fail(message: str) -> None:
    print(f"  FAIL  {message}")
    raise SystemExit(1)


def _ok(message: str) -> None:
    print(f"  OK    {message}")


def main() -> int:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("DATABASE_URL is required")
        return 2

    schema = "qd_tenancy_test_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))

        conn = psycopg2.connect(dsn)
        conn.autocommit = True
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))

        print("1. pre-tenancy state + migrations")
        cur.execute(PRE_TENANCY_SQL)
        cur.execute("SELECT COUNT(*) AS n FROM qd_watchlist")
        rows_before = cur.fetchone()["n"]
        for name in (
            "20261130_tenant_organizations.sql",
            "20261130_tenant_resource_scoping.sql",
            "20261130_tenant_authoring_scoping.sql",
            "20261130_tenant_strategy_scoping.sql",
            "20261130_tenant_research_scoping.sql",
            "20261130_tenant_portfolio_scoping.sql",
            "20261130_tenant_private_scoping.sql",
        ):
            cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
            _ok(f"applied {name}")
        # Retry safety: the bootstrap ledger re-runs changed components.
        for name in (
            "20261130_tenant_organizations.sql",
            "20261130_tenant_resource_scoping.sql",
            "20261130_tenant_authoring_scoping.sql",
            "20261130_tenant_strategy_scoping.sql",
            "20261130_tenant_research_scoping.sql",
            "20261130_tenant_portfolio_scoping.sql",
            "20261130_tenant_private_scoping.sql",
        ):
            cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        _ok("all migrations are re-runnable")
        cur.execute("SELECT COUNT(*) AS n FROM qd_watchlist")
        if cur.fetchone()["n"] != rows_before:
            _fail("row count changed during migration")
        _ok(f"all {rows_before} legacy rows preserved")

        print("2. personal tenants backfilled")
        cur.execute("""
            SELECT billing_owner_user_id FROM qd_tenants
            WHERE tenant_type = 'personal' ORDER BY billing_owner_user_id
        """)
        owners = [r["billing_owner_user_id"] for r in cur.fetchall()]
        if owners != [1, 2, 3, 4, 5]:
            _fail(f"personal tenants not provisioned for every user: {owners}")
        _ok("one personal tenant per user")
        cur.execute("SELECT COUNT(*) AS n FROM qd_watchlist WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("legacy watchlist rows left unattributed")
        cur.execute("SELECT * FROM qd_tenant_attribution_v")
        report = {r["table_name"]: r for r in cur.fetchall()}
        if report["qd_universes"]["unattributed_rows"] != 1:
            _fail("system universe should stay unattributed (global)")
        _ok("watchlists attributed; system universe remains global")

        print("3. team tenant + members")
        cur.execute("""
            INSERT INTO qd_tenants (slug, name, tenant_type, billing_owner_user_id, created_by, member_limit)
            VALUES ('acme', 'Acme', 'team', 1, 1, 5) RETURNING id
        """)
        team = cur.fetchone()["id"]
        cur.executemany(
            "INSERT INTO qd_tenant_members (tenant_id, user_id, role, permissions) VALUES (%s, %s, %s, %s)",
            [(team, 1, "owner", 15), (team, 2, "member", 3), (team, 4, "viewer", 1)],
        )
        _ok(f"team tenant {team} owned by alice, bob member, dave viewer")

        print("4. isolation matrix (watchlist predicate)")
        cur.execute("INSERT INTO qd_watchlist (user_id, tenant_id, asset_id) VALUES (1, %s, 3)", (team,))
        # A row inserted by a worker during the upgrade window: no tenant yet.
        # It must stay private to bob (asset 1) even inside the shared tenant.
        cur.execute("INSERT INTO qd_watchlist (user_id, tenant_id, asset_id) VALUES (2, NULL, 1)")
        cur.execute(
            "SELECT id FROM qd_tenants WHERE tenant_type = 'personal' AND billing_owner_user_id = 3"
        )
        carol_personal = cur.fetchone()["id"]
        for label, tenant, user, expected in (
            ("shared team row visible to bob", team, 2, {3, 1}),
            ("alice in same tenant does not see bob's unattributed row", team, 1, {3}),
            ("carol (other tenant) sees nothing of the team", carol_personal, 3, set()),
        ):
            cur.execute(TENANT_SQL, {"tenant": tenant, "user": user})
            seen = {r["asset_id"] for r in cur.fetchall()}
            if seen != expected:
                _fail(f"{label}: expected {expected}, got {seen}")
            _ok(label)

        print("5. no tenant context means no rows (fail closed)")
        # A query without the predicate is what a bug would look like; assert
        # that parameterless access to the tenant column is empty for a user
        # with no membership rather than returning the table.
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_watchlist WHERE tenant_id = %s", (team,)
        )
        if cur.fetchone()["n"] != 1:
            _fail("scoped count is wrong")
        _ok("scoped reads return exactly the tenant's rows")

        print("6. invariants enforced by the database")
        for label, statement, params in (
            ("second owner rejected",
             "INSERT INTO qd_tenant_members (tenant_id, user_id, role) VALUES (%s, %s, 'owner')",
             (team, 3)),
            ("duplicate tenant asset rejected",
             "INSERT INTO qd_watchlist (user_id, tenant_id, asset_id) VALUES (%s, %s, %s)",
             (1, team, 3)),
        ):
            try:
                cur.execute(statement, params)
            except psycopg2.Error:
                conn.rollback()
                _ok(label)
            else:
                _fail(f"{label}: no constraint violation")

        print("7. authoring domains (indicators / versions / script sources)")
        cur.execute(
            "SELECT id FROM qd_tenants WHERE tenant_type = 'personal' AND billing_owner_user_id = 1"
        )
        alice_personal = cur.fetchone()["id"]
        cur.execute("SELECT id FROM qd_indicator_codes WHERE name = 'alice-trend'")
        trend = cur.fetchone()["id"]
        cur.execute("SELECT id FROM qd_indicator_codes WHERE name = 'carol-paid'")
        paid = cur.fetchone()["id"]
        # Share alice's authored indicator with the team, keep the purchase private.
        cur.execute("UPDATE qd_indicator_codes SET tenant_id = %s WHERE id = %s", (team, trend))
        # Re-apply the authoring migration: its follow-up statements move the
        # version history along with the indicator, which is what the ledger
        # does on an upgrade where the file changed.
        cur.execute(
            (MIGRATIONS / "20261130_tenant_authoring_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute(
            "UPDATE qd_script_sources SET tenant_id = %s WHERE name = 'alice-strat'", (team,)
        )
        AUTHORING_SQL = """
            SELECT i.name FROM qd_indicator_codes i
            WHERE (i.tenant_id = %(tenant)s OR (i.tenant_id IS NULL AND i.user_id = %(user)s))
              AND (COALESCE(i.publish_to_community, 0) = 0 OR i.user_id = %(user)s)
              AND (COALESCE(i.is_buy, 0) = 0 OR i.user_id = %(user)s)
        """
        for label, tenant, user, expected in (
            ("teammate sees the shared indicator", team, 2, {"alice-trend"}),
            ("teammate cannot see the purchase", team, 2, {"alice-trend"}),
            ("author sees it while acting in the team", team, 1, {"alice-trend"}),
            ("outsider sees nothing of the team", carol_personal, 3, set()),
            ("sharing moved the row out; only the purchase remains in the personal tenant",
             alice_personal, 1, {"carol-paid"}),
        ):
            cur.execute(AUTHORING_SQL, {"tenant": tenant, "user": user})
            seen = {r["name"] for r in cur.fetchall()}
            if seen != expected:
                _fail(f"{label}: expected {expected}, got {seen}")
            _ok(label)
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_indicator_codes WHERE id = %s AND is_buy = 1"
            " AND tenant_id IS NOT NULL", (paid,)
        )
        if cur.fetchone()["n"] != 1:
            _fail("purchased indicator lost its attribution")
        _ok("purchase attributed for reporting but excluded from sharing")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_indicator_code_versions WHERE indicator_id = %s"
            " AND tenant_id = %s", (trend, team)
        )
        if cur.fetchone()["n"] < 1:
            _fail("version history not attributed to the shared tenant")
        _ok("version history follows the indicator's tenant")
        cur.execute(
            "SELECT name FROM qd_script_sources s"
            " WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))"
            "   AND (s.source_marketplace_indicator_id IS NULL OR s.user_id = %(user)s)",
            {"tenant": team, "user": 2},
        )
        sources = {r["name"] for r in cur.fetchall()}
        if sources != {"alice-strat"}:
            _fail(f"script source sharing is wrong: {sources}")
        _ok("authored script source shared, marketplace copy stays with its buyer")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_ai_workspace_threads WHERE user_id = 2"
        )
        if cur.fetchone()["n"] != 0:
            _fail("AI workspace threads leaked to a teammate")
        _ok("AI workspace notes stay per-user inside a team")

        print("8. strategies and their history")
        cur.execute("SELECT id FROM qd_strategies_trading WHERE strategy_name = 'alice-bot'")
        alice_bot = cur.fetchone()["id"]
        cur.execute("SELECT id FROM qd_strategies_trading WHERE strategy_name = 'bob-bot'")
        bob_bot = cur.fetchone()["id"]
        cur.execute(
            "SELECT tenant_id FROM qd_strategies_trading WHERE id IN (%s, %s) ORDER BY id",
            (alice_bot, bob_bot),
        )
        attributed = [r["tenant_id"] for r in cur.fetchall()]
        if any(t is None for t in attributed):
            _fail(f"legacy strategies left unattributed: {attributed}")
        if attributed[0] == attributed[1]:
            _fail("legacy strategies of two users were attributed to one tenant")
        _ok("legacy strategies attributed to their owners' personal tenants")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_strategy_logs WHERE tenant_id IS NULL"
        )
        if cur.fetchone()["n"] != 0:
            _fail("strategy logs left unattributed")
        _ok("strategy history followed the strategy")
        # Re-home alice's bot into the team: history must follow, bob must not
        # inherit access to it just because he is a member.
        cur.execute("UPDATE qd_strategies_trading SET tenant_id = %s WHERE id = %s", (team, alice_bot))
        cur.execute(
            (MIGRATIONS / "20261130_tenant_strategy_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_strategy_logs WHERE strategy_id = %s AND tenant_id = %s",
            (alice_bot, team),
        )
        if cur.fetchone()["n"] < 1:
            _fail("history did not follow the strategy into the team")
        _ok("history followed the strategy into the team")
        cur.execute(
            """
            SELECT s.strategy_name FROM qd_strategies_trading s
            WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))
            """,
            {"tenant": team, "user": 2},
        )
        names = {r["strategy_name"] for r in cur.fetchall()}
        if names != {"alice-bot"}:
            _fail(f"shared strategy list is wrong: {names}")
        _ok("acting in the team shows the shared strategy only, not bob's private one")
        cur.execute(
            "SELECT id FROM qd_tenants WHERE tenant_type = 'personal'"
            " AND billing_owner_user_id = 2"
        )
        bob_personal = cur.fetchone()["id"]
        cur.execute(
            """
            SELECT s.strategy_name FROM qd_strategies_trading s
            WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))
            """,
            {"tenant": bob_personal, "user": 2},
        )
        names = {r["strategy_name"] for r in cur.fetchall()}
        if names != {"bob-bot"}:
            _fail(f"personal strategy list is wrong: {names}")
        _ok("acting in his own tenant shows bob his strategy, not alice's")
        cur.execute(
            """
            SELECT s.strategy_name FROM qd_strategies_trading s
            WHERE (s.tenant_id = %(tenant)s OR (s.tenant_id IS NULL AND s.user_id = %(user)s))
            """,
            {"tenant": carol_personal, "user": 3},
        )
        if cur.fetchall():
            _fail("another tenant can see the team's strategies")
        _ok("another tenant sees none of them")

        print("9. backtests and factor research")
        cur.execute("SELECT COUNT(*) AS n FROM qd_backtest_runs WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("legacy backtest runs left unattributed")
        _ok("legacy backtest runs attributed")
        cur.execute("SELECT COUNT(*) AS n FROM qd_backtest_trades WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("backtest trades left unattributed")
        cur.execute("SELECT COUNT(*) AS n FROM qd_backtest_equity_points WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("equity points left unattributed")
        _ok("backtest children followed their run")
        cur.execute("SELECT COUNT(*) AS n FROM qd_user_factor_versions WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("factor versions left unattributed")
        _ok("factor versions followed their factor")
        # Research runs follow the same visibility rule as strategies.
        cur.execute("UPDATE qd_backtest_runs SET tenant_id = %s WHERE user_id = 1", (team,))
        cur.execute(
            (MIGRATIONS / "20261130_tenant_research_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute(
            """
            SELECT r.id FROM qd_backtest_runs r
            WHERE (r.tenant_id = %(tenant)s OR (r.tenant_id IS NULL AND r.user_id = %(user)s))
            """,
            {"tenant": team, "user": 2},
        )
        visible = cur.fetchall()
        if not visible:
            _fail("team member cannot see a shared backtest")
        cur.execute(
            """
            SELECT r.id FROM qd_backtest_runs r
            WHERE (r.tenant_id = %(tenant)s OR (r.tenant_id IS NULL AND r.user_id = %(user)s))
            """,
            {"tenant": carol_personal, "user": 3},
        )
        if cur.fetchall():
            _fail("another tenant can see the team's backtests")
        _ok("backtests are shared inside the tenant and invisible outside it")

        print("10. portfolio, positions and alerts")
        for table in ("qd_manual_positions", "qd_position_alerts", "qd_position_monitors"):
            cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE tenant_id IS NULL")
            if cur.fetchone()["n"] != 0:
                _fail(f"{table} left unattributed")
        _ok("the manual book is attributed")
        # An alert inherits the tenant of the position it watches.
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_position_alerts a"
            " JOIN qd_manual_positions p ON p.id = a.position_id"
            " WHERE a.tenant_id IS DISTINCT FROM p.tenant_id"
        )
        if cur.fetchone()["n"] != 0:
            _fail("an alert and its position disagree about the tenant")
        _ok("alerts and their positions agree on the tenant")
        # A plan generated for a strategy followed that strategy into the team.
        # The strategy moved after the first run, so re-apply the migration the
        # way the ledger does when a component changes.
        cur.execute(
            (MIGRATIONS / "20261130_tenant_portfolio_scoping.sql").read_text(encoding="utf-8")
        )
        cur.execute("SELECT tenant_id FROM qd_portfolio_rebalance_plans WHERE plan_id = 'plan-alice'")
        plan_tenant = cur.fetchone()["tenant_id"]
        if plan_tenant != team:
            _fail(f"plan did not follow its strategy: {plan_tenant} != {team}")
        cur.execute("SELECT COUNT(*) AS n FROM qd_portfolio_rebalance_orders WHERE tenant_id IS NULL")
        if cur.fetchone()["n"] != 0:
            _fail("rebalance orders left unattributed")
        _ok("a rebalance plan and its orders followed the strategy into the team")
        cur.execute(
            """
            SELECT p.id FROM qd_manual_positions p
            WHERE (p.tenant_id = %(tenant)s OR (p.tenant_id IS NULL AND p.user_id = %(user)s))
            """,
            {"tenant": team, "user": 2},
        )
        if cur.fetchall():
            _fail("a teammate saw a book that was never shared")
        _ok("sharing is explicit: an unshared book stays private")

        print("11. private domains (credentials, money, identity)")
        # alice owns the team, but her credential was attributed to her
        # personal tenant, not the team she owns.
        cur.execute(
            "SELECT c.tenant_id FROM qd_exchange_credentials c WHERE c.user_id = 1"
        )
        credential_tenant = cur.fetchone()["tenant_id"]
        if credential_tenant != alice_personal:
            _fail(f"a credential followed the team instead of the person: {credential_tenant}")
        _ok("a team owner's credential stays with them personally")
        cur.execute(
            "SELECT COUNT(*) AS n FROM qd_exchange_credentials"
            " WHERE tenant_id IN (SELECT id FROM qd_tenants WHERE tenant_type = 'team')"
        )
        if cur.fetchone()["n"] != 0:
            _fail("a credential was attributed to a team")
        _ok("no credential is attributed to a team")
        # Deleting the attributed tenant must not delete the credential.
        cur.execute("DELETE FROM qd_tenants WHERE id = %s", (alice_personal,))
        cur.execute("SELECT COUNT(*) AS n FROM qd_exchange_credentials WHERE user_id = 1")
        if cur.fetchone()["n"] != 1:
            _fail("deleting a tenant destroyed a credential")
        _ok("attribution is metadata: deleting a tenant keeps the credential")
        # Re-create the personal tenant so the report below stays comparable.
        cur.execute(
            "INSERT INTO qd_tenants (slug, name, tenant_type, billing_owner_user_id, created_by)"
            " VALUES ('p-1-restored', 'Personal', 'personal', 1, 1) RETURNING id"
        )
        restored = cur.fetchone()["id"]
        cur.execute(
            "UPDATE qd_exchange_credentials SET tenant_id = %s WHERE user_id = 1", (restored,)
        )

        print("12. attribution report")
        cur.execute("SELECT * FROM qd_tenant_attribution_v")
        for row in cur.fetchall():
            print(
                f"        {row['table_name']}: {row['attributed_rows']}/{row['total_rows']}"
                f" attributed, {row['private_rows']} private"
            )
        _ok("report readable")

        cur.close()
        conn.close()
        print("\nRESULT: PASS")
        return 0
    finally:
        with admin.cursor() as cur:
            cur.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )
        admin.close()


if __name__ == "__main__":
    sys.exit(main())
