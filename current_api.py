"""Utility functions for fetching exchange rates and currency conversion."""

from __future__ import annotations

import math
import os
from typing import Any

import requests
from dotenv import load_dotenv

# Load .env variables once when the module is imported.
load_dotenv()

BASE_URL = "https://api.currencylayer.com"
API_KEY = os.getenv("CURRENCY_API_KEY", "").strip()
DEFAULT_TIMEOUT = 10


def _safe_json(response: requests.Response) -> dict[str, Any]:
    """Parse response JSON and normalize empty/invalid payloads."""
    try:
        data = response.json()
    except ValueError:
        return {"success": False, "error": {"info": "Invalid JSON response from API"}}

    if not isinstance(data, dict) or not data:
        return {"success": False, "error": {"info": "Empty API response"}}

    return data


def _is_positive_finite(value: Any) -> bool:
    """Check value is a finite, strictly positive number (rejects NaN/inf/<=0)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _is_access_or_plan_error(payload: dict[str, Any]) -> bool:
    """
    Detect plan/access-level API errors.

    Currencylayer commonly uses error codes around missing subscription access
    for specific endpoints/features.
    """
    error = payload.get("error")
    if not isinstance(error, dict):
        return False

    code = error.get("code")
    info = str(error.get("info", "")).lower()
    if code in {103, 104, 105, 106, 301, 302, 303, 304}:
        return True

    keywords = ("plan", "access", "subscription", "upgrade", "not allowed")
    return any(keyword in info for keyword in keywords)


def get_live_quotes(currencies: list[str]) -> dict[str, Any]:
    """Get live USD quotes for requested currencies, e.g. EUR, RUB, KZT."""
    if not API_KEY:
        return {
            "success": False,
            "error": {"info": "CURRENCY_API_KEY is missing in .env"},
        }

    clean_currencies = [c.strip().upper() for c in currencies if c and c.strip()]
    if not clean_currencies:
        return {"success": False, "error": {"info": "Currency list is empty"}}

    params = {
        "access_key": API_KEY,
        "currencies": ",".join(dict.fromkeys(clean_currencies)),
    }

    try:
        response = requests.get(
            f"{BASE_URL}/live",
            params=params,
            timeout=DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as exc:
        return {"success": False, "error": {"info": f"Network error: {exc}"}}

    payload = _safe_json(response)
    if not payload.get("success", False):
        return payload

    quotes = payload.get("quotes")
    if not isinstance(quotes, dict) or not quotes:
        return {"success": False, "error": {"info": "No quotes in API response"}}

    return {"success": True, "quotes": quotes, "source": "live"}


def _fallback_convert_via_live(
    amount: float, from_currency: str, to_currency: str
) -> dict[str, Any]:
    """Fallback conversion using /live endpoint and manual cross-rate."""
    live_payload = get_live_quotes([from_currency, to_currency])
    if not live_payload.get("success", False):
        return live_payload

    quotes = live_payload.get("quotes", {})
    usd_from_key = f"USD{from_currency}"
    usd_to_key = f"USD{to_currency}"

    usd_from = quotes.get(usd_from_key)
    usd_to = quotes.get(usd_to_key)
    if not _is_positive_finite(usd_from) or not _is_positive_finite(usd_to):
        return {
            "success": False,
            "error": {
                "info": f"Missing or invalid quote for {from_currency} or {to_currency} in /live"
            },
        }

    rate = float(usd_to) / float(usd_from)
    result = amount * rate
    if not _is_positive_finite(rate) or not math.isfinite(result):
        return {"success": False, "error": {"info": "Computed non-finite fallback rate/result"}}

    return {
        "success": True,
        "result": result,
        "rate": rate,
        "from_currency": from_currency,
        "to_currency": to_currency,
        "source": "fallback_live",
    }


def convert_currency(amount: float, from_currency: str, to_currency: str) -> dict[str, Any]:
    """Convert currency amount. Try /convert first, then fallback to /live."""
    if not API_KEY:
        return {
            "success": False,
            "error": {"info": "CURRENCY_API_KEY is missing in .env"},
        }

    from_code = from_currency.strip().upper()
    to_code = to_currency.strip().upper()
    if not from_code or not to_code:
        return {"success": False, "error": {"info": "from_currency/to_currency must be non-empty"}}

    if not math.isfinite(amount):
        return {"success": False, "error": {"info": "amount must be a finite number"}}

    params = {
        "access_key": API_KEY,
        "from": from_code,
        "to": to_code,
        "amount": amount,
    }

    try:
        response = requests.get(
            f"{BASE_URL}/convert",
            params=params,
            timeout=DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
        payload = _safe_json(response)
    except requests.exceptions.RequestException as exc:
        # Network-level issues are handled and then retried via /live fallback.
        payload = {"success": False, "error": {"info": f"Network error: {exc}"}}

    if payload.get("success", False):
        info = payload.get("info")
        quote = info.get("quote") if isinstance(info, dict) else None
        result = payload.get("result")
        if not _is_positive_finite(quote) or not isinstance(result, (int, float)) or not math.isfinite(float(result)):
            return {"success": False, "error": {"info": "Missing or invalid quote/result in /convert response"}}
        return {
            "success": True,
            "result": float(result),
            "rate": float(quote),
            "from_currency": from_code,
            "to_currency": to_code,
            "source": "convert",
        }

    # Requirement: fallback when success=false or access/plan issue.
    if payload.get("success") is False or _is_access_or_plan_error(payload):
        return _fallback_convert_via_live(amount=float(amount), from_currency=from_code, to_currency=to_code)

    return payload


if __name__ == "__main__":
    # Quick manual checks:
    # 1) make sure CURRENCY_API_KEY is present in .env
    # 2) run: python current_api.py
    print("Live quotes test (USD base):")
    print(get_live_quotes(["EUR", "RUB", "KZT"]))

    print("\nConvert test:")
    print(convert_currency(100, "EUR", "RUB"))
