"""Country-to-currency helpers for Travel Currency Bot."""

from __future__ import annotations

from datetime import date
from typing import Any

import pycountry
from babel.numbers import get_currency_name, get_territory_currencies

# Small alias dictionary for common Russian/English variants.
# Keys are stored in normalized form (lowercase, stripped punctuation/spaces).
COUNTRY_ALIASES: dict[str, str] = {
    "россия": "RU",
    "рф": "RU",
    "russia": "RU",
    "italy": "IT",
    "италия": "IT",
    "china": "CN",
    "китай": "CN",
    "usa": "US",
    "united states": "US",
    "сша": "US",
    "england": "GB",
    "англия": "GB",
    "great britain": "GB",
    "united kingdom": "GB",
    "великобритания": "GB",
    "uae": "AE",
    "united arab emirates": "AE",
    "оаэ": "AE",
    "turkey": "TR",
    "türkiye": "TR",
    "турция": "TR",
    "germany": "DE",
    "германия": "DE",
    "france": "FR",
    "франция": "FR",
    "japan": "JP",
    "япония": "JP",
    "south korea": "KR",
    "южная корея": "KR",
    "spain": "ES",
    "испания": "ES",
    "kazakhstan": "KZ",
    "казахстан": "KZ",
}

COUNTRY_NAMES_RU: dict[str, str] = {
    "RU": "Россия",
    "US": "США",
    "GB": "Великобритания",
    "IT": "Италия",
    "DE": "Германия",
    "FR": "Франция",
    "ES": "Испания",
    "CN": "Китай",
    "JP": "Япония",
    "KR": "Южная Корея",
    "KZ": "Казахстан",
    "TR": "Турция",
    "AE": "ОАЭ",
    "CA": "Канада",
    "CH": "Швейцария",
    "NL": "Нидерланды",
    "SE": "Швеция",
    "NO": "Норвегия",
    "PL": "Польша",
    "CZ": "Чехия",
    "AT": "Австрия",
    "PT": "Португалия",
    "GR": "Греция",
}

SUPPORTED_ALPHA2_CODES = {"RU", "IT", "DE", "US", "GB"}
SUPPORTED_ALPHA3_CODES = {"RUS", "ITA", "DEU", "USA", "GBR"}


def normalize_country_input(country_input: str) -> str:
    """Normalize free-text country input for alias/fuzzy search."""
    if not country_input:
        return ""

    normalized = country_input.strip().lower().replace("ё", "е")
    # Keep letters, digits, spaces, and hyphen. Remove other punctuation.
    cleaned = "".join(ch for ch in normalized if ch.isalnum() or ch in {" ", "-"})
    # Collapse duplicate spaces to improve matching quality.
    return " ".join(cleaned.split())


def _find_country_by_code(alpha_2: str) -> Any | None:
    """Return pycountry country object by alpha_2 code."""
    try:
        return pycountry.countries.get(alpha_2=alpha_2)
    except (KeyError, AttributeError):
        return None


def _find_country_fuzzy(normalized_input: str) -> Any | None:
    """Search country via pycountry fuzzy search."""
    if not normalized_input:
        return None

    try:
        matches = pycountry.countries.search_fuzzy(normalized_input)
    except LookupError:
        return None

    if not matches:
        return None

    return matches[0]


def _resolve_country_from_code(normalized_input: str) -> Any | None:
    """Resolve country by alpha_2 or alpha_3 code without fuzzy search."""
    compact = normalized_input.replace(" ", "").replace("-", "")
    if not compact.isalpha():
        return None

    upper_code = compact.upper()

    if len(upper_code) == 2:
        return _find_country_by_code(upper_code)

    if len(upper_code) == 3:
        try:
            return pycountry.countries.get(alpha_3=upper_code)
        except (KeyError, AttributeError):
            return None

    return None


def _looks_like_country_code(normalized_input: str) -> bool:
    """Check whether input is a country code candidate."""
    compact = normalized_input.replace(" ", "").replace("-", "")
    return compact.isalpha() and len(compact) in {2, 3}


def get_country_code(country_input: str) -> str | None:
    """Resolve country input to alpha_2 country code."""
    normalized = normalize_country_input(country_input)
    if not normalized:
        return None

    alias_code = COUNTRY_ALIASES.get(normalized)
    if alias_code:
        return alias_code

    # Support direct country codes like RU/IT/DE and RUS/ITA/DEU/USA/GBR.
    country_by_code = _resolve_country_from_code(normalized)
    if country_by_code:
        code = getattr(country_by_code, "alpha_2", None)
        return code if isinstance(code, str) else None

    # If user entered a country-code-looking value, do not fallback to fuzzy.
    compact_upper = normalized.replace(" ", "").replace("-", "").upper()
    if compact_upper in SUPPORTED_ALPHA2_CODES or compact_upper in SUPPORTED_ALPHA3_CODES:
        return None
    if _looks_like_country_code(normalized):
        return None

    country = _find_country_fuzzy(normalized)
    if not country:
        return None

    code = getattr(country, "alpha_2", None)
    return code if isinstance(code, str) else None


def get_currency_by_country(country_input: str) -> dict[str, Any]:
    """Resolve currency by country input using aliases + fuzzy search + Babel."""
    normalized = normalize_country_input(country_input)
    if not normalized:
        return {"success": False, "error": "Country input is empty"}

    if normalized == "korea":
        return {
            "success": False,
            "error": "Ambiguous country input 'korea'. Please уточните: South Korea / North Korea.",
        }

    country_code = get_country_code(country_input)
    if not country_code:
        return {
            "success": False,
            "error": f"Country not found for input: '{country_input}'",
        }

    country = _find_country_by_code(country_code)
    country_name = getattr(country, "name", country_code)
    input_fallback = str(country_input).strip()
    country_name_ru = COUNTRY_NAMES_RU.get(country_code) or input_fallback or country_name

    # Babel returns currency history for territory; we request currently tender currencies.
    # If more than one code is returned, we use the first official/tender one.
    try:
        currencies = get_territory_currencies(
            country_code,
            start_date=date.today(),
            end_date=date.today(),
            tender=True,
            non_tender=False,
        )
    except Exception as exc:  # pragma: no cover - defensive for Babel edge cases
        return {"success": False, "error": f"Failed to resolve currency: {exc}"}

    if not currencies:
        return {
            "success": False,
            "error": f"No active official currency found for country code: {country_code}",
        }

    currency_code = currencies[0]
    try:
        currency_name = get_currency_name(currency_code, locale="en")
    except Exception:  # pragma: no cover - defensive for locale/currency edge cases
        currency_name = None

    return {
        "success": True,
        "input": country_input,
        "country_name": country_name,
        "country_name_ru": country_name_ru,
        "country_code": country_code,
        "currency_code": currency_code,
        "currency_name": currency_name,
    }


if __name__ == "__main__":
    # Manual checks for Russian and English free-text inputs.
    test_inputs = [
        "Россия",
        "РФ",
        "RU",
        "Италия",
        "IT",
        "Китай",
        "США",
        "USA",
        "Англия",
        "Великобритания",
        "GBR",
        "ОАЭ",
        "Турция",
        "Германия",
        "Франция",
        "Япония",
        "United States",
        "Great Britain",
        "Germany",
        "Japan",
        "UAE",
    ]

    for item in test_inputs:
        print(f"{item!r} -> {get_currency_by_country(item)}")
