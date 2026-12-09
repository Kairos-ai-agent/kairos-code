"""Route a task to the code loop or to the domain-neutral skeleton.

Why this exists
---------------
``kairos/skeleton`` lifted the code loop's three hidden assumptions into
``Workspace`` / ``Worker`` / ``Verifier`` so non-code tasks ("read three
documents, write a comparison report") run on a shape that fits them. But the
**product surface** never picked it: every request at
``POST /api/projects/{id}/start`` went straight into the Coder <-> Reviewer
loop, so a document task was still forced into "edit a repo + run its tests".
This module is the missing decision point -- for one request it answers *which*
of the two paths the task should take, and *why*, as inspectable data.

Priority (code-ish first, general otherwise)
--------------------------------------------
1. **Explicit signal wins outright.** A caller that declares the task kind
   (``kind: docs|repo``, ``workspace_kind: docs``, or ``meta.kind``) is routed
   exactly as declared. A caller who knows routes itself.
2. **A long-task signal next.** A caller that flags a multi-step / plan-mode
   task (``long_task=``, or ``meta.require_plan`` / ``meta.plan_id``) is routed
   to the loop -- a long-horizon task is exactly what the Coder <-> Reviewer
   loop is for.
3. **Conservative coding intent next.** A *fixed, auditable* vocabulary of
   coding words in the task text (see :data:`CODING_INTENT_TERMS`) pulls the
   decision to the loop even when the workspace is ambiguous. This is a
   deliberately crude heuristic and it *will* misfire on prose that merely
   mentions a code word (e.g. "写一份 bug 管理规范"); the misfire is one-sided
   on purpose. A false "coding" reading costs one real agent turn on the loop,
   never the work; the reverse -- a code task answered as prose on the general
   lane -- is the failure worth avoiding.
4. **The workspace heuristic next.** Only used when nothing above decided. A
   workspace that positively looks like a document set (documents present
   **and** no git repo **and** no engineering markers **and** no source files)
   goes to the skeleton; anything code-ish (``.git``, a
   ``package.json``/``pyproject.toml``/``tests/``, or any source file) is a
   ``repo`` and goes to the loop no matter how many markdown files it also
   holds.
5. **Otherwise the general lane.** An ambiguous or unscannable workspace with
   no code signal is *undecided*, and the default lane is now the **skeleton**
   ("平时 chat 走通用"). ``KAIROS_ROUTE_DEFAULT=loop`` restores the historical
   loop default one process at a time (see below); every signal above still
   outranks it.

Configuring the default lane
----------------------------
``KAIROS_ROUTE_DEFAULT`` selects what an *undecided* task does. The default is
now ``"skeleton"``: a task the router could not place (no explicit kind, no
long-task flag, no coding intent, no workspace evidence) runs on the
domain-neutral general lane. Only the exact value ``"loop"`` restores the
historical behaviour (an undecided task goes to the Coder <-> Reviewer loop);
absent, empty, ``"skeleton"``, or any unrecognised value keeps the new
skeleton default. It is read at call time (never frozen at import), so it can
be flipped per process/request without a restart. Explicit, long-task,
coding-intent and heuristic signals always outrank it.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

#: The intent vocabulary, renamed at the import so the local names say which
#: side of the decision they belong to (``INTENT_STOP`` is an act, not a route).
from kairos.intent import (
    ACT_ACT as INTENT_ACT,
    ACT_UNKNOWN as INTENT_UNKNOWN,
    ACT_ANSWER as INTENT_ANSWER,
    ACT_CONFIRM as INTENT_CONFIRM,
    ACT_DATA as INTENT_DATA,
    ACT_FILE as INTENT_FILE,
    ACT_STOP as INTENT_STOP,
)

logger = logging.getLogger(__name__)

#: The two routes a task can take.
ROUTE_LOOP = "loop"
ROUTE_SKELETON = "skeleton"

#: Environment variable / settings key naming the route an *undecided* task
#: takes. Only the exact value ``"skeleton"`` changes anything; every other
#: value (including a typo) keeps the historical loop default unchanged.
ROUTE_DEFAULT_ENV = "KAIROS_ROUTE_DEFAULT"

#: The two workspace kinds the skeleton understands (``RepoWorkspace`` /
#: ``DocSetWorkspace``).
WS_REPO = "repo"
WS_DOCS = "docs"

#: Caller spellings that mean "document / non-code task" -> skeleton.
_DOCS_ALIASES = frozenset({
    "docs", "doc", "document", "documents", "docset", "doc_set", "doc-set",
    "noncode", "non_code", "non-code", "report", "research", "text", "texts",
    "writing", "writeup", "write_up",
})

#: Caller spellings that mean "code / repo task" -> loop.
_REPO_ALIASES = frozenset({
    "repo", "repository", "code", "coding", "bugfix", "bug_fix", "bug-fix",
    "bug", "refactor", "feature", "patch", "programming",
})

#: Fixed, auditable coding-intent vocabulary. Each entry is a *word* whose
#: presence in a task text is read as "this is probably a coding task -> loop".
#: The list is deliberately small and lives in code so a reviewer can read
#: every trigger in one place; add words *here*, never in ad-hoc regexes
#: elsewhere. ASCII terms match on a leading word boundary (so "code" hits
#: "codebase" but not "decode"); CJK terms match as substrings, because Chinese
#: has no word spaces.
#:
#: This is a *conservative heuristic, not a classifier* -- it WILL misfire on
#: prose that merely mentions a code word ("帮我写一份 bug 管理规范" reads as
#: coding). The misfire is deliberate and one-sided: a false "coding" reading
#: costs one real agent turn on the loop, whereas the opposite mistake (a code
#: task answered as prose) loses the work. Widen or trim it here when a real
#: misfire is observed.
CODING_INTENT_TERMS = (
    # -- Chinese (substring match) --
    # NB: no single-character "加" -- as a *substring* it would fire on 加班 /
    # 参加 / 加油 and misroute ordinary prose to the loop. The two-character
    # forms below carry the coding sense ("add X") without that blast radius.
    # NB: no bare "改" -- as a word on its own it fires on ordinary Chinese
    # ("把时间改成下午三点", "把 invoice 模板改成我们公司的抬头") and routed
    # non-code edits to the Coder. The two-character forms keep the code sense.
    "修复", "修", "修改", "实现", "重构", "调试", "排查", "测试",
    "报错", "异常", "错误", "函数", "变量", "文件", "代码", "脚本",
    "提交", "编译", "构建", "部署", "接口", "模块", "依赖", "补丁",
    "合并", "分支", "单元测试", "回滚", "配置", "改动",
    "新增", "开发", "创建", "新建", "添加", "增加", "写上", "写一个",
    "改写", "删掉",
    # -- English (leading word-boundary match) --
    "fix", "bug", "refactor", "implement", "debug", "test", "function",
    "method", "commit", "merge", "compile", "build", "deploy", "patch",
    "endpoint", "api", "code", "script", "module", "repo", "repository",
    "dependency", "rollback", "config", "diff", "syntax", "feature",
    "add", "page", "create",
)

#: The subset of :data:`CODING_INTENT_TERMS` that is **unambiguously** about
#: code: an error, a test run, a function, a compile. A hit on one of these is
#: a statement about the *subject* of the request, so it outranks the
#: semantic intent -- 「为什么测试挂了」 is a question, but it is a question
#: ABOUT THE CODE, and the Coder lane is where that is answered.
#:
#: The rest of the vocabulary is generic: 「文件」, 「新增」, 「配置」, 「提交」
#: are everyday Chinese that a business user writes without touching code.
#: Those must NOT hijack a request the semantic intent has already read
#: clearly -- otherwise 「这个文件里讲了什么」 (a question about a document)
#: was sent to the Coder lane because the word 文件 appeared in it.
#:
#: A generic word still routes to the loop when the semantic intent is an
#: ACTION (「重命名所有 .log 文件」 -- acting on repo files is the Coder's
#: work); it is only a QUESTION that it must yield to.
#:
#: Kept beside the vocabulary above, in the same auditable style: every
#: trigger a reviewer needs to see is in one place.
STRONG_CODING_TERMS = frozenset({
    # -- Chinese: names a software artifact or a code operation --
    "修复", "修", "修改", "实现", "重构", "调试", "排查", "测试",
    "报错", "异常", "错误", "函数", "变量", "代码", "脚本",
    "编译", "构建", "接口", "模块", "依赖", "补丁",
    "合并", "分支", "单元测试", "回滚",
    # -- English: the same --
    "fix", "bug", "refactor", "implement", "debug", "test", "function",
    "method", "compile", "build", "patch", "endpoint", "api", "code",
    "script", "module", "repo", "repository", "dependency", "rollback",
    "diff", "syntax", "feature",
})

#: The generic remainder of :data:`CODING_INTENT_TERMS` -- the words that
#: read as code to a keyword matcher but as ordinary business Chinese to a
#: person. Listed explicitly (rather than as "everything else") so the split
#: is reviewable: a term added to the vocabulary above lands in one of the
#: two buckets deliberately, never by accident.
GENERIC_CODING_TERMS = frozenset({
    # -- Chinese --
    "文件", "提交", "部署", "配置", "改动",
    "新增", "开发", "创建", "新建", "添加", "增加", "写上", "写一个",
    "改写", "删掉",
    # -- English --
    "commit", "merge", "deploy", "config", "add", "page", "create",
})

#: Extensions that read as *documents* (inputs a report is written from).
_DOC_EXTS = frozenset({
    ".md", ".markdown", ".mdx", ".rst", ".txt", ".text", ".adoc", ".org",
    ".csv", ".tsv", ".pdf", ".docx", ".doc", ".rtf", ".tex", ".epub",
})

#: Extensions that read as *source* -- their presence alone means "repo".
_CODE_EXTS = frozenset({
    ".py", ".pyi", ".pyx", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".go", ".rs", ".java", ".kt", ".kts", ".c", ".h", ".cc", ".cpp", ".cxx",
    ".hpp", ".hh", ".cs", ".rb", ".php", ".swift", ".scala", ".sh", ".bash",
    ".zsh", ".ps1", ".bat", ".sql", ".lua", ".pl", ".r", ".m", ".mm", ".vue",
    ".svelte", ".dart", ".ex", ".exs", ".clj", ".cljs", ".hs", ".elm", ".zig",
})

#: Top-level files that mark a software project, whatever else is present.
_ENGINEERING_MARKERS = (
    ".git", "package.json", "pyproject.toml", "setup.py", "setup.cfg",
    "requirements.txt", "Pipfile", "poetry.lock", "uv.lock", "Cargo.toml",
    "go.mod", "go.sum", "pom.xml", "build.gradle", "build.gradle.kts",
    "settings.gradle", "Makefile", "CMakeLists.txt", "Gemfile",
    "composer.json", "mix.exs", "pubspec.yaml", "tsconfig.json", "Dockerfile",
    "docker-compose.yml", "docker-compose.yaml", "justfile", "Taskfile.yml",
)

#: Top-level directories that mark a software project.
_ENGINEERING_DIRS = ("tests", "test", "__tests__", "spec")

#: Directories a workspace scan never descends into (generated / vendored).
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    "dist", "build", ".idea", ".vscode", ".kairos", "vendor", "target",
    ".next", ".nuxt", "site-packages",
})


@dataclass
class RouteDecision:
    """The chosen path for one task, plus the evidence behind it.

    ``route`` is ``"skeleton"`` or ``"loop"``; ``workspace_kind`` is the
    workspace the skeleton should build (``"docs"`` / ``"repo"``) -- meaningful
    even when ``route`` is ``"loop"``, because a caller may still want to log
    what the workspace looked like. ``source`` is ``"explicit"``, ``"heuristic"``
    or ``"default"`` so a log line can say which tier decided.
    """

    route: str
    workspace_kind: str
    reason: str
    signals: Dict[str, Any] = field(default_factory=dict)
    source: str = ""

    @property
    def uses_skeleton(self) -> bool:
        return self.route == ROUTE_SKELETON

    def to_dict(self) -> Dict[str, Any]:
        return {
            "route": self.route,
            "workspace_kind": self.workspace_kind,
            "source": self.source,
            "reason": self.reason,
            "signals": dict(self.signals),
        }


def _normalize_kind(value: Any) -> Optional[str]:
    """Map a caller's kind spelling to ``"docs"`` / ``"repo"`` / ``None``."""
    if not isinstance(value, str):
        return None
    token = value.strip().lower()
    if not token:
        return None
    if token in _DOCS_ALIASES:
        return WS_DOCS
    if token in _REPO_ALIASES:
        return WS_REPO
    return None


def _explicit_kind(
    explicit_kind: Any, metadata: Optional[Dict[str, Any]]
) -> Optional[str]:
    """The first *recognised* explicit signal, or ``None``.

    An explicit value that we cannot recognise is treated as "no signal" and
    the decision falls through to the heuristic / default -- a caller's typo
    must not silently change the route.
    """
    for value in (explicit_kind,):
        kind = _normalize_kind(value)
        if kind is not None:
            return kind
    if isinstance(metadata, dict):
        for key in ("kind", "workspace_kind", "task_kind", "mode"):
            kind = _normalize_kind(metadata.get(key))
            if kind is not None:
                return kind
    return None


#: Short ASCII terms that are also the prefix of an ordinary English word, so a
#: leading-boundary match alone misreads prose as code. ``repo`` matched
#: ``report`` — 「把 report.md 转成 pdf」 was routed to the Coder lane because of
#: it. Each entry is the *continuation* that must NOT follow the term.
_ASCII_PREFIX_GUARDS = {
    "repo": r"(?!rt)",
    "add": r"(?!ress|end)",
}


def _compile_coding_intent():
    """Precompile the coding-intent terms once (ASCII -> word-boundary regex).

    Returns a tuple of ``(term, pattern_or_None)``; ``pattern`` is ``None`` for
    CJK terms (matched by substring) and a regex for ASCII ones.
    """
    compiled = []
    for term in CODING_INTENT_TERMS:
        if term.isascii():
            guard = _ASCII_PREFIX_GUARDS.get(term, "")
            compiled.append(
                (term, re.compile(r"(?<![a-z0-9_])" + re.escape(term) + guard))
            )
        else:
            compiled.append((term, None))
    return tuple(compiled)


_CODING_INTENT_PATTERNS = _compile_coding_intent()


def detect_coding_intent(text: Any) -> Optional[str]:
    """The first coding-intent word in ``text``, or ``None``.

    Fixed, auditable vocabulary (:data:`CODING_INTENT_TERMS`). ASCII terms match
    on a leading word boundary; CJK terms match as substrings. A crude
    heuristic *by design* -- a hit means "probably code", never "certainly
    code". Never raises: a non-string ``text`` yields ``None``.
    """
    if not isinstance(text, str) or not text:
        return None
    lowered = text.lower()
    for term, pattern in _CODING_INTENT_PATTERNS:
        if pattern is None:
            if term in lowered:
                return term
        elif pattern.search(lowered):
            return term
    return None


#: Deixis that ties a question to the workspace it was asked in: 「这个项目是
#: 做什么的？」 is about *this* project, not about the world. Deliberately
#: narrow -- the generic demonstratives (「这个」/「该」/「当前」) are NOT here,
#: because 「总结一下这个 pdf 的第三章」 points at a document, not at the code;
#: only a subject word (项目 / 代码 / 仓库 / 工程 / 源码) reliably names the
#: workspace itself. Also only checked when the workspace actually looks like
#: a repo (see the caller): the same words in a documents workspace stay on
#: the general lane.
_WORKSPACE_DEIXIS = ("项目", "代码", "仓库", "工程", "源码", "代码库")


def _asks_about_the_workspace(intent: Any, requirement: Any) -> bool:
    """Whether the question points at the workspace rather than the world.

    Reads the intent's object plus the raw text -- the deixis may sit in
    either. A false negative costs nothing (the general lane still answers);
    a false positive is bounded by the caller's repo check.
    """
    what = getattr(intent, "what", "") or "" if intent is not None else ""
    text = f"{what} {requirement or ''}"
    return any(word in text for word in _WORKSPACE_DEIXIS)


def ambiguous_hint(intent: Any) -> bool:
    """Whether the intent frame says the request cannot be executed as-is.

    A request the intent layer could not read (no object, a deictic with no
    referent) must be *asked about*, not routed on the strength of a keyword:
    a weak coding word in an unclear message is not evidence of anything.
    """
    if intent is None:
        return False
    return bool(getattr(intent, "ambiguous", False))


def detect_coding_strength(text: Any) -> str:
    """How strongly ``text`` reads as code: ``"strong"`` / ``"generic"`` / ``""``.

    ``strong`` means the message names a software artifact or operation
    (报错 / 测试 / 函数 / compile / bug) -- that is a statement about the
    *subject*, and it outranks the semantic intent. ``generic`` means it
    contains one of the everyday words (文件 / 新增 / 配置 / commit) that a
    keyword matcher reads as code but a person reads as ordinary Chinese.

    The two are kept apart because the generic ones must not hijack a request
    the intent layer has already read clearly: 「这个文件里讲了什么」 is a
    question about a document, not a coding task, and it used to be sent to
    the Coder lane because the word 文件 appeared in it.

    Never raises; a non-string yields ``""`` (no coding signal at all).
    """
    if not isinstance(text, str) or not text:
        return ""
    lowered = text.lower()
    generic = None
    for term, pattern in _CODING_INTENT_PATTERNS:
        if pattern is None:
            hit = term in lowered
        else:
            hit = bool(pattern.search(lowered))
        if not hit:
            continue
        if term in STRONG_CODING_TERMS:
            return "strong"
        if generic is None:
            generic = term
    return "generic" if generic else ""


def _long_task_requested(long_task: Any, metadata: Optional[Dict[str, Any]]) -> bool:
    """True when the caller flagged a multi-step / plan-mode (long) task.

    The repo has no standalone "is this long" classifier; the closest existing
    marker is Plan Mode. ``ChatRequest.require_plan`` / ``plan_id`` are exactly
    "run the multi-step / long-horizon flow" switches (see
    ``kairos/plan_mode.py``), so that is what we reuse -- the explicit
    ``long_task`` argument, or ``meta.long_task`` / ``meta.long_running`` /
    ``meta.require_plan`` / a non-empty ``meta.plan_id``.
    """
    if long_task:
        return True
    if isinstance(metadata, dict):
        for key in ("long_task", "long_running", "require_plan"):
            if metadata.get(key):
                return True
        if str(metadata.get("plan_id") or "").strip():
            return True
    return False


def scan_workspace(workspace: Any, *, max_files: int = 2000) -> Dict[str, Any]:
    """Inspect a workspace directory for the signals the heuristic uses.

    Bounded (``max_files``) and never raises: an unreadable or missing
    directory yields ``scanned=False`` and a decision that falls through to the
    default loop.
    """
    signals: Dict[str, Any] = {
        "scanned": False,
        "has_git": False,
        "engineering_markers": [],
        "code_files": 0,
        "doc_files": 0,
        "total_files": 0,
    }
    if not workspace:
        return signals
    try:
        root = Path(str(workspace)).expanduser()
    except Exception:
        return signals
    try:
        if not root.is_dir():
            return signals
    except OSError:
        return signals

    signals["scanned"] = True
    try:
        if (root / ".git").exists():
            signals["has_git"] = True
    except OSError:
        pass

    markers: List[str] = []
    for name in _ENGINEERING_MARKERS:
        if name == ".git":
            continue
        try:
            if (root / name).exists():
                markers.append(name)
        except OSError:
            pass
    for d in _ENGINEERING_DIRS:
        try:
            if (root / d).is_dir():
                markers.append(d + "/")
        except OSError:
            pass
    signals["engineering_markers"] = sorted(set(markers))

    code = doc = total = 0
    stop = False
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for fn in filenames:
                total += 1
                ext = os.path.splitext(fn)[1].lower()
                if ext in _CODE_EXTS:
                    code += 1
                elif ext in _DOC_EXTS:
                    doc += 1
                if total >= max_files:
                    stop = True
                    break
            if stop:
                break
    except OSError:
        pass
    signals["code_files"] = code
    signals["doc_files"] = doc
    signals["total_files"] = total
    return signals


def _heuristic_kind(signals: Dict[str, Any]) -> Optional[str]:
    """``"repo"`` if anything says code, ``"docs"`` only if it clearly is docs.

    Order matters: code signals are checked first and win, so a workspace that
    is *both* (a repo with a ``docs/`` folder) stays a repo.
    """
    if not signals.get("scanned"):
        return None
    if (
        signals.get("has_git")
        or signals.get("engineering_markers")
        or int(signals.get("code_files", 0) or 0) > 0
    ):
        return WS_REPO
    if int(signals.get("doc_files", 0) or 0) > 0:
        return WS_DOCS
    return None


def _settings_route_default() -> str:
    """``KAIROS_ROUTE_DEFAULT`` as loaded by ``kairos.config.settings``.

    The env var is also read straight from ``os.environ`` (see
    :func:`default_route`), but a value written into the project's ``.env``
    file is *not* in ``os.environ`` -- pydantic-settings loads it into the
    ``Settings`` singleton instead. Reading that field here is what makes a
    ``.env`` fallback actually take effect. Never raises: a missing module or a
    settings object without the field degrades to an empty string (and thus to
    the skeleton default).
    """
    try:
        from kairos.config.settings import settings

        return str(getattr(settings, "route_default", "") or "")
    except Exception:  # noqa: BLE001 - a config read must never break routing
        return ""


def default_route() -> str:
    """The lane an *undecided* task takes (see ``KAIROS_ROUTE_DEFAULT``).

    Read at call time -- never frozen at import -- so an operator or a test can
    flip it without a restart. ``os.environ`` wins (so a shell export and a test
    override take effect immediately); when it is unset the value loaded by
    :mod:`kairos.config.settings` is consulted, which is what makes a
    ``.env``-file setting work -- that value lives on the ``Settings`` object,
    not in ``os.environ``.

    The default is now :data:`ROUTE_SKELETON`: an undecided task (no explicit
    kind, no long-task flag, no coding intent, no workspace evidence) goes to
    the domain-neutral general lane -- "平时 chat 走通用". Only the exact value
    ``"loop"`` (trimmed, case-insensitive) restores the historical behaviour;
    everything else -- unset, empty, ``"skeleton"``, or a typo -- yields the new
    skeleton default. Explicit, long-task, coding-intent and heuristic signals
    always outrank this.
    """
    value = (os.environ.get(ROUTE_DEFAULT_ENV) or "").strip().lower()
    if not value:
        value = _settings_route_default().strip().lower()
    return ROUTE_LOOP if value == ROUTE_LOOP else ROUTE_SKELETON


def _log_short_instruction_route(requirement: Any, intent: Any,
                                 decision: "RouteDecision") -> None:
    """One line per short instruction, so "it ignored me" is diagnosable.

    Only bare acknowledgements are logged -- a normal task would drown the
    log. The line names all three outcomes (matched / ambiguous / dropped)
    and the reason, which is the minimum needed to tell a routing miss from
    a prompt that read the confirmation as a greeting.
    """
    from kairos.intent import is_bare_confirmation

    if not is_bare_confirmation(requirement):
        return
    act = getattr(intent, "act", "") if intent is not None else ""
    ambiguous = bool(getattr(intent, "ambiguous", False)) if intent is not None else False
    matched = act == INTENT_CONFIRM
    logger.info(
        "intent.route short=%r matched=%s ambiguous=%s dropped=%s "
        "route=%s source=%s reason=%s intent=%s",
        str(requirement)[:24], matched, ambiguous, not matched,
        decision.route, decision.source, decision.reason,
        intent.to_dict() if intent is not None and hasattr(intent, "to_dict") else None,
    )


def _route_logging(fn):
    """Wrap ``route_task`` without changing its signature or return paths."""
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        decision = fn(*args, **kwargs)
        _log_short_instruction_route(kwargs.get("requirement"),
                                     kwargs.get("intent"), decision)
        return decision
    return wrapper


@_route_logging
def route_task(
    *,
    explicit_kind: Any = None,
    workspace: Any = None,
    metadata: Optional[Dict[str, Any]] = None,
    requirement: Any = None,
    long_task: Any = False,
    intent: Any = None,
) -> RouteDecision:
    """Decide ``loop`` vs ``skeleton`` for one task (see the module docstring).

    ``explicit_kind`` / ``metadata`` carry the caller's declaration;
    ``requirement`` is the task text the coding-intent heuristic reads (the
    user's own message on the chat path); ``long_task`` flags a multi-step /
    plan-mode task. ``workspace`` is the directory the heuristic may inspect.
    Nothing here has side effects -- it is a pure read used by the API, the CLI
    and the tests.

    ``intent`` is an optional :class:`kairos.intent.IntentFrame` for the same
    message. It is *not* a second router: it says what the request IS, and the
    two facts it can settle alone are

    * ``stop`` -- the user asked for the work to stop, so no lane and no model
      turn is needed at all (the caller handles it);
    * ``answer`` / ``file`` / ``data`` / ``act`` with **no** coding vocabulary in
      the message -- a conversational request says more about the lane than
      "the workspace happens to be a repo" does. Before this, every message in a
      code workspace (including 「你好」 and 「查一下上个月销售额前 10 的客户」) took
      the Coder lane, because the workspace heuristic outranked everything but
      an explicit coding word.

    Any coding word still wins over the intent (a question *about* the code is
    still the Coder's), and ``intent=None`` reproduces the previous behaviour
    byte for byte.
    """
    kind = _explicit_kind(explicit_kind, metadata)
    if kind is not None:
        return RouteDecision(
            route=ROUTE_SKELETON if kind == WS_DOCS else ROUTE_LOOP,
            workspace_kind=kind,
            reason=f"explicit kind={kind!r} declared by the caller",
            signals={"explicit": True},
            source="explicit",
        )

    # A long task (multi-step / plan-mode) is the loop's job; check it before
    # the one-off signals so the reason names the strongest declaration.
    if _long_task_requested(long_task, metadata):
        return RouteDecision(
            route=ROUTE_LOOP,
            workspace_kind=WS_REPO,
            reason=(
                "long task: the caller flagged a multi-step / plan-mode task "
                "-> loop"
            ),
            signals={"long_task": True},
            source="long_task",
        )

    intent_act = getattr(intent, "act", "") if intent is not None else ""

    # The user asked for the work to stop. That is not a lane decision -- the
    # caller stops whatever is running and answers without a model call -- but
    # it has to be decided before the workspace heuristic can send 「停下」 into
    # a Coder turn (which is exactly what used to happen).
    if intent_act == INTENT_STOP:
        return RouteDecision(
            route=ROUTE_SKELETON,
            workspace_kind=WS_DOCS,
            reason="intent=stop: the user asked to stop; no model turn needed",
            signals={"intent": intent.to_dict()},
            source="intent",
        )

    # Conservative coding intent in the task text. Deliberately rated above the
    # workspace heuristic: a coding word is a stronger statement of intent than
    # "the workspace happens to hold documents".
    #
    # But a coding word is only as strong as the WORD. The vocabulary is split
    # in two (see :data:`STRONG_CODING_TERMS`): a term that names a software
    # artifact (报错 / 测试 / 函数 / compile) is a statement about the subject
    # and outranks the semantic intent; a term that is everyday Chinese
    # (文件 / 新增 / 配置) is only a weak hint, and it must NOT hijack a request
    # the intent layer read clearly. That split is what stops 「这个文件里讲了
    # 什么」 -- a question about a document -- from being sent to the Coder lane
    # because the word 文件 appeared in it.
    #
    # A weak hint still routes to the loop when the semantic intent is an
    # ACTION: acting on repo files (「重命名所有 .log 文件」) is the Coder's
    # work. It is only a clear QUESTION / DATA / FILE request that the weak
    # hint yields to.
    term = detect_coding_intent(requirement)
    strength = detect_coding_strength(requirement)
    if term is not None:
        weak_yields = (
            strength == "generic"
            and intent is not None
            and intent_act in (INTENT_ANSWER, INTENT_DATA, INTENT_FILE)
            and not ambiguous_hint(intent)
        )
        if not weak_yields:
            signals = scan_workspace(workspace)
            signals = dict(signals)
            signals["coding_intent"] = term
            signals["coding_intent_strength"] = strength
            return RouteDecision(
                route=ROUTE_LOOP,
                workspace_kind=WS_REPO,
                reason=(
                    f"coding intent: the message contains {term!r} (conservative "
                    "coding-intent vocabulary) -> loop"
                ),
                signals=signals,
                source="coding_intent",
            )

    # A conversational / document / data request with no coding word: the
    # general lane, whatever the workspace looks like. This is the case the
    # workspace heuristic used to swallow.
    # An ambiguous request goes to the general lane: asking one question is a
    # chat turn, and the general lane is the cheaper place (and the one whose
    # tools match the question). An unparsed *and* unambiguous message keeps the
    # historical decision path below.
    ambiguous = bool(getattr(intent, "ambiguous", False)) if intent is not None else False

    # ...with ONE exception: a question ABOUT THE PROJECT ITSELF, asked inside
    # a code repo. 「这个项目是做什么的？」 needs the lane that can read the
    # source to answer it -- the general lane has no workspace context, so
    # letting it take the question produced confident nonsense. The deixis
    # words below only matter when the workspace actually looks like a repo:
    # the same words in a documents workspace (or with no workspace at all)
    # stay on the general lane, which is exactly where the previous round
    # moved them.
    if (intent_act == INTENT_ANSWER
            and _asks_about_the_workspace(intent, requirement)
            and _heuristic_kind(scan_workspace(workspace)) == WS_REPO):
        return RouteDecision(
            route=ROUTE_LOOP,
            workspace_kind=WS_REPO,
            reason=(
                "intent=answer about the workspace itself, and the workspace "
                "looks like a repo -> the Coder lane reads the source and "
                "answers"
            ),
            signals={"intent": intent.to_dict(),
                     "workspace": scan_workspace(workspace)},
            source="workspace_intent",
        )

    # A confirmation rides the same lane as the answer it continues: when the
    # previous turn was a clarifying question it was asked on the general lane
    # (there is no coding word in a question like 「具体要我处理哪一件事？」).
    # Routing "行" to the Coder because the workspace happens to be a repo
    # would hand the object back to a different agent that never saw it.
    if intent_act in (INTENT_ANSWER, INTENT_CONFIRM, INTENT_FILE, INTENT_DATA,
                      INTENT_ACT) or (
            intent_act == INTENT_UNKNOWN and ambiguous):
        ws_signals = scan_workspace(workspace)
        return RouteDecision(
            route=ROUTE_SKELETON,
            # The LANE is the general one, but ``workspace_kind`` still says
            # what the workspace IS: it is handed to ``build_workspace``, and a
            # DocSetWorkspace reads only ``docs/`` and offers no git/tests —
            # answering a chat turn inside the user's repo with the document
            # reader would lose the project files (and the attachments with
            # them). An undecidable scan falls back to WS_REPO, the historical
            # default.
            workspace_kind=_heuristic_kind(ws_signals) or WS_REPO,
            reason=(
                f"intent={intent_act}: no coding vocabulary in the message, so "
                "the general lane answers it (the workspace kind does not "
                "decide a conversational request)"
            ),
            signals={"intent": intent.to_dict(), "workspace": ws_signals},
            source="intent",
        )

    signals = scan_workspace(workspace)
    ws_kind = _heuristic_kind(signals)
    if ws_kind == WS_DOCS:
        return RouteDecision(
            route=ROUTE_SKELETON,
            workspace_kind=WS_DOCS,
            reason=(
                "heuristic: a document set (documents present, no git, no "
                "engineering markers, no source files)"
            ),
            signals=signals,
            source="heuristic",
        )
    if ws_kind == WS_REPO:
        return RouteDecision(
            route=ROUTE_LOOP,
            workspace_kind=WS_REPO,
            reason="heuristic: the workspace looks like a repo",
            signals=signals,
            source="heuristic",
        )
    if default_route() == ROUTE_LOOP:
        return RouteDecision(
            route=ROUTE_LOOP,
            workspace_kind=WS_REPO,
            reason=(
                "no explicit signal, no coding intent, no long-task flag and "
                "the workspace is ambiguous -> KAIROS_ROUTE_DEFAULT=loop routes "
                "the undecided default to the loop (historical behaviour)"
            ),
            signals=signals,
            source="default",
        )
    return RouteDecision(
        route=ROUTE_SKELETON,
        workspace_kind=WS_REPO,
        reason=(
            "no explicit signal, no coding intent, no long-task flag and the "
            "workspace is ambiguous -> the undecided default is the general "
            "lane (skeleton)"
        ),
        signals=signals,
        source="default",
    )


__all__ = [
    "RouteDecision",
    "route_task",
    "default_route",
    "detect_coding_intent",
    "CODING_INTENT_TERMS",
    "scan_workspace",
    "ROUTE_LOOP",
    "ROUTE_SKELETON",
    "ROUTE_DEFAULT_ENV",
    "WS_REPO",
    "WS_DOCS",
]
