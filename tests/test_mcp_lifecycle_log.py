"""The lifecycle log must not grow without bound.

It used to append one line per request (two polled interfaces, every 2 s) and
reached 17.9 MB in a day, burying the mount events it exists to record.
"""
from __future__ import annotations

from pathlib import Path

import kairos.mcp_client as mcp


def _point_log_at(tmp_path: Path, monkeypatch, ceiling: int) -> Path:
    log_path = tmp_path / "mcp-lifecycle.log"
    monkeypatch.setattr(mcp, "_lifecycle_log_path", lambda: log_path)
    monkeypatch.setattr(mcp, "LIFECYCLE_LOG_MAX_BYTES", ceiling)
    return log_path


def test_a_small_log_is_not_rotated(tmp_path, monkeypatch):
    log_path = _point_log_at(tmp_path, monkeypatch, ceiling=64 * 1024)
    mcp.lifecycle_log("mount.first", project="p1", registry="reg-1")

    assert log_path.exists()
    assert not (tmp_path / "mcp-lifecycle.log.1").exists()


def test_the_log_rotates_once_it_passes_the_ceiling(tmp_path, monkeypatch):
    log_path = _point_log_at(tmp_path, monkeypatch, ceiling=1024)

    for index in range(200):
        mcp.lifecycle_log("hotpath.mount_check", project="p1", n=index)

    assert (tmp_path / "mcp-lifecycle.log.1").exists(), "previous generation kept"
    # The live file restarts after a rotation, so it never exceeds the ceiling
    # by more than the single line written right after the boundary.
    assert log_path.stat().st_size <= 1024 + 512


def test_rotation_keeps_exactly_one_generation(tmp_path, monkeypatch):
    _point_log_at(tmp_path, monkeypatch, ceiling=512)

    for index in range(400):
        mcp.lifecycle_log("hotpath.mount_check", project="p1", n=index)

    generations = sorted(p.name for p in tmp_path.glob("mcp-lifecycle.log*"))
    assert generations == ["mcp-lifecycle.log", "mcp-lifecycle.log.1"]


def test_a_write_still_lands_when_rotation_cannot_run(tmp_path, monkeypatch):
    log_path = tmp_path / "mcp-lifecycle.log"
    monkeypatch.setattr(mcp, "_lifecycle_log_path", lambda: log_path)
    monkeypatch.setattr(mcp, "LIFECYCLE_LOG_MAX_BYTES", 1)

    def _boom(path: Path) -> None:
        raise OSError("locked by another handle")

    monkeypatch.setattr(mcp, "_rotate_lifecycle_log", _boom)
    mcp.lifecycle_log("mount.request", project="p1")

    assert log_path.exists(), "a rotation failure must not swallow the write"
    assert "mount.request" in log_path.read_text(encoding="utf-8")
