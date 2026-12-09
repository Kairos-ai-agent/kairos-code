"""Tests for the consolidated process-wide singleton registry in ``api.app``.

The second-round review asked for the nine scattered module globals to be
collapsed into a single resettable registry with lazy accessors. These tests
prove the accessors round-trip and that ``reset_singletons`` clears exactly
the registered names (and nothing else).
"""

import api.app as app


def test_singleton_names_are_real_module_globals():
    # Every name the registry tracks must actually exist as a module global,
    # otherwise a reset could silently no-op on a typo'd name.
    for name in app._SINGLETON_NAMES:
        assert name in app.__dict__, f"{name} is not a real module global"


def test_singleton_accessors_round_trip():
    # Save so we don't disturb a server that may be live in this process.
    saved = {n: app.get_singleton(n) for n in app._SINGLETON_NAMES}
    try:
        sentinel = object()
        app.set_singleton("_browser_manager", sentinel)
        assert app.get_singleton("_browser_manager") is sentinel

        # reset must wipe every registered singleton back to None.
        app.reset_singletons()
        for name in app._SINGLETON_NAMES:
            assert app.get_singleton(name) is None
    finally:
        for name, value in saved.items():
            app.set_singleton(name, value)


def test_reset_does_not_touch_unrelated_globals():
    # A reset must only clear the registered singletons, never unrelated
    # module state (e.g. the FastAPI app object or the logger).
    assert app.app is not None
    assert app.log is not None
    app.reset_singletons()
    assert app.app is not None
    assert app.log is not None
