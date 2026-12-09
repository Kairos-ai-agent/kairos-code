"""Tie MCP child processes to this process's lifetime (Windows only).

Each bundled MCP server is spawned as ``kairos-code.exe --mcp-serve <name>``,
and in a PyInstaller *onefile* build that is two OS processes: the bootloader
stub unpacks the runtime into ``%TEMP%\\_MEIxxxxxx`` and execs the real worker.
When the app is killed hard (or crashes), those children can survive as
orphans, and the unpack directories are never removed — an instance of this
app left 76 stale ``_MEI*`` directories (2.88 GB) behind.

A Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` fixes that at the
source: the job holds a handle for as long as this process lives, and Windows
terminates every process in the job when the last handle closes. A child
spawned by a job member joins the same job by default, so the bootloader *and*
its worker are covered by one assignment.

Every function degrades to a no-op off Windows and when the call fails (for
example when this process already belongs to a job that forbids nesting). A
missing job only loses the cleanup guarantee, never the server.
"""

from __future__ import annotations

import ctypes
import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: ``JOBOBJECT_BASIC_LIMIT_INFORMATION.LimitFlags`` bit that kills the job's
#: processes when its last handle closes.
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x0000_2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001

_job_handle: Optional[int] = None
_job_failed = False


class _JobBasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    """Load kernel32 with the declarations 64-bit handles require.

    Without ``restype = HANDLE`` ctypes assumes ``c_int`` and truncates a
    pointer to 32 bits, which turns every later call into an invalid-handle
    error that looks like "job objects are unsupported".
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel32


def _ensure_job() -> Optional[int]:
    """Create the process-wide job on first use; ``None`` when unavailable."""
    global _job_handle, _job_failed
    if _job_handle is not None:
        return _job_handle
    if _job_failed or os.name != "nt":
        return None
    try:
        kernel32 = _kernel32()
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        limits = _JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits), ctypes.sizeof(limits))
        if not ok:
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise OSError(error, "SetInformationJobObject failed")
        _job_handle = handle
        logger.debug("win_job: kill-on-close job created")
        return _job_handle
    except Exception as exc:  # noqa: BLE001
        # One attempt per process: retrying every spawn would just repeat a
        # failure that cannot succeed, and the servers still work without it.
        _job_failed = True
        logger.warning("win_job: job object unavailable (%s); MCP children "
                       "will not be cleaned up if this process is killed", exc)
        return None


def adopt(pid: int) -> bool:
    """Put ``pid`` (and its future children) into the kill-on-close job.

    Returns ``True`` when the process is now in the job. Any failure returns
    ``False`` and leaves the child exactly as it was: cleanup is a bonus, not
    a precondition for serving tools.
    """
    if not pid:
        return False
    job = _ensure_job()
    if job is None:
        return False
    return _adopt_into_job(pid, job)


def _adopt_into_job(pid: int, job: int) -> bool:
    try:
        kernel32 = _kernel32()
        access = _PROCESS_SET_QUOTA | _PROCESS_TERMINATE
        process = kernel32.OpenProcess(access, False, int(pid))
        if not process:
            logger.debug("win_job: OpenProcess(%s) failed: %s", pid,
                         ctypes.get_last_error())
            return False
        try:
            if not kernel32.AssignProcessToJobObject(job, process):
                logger.debug("win_job: AssignProcessToJobObject(%s) failed: %s",
                             pid, ctypes.get_last_error())
                return False
            return True
        finally:
            kernel32.CloseHandle(process)
    except Exception as exc:  # noqa: BLE001
        logger.debug("win_job: adopting %s raised: %s", pid, exc)
        return False
