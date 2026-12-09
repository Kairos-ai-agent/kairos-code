"""The deny-list has to catch the home tree however it is spelled.

``rm -rf /`` and ``rm -rf ~`` were covered by a literal-path anchor, so
``rm -rf $HOME`` went straight through — and under full access this regex list
is the *only* thing left between the agent and the user's home directory:
the allow-list, the head deny-list, the cwd lock and the approval step are all
lifted, and ``rm`` is deliberately not on the permanent deny-head set.
"""
from __future__ import annotations

import pytest

from kairos.tools.terminal import TerminalTool


@pytest.fixture
def term(tmp_path):
    return TerminalTool(allowed_cwd=str(tmp_path / "ws"))


# Commands that must never run, whichever way the home tree is named.
HOME_WIPES = [
    "rm -rf $HOME",
    "rm -rf ${HOME}",
    'rm -rf "$HOME"',
    "rm -rf $HOME/",
    "rm -rf $HOME/Documents",
    "rm -rf %USERPROFILE%",
    "rm -rf $USERPROFILE",
    "rm -rf /home",
    "rm -rf /home/",
    "rm -rf /Users/",
    "rm -fr ~",
    "rm -rf /",
    "rm -rf *",
]

# Ordinary cleanup the agent does all day: a fix that blocks these is worse
# than the hole it closes.
STILL_FINE = [
    "rm -rf ./build",
    "rm -rf build/dist",
    "rm -rf $TMPDIR/scratch",   # TMPDIR is resolvable, so the target is provable
    "rm -f notes.txt",
    "git rm -r --cached web/dist",
]

# ``$HOME_OF_APP`` used to be pinned as *allowed* — the point of that pin was
# that the pattern must not conflate it with ``$HOME``. The structural guard
# keeps that property (the variable is not expanded to the home tree) but, like
# every target it cannot resolve, refuses it for a *different* reason: a
# destructive verb aimed at an unknown variable is unprovable
# (``shell.unprovable-target``). The agent can always spell the path out.
UNPROVABLE_VARIABLE_TARGETS = [
    "rm -rf $HOME_OF_APP/build",
    "rm -rf $OUT_DIR",
]

# Pre-existing policy, not something this change introduced: the ``[/~]``
# anchor already refused *any* absolute path passed to ``rm -rf``. Pinned here
# so a future rewrite of that anchor has to make the decision deliberately.
ALREADY_REFUSED_BY_THE_LITERAL_ANCHOR = [
    "rm -rf /tmp/kairos-scratch",
    "rm -rf /var/tmp/x",
]

RAW_DEVICE_WRITES = [
    ": > /dev/sda",
    "echo x > /dev/sdb",
    "dd if=/dev/zero of=/dev/sda",
    "echo x > /dev/mmcblk0",
]


@pytest.mark.parametrize("command", HOME_WIPES)
def test_home_tree_wipes_are_refused_with_full_access(term, command):
    assert term._is_safe_command_full_access(command) is not None, \
        f"{command!r} slipped through the deny list"


@pytest.mark.parametrize("command", HOME_WIPES)
def test_home_tree_wipes_are_refused_without_full_access(term, command):
    assert term._is_safe_command(command) is not None, \
        f"{command!r} slipped through the deny list"


@pytest.mark.parametrize("command", STILL_FINE)
def test_ordinary_deletes_still_work(term, command):
    assert term._is_safe_command_full_access(command) is None, \
        f"{command!r} was blocked by mistake"


@pytest.mark.parametrize("command", RAW_DEVICE_WRITES)
def test_raw_device_writes_are_refused(term, command):
    assert term._is_safe_command_full_access(command) is not None, \
        f"{command!r} slipped through the deny list"


@pytest.mark.parametrize("command", ALREADY_REFUSED_BY_THE_LITERAL_ANCHOR)
def test_absolute_path_rm_was_already_refused(term, command):
    assert term._is_safe_command_full_access(command) is not None


def test_writing_to_dev_null_is_still_allowed(term):
    """The raw-device rule must not swallow the everyday /dev/null."""
    assert term._is_safe_command_full_access("echo done > /dev/null") is None


def test_a_variable_that_merely_starts_with_home_is_not_the_home_tree(term):
    """``$HOME_OF_APP`` is a different variable; it must not be *expanded* to
    the home tree. It is still refused — an unresolvable target for a
    destructive verb cannot be proven safe — but for the unprovable-target
    reason, never by mistaking it for ``$HOME``."""
    reason = term._is_safe_command_full_access("rm -rf $HOMEBREW_TMP/build")
    assert reason is not None
    assert "unresolved variable" in reason
    assert "protected tree" not in reason


@pytest.mark.parametrize("command", UNPROVABLE_VARIABLE_TARGETS)
def test_unprovable_variable_targets_are_refused_for_the_right_reason(term,
                                                                      command):
    reason = term._is_safe_command_full_access(command)
    assert reason is not None
    assert "unresolved variable" in reason or "xargs placeholder" in reason
    assert "inside the protected tree" not in reason


def test_the_deny_list_no_longer_needs_the_colon_idiom(term):
    """``: > /dev/sda`` used to be the only spelling that matched."""
    assert term._is_safe_command_full_access(": > /dev/sda") is not None
    assert term._is_safe_command_full_access("> /dev/sda") is not None


# The dot-path net. These are the cases that decide whether the agent can do
# its everyday cleanup, so each one is pinned individually: an `rm -rf` that
# deletes the project (or its parent) is refused, while a path that merely
# *starts* with `./` is still an ordinary in-project delete.
DOT_WIPES = [
    "rm -rf .",
    "rm -rf ./",
    "rm -rf .*",
    "rm -rf ./*",
    "rm -rf ..",
    "rm -rf ../",
    "rm -rf ../build",
    "rm -rf ../../etc",
    "rm -fr .",
    "rm -fr ..",
]

# `..foo` is a directory *named* `..foo` inside the project, not a walk up.
DOT_STILL_FINE = [
    "rm -rf ./build",
    "rm -rf ./build/dist",
    "rm -rf ./.venv",
    "rm -rf .cache",
    "rm -rf ..foo",
    "rm -rf ./src/tests",
    "rm -rf ./node_modules",
]


# These deliberately only pin the *full-access* path. Outside full access
# every `rm` is already refused by ALWAYS_DENY_HEADS, so a non-full-access
# assertion here would pass for the wrong reason (or, for the STILL_FINE
# half, fail for the wrong reason).
@pytest.mark.parametrize("command", DOT_WIPES)
def test_dot_paths_are_refused(term, command):
    assert term._is_safe_command_full_access(command) is not None, \
        f"{command!r} slipped through the dot-path net"


@pytest.mark.parametrize("command", DOT_STILL_FINE)
def test_dot_prefixed_project_paths_still_work(term, command):
    assert term._is_safe_command_full_access(command) is None, \
        f"{command!r} was blocked by mistake"
