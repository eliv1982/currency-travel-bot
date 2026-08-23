"""Numeric input parsing and display formatting tests."""

from __future__ import annotations

import math

import bot


def test_parses_plain_integer():
    assert bot.safe_parse_number("25") == 25.0


def test_parses_decimal():
    assert bot.safe_parse_number("25.5") == 25.5


def test_parses_comma_decimal_separator():
    assert bot.safe_parse_number("25,5") == 25.5


def test_parses_number_with_thousands_spaces():
    assert bot.safe_parse_number("1 234,5") == 1234.5


def test_rejects_nan():
    assert bot.safe_parse_number("nan") is None
    assert bot.safe_parse_number("NaN") is None


def test_rejects_infinity():
    assert bot.safe_parse_number("inf") is None
    assert bot.safe_parse_number("-inf") is None
    assert bot.safe_parse_number("Infinity") is None


def test_rejects_garbage_text():
    assert bot.safe_parse_number("not a number") is None
    assert bot.safe_parse_number("") is None
    assert bot.safe_parse_number(None) is None


def test_accepts_zero():
    assert bot.safe_parse_number("0") == 0.0


def test_accepts_negative_for_downstream_validation_to_reject():
    # safe_parse_number itself only parses; sign/positivity rules are
    # enforced by the caller (e.g. expense amount must be > 0).
    assert bot.safe_parse_number("-5") == -5.0


def test_format_money_rounds_to_two_decimals_and_uses_space_thousands_separator():
    assert bot.format_money(1234.5, "EUR") == "1 234.50 EUR"


def test_format_money_rounding_is_consistent_for_floating_point_noise():
    # 0.1 + 0.2 has classic float representation noise; display rounding
    # must still produce a clean two-decimal string.
    noisy_value = 0.1 + 0.2
    assert math.isclose(noisy_value, 0.3)
    assert bot.format_money(noisy_value, "EUR") == "0.30 EUR"
