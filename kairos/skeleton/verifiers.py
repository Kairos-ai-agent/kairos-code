"""Verifier registry + the five built-in verifier kinds.

Registered kinds (the gap report's §P0-2 list):

* ``tests``       -- run the workspace's test command (existing behaviour).
* ``assertion``   -- run a user-supplied callable or *safe* expression.
* ``rubric``      -- score a list of criteria; pass when the score clears a bar.
* ``citations``   -- cross-check a self-reported ``citations=N/M`` count against
  the workspace's real resource count (a deliverable that admits it read
  nothing does not pass).
* ``human``       -- block on an explicit human approval (a gate, not a decider).
* ``tool_oracle`` -- check the result with a separate tool/probe.

The existing Reviewer is a *different* implementation of this interface (see
``kairos/skeleton/adapters.py`` and register it under ``"reviewer"``).

Every verifier returns a :class:`~kairos.skeleton.contracts.Verdict` whose
``evidence`` is a list of ``{"criterion", "satisfied"}`` records -- the
decision is data, not a trusted model score.

Honesty about readiness
-----------------------
A verifier that has nothing to check against is *not* a verifier that passed.
``assertion`` / ``rubric`` / ``tool_oracle`` are registered by name but start
unconfigured: they abstain (``passed=None``) with an explicit reason until a
check / criteria / oracle is supplied. ``Verifier.ready`` and
:meth:`VerifierRegistry.ready_names` expose which kinds can actually decide
right now, so "five kinds registered" is never mistaken for "five kinds work".
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from kairos.skeleton.contracts import Verdict, Verifier, WorkerResult, Workspace
from kairos.test_command import detect_project_test_command

logger = logging.getLogger(__name__)
_NULL = object()


def _normalize_outcome(raw: Any) -> Tuple[Optional[bool], List[Dict[str, Any]], str, Optional[float]]:
    """Coerce a checker's return value into ``(passed, evidence, reason, score)``.

    Accepted shapes from a user checker / oracle:

    * ``bool``                          -> passed
    * ``(bool, evidence_list_or_str)``  -> passed + evidence/reason
    * ``(bool, reason, score)``
    * ``dict`` with keys passed/reason/score/evidence
    """
    if raw is None:
        return None, [], "checker returned None", None
    if isinstance(raw, bool):
        return raw, [], "", None
    if isinstance(raw, dict):
        ev = raw.get("evidence") or []
        if not isinstance(ev, list):
            ev = [{"criterion": "evidence", "satisfied": None, "detail": str(ev)}]
        return (
            raw.get("passed"),
            ev,
            str(raw.get("reason") or ""),
            raw.get("score"),
        )
    if isinstance(raw, (tuple, list)):
        if not raw:
            return None, [], "empty outcome", None
        passed = raw[0]
        second = raw[1] if len(raw) > 1 else None
        reason = ""
        evidence: List[Dict[str, Any]] = []
        if isinstance(second, str):
            reason = second
        elif isinstance(second, list):
            evidence = second
        score = raw[2] if len(raw) > 2 else None
        return passed, evidence, reason, score
    return None, [], f"unrecognised outcome: {raw!r}", None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


# --------------------------------------------------------------------------
# Safe evaluation of string assertions
# --------------------------------------------------------------------------

#: AST node types a string assertion is allowed to contain. Attribute access is
#: deliberately absent: an attribute chain is the classic sandbox escape
#: (``().__class__.__base__.__subclasses__()``), and a restricted
#: ``__builtins__`` does not stop it. Comprehensions/lambdas are excluded too
#: (they can smuggle in new scopes); the evaluator stays a small comparison /
#: boolean language.
_ALLOWED_AST_NODES: Tuple[type, ...] = (
    ast.Expression,
    ast.BoolOp, ast.And, ast.Or,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.IfExp,
    ast.Name, ast.Load,
    ast.Constant,
    ast.List, ast.Tuple, ast.Set, ast.Dict,
    ast.Subscript, ast.Slice,
    ast.Call, ast.keyword,
)

#: The only callables a string assertion may call. Everything else -- and any
#: attribute method call -- is rejected at validation time.
_SAFE_FUNCTIONS: Dict[str, Callable] = {
    "len": len, "all": all, "any": any, "sorted": sorted,
    "min": min, "max": max, "sum": sum, "abs": abs,
    "str": str, "int": int, "float": float, "bool": bool,
    "list": list, "tuple": tuple, "dict": dict, "set": set,
    "repr": repr, "isinstance": isinstance,
}


def _validate_expression(tree: ast.AST, allowed_names: set) -> None:
    """Reject anything outside the small, escape-proof AST subset."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            # ANY attribute access is rejected, deliberately NOT just dunder
            # names: ``x.__class__`` is the famous escape door, but ``x.foo``
            # is the very same door. Do NOT narrow this to dunder-only to make
            # ``result.output`` parse -- reach into objects with a *callable*
            # check instead (it is unrestricted and runs as trusted code).
            raise ValueError(
                "attribute access is not allowed in a string check "
                "(use a callable check instead)"
            )
        if isinstance(node, ast.Name):
            name = node.id
            if name.startswith("__") or name.startswith("_"):
                raise ValueError(f"private/dunder name {name!r} is not allowed")
            if name not in allowed_names and name not in _SAFE_FUNCTIONS:
                raise ValueError(f"unknown name {name!r}")
        if isinstance(node, ast.Call):
            func = node.func
            if not (isinstance(func, ast.Name) and func.id in _SAFE_FUNCTIONS):
                raise ValueError("only whitelisted functions may be called")
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise ValueError(
                f"{type(node).__name__} is not allowed in a string check"
            )


def _safe_eval_expression(expr: str, scope: Dict[str, Any]) -> Any:
    """Evaluate a string assertion inside a locked-down evaluator.

    The expression is parsed and validated against :data:`_ALLOWED_AST_NODES`
    *before* it runs: no attribute access, no dunder/private names, no calls
    except :data:`_SAFE_FUNCTIONS`, and no ``__builtins__``. A hostile
    expression (``().__class__.__base__``, ``__import__('os')``) is **rejected**
    -- raising ``ValueError`` -- rather than executed.

    Hard resource limits also apply, so a hostile-but-valid expression cannot
    burn unbounded time or memory: over 1000 characters, over 200 AST nodes,
    or a ``*`` whose constant operand is a number over 10000 (in absolute
    value) or a string/list constant longer than 10000 is rejected.
    """
    if len(expr) > 1000:
        raise ValueError("expression too long (max 1000 characters)")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid expression: {exc}") from exc
    if sum(1 for _ in ast.walk(tree)) > 200:
        raise ValueError("expression has too many nodes (max 200)")
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            # Chained multiplication defeats the constant check above:
            # `('x' * 9999) * 9999` has no constant operand over 10000 on
            # the outer `*`, yet allocates ~100M characters. A string
            # assertion has no legitimate use for chained multiplication.
            for side in (node.left, node.right):
                if isinstance(side, ast.BinOp) and isinstance(side.op, ast.Mult):
                    raise ValueError(
                        "chained multiplication is not allowed"
                    )
            for side in (node.left, node.right):
                if isinstance(side, ast.Constant):
                    value = side.value
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, (int, float)) and abs(value) > 10000:
                        raise ValueError(
                            "multiplication by a constant larger than 10000 "
                            "is not allowed"
                        )
                    if isinstance(value, str) and len(value) > 10000:
                        raise ValueError(
                            "multiplication by a string longer than 10000 "
                            "is not allowed"
                        )
                    if isinstance(value, list) and len(value) > 10000:
                        raise ValueError(
                            "multiplication by a list longer than 10000 "
                            "is not allowed"
                        )
    _validate_expression(tree, set(scope))
    namespace: Dict[str, Any] = {"__builtins__": {}}
    namespace.update(_SAFE_FUNCTIONS)
    namespace.update(scope)
    return eval(compile(tree, "<assertion>", "eval"), namespace)  # noqa: S307 - validated above


class VerifierRegistry:
    """A pluggable name -> :class:`Verifier` map."""

    def __init__(self) -> None:
        self._verifiers: Dict[str, Verifier] = {}

    def register(self, verifier_or_name: Union[Verifier, str], verifier: Optional[Verifier] = None) -> Verifier:
        """Register by ``(name, verifier)`` or by the verifier's own ``.name``."""
        if isinstance(verifier_or_name, str):
            name = verifier_or_name
            obj = verifier
            if obj is None:
                raise ValueError("register(name, verifier) needs a verifier")
        else:
            obj = verifier_or_name
            name = getattr(obj, "name", "") or obj.__class__.__name__
        if not isinstance(obj, Verifier):
            raise TypeError(f"{obj!r} is not a Verifier")
        self._verifiers[name] = obj
        return obj

    def unregister(self, name: str) -> None:
        self._verifiers.pop(name, None)

    def get(self, name: str) -> Verifier:
        try:
            return self._verifiers[name]
        except KeyError:
            raise KeyError(
                f"no verifier registered as {name!r}; have {sorted(self._verifiers)}"
            )

    def names(self) -> List[str]:
        return sorted(self._verifiers)

    def ready_names(self) -> List[str]:
        """Names whose verifier is configured enough to be consulted."""
        return sorted(n for n, v in self._verifiers.items() if getattr(v, "ready", True))

    def deciding_names(self) -> List[str]:
        """Ready names that can return a real ``passed`` (i.e. not a human gate)."""
        return sorted(
            n for n, v in self._verifiers.items()
            if getattr(v, "ready", True) and getattr(v, "decides", True)
        )

    def describe(self) -> Dict[str, Dict[str, bool]]:
        return {
            n: {"ready": bool(getattr(v, "ready", True)),
                "decides": bool(getattr(v, "decides", True))}
            for n, v in sorted(self._verifiers.items())
        }

    def __contains__(self, name: str) -> bool:
        return name in self._verifiers

    def __getitem__(self, name: str) -> Verifier:
        return self.get(name)

    async def verify(
        self, name: str, workspace: Workspace, task, result: WorkerResult
    ) -> Verdict:
        return await self.get(name).verify(workspace, task, result)


# --------------------------------------------------------------------------
# Built-in verifiers
# --------------------------------------------------------------------------

def _detect_test_command(root) -> Optional[List[str]]:
    """Auto-detect a cross-platform test command.

    Delegates to :func:`kairos.test_command.detect_project_test_command` -- the
    one place the venv layout is resolved -- so this and
    ``loop.precheck._auto_detect_test_command`` cannot drift. Prefers the
    project's own ``.venv`` interpreter (``bin/python`` on POSIX,
    ``Scripts/python.exe`` on Windows) and falls back to the global ``pytest``
    console script.
    """
    return detect_project_test_command(
        root,
        pytest_args=("-q",),
        prefer_venv_python=True,
        require_pytest_on_path=True,
        marker_files=("pyproject.toml", "pytest.ini"),
        marker_dirs=("tests",),
        check_npm_on_path=True,
    )


class ProjectTestsVerifier(Verifier):
    """Run the workspace's test command (the pre-existing verification path).

    Registered under the name ``"tests"``. Named ``ProjectTests*`` rather than
    ``Tests*`` because pytest would otherwise try to collect the class.
    """

    name = "tests"

    def __init__(self, test_command: Optional[List[str]] = None, timeout: int = 300):
        self.test_command = list(test_command) if test_command else None
        self.timeout = timeout

    @property
    def ready(self) -> bool:
        # Can decide on its own (it abstains honestly when a workspace has no
        # tests, which is not the same as being unconfigured).
        return True

    async def verify(self, workspace: Workspace, task, result: WorkerResult) -> Verdict:
        if not workspace.supports("tests"):
            return Verdict(
                passed=None, verifier=self.name,
                reason=f"workspace kind {workspace.kind!r} has no 'tests' capability",
                evidence=[{"criterion": "tests capability", "satisfied": False}],
            )
        root = workspace.root
        if root is None:
            return Verdict(
                passed=None, verifier=self.name,
                reason="workspace has no filesystem root to run tests in",
                evidence=[{"criterion": "workspace root", "satisfied": False}],
            )
        cmd = self.test_command or _detect_test_command(root)
        if not cmd:
            return Verdict(
                passed=None, verifier=self.name, reason="no test command detected",
                evidence=[{"criterion": "test command detected", "satisfied": False}],
            )
        try:
            from kairos.platform_flags import hidden_kwargs, release_process
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(root),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                **hidden_kwargs(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
            finally:
                # Two separate leaks lived here. A timeout cancels
                # communicate() but leaves the child running, so a hung suite
                # outlived its own verdict; and on Windows the pipe transports
                # were only closed on a later loop tick that a short CLI never
                # reaches, which printed "I/O operation on closed pipe" after a
                # successful demo. Kill first, then release the pipes.
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except (ProcessLookupError, OSError):
                        logger.debug("verifier child already exited", exc_info=True)
                    try:
                        await proc.wait()
                    except Exception:  # noqa: BLE001 - teardown must not raise
                        logger.debug("verifier child wait failed", exc_info=True)
                release_process(proc)
            code = proc.returncode
        except asyncio.TimeoutError:
            return Verdict(
                passed=False, verifier=self.name, reason=f"tests timed out after {self.timeout}s",
                score=0.0,
                evidence=[{"criterion": "tests ran", "satisfied": False,
                           "command": " ".join(cmd), "detail": "timeout"}],
            )
        except FileNotFoundError as exc:
            return Verdict(
                passed=None, verifier=self.name, reason=f"test command not found: {exc}",
                evidence=[{"criterion": "test command present", "satisfied": False}],
            )
        out = (stdout or b"").decode("utf-8", "replace")
        err = (stderr or b"").decode("utf-8", "replace")
        passed = code == 0
        return Verdict(
            passed=passed, verifier=self.name, score=100.0 if passed else 0.0,
            reason=(f"test command exited {code}" if not passed else "tests passed"),
            evidence=[{
                "criterion": "test command exit 0",
                "satisfied": passed,
                "command": " ".join(cmd),
                "returncode": code,
                "stdout_tail": out[-1500:],
                "stderr_tail": err[-1500:],
            }],
        )


class AssertionVerifier(Verifier):
    """Run a user-supplied check.

    ``check`` is **preferably a callable** ``(workspace, task, result) ->
    outcome`` (sync or async). A string is also accepted, but only for
    **trusted input** (a human-authored rule, a config file): it is evaluated
    by :func:`_safe_eval_expression`, a locked-down evaluator that rejects
    attribute access, dunder/private names, and any call beyond a small
    whitelist -- so a check that arrived from a model or an untrusted user
    cannot reach ``().__class__.__base__.__subclasses__()`` or ``__import__``.
    The expression sees only the scalar convenience names ``output``
    (``result.output``), ``artifacts`` and ``ok``. The live ``workspace`` /
    ``task`` / ``result`` objects are NOT in scope -- a string check could
    otherwise ``repr()``/``str()`` them (attribute access was already
    rejected, so that was the only remaining reach) -- use a callable check
    to reach into them. The outcome is coerced by :func:`_normalize_outcome`.
    """

    name = "assertion"

    def __init__(self, check: Union[Callable, str, None] = None, name: str = "assertion"):
        self.check = check
        self.name = name

    @property
    def ready(self) -> bool:
        return self.check is not None

    async def verify(self, workspace: Workspace, task, result: WorkerResult) -> Verdict:
        if self.check is None:
            return Verdict(
                passed=None, verifier=self.name, reason="no assertion supplied",
                evidence=[{"criterion": "assertion provided", "satisfied": False}],
            )
        if isinstance(self.check, str):
            # Only scalars / copies reach the string evaluator: the live
            # ``workspace`` / ``task`` / ``result`` objects stay out, so a
            # string check cannot ``repr()``/``str()`` them. (Attribute
            # access was already rejected, so that was the only remaining
            # reach; the callable form still receives the live objects and
            # is the sanctioned way to inspect them.)
            scope = {
                "output": result.output or "",
                "artifacts": list(result.artifacts or []),
                "ok": bool(result.ok),
            }
            try:
                raw = _safe_eval_expression(self.check, scope)
            except Exception as exc:
                return Verdict(
                    passed=False, verifier=self.name,
                    reason=f"assertion rejected: {exc}",
                    evidence=[{"criterion": "assertion expression is safe",
                               "satisfied": False, "detail": str(exc)}],
                )
        else:
            try:
                raw = await _maybe_await(self.check(workspace, task, result))
            except Exception as exc:
                return Verdict(
                    passed=False, verifier=self.name, reason=f"assertion raised: {exc}",
                    evidence=[{"criterion": "assertion ran", "satisfied": False, "detail": str(exc)}],
                )
        passed, evidence, reason, score = _normalize_outcome(raw)
        return Verdict(passed=passed, verifier=self.name, reason=reason,
                       score=score, evidence=evidence)


class RubricVerifier(Verifier):
    """Score a rubric of criteria; pass when the satisfied fraction clears a bar.

    ``criteria`` is a list of ``(label, predicate)`` pairs (predicates take
    ``(workspace, task, result)``) or ``(label, bool)`` pairs for static rules.
    This is a *structured* rubric: each row's boolean is the evidence.
    """

    name = "rubric"

    def __init__(self, criteria: Optional[List[Tuple[str, Any]]] = None,
                 threshold: float = 1.0, name: str = "rubric"):
        self.criteria = list(criteria or [])
        self.threshold = threshold
        self.name = name

    @property
    def ready(self) -> bool:
        return bool(self.criteria)

    async def verify(self, workspace: Workspace, task, result: WorkerResult) -> Verdict:
        if not self.criteria:
            return Verdict(
                passed=None, verifier=self.name, reason="no rubric criteria supplied",
                evidence=[{"criterion": "rubric supplied", "satisfied": False}],
            )
        evidence: List[Dict[str, Any]] = []
        satisfied = 0
        for label, pred in self.criteria:
            try:
                if callable(pred):
                    outcome = await _maybe_await(pred(workspace, task, result))
                else:
                    outcome = pred
                ok = bool(outcome)
            except Exception as exc:
                ok = False
                evidence.append({"criterion": label, "satisfied": False, "detail": str(exc)})
                continue
            satisfied += int(ok)
            evidence.append({"criterion": label, "satisfied": ok})
        total = len(self.criteria)
        score = round(100.0 * satisfied / total, 1)
        passed = (satisfied / total) >= self.threshold
        return Verdict(
            passed=passed, verifier=self.name, score=score,
            reason=f"{satisfied}/{total} criteria met (threshold {self.threshold:g})",
            evidence=evidence,
        )


class HumanVerifier(Verifier):
    """An explicit human gate: return an undecided, human-blocked verdict.

    This is a *gate*, not a decider -- it never returns ``passed`` True/False.
    The driver persists the run and can :func:`resume <kairos.skeleton.driver.resume_task>`
    it once the human answers.
    """

    name = "human"

    @property
    def decides(self) -> bool:
        return False

    async def verify(self, workspace: Workspace, task, result: WorkerResult) -> Verdict:
        return Verdict(
            passed=None, verifier=self.name, requires_human=True,
            reason="awaiting human approval",
            evidence=[{"criterion": "human approval", "satisfied": None}],
        )


class ToolOracleVerifier(Verifier):
    """Verify with a separate tool/probe instead of the producer's own word.

    ``oracle`` is a callable ``(workspace, task, result) -> outcome`` (sync or
    async) that usually re-reads the emitted artifact through the workspace
    (e.g. an independent citation counter). ``oracle`` may be omitted at
    construction and set later; until an oracle is supplied the verifier is
    *unconfigured* (``ready`` is False) and abstains (``passed=None``) with an
    explicit reason rather than emitting a fake verdict.
    """

    name = "tool_oracle"

    def __init__(self, oracle: Optional[Callable] = None, name: str = "tool_oracle"):
        self.oracle = oracle
        self.name = name

    @property
    def ready(self) -> bool:
        return self.oracle is not None

    async def verify(self, workspace: Workspace, task, result: WorkerResult) -> Verdict:
        if self.oracle is None:
            return Verdict(
                passed=None, verifier=self.name,
                reason="tool_oracle has no oracle configured",
                evidence=[{"criterion": "oracle configured", "satisfied": False}],
            )
        try:
            raw = await _maybe_await(self.oracle(workspace, task, result))
        except Exception as exc:
            return Verdict(
                passed=False, verifier=self.name, reason=f"oracle raised: {exc}",
                evidence=[{"criterion": "oracle ran", "satisfied": False, "detail": str(exc)}],
            )
        passed, evidence, reason, score = _normalize_outcome(raw)
        return Verdict(passed=passed, verifier=self.name, reason=reason,
                       score=score, evidence=evidence)


#: Self-reported citation line, e.g. ``SELF_CHECK: citations=3/3 ok`` -- what
#: the worker prompt asks for. Matched loosely (any separator / either spacing)
#: so it is not tied to one task's wording, but it *does* require the word
#: ``citation(s)`` next to an ``N/M`` pair; anything vaguer would be guessing,
#: and guessing is what this verifier exists to refuse.
_CITATION_LINE_RE = re.compile(r"citations?\b[^\d\n]{0,12}(\d+)\s*/\s*(\d+)", re.IGNORECASE)


def _deliverable_text(workspace: Workspace, task, result: WorkerResult) -> str:
    """The produced artifact if it reads back, else the worker's own output."""
    text = ""
    try:
        text = workspace.read_output(getattr(task, "output_name", "") or "") or ""
    except Exception:
        text = ""
    if not text:
        text = getattr(result, "output", "") or ""
    return text


def _cited_names(text: str, resources: List[str]) -> List[str]:
    """Resources whose name (or file stem) actually appears in the deliverable."""
    lowered = (text or "").lower()
    hits: List[str] = []
    for ref in resources:
        name = (ref or "").strip()
        if not name:
            continue
        stem = name.rsplit("/", 1)[-1]
        if "." in stem:
            stem = stem.rsplit(".", 1)[0]
        if name.lower() in lowered or (stem and stem.lower() in lowered):
            hits.append(ref)
    return hits


class CitationConsistencyVerifier(Verifier):
    """Cross-check a deliverable's *self-reported* citation count against the
    workspace's real resource count.

    Task-agnostic by design: it parses whatever ``citations=N/M`` the
    deliverable declares (the self-check line the worker prompt asks for) and
    compares it with ``workspace.resources()``. No file name and no wording is
    baked in, so it works for any document set.

    The point is that a report which *admits* it read nothing -- ``citations=0/3``
    alongside "data missing / cannot complete" -- is a hard **fail**, not a pass
    behind a weak substring check. When there is no self-report to cross-check
    (or the workspace exposes no resources), it abstains (``passed=None``) with
    an explicit reason rather than silently passing.
    """

    name = "citations"

    def __init__(self, name: str = "citations"):
        self.name = name

    @property
    def ready(self) -> bool:
        # Can decide on its own; it abstains honestly when it has nothing to
        # cross-check against, which is not the same as being unconfigured.
        return True

    async def verify(self, workspace: Workspace, task, result: WorkerResult) -> Verdict:
        resources = list(workspace.resources())
        text = _deliverable_text(workspace, task, result)

        match = _CITATION_LINE_RE.search(text or "")
        if match is None:
            return Verdict(
                passed=None, verifier=self.name,
                reason=("no self-reported citation count found in the "
                        "deliverable (expected a `citations=<n>/<m>` line); "
                        "nothing to cross-check against"),
                evidence=[{
                    "criterion": "self-reported citation count present",
                    "satisfied": None,
                    "detail": "no `citations=N/M` line in the deliverable",
                    "actual_resources": len(resources),
                }],
            )

        reported_cited = int(match.group(1))
        reported_total = int(match.group(2))
        actual_total = len(resources)
        hits = _cited_names(text, resources)

        if actual_total == 0:
            return Verdict(
                passed=None, verifier=self.name,
                reason=("workspace exposes no resources to cross-check against "
                        f"(the deliverable self-reported {reported_cited}/{reported_total})"),
                evidence=[{
                    "criterion": "workspace has resources to cross-check",
                    "satisfied": None,
                    "reported": f"{reported_cited}/{reported_total}",
                    "actual_resources": 0,
                }],
            )

        evidence: List[Dict[str, Any]] = [{
            "criterion": "declared total equals workspace resource count",
            "satisfied": reported_total == actual_total,
            "reported": reported_total,
            "actual": actual_total,
        }]
        for ref in resources:
            evidence.append({
                "criterion": f"resource cited: {ref}",
                "satisfied": ref in hits,
            })
        evidence.append({
            "criterion": "declared cited count equals resources actually cited",
            "satisfied": reported_cited == len(hits),
            "reported": reported_cited,
            "actual": len(hits),
            "cited": hits,
        })
        passed = (
            reported_total == actual_total
            and reported_cited == len(hits)
            and len(hits) == actual_total
        )
        reason = (
            f"self-reported citations={reported_cited}/{reported_total}; workspace "
            f"has {actual_total} resource(s), {len(hits)} actually cited"
        )
        return Verdict(
            passed=passed, verifier=self.name, reason=reason,
            score=round(100.0 * len(hits) / actual_total, 1),
            evidence=evidence,
        )


def build_default_registry(*, include_unconfigured: bool = True) -> VerifierRegistry:
    """Register the built-in verifier kinds, honestly.

    ``tests`` and ``citations`` can decide on their own (each abstains
    honestly -- ``passed=None`` -- when it has nothing to check against, which
    is not the same as being unconfigured). ``assertion`` / ``rubric`` /
    ``tool_oracle`` need configuration (a check / criteria / oracle) and are
    registered *either* as unconfigured stubs that abstain with a clear reason
    (``include_unconfigured=True``, the default) *or* not at all
    (``include_unconfigured=False``). ``human`` is a gate, not a decider.

    Callers should read :meth:`VerifierRegistry.ready_names` /
    :meth:`VerifierRegistry.deciding_names` instead of assuming "N names
    registered" means "N kinds work".
    """
    reg = VerifierRegistry()
    reg.register(ProjectTestsVerifier())
    reg.register(CitationConsistencyVerifier())
    if include_unconfigured:
        reg.register(AssertionVerifier())
        reg.register(RubricVerifier())
    reg.register(HumanVerifier())
    if include_unconfigured:
        reg.register(ToolOracleVerifier())
    return reg
