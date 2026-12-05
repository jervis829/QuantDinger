"""Landlock availability: diagnostics and the explicit opt-out.

Docker Desktop for macOS ships a LinuxKit kernel built without
``CONFIG_SECURITY_LANDLOCK``, so ``landlock_create_ruleset`` answers ENOSYS
(errno 38) there. The sandbox must still fail closed by default, explain itself,
and only run unconfined when an operator asks for it in so many words.
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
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


def _startup(caplog):
    import logging

    from app.startup import _log_sandbox_isolation

    caplog.set_level(logging.INFO, logger="app.startup")
    _log_sandbox_isolation()
    return [(r.levelname, r.getMessage()) for r in caplog.records]


def _patch_probe(monkeypatch, abi):
    """Patch the probe where the app imports it.

    The worker tests below load ``safe_exec`` as a top-level module; the
    application imports it as ``app.utils.safe_exec``, which is a separate
    module object.
    """
    import app.utils.safe_exec as app_safe_exec

    monkeypatch.setattr(app_safe_exec, "landlock_abi", lambda: abi)


def test_status_reports_a_confined_sandbox_when_the_kernel_has_landlock(monkeypatch):
    monkeypatch.delenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, raising=False)
    monkeypatch.setattr(safe_exec, "landlock_abi", lambda: 4)
    status = safe_exec.sandbox_isolation_status()
    assert status["mode"] == "landlock+seccomp"
    assert status["filesystem_confinement"] is True
    assert status["landlock_abi"] == 4


def test_status_reports_the_downgrade_only_when_it_was_asked_for(monkeypatch):
    monkeypatch.setattr(safe_exec, "landlock_abi", lambda: None)
    monkeypatch.delenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, raising=False)
    assert safe_exec.sandbox_isolation_status()["mode"] == "unavailable"
    monkeypatch.setenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, "1")
    status = safe_exec.sandbox_isolation_status()
    assert status["mode"] == "seccomp-only"
    assert status["filesystem_confinement"] is False


def test_status_never_raises_even_if_the_probe_breaks(monkeypatch):
    import ctypes

    def boom(*_args, **_kwargs):
        raise OSError("no libc here")

    monkeypatch.setattr(ctypes, "CDLL", boom)
    monkeypatch.setattr(sys, "platform", "linux")
    assert safe_exec.landlock_abi() is None


def test_startup_names_the_active_mode(monkeypatch, caplog):
    monkeypatch.delenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, raising=False)
    _patch_probe(monkeypatch, 2)
    records = _startup(caplog)
    assert len(records) == 1
    assert records[0][0] == "INFO"
    assert "landlock ABI=2" in records[0][1]


def test_startup_warns_loudly_about_the_downgrade(monkeypatch, caplog):
    monkeypatch.setenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, "1")
    _patch_probe(monkeypatch, None)
    records = _startup(caplog)
    assert [level for level, _ in records] == ["WARNING"]
    message = records[0][1]
    assert "seccomp only" in message
    assert "/app/.env" in message
    assert safe_exec.ALLOW_NO_LANDLOCK_ENV in message


def test_startup_reports_an_unusable_sandbox_as_an_error(monkeypatch, caplog):
    monkeypatch.delenv(safe_exec.ALLOW_NO_LANDLOCK_ENV, raising=False)
    _patch_probe(monkeypatch, None)
    records = _startup(caplog)
    assert [level for level, _ in records] == ["ERROR"]
    assert "Docker Desktop for macOS" in records[0][1]


# ---------------------------------------------------------------------------
# The worker replaces its own environment before applying Landlock. The opt-out
# has to survive that reset, or setting it in .env has no effect at all.
# ---------------------------------------------------------------------------


@contextmanager
def _pristine_environ():
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only")
def test_worker_keeps_the_opt_out_across_its_environment_reset():
    with _pristine_environ():
        os.environ[safe_exec_worker._ALLOW_NO_LANDLOCK_ENV] = "1"
        safe_exec_worker._reset_worker_environment()
        assert safe_exec_worker._allow_no_landlock() is True


def test_worker_reset_still_drops_every_other_variable():
    with _pristine_environ():
        os.environ["DATABASE_URL"] = "postgresql://user:secret@postgres/db"
        os.environ["SAFE_EXEC_ALLOW_NO_LANDLOCK"] = "1"
        safe_exec_worker._reset_worker_environment()
        assert "DATABASE_URL" not in os.environ
        assert os.environ["QD_SANDBOX_WORKER"] == "1"


def test_worker_reset_does_not_invent_consent():
    with _pristine_environ():
        os.environ.pop("SAFE_EXEC_ALLOW_NO_LANDLOCK", None)
        safe_exec_worker._reset_worker_environment()
        assert safe_exec_worker._allow_no_landlock() is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only")
def test_worker_actually_runs_unconfined_after_the_reset(monkeypatch, capsys):
    """Regression: the wipe used to drop the opt-out before Landlock ran."""
    import app.utils.strategy_runtime_worker  # noqa: F401  (import path sanity)
    import strategy_runtime_worker

    _simulate_kernel_without_landlock(monkeypatch)
    with _pristine_environ():
        os.environ[safe_exec_worker._ALLOW_NO_LANDLOCK_ENV] = "1"
        safe_exec_worker._reset_worker_environment()
        safe_exec_worker._apply_landlock_filesystem_policy(Path("/tmp"))
    assert "WARNING" in capsys.readouterr().err


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only")
def test_runtime_worker_keeps_the_opt_out_across_its_environment_reset(monkeypatch):
    import strategy_runtime_worker

    _simulate_kernel_without_landlock(monkeypatch)
    with _pristine_environ():
        os.environ[strategy_runtime_worker._ALLOW_NO_LANDLOCK_ENV] = "1"
        strategy_runtime_worker._reset_worker_environment()
        assert os.environ[strategy_runtime_worker._ALLOW_NO_LANDLOCK_ENV] == "1"
        # The strategy runtime worker applies isolation after the reset too.
        from app.utils import safe_exec_worker as worker

        assert worker._allow_no_landlock() is True


def test_strategy_v2_launcher_forwards_the_opt_out(monkeypatch):
    from app.services.strategy_v2 import sandbox

    with _pristine_environ():
        os.environ["SAFE_EXEC_ALLOW_NO_LANDLOCK"] = "1"
        assert sandbox._clean_worker_environment()["SAFE_EXEC_ALLOW_NO_LANDLOCK"] == "1"
        os.environ.pop("SAFE_EXEC_ALLOW_NO_LANDLOCK", None)
        assert sandbox._clean_worker_environment()["SAFE_EXEC_ALLOW_NO_LANDLOCK"] == "0"


def test_every_worker_launcher_uses_the_shared_environment_builder():
    """No fourth hand-written copy may skip the opt-out again."""
    from app.services.strategy_v2 import sandbox
    from pathlib import Path as _Path

    for source, needle in [
        (_Path(safe_exec_worker.__file__), "_reset_worker_environment()"),
        (_Path(sandbox.__file__), "ALLOW_NO_LANDLOCK_ENV"),
    ]:
        assert needle in source.read_text()
