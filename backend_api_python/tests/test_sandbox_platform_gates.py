"""What the sandbox does on a platform that is not Linux.

Landlock and seccomp are Linux kernel facilities and macOS/Windows expose
nothing a Python process can install in their place. The worker used to answer
"sandbox network isolation requires Linux" and stop there, which is correct and
useless: it names neither the flag nor what the operator is left with. macOS was
therefore unable to run a strategy backtest at all, even though the same
operator had already accepted a weaker sandbox for Landlock.

Each boundary now has its own opt-out and its own sentence describing the cost.
These tests pin the refusal, the consent, and the honesty of both.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# See test_sandbox_landlock.py: app/utils/http.py shadows the stdlib once that
# directory is on sys.path, and requests imports http.client.
import http  # noqa: F401
import http.client  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "utils"))

import safe_exec  # noqa: E402
import safe_exec_worker  # noqa: E402


def _on_macos(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")


def _clear_opt_outs(monkeypatch):
    for name in (
        safe_exec.ALLOW_NO_LANDLOCK_ENV,
        safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV,
        safe_exec.ALLOW_NO_SECCOMP_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def test_seccomp_opt_out_is_off_by_default(monkeypatch):
    monkeypatch.delenv(safe_exec.ALLOW_NO_SECCOMP_ENV, raising=False)
    assert safe_exec.allow_no_seccomp() is False
    assert safe_exec_worker._allow_no_seccomp() is False
    assert safe_exec._sandbox_worker_env()[safe_exec.ALLOW_NO_SECCOMP_ENV] == "0"


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_seccomp_opt_out_reaches_the_worker(monkeypatch, value):
    monkeypatch.setenv(safe_exec.ALLOW_NO_SECCOMP_ENV, value)
    assert safe_exec.allow_no_seccomp() is True
    assert safe_exec_worker._allow_no_seccomp() is True
    assert safe_exec._sandbox_worker_env()[safe_exec.ALLOW_NO_SECCOMP_ENV] == "1"
    # The worker keeps the operator's raw value; it parses it itself after the
    # environment reset, so normalising here would be a second opinion.
    assert safe_exec_worker._worker_environment()[safe_exec_worker._ALLOW_NO_SECCOMP_ENV] == value


def test_the_platform_message_names_the_flag_and_the_alternative():
    message = safe_exec_worker._platform_isolation_failure(
        "network", "seccomp", safe_exec_worker._ALLOW_NO_SECCOMP_ENV
    )
    assert "requires Linux" in message          # what failed
    assert "seccomp" in message                 # why
    assert safe_exec_worker._ALLOW_NO_SECCOMP_ENV in message  # how out
    assert "run the backend on Linux" in message


def test_discovery_still_fails_closed_on_macos(monkeypatch):
    """No flags on a platform with no kernel boundary: refuse, do not degrade."""
    _on_macos(monkeypatch)
    _clear_opt_outs(monkeypatch)
    with pytest.raises(RuntimeError, match="requires Linux"):
        safe_exec_worker._apply_seccomp_capability_policy()
    with pytest.raises(RuntimeError, match="requires Linux"):
        safe_exec_worker._apply_landlock_filesystem_policy(Path("/tmp"))


def test_explicit_consent_lets_the_worker_start_and_says_what_it_lost(monkeypatch, capsys):
    _on_macos(monkeypatch)
    monkeypatch.setenv(safe_exec.ALLOW_NO_SECCOMP_ENV, "1")
    monkeypatch.setenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, "1")

    safe_exec_worker._apply_seccomp_capability_policy()
    safe_exec_worker._apply_landlock_filesystem_policy(Path("/tmp"))

    warning = capsys.readouterr().err
    assert "WARNING" in warning
    assert safe_exec_worker._ALLOW_NO_SECCOMP_ENV in warning
    assert "execve" in warning      # the syscall filter's actual job
    assert safe_exec_worker._ALLOW_NO_LANDLOCK_ENV in warning
    assert "/app/.env" in warning   # the filesystem boundary's actual cost


def test_isolation_status_reports_python_only(monkeypatch):
    """The status must not claim 'seccomp-only' where seccomp cannot exist."""
    _on_macos(monkeypatch)
    _clear_opt_outs(monkeypatch)
    monkeypatch.setenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, "1")

    status = safe_exec.sandbox_isolation_status()
    assert status["seccomp"] is False
    assert status["filesystem_confinement"] is False
    assert status["mode"] == "python-only"


def test_isolation_status_stays_unavailable_without_consent(monkeypatch):
    _on_macos(monkeypatch)
    _clear_opt_outs(monkeypatch)
    assert safe_exec.sandbox_isolation_status()["mode"] == "unavailable"


def test_every_worker_gets_every_opt_out(monkeypatch):
    """Three boundaries, two worker processes: both channels must carry all three.

    A lost opt-out is not a warning here -- it is the worker refusing to start,
    which is how macOS failed three times in a row: discovery got one flag, the
    runtime worker got another, and the third was never passed at all.
    """
    from app.services.strategy_v2 import sandbox as v2_sandbox

    for name in (
        safe_exec.ALLOW_NO_LANDLOCK_ENV,
        safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV,
        safe_exec.ALLOW_NO_SECCOMP_ENV,
    ):
        monkeypatch.setenv(name, "1")

    discovery_env = safe_exec._sandbox_worker_env()
    runtime_env = v2_sandbox._clean_worker_environment()
    for name in (
        safe_exec.ALLOW_NO_LANDLOCK_ENV,
        safe_exec.ALLOW_NO_MEMORY_LIMIT_ENV,
        safe_exec.ALLOW_NO_SECCOMP_ENV,
    ):
        assert discovery_env[name] == "1"
        assert runtime_env[name] == "1"
