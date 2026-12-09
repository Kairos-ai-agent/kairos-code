"""Git worktree isolation for sub-agents.

When multiple sub-agents (Coder, Reviewer, Refactorer, …) work on
the same project in parallel, they would normally stomp on each
other's files. the cloud task handles this with `git worktree`: each
sub-agent gets an independent checkout of the same repo on its
own branch, and the orchestrator merges the branch back when the
sub-task completes successfully.

This module provides the management primitives. It is intentionally
minimal: the high-level "dispatch a sub-task into a worktree"
flow lives in `core/orchestrator.py`. Keep this file focused on the
shell-level mechanics so it's easy to test in isolation.

Key entry points:

    mgr = WorktreeManager(repo_path=Path("/path/to/repo"))
    wt = mgr.create(branch_name="agent-coder-abcd1234")
    # ... agent edits files in wt.path ...
    mgr.merge_to(wt, target_branch="main")
    mgr.cleanup(wt)  # removes worktree + deletes the agent branch

Concurrency model: two agents requesting the same branch name at
the same time will be rejected by git; callers should pre-generate
unique names (we expose `unique_branch_name(role)` to help).
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Union

from kairos.platform_flags import hidden_kwargs

logger = logging.getLogger(__name__)

DEFAULT_WORKTREE_PARENT = ".kairos-worktrees"


class WorktreeError(RuntimeError):
    """Raised when a git worktree operation fails."""


@dataclass
class Worktree:
    """A logical handle to a created git worktree."""
    path: Path
    branch: str
    repo: Path
    created_at: float = 0.0

    def is_valid(self) -> bool:
        """Cheap sanity check: the path exists and is a directory."""
        return self.path.exists() and self.path.is_dir()


@dataclass
class WorktreeManager:
    """Manages git worktrees for a single repo.

    The manager does not own the lifetime of the worktrees it creates;
    callers should call ``cleanup`` (or use the context manager) when
    done. If a worktree is left behind across process restarts, it
    can be recovered with ``list_existing`` and removed later.
    """
    repo_path: Path
    parent_dir: Optional[Path] = None

    def __post_init__(self) -> None:
        self.repo_path = Path(self.repo_path).resolve()
        if not (self.repo_path / ".git").exists():
            raise WorktreeError(
                f"{self.repo_path} is not a git repository "
                "(missing .git directory)"
            )
        if self.parent_dir is None:
            self.parent_dir = self.repo_path / DEFAULT_WORKTREE_PARENT
        self.parent_dir = Path(self.parent_dir).resolve()
        self.parent_dir.mkdir(parents=True, exist_ok=True)

    # -- low-level git wrapper ---------------------------------------------

    def _parent(self) -> Path:
        """``parent_dir`` after normalisation.

        ``__post_init__`` always sets it; the field stays Optional because a
        caller need not pass one. Using this accessor keeps the "is it set?"
        question in one place instead of at every use.
        """
        parent = self.parent_dir
        if parent is None:  # pragma: no cover - __post_init__ sets it
            raise WorktreeError("WorktreeManager.parent_dir was not initialised")
        return parent

    def _run_git(self, *args: str, check: bool = True) -> str:
        """Run a git command in `repo_path` and return stdout.

        On non-zero exit, raise WorktreeError with stderr included.
        Bounded by a timeout (``KAIROS_GIT_TIMEOUT`` seconds, default
        15) so a slow / scanning-locked checkout raises WorktreeError
        instead of hanging the caller forever — the orchestrator
        treats worktree creation as best-effort and continues without
        isolation when it fails.
        """
        cmd = ("git",) + args
        try:
            timeout_s = float(os.environ.get("KAIROS_GIT_TIMEOUT", "15"))
        except ValueError:
            timeout_s = 15.0
        try:
            result = subprocess.run(
                cmd,
                cwd=str(self.repo_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout_s,
                **hidden_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise WorktreeError(
                f"git {' '.join(args)} timed out after {timeout_s}s "
                "(slow checkout — set KAIROS_SKIP_WORKTREES=1 to "
                "disable worktree isolation)"
            ) from exc
        except FileNotFoundError as exc:
            raise WorktreeError(
                "git executable not found on PATH; install git "
                "to use worktree isolation"
            ) from exc
        if check and result.returncode != 0:
            raise WorktreeError(
                f"git {' '.join(args)} failed "
                f"(exit {result.returncode}): {result.stderr.strip()}"
            )
        return result.stdout.strip()

    # -- public API --------------------------------------------------------

    @staticmethod
    def unique_branch_name(role: str) -> str:
        """Generate a unique branch name like ``kairos-coder-ab12cd34``.

        We prefix with ``kairos-`` so cleanup tools can spot our
        branches even after a crash.
        """
        # Disallow characters that would confuse git ref names.
        clean = re.sub(r"[^A-Za-z0-9._/-]+", "-", role)
        return f"kairos-{clean}-{uuid.uuid4().hex[:8]}"

    def create(self, branch_name: Optional[str] = None) -> Worktree:
        """Create a new worktree on a fresh branch off the current HEAD.

        Returns a Worktree handle. The worktree path is
        ``<parent_dir>/<branch_name>``.
        """
        if branch_name is None:
            branch_name = self.unique_branch_name("agent")
        worktree_path = self._parent() / branch_name
        if worktree_path.exists():
            raise WorktreeError(
                f"worktree path {worktree_path} already exists; "
                "choose a different branch name or clean up first"
            )
        # `git worktree add -b <new-branch> <path>` creates a new
        # branch off HEAD and checks it out into <path>.
        self._run_git("worktree", "add", "-b", branch_name, str(worktree_path))
        import time
        return Worktree(
            path=worktree_path,
            branch=branch_name,
            repo=self.repo_path,
            created_at=time.time(),
        )

    def is_ready_for_isolation(self) -> bool:
        """Whether a worktree would contain exactly what the user sees.

        A worktree is a checkout of HEAD, so it can only ever hold *committed*
        content. On a repo with no commits at all (unborn HEAD) ``git worktree
        add -b`` still succeeds and hands back an EMPTY directory; on a repo
        with uncommitted or untracked work the agent is boxed into a tree that
        is missing the files the user is looking at. In both cases the agent
        reasons about a project that contradicts the one on disk and stalls out
        asking the user which version is true. Require a committed baseline and
        a clean tree; otherwise the caller works in the real work_dir.
        """
        try:
            head = self._run_git("rev-parse", "--verify", "HEAD")
        except Exception:
            return False
        if not (head or "").strip():
            return False
        try:
            status = self._run_git("status", "--porcelain")
        except Exception:
            return False
        return not (status or "").strip()

    def list_existing(self) -> List[Worktree]:
        """Enumerate all worktrees this manager knows about.

        A "kairos-" branch prefix is used to avoid picking up
        branches created by other tools.
        """
        out = self._run_git("worktree", "list", "--porcelain")
        # `git worktree list --porcelain` emits 3 lines per worktree
        # (path, HEAD, branch), separated by blank lines. The final
        # block may NOT be followed by an extra newline, so a naive
        # `split("\n\n")` collapses everything into one. We split on
        # line boundaries and re-chunk in 3-line groups instead.
        #
        # Each line is "key value" — the field name ("worktree",
        # "HEAD", "branch") is a single word, the value is the rest
        # of the line. So we read the value as the second token
        # of `line.split()`.
        items: List[Worktree] = []
        lines = [ln for ln in out.splitlines() if ln.strip()]
        for i in range(0, len(lines), 3):
            block = lines[i:i + 3]
            if len(block) < 3:
                continue
            first_tokens = block[0].split(maxsplit=1)
            if len(first_tokens) < 2 or first_tokens[0] != "worktree":
                continue
            path = Path(first_tokens[1])
            branch_tokens = block[2].split(maxsplit=1)
            if len(branch_tokens) < 2 or branch_tokens[0] != "branch":
                continue
            branch_ref = branch_tokens[1]
            if not branch_ref.startswith("refs/heads/"):
                continue
            branch = branch_ref.removeprefix("refs/heads/")
            if not branch.startswith("kairos-"):
                continue
            items.append(Worktree(
                path=path, branch=branch, repo=self.repo_path,
            ))
        return items

    def merge_to(
        self,
        worktree: Union["Worktree", str],
        target_branch: str = "main",
        commit_message: Optional[str] = None,
    ) -> None:
        """Fast-forward `target_branch` to the worktree's branch and return
        the worktree to its starting commit.

        Accepts either a :class:`Worktree` or a bare branch name: a branch
        name is all this needs, and ``teams.merge()`` (through its
        ``WorktreeLike`` protocol) passes exactly that. It used to take only a
        ``Worktree``, so every call from that path raised AttributeError and
        was swallowed as a failed merge.

        Only fast-forward is supported. If the branches have diverged
        we raise WorktreeError; the caller is expected to handle
        conflicts out of band (e.g. by leaving the worktree branch
        around for manual review).
        """
        branch = worktree.branch if isinstance(worktree, Worktree) else worktree
        # `git merge --ff-only` refuses to do anything if the target
        # branch has new commits. That's exactly the safety net we
        # want — divergent branches should be a human decision.
        msg = commit_message or (
            f"Merge worktree branch {branch} into {target_branch}"
        )
        self._run_git("merge", "--ff-only", "-m", msg, branch)

    def cleanup(
        self,
        worktree: Worktree,
        remove_branch: bool = True,
        delete_working_files: bool = True,
    ) -> None:
        """Tear down a worktree. Best effort; ignores individual
        failure modes so a partially-orphaned state still cleans up."""
        # `git worktree remove --force` removes the worktree even if
        # there are local modifications.
        try:
            self._run_git("worktree", "remove", "--force", str(worktree.path))
        except WorktreeError as exc:
            logger.warning("worktree: git worktree remove failed: %s", exc)
        if delete_working_files and worktree.path.exists():
            # Belt-and-suspenders: in some rare git states the
            # directory may still exist after `worktree remove`.
            import shutil
            shutil.rmtree(worktree.path, ignore_errors=True)
        if remove_branch:
            try:
                self._run_git("branch", "-D", worktree.branch)
            except WorktreeError as exc:
                logger.warning(
                    "worktree: deleting branch %s failed: %s",
                    worktree.branch, exc,
                )

    @contextmanager
    def worktree(
        self,
        branch_name: Optional[str] = None,
    ) -> Iterator[Worktree]:
        """Context-manager form: auto-cleanup on exit, even on error.

        Failure to clean up is logged but doesn't raise — the
        worktree may be valuable (e.g. left for human review).
        """
        wt = self.create(branch_name=branch_name)
        try:
            yield wt
        except Exception:
            # Caller raised; still try to clean up, but don't mask
            # the original error.
            try:
                self.cleanup(wt)
            except Exception as exc:
                logger.warning("worktree: cleanup after exception failed: %s", exc)
            raise
        else:
            # Success: leave the cleanup decision to the caller. If
            # the caller didn't explicitly merge, we drop the
            # worktree directory but keep the branch so the work
            # isn't lost.
            if self._has_uncommitted_changes(wt):
                # ``git worktree remove --force`` deletes the directory
                # even with local modifications — a sub-agent that forgot
                # to commit had its whole turn silently destroyed. Keep the
                # directory (and the branch) so the work is still there to
                # commit or review by hand.
                logger.warning(
                    "worktree %s has uncommitted changes; keeping the "
                    "directory and branch %s instead of deleting the work",
                    wt.path, wt.branch,
                )
                return
            self.cleanup(wt, remove_branch=False)

    def _has_uncommitted_changes(self, wt: "Worktree") -> bool:
        """True when the worktree holds changes git has not committed."""
        try:
            out = self._run_git("-C", str(wt.path), "status", "--porcelain")
        except WorktreeError:
            return False
        return bool((out or "").strip())
