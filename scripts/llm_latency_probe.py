"""Measure what one user message actually costs in LLM calls, in wall-clock.

The user report is "反应速度很慢" and it cannot be fixed without knowing *where*
the time goes: how many requests one message triggers (route decision, the
answer, a retry, a wrap-up), and how long each one took. This drives the REAL
chat paths with the REAL configured provider and prints a timeline:

    [t+  0.00] llm#1  complete  3.187s first-token=3.187s content=459ch
    TOTAL calls=1 first_visible=3.515s total=3.265s

Usage (from the repo root, with the project venv):

    .venv/Scripts/python.exe scripts/llm_latency_probe.py --lane both --turns 2 --json

``KAIROS_DATA_DIR`` must point at the live data dir (defaults to the repo's own
``data/``), so the probe reads the same settings the app reads. It only *reads*
settings: nothing is written, no project is created, and the API key is never
printed — only whether it is set.

``--turns N`` repeats the message on the same provider: the first turn is the
"cold" one (a model is learned during it: reasoning or not, markup or not) and
the last is the steady state a user actually lives with.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

#: Every recorded call, process-wide. The provider factory is instrumented once
#: (all lanes, including policy-built providers), so the list has to outlive any
#: single provider; a turn is a slice of it.
CALLS: list = []


class RecordingProvider:
    """BaseLLMProvider proxy that records every call's timing."""

    def __init__(self, inner, calls: list, clock=time.monotonic):
        self.inner = inner
        self.config = inner.config
        self.calls = calls
        self.clock = clock
        self._t0 = clock()

    def _new(self, kind: str) -> dict:
        rec = {"kind": kind, "start": self.clock(),
               "end": None, "first_token": None, "content_chars": 0,
               "reasoning_chars": 0, "error": ""}
        self.calls.append(rec)
        return rec

    def _finish(self, rec: dict, resp=None, exc: BaseException | None = None):
        rec["end"] = self.clock()
        if exc is not None:
            rec["error"] = f"{type(exc).__name__}: {exc}"[:120]
        if resp is not None:
            rec["content_chars"] = len(getattr(resp, "content", "") or "")
            rec["reasoning_chars"] = int(getattr(resp, "reasoning_chars", 0) or 0)
        if rec["first_token"] is None:
            # Non-streaming: nothing is visible until the call returns.
            rec["first_token"] = rec["end"]

    async def complete(self, messages, tools=None, temperature=None,
                       max_tokens=None):
        rec = self._new("complete")
        try:
            resp = await self.inner.complete(messages, tools=tools,
                                             temperature=temperature,
                                             max_tokens=max_tokens)
        except BaseException as exc:
            self._finish(rec, exc=exc)
            raise
        self._finish(rec, resp=resp)
        return resp

    async def stream(self, messages, tools=None, temperature=None,
                     max_tokens=None):
        rec = self._new("stream")
        try:
            async for chunk in self.inner.stream(messages, tools=tools,
                                                 temperature=temperature,
                                                 max_tokens=max_tokens):
                if rec["first_token"] is None:
                    rec["first_token"] = self.clock()
                rec["content_chars"] += len(chunk or "")
                yield chunk
        except GeneratorExit:
            self._finish(rec)
            raise
        except BaseException as exc:
            self._finish(rec, exc=exc)
            raise
        self._finish(rec)

    async def close(self):
        return await self.inner.close()


def _instrument_factory(calls: list) -> None:
    """Record EVERY provider built in this process, not just ours.

    ``model_policy.chat`` / the general lane build their own providers through
    ``provider_registry.create_provider``. Instrumenting the factory is what makes
    the count honest: otherwise a policy-driven call would be invisible here and
    the probe would report "0 calls" for a turn that clearly answered.
    """
    import kairos.llm.provider_registry as registry

    if getattr(registry, "_probe_instrumented", False):
        return
    original = registry.create_provider

    def patched(cfg):
        return RecordingProvider(original(cfg), CALLS)

    registry.create_provider = patched
    registry._probe_instrumented = True


def _build_provider(calls: list):
    """The real provider stack (resilient wrapper included), instrumented."""
    import kairos.llm.provider_registry as registry
    from kairos.llm.model_router import ModelRouter
    from kairos.llm.resilient import wrap_with_resilience

    _instrument_factory(CALLS)
    router = ModelRouter()
    cfg = router._model_configs.get("__active__")
    if cfg is None:
        raise SystemExit("no active provider in settings.json — configure one first")
    # Read the factory off the module (not a name imported earlier) so the
    # recording wrapper installed by _instrument_factory is actually used.
    return cfg, wrap_with_resilience(registry.create_provider(cfg))


def _print_turn(title: str, calls: list, started: float, total: float,
                first_visible: float) -> None:
    print(f"\n== {title} ==")
    for index, call in enumerate(calls, 1):
        err = f" ERR {call['error']}" if call["error"] else ""
        print(f"  [t+{call['start'] - started:6.2f}] llm#{index:<2} "
              f"{call['kind']:<9} "
              f"{(call['end'] or call['start']) - call['start']:6.3f}s "
              f"first-token={call['first_token'] - call['start']:5.3f}s "
              f"content={call['content_chars']}ch "
              f"reasoning={call['reasoning_chars']}ch{err}")
    print(f"  {'':>8} TOTAL calls={len(calls)} "
          f"first_visible={first_visible:.3f}s total={total:.3f}s")


def _turn_metrics(calls: list, started: float, total: float) -> dict:
    first = min((c["first_token"] for c in calls
                 if c["first_token"] is not None), default=started + total)
    return {"calls": len(calls), "first_visible_s": round(first - started, 3),
            "total_s": round(total, 3)}


async def _run_coder(message: str, turns: int) -> list:
    from kairos.agents.roles.coder import Coder
    from kairos.core.message_bus import MessageBus

    cfg, provider = _build_provider(CALLS)
    # A tool-less Coder is not representative: the model asks for a tool, gets
    # "Unknown tool", and spends extra turns explaining that. Wire the real
    # read-only tools against a throwaway workspace so the measurement reflects
    # a working project (nothing is written: these three tools only read).
    import tempfile

    from kairos.skeleton.general_tools import general_tools

    probe_root = Path(tempfile.mkdtemp(prefix="kairos_probe_coder_"))
    (probe_root / "README.md").write_text("probe workspace", encoding="utf-8")
    # The full sandboxed toolset, against a throwaway directory: a Coder with no
    # tools is not a Coder, and "Unknown tool" spirals would be measured instead
    # of the chat path.
    tools = general_tools(probe_root)
    agent = Coder("probe.coder", cfg, MessageBus(), tools=tools)
    agent._llm = provider
    out = []
    for turn in range(1, turns + 1):
        before = len(CALLS)
        started = time.monotonic()
        reply, err = "", ""
        try:
            reply = await agent.chat(message)
        except BaseException as exc:
            err = f"{type(exc).__name__}: {exc}"[:200]
        total = time.monotonic() - started
        turn_calls = CALLS[before:]
        metrics = _turn_metrics(turn_calls, started, total)
        _print_turn(f"coder lane · turn {turn}/{turns} · {message!r}",
                    turn_calls, started, total, metrics["first_visible_s"])
        out.append({"lane": "coder", "turn": turn, **metrics,
                    "reply_chars": len(reply or ""), "error": err,
                    "reply_preview": (reply or "")[:120]})
    return out


async def _run_general(message: str, turns: int) -> list:
    from kairos.skeleton.service import _provider_tool_client, run_chat_reply

    cfg, provider = _build_provider(CALLS)
    client = _provider_tool_client(provider)
    root = Path(tempfile.mkdtemp(prefix="kairos_probe_"))
    (root / "README.md").write_text("probe workspace\n", encoding="utf-8")
    out = []
    for turn in range(1, turns + 1):
        before = len(CALLS)
        started = time.monotonic()
        reply, err = "", ""
        try:
            reply = await run_chat_reply(kind="docs", root=str(root),
                                         message=message, tool_client=client)
        except BaseException as exc:
            err = f"{type(exc).__name__}: {exc}"[:200]
        total = time.monotonic() - started
        turn_calls = CALLS[before:]
        metrics = _turn_metrics(turn_calls, started, total)
        _print_turn(f"general lane · turn {turn}/{turns} · {message!r}",
                    turn_calls, started, total, metrics["first_visible_s"])
        out.append({"lane": "general", "turn": turn, **metrics,
                    "reply_chars": len(reply or ""), "error": err,
                    "reply_preview": (reply or "")[:120]})
    return out


async def _main(args) -> int:
    if not os.environ.get("KAIROS_DATA_DIR"):
        os.environ["KAIROS_DATA_DIR"] = str(REPO / "data")
    messages = args.message or ["你好，今天能做什么？"]
    out = []
    for message in messages:
        if args.lane in ("coder", "both"):
            out.extend(await _run_coder(message, max(1, args.turns)))
        if args.lane in ("general", "both"):
            out.extend(await _run_general(message, max(1, args.turns)))

    # A route decision is free (pure rules) but it is part of the timeline
    # contract, so record what the live router says for each message.
    try:
        from kairos.intent import parse_intent
    except ImportError:      # a pre-intent tree (the baseline worktree)
        parse_intent = None
    from kairos.task_router import route_task

    print("\n== router (free, rule-based; with the intent frame) ==")
    for message in messages:
        intent = parse_intent(message) if parse_intent else None
        kwargs = {"requirement": message, "workspace": REPO}
        if intent is not None:
            kwargs["intent"] = intent
        decision = route_task(**kwargs)
        print(f"  {message!r:<34} -> {decision.route} "
              f"({decision.source}: {decision.reason})")
        if intent is not None:
            print(f"  {'':<34}    intent={intent.act} "
                  f"clarify={bool(intent.ambiguity)} slots={intent.to_dict()}")
    if args.json:
        print("\n== JSON ==")
        print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--lane", choices=["coder", "general", "both"], default="both")
    ap.add_argument("--message", action="append", default=None)
    ap.add_argument("--turns", type=int, default=1)
    ap.add_argument("--json", action="store_true")
    raise SystemExit(asyncio.run(_main(ap.parse_args())))
