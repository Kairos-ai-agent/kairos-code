"""WebFetchTool + WebSearchTool — fetch URL content / search the web.

We don't ship a search provider out of the box (would need a key per
backend). The fetch tool uses httpx directly. For search, if no provider
is configured, the tool returns a helpful message rather than crashing.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from kairos.tools.base import BaseTool, ToolResult

class WebFetchTool(BaseTool):
    name = "webfetch"
    description = "Fetch the contents of a URL and return plain text"

    def __init__(self, allowed_root: "str | Path" = ".", timeout: float = 20.0):
        super().__init__(allowed_root=allowed_root)
        self._timeout = timeout

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string",
                            "description": "HTTP or HTTPS URL to fetch"},
                    "max_chars": {"type": "integer", "default": 20000,
                                  "description": "Truncate response body to this many chars."},
                },
                "required": ["url"],
            },
        }

    async def execute(self, url: str = "", max_chars: int = 20000, **kwargs) -> ToolResult:
        if not url:
            return ToolResult(success=False, output="", error="url is required")
        if not (url.startswith("http://") or url.startswith("https://")):
            return ToolResult(success=False, output="", error="url must be http(s)")
        # ``validate_fetch_url`` is the same policy the capability gate applies
        # (see kairos.capabilities._check_network), so the two cannot disagree.
        # It refuses loopback / LAN / link-local / metadata / IP literals and
        # accepts only a fake-IP answer from the local resolver -- without which
        # a machine behind Clash / sing-box TUN can fetch nothing, because every
        # public name resolves into 198.18.0.0/15.
        from kairos.netsec import safe_fetch_async, validate_fetch_url
        try:
            validate_fetch_url(url, what="url")
        except ValueError as e:
            return ToolResult(success=False, output="", error=str(e))
        try:
            status, headers, text = await safe_fetch_async(
                url, timeout=self._timeout, max_chars=max_chars,
                allow_fake_ip=True)
            return ToolResult(
                success=status < 400,
                output=text,
                error=None if status < 400 else f"HTTP {status}",
                metadata={"status": status, "url": url,
                          "content_type": headers.get("content-type")},
            )
        except ValueError as e:
            return ToolResult(success=False, output="", error=str(e))
        except Exception as e:  # socket/timeout/TLS errors surface as text
            return ToolResult(success=False, output="", error=str(e))

class WebSearchTool(BaseTool):
    """Web search. We intentionally don't ship a default backend — users
    pick one (Bing/Google/Brave/SerpAPI) and configure. Without a configured
    backend, the tool returns a helpful message.

    Configuration: set environment variable KAIROS_SEARCH_API_URL to a
    SerpAPI-compatible endpoint, plus KAIROS_SEARCH_API_KEY.
    """

    name = "websearch"
    description = "Search the web (requires KAIROS_SEARCH_API_URL/KEY env vars)"

    def __init__(self, allowed_root: "str | Path" = "."):
        super().__init__(allowed_root=allowed_root)
        import os
        self._api_url = os.getenv("KAIROS_SEARCH_API_URL")
        self._api_key = os.getenv("KAIROS_SEARCH_API_KEY")

    def to_schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {"type": "integer", "default": 8},
                },
                "required": ["query"],
            },
        }

    async def execute(self, query: str = "", max_results: int = 8, **kwargs) -> ToolResult:
        if not query:
            return ToolResult(success=False, output="", error="query is required")
        if not self._api_url or not self._api_key:
            return ToolResult(
                success=False, output="",
                error=("web search not configured. Set KAIROS_SEARCH_API_URL and "
                       "KAIROS_SEARCH_API_KEY in the environment (SerpAPI-compatible)."),
            )
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(
                    self._api_url,
                    params={"q": query, "api_key": self._api_key,
                            "num": max_results},
                )
            data = resp.json()
            results = data.get("results") or data.get("organic_results") or []
            lines = [f"{i+1}. {r.get('title', '')} — {r.get('link', '')}"
                     for i, r in enumerate(results[:max_results])]
            return ToolResult(success=True, output="\n".join(lines) or "(no results)",
                              metadata={"count": len(results)})
        except Exception as e:
            return ToolResult(success=False, output="", error=str(e))