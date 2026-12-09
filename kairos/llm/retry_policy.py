"""Which provider failures are worth another request, and how long we may wait.

Two separate user-visible defects are fixed here, both of them "the agent is
slow" in disguise:

1. **Retrying something that can never succeed.** The old rule was a string
   match on the exception: anything whose message mentioned a connection was
   retried up to five times with exponential backoff. A 400 (bad request, bad
   model name), a 401 (bad key) and a 404 (wrong path) are *answers*, not
   hiccups — retrying them spent up to 30s of backoff before telling the user
   what the provider had said immediately. A dead local endpoint
   (``http://127.0.0.1:1234`` with nothing listening) is the worst case: five
   attempts, each failing in the same instant.
2. **No ceiling on the total call.** Each retry restarted a 120s deadline, so
   one stuck call could occupy several minutes. A call now has a wall-clock
   budget (default 600s, configurable) and reports the moment it is spent.

The classification is deliberately explicit rather than clever: a status code
we cannot read falls back to "network-ish, retry once", because a transient
proxy failure is more likely than an unreadable hard error.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
from dataclasses import dataclass
import logging
from typing import Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

#: Kinds a failure can have. Only ``rate_limit`` / ``server`` / ``network`` /
#: ``timeout`` are ever retried.
RATE_LIMIT = "rate_limit"
SERVER = "server"
NETWORK = "network"
TIMEOUT = "timeout"
AUTH = "auth"
NOT_FOUND = "not_found"
BAD_REQUEST = "bad_request"
MODEL_UNKNOWN = "model_unknown"
DEAD_ENDPOINT = "dead_endpoint"
BUDGET = "budget"
UNKNOWN = "unknown"

#: Kinds worth one more request.
RETRYABLE = frozenset({RATE_LIMIT, SERVER, NETWORK, TIMEOUT})

_STATUS_RE = re.compile(r"(?:error code|status|http)\D{0,12}(\d{3})", re.IGNORECASE)

#: 5xx that mean "try later" (529 = Anthropic overloaded). 501/505 are
#: permanent — the endpoint does not implement what we sent.
_RETRYABLE_5XX = frozenset({500, 502, 503, 504, 507, 509, 529})
_RETRYABLE_4XX = frozenset({408, 409, 425})

#: Wall-clock ceiling for ONE model call, every retry and backoff included.
#: 45s was chosen when the only work was a short chat answer; it cut real work
#: off mid-answer (``LLMBudgetExceeded`` at 45s on a large context or a busy
#: provider) and looked exactly like "the task quietly stopped". 600s is long
#: enough for a slow long-context completion and still bounded, so a stuck
#: call can never hold a task hostage for ever.
DEFAULT_TOTAL_BUDGET_S = 600.0

#: Longest silence tolerated on an OPEN stream before the connection is
#: abandoned. Deliberately not the same number as the total budget: the budget
#: answers "how long may this call take", this answers "how long may the
#: provider stay silent". A provider that accepts the request and then sends
#: nothing is not thinking, it is stalled — and waiting out a 600s budget for
#: it is what turned "正在思考" into ten minutes of frozen UI. 120s still
#: covers a slow prefill on a large context.
DEFAULT_STREAM_STALL_S = 120.0

_HOST_LOCAL = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


@dataclass(frozen=True)
class Failure:
    """One provider failure, classified."""

    kind: str
    retryable: bool
    status: Optional[int] = None
    detail: str = ""

    def __str__(self) -> str:
        bits = [self.kind]
        if self.status:
            bits.append(f"HTTP {self.status}")
        if self.detail:
            bits.append(self.detail)
        return " / ".join(bits)


def _status_of(exc: BaseException) -> Optional[int]:
    """The HTTP status a provider exception carries, if any.

    SDK exceptions expose ``status_code``; plain ``urllib``/``httpx`` ones
    expose ``code``/``status``. Falling back to the message is what makes this
    work for a provider that only formats the number into text
    (``Error code: 429 - ...``).
    """
    for attr in ("status_code", "status", "code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    match = _STATUS_RE.search(str(exc))
    if match:
        try:
            value = int(match.group(1))
        except ValueError:
            logger.debug("retry_policy: unreadable status %r", match.group(1))
            return None
        if 100 <= value <= 599:
            return value
    return None


def _message(exc: BaseException) -> str:
    return str(exc).lower()


def _is_model_error(message: str) -> bool:
    """True when the provider is saying "no such model".

    Providers disagree: DeepSeek/OpenAI return 400 with ``model not found`` /
    ``does not exist``; some gateways return 404. Either way it is permanent.
    """
    markers = (
        "model not found", "no such model", "model_not_found",
        "does not exist", "unknown model", "invalid model", "model is not",
        "unsupported model",
    )
    return any(marker in message for marker in markers)


_RATE_LIMIT_MARKERS = (
    "rate limit", "rate-limit", "ratelimit", "too many requests",
    "quota exceeded", "overloaded",
)


def _looks_rate_limited(message: str, name: str) -> bool:
    """True when the failure is a rate limit that only says so in its text.

    A bare ``429`` is the unambiguous case; the marker list covers gateways
    that phrase it as "rate limit" / "too many requests" without the number.
    Anything vaguer stays ``UNKNOWN`` and is not retried -- guessing here would
    turn a real 400 into a retry storm.
    """
    if re.search(r"(?<!\d)429(?!\d)", message):
        return True
    if any(marker in message for marker in _RATE_LIMIT_MARKERS):
        return True
    return "ratelimit" in name


def host_is_local(base_url: Optional[str]) -> bool:
    """True when ``base_url`` points at this machine.

    A connection failure against a local port means "nothing is listening", not
    "the network blipped": retrying it cannot start the server.
    """
    if not base_url:
        return False
    try:
        host = urlparse(base_url if "//" in base_url else f"//{base_url}").hostname
    except ValueError:
        return False
    if not host:
        return False
    host = host.lower().strip("[]")
    if host in _HOST_LOCAL:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def classify(exc: BaseException, *, base_url: Optional[str] = None) -> Failure:
    """Classify ``exc`` into a :class:`Failure`.

    ``base_url`` is the endpoint the call went to; it is only used to tell a
    dead *local* endpoint (permanent) from a network blip (retryable).
    """
    if isinstance(exc, LLMBudgetExceeded):
        return Failure(BUDGET, False, detail=str(exc))
    name = type(exc).__name__.lower()
    message = _message(exc)
    status = _status_of(exc)

    if status is None and _looks_rate_limited(message, name):
        # Some gateways -- and some wrappers around a provider error -- put the
        # number in the text and nothing else ("429 rate limit"). ``_STATUS_RE``
        # only reads a number that follows "error code"/"status"/"http", so
        # those land as UNKNOWN and get surfaced without a retry. A rate limit
        # is the retryable case this module has always promised; swallowing it
        # turns a routine backoff into a hard failure.
        return Failure(RATE_LIMIT, True, detail="rate limited (no status attribute)")

    if status is not None:
        if status == 429:
            return Failure(RATE_LIMIT, True, status)
        if status in (401, 403):
            return Failure(AUTH, False, status,
                           "the key was rejected or lacks permission")
        if status == 404:
            if _is_model_error(message):
                return Failure(MODEL_UNKNOWN, False, status)
            return Failure(NOT_FOUND, False, status,
                           "the path is wrong for this endpoint")
        if status == 400 or status == 422:
            if _is_model_error(message):
                return Failure(MODEL_UNKNOWN, False, status)
            return Failure(BAD_REQUEST, False, status,
                           "the provider rejected the request itself")
        if status in _RETRYABLE_4XX:
            return Failure(NETWORK, True, status)
        if 500 <= status <= 599:
            return Failure(SERVER, status in _RETRYABLE_5XX, status)
        return Failure(UNKNOWN, False, status)

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in name \
            or "timed out" in message:
        return Failure(TIMEOUT, True)

    looks_network = (
        "connection" in name or "connect" in name
        or "connection" in message or "connect" in message
        or "temporarily unavailable" in message
        or "name or service not known" in message
        or "getaddrinfo" in message
        or "ssl" in name
    )
    if looks_network:
        if host_is_local(base_url):
            return Failure(DEAD_ENDPOINT, False,
                           detail="nothing is listening at the configured local endpoint")
        return Failure(NETWORK, True)

    if _is_model_error(message):
        return Failure(MODEL_UNKNOWN, False)
    return Failure(UNKNOWN, False)


class LLMBudgetExceeded(RuntimeError):
    """The call ran out of its total wall-clock budget.

    Subclasses ``RuntimeError`` so existing ``except`` blocks keep working.
    ``str()`` is what a user reads, so it names the budget and the last error —
    a spent budget must never look like a model that "just didn't answer".
    """

    def __init__(self, budget_s: float, last: Optional[BaseException] = None):
        self.budget_s = budget_s
        self.last = last
        tail = f" Last error: {last}" if last is not None else ""
        super().__init__(
            f"LLM call exceeded its {budget_s:g}s total budget and was stopped. "
            f"A single call may not run longer than that "
            f"(KAIROS_LLM_TOTAL_BUDGET_S / llm_total_budget_s).{tail}"
        )


def resolve_total_budget(config_value: Optional[float],
                         env: Optional[str] = None) -> Optional[float]:
    """The total per-call budget in seconds, or ``None`` for "no limit".

    Precedence: an explicit ``LLMConfig.total_budget_s`` (0/negative = no
    limit), then ``KAIROS_LLM_TOTAL_BUDGET_S``, then the 600s default. One
    default for every lane — a durable task and an interactive turn differ in
    whether a socket is waiting, not in how long a model may think.
    """
    raw_env = env if env is not None else os.environ.get("KAIROS_LLM_TOTAL_BUDGET_S")
    for value, origin in ((config_value, "llm_total_budget_s"),
                          (raw_env, "KAIROS_LLM_TOTAL_BUDGET_S")):
        if value is None or value == "":
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if seconds <= 0:
            # P2-7: "no limit" is a dangerous, silent configuration. It used
            # to disarm the only wall-clock guard on a stuck provider without
            # a single trace in the log. Say so every time it is resolved:
            # a user who chose it deliberately can mute the warning by
            # setting a positive budget, and a user who did not now sees why
            # a call can run for ever.
            logger.warning(
                "LLM total budget is DISABLED by %s=%r (<=0); a single call "
                "has no wall-clock ceiling and can run indefinitely. Set a "
                "positive value (default %gs) unless this is deliberate.",
                origin, value, DEFAULT_TOTAL_BUDGET_S,
            )
            return None
        return seconds
    return DEFAULT_TOTAL_BUDGET_S


def resolve_stream_stall(config_value: Optional[float] = None,
                         env: Optional[str] = None) -> Optional[float]:
    """Longest silence allowed on an open stream, or ``None`` for "never".

    Precedence: ``LLMConfig.stream_stall_s``, then
    ``KAIROS_LLM_STREAM_STALL_S``, then :data:`DEFAULT_STREAM_STALL_S`. ``0`` or
    a negative number disables the guard, which is the only sane choice for a
    provider that legitimately pauses (some local stacks hold the socket while
    the GPU chews on a long prompt).
    """
    raw_env = (env if env is not None
               else os.environ.get("KAIROS_LLM_STREAM_STALL_S"))
    for value in (config_value, raw_env):
        if value is None or value == "":
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            logger.warning("stream stall %r is not a number; ignoring it", value)
            continue
        return None if seconds <= 0 else seconds
    return DEFAULT_STREAM_STALL_S


class LLMStreamStalled(TimeoutError):
    """The provider accepted the request and then went silent.

    A ``TimeoutError`` subclass on purpose: every layer above already knows what
    to do with a timeout — the task lane parks the task as ``paused`` and
    retries it, the chat lane reports it. What must NOT happen is retrying the
    *stream* in place: each attempt costs another full silence window, and the
    user is staring at an empty bubble while it happens.
    """

    def __init__(self, stalled_s: float, *, before_first_token: bool):
        self.stalled_s = float(stalled_s)
        self.before_first_token = bool(before_first_token)
        where = ("before the first token" if before_first_token
                 else "after the last chunk")
        super().__init__(
            f"The provider sent no data for {self.stalled_s:g}s {where} and "
            f"the stream was abandoned. This is a stalled connection, not a "
            f"slow answer (KAIROS_LLM_STREAM_STALL_S)."
        )


def resolve_timeout(config_value, env: Optional[str] = None) -> Optional[float]:
    """The per-attempt timeout in seconds, or ``None`` for "no limit".

    ``KAIROS_LLM_TIMEOUT_S`` overrides the provider config so the ceiling can be
    changed per process without editing settings.json.
    """
    raw_env = env if env is not None else os.environ.get("KAIROS_LLM_TIMEOUT_S")
    if raw_env not in (None, ""):
        try:
            # A parsed local, not ``seconds``: assigning None in the handler
            # made the variable Optional and the comparison below unusable.
            parsed = float(raw_env)
        except (TypeError, ValueError):
            logger.warning("KAIROS_LLM_TIMEOUT_S=%r is not a number; ignoring it",
                           raw_env)
        else:
            return None if parsed <= 0 else parsed
    if config_value is None:
        return None
    try:
        seconds = float(config_value)
    except (TypeError, ValueError):
        logger.debug("llm timeout %r is not a number; using no limit", config_value)
        return None
    return None if seconds <= 0 else seconds
