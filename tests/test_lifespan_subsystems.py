"""The lifespan must actually bring its subsystems up.

Three of them were no-ops in the real process for a long time, and nothing
caught it:

* ``api/app.py`` called ``_orch()`` in its startup blocks while the module
  neither defined nor imported that name. The ``NameError`` was swallowed by
  the surrounding ``except``, so ``approvals.set_channel(...)``, the
  long-running registry and the daemon supervisor never came up;
* they sat *inside* the browser-manager ``try``, so a browser that failed to
  start took them down with it.

With no approval channel the gate's ASK verdict has nobody to ask and falls
through to allowing the action (``kairos/sentinel.py``), so this is not
cosmetic: the feature the UI (and the WeChat bridge) answers questions through
was never installed.

These tests assert the observable outcome — the singletons the rest of the app
looks up — rather than the log lines, and they deliberately make the browser
manager fail, because none of the three may depend on it.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api.app import app
from kairos import approvals
from kairos.daemon import get_supervisor
from kairos.long_running import get_registry


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    """Make the browser manager fail at startup.

    It is the reason these blocks were unreachable in the first place, so the
    test is only meaningful when it cannot come up.
    """
    from kairos.browser import BrowserManager

    async def _boom(self, *a, **kw):  # noqa: ANN002, ANN003
        raise RuntimeError("no browser in this environment (test)")

    monkeypatch.setattr(BrowserManager, "start", _boom, raising=True)


def test_the_lifespan_installs_the_approval_channel():
    # Start from "nothing installed" so a stale channel from another test can
    # not make this pass.
    approvals.set_channel(None)
    with TestClient(app):
        channel = approvals.get_channel()
        assert channel is not None, (
            "no approval channel after startup — the gate's ASK verdict would "
            "fall through to allowing the action (see api/app.py:_orch)"
        )
        # The channel the gate asks through must be reachable by the routes
        # that answer questions (the UI polls it; the WeChat bridge pushes it).
        assert channel is approvals.get_channel()
    # The client's shutdown must not leave a channel pointing at a dead bus.
    approvals.set_channel(None)


def test_the_lifespan_primes_the_long_running_registry_and_daemon():
    with TestClient(app):
        assert get_registry() is not None, (
            "the long-running registry was never primed — subagent / goal / "
            "autonomous events have nowhere to go"
        )
        assert get_supervisor() is not None, (
            "the daemon supervisor never started — no daemon.heartbeat, no "
            "/api/daemon/attach"
        )


def test_app_has_the_orchestrator_shim_it_calls():
    """The precise regression: the startup blocks call ``_orch()``.

    It must exist on the module and resolve the live orchestrator (a lookup on
    ``api.deps`` so monkeypatching keeps working, same as
    ``api/routes/projects.py:_orch``).
    """
    import api.app as app_module
    from api import deps

    assert callable(getattr(app_module, "_orch", None)), (
        "api/app.py calls _orch() but does not define it — startup swallows "
        "the NameError and the subsystems above silently stay down"
    )
    assert app_module._orch() is deps.orchestrator


# ---------------------------------------------------------------------------
# Per-subsystem failure injection: one lifespan block failing must be
# recorded by name in get_startup_failures() while the others still
# come up. Singletons are reset before/after every test below, and
# assertions read the module globals directly (long_running._REGISTRY
# etc.) — get_registry() / get_worker() lazily CREATE one and would
# mask a real failure.
# ---------------------------------------------------------------------------


def _raise_boom(*args, **kwargs):  # noqa: ANN002, ANN003
    raise RuntimeError("boom (test)")


@pytest.fixture()
def _clean_subsystems():
    import api.app as app_module
    from kairos import approvals, autonomous_worker, daemon, long_running

    def _reset():
        approvals.set_channel(None)
        long_running.set_registry(None)
        autonomous_worker.set_worker(None)
        daemon.set_supervisor(None)
        app_module.reset_singletons()

    _reset()
    yield
    _reset()


def _failure_names():
    import api.app as app_module

    return {f["subsystem"] for f in app_module.get_startup_failures()}


def _skip_names():
    import api.app as app_module

    return {s["subsystem"] for s in app_module.get_startup_skips()}


def test_approvals_failure_is_recorded_and_others_still_start(
        monkeypatch, _clean_subsystems):
    """With no channel the gate's ASK verdict falls through to allow:
    a channel that fails to build must be a named failure, and must
    not take the registry / worker / daemon down."""
    from kairos import approvals, autonomous_worker, daemon, long_running

    monkeypatch.setattr("kairos.approvals.ApprovalChannel", _raise_boom)
    with TestClient(app):
        assert "approvals" in _failure_names()
        assert approvals.get_channel() is None
        assert long_running._REGISTRY is not None
        assert autonomous_worker._WORKER is not None
        assert daemon._SUPERVISOR is not None
        assert "long_running_registry" not in _failure_names()
        assert "autonomous_worker" not in _failure_names()
        assert "daemon_supervisor" not in _failure_names()


def test_registry_failure_cascades_only_to_its_dependents(
        monkeypatch, _clean_subsystems):
    """The worker and the daemon both need the registry, so when it
    fails they cannot start either — but that cascade must stop there:
    the approval channel (which does not depend on the registry) must
    still come up."""
    from kairos import approvals, autonomous_worker, daemon, long_running

    monkeypatch.setattr("kairos.long_running.LongRunningRegistry",
                        _raise_boom)
    with TestClient(app):
        names = _failure_names()
        assert {"long_running_registry", "autonomous_worker",
                "daemon_supervisor"} <= names
        assert "approvals" not in names
        assert approvals.get_channel() is not None
        assert long_running._REGISTRY is None
        assert autonomous_worker._WORKER is None
        assert daemon._SUPERVISOR is None


def test_autonomous_worker_failure_is_isolated(
        monkeypatch, _clean_subsystems):
    from kairos import approvals, autonomous_worker, daemon, long_running

    monkeypatch.setattr("kairos.autonomous_worker.AutonomousWorker",
                        _raise_boom)
    with TestClient(app):
        assert "autonomous_worker" in _failure_names()
        assert "daemon_supervisor" not in _failure_names()
        assert "long_running_registry" not in _failure_names()
        assert autonomous_worker._WORKER is None
        assert daemon._SUPERVISOR is not None
        assert long_running._REGISTRY is not None
        assert approvals.get_channel() is not None


def test_daemon_supervisor_failure_is_isolated(
        monkeypatch, _clean_subsystems):
    from kairos import approvals, autonomous_worker, daemon, long_running

    monkeypatch.setattr("kairos.daemon.DaemonSupervisor", _raise_boom)
    with TestClient(app):
        assert "daemon_supervisor" in _failure_names()
        assert "autonomous_worker" not in _failure_names()
        assert "long_running_registry" not in _failure_names()
        assert daemon._SUPERVISOR is None
        assert autonomous_worker._WORKER is not None
        assert long_running._REGISTRY is not None
        assert approvals.get_channel() is not None


@pytest.mark.parametrize("patch_target,failure", [
    ("api.app.FeishuBindingStore", "feishu"),
    ("api.app.WeComBindingStore", "wecom"),
    ("api.app.IMAccountStore", "im_store"),
    ("api.app.WeixinAccountStore", "weixin_ilink"),
    ("kairos.chat_tasks.get_service", "chat_tasks"),
])
def test_store_subsystem_failure_is_isolated(
        monkeypatch, _clean_subsystems, patch_target, failure):
    """Each store-backed subsystem fails under its own name and takes
    nothing else down. ``chat_tasks`` is not in _STARTUP_SUBSYSTEMS,
    so its failure is only visible via the except-block record."""
    from kairos import approvals, daemon, long_running

    monkeypatch.setattr(patch_target, _raise_boom)
    with TestClient(app):
        assert failure in _failure_names()
        assert approvals.get_channel() is not None
        assert long_running._REGISTRY is not None
        assert daemon._SUPERVISOR is not None


def test_browser_missing_is_a_skip_not_a_failure(
        monkeypatch, _clean_subsystems):
    """Playwright is the optional ``browser`` extra: a manager that
    cannot start because it is not installed is a legitimate skip,
    not a failure."""
    import api.app as app_module

    monkeypatch.setattr(app_module, "_browser_is_optional",
                        lambda: "playwright is not installed (test)")
    with TestClient(app):
        assert "browser_manager" in _skip_names()
        assert "browser_manager" not in _failure_names()


def test_browser_failure_is_a_failure_when_playwright_present(
        monkeypatch, _clean_subsystems):
    """Mirror image: when playwright IS installed, a manager that
    still did not start is a real failure."""
    import api.app as app_module

    monkeypatch.setattr(app_module, "_browser_is_optional",
                        lambda: None)
    with TestClient(app):
        assert "browser_manager" in _failure_names()
        assert "browser_manager" not in _skip_names()


def test_verify_startup_subsystems_returns_the_failure_list(
        monkeypatch, _clean_subsystems):
    """_verify_startup_subsystems() returns the failure list and
    records nothing twice."""
    import api.app as app_module

    monkeypatch.setattr("kairos.approvals.ApprovalChannel", _raise_boom)
    with TestClient(app):
        failures = app_module.get_startup_failures()
        returned = app_module._verify_startup_subsystems()
        assert returned == failures
        names = [f["subsystem"] for f in returned]
        assert names.count("approvals") == 1
        entry = next(f for f in returned if f["subsystem"] == "approvals")
        assert set(entry) >= {"subsystem", "phase", "error"}
        assert entry["phase"] == "startup"
