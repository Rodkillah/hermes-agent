"""Iron Rod: Brave free tier pacing (1 request/second) and the single retry on HTTP 429."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

import plugins.web.brave_free.provider as brave


def _ok():
    m = MagicMock()
    m.json.return_value = {"web": {"results": [{"title": "A", "url": "https://a.example.com", "description": "d"}]}}
    m.raise_for_status = MagicMock()
    return m


def _http_error(status):
    m = MagicMock()
    resp = MagicMock()
    resp.status_code = status
    m.raise_for_status.side_effect = httpx.HTTPStatusError("boom", request=MagicMock(), response=resp)
    return m


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "BSAkey123")
    sleeps = []
    monkeypatch.setattr(brave.time, "sleep", sleeps.append)
    monkeypatch.setattr(brave, "_last_call_at", 0.0)
    return sleeps


def test_429_is_retried_once_and_succeeds(_clock):
    with patch("httpx.get", side_effect=[_http_error(429), _ok()]) as get:
        result = brave.BraveFreeWebSearchProvider().search("q")
    assert result["success"] is True
    assert get.call_count == 2
    assert _clock and all(0 < s <= brave._MIN_INTERVAL_SECONDS for s in _clock)


def test_second_429_is_reported_not_retried_forever(_clock):
    with patch("httpx.get", side_effect=[_http_error(429), _http_error(429), _ok()]) as get:
        result = brave.BraveFreeWebSearchProvider().search("q")
    assert result == {"success": False, "error": "Brave Search returned HTTP 429"}
    assert get.call_count == 2


@pytest.mark.parametrize("status", [401, 500])
def test_other_http_errors_are_not_retried(_clock, status):
    with patch("httpx.get", side_effect=[_http_error(status), _ok()]) as get:
        result = brave.BraveFreeWebSearchProvider().search("q")
    assert result["success"] is False
    assert get.call_count == 1


def test_back_to_back_calls_are_spaced(_clock):
    with patch("httpx.get", side_effect=[_ok(), _ok()]):
        brave.BraveFreeWebSearchProvider().search("q1")
        brave.BraveFreeWebSearchProvider().search("q2")
    assert len(_clock) == 1 and 0 < _clock[0] <= brave._MIN_INTERVAL_SECONDS
