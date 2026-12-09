"""One endpoint, stored twice — stop the two fields from disagreeing.

Provider configs carry both ``endpointUrl`` (the full URL the Settings drawer edits)
and ``baseUrl`` (what gets handed to the SDK). They describe the same thing, and when
a settings file has them out of step the client silently calls the *other* host. A
real report: the endpoint had been switched to DeepSeek in the UI, every request kept
going to the previous provider, and that provider answered with a Cloudflare block
page — so the error the user saw had nothing to do with what they had configured.

The UI edits ``endpointUrl``, so that wins; ``baseUrl`` remains the fallback for
files and profiles written before it existed.

:func:`resolve_endpoint` is the only decision point, and it *returns its own
evidence* (``source`` / ``full_url`` / ``shadowed``) so a caller can log which
host was really used instead of inferring it. Both fields being set and pointing
at different hosts is the exact state that produced "why is it calling
127.0.0.1:1234?", so that state is logged once, at INFO, with the winner named.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

SOURCE_ENDPOINT_URL = "endpointUrl"
SOURCE_BASE_URL = "baseUrl"
SOURCE_DEFAULT = "default"


@dataclass(frozen=True)
class Endpoint:
    """The endpoint an SDK should be pointed at, plus where it came from."""

    base_url: str
    source: str
    #: The full request URL the endpoint means (base + the provider's own path).
    full_url: str
    #: The `baseUrl` that lost, when both fields were present and disagreed.
    shadowed: str = ""

    def to_dict(self) -> dict:
        return {"base_url": self.base_url, "source": self.source,
                "full_url": self.full_url, "shadowed": self.shadowed}


def _host(url: str) -> str:
    try:
        return (urlparse(url if "//" in url else f"//{url}").hostname or "").lower()
    except ValueError:
        return ""


_warned: set = set()


def resolve_endpoint(cfg: dict[str, Any], *, default: str, suffix: str,
                     warn: bool = True) -> Endpoint:
    """Resolve the endpoint from ``endpointUrl`` / ``baseUrl`` / ``default``.

    ``endpointUrl`` always wins; ``baseUrl`` is read only when it is absent or
    blank. ``suffix`` is the path the full endpoint carries and the SDK's base
    must not (``/chat/completions`` for OpenAI-compatible providers,
    ``/messages`` for Anthropic).
    """
    endpoint = str(cfg.get("endpointUrl") or "").strip()
    base = str(cfg.get("baseUrl") or "").strip()
    shadowed = ""
    if endpoint:
        # Normalise first: "…/chat/completions/" would otherwise not match the
        # suffix and the full path would be handed to the SDK as a base URL.
        endpoint = endpoint.rstrip("/")
        if suffix and endpoint.endswith(suffix):
            endpoint = endpoint[: -len(suffix)]
        base_url = endpoint.rstrip("/") or default
        source = SOURCE_ENDPOINT_URL if base_url != default else SOURCE_DEFAULT
        if base and _host(base) and _host(base) != _host(base_url):
            shadowed = base
            key = (_host(base_url), _host(base))
            if warn and key not in _warned:
                _warned.add(key)
                logger.info(
                    "endpoint: using %s (from endpointUrl); the baseUrl field "
                    "points at %s and is NOT called — the two fields disagree, "
                    "endpointUrl wins",
                    base_url, base,
                )
    elif base:
        base_url = base.rstrip("/")
        source = SOURCE_BASE_URL
    else:
        base_url = default
        source = SOURCE_DEFAULT
    return Endpoint(base_url=base_url, source=source,
                    full_url=f"{base_url.rstrip('/')}{suffix or ''}",
                    shadowed=shadowed)


def resolve_base_url(cfg: dict[str, Any], *, default: str, suffix: str) -> str:
    """Base URL for the SDK, derived from whichever endpoint field is present.

    ``suffix`` is the path the full endpoint carries and the SDK's base must not:
    ``/chat/completions`` for OpenAI-compatible providers, ``/messages`` for Anthropic.
    """
    return resolve_endpoint(cfg, default=default, suffix=suffix).base_url


def resolve_anthropic_base(cfg: dict[str, Any], *,
                           default: str = "https://api.anthropic.com") -> str:
    """The base ``AnthropicProvider`` expects: it appends ``/v1/messages`` itself.

    The Settings drawer writes the *full* endpoint (``…/v1/messages``), and a
    user may also write just ``…/v1``. Either way the base has to come out as the
    origin that ``/v1/messages`` can be appended to. Stripping only ``/messages``
    leaves ``…/v1`` behind, the provider appends its own path, and the request
    goes to ``/v1/v1/messages`` — a 404 on every call, including the default
    config shipped in the drawer. Hence both suffixes come off here.

    A gateway that serves Anthropic's protocol under a prefix (``https://gw/x``)
    keeps its prefix, so ``https://gw/x/v1/messages`` is what gets called.
    """
    base = resolve_base_url(cfg, default=default, suffix="/v1/messages")
    if base.rstrip("/").endswith("/v1"):
        base = base.rstrip("/")[: -len("/v1")]
    return base.rstrip("/") or default
