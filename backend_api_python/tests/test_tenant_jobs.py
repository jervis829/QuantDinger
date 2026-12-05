"""Background jobs must inherit the tenant they were submitted under.

A job outlives its request. Both execution paths (the local thread pool and the
Celery worker) resume it with no tenant context, so a runner that touches a
tenant-scoped service used to fail closed with ``tenant.context_required`` even
though the submitting user had an active tenant. That is what "策略进化" hit.
"""
from __future__ import annotations

import pytest

from app.tenancy import context as ctx
from app.tenancy.context import current_tenant_id, require_tenant
from app.tenancy.errors import MissingTenantContext
from app.tenancy.scoping import scope
from app.utils import agent_jobs


def _tenant(tenant_id, tenant_type="team", role="member", user_id=7):
    return ctx.TenantContext(
        tenant_id=tenant_id, tenant_type=tenant_type, slug=f"t-{tenant_id}",
        name=f"Tenant {tenant_id}", role=role, user_id=user_id, status="active",
    )


class _Cursor:
    def __init__(self):
        self.statements = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.statements.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return None

    def close(self):
        pass


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        pass


class _RecordingExecutor:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args):
        self.submitted.append(fn)


# --------------------------------------------------------------------------- #
# The gap: a runner without the binding fails closed
# --------------------------------------------------------------------------- #


def test_a_runner_without_binding_fails_closed():
    """This is the reported failure, reproduced at its source."""
    with pytest.raises(MissingTenantContext) as excinfo:
        scope("s")
    assert excinfo.value.code == "tenant.context_required"


# --------------------------------------------------------------------------- #
# The binding
# --------------------------------------------------------------------------- #


def test_scope_binds_the_tenant_carried_by_the_job(monkeypatch):
    monkeypatch.setattr(ctx, "load_membership", lambda user_id, tenant_id: _tenant(tenant_id, user_id=user_id))

    with agent_jobs.job_tenant_scope(7, {agent_jobs.TENANT_PAYLOAD_KEY: 42}):
        assert require_tenant().tenant_id == 42
        clause, params = scope("s")
        assert params[0] == 42
        assert "s.tenant_id" in clause


def test_scope_falls_back_to_the_submitters_personal_tenant(monkeypatch):
    """Jobs submitted before this fix carry no tenant; they still resolve."""
    monkeypatch.setattr(ctx, "load_personal_membership", lambda user_id: _tenant(11, "personal", "owner", user_id))

    with agent_jobs.job_tenant_scope(7, {"sourceId": 3}):
        assert require_tenant().tenant_id == 11


def test_scope_releases_the_tenant_when_the_job_finishes(monkeypatch):
    monkeypatch.setattr(ctx, "load_membership", lambda user_id, tenant_id: _tenant(tenant_id, user_id=user_id))

    with agent_jobs.job_tenant_scope(7, {agent_jobs.TENANT_PAYLOAD_KEY: 42}):
        assert current_tenant_id() == 42
    assert current_tenant_id() is None


def test_scope_refuses_a_tenant_the_submitter_does_not_belong_to(monkeypatch):
    """A stale or forged id in the payload must not become a scope."""
    monkeypatch.setattr(ctx, "load_membership", lambda user_id, tenant_id: None)

    with pytest.raises(MissingTenantContext):
        with agent_jobs.job_tenant_scope(7, {agent_jobs.TENANT_PAYLOAD_KEY: 99}):
            pass


def test_unparseable_tenant_falls_back_rather_than_crashing(monkeypatch):
    monkeypatch.setattr(ctx, "load_personal_membership", lambda user_id: _tenant(11, "personal", "owner", user_id))

    with agent_jobs.job_tenant_scope(7, {agent_jobs.TENANT_PAYLOAD_KEY: "not-a-number"}):
        assert require_tenant().tenant_id == 11


# --------------------------------------------------------------------------- #
# Recording the tenant at submit time
# --------------------------------------------------------------------------- #


def test_submit_records_the_active_tenant_in_the_stored_payload(monkeypatch):
    cursor = _Cursor()
    monkeypatch.setattr(agent_jobs, "get_db_connection", lambda: _Connection(cursor))
    monkeypatch.setattr(agent_jobs, "_new_job_id", lambda: "job-1")
    monkeypatch.setattr(agent_jobs, "_submitted_tenant_id", lambda: 42)
    executor = _RecordingExecutor()
    monkeypatch.setattr(agent_jobs, "_get_executor", lambda: executor)

    agent_jobs.submit_job(
        user_id=7,
        agent_token_id=None,
        kind="strategy_evolution",
        request_payload={"sourceId": 3},
        runner=lambda payload: {},
    )

    insert = next(stmt for stmt in cursor.statements if "INSERT INTO qd_agent_jobs" in stmt[0])
    assert agent_jobs.TENANT_PAYLOAD_KEY in insert[1][4]
    assert executor.submitted, "the job should still be dispatched"


def test_submit_outside_a_tenant_stores_nothing_extra(monkeypatch):
    cursor = _Cursor()
    monkeypatch.setattr(agent_jobs, "get_db_connection", lambda: _Connection(cursor))
    monkeypatch.setattr(agent_jobs, "_new_job_id", lambda: "job-2")
    monkeypatch.setattr(agent_jobs, "_submitted_tenant_id", lambda: None)
    monkeypatch.setattr(agent_jobs, "_get_executor", lambda: _RecordingExecutor())

    agent_jobs.submit_job(
        user_id=7,
        agent_token_id=None,
        kind="strategy_evolution",
        request_payload={"sourceId": 3},
        runner=lambda payload: {},
    )

    insert = next(stmt for stmt in cursor.statements if "INSERT INTO qd_agent_jobs" in stmt[0])
    assert agent_jobs.TENANT_PAYLOAD_KEY not in insert[1][4]


def test_submitted_tenant_id_is_none_without_a_context():
    assert agent_jobs._submitted_tenant_id() is None


def test_idempotent_replay_ignores_the_recorded_tenant(monkeypatch):
    """A retry must not look like a different request just because of the key."""
    stored = {"sourceId": 3, agent_jobs.TENANT_PAYLOAD_KEY: 42}
    cursor = _Cursor()
    cursor.fetchone = lambda: {"job_id": "job-3", "kind": "strategy_evolution",
                               "status": "queued", "request": stored,
                               "created_at": "2026-01-01T00:00:00Z"}
    monkeypatch.setattr(agent_jobs, "get_db_connection", lambda: _Connection(cursor))
    monkeypatch.setattr(agent_jobs, "_submitted_tenant_id", lambda: 42)

    receipt = agent_jobs.submit_job(
        user_id=7,
        agent_token_id=9,
        kind="strategy_evolution",
        request_payload={"sourceId": 3},
        runner=lambda payload: {},
        idempotency_key="k1",
    )
    assert receipt["duplicate"] is True
    assert receipt["job_id"] == "job-3"


# --------------------------------------------------------------------------- #
# Both execution paths apply the binding
# --------------------------------------------------------------------------- #


def test_celery_worker_binds_before_running_the_job(monkeypatch):
    from app.tasks import agent_jobs as task_module

    seen = {}

    def fake_execute(kind, payload, on_progress):
        seen["tenant"] = current_tenant_id()
        return {"ok": True}

    monkeypatch.setattr(
        agent_jobs, "get_job_for_worker",
        lambda job_id: {"job_id": job_id, "user_id": 7, "kind": "strategy_evolution",
                        "status": "queued", "request": {agent_jobs.TENANT_PAYLOAD_KEY: 42}},
    )
    monkeypatch.setattr(agent_jobs, "_set_status", lambda *a, **k: True)
    monkeypatch.setattr(agent_jobs, "_publish_progress", lambda *a, **k: None)
    monkeypatch.setattr(agent_jobs, "_set_result", lambda *a, **k: True)
    monkeypatch.setattr(agent_jobs, "is_job_cancelled", lambda job_id: False)
    monkeypatch.setattr(ctx, "load_membership", lambda user_id, tenant_id: _tenant(tenant_id, user_id=user_id))
    monkeypatch.setattr(task_module, "_execute", fake_execute)

    task_module.execute_agent_job.run("job-1")

    assert seen["tenant"] == 42


def test_both_execution_paths_use_the_shared_binding():
    """Guards against a third copy of the dispatch logic skipping it."""
    from pathlib import Path as _Path

    from app.tasks import agent_jobs as task_module

    local_source = _Path(agent_jobs.__file__).read_text()
    celery_source = _Path(task_module.__file__).read_text()

    assert "with job_tenant_scope(" in local_source
    assert "agent_jobs.job_tenant_scope(" in celery_source


def test_a_job_with_no_resolvable_tenant_runs_unbound_rather_than_failing_dispatch(monkeypatch, caplog):
    """A worker that cannot read the tenant must not break unrelated jobs.

    The runner's own tenant-scoped queries still fail closed; only the dispatch
    is tolerant, so a permissive-but-unscoped run cannot happen.
    """
    import logging

    monkeypatch.setattr(ctx, "load_personal_membership", lambda user_id: None)
    caplog.set_level(logging.WARNING, logger=agent_jobs.__name__)

    with agent_jobs.job_tenant_scope(7, {"sourceId": 3}):
        assert current_tenant_id() is None
        with pytest.raises(MissingTenantContext):
            scope("s")

    assert "running unbound" in caplog.text
