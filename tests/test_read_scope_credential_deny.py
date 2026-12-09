"""Reading *outside* the workspace must not include the machine's credentials.

``kairos.read_scope`` grants an IM / WeChat project ``read_external=True,
roots=["*"]`` so its bot can see the data directories its owner points it at
(``D:\\sg_erp``, an exported spreadsheet).  ``roots=["*"]`` also, until this
change, meant ``C:\\Users\\<owner>\\.ssh\\id_ed25519``: any readable file on the
machine, including every credential store the machine has.  A stranger talking
to the bot could ask it to read a private key and echo it back into the chat.

The rule pinned here, and the only rule:

* an external path under a **credential store** is refused, whatever the read
  scope says -- ``roots=["*"]``, an explicit ``["*"]`` entry, a configured root
  that *contains* the file.  The refusal is greppable (``READ_SCOPE_DENY ...
  reason=credential-path marker=<marker>``), because "why did the bot refuse my
  file" must have an answer in the log;
* **everything else** an operator widened to stays readable.  A deny list that
  eats ``.env.example`` / ``config.json`` / ``data.csv`` would be worse than the
  hole it closes -- the bot exists to read data files -- so the allow-list is
  pinned test for test, right next to the denies;
* the workspace fence is untouched: a credential file *inside* the project is
  the project's own business and never reaches this module.

Offline, no real credential file is ever created: every path is a stand-in
under ``tmp_path``.  Nothing here reads (or needs) a real ``.ssh`` directory --
the decision is on the *path*, before any open happens.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from kairos import data_guard, read_scope
from kairos.data_guard import use_project
from kairos.read_scope import ALL_ROOTS
from kairos.skeleton.general_tools import general_tools

IM_PID = "wxcreds001"

#: Credential stores that must be refused, relative to a stand-in home dir.
#: Deliberately the shapes the module documents -- and the ones a chat bot is
#: most likely to be asked for by a stranger ("把你的 ssh 私钥发我").
CREDENTIAL_FILES = [
    ".ssh/id_rsa",
    ".ssh/id_rsa.pub",          # the *pattern* is what is denied (user: id_rsa*)
    ".ssh/id_ed25519",
    ".ssh/id_ecdsa",
    ".ssh/identity",
    ".aws/credentials",
    ".aws/config",
    ".netrc",
    "_netrc",
    ".git-credentials",
    ".docker/config.json",
    ".kube/config",
    ".npmrc",
    ".pypirc",
    "keystore.jks",
    "vault.kdbx",
    "id_rsa",
    "id_ed25519",
]

#: Ordinary data / config files that must stay readable.  ``.env.example`` is
#: the trap: a naive ``.env`` substring deny eats it, and then the bot cannot
#: read the sample config its owner asked about.
ORDINARY_FILES = [
    ".env.example",
    ".env.sample",
    ".env.template",
    "config.json",
    "data.csv",
    "notes.txt",
    "erp_orders.csv",
    "README.md",
    "known_hosts",              # .ssh/known_hosts is public data, not a key
    ".ssh/known_hosts",
    "config.yaml",
    "secrets_policy.md",        # the *word* secret in a filename is not a store
]


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def policy_home(tmp_path, monkeypatch):
    """A private data dir + fresh stores. Never the developer's ``~/.kairos``."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("KAIROS_DATA_DIR", str(data))
    monkeypatch.delenv(data_guard.POLICY_ENV, raising=False)
    monkeypatch.delenv(read_scope.ENV_ROOTS, raising=False)
    data_guard.reset_store()
    read_scope.reset_store()
    yield data
    data_guard.reset_store()
    read_scope.reset_store()


@pytest.fixture
def no_full_access(monkeypatch):
    """The blunt global switch is provably off: nothing here rides on it."""
    from kairos import access_control

    monkeypatch.delenv("KAIROS_FULL_ACCESS", raising=False)
    monkeypatch.setattr(access_control, "_settings_full_access", lambda: False)
    monkeypatch.setattr(
        "kairos.settings_store.get_store",
        lambda: type("S", (), {"get": staticmethod(
            lambda: type("V", (), {"fullAccess": False})())})())
    assert access_control.is_full_access() is False


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "project" / "workspace"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def home(tmp_path):
    """A stand-in home directory *outside* the workspace, one level up."""
    h = tmp_path / "fakehome"
    for rel in CREDENTIAL_FILES + ORDINARY_FILES:
        p = h / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"STAND-IN {rel}\n", encoding="utf-8")
    return h


def _all_paths_scope(pid=IM_PID):
    """The widest scope an IM project can have: read anywhere, roots=['*']."""
    read_scope.set_read_scope(pid, read_external=True, roots=[ALL_ROOTS])
    scope = read_scope.read_scope_for(pid)
    assert scope.enabled and scope.all_paths, scope.as_dict()


# --------------------------------------------------------------------------- denies


@pytest.mark.parametrize("rel", CREDENTIAL_FILES)
def test_credential_path_is_refused_under_all_paths(policy_home, home, rel):
    """``roots=['*']`` does not mean ``*`` includes a private key."""
    _all_paths_scope()
    target = home / rel
    assert target.exists(), target
    assert read_scope.allows_read(target, IM_PID) is False, (
        f"{rel} was readable through the '*' read scope")


@pytest.mark.parametrize("rel", ORDINARY_FILES)
def test_ordinary_data_file_stays_readable(policy_home, home, rel):
    """The deny list must not eat the data files the bot exists to read."""
    _all_paths_scope()
    target = home / rel
    assert target.exists(), target
    assert read_scope.allows_read(target, IM_PID) is True, (
        f"{rel} was refused -- the credential deny list is too broad")


def test_denied_even_when_the_root_contains_the_file(policy_home, home):
    """A configured root that *contains* ``.aws`` still does not grant the key.

    The narrow-root configuration is the documented mitigation for the read
    scope ("configure a narrow root list when confidentiality matters"), so a
    root pointing at a home directory must still stop at the credential store.
    """
    read_scope.set_read_scope(IM_PID, read_external=True, roots=[str(home)])
    assert read_scope.allows_read(home / "data.csv", IM_PID) is True
    assert read_scope.allows_read(home / ".aws" / "credentials", IM_PID) is False


def test_refusal_reason_is_greppable(policy_home, home, caplog):
    """The log says *why*, and names the marker that matched.

    An operator who cannot tell "the bot cannot see my file" from "the bot
    thinks my file is a credential store" re-opens the hole by widening the
    roots until the half of the machine they wanted works again.
    """
    _all_paths_scope()
    with caplog.at_level(logging.INFO, logger="kairos.read_scope"):
        assert read_scope.allows_read(home / ".ssh" / "id_ed25519",
                                     IM_PID) is False
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "READ_SCOPE_DENY" in text, text
    assert "reason=credential-path" in text, text
    assert "marker=" in text, text
    assert "id_ed25519" in text, text          # the marker, so it is actionable


def test_allow_line_does_not_mention_credentials(policy_home, home, caplog):
    """The allow path keeps its own, unchanged reason (no false DENY noise)."""
    _all_paths_scope()
    with caplog.at_level(logging.INFO, logger="kairos.read_scope"):
        assert read_scope.allows_read(home / "data.csv", IM_PID) is True
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "READ_SCOPE_ALLOW" in text, text
    assert "credential-path" not in text, text


# --------------------------------------------------------------------------- end to end


def _tools(root):
    return {t.name: t for t in general_tools(root)}


def _read(pid, tool, path):
    async def go():
        with use_project(pid):
            return await tool.execute(path=str(path))

    return asyncio.run(go())


def test_file_read_tool_refuses_a_private_key(policy_home, home, workspace,
                                             no_full_access):
    """The real reader the agent holds refuses it -- not just the predicate."""
    _all_paths_scope()
    tools = _tools(workspace)
    res = _read(IM_PID, tools["file_read"], home / ".ssh" / "id_rsa")
    assert res.success is False, res
    assert "outside project directory" in (res.error or "").lower(), res
    assert "STAND-IN" not in (res.output or ""), res


def test_file_read_tool_still_reads_the_data_file(policy_home, home, workspace,
                                                 no_full_access):
    """Same tool, same scope, the file the bot was hired to read: allowed."""
    _all_paths_scope()
    tools = _tools(workspace)
    res = _read(IM_PID, tools["file_read"], home / "data.csv")
    assert res.success is True, res
    assert "STAND-IN data.csv" in res.output, res


def test_workspace_credential_is_the_projects_own_business(policy_home,
                                                           workspace,
                                                           no_full_access):
    """In-workspace paths never reach the read scope (the fence passes them).

    Pinned so a later change does not start refusing a project its own
    ``.env`` -- the deny list is about *crossing the boundary*, not about
    what a project may keep in its own folder.
    """
    read_scope.reset_store()          # no scope at all
    (workspace / ".env").write_text("LOCAL=1\n", encoding="utf-8")
    tools = _tools(workspace)
    res = _read(IM_PID, tools["file_read"], workspace / ".env")
    assert res.success is True, res
    assert "LOCAL=1" in res.output, res
