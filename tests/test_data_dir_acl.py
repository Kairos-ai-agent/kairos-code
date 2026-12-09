"""Tests for kairos/data_dir_acl.py.

The properties worth pinning are the *safety* ones, not the icacls spelling:

* grant must precede ``/inheritance:r`` -- stripping inheritance first would
  leave a normal user directory with no ACE at all and lock the app out of
  its own database;
* a failed grant must therefore leave inheritance alone;
* "success" means the ACL was re-read and no broad principal is left, because
  exit code 0 from icacls does not prove the result is tight.
"""

from __future__ import annotations

import pytest

from kairos import data_dir_acl as dda

# An ACL that is fine: only the account itself (shown as a SID by icacls) and
# an administrators group.
TIGHT = (
    "data BUILTIN\\Administrators:(I)(F)\n"
    "     S-1-5-21-1-2-3-1001:(OI)(CI)(F)\n"
)

# The default inherited ACL this module exists to remove.
BROAD = (
    "data NT AUTHORITY\\SYSTEM:(I)(OI)(CI)(F)\n"
    "     Everyone:(I)(OI)(CI)(F)\n"
)


class FakeIcacls:
    """Replays a two-state ACL: `before` until inheritance is stripped.

    `failures` maps a substring of the argument list to an exit code, so a
    test can make one specific verb fail.
    """

    def __init__(self, *, before: str = BROAD, after: str = TIGHT,
                 failures: dict | None = None):
        self.calls: list[list[str]] = []
        self.before = before
        self.after = after
        self.failures = failures or {}
        self.stripped = False

    def __call__(self, args, timeout=None):
        self.calls.append(list(args))
        if len(args) == 1:  # `icacls <path>` -- read only
            return 0, (self.after if self.stripped else self.before)
        joined = " ".join(args)
        for needle, code in self.failures.items():
            if needle in joined:
                return code, ""
        if "/inheritance:r" in joined:
            self.stripped = True
        return 0, ""

    @property
    def mutations(self) -> list[list[str]]:
        """Calls that change state (an icacls verb after the target path).

        Only arguments *after* the first can be verbs: on POSIX the target
        itself is an absolute path and starts with ``/``, which used to be
        counted as a ``/verb`` and made every read look like a mutation.
        """
        return [c for c in self.calls
                if any(a.startswith("/") for a in c[1:])]


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """A Windows-shaped env: is_windows True, one local user, fake icacls."""
    monkeypatch.setattr(dda, "is_windows", lambda: True)
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.delenv("USERDOMAIN", raising=False)
    return tmp_path


def test_non_windows_touches_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(dda, "is_windows", lambda: False)
    fake = FakeIcacls()
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(tmp_path) is True
    assert dda.acl_is_restricted(tmp_path) is True
    assert fake.calls == []


def test_an_already_tight_acl_is_left_untouched(windows, monkeypatch):
    """Startup calls this on every launch, so it must be idempotent."""
    fake = FakeIcacls(before=TIGHT)
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True
    assert fake.mutations == [], fake.mutations


def test_a_deliberate_group_grant_is_preserved(windows, monkeypatch):
    """An ACE another tool added on purpose is not "broad" and must survive.

    Observed on the packaged app's data dir: a sandbox group holds (RX) so
    sandboxed processes can read it. Rewriting that ACL on every start would
    break the sandbox silently.
    """
    custom = (
        "data BUILTIN\\Administrators:(I)(F)\n"
        "     NT AUTHORITY\\SYSTEM:(I)(F)\n"
        "     CORP\\alice:(I)(F)\n"
        "     CORP\\CodexSandboxUsers:(I)(OI)(CI)(RX)\n"
    )
    fake = FakeIcacls(before=custom)
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True
    assert fake.mutations == [], fake.mutations


def test_grant_is_applied_before_inheritance_is_stripped(windows, monkeypatch):
    fake = FakeIcacls()
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True

    muts = fake.mutations
    assert "/grant:r" in muts[0], muts
    assert "alice:(OI)(CI)F" in muts[0], muts
    verbs = [a for c in muts for a in c if a.startswith("/")]
    assert verbs.index("/inheritance:r") > verbs.index("/grant:r"), verbs


def test_system_and_administrators_keep_access(windows, monkeypatch):
    """Windows grants both on profile dirs; stripping them breaks backup and
    indexing without protecting anything (an admin can take ownership)."""
    fake = FakeIcacls()
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True

    granted = " ".join(" ".join(c) for c in fake.mutations)
    assert "*S-1-5-18:(OI)(CI)F" in granted      # SYSTEM
    assert "*S-1-5-32-544:(OI)(CI)F" in granted  # Administrators
    verbs = [a for c in fake.mutations for a in c if a.startswith("/")]
    assert verbs.index("/inheritance:r") > verbs.index("/grant:r")


def test_a_failed_grant_never_strips_inheritance(windows, monkeypatch):
    """Otherwise the directory would end with no ACE and lock the app out."""
    fake = FakeIcacls(failures={"/grant:r": 5})
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is False
    assert not any("/inheritance:r" in c for c in fake.calls), fake.calls


def test_domain_principal_is_tried_before_the_bare_name(windows, monkeypatch):
    monkeypatch.setenv("USERDOMAIN", "CORP")
    fake = FakeIcacls(failures={"CORP\\alice": 5})
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True

    grants = [c for c in fake.mutations
              if "/grant:r" in c and "alice" in " ".join(c)]
    assert len(grants) == 2, grants
    assert "CORP\\alice:(OI)(CI)F" in grants[0]
    assert "alice:(OI)(CI)F" in grants[1]


def test_a_broad_explicit_ace_is_dropped_and_the_verdict_is_false(
        windows, monkeypatch):
    """Inheritance removal cannot clear an *explicit* Everyone ACE."""
    fake = FakeIcacls(before=BROAD, after=BROAD)
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is False
    drops = [c for c in fake.calls if "/remove:g" in c]
    assert drops, fake.calls
    assert any("Everyone" in c for c in drops)


def test_hardening_succeeds_once_the_acl_reads_clean(windows, monkeypatch):
    """The read-back is what decides; verify must pass for True."""
    fake = FakeIcacls(before=BROAD, after=TIGHT)
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True
    assert [c for c in fake.calls if len(c) == 1], "ACL was never re-read"


@pytest.mark.parametrize("acl,expected", [
    (TIGHT, True),
    (BROAD, False),
    ("data S-1-1-0:(I)(F)\n", False),              # Everyone by SID
    ("data S-1-5-32-545:(I)(F)\n", False),         # BUILTIN\Users by SID
    ("data S-1-5-11:(I)(F)\n", False),             # Authenticated Users
    ("data CORP\\alice:(OI)(CI)(F)\n", True),      # the owner is not "broad"
])
def test_acl_is_restricted_reads_names_and_sids(acl, expected, monkeypatch, tmp_path):
    monkeypatch.setattr(dda, "is_windows", lambda: True)
    monkeypatch.setattr(dda, "_run_icacls", lambda args, timeout=None: (0, acl))
    assert dda.acl_is_restricted(tmp_path) is expected


def test_an_unreadable_acl_is_not_reported_as_tight(monkeypatch, tmp_path):
    monkeypatch.setattr(dda, "is_windows", lambda: True)
    monkeypatch.setattr(dda, "_run_icacls", lambda args, timeout=None: (5, ""))
    assert dda.acl_is_restricted(tmp_path) is False


def test_a_missing_directory_is_not_created(windows, monkeypatch):
    fake = FakeIcacls()
    monkeypatch.setattr(dda, "_run_icacls", fake)

    target = windows / "absent"
    assert dda.harden(target) is False
    assert not target.exists()
    assert fake.calls == []


def test_username_falls_back_to_getpass(windows, monkeypatch):
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(dda.getpass, "getuser", lambda: "bob")
    fake = FakeIcacls()
    monkeypatch.setattr(dda, "_run_icacls", fake)

    assert dda.harden(windows) is True
    assert "bob:(OI)(CI)F" in fake.mutations[0]


def test_icacls_blowing_up_is_a_soft_failure(windows, monkeypatch):
    """A missing/denied icacls must read as "no ACE", not as a crash.

    harden's contract is "never raise": callers are startup and every
    settings save.
    """
    def boom(*a, **kw):
        raise OSError("icacls is not on PATH")

    monkeypatch.setattr(dda.subprocess, "run", boom)

    assert dda._run_icacls(["data"]) == (-1, "")
    assert dda.harden(windows) is False


def test_doctor_warns_when_the_data_dir_acl_is_broad(monkeypatch, tmp_path):
    from kairos import doctor
    from kairos import platform_flags

    monkeypatch.setattr(platform_flags, "is_windows", lambda: True)
    monkeypatch.setattr(dda, "acl_is_restricted", lambda p: False)
    import kairos.alerts_dispatcher as alerts

    monkeypatch.setattr(alerts, "_get_history_path",
                        lambda: tmp_path / "alerts_history.jsonl")

    result = doctor.check_data_dir_acl()
    assert result.status == "warn"
    assert "icacls" in result.hint
