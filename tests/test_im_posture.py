"""IM posture: an external conversation must not inherit the operator's reach.

Two independent promises, both of them invisible until the day they matter:

* ``fullAccess`` is a *machine* switch ("the person at this keyboard may do
  anything"). A WeChat / WeCom / IM conversation is the one case where the
  person typing is not the person at the keyboard, so the switch must not be
  inherited by it -- see :func:`kairos.access_control.restrict_session`.
* the approval ladder must not fall back to a project's ``full-auto`` while that
  turn runs -- see :func:`kairos.approval_scope.restrict_session`.

The tests below are deliberately written against the *scope*, not against a
route: an entrance that forgets to open it is the bug, and it has to be visible
as a unit failure rather than as a lucky end-to-end pass.
"""
from __future__ import annotations

from typing import Any, Dict

import pytest

from kairos import access_control, approval_scope
from kairos.approval import ApprovalMode
from kairos.im_session import im_session
from kairos.sentinel import Sentinel

# --------------------------------------------------------------------- full access

def test_full_access_is_vetoed_inside_an_im_session(monkeypatch):
    monkeypatch.setenv("KAIROS_FULL_ACCESS", "1")
    assert access_control.is_full_access() is True

    with im_session("weixin"):
        assert access_control.is_full_access() is False
        # The veto is a refusal to consult the sources, not a third source.
        assert access_control.session_veto() == "weixin-session"

    # Restored on exit -- a Web turn right after must keep its own setting.
    assert access_control.is_full_access() is True
    assert access_control.session_veto() is None


def test_full_access_veto_survives_a_nested_scope(monkeypatch):
    monkeypatch.setenv("KAIROS_FULL_ACCESS", "true")
    with access_control.restrict_session("im"):
        with access_control.restrict_session("wecom"):
            # The outer reason wins: an inner entrance cannot widen the scope.
            assert access_control.session_veto() == "im"
            assert access_control.is_full_access() is False
        assert access_control.is_full_access() is False
    assert access_control.is_full_access() is True


def test_full_access_veto_does_not_leak_to_a_sibling_task(monkeypatch):
    """The veto is a contextvar, so a concurrent turn on another entrance keeps it."""
    import asyncio

    monkeypatch.setenv("KAIROS_FULL_ACCESS", "1")
    seen: Dict[str, bool] = {}

    async def main() -> None:
        async def web_turn() -> None:
            await asyncio.sleep(0)
            seen["web"] = access_control.is_full_access()

        task = asyncio.create_task(web_turn())
        with im_session("im"):
            await asyncio.sleep(0)
            seen["im"] = access_control.is_full_access()
        await task

    asyncio.run(main())
    assert seen["im"] is False
    assert seen["web"] is True


# ----------------------------------------------------------------- approval ladder

def _gate(mode: str = "full-auto") -> Sentinel:
    return Sentinel(mode=ApprovalMode.parse(mode), enabled=True)


def test_the_session_ceiling_tightens_a_full_auto_project(monkeypatch):
    # An operator who asks for the strict ladder gets it back, and it still
    # only ever tightens.
    monkeypatch.setenv("KAIROS_IM_APPROVAL_MODE", "suggest")
    gate = _gate("full-auto")
    gate.set_project_mode("web", "full-auto")
    gate.set_project_mode("im", "suggest")

    assert gate.project_mode("web") is ApprovalMode.FULL_AUTO
    assert gate.project_mode("im") is ApprovalMode.SUGGEST

    with approval_scope.restrict_session("im"):
        # Even if the gate is asked about the Web project (or no project at
        # all), this turn cannot run looser than the ceiling.
        assert gate.project_mode("web") is ApprovalMode.SUGGEST
        assert gate.project_mode("") is ApprovalMode.SUGGEST

    assert gate.project_mode("web") is ApprovalMode.FULL_AUTO


def test_the_default_im_ceiling_asks(monkeypatch):
    """The shipped default is ``suggest``: IM channels have real external users.

    The old full-auto premise ("hard rules still protect") was false once the
    skeleton lanes were audited; since 2026-11-19 the ladder defaults to
    asking. ``KAIROS_IM_APPROVAL_MODE=full-auto`` restores the old posture for
    operators who accept that trade-off.
    """
    monkeypatch.delenv("KAIROS_IM_APPROVAL_MODE", raising=False)
    monkeypatch.delenv("KAIROS_APPROVAL_MODE", raising=False)
    assert approval_scope.im_mode() is ApprovalMode.SUGGEST

    gate = _gate("suggest")
    with approval_scope.restrict_session("im"):
        assert gate.project_mode("") is ApprovalMode.SUGGEST


@pytest.mark.parametrize("raw,expected", [
    ("suggest", ApprovalMode.SUGGEST),
    ("edit", ApprovalMode.EDIT),
    ("full-auto", ApprovalMode.FULL_AUTO),
    ("", ApprovalMode.SUGGEST),  # empty falls back to the shipped default
    ("nonsense", ApprovalMode.SUGGEST),  # a typo tightens, never loosens
])
def test_the_im_ladder_is_env_configurable(monkeypatch, raw, expected):
    monkeypatch.setenv("KAIROS_IM_APPROVAL_MODE", raw)
    assert approval_scope.im_mode() is expected


def test_a_stricter_project_is_not_loosened_by_the_ceiling(monkeypatch):
    """The ceiling can only tighten: ``suggest`` under a ``suggest`` ceiling stays."""
    monkeypatch.setenv("KAIROS_IM_APPROVAL_MODE", "suggest")
    gate = _gate("suggest")
    gate.set_project_mode("p", "suggest")
    with approval_scope.restrict_session("im"):
        assert gate.project_mode("p") is ApprovalMode.SUGGEST


def test_per_project_modes_do_not_interfere():
    gate = _gate("full-auto")
    gate.set_project_mode("a", "suggest")
    assert gate.project_mode("a") is ApprovalMode.SUGGEST
    assert gate.project_mode("b") is ApprovalMode.FULL_AUTO
    gate.forget_project_mode("a")
    assert gate.project_mode("a") is ApprovalMode.FULL_AUTO


# ------------------------------------------------------------- marking a project

class _Project:
    def __init__(self, pid: str, metadata: Dict[str, Any] | None = None) -> None:
        self.id = pid
        self.metadata = {} if metadata is None else metadata


def test_marking_an_im_project_fills_in_the_configured_default(monkeypatch):
    from kairos.sentinel import get_sentinel

    monkeypatch.delenv("KAIROS_IM_APPROVAL_MODE", raising=False)
    project = _Project("im-1")
    assert approval_scope.mark_im_project(project, source="wecom") == "suggest"
    assert project.metadata["approval_mode"] == "suggest"
    assert get_sentinel().project_mode("im-1") is ApprovalMode.SUGGEST
    get_sentinel().forget_project_mode("im-1")


def test_marking_honours_the_strict_opt_in(monkeypatch):
    from kairos.sentinel import get_sentinel

    monkeypatch.setenv("KAIROS_IM_APPROVAL_MODE", "suggest")
    project = _Project("im-strict")
    assert approval_scope.mark_im_project(project, source="weixin") == "suggest"
    assert project.metadata["approval_mode"] == "suggest"
    assert get_sentinel().project_mode("im-strict") is ApprovalMode.SUGGEST
    get_sentinel().forget_project_mode("im-strict")


def test_an_explicit_mode_is_never_overwritten():
    project = _Project("im-2", {"approval_mode": "full-auto"})
    assert approval_scope.mark_im_project(project, source="wecom") == "full-auto"
    assert project.metadata["approval_mode"] == "full-auto"


def test_marking_tolerates_an_object_without_metadata():
    """Test doubles and trimmed installs have nowhere to record it -- not an error."""
    class _Bare:
        id = "bare-1"

    assert approval_scope.mark_im_project(_Bare(), source="im") == ""


def test_marking_is_idempotent(monkeypatch):
    monkeypatch.delenv("KAIROS_IM_APPROVAL_MODE", raising=False)
    project = _Project("im-3")
    expected = approval_scope.im_mode().value
    for _ in range(3):
        assert approval_scope.mark_im_project(project) == expected
    assert project.metadata["approval_mode"] == expected


@pytest.mark.parametrize("mode", ["suggest", "edit", "full-auto"])
def test_the_ceiling_matches_the_three_modes(monkeypatch, mode):
    """Whatever rung the env asks for is the rung the turn runs at."""
    monkeypatch.setenv("KAIROS_IM_APPROVAL_MODE", mode)
    expected = ApprovalMode.parse(mode)
    # The gate itself sits on the loosest rung, so only the ceiling can pin it.
    gate = _gate("full-auto")
    with approval_scope.restrict_session("im"):
        assert gate.project_mode("") is expected
    assert gate.project_mode("") is ApprovalMode.FULL_AUTO
