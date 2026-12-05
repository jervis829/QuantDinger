"""The sandbox's memory ceiling: what happens when a platform cannot provide it.

Strategy discovery executes untrusted ``initialize`` code and refuses to run
unless the worker's address space is capped. macOS keeps ``RLIMIT_AS`` in the
``resource`` module and accepts the call, but the kernel does not honour it for
``mmap`` allocations, which is where numpy and pandas get their memory. The old
code discovered this by catching one ``OSError`` around four ``setrlimit``
calls and returning ``False`` -- which also threw away the CPU-time and
file-size ceilings, and refused discovery with no explanation and no way out.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# app/utils/http.py shadows the stdlib once that directory is on sys.path,
# and requests imports http.client on the way to anything network-shaped.
# Cache the real modules first, then add the path.
import http  # noqa: F401,E402
import http.client  # noqa: F401,E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "utils"))

import safe_exec  # noqa: E402
import safe_exec_worker  # noqa: E402


class _FakeResource:
    """Stand-in for ``resource`` that records calls and can refuse one limit."""

    RLIMIT_CPU = "cpu"
    RLIMIT_FSIZE = "fsize"
    RLIMIT_NOFILE = "nofile"
    RLIMIT_AS = "as"

    def __init__(self, refuse=()):
        self.refuse = set(refuse)
        self.applied = []

    def setrlimit(self, limit, values):
        if limit in self.refuse:
            raise OSError(22, "Invalid argument")
        self.applied.append(limit)


def _install(monkeypatch, fake):
    monkeypatch.setitem(sys.modules, "resource", fake)
    return fake


def test_a_working_kernel_applies_every_limit(monkeypatch):
    fake = _install(monkeypatch, _FakeResource())
    limited, reason = safe_exec_worker._apply_resource_limits(20, 512)
    assert limited is True
    assert reason == ""
    assert set(fake.applied) == {"cpu", "fsize", "nofile", "as"}


def test_refusing_the_memory_limit_keeps_the_other_ceilings(monkeypatch):
    """The regression: one refused limit must not discard the rest."""
    fake = _install(monkeypatch, _FakeResource(refuse={"as"}))
    limited, reason = safe_exec_worker._apply_resource_limits(20, 512)
    assert limited is False
    assert "RLIMIT_AS" in reason
    assert set(fake.applied) == {"cpu", "fsize", "nofile"}


def test_missing_rlimit_as_is_reported_not_guessed(monkeypatch):
    class _NoAddressSpaceLimit(_FakeResource):
        RLIMIT_AS = None

    _install(monkeypatch, _NoAddressSpaceLimit())
    limited, reason = safe_exec_worker._apply_resource_limits(20, 512)
    assert limited is False
    assert "RLIMIT_AS" in reason


def test_the_refusal_names_the_cause_and_the_way_out():
    message = safe_exec_worker._memory_limit_failure("setrlimit(RLIMIT_AS) failed on darwin: [Errno 22]")
    assert "memory limit could not be applied" in message
    assert "darwin" in message
    assert safe_exec_worker._ALLOW_NO_MEMORY_LIMIT_ENV in message
    # It has to say what the downgrade actually is, not just that it exists.
    assert "wall clock" in message


def test_the_opt_out_is_off_by_default(monkeypatch):
    monkeypatch.delenv(safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV, raising=False)
    assert safe_exec.allow_no_memory_limit() is False
    assert safe_exec_worker._allow_no_memory_limit() is False
    assert safe_exec._sandbox_worker_env()[safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV] == "0"


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_opt_in_reaches_both_sides_of_the_pipe(monkeypatch, value):
    monkeypatch.setenv(safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV, value)
    assert safe_exec.allow_no_memory_limit() is True
    assert safe_exec_worker._allow_no_memory_limit() is True
    # The parent hands it to the worker, and the worker's own env reset keeps it.
    assert safe_exec._sandbox_worker_env()[safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV] == "1"


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe"])
def test_anything_else_is_not_consent(monkeypatch, value):
    monkeypatch.setenv(safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV, value)
    assert safe_exec.allow_no_memory_limit() is False


def test_worker_environment_keeps_both_opt_outs(monkeypatch):
    """Both keys must survive the reset, or the opt-out cannot be honoured."""
    monkeypatch.setenv(safe_exec_worker._ALLOW_NO_LANDLOCK_ENV, "1")
    monkeypatch.setenv(safe_exec_worker._ALLOW_NO_MEMORY_LIMIT_ENV, "1")
    env = safe_exec_worker._worker_environment()
    assert env[safe_exec_worker._ALLOW_NO_LANDLOCK_ENV] == "1"
    assert env[safe_exec_worker._ALLOW_NO_MEMORY_LIMIT_ENV] == "1"
    assert env["QD_SANDBOX_WORKER"] == "1"
    assert not any("SECRET" in key or "PASSWORD" in key for key in env)


def test_memory_mode_matches_the_platform():
    mode = safe_exec.memory_limit_mode()
    assert mode in {"rlimit-as", "parent-job", "unenforced"}
    if sys.platform == "darwin":
        assert mode == "unenforced"
    elif sys.platform == "win32":
        assert mode == "parent-job"
    elif sys.platform.startswith("linux"):
        assert mode == "rlimit-as"


def test_discovery_payload_carries_the_opt_out(monkeypatch):
    """The worker is a separate process: the decision has to travel as a field."""
    captured = {}

    class _Stop(Exception):
        pass

    def _fake_popen(*args, **kwargs):
        captured.update(kwargs)
        raise _Stop()

    monkeypatch.setenv(safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV, "1")
    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr(safe_exec, "validate_code_safety", lambda code: (True, None))
    with pytest.raises(_Stop):
        safe_exec.safe_discover_strategy_isolated("def initialize(ctx):\n    pass\n")
    assert captured["env"][safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV] == "1"
