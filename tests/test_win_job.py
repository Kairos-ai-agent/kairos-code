"""``kairos.win_job`` must never be the reason a server fails to start.

The job object is a cleanup guarantee, not a dependency: off Windows, or when
the process cannot be adopted, the caller keeps a working child.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from kairos.platform_flags import hidden_kwargs
from kairos.win_job import adopt


def test_a_zero_pid_is_rejected():
    assert adopt(0) is False


def test_adopting_a_negative_pid_is_rejected():
    assert adopt(-1) is False


def test_adopt_returns_a_bool_for_a_real_child():
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        **hidden_kwargs(),
    )
    try:
        result = adopt(process.pid)
        assert isinstance(result, bool)
    finally:
        process.kill()
        process.wait(timeout=10)


def test_adopting_a_dead_pid_does_not_raise():
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        **hidden_kwargs(),
    )
    process.wait(timeout=30)
    try:
        result = adopt(process.pid)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"adopting a dead pid raised: {exc}")
    assert isinstance(result, bool)
