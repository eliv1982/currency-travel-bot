"""Currency API adapter tests. Everything is mocked -- no real HTTP calls,
no real Currencylayer requests, ever.
"""

from __future__ import annotations

import math

import requests

import current_api


class _FakeResponse:
    def __init__(self, json_data=None, raise_json_error=False, status_ok=True):
        self._json_data = json_data
        self._raise_json_error = raise_json_error
        self._status_ok = status_ok

    def json(self):
        if self._raise_json_error:
            raise ValueError("invalid json")
        return self._json_data

    def raise_for_status(self):
        if not self._status_ok:
            raise requests.exceptions.HTTPError("bad status")


def test_missing_api_key_is_handled(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "")
    result = current_api.convert_currency(1.0, "USD", "EUR")
    assert result["success"] is False
    assert "CURRENCY_API_KEY" in result["error"]["info"]


def test_direct_convert_success(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        assert url.endswith("/convert")
        return _FakeResponse({"success": True, "info": {"quote": 0.92}, "result": 92.0})

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(100.0, "USD", "EUR")
    assert result["success"] is True
    assert result["rate"] == 0.92
    assert result["result"] == 92.0
    assert result["source"] == "convert"


def test_fallback_cross_rate_via_usd_is_correct(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/convert"):
            return _FakeResponse({"success": False, "error": {"code": 105, "info": "access restricted"}})
        if url.endswith("/live"):
            return _FakeResponse({"success": True, "quotes": {"USDEUR": 0.92, "USDRUB": 92.0}})
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(10.0, "EUR", "RUB")
    assert result["success"] is True
    assert result["source"] == "fallback_live"
    expected_rate = 92.0 / 0.92
    assert math.isclose(result["rate"], expected_rate)
    assert math.isclose(result["result"], 10.0 * expected_rate)


def test_network_timeout_is_handled_and_falls_back(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/convert"):
            raise requests.exceptions.Timeout("timed out")
        if url.endswith("/live"):
            return _FakeResponse({"success": True, "quotes": {"USDEUR": 0.92, "USDRUB": 92.0}})
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "EUR", "RUB")
    assert result["success"] is True
    assert result["source"] == "fallback_live"


def test_full_network_failure_returns_error_without_raising(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        raise requests.exceptions.ConnectionError("no network")

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "EUR", "RUB")
    assert result["success"] is False


def test_invalid_json_response_is_handled(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/convert"):
            return _FakeResponse(raise_json_error=True)
        if url.endswith("/live"):
            return _FakeResponse({"success": True, "quotes": {"USDEUR": 0.92, "USDRUB": 92.0}})
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "EUR", "RUB")
    # Invalid JSON on /convert is a success=False payload, which triggers fallback.
    assert result["success"] is True
    assert result["source"] == "fallback_live"


def test_provider_error_payload_without_fallback_quotes_fails_cleanly(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        return _FakeResponse({"success": False, "error": {"code": 101, "info": "invalid access_key"}})

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "EUR", "RUB")
    assert result["success"] is False


def test_missing_quote_in_live_response_is_rejected(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/convert"):
            return _FakeResponse({"success": False, "error": {"code": 105}})
        if url.endswith("/live"):
            return _FakeResponse({"success": True, "quotes": {"USDEUR": 0.92}})  # USDRUB missing
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "EUR", "RUB")
    assert result["success"] is False


def test_zero_quote_in_live_response_cannot_produce_unsafe_result(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        if url.endswith("/convert"):
            return _FakeResponse({"success": False, "error": {"code": 105}})
        if url.endswith("/live"):
            return _FakeResponse({"success": True, "quotes": {"USDEUR": 0.0, "USDRUB": 92.0}})
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "EUR", "RUB")
    assert result["success"] is False


def test_non_finite_quote_in_convert_response_is_rejected(monkeypatch):
    monkeypatch.setattr(current_api, "API_KEY", "test-key")

    def fake_get(url, params=None, timeout=None):
        return _FakeResponse({"success": True, "info": {"quote": float("nan")}, "result": 1.0})

    monkeypatch.setattr(current_api.requests, "get", fake_get)

    result = current_api.convert_currency(1.0, "USD", "EUR")
    assert result["success"] is False
