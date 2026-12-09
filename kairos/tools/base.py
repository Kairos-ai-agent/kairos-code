"""Base Tool class for agent tools.

Every tool also carries a *capability declaration* and reaches the world
through one capability gate. ``capabilities`` names the side effects a tool
has (see :mod:`kairos.capabilities`); ``__init_subclass__`` wraps each
subclass's ``execute`` so a call is judged on capability + target before it
runs. A tool that declares nothing and is not registered is refused -- the
gate defaults to deny.
"""

from __future__ import annotations

import functools
import inspect
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, FrozenSet, Optional

from pydantic import BaseModel

from kairos.access_control import is_full_access

logger = logging.getLogger("kairos.tools.base")

if TYPE_CHECKING:
    from kairos.auto_checkpoint import AutoCheckpointer
    from kairos.capabilities import Capability

#: The two *intents* a path can be resolved with. A read may reach further than
#: a write: the acting project's read scope (:mod:`kairos.read_scope`) can widen
#: reads to configured external roots, while a write is confined to the project
#: workspace in every configuration short of full access.
INTENT_READ = "read"
INTENT_WRITE = "write"


def resolve_within_root(path: str, root: Path, *,
                        intent: str = INTENT_WRITE) -> Path:
    """Resolve ``path`` inside ``root`` or raise ``PermissionError``.

    The single path policy shared by every file tool and by the capability
    gate: a relative path is taken under the root, an absolute path as-is,
    both fully resolved (so ``..`` segments and symlinks cannot escape), and
    the result must sit under the root. Two widening tiers exist, and both are
    opt-ins:

    * **full access** lifts the confinement entirely -- the user opted into
      running on their own machine;
    * **read intent** (``intent="read"``) lets a path outside the root stand
      when the acting project's read scope allows it
      (:func:`kairos.read_scope.allows_read`). The default intent is the
      *write* one, so a caller that forgets to declare itself cannot gain a
      wider reach by accident: a write is never widened by this function.
    """
    root_name = root.name
    if path.startswith(root_name + "/") or path.startswith(root_name + "\\"):
        path = path[len(root_name) + 1:]
    target = Path(path)
    if not target.is_absolute():
        target = (root / path).resolve()
    else:
        target = target.resolve()
    try:
        target.relative_to(root)
    except ValueError:
        if is_full_access():
            return target
        if intent == INTENT_READ and _read_scope_permits(target):
            return target
        # The refusal message stays **byte for byte** what it always was: a
        # pre-existing guard (``tests/test_capability_gate.py``) compares this
        # text against HEAD's, and a project without the read scope must behave
        # *verbatim* as before. Which gate refused, and with which intent, is in
        # the log line below instead of in the message.
        named = intent if intent in (INTENT_READ, INTENT_WRITE) else INTENT_WRITE
        logger.info("PATH_FENCE_DENY target=%s intent=%s", target, named)
        raise PermissionError(f"Path outside project directory: {target}")
    _deny_metadata_write(target, root, intent)
    return target


#: Repository / agent-policy metadata that a file tool must never write.
#: Framework-owned git operations go through ``subprocess`` in
#: ``kairos/tools/checkpoint.py`` (git add / commit / worktree / restore), so
#: they are naturally outside this fence — protecting agent-originated file
#: writes cannot lock Kairos' own checkpoint and rollback path.
_METADATA_DIRS = frozenset({".git"})
_METADATA_POLICY_FILES = frozenset({"permissions.yaml", "permissions.yml"})


def _deny_metadata_write(target: Path, root: Path, intent: str) -> None:
    """Refuse agent-owned writes into repository/agent metadata.

    Reading is fine (git status / diff need it). ``.kairos`` is narrowed to
    policy files: ``.kairos/skills`` is a legitimate write target for skill
    installation and must stay usable.
    """
    if intent != INTENT_WRITE:
        return
    try:
        rel = target.relative_to(root)
    except ValueError:
        # Outside the workspace root: the metadata-dir rule below cannot
        # apply, so the normal (non-root) policy decides.
        logger.debug("write target %s is outside root %s", target, root)
        return
    parts = [p.lower() for p in rel.parts]
    if any(p in _METADATA_DIRS for p in parts):
        raise PermissionError(
            f"Writes to repository metadata are blocked: {target}"
        )
    if ".kairos" in parts and parts[-1] in _METADATA_POLICY_FILES:
        raise PermissionError(
            f"Writes to agent permission policy are blocked: {target}"
        )


def _read_scope_permits(target: Path) -> bool:
    """Ask the project-level read scope; ``False`` on any lookup failure.

    Fail-closed, and never silent: a missing/broken ``kairos.read_scope`` is
    logged, so "the bot cannot see my data" is answerable from the log instead
    of being an invisible no-op.
    """
    try:
        from kairos import read_scope
    except Exception:  # noqa: BLE001 - a trimmed install may not ship the module
        logger.warning("read scope unavailable; a path outside the workspace "
                       "stays refused", exc_info=True)
        return False
    try:
        return bool(read_scope.allows_read(target))
    except Exception:  # noqa: BLE001 - a policy bug must not open a path
        logger.warning("read scope raised for target=%s; refusing (fail-closed)",
                       target, exc_info=True)
        return False



class ToolResult(BaseModel):
    """Result of a tool execution."""

    success: bool
    output: str
    error: Optional[str] = None
    metadata: dict = {}


def failure_kind_of(result: "ToolResult") -> str:
    """Classify a tool result for the UI, without changing ``success``.

    ``success`` stays False when a command RAN and returned a non-zero exit
    code, because the Coder needs the stderr text fed back into memory. But
    "pytest found 2 failing tests" is not a broken tool, so publishing only
    ``success`` made the chat count it as a failed step. Values:

    ``ok``              -- succeeded
    ``command_nonzero``  -- process ran, exited non-zero
    ``timeout``         -- process exceeded its timeout
    ``spawn_error``     -- could not start (bad cwd / executable / args)
    ``bad_arguments``   -- the model emitted a malformed tool call
    ``tool_error``       -- anything else (missing file, gate refusal, ...)
    """
    md = getattr(result, "metadata", None) or {}
    kind = md.get("failure_kind")
    if kind:
        return str(kind)
    return "ok" if getattr(result, "success", False) else "tool_error"


class BaseTool(ABC):
    """Abstract base class for all agent tools."""

    name: str = "base_tool"
    description: str = "Base tool"
    # Tools can opt into per-round result caching by reading
    # self._cache. Wired up by the orchestrator at agent
    # construction time (see kairos.tools.cache.get_cache).
    _cache = None

    #: Side effects this tool has, as a set of
    #: :class:`~kairos.capabilities.Capability`. ``None`` means "not declared
    #: on the class"; the gate then falls back to the built-in registration
    #: table (which already lists every tool that shipped before the gate
    #: existed). A tool that is neither declared nor registered is refused.
    capabilities: Optional[FrozenSet["Capability"]] = None

    #: What this tool does with the paths it is handed: ``"read"`` or
    #: ``"write"``. It is the *default* intent for every ``_resolve_safe`` call
    #: on the tool; a call site that differs (``make_document`` reads an
    #: external database and writes a file inside the workspace) passes
    #: ``intent=`` explicitly. The default is the **write** intent -- the
    #: narrower one -- so a tool that says nothing can never reach further than
    #: its own workspace, and a widening requires a deliberate declaration.
    path_intent: str = INTENT_WRITE

    def __init_subclass__(cls, **kwargs):
        """Route every subclass's ``execute`` through the capability gate.

        Wrapping here -- rather than at each call site -- is what makes the
        gate a single choke point: a new tool cannot reach the world without
        passing it, whichever code path invokes the tool.
        """
        super().__init_subclass__(**kwargs)
        # A class-level declaration is also registered under the tool's name,
        # so the sentinel (which only ever sees a name) can honour it too.
        try:
            from kairos.capabilities import register_tool_capabilities
            declared = getattr(cls, "capabilities", None)
            name = getattr(cls, "name", None)
            if declared is not None and name and name != "base_tool":
                register_tool_capabilities(name, declared)
        except Exception:  # noqa: BLE001 - never break class creation
            pass
        func = cls.__dict__.get("execute")
        if callable(func) and not getattr(func, "__capability_wrapped__", False):
            cls.execute = _wrap_execute(func)

    def __init__(self, allowed_root: str | Path = "."):
        self._allowed_root = Path(allowed_root).resolve()
        # R38.6 §30: optional auto-checkpointer. Tools that write
        # files call ``self._checkpointer.before_write(path)``
        # right before the write. The checkpointer is wired by
        # the orchestrator at agent construction time. Tools
        # that don't write files leave it ``None``.
        #
        # Typed as Optional[AutoCheckpointer] so the orchestrator can assign
        # a real checkpointer to it (without the annotation mypy would fix
        # the type to ``None`` from this line and reject the assignment).
        self._checkpointer: Optional[AutoCheckpointer] = None

    def _resolve_safe(self, path: str, intent: Optional[str] = None) -> Path:
        """Resolve a path safely within the allowed root directory.

        Thin wrapper over :func:`resolve_within_root` -- the one path policy
        shared with the capability gate, so the two can never disagree.

        ``intent`` overrides :attr:`path_intent` for this one call (a reader
        inside a tool that also writes, and vice versa). Left out, the tool's
        own declaration decides -- ``"write"`` unless a reader says otherwise.

        Strips redundant workspace prefix (e.g. 'workspace/<id>/app.py' -> 'app.py').
        """
        return resolve_within_root(path, self._allowed_root,
                                   intent=intent or self.path_intent)

    def _invalidate_cache(self, path, resolved_path=None) -> None:
        """Invalidate the per-round tool-result cache for a written path.

        Call from a write tool after a successful write so a read-after-write
        in the same round returns fresh content instead of stale cached bytes.
        Best-effort; a cache failure never affects the write result.
        """
        try:
            from kairos.tools.cache import invalidate_path as _invalidate
            seen = set()
            for p in (path, resolved_path):
                if not p:
                    continue
                key = str(p)
                if key in seen:
                    continue
                seen.add(key)
                _invalidate(key)
        except Exception:  # noqa: BLE001
            pass

    @abstractmethod
    async def execute(self, **kwargs) -> ToolResult:
        """Execute the tool with given arguments."""
        ...

    def to_schema(self) -> dict:
        """Return JSON schema for the tool (for LLM function calling).
        
        Subclasses should override this to provide detailed parameter
        descriptions that help the LLM understand when and how to use
        the tool correctly.
        """
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        }
    
    @property
    def detailed_description(self) -> str:
        """Extended description with usage examples and caveats.
        
        Override in subclasses to provide richer context for the LLM.
        """
        return self.description


# ---------------------------------------------------------------------------
# The capability gate, applied at the single place a tool becomes an action
# ---------------------------------------------------------------------------


def _capability_precheck(tool: Any, sig: Any, args: tuple,
                         kwargs: dict) -> Optional[ToolResult]:
    """Judge one call against the capability gate.

    Returns a refusing ``ToolResult`` when the call may not run, or ``None``
    to let it proceed. The gate fails closed: a tool that neither declares
    nor registers its capabilities is refused, and an error inside the gate
    is itself a refusal (with the trace left in the audit trail).
    """
    from kairos.capabilities import CapabilityVerdict, assess, audit

    bound: dict = {}
    if sig is not None:
        try:
            bound = {k: v for k, v in
                     sig.bind(tool, *args, **kwargs).arguments.items()
                     if k != "self"}
        except TypeError:
            bound = dict(kwargs)
    else:
        bound = dict(kwargs)

    root = getattr(tool, "_allowed_root", None)
    if root is None:
        root = getattr(tool, "_allowed_cwd", None)

    try:
        verdict = assess(getattr(tool, "name", "") or "", bound,
                         obj=tool, root=root)
    except Exception as exc:  # noqa: BLE001 - a broken gate must not open
        verdict = CapabilityVerdict(
            tool=getattr(tool, "name", "") or "", capabilities=frozenset(),
            target="", allowed=False,
            reason=f"capability gate error, refusing (fail-closed): {exc}",
            rule="gate-error",
            error_text=("Refused by the capability gate: the gate raised "
                        f"({exc}); the call is refused (fail-closed)."),
        )
    try:
        audit(verdict)
    except Exception:  # noqa: BLE001 - auditing never changes a ruling
        pass
    if verdict.allowed:
        return None
    return ToolResult(success=False, output="", error=verdict.message(),
                      metadata={"capability": verdict.to_dict()})


def _wrap_execute(func: Callable) -> Callable:
    """Wrap a tool's ``execute`` so the capability gate runs first."""
    if getattr(func, "__capability_wrapped__", False):
        return func
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        sig = None

    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def _gated(self, *args, **kwargs):
            blocked = _capability_precheck(self, sig, args, kwargs)
            if blocked is not None:
                return blocked
            return await func(self, *args, **kwargs)
    else:
        @functools.wraps(func)
        def _gated(self, *args, **kwargs):
            blocked = _capability_precheck(self, sig, args, kwargs)
            if blocked is not None:
                return blocked
            return func(self, *args, **kwargs)

    # Mark the wrapper so a second wrap is a no-op (see the check at the top
    # of this function). ``setattr`` rather than a plain assignment: the
    # attribute is not part of the function's declared type.
    setattr(_gated, "__capability_wrapped__", True)
    return _gated
