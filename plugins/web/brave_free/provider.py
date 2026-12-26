"""Brave Search (free-tier Data-for-Search API) — search only, 2,000 queries/month.

Config: ``web.search_backend`` / ``web.backend: "brave-free"`` (hyphen form kept for
existing user configs). Env: ``BRAVE_SEARCH_API_KEY``. Pair with Firecrawl/Tavily/Exa
for ``web_extract``.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict

from plugins.web._common import BaseWebSearchProvider, http_get_json, provider_env, search_fail, search_ok, setup_schema, titled_rows

logger = logging.getLogger(__name__)

_BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

# Iron Rod: the free tier allows 1 request/second. Parallel web_search calls from one agent
# got HTTP 429 with no second chance. Calls are spaced inside this process, and a 429
# (another process used the same second) is retried once after the same delay.
_MIN_INTERVAL_SECONDS = 1.1
_pace_lock = threading.Lock()
_last_call_at = 0.0


def _paced_get(query: str, limit: int, api_key: str) -> tuple[Any, Any]:
    global _last_call_at
    with _pace_lock:
        wait = _MIN_INTERVAL_SECONDS - (time.monotonic() - _last_call_at)
        if wait > 0:
            time.sleep(wait)
        try:
            return http_get_json(
                "Brave Search", _BRAVE_ENDPOINT,
                params={"q": query, "count": max(1, min(int(limit), 20))},  # Brave caps count at 20
                headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
                timeout=15, logger=logger,
            )
        finally:
            _last_call_at = time.monotonic()


def _rate_limited(failure: Any) -> bool:
    return isinstance(failure, dict) and str(failure.get("error", "")).endswith("HTTP 429")


class BraveFreeWebSearchProvider(BaseWebSearchProvider):
    """Search-only Brave provider using the free-tier Data-for-Search API."""

    NAME = "brave-free"
    DISPLAY_NAME = "Brave Search (Free)"
    KEY_ENV = "BRAVE_SEARCH_API_KEY"

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        api_key = provider_env("BRAVE_SEARCH_API_KEY")
        if not api_key:
            return search_fail("BRAVE_SEARCH_API_KEY is not set")
        data, failure = _paced_get(query, limit, api_key)
        if _rate_limited(failure):
            logger.info("Brave Search rate limited (HTTP 429), retrying once")
            data, failure = _paced_get(query, limit, api_key)
        if failure is not None:
            return failure
        raw_results = (data.get("web") or {}).get("results", []) or []
        web_results = titled_rows(raw_results[:limit], "description")
        logger.info("Brave Search '%s': %d results (from %d raw, limit %d)", query, len(web_results), len(raw_results), limit)
        return search_ok(web_results)

    def get_setup_schema(self) -> dict[str, Any]:
        return setup_schema(
            "Brave Search (Free)", "free", "Free-tier API key — 2k queries/mo, search only.",
            "BRAVE_SEARCH_API_KEY", "Brave Search API key (free tier)", "https://brave.com/search/api/",
        )
