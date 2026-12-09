"""Base LLM Provider interface."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator, List, Optional, Union

from pydantic import BaseModel, field_validator

class ToolCall(BaseModel):
    """A tool call from the LLM."""

    id: str = ""
    name: str = ""
    arguments: Any = ""  # str or dict

class LLMMessage(BaseModel):
    """A single message in a conversation."""

    role: str  # "system", "user", "assistant", "tool"
    # Text, or a list of provider content parts for a multimodal turn
    # (OpenAI: ``[{"type": "text", ...}, {"type": "image_url", ...}]``;
    # Anthropic: text + ``image`` blocks). A list is only ever produced by
    # ``kairos.multimodal`` for a provider the caller has confirmed accepts
    # image input -- every text path keeps passing a plain string.
    content: Union[str, List[Any]]
    name: Optional[str] = None
    tool_call_id: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None


def message_text(content: Union[str, List[Any]]) -> str:
    """The text of a message whose content may be multimodal parts.

    ``LLMMessage.content`` is ``str | list[Any]``. A provider that needs a
    plain string (Anthropic's ``system``, a text content block, a log line)
    must flatten it rather than stringify the list. Only ``text`` parts
    contribute; image/document parts carry no text and are dropped here — the
    provider builds their blocks separately.
    """
    if isinstance(content, str):
        return content
    parts: List[str] = []
    for part in content or []:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text") or ""))
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
    return "\n".join(p for p in parts if p)

class LLMConfig(BaseModel):
    """Configuration for an LLM provider."""

    provider: str
    model: str
    api_key: str = ""
    base_url: Optional[str] = None
    max_tokens: int = 8192
    temperature: float = 0.7
    timeout: int = 120
    # The model's real context window, when we know it (settings, env, or a
    # provider that told us). Compaction has to fire *before* the request is
    # rejected, and a fixed budget cannot do that for a window it has never
    # been told about. None = unknown, keep the agent's own budget.
    context_window: Optional[int] = None
    # Hard ceiling on the PROMPT (system + history + tool schemas) sent in one
    # request. A local model with a small window (e.g. LM Studio's 8192) rejects
    # the whole call with "request (8208 tokens) exceeds the available context
    # size" the moment the assembled prompt crosses it. When set, the request is
    # trimmed to fit BEFORE it is sent (see kairos.context_governor.fit_to_budget);
    # None = unchanged (the agent's own budget governs).
    max_prompt_tokens: Optional[int] = None
    # Local models are overwhelmed by the full tool catalogue (~22 schemas is
    # the single biggest chunk of a small prompt) and almost never call any of
    # them. True registers only the core file/terminal/grep tools. None/False =
    # unchanged (every tool the agent was wired with is advertised).
    light_tools: Optional[bool] = None
    # Explicit overrides for whether the model accepts image input. ``None`` =
    # infer from the model name (kairos.multimodal.model_supports_vision);
    # ``True``/``False`` force it. This is the seam that lets a custom
    # OpenAI/Anthropic-compatible endpoint (whose model name is not on the
    # built-in allowlist) still receive inbound images as content parts.
    supports_vision: Optional[bool] = None
    # Per-call wall-clock timeout in seconds. None = the historical default
    # (``timeout or 60``); 0 or negative = no limit (a slow local model may
    # legitimately take many minutes on one turn); positive = that many seconds.
    # Kept separate from ``timeout`` so a config written before this existed
    # keeps its exact behaviour.
    timeout_s: Optional[int] = None
    # Hard ceiling on the WHOLE call (every retry and its backoff included).
    # None = env ``KAIROS_LLM_TOTAL_BUDGET_S``, else 600s; 0/negative = no
    # limit. A retry loop without a ceiling is how one stuck call became
    # minutes of spinner (see kairos.llm.retry_policy).
    total_budget_s: Optional[float] = None
    # Longest silence tolerated on an OPEN stream before the connection is
    # abandoned. None = env ``KAIROS_LLM_STREAM_STALL_S``, else 120s;
    # 0/negative = never. Separate from ``total_budget_s`` on purpose: the
    # budget caps how long a call may take, this caps how long the provider may
    # say nothing. Without it, a stream that opens and then goes quiet hangs
    # until the whole budget is gone (see kairos.llm.resilient).
    stream_stall_s: Optional[float] = None
    # Stream the chat lane's answer (first token shows up in the UI immediately)
    # instead of waiting for the whole completion. None = on for a cloud
    # endpoint, off for a local one; env ``KAIROS_CHAT_STREAM=0/1`` overrides.
    chat_streaming: Optional[bool] = None

    @field_validator("base_url")
    @classmethod
    def _normalize_base_url(cls, v: Optional[str]) -> Optional[str]:
        """Trim a base_url so the provider's own "/chat/completions"
        (openai) or "/v1/messages" (anthropic) append never doubles the
        path.

        Example upstream bug: a frontend derived ".../v1/chat" from
        ".../v1/chat/completions"; the OpenAI SDK then appended
        "/chat/completions" → ".../v1/chat/chat/completions" (404). We
        normalize to the API root here so every provider reads a clean
        base_url regardless of caller.
        """
        if not v:
            return v
        base = v.rstrip("/")
        base = re.sub(r"/v1/chat/completions$", "", base, flags=re.IGNORECASE)
        base = re.sub(r"/chat/completions$", "", base, flags=re.IGNORECASE)
        base = re.sub(r"/v1/chat$", "", base, flags=re.IGNORECASE)
        base = re.sub(r"/chat$", "", base, flags=re.IGNORECASE)
        base = re.sub(r"/v1/messages$", "", base, flags=re.IGNORECASE)
        base = re.sub(r"/messages$", "", base, flags=re.IGNORECASE)
        return base or v.rstrip("/")

class LLMResponse(BaseModel):
    """Response from an LLM provider."""

    content: str
    model: str
    usage: dict = {}
    finish_reason: str = ""
    tool_calls: Optional[List[ToolCall]] = None
    # Characters a thinking model streamed on its hidden-reasoning channel
    # (DeepSeek's ``reasoning_content``). Deliberately a count, not the text:
    # it exists so an empty reply can be explained, not to be replayed.
    reasoning_chars: int = 0
    # The *tail* of that hidden channel (never the whole thing — one turn can
    # reason for ~24k characters). Carried only so a NON-streaming caller
    # (``chat()`` uses ``complete()``) can publish an ``agent.thinking`` hint
    # and the UI can show a live line. It must never be merged into
    # ``content``, which is the answer and only the answer.
    reasoning_tail: str = ""
    # Set ONLY when the provider saw an empty ``content`` and a non-empty
    # hidden-reasoning channel (a thinking model that reasoned but did not
    # answer). ``content`` is left EMPTY in that case -- the reasoning is never
    # promoted into it (the answer channel carries the answer and only the
    # answer). This flag is the decidable telemetry that lets a caller retry,
    # show a readable notice, or nudge the model, instead of silently passing
    # the model's private monologue off as the reply. False on every normal
    # reply, and on an empty-content turn that carried a tool call.
    reply_from_reasoning: bool = False

class BaseLLMProvider(ABC):
    """Abstract base class for LLM providers."""

    def __init__(self, config: LLMConfig):
        self.config = config

    @abstractmethod
    async def complete(
        self,
        messages: List[LLMMessage],
        tools: Optional[List[dict]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        """Send a completion request and return the response."""
        ...

    @abstractmethod
    def stream(
        self,
        messages: List[LLMMessage],
        tools: Optional[List[dict]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[str]:
        """Stream completion tokens.

        Declared WITHOUT ``async`` on purpose: every implementation is an
        async *generator* (``async def`` + ``yield``), whose call returns an
        async iterator directly — not a coroutine that resolves to one.
        Declaring it as ``async def`` here told mypy every implementation
        returned ``Coroutine[..., AsyncIterator[str]]`` and rejected all of
        them.
        """
        ...

    async def close(self):
        """Clean up resources."""
        pass
