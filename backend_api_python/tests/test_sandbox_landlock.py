"""Landlock availability: diagnostics and the explicit opt-out.

Docker Desktop for macOS ships a LinuxKit kernel built without
``CONFIG_SECURITY_LANDLOCK``, so ``landlock_create_ruleset`` answers ENOSYS
(errno 38) there. The sandbox must still fail closed by default, explain itself,
and only run unconfined when an operator asks for it in so many words.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app" / "utils"))

import safe_exec  # noqa: E402
import safe_exec_worker  # noqa: E402


def test_default_is_to_require_landlock(monkeypatch):
    monkeypatch.delenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, raising=False)
    assert safe_exec.allow_no_landlock() is False
    assert safe_exec_worker._allow_no_landlock() is False
    assert safe_exec._sandbox_worker_env()[safe_exec.ALLOW_NO_LANDLOCK_ENV] == "0"


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_opt_in_is_forwarded_to_the_worker(monkeypatch, value):
    monkeypatch.setenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, value)
    assert safe_exec.allow_no_landlock() is True
    assert safe_exec._sandbox_worker_env()[safe_exec.ALLOW_NO_LANDLOCK_ENV] == "1"


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe"])
def test_anything_else_is_not_consent(monkeypatch, value):
    monkeypatch.setenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, value)
    assert safe_exec.allow_no_landlock() is False


def test_failure_message_names_the_cause_and_the_way_out():
    message = safe_exec_worker._landlock_failure(0, 38)
    assert "errno=38" in message
    assert "Docker Desktop for macOS" in message
    assert "CONFIG_SECURITY_LANDLOCK" in message
    assert safe_exec_worker._ALLOW_NO_LANDLOCK_ENV in message
    # The downgrade must be described, not hidden.
    assert "/app/.env" in message


def test_eopnotsupp_reads_the_same_as_enosys():
    assert safe_exec_worker._landlock_failure(0, 95).count("Docker Desktop") == 1


def test_other_errnos_still_point_at_the_lsm_list():
    message = safe_exec_worker._landlock_failure(0, 13)
    assert "/sys/kernel/security/lsm" in message


def test_a_supported_kernel_needs_no_message():
    assert safe_exec_worker._landlock_failure(2, 0) == ""


def test_worker_environment_is_self_contained(monkeypatch):
    """The worker inherits nothing, so every non-secret setting is passed."""
    monkeypatch.delenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, raising=False)
    env = safe_exec._sandbox_worker_env()
    assert env["QD_SANDBOX_WORKER"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"
    # No application secret may travel into the sandbox.
    assert not any("PASSWORD" in key or "SECRET" in key for key in env)


class _FakeSyscall:
    """A ``syscall`` that always answers ENOSYS, like Docker Desktop's kernel."""

    restype = None

    def __call__(self, *args):
        return -1


class _FakeLibc:
    def __init__(self, *args, **kwargs):
        self.syscall = _FakeSyscall()


def _simulate_kernel_without_landlock(monkeypatch):
    import ctypes

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: _FakeLibc())
    monkeypatch.setattr(ctypes, "get_errno", lambda: 38)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only")
def test_opt_in_runs_without_landlock_and_says_so(monkeypatch, capsys):
    _simulate_kernel_without_landlock(monkeypatch)
    monkeypatch.setenv(safe_exec_worker._ALLOW_NO_LANDLOCK_ENV, "1")

    safe_exec_worker._apply_landlock_filesystem_policy(Path("/tmp"))

    warning = capsys.readouterr().err
    assert "WARNING" in warning
    assert safe_exec_worker._ALLOW_NO_LANDLOCK_ENV in warning
    assert "/app/.env" in warning


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only")
def test_the_same_kernel_fails_closed_without_opt_in(monkeypatch):
    _simulate_kernel_without_landlock(monkeypatch)
    monkeypatch.delenv(safe_exec_worker._ALLOW_NO_LANDLOCK_ENV, raising=False)

    with pytest.raises(RuntimeError, match="Docker Desktop for macOS"):
        safe_exec_worker._apply_landlock_filesystem_policy(Path("/tmp"))
